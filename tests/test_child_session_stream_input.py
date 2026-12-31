"""Input timing over real sockets and Global mappings, with simulated controllers."""

import socket
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest.mock import Mock, call

import pytest

from ok.child_session import protocol
from ok.child_session.stream import StreamStopped
from test_child_session_bound_input import inputs
from test_child_session_stream_agent import server
from test_child_session_stream_mcp import child_task, development, wait_run
from test_child_session_stream_win32 import require_global_mapping

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows Agent and shared memory')


@contextmanager
def decision(dev):
    """Consume the startup probe and use a real second publication."""
    require_global_mapping()
    client = dev.executor.interaction.client
    dev.app.publish(1)
    with client.start_stream() as stream:
        dev.app.publish(2)
        packet = stream.wait_next(timeout=2)
        assert packet.seq == 2

        def send(action, **params):
            return client.stream_input(stream, packet, packet.capture_ns + 10**10, action, params,
                                       check_current=stream.check_running)

        yield stream, packet, send


@pytest.mark.parametrize('bound', [False, True])
def test_lost_reply_after_submission_is_unknown_and_never_replayed(child_task, inputs, monkeypatch, bound):
    dev, agent = child_task
    _, _, agent.input = inputs
    client = dev.executor.interaction.client
    send = protocol.send_message

    def lose_first_ack(sock, reply, payload=None):
        if agent.input.keyboard.release.call_count == 1 and reply == {'ok': True}:
            sock.shutdown(socket.SHUT_RDWR)
            raise ConnectionAbortedError
        send(sock, reply, payload)

    monkeypatch.setattr(protocol, 'send_message', lose_first_ack)
    if bound:
        require_global_mapping()
        dev.app.publish(1)
        run = dev.runner.run_code("""
import pytest
from ok.child_session.protocol import InputOutcomeUnknown
from ok.child_session.stream import StreamStopped
with self.capture_stream() as stream:
    self._app.publish(2)
    keys = stream.input_for(stream.wait_next(timeout=2), max_age=2)
    with pytest.raises(InputOutcomeUnknown):
        keys.send_key('a')
    assert self.executor.get_frame_snapshot() is None
    with pytest.raises(StreamStopped):
        keys.send_key('b')
""")
        result = wait_run(dev.runner, run['run_id'])
        assert result['state'] == 'succeeded', result
        assert not agent._worker.thread.is_alive()
    else:
        agent.input._front = Mock()  # Skip ordinary desktop focus recovery.
        with pytest.raises(protocol.InputOutcomeUnknown):
            client.call('send_key', key='a')
    assert client.call('ping')['ok']
    agent.input.keyboard.press.assert_called_once_with('a')
    agent.input.keyboard.release.assert_called_once_with('a')


def test_visible_packet_is_registered_before_writer_returns_from_notify(child_task, monkeypatch):
    from ok.child_session.stream_win32 import Win32Transport

    dev, agent = child_task
    notify = Win32Transport.notify

    def delayed(transport):
        notify(transport)
        if agent.probe.get_frame_for_probe.call_count == 2:
            dev.app.started.set()
            assert dev.app.release.wait(3)

    monkeypatch.setattr(Win32Transport, 'notify', delayed)
    with decision(dev) as (_, _, send):
        try:
            assert dev.app.started.wait(1)
            assert send('send_key', key='a')['ok']
        finally:
            dev.app.release.set()
    agent.input.send_key.assert_called_once_with(4, 'a', .02)


def test_agent_checks_sequence_timestamp_and_expiry_against_publications(child_task):
    dev, agent = child_task
    client = dev.executor.interaction.client
    with decision(dev) as (stream, packet, send):
        original = protocol.decision_request(packet, packet.capture_ns + 10**10)

        def raw(**fields):
            return client.call('stream_input', decision={**original, **fields}, action='send_key', params={'key': 'x'})

        with pytest.raises(protocol.AgentError, match='expired'):
            raw(expires_ns=packet.capture_ns + 1)
        with pytest.raises(protocol.AgentError, match='stale or unknown'):
            raw(seq=packet.seq + 1)
        dev.app.publish(3)
        newer = stream.wait_next(timeout=2)
        with pytest.raises(protocol.AgentError, match='stale or unknown'):
            raw(capture_ns=newer.capture_ns)
        assert send('send_key', key='a')['ok']  # Publication alone does not supersede a decision.
        assert raw(seq=newer.seq, capture_ns=newer.capture_ns)['ok']
        with pytest.raises(protocol.AgentError, match='stale or unknown'):
            raw()
    assert agent.input.send_key.call_args_list == [call(4, 'a', .02), call(4, 'x', .02)]


@pytest.mark.parametrize('change', ['foreground', 'pid', 'hwnd', 'size', 'rdp'])
def test_target_changed_after_preflight_before_driver_press(child_task, inputs, monkeypatch, change):
    from ok.child_session import agent_server

    dev, agent = child_task
    _, _, agent.input = inputs
    foreground, pid, state = 4, 3, 'Active'
    monkeypatch.setattr('win32gui.GetForegroundWindow', lambda: foreground)
    monkeypatch.setattr('win32process.GetWindowThreadProcessId', lambda hwnd: (0, pid))
    monkeypatch.setattr(agent_server.win_api, 'session_state', lambda session: state)
    agent.window.client_size.return_value = (17, 11)
    agent.validate_target = agent_server.Agent.validate_target.__get__(agent)

    def change_target(*_):
        nonlocal foreground, pid, state
        if change == 'foreground':
            foreground = 9
        elif change == 'pid':
            pid = 9
        elif change == 'hwnd':
            agent.window.hwnd = 9
        elif change == 'size':
            agent.window.client_size.return_value = (18, 11)
        else:
            state = 'Disconnected'

    agent.input._blocker.side_effect = change_target
    with decision(dev) as (stream, _, send):
        agent.window_info = Mock(wraps=agent.window_info)
        with pytest.raises(protocol.AgentError, match='stopped') as rejected:
            send('key_down', key='a')
        assert not isinstance(rejected.value, protocol.InputOutcomeUnknown)
        with pytest.raises(StreamStopped):
            stream.wait_next(timeout=1)
    agent.window_info.assert_called_once()
    agent.input._blocker.assert_called_once()
    agent.input.keyboard.press.assert_not_called()


@pytest.mark.parametrize('phase', ['before', 'during', 'partial'])
def test_stop_does_not_wait_for_input_and_prevents_further_effects(child_task, inputs, phase):
    dev, agent = child_task
    _, _, agent.input = inputs
    keyboard = agent.input.keyboard
    released = threading.Event()
    keyboard.release.side_effect = lambda key: released.set()

    def suspend(*_):
        dev.app.started.set()
        assert dev.app.release.wait(3)

    gate = agent.input._blocker if phase == 'before' else keyboard.press
    gate.side_effect = suspend
    with decision(dev) as (stream, _, send), ThreadPoolExecutor(2) as pool:
        if phase == 'partial':
            action = pool.submit(send, 'input_text', text='ab')
        else:
            action = pool.submit(send, 'key_down', key='a')
        try:
            assert dev.app.started.wait(1)
            pool.submit(stream.close).result(timeout=1)
            assert not agent._worker.thread.is_alive()
            keyboard.release.assert_not_called()
        finally:
            dev.app.release.set()
        if phase == 'before':
            with pytest.raises(protocol.AgentError, match='stopped'):
                action.result(timeout=1)
            keyboard.press.assert_not_called()
            keyboard.release.assert_not_called()
            return
        if phase == 'partial':
            with pytest.raises(protocol.InputOutcomeUnknown):
                action.result(timeout=1)
        else:
            assert action.result(timeout=1)['ok']
        assert released.wait(1)
        keyboard.press.assert_called_once_with('a')
        keyboard.release.assert_called_once_with('a')


@pytest.mark.parametrize('disconnect', ['input', 'control', 'stop'])
def test_disconnect_releases_only_old_holds_and_reconnect_requires_new_stream(child_task, inputs, disconnect):
    dev, agent = child_task
    _, _, device = inputs
    agent.input = device
    client = dev.executor.interaction.client
    keyboard_up, mouse_up = threading.Event(), threading.Event()
    device.keyboard.release.side_effect = lambda key: keyboard_up.set()
    device.mouse.release.side_effect = lambda button: mouse_up.set()
    with decision(dev) as (stream, packet, send):
        assert send('key_down', key='a')['ok']
        assert send('mouse_down', key='right')['ok']
        if disconnect == 'input':
            client.close()
            assert client.call('ping')['ok']
            with pytest.raises(StreamStopped, match='connection changed'):
                send('key_down', key='b')
            assert stream.status()['state'] == 'running'
        elif disconnect == 'control':
            stream._control.close()
            with pytest.raises(StreamStopped):
                stream.wait_next(timeout=2)
        else:
            stream.close()
        assert keyboard_up.wait(1) and mouse_up.wait(1)
        device.keyboard.release.assert_called_once_with('a')
        device.mouse.release.assert_called_once_with(device._mouse_module.Button.right)
    agent._worker.thread.join(1)
    assert not agent._worker.thread.is_alive()
    old = protocol.decision_request(packet, packet.capture_ns + 10**10)
    with decision(dev) as (_, current, send):
        assert current.generation != packet.generation
        assert send('key_down', key='a')['ok']
        with pytest.raises(protocol.AgentError, match='stopped or replaced'):
            client.call('stream_input', action='key_down', params={'key': 'b'}, decision=old)
        assert client.call('stream_input', action='key_up', params={'key': 'a'}, decision=old)['ok']
        device.keyboard.release.assert_called_once()
        assert send('key_up', key='a')['ok']
    assert device.keyboard.press.call_args_list == device.keyboard.release.call_args_list == [call('a'), call('a')]
