"""Deterministic host revocation races, without a desktop or a live agent."""

import io
import json
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from ok.child_session import client, protocol
from ok.child_session.stream import FramePacket, FrameStream, StaleDecision, StreamStopped
from ok.device.capture_methods.child_session import ChildSessionCaptureMethod, ChildSessionWindow
from ok.device.interaction_methods.child_session import ChildSessionInteraction
from ok.task.task import BaseTask
from ok.util.handler import ExitEvent
from test_executor_jobs import make_test_executor


class Peer:
    """One binary transport per handshake. Account separately for writes and effects."""

    def __init__(self, state):
        self.state = state
        self.reader = io.BytesIO()

    def settimeout(self, timeout):
        pass

    def makefile(self, mode):
        assert mode == 'rb'
        return self.reader

    def close(self):
        self.reader.close()

    def sendall(self, data):
        state = self.state
        state.writes.append((self, data))
        request, payload = protocol.read_message(io.BytesIO(data), allow_payload=False)
        cmd = request['cmd']
        state.received.append(cmd)
        identity = dict(state.status, instance=state.info['instance'])
        if cmd in ('hello', 'ping'):
            if cmd == 'hello':
                assert request['token'] == state.info['token'] and request['require_admin']
            reply = dict(identity, capabilities=[protocol.STREAM_CAPABILITY, protocol.STREAM_INPUT_CAPABILITY,
                                                 protocol.RELATIVE_MOUSE_CAPABILITY])
        elif cmd == 'window_info':
            state.window()
            reply = dict(identity, **state.target)
        elif cmd in ('stream_start', 'stream_stop', 'stream_status'):
            reply = dict(ok=True, state='stopped' if cmd == 'stream_stop' else 'running')
        else:
            if cmd == 'stream_input':
                protocol.parse_decision(request['decision'])
            state.effects.append(request.get('action', cmd))
            state.after_effect()
            if state.lose_reply:
                return
            reply = dict(ok=True)
        self.reader.seek(0)
        self.reader.truncate()
        if cmd in ('click', 'launch') and state.receipt is not None:
            self.reader.write(state.receipt)
            self.reader.seek(0)
            return
        self.reader.write(json.dumps(reply).encode() + b'\n')
        self.reader.seek(0)


@pytest.fixture
def wire(monkeypatch):
    import ok.child_session as package

    state = SimpleNamespace(info=dict(pid=5, port=123, token='auth', session=2, instance='first'),
                            target=dict(exists=True, foreground=True, pid=3, hwnd=4, width=17, height=11),
                            status=dict(ok=True, agent_pid=5, session=2, elevated=True,
                                        project=protocol.project_key('project')),
                            writes=[], received=[], effects=[], after_effect=Mock(), window=Mock(),
                            lose_reply=False, receipt=None, now=150)
    state.host = Mock(settings=lambda: {'elevate': True})
    monkeypatch.setattr(package, 'host', state.host, raising=False)
    monkeypatch.setattr(package, 'win_api', Mock(child_session_id=lambda: 2), raising=False)
    monkeypatch.setattr(socket, 'create_connection', lambda *args, **kwargs: Peer(state))
    monkeypatch.setattr(client.AgentClient, 'agent_info', lambda self: state.info.copy())
    monkeypatch.setattr(client, 'time', SimpleNamespace(perf_counter_ns=lambda: state.now))
    monkeypatch.setattr(FrameStream, 'create', Mock(return_value=Mock(spec=FrameStream)))
    state.agent = client.AgentClient('project')
    yield state
    state.agent.close()
    assert [protocol.parse_message_line(data)['cmd'] for _, data in state.writes] == state.received


class Pause:
    """Stop the worker on the nth visit to a system or transport boundary."""

    def __init__(self, visit=1):
        self.remaining = visit
        self.entered = threading.Event()
        self.resume = threading.Event()

    def __call__(self):
        self.remaining -= 1
        if not self.remaining:
            self.entered.set()
            assert self.resume.wait(5)

    def race(self, action, interrupt):
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(action)
            try:
                assert self.entered.wait(3)
                interrupt()
            finally:
                self.resume.set()
            return pending.exception(3)


@pytest.mark.parametrize('cmd', ['hello', 'ping', 'window_info'])
@pytest.mark.parametrize('invalid', ['missing', 'mismatch'])
def test_matching_pid_cannot_substitute_for_agent_pid(wire, cmd, invalid):
    if cmd != 'hello':
        wire.agent.call('ping')
    reply = wire.target if cmd == 'window_info' else wire.status
    reply['pid'] = wire.info['pid']
    if invalid == 'missing':
        del wire.status['agent_pid']
    else:
        wire.status['agent_pid'] += 1
    with pytest.raises(client.AgentNotReady):
        wire.agent.call('click' if cmd == 'hello' else cmd)
    assert wire.agent.connection_id is None
    assert wire.received == (['hello'] if cmd == 'hello' else ['hello', 'ping', cmd])
    assert not wire.effects


def test_window_pid_does_not_change_the_authenticated_agent(wire):
    wire.agent.call('ping')
    connection = wire.agent.connection_id
    wire.target['pid'] = 99
    window = wire.agent.call('window_info')
    assert window['pid'] == 99 and window['agent_pid'] == wire.info['pid']
    wire.agent.call('click', expected_connection=connection)
    assert wire.received == ['hello', 'ping', 'window_info', 'click']
    assert wire.effects == ['click']


@pytest.mark.parametrize('phase', ['initial', 'handshake', 'identity', 'policy', 'encode', 'ping'])
def test_revocation_before_write_or_status_publication(wire, monkeypatch, phase):
    agent = wire.agent
    if phase not in ('initial', 'handshake'):
        agent.call('ping')
    pause = Pause(2 if phase in ('handshake', 'identity', 'policy') else 3 if phase == 'ping' else 1)
    if phase == 'policy':
        monkeypatch.setattr(wire.host, 'settings', lambda: pause() or {'elevate': True})
    elif phase == 'encode':
        dumps = json.dumps

        def encode(message, **kwargs):
            if isinstance(message, dict) and message.get('cmd') == 'click':
                pause()
            return dumps(message, **kwargs)

        monkeypatch.setattr(json, 'dumps', encode)
    else:
        monkeypatch.setattr(agent, 'agent_info', lambda: pause() or wire.info.copy())

    action = Mock(side_effect=lambda: agent.call('ping' if phase == 'ping' else 'click'))
    error = pause.race(action, agent.invalidate_connection)
    action.assert_called_once_with()
    assert (wire.received.count('click'), wire.effects) == (0, [])
    assert isinstance(error, client.AgentNotReady)
    assert agent.connection_id is None
    assert agent.call('click')['ok']
    assert wire.received[-2:] == ['hello', 'click']
    assert wire.effects == ['click']


@pytest.mark.parametrize('change', ['invalidate', 'reconnect', 'instance', 'agent_pid'])
@pytest.mark.parametrize('cmd', ['launch', 'key_up', 'mouse_up'])
def test_queued_command_requires_original_connection_or_same_agent_cleanup(wire, monkeypatch, change, cmd):
    agent = wire.agent
    release = cmd in protocol.RELEASE_COMMANDS
    params = dict(key='a' if cmd == 'key_up' else 'left') if release else dict(path='app.exe')
    if release:
        agent.call(cmd.replace('_up', '_down'), **params)
    else:
        agent.call('ping')
    lock = agent._lock
    waiting = threading.Event()

    class ObservedLock:
        def __enter__(self):
            if threading.current_thread() is not threading.main_thread():
                waiting.set()
            return lock.__enter__()

        def __exit__(self, *exc):
            return lock.__exit__(*exc)

        acquire = lock.acquire
        release = lock.release

    monkeypatch.setattr(agent, '_lock', ObservedLock())

    with ThreadPoolExecutor(1) as pool:
        with lock:
            pending = pool.submit(agent.call, cmd, **params)
            assert waiting.wait(3)
            if change == 'invalidate':
                agent.invalidate_connection()
            else:
                agent.close()
                if change == 'instance':
                    wire.info['instance'] = 'second'
                elif change == 'agent_pid':
                    wire.info['pid'] = wire.status['agent_pid'] = 6
                agent.call('ping')
        error = pending.exception(3)
    replaced = change in ('instance', 'agent_pid')
    if release and not replaced:
        assert error is None and wire.received.count(cmd) == wire.effects.count(cmd) == 1
        return
    if replaced:
        assert agent.connection_id is not None
    assert cmd not in wire.received and cmd not in wire.effects
    assert isinstance(error, client.AgentNotReady)
    if not release:
        assert agent.call('launch', path='app.exe')['ok']
        assert wire.effects == ['launch']


def test_same_port_and_pid_cannot_transfer_a_pending_click(wire, monkeypatch):
    agent = wire.agent
    agent.call('ping')
    pause = Pause()
    monkeypatch.setattr(agent, 'agent_info', lambda: pause() or wire.info.copy())
    error = pause.race(lambda: agent.call('click'), lambda: wire.info.update(instance='second'))
    assert not wire.effects and 'click' not in wire.received
    assert isinstance(error, client.AgentNotReady)
    assert agent.call('ping')['instance'] == 'second'
    assert agent.call('click')['ok']
    assert wire.effects == ['click']


@pytest.mark.parametrize('change', ['window', 'control', 'input', 'stop', 'expiry'])
def test_two_connections_remain_bound_until_dispatch(wire, monkeypatch, change):
    agent = wire.agent
    with agent.start_stream() as stream:
        packet = FramePacket(stream.spec, 2, 100, 110, 120, None)
        pause = Pause()

        def check_current():
            assert agent.connection_id is not stream._control.connection_id
            monkeypatch.setattr(agent, 'agent_info', lambda: pause() or wire.info.copy())

        if change == 'window':
            wire.window.side_effect = pause
        interrupt = dict(window=agent.invalidate_connection, control=stream._control.invalidate_connection,
                         input=agent.invalidate_connection, stop=stream.close,
                         expiry=lambda: setattr(wire, 'now', 200))[change]
        error = pause.race(lambda: agent.stream_input(stream, packet, 200, 'click', {}, check_current=check_current),
                           interrupt)
        assert 'stream_input' not in wire.received and not wire.effects
        assert isinstance(error, StaleDecision if change == 'expiry' else StreamStopped)
    assert stream._closed.is_set() and not stream._heartbeat.is_alive()


@pytest.mark.parametrize('lost', [False, True])
def test_revocation_after_effect_preserves_receipt_or_unknown(wire, lost):
    agent = wire.agent
    wire.lose_reply = lost
    pause = Pause()
    wire.after_effect.side_effect = pause
    action = Mock(side_effect=lambda: agent.call('move_relative', dx=1, dy=-2))
    error = pause.race(action, agent.invalidate_connection)
    action.assert_called_once_with()
    assert wire.received == ['hello', 'move_relative']
    assert wire.effects == ['move_relative']
    assert isinstance(error, protocol.InputOutcomeUnknown) if lost else error is None


@pytest.mark.parametrize('lost', [False, True])
def test_revocation_after_native_effect_preserves_receipt_or_unknown(wire, lost):
    agent = wire.agent
    wire.lose_reply = lost
    pause = Pause()
    wire.after_effect.side_effect = pause
    interaction = ChildSessionInteraction(None, client=agent)
    action = Mock(side_effect=lambda: interaction.move_relative_native(1, -2))
    error = pause.race(action, agent.invalidate_connection)
    action.assert_called_once_with()
    assert wire.received == ['hello', 'move_relative_native']
    assert wire.effects == ['move_relative_native']
    assert isinstance(error, protocol.InputOutcomeUnknown) if lost else error is None


@pytest.mark.parametrize('down,up', [('key_down', 'key_up'), ('mouse_down', 'mouse_up')])
def test_explicit_release_after_disconnect_reauthenticates(wire, down, up):
    wire.agent.call(down, key='a')
    wire.agent.invalidate_connection()
    wire.agent.call(up, key='a')
    assert wire.received == ['hello', down, 'hello', up]
    assert wire.effects == [down, up]


def test_cancel_while_authorizing_stream_start(wire, monkeypatch):
    cancel = ExitEvent()
    pause = Pause()

    def create(spec):
        monkeypatch.setattr(client.AgentClient, 'agent_info', lambda self: pause() or wire.info.copy())
        return Mock(spec=FrameStream)

    monkeypatch.setattr(FrameStream, 'create', create)
    error = pause.race(lambda: wire.agent.start_stream(cancelled=cancel), cancel.set)
    assert isinstance(error, StreamStopped)
    assert wire.received == ['hello', 'window_info']


@pytest.mark.parametrize('change', ['pause', 'run'])
def test_real_task_loses_its_decision_during_last_identity_read(wire, monkeypatch, change):
    event = ExitEvent()
    window = ChildSessionWindow(wire.agent, event)
    capture = ChildSessionCaptureMethod(wire.agent, window, event)
    executor = make_test_executor(capture, ChildSessionInteraction(capture, window))
    executor.exit_event = event
    executor.paused = False
    task = executor.current_task = BaseTask(executor, SimpleNamespace(tr=str))
    task.running = task._enabled = True
    pause = Pause(2)  # Validate window_info, then authorize stream_input on this socket.

    def submit():
        executor.thread = threading.current_thread()
        with task.capture_stream() as stream:
            wire.now = time.perf_counter_ns()
            packet = FramePacket(stream._spec, 2, wire.now, wire.now, wire.now, np.zeros((11, 17, 3), np.uint8))
            stream._client._frames.wait_next.return_value = packet
            inputs = stream.input_for(stream.wait_next(timeout=1), max_age=10)
            wire.window.side_effect = lambda: monkeypatch.setattr(wire.agent, 'agent_info',
                                                                   lambda: pause() or wire.info.copy())
            inputs.move_relative_native(1, 2)

    interrupt = executor.pause if change == 'pause' else lambda: executor.invalidate_child_capture(capture)
    error = pause.race(submit, interrupt)
    assert 'stream_input' not in wire.received and not wire.effects
    assert isinstance(error, StreamStopped)
    assert executor._capture_stream is None and executor._frame is None


def test_encoding_failure_is_not_an_unknown_input(wire):
    with pytest.raises(protocol.AgentError) as error:
        wire.agent.call('input_text', text='\ud800')
    assert not isinstance(error.value, protocol.InputOutcomeUnknown)
    assert wire.received == ['hello']
    assert wire.agent.call('input_text', text='ok')['ok']
    assert wire.effects == ['input_text']


@pytest.mark.parametrize('connected', [False, True])
def test_revocation_before_first_action_cannot_rebind_a_decision(wire, connected):
    agent = wire.agent
    if connected:
        agent.call('ping')
    with agent.start_stream() as stream:
        packet = FramePacket(stream.spec, 2, 100, 110, 120, None)
        agent.invalidate_connection()
        agent.call('ping')
        assert stream.status()['state'] == 'running'
        with pytest.raises(StreamStopped, match='connection changed'):
            agent.stream_input(stream, packet, 200, 'click', {}, check_current=stream.check_running)
        assert 'stream_input' not in wire.received
    assert agent.call('click')['ok']
    assert wire.effects == ['click']


def test_stale_expected_connection_does_not_close_the_new_one(wire):
    agent = wire.agent
    agent.call('ping')
    old = agent.connection_id
    agent.invalidate_connection()
    agent.call('ping')
    current = agent.connection_id
    with pytest.raises(client.AgentNotReady):
        agent.call('launch', expected_connection=old)
    assert current is not None and agent.connection_id is current
    assert agent.call('click', expected_connection=current)['ok']
    assert wire.effects == ['click']


@pytest.mark.parametrize('receipt', [
    b'{"ok":true}', b'{"ok":true,"ok":true}\n', b'{"ok":true,"unknown":true}\n',
    b'{"ok":true,"error":"failed"}\n', b'{"ok":true,"len":1}\nx', b'{"ok":1}\n', b'{}\n',
])
def test_ambiguous_input_receipt_is_never_replayed(wire, receipt):
    wire.receipt = receipt
    with pytest.raises(protocol.InputOutcomeUnknown):
        wire.agent.call('click')
    assert wire.effects == ['click']
    assert wire.agent.connection_id is None


def test_explicit_rejection_is_not_an_unknown_outcome(wire):
    wire.receipt = b'{"error":"not in front"}\n'
    with pytest.raises(protocol.AgentError, match='not in front') as error:
        wire.agent.call('click')
    assert not isinstance(error.value, protocol.InputOutcomeUnknown)
    assert wire.received == ['hello', 'click']


def test_disconnect_during_window_query_discards_the_reply(wire):
    pause = Pause()
    wire.window.side_effect = pause
    error = pause.race(lambda: wire.agent.call('window_info'), wire.agent.invalidate_connection)
    assert isinstance(error, client.AgentNotReady)
    assert wire.received == ['hello', 'window_info']
    assert wire.agent.connection_id is None


@pytest.mark.parametrize('width, length', [(True, 3), (2, 3), (-1, 3)])
def test_invalid_frame_cannot_be_published(wire, monkeypatch, width, length):
    monkeypatch.setattr(wire.agent, 'request', lambda cmd: (dict(w=width, h=1), bytes(length)))
    with pytest.raises(protocol.AgentError, match='invalid child frame'):
        wire.agent.frame()
