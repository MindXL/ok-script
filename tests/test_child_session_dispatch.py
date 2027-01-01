"""Deterministic host revocation races, without a desktop or a live agent."""

import io
import json
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ok.child_session import client, protocol
from ok.child_session.stream import FramePacket, FrameStream, StaleDecision, StreamStopped
from ok.device.interaction_methods.child_session import ChildSessionInteraction
from ok.util.handler import ExitEvent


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
        identity = dict(ok=True, pid=5, instance=state.info['instance'], session=2, elevated=True,
                        project=protocol.project_key('project'))
        if cmd in ('hello', 'ping'):
            if cmd == 'hello':
                assert request['token'] == state.info['token'] and request['require_admin']
            reply = dict(identity, capabilities=[protocol.STREAM_CAPABILITY, protocol.STREAM_INPUT_CAPABILITY,
                                                 protocol.RELATIVE_MOUSE_CAPABILITY])
        elif cmd == 'window_info':
            state.window()
            reply = dict(identity, exists=True, foreground=True, target_pid=3, hwnd=4, width=17, height=11)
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
        self.reader.write(json.dumps(reply).encode() + b'\n')
        self.reader.seek(0)


@pytest.fixture
def wire(monkeypatch):
    import ok.child_session as package

    state = SimpleNamespace(info=dict(pid=5, port=123, token='auth', session=2, instance='first'),
                            writes=[], received=[], effects=[], after_effect=Mock(), window=Mock(),
                            lose_reply=False, now=150)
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


@pytest.mark.parametrize('replace', [False, True])
def test_queued_launch_cannot_move_to_another_connection(wire, monkeypatch, replace):
    agent = wire.agent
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
            pending = pool.submit(agent.call, 'launch', path='app.exe')
            assert waiting.wait(3)
            if replace:
                agent.close()
                agent.call('ping')
            else:
                agent.invalidate_connection()
        error = pending.exception(3)
    assert 'launch' not in wire.received and not wire.effects
    assert isinstance(error, client.AgentNotReady)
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
