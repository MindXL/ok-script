"""Host input routing and per-connection negotiation with in-memory replies."""

import io
import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ok.child_session import client, protocol
from ok.child_session.stream import FramePacket, StreamSpec, StreamStopped
from ok.device.interaction_methods.child_session import ChildSessionInteraction
from test_child_session_relative_mouse import INVALID_MOVES, VALID_MOVES


COMMAND = 'move_relative_native'
PARAMS = dict(dx=7, dy=-11, no_coalesce=False)
OK = dict(ok=True)
OLD = dict(OK, session=2, elevated=True)
STREAM = dict(OLD, capabilities=['frame_stream_v1', 'frame_stream_input_v1'])
NATIVE = dict(OLD, capabilities=['relative_mouse_v1'])
BOTH = dict(OLD, capabilities=STREAM['capabilities'] + NATIVE['capabilities'])
WINDOW = dict(exists=True, foreground=True, session=2, elevated=True, pid=3, hwnd=4, width=17, height=11)
PACKET = FramePacket(StreamSpec(2, 3, 4, 17, 11), 2, 100, 110, 120, None)
DECISION = protocol.decision_request(PACKET, 200)


@pytest.fixture
def host(monkeypatch):
    import ok.child_session as package
    monkeypatch.setattr(package, 'host', Mock(settings=lambda: {'elevate': True}), raising=False)
    monkeypatch.setattr(package, 'win_api', Mock(child_session_id=lambda: 2), raising=False)
    sockets = []

    def queue(*replies):
        sock = Mock(requests=[])
        sock.makefile.return_value = io.BytesIO(b''.join(json.dumps(r).encode() + b'\n' for r in replies))
        sock.sendall.side_effect = lambda data: sock.requests.append(json.loads(data))
        sockets.append(sock)
        return sock

    monkeypatch.setattr(client.socket, 'create_connection', lambda *args, **kwargs: sockets.pop(0))
    monkeypatch.setattr(client, 'time', SimpleNamespace(perf_counter_ns=lambda: 150))
    agent = client.AgentClient('project')
    agent.agent_info = Mock(return_value=dict(pid=5, port=123, session=2, token='auth'))
    control = SimpleNamespace(_agent=client._AgentIdentity(5, 123, 'auth', 2, True, None), _hello=BOTH,
                              connection_id=object())
    stream = SimpleNamespace(spec=PACKET.spec, _control=control, _input_socket=None, _input_origin=None,
                             _input_revoked=False, _connection_id=control.connection_id,
                             _closed=threading.Event(), _frames=Mock())
    check = Mock()

    def submit(action, **params):
        return agent.stream_input(stream, PACKET, 200, action, params, check_current=check)

    ordinary = ChildSessionInteraction(None, client=agent)
    bound = ChildSessionInteraction(None, client=agent, bound_call=submit)
    yield SimpleNamespace(agent=agent, queue=queue, stream=stream, check=check, ordinary=ordinary, bound=bound)
    agent.close()


@pytest.mark.parametrize('dx, dy, no_coalesce', VALID_MOVES)
def test_both_routes_preserve_exact_parameters(host, dx, dy, no_coalesce):
    sock = host.queue(BOTH, OK, WINDOW, OK)
    params = dict(dx=dx, dy=dy, no_coalesce=no_coalesce)
    assert host.ordinary.move_relative_native(**params) is None
    assert host.bound.move_relative_native(**params) is None
    assert sock.requests == [
        dict(cmd='hello', version=1, token='auth', require_admin=True),
        dict(cmd=COMMAND, **params), dict(cmd='window_info'),
        dict(cmd='stream_input', decision=DECISION, action=COMMAND, params=params),
    ]
    host.check.assert_called_once_with()
    assert host.stream._input_socket is sock


@pytest.mark.parametrize('dx, dy, no_coalesce', INVALID_MOVES)
def test_reject_before_dispatch_or_connection(host, dx, dy, no_coalesce):
    params = dict(dx=dx, dy=dy, no_coalesce=no_coalesce)
    for interaction in (host.ordinary, host.bound):
        interaction._call = Mock()
        with pytest.raises(ValueError):
            interaction.move_relative_native(**params)
        interaction._call.assert_not_called()
    with pytest.raises(ValueError):
        host.agent.call(COMMAND, **params)
    with pytest.raises(ValueError):
        host.agent.request('stream_input', action=COMMAND, params=params, decision=DECISION)
    with pytest.raises(ValueError):
        host.agent.stream_input(host.stream, PACKET, 200, COMMAND, params, check_current=host.check)
    host.agent.agent_info.assert_not_called()


def test_default_is_keyword_only_and_always_on_wire(host):
    with pytest.raises(TypeError):
        host.ordinary.move_relative_native(7, -11, True)
    with pytest.raises(ValueError):
        host.agent.call(COMMAND, dx=7, dy=-11)
    with pytest.raises(ValueError):
        host.agent.request('stream_input', action=COMMAND, decision=DECISION)
    sock = host.queue(NATIVE, OK)
    host.ordinary.move_relative_native(7, -11)
    assert sock.requests[1:] == [dict(cmd=COMMAND, **PARAMS)]


@pytest.mark.parametrize('hello', [OLD, STREAM, dict(NATIVE, ok=False), dict(OLD, capabilities='relative_mouse_v1'),
                                   dict(OLD, capabilities={'relative_mouse_v1': True})])
def test_missing_or_malformed_hello_does_not_fall_back_or_disable_legacy_input(host, hello):
    if not hello['ok']:
        rejected = host.queue(hello)
        with pytest.raises(client.AgentNotReady, match='invalid'):
            host.ordinary.move_relative_native(7, -11)
        assert [req['cmd'] for req in rejected.requests] == ['hello']
        rejected.close.assert_called_once_with()
        sock = host.queue(OLD, dict(error='legacy error'))
    else:
        sock = host.queue(hello, dict(error='legacy error'))
        with pytest.raises(protocol.AgentError, match='relative_mouse_v1'):
            host.ordinary.move_relative_native(7, -11)
    host.ordinary.move_relative(1.5, -2.5)
    assert sock.requests[1:] == [dict(cmd='move_relative', dx=1, dy=-2)]


@pytest.mark.parametrize('hello', [OLD, STREAM, NATIVE])
def test_both_bound_entry_points_require_both_capabilities_on_input_socket(host, hello):
    sock = host.queue(hello)
    with pytest.raises(protocol.AgentError, match='does not support'):
        host.bound.move_relative_native(7, -11)
    with pytest.raises(protocol.AgentError, match='does not support'):
        host.agent.request('stream_input', action=COMMAND, decision=DECISION, params=PARAMS)
    assert [req['cmd'] for req in sock.requests] == ['hello']
    assert host.stream._input_socket is None


def test_reconnect_replaces_capabilities_and_ping_cannot_override_hello(host):
    first = host.queue(NATIVE, OLD, OK)
    second = host.queue(OLD, BOTH)
    replacement = host.queue(BOTH)
    third = host.queue(BOTH, OK)
    assert host.agent.call('ping') == OLD
    host.ordinary.move_relative_native(7, -11)
    host.agent.close()
    assert host.agent.call('ping') == BOTH
    with pytest.raises(protocol.AgentError, match='relative_mouse_v1'):
        host.agent.call(COMMAND, **PARAMS)
    host.agent.agent_info.return_value['token'] = 'replacement'
    with pytest.raises(client.AgentNotReady, match='connection changed'):
        host.agent.request('stream_input', action=COMMAND, params=PARAMS, decision=DECISION)
    assert [r['cmd'] for r in replacement.requests] == ['hello']
    assert host.agent.request('stream_input', action=COMMAND, params=PARAMS, decision=DECISION) == (OK, b'')
    assert [r['cmd'] for r in first.requests] == ['hello', 'ping', COMMAND]
    assert [r['cmd'] for r in second.requests] == ['hello', 'ping']
    assert [r['cmd'] for r in third.requests] == ['hello', 'stream_input']
    second.close.assert_called_once_with()


def test_reentrant_reconnect_invalidates_preflight(host):
    first = host.queue(BOTH, WINDOW)
    second = host.queue(OLD, OLD)

    def reconnect():
        host.agent.close()
        host.agent.call('ping')

    host.check.side_effect = reconnect
    with pytest.raises(StreamStopped, match='connection changed'):
        host.bound.move_relative_native(7, -11)
    assert [r['cmd'] for r in first.requests] == ['hello', 'window_info']
    assert [r['cmd'] for r in second.requests] == ['hello', 'ping']
    assert host.stream._input_socket is None


def test_bound_submission_uses_validated_snapshot(host):
    sock = host.queue(BOTH, WINDOW, OK)
    params = PARAMS.copy()
    host.agent.stream_input(host.stream, PACKET, 200, COMMAND, params, check_current=params.clear)
    assert sock.requests[-1]['params'] == PARAMS


@pytest.mark.parametrize('route', ['ordinary', 'bound'])
@pytest.mark.parametrize('reply', [
    dict(error='SendInput failed (WinError 0)'), dict(unknown=True, error='driver failed'),
    dict(ok=True, error='conflict'), dict(ok=True, len=1 << 63), {},
])
def test_failures_propagate_without_replay(host, route, reply):
    sock = host.queue(BOTH, WINDOW, reply) if route == 'bound' else host.queue(BOTH, reply)
    with pytest.raises(protocol.AgentError) as raised:
        getattr(host, route).move_relative_native(7, -11)
    if set(reply) == {'error'}:
        assert type(raised.value) is protocol.AgentError
        assert str(raised.value) == reply['error']
        sock.close.assert_not_called()
    else:
        assert isinstance(raised.value, protocol.InputOutcomeUnknown)
        assert host.agent._sock is host.agent._hello is None
        sock.close.assert_called_once_with()
    commands = [req['cmd'] for req in sock.requests]
    assert commands == (['hello', 'window_info', 'stream_input'] if route == 'bound' else ['hello', COMMAND])
