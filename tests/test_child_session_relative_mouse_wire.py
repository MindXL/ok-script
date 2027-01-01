"""Task-visible native input outcomes over socket pairs and Global Win32 mappings."""

import ctypes
import socket
import sys
import threading
from unittest.mock import Mock

import pytest

from ok.child_session import protocol, relative_mouse
from ok.child_session.stream import StreamStopped
from test_child_session_bound_input import inputs
from test_child_session_stream_agent import server
from test_child_session_stream_mcp import child_task, development, wait_run
from test_child_session_stream_win32 import require_global_mapping

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows Agent and shared memory')


def _task_move(dev, bound, authorized):
    command = 'move_relative_native'
    params = dict(dx=7, dy=-11, no_coalesce=bound)

    def exercise(task):
        interaction = task.executor.interaction
        client = interaction.client
        if authorized:
            client.call('ping')
            connection = client.connection_id

        def attempt(stream=None, packet=None):
            permit = Mock(return_value=None)
            try:
                if not authorized:
                    inputs = interaction if stream is None else stream.input_for(packet, max_age=2)
                    return inputs.move_relative_native(**params)
                options = dict(params=params, expected_connection=connection, before_send=permit)
                if stream is None:
                    reply = client.call_once(command, **options)
                else:
                    reply = stream.submit_input(packet, command, max_age=2, **options)
                assert reply == {'ok': True}
            except protocol.AgentError as exc:
                return exc
            finally:
                if authorized:
                    permit.assert_called_once_with()

        if not bound:
            return dict(cmd=command, **params), attempt()

        dev.app.publish(1)
        with task.capture_stream() as stream:
            dev.app.publish(2)
            packet = stream.wait_next(timeout=2)
            decision = protocol.decision_request(packet, packet.capture_ns + 2_000_000_000)
            expected = dict(cmd='stream_input', action=command, params=params, decision=decision)
            outcome = attempt(stream, packet)
            if isinstance(outcome, protocol.InputOutcomeUnknown):
                assert task.executor.get_frame_snapshot() is None
                with pytest.raises(StreamStopped):
                    stream.input_for(packet, max_age=2)
            return expected, outcome

    dev.app.exercise = exercise
    task = dev.runner.run_code('self._app.result = self._app.exercise(self)')
    result = wait_run(dev.runner, task['run_id'])
    assert result['state'] == 'succeeded', result
    return dev.app.result


@pytest.fixture(params=['ordinary', 'bound', 'authorized', 'authorized_bound'])
def native_move(request, child_task, inputs, monkeypatch):
    dev, agent = child_task
    _, _, agent.input = inputs
    client = dev.executor.interaction.client
    monkeypatch.setattr('win32process.GetWindowThreadProcessId', lambda hwnd: (0, 3))
    monkeypatch.setattr('win32gui.GetForegroundWindow', lambda: 4)
    bound = request.param.endswith('bound')
    if bound:
        require_global_mapping()

    def run(driver_result=1, *, winerror=0, fault=None):
        requests, injections, replies = [], [], []
        serving = threading.local()
        reply_ready = threading.Event()
        send = protocol.send_message

        def submit(n, pointer, size):
            event = ctypes.cast(pointer, ctypes.POINTER(relative_mouse.INPUT)).contents.data.mi
            injections.append((n, event.dx, event.dy, event.dwFlags))
            serving.pending = True  # Only intercept the reply on this Agent thread.
            if isinstance(driver_result, Exception):
                raise driver_result
            ctypes.set_last_error(winerror)
            return driver_result

        write = socket.socket.sendall

        def wire(sock, data, *args):
            if sock is not client._sock:
                return write(sock, data, *args)
            message = protocol.parse_message_line(data)
            cmd = message.get('cmd')
            if cmd in protocol.INPUT_COMMANDS or cmd in ('stream_input', 'front'):
                requests.append((sock, message))
                write(sock, data, *args)
                if fault in ('write', 'timeout'):
                    # The request reached the driver before the host saw a failure.
                    assert reply_ready.wait(2)
                    if fault == 'write':
                        raise ConnectionAbortedError('write interrupted')
                    sock.settimeout(.05)
                return
            write(sock, data, *args)

        def respond(sock, message, payload=None):
            if getattr(serving, 'pending', False):
                serving.pending = False
                replies.append(message)
                reply_ready.set()
                if fault == 'disconnect':
                    sock.shutdown(socket.SHUT_RDWR)
                    raise ConnectionAbortedError
                if fault == 'timeout':
                    return
                if fault == 'conflict':
                    message = dict(message, error='contradiction')
            send(sock, message, payload)

        monkeypatch.setattr(relative_mouse, '_send_input', lambda: submit)
        monkeypatch.setattr(socket.socket, 'sendall', wire)
        monkeypatch.setattr(protocol, 'send_message', respond)
        expected, outcome = _task_move(dev, bound, request.param.startswith('authorized'))
        if bound:
            assert not agent._worker.thread.is_alive()
        (sock, message), = requests
        assert message == expected
        assert injections == [(1, 7, -11, 0x2001 if bound else 1)]
        agent.input.mouse.move.assert_not_called()
        if isinstance(outcome, protocol.InputOutcomeUnknown):
            assert sock.fileno() == -1
            assert client._sock is client._reader is client._hello is None
        else:
            assert client._sock is sock and sock.fileno() != -1
        reply, = replies
        return reply, outcome

    return run


def test_successful_move(native_move):
    assert native_move() == ({'ok': True}, None)


@pytest.mark.parametrize('winerror', [0, 87])
def test_explicit_zero_remains_definite(native_move, winerror):
    reply, outcome = native_move(0, winerror=winerror)
    assert reply == {'error': f'SendInput failed (WinError {winerror})'}
    assert type(outcome) is protocol.AgentError and str(outcome) == reply['error']


@pytest.mark.parametrize('driver_result', [2, OSError('driver detail')])
def test_unconfirmed_driver_result_reaches_task(native_move, driver_result):
    reply, outcome = native_move(driver_result)
    assert reply['unknown'] is True and reply['error'] and 'ok' not in reply
    assert isinstance(outcome, protocol.InputOutcomeUnknown)


def test_dispatch_error_after_injection_cannot_confirm_rejection(native_move, child_task, monkeypatch):
    _, agent = child_task
    handle = agent.handle

    def fail_after_input(cmd, req, **kwargs):
        response = handle(cmd, req, **kwargs)
        if cmd in ('move_relative_native', 'stream_input'):
            raise RuntimeError('failed to return the result')
        return response

    monkeypatch.setattr(agent, 'handle', fail_after_input)
    reply, outcome = native_move()
    assert reply.get('unknown') is True
    assert isinstance(outcome, protocol.InputOutcomeUnknown)


@pytest.mark.parametrize('fault', ['disconnect', 'timeout', 'conflict', 'write'])
def test_wire_failure_after_injection_is_never_replayed(native_move, fault):
    reply, outcome = native_move(fault=fault)
    assert reply == {'ok': True}
    assert isinstance(outcome, protocol.InputOutcomeUnknown)
    if fault == 'timeout':
        assert isinstance(outcome.__cause__, TimeoutError)
