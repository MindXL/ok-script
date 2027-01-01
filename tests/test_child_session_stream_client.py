import json
import socket
import threading
from unittest.mock import Mock

import pytest

from ok.child_session import client, protocol
from ok.child_session.stream import FramePacket, FrameStream, StreamError, StreamSpec, StreamStopped
from ok.util.handler import ExitEvent

HELLO = dict(session=2, elevated=True, ok=True, capabilities=['frame_stream_v1'])
WINDOW = dict(session=2, elevated=True, exists=True, foreground=True, pid=42, hwnd=17, width=3, height=1)
STARTED = dict(ok=True, state='starting')
RUNNING = dict(ok=True, state='running', seq=4, error_type=None, empty_frames=1)
STOPPED = dict(ok=True, state='stopped')


def test_wire_contract_round_trip():
    spec = StreamSpec(2, 42, 17, 3, 1, bytes(range(16)))
    request = json.loads(json.dumps(protocol.stream_request(spec)))
    assert request == dict(session_id=2, pid=42, hwnd=17, width=3, height=1, layout=1,
                           capacity=105, generation='000102030405060708090a0b0c0d0e0f')
    assert protocol.parse_stream_request(request) == spec


@pytest.mark.parametrize('key,value', [
    ('layout', True), ('layout', 2), ('capacity', 106), ('capacity', 105.0),
    ('pid', False), ('hwnd', None), ('width', -1), ('height', 20),
    ('generation', None), ('generation', '00' * 15), ('generation', 'zz' * 16),
])
def test_wire_contract_rejects_invalid_fields(key, value):
    req = protocol.stream_request(StreamSpec(2, 42, 17, 3, 1))
    req[key] = value
    with pytest.raises(ValueError):
        protocol.parse_stream_request(req)


def test_decision_contract_binds_stream_sequence_and_absolute_age():
    spec = StreamSpec(2, 42, 17, 3, 1)
    packet = FramePacket(spec, 5, 100, 110, 120, Mock())
    request = json.loads(json.dumps(protocol.decision_request(packet, 200)))
    assert protocol.parse_decision(request) == (spec, 5, 100, 200)
    for bad in (None, {}, {'seq': False}, {'seq': 0}, {'seq': 1 << 64}, {'capture_ns': -1},
                {'expires_ns': 100}, {'expires_ns': 101.0}, {'hwnd': 0}, {'generation': 'invalid'}):
        with pytest.raises(ValueError):
            protocol.parse_decision({**request, **bad} if bad else bad)


@pytest.fixture
def peer(monkeypatch):
    """Queue wire replies and inspect the actual requests after client close."""
    import ok.child_session as package
    monkeypatch.setattr(package, 'host', Mock(settings=lambda: {'elevate': True}), raising=False)
    monkeypatch.setattr(package, 'win_api', Mock(child_session_id=lambda: 2), raising=False)
    connections = []

    def queue(*replies, eof=False):
        local, remote = socket.socketpair()
        connections.append((local, remote))
        remote.settimeout(2)
        for reply in replies:
            if isinstance(reply, bytes):
                remote.sendall(reply)
            elif isinstance(reply, tuple):
                protocol.send_message(remote, *reply)
            else:
                protocol.send_message(remote, reply)
        if eof:
            remote.shutdown(socket.SHUT_WR)
        return lambda: [json.loads(line) for line in remote.makefile('rb')]

    connect = Mock(side_effect=(pair[0] for pair in connections))
    monkeypatch.setattr(socket, 'create_connection', connect)
    monkeypatch.setattr(client.AgentClient, 'agent_info', lambda self: dict(port=123, pid=5, session=2, token='auth'))
    frames = Mock(spec=FrameStream)
    monkeypatch.setattr(FrameStream, 'create', Mock(return_value=frames))
    yield queue, frames, connect
    for pair in connections:
        for sock in pair:
            sock.close()


def test_old_agent_still_supports_native_frame(peer):
    queue, _, connect = peer
    control = queue(dict(session=2, elevated=True, ok=True))
    native = queue(dict(session=2, elevated=True, ok=True), (dict(w=1, h=1), bytes([2, 3, 4])))
    agent = client.AgentClient('project')
    with pytest.raises(protocol.AgentError, match='does not support'):
        agent.start_stream()
    FrameStream.create.assert_not_called()
    assert agent.frame().tolist() == [[[2, 3, 4]]]
    agent.close()
    assert [r['cmd'] for r in control()] == ['hello']
    assert [r['cmd'] for r in native()] == ['hello', 'frame']
    assert connect.call_count == 2


@pytest.fixture
def streaming_agent(peer, monkeypatch):
    """Advertise distinct agent and window PIDs on both authenticated sockets."""
    from ok.child_session import host

    state = dict(port=123, pid=5, session=2, token='auth', instance='original')
    policy = {'elevate': True}
    monkeypatch.setattr(host, 'settings', lambda: policy.copy())
    monkeypatch.setattr(client.AgentClient, 'agent_info', lambda self: state.copy())
    monkeypatch.setattr(client.time, 'perf_counter_ns', lambda: 150)
    identity = dict(agent_pid=5, project=protocol.project_key('project'), instance='original')
    hello = dict(HELLO, **identity, capabilities=[protocol.STREAM_CAPABILITY, protocol.STREAM_INPUT_CAPABILITY,
                                                 protocol.RELATIVE_MOUSE_CAPABILITY])
    window = dict(WINDOW, **identity)
    agent = client.AgentClient('project')
    try:
        yield agent, hello, window, state, policy
    finally:
        agent.close()


@pytest.fixture
def legacy_streaming_agent(streaming_agent):
    agent, hello, window, *_ = streaming_agent
    hello.update(version=1, retire_idle=True, pid=hello.pop('agent_pid'))
    window['target_pid'] = window['pid']
    window['pid'] = window.pop('agent_pid')
    return agent, hello, window


def test_explicit_hello_normalizes_legacy_pid_without_replacing_handshake(peer, legacy_streaming_agent):
    queue, _, connect = peer
    agent, hello, window = legacy_streaming_agent
    requests = queue(hello, dict(hello, capabilities=[]), hello, window)
    reply = agent.call('hello')
    assert reply['agent_pid'] == 5 and 'pid' not in reply
    assert reply['capabilities'] == [] and agent._supports(protocol.STREAM_CAPABILITY)
    connection = agent.connection_id
    assert agent.call('ping', expected_connection=connection)['agent_pid'] == 5
    assert agent.call('window_info', expected_connection=connection)['pid'] == 42
    agent.close()
    assert connect.call_count == 1
    assert [r['cmd'] for r in requests()] == ['hello', 'hello', 'ping', 'window_info']


@pytest.mark.parametrize('invalid', ['wrong_pid', 'missing_pid', 'layout_change'])
def test_explicit_hello_rejects_changed_legacy_identity(peer, legacy_streaming_agent, invalid):
    queue, _, _ = peer
    agent, hello, _ = legacy_streaming_agent
    reply = hello.copy()
    if invalid == 'wrong_pid':
        reply['pid'] += 1
    elif invalid == 'missing_pid':
        del reply['pid']
    else:
        reply['agent_pid'] = reply.pop('pid')
    requests = queue(hello, reply)
    with pytest.raises(client.AgentNotReady):
        agent.call('hello')
    assert agent.connection_id is None
    assert [r['cmd'] for r in requests()] == ['hello', 'hello']


def test_explicit_hello_cannot_switch_current_connection_to_legacy_pid_layout(peer, streaming_agent):
    queue, _, _ = peer
    agent, hello, *_ = streaming_agent
    legacy = dict(hello, version=1, retire_idle=True)
    legacy['pid'] = legacy.pop('agent_pid')
    queue(hello, hello, legacy)
    assert agent.call('hello')['agent_pid'] == 5
    with pytest.raises(client.AgentNotReady):
        agent.call('hello')
    assert agent.connection_id is None


def test_legacy_pid_layout_is_normalized_on_both_sockets(peer, legacy_streaming_agent):
    queue, _, _ = peer
    agent, hello, window = legacy_streaming_agent
    business = queue(hello, hello, window, window, dict(ok=True))
    control = queue(hello, window, STARTED, STOPPED)
    ping = agent.call('ping')
    assert ping['agent_pid'] == 5 and 'pid' not in ping
    info = agent.call('window_info')
    assert (info['agent_pid'], info['pid']) == (5, 42) and 'target_pid' not in info
    with agent.start_stream() as stream:
        assert stream.spec.pid == 42
        packet = FramePacket(stream.spec, 1, 100, 110, 120, Mock())
        agent.stream_input(stream, packet, 200, 'click', {}, check_current=Mock())
    agent.close()
    assert control()[2]['pid'] == business()[-1]['decision']['pid'] == 42


@pytest.mark.parametrize('change', ['missing', 'agent', 'layout'])
def test_legacy_stream_never_uses_the_agent_as_a_missing_target(peer, legacy_streaming_agent, change):
    queue, _, _ = peer
    agent, hello, window = legacy_streaming_agent
    if change == 'missing':
        del window['target_pid']
    elif change == 'agent':
        window['pid'] = 6
    else:
        window['agent_pid'] = window['pid']
    requests = queue(hello, window, eof=True)
    with pytest.raises(protocol.AgentError):
        agent.start_stream()
    FrameStream.create.assert_not_called()
    assert [r['cmd'] for r in requests()] == ['hello', 'window_info']


def test_reconnect_discards_legacy_layout_and_rejects_midstream_downgrade(peer, legacy_streaming_agent):
    queue, _, _ = peer
    agent, hello, window = legacy_streaming_agent
    queue(hello, hello)
    agent.call('ping')
    agent.close()
    current = dict(hello)
    current['agent_pid'] = current.pop('pid')
    requests = queue(current, current, window)
    assert agent.call('ping')['agent_pid'] == 5
    with pytest.raises(client.AgentNotReady):
        agent.call('window_info')
    assert agent.connection_id is None
    assert [r['cmd'] for r in requests()] == ['hello', 'ping', 'window_info']


def test_pre_instance_window_pid_requires_stream_capability(peer):
    queue, _, _ = peer
    requests = queue(dict(HELLO, capabilities=[]), WINDOW)
    agent = client.AgentClient('project')
    with pytest.raises(client.AgentNotReady):
        agent.call('window_info')
    assert agent.connection_id is None
    assert [r['cmd'] for r in requests()] == ['hello', 'window_info']


@pytest.mark.parametrize('entry', ['frame', 'start', 'recover', 'stream_start', 'stream_input',
                                   'stream_stop', 'move_relative_native'])
def test_admin_requirement_blocks_extension_commands_before_dispatch(peer, streaming_agent, entry):
    queue, _, _ = peer
    agent, hello, *_ = streaming_agent
    requests = queue(dict(hello, elevated=False), eof=True)
    spec = StreamSpec(2, 42, 17, 3, 1)
    packet = FramePacket(spec, 1, 100, 110, 120, Mock())
    with pytest.raises(protocol.AgentError):
        if entry == 'frame':
            agent.frame()
        elif entry == 'start':
            agent.start_stream()
        elif entry == 'recover':
            agent.recover_frame(spec)
        elif entry == 'stream_start':
            agent.call(entry, **protocol.stream_request(spec))
        elif entry == 'stream_stop':
            agent.call(entry, generation=spec.generation.hex())
        elif entry == 'stream_input':
            agent.call(entry, decision=protocol.decision_request(packet, 200), action='click', params={})
        else:
            agent.call(entry, dx=1, dy=-2, no_coalesce=True)
    assert [r['cmd'] for r in requests()] == ['hello']
    assert agent.connection_id is agent._hello is None


@pytest.mark.parametrize('require_admin,elevated', [(True, True), (False, True), (False, False)])
def test_bound_input_accepts_two_connections_to_one_instance(peer, streaming_agent, require_admin, elevated):
    queue, _, _ = peer
    agent, hello, window, _, policy = streaming_agent
    policy['elevate'] = require_admin
    hello['elevated'] = window['elevated'] = elevated
    control = queue(hello, window, STARTED, STOPPED)
    business = queue(hello, window, dict(ok=True))
    with agent.start_stream() as stream:
        packet = FramePacket(stream.spec, 1, 100, 110, 120, Mock())
        agent.stream_input(stream, packet, 200, 'click', {}, check_current=Mock())
        assert agent.connection_id is not stream._control.connection_id
    agent.close()
    assert control()[2]['pid'] == business()[2]['decision']['pid'] == 42


@pytest.mark.parametrize('phase', ['start', 'input'])
@pytest.mark.parametrize('change', [dict(elevated=False), dict(project='other'), dict(instance='other'), dict(agent_pid=7)],
                         ids=['elevation', 'project', 'instance', 'agent-pid'])
def test_contradictory_window_identity_blocks_stream_dispatch(peer, streaming_agent, phase, change):
    queue, _, _ = peer
    agent, hello, window, *_ = streaming_agent
    invalid = dict(window, **change)
    if phase == 'start':
        requests = queue(hello, invalid, STARTED, STOPPED)
    else:
        queue(hello, window, STARTED, STOPPED)
        requests = queue(hello, invalid, dict(ok=True))
    with pytest.raises((protocol.AgentError, StreamStopped)):
        with agent.start_stream() as stream:
            if phase == 'input':
                packet = FramePacket(stream.spec, 1, 100, 110, 120, Mock())
                agent.stream_input(stream, packet, 200, 'click', {}, check_current=Mock())
    agent.close()
    assert [r['cmd'] for r in requests()] == ['hello', 'window_info']


@pytest.mark.parametrize('change', ['token', 'instance', 'session', 'elevation'])
def test_recheck_identity_after_task_guard_before_native_input(peer, streaming_agent, monkeypatch, change):
    from ok.child_session import win_api

    queue, _, _ = peer
    agent, hello, window, state, policy = streaming_agent
    if change == 'elevation':
        policy['elevate'] = hello['elevated'] = window['elevated'] = False
    queue(hello, window, STARTED, STOPPED)
    business = queue(hello, window, dict(ok=True))

    def check_current():
        if change == 'elevation':
            policy['elevate'] = True
        elif change == 'session':
            monkeypatch.setattr(win_api, 'child_session_id', lambda: 3)
        else:
            state[change] = 'replacement'

    with agent.start_stream() as stream:
        packet = FramePacket(stream.spec, 1, 100, 110, 120, Mock())
        with pytest.raises((protocol.AgentError, StreamStopped)):
            agent.stream_input(stream, packet, 200, 'move_relative_native',
                               dict(dx=1, dy=-2, no_coalesce=True), check_current=check_current)
    agent.close()
    assert [r['cmd'] for r in business()] == ['hello', 'window_info']


@pytest.mark.parametrize('phase', ['mapping', 'first_frame', 'heartbeat'])
def test_control_connection_cannot_keep_an_ordinary_stream_after_policy_change(peer, streaming_agent, phase):
    queue, frames, connect = peer
    agent, hello, window, _, policy = streaming_agent
    policy['elevate'] = hello['elevated'] = window['elevated'] = False
    requests = queue(hello, window, STARTED, *([RUNNING] if phase == 'heartbeat' else []), STOPPED)
    invalidated = Mock()

    def require_admin(*args, **kwargs):
        policy['elevate'] = True
        return frames

    if phase == 'mapping':
        FrameStream.create.side_effect = require_admin
    elif phase == 'first_frame':
        frames.wait_next.side_effect = require_admin
    with pytest.raises((protocol.AgentError, StreamStopped)):
        with agent.start_stream(on_invalidated=invalidated) as stream:
            if phase == 'heartbeat':
                require_admin()
                stream.status()
                stream.check_running()
    invalidated.assert_called_once_with()
    frames.close.assert_called()
    assert connect.call_count == 1
    if phase == 'mapping':
        assert [r['cmd'] for r in requests()] == ['hello', 'window_info']


def test_direct_bound_click_requires_input_capability_on_business_socket(peer):
    queue, _, _ = peer
    requests = queue(HELLO, dict(ok=True))
    agent = client.AgentClient('project')
    packet = FramePacket(StreamSpec(2, 42, 17, 3, 1), 1, 100, 110, 120, Mock())
    try:
        with pytest.raises(protocol.AgentError):
            agent.call('stream_input', action='click', params={}, decision=protocol.decision_request(packet, 200))
    finally:
        agent.close()
    assert [r['cmd'] for r in requests()] == ['hello']


@pytest.mark.parametrize('capabilities', [None, 'frame_stream_v1', {'frame_stream_v1': True}, ['frame_stream_v1', 1]])
def test_malformed_stream_capability_cannot_open_control_or_recovery(peer, capabilities):
    queue, _, _ = peer
    hello = dict(HELLO, capabilities=capabilities)
    control = queue(hello, eof=True)
    business = queue(hello, eof=True)
    agent = client.AgentClient('project')
    try:
        with pytest.raises(protocol.AgentError, match='does not support'):
            agent.start_stream()
        with pytest.raises(protocol.AgentError, match='does not support'):
            agent.recover_frame(StreamSpec(2, 42, 17, 3, 1))
    finally:
        agent.close()
    assert [r['cmd'] for r in control()] == [r['cmd'] for r in business()] == ['hello']


@pytest.mark.parametrize('change', ['token', 'instance', 'project', None])
def test_recovery_pins_source_but_allows_fresh_socket(peer, streaming_agent, change):
    queue, _, _ = peer
    owner, hello, window, state, _ = streaming_agent
    queue(hello, window, STARTED, STOPPED)
    with owner.start_stream() as stream:
        spec = stream.spec
    if change in ('token', 'instance'):
        state[change] = 'replacement'
        hello['instance'] = state['instance']
    project = 'other' if change == 'project' else 'project'
    hello['project'] = protocol.project_key(project)
    reader = client.AgentClient(project)
    requests = queue(hello, (dict(ok=True, w=3, h=1), bytes(range(9))))
    try:
        if change:
            with pytest.raises(client.AgentNotReady):
                reader.recover_frame(spec)
        else:
            assert reader.recover_frame(spec).tobytes() == bytes(range(9))
    finally:
        reader.close()
    sent = requests()
    assert [r['cmd'] for r in sent] == (['hello'] if change else ['hello', 'stream_recover_frame'])
    if not change:
        assert sent[1] == dict(cmd='stream_recover_frame', **protocol.stream_request(spec))


@pytest.mark.parametrize('read', ['latest', 'wait_next'])
def test_source_change_during_read_discards_packet_and_permanently_revokes_stream(peer, streaming_agent, read):
    queue, frames, _ = peer
    owner, hello, window, state, _ = streaming_agent
    control = queue(hello, window, STARTED)
    invalidated = Mock()
    with owner.start_stream(on_invalidated=invalidated) as stream:
        def replace(*args, **kwargs):
            state['token'] = 'replacement'
            return FramePacket(stream.spec, 2, 100, 110, 120, Mock())

        getattr(frames, read).side_effect = replace
        with pytest.raises(StreamStopped):
            stream.latest() if read == 'latest' else stream.wait_next(timeout=1)
        state['token'] = 'auth'
        with pytest.raises(StreamStopped):
            stream.check_running()
        invalidated.assert_called_once_with()
    assert [r['cmd'] for r in control()] == ['hello', 'window_info', 'stream_start']


def test_control_reconnect_during_input_guard_cannot_inherit_the_generation(peer, streaming_agent):
    queue, _, _ = peer
    agent, hello, window, *_ = streaming_agent
    queue(hello, window, STARTED)
    business = queue(hello, window, dict(ok=True))
    replacement = queue(hello, hello, STOPPED)
    with agent.start_stream() as stream:
        def reconnect():
            stream._control.close()
            stream._control.call('ping')

        packet = FramePacket(stream.spec, 1, 100, 110, 120, Mock())
        with pytest.raises(StreamStopped):
            agent.stream_input(stream, packet, 200, 'click', {}, check_current=reconnect)
    agent.close()
    assert [r['cmd'] for r in business()] == ['hello', 'window_info']
    assert [r['cmd'] for r in replacement()] == ['hello', 'ping']


@pytest.mark.parametrize('cmd', ['launch', 'stream_start', 'stream_stop'])
@pytest.mark.parametrize('reply', [dict(ok=True, unknown=True), dict(ok=True, error='conflict'), {}])
def test_unconfirmed_side_effect_closes_socket_without_replay(peer, cmd, reply):
    queue, _, connect = peer
    requests = queue(HELLO, reply, eof=True)
    agent = client.AgentClient('project')
    spec = StreamSpec(2, 42, 17, 3, 1)
    args = {'launch': dict(path='app.exe'), 'stream_start': protocol.stream_request(spec),
            'stream_stop': dict(generation=spec.generation.hex())}
    with pytest.raises(protocol.AgentError):
        agent.call(cmd, **args[cmd])
    assert agent.connection_id is None
    assert connect.call_count == 1
    assert [r['cmd'] for r in requests()] == ['hello', cmd]


def test_oversize_frame_rejected_before_reading_payload():
    reader = Mock()
    reader.readline.return_value = b'{"w":1,"h":1,"len":9223372036854775808}\n'
    with pytest.raises(ValueError, match='payload length'):
        protocol.read_message(reader)
    reader.read.assert_not_called()


@pytest.mark.parametrize('reply', [
    {'ok': True, 'error': 'rejected'}, {'error': True}, {'ok': True, 'unknown': []},
    ({'ok': True}, b'unexpected'), {'ok': 1}, {'ok': True, 'unknown': True}, {},
])
def test_invalid_input_ack_is_unknown_without_replay(peer, reply):
    queue, _, connect = peer
    requests = queue(HELLO, reply)
    agent = client.AgentClient('project')
    with pytest.raises(protocol.InputOutcomeUnknown):
        agent.call('send_key', key='a')
    assert connect.call_count == 1
    assert [r['cmd'] for r in requests()] == ['hello', 'send_key']


@pytest.mark.parametrize('wire', [
    b'{"ok":true}',  # EOF before the line terminator, despite syntactically valid JSON.
    b'{"ok":false,"ok":true}\n',
    b'{"unknown":true,"unknown":false,"ok":true}\n',
    b'{"ok":true,"len":9223372036854775808}\n',
])
def test_incomplete_or_conflicting_native_ack_closes_input(peer, wire):
    queue, _, connect = peer
    requests = queue(dict(HELLO, capabilities=['relative_mouse_v1']), wire, eof=True)
    agent = client.AgentClient('project')
    with pytest.raises(protocol.InputOutcomeUnknown):
        agent.call('move_relative_native', dx=1, dy=-1, no_coalesce=False)
    assert agent._sock is agent._hello is None
    assert connect.call_count == 1
    assert [r['cmd'] for r in requests()] == ['hello', 'move_relative_native']


def test_legacy_foreground_false_is_a_valid_ack(peer):
    queue, _, _ = peer
    queue(HELLO, {'ok': False})
    agent = client.AgentClient('project')
    assert agent.call('front') == {'ok': False}
    agent.close()


@pytest.mark.parametrize('invalid', [dict(session=3), dict(foreground=False), dict(pid=None), dict(width=0)])
def test_validate_target_before_creating_mapping(peer, invalid):
    queue, _, _ = peer
    requests = queue(HELLO, {**WINDOW, **invalid})
    with pytest.raises(protocol.AgentError):
        client.AgentClient('project').start_stream()
    assert [r['cmd'] for r in requests()] == ['hello', 'window_info']
    FrameStream.create.assert_not_called()


def test_dedicated_authenticated_connection_and_idempotent_close(peer):
    queue, frames, _ = peer
    requests = queue(HELLO, WINDOW, STARTED, RUNNING, STOPPED)
    native = queue(HELLO, dict(ok=True, session=2, elevated=True))
    agent = client.AgentClient('project')
    with agent.start_stream(first_frame_timeout=1) as stream:
        frames.wait_next.assert_called_once_with(None, None, timeout=1)
        assert stream.status() == RUNNING
        assert stream.wait_next(2, 3, timeout=0) is frames.wait_next.return_value
        assert stream.latest() is frames.latest.return_value
        assert agent.call('ping')['ok']
    stream.close()
    agent.close()
    assert [r['cmd'] for r in native()] == ['hello', 'ping']
    assert requests() == [
        dict(cmd='hello', token='auth', version=1, require_admin=True), dict(cmd='window_info'),
        dict(cmd='stream_start', **protocol.stream_request(stream.spec)),
        dict(cmd='stream_status', generation=stream.spec.generation.hex()),
        dict(cmd='stream_stop', generation=stream.spec.generation.hex()),
    ]


@pytest.mark.parametrize('changed', [None, {'foreground': False}, {'session': 3}, {'pid': 99},
                                     {'hwnd': 10}, {'width': 4}, {'height': 4}, {'exists': False}])
def test_preflight_fails_closed_without_forwarding_to_legacy_input(peer, changed):
    queue, _, _ = peer
    hello = dict(HELLO, capabilities=[protocol.STREAM_CAPABILITY, protocol.STREAM_INPUT_CAPABILITY])
    queue(hello, WINDOW, STARTED, STOPPED)
    requests = queue(hello, dict(WINDOW, **changed)) if changed else queue(HELLO)
    client_socket = client.AgentClient('project')
    with client_socket.start_stream() as stream:
        packet = FramePacket(stream.spec, 2, 100, 110, 120, Mock())
        with pytest.raises(StreamStopped if changed else protocol.AgentError):
            client_socket.stream_input(stream, packet, 200, 'click', {}, check_current=Mock())
    client_socket.close()
    assert [r['cmd'] for r in requests()] == (['hello', 'window_info'] if changed else ['hello'])


def test_agent_replacement_with_same_pid_and_port_is_not_the_same_instance(peer, monkeypatch):
    queue, _, _ = peer
    hello = dict(HELLO, capabilities=[protocol.STREAM_CAPABILITY, protocol.STREAM_INPUT_CAPABILITY])
    queue(hello, WINDOW, STARTED, STOPPED)
    original = queue(hello, dict(ok=True, session=2, elevated=True))
    replacement = queue(hello)
    agent = client.AgentClient('project')
    with agent.start_stream() as stream:
        agent.call('ping')
        monkeypatch.setattr(agent, 'agent_info', lambda: dict(port=123, pid=5, session=2, token='replacement'))
        packet = FramePacket(stream.spec, 2, 100, 110, 120, Mock())
        with pytest.raises(StreamStopped, match='agent changed'):
            agent.stream_input(stream, packet, 200, 'key_down', {'key': 'a'}, check_current=Mock())
    agent.close()
    assert [r['cmd'] for r in original()] == ['hello', 'ping']
    assert [r['cmd'] for r in replacement()] == ['hello']


def test_reopened_input_connection_cannot_resume_a_previous_decision(peer, monkeypatch):
    queue, _, _ = peer
    hello = dict(HELLO, capabilities=[protocol.STREAM_CAPABILITY, protocol.STREAM_INPUT_CAPABILITY])
    queue(hello, WINDOW, STARTED, STOPPED)
    original = queue(hello, WINDOW, dict(ok=True))
    replacement = queue(hello, dict(ok=True, session=2, elevated=True))
    agent = client.AgentClient('project')
    monkeypatch.setattr(client.time, 'perf_counter_ns', lambda: 150)
    with agent.start_stream() as stream:
        packet = FramePacket(stream.spec, 2, 100, 110, 120, Mock())
        agent.stream_input(stream, packet, 200, 'click', {}, check_current=Mock())
        agent.close()
        assert agent.call('ping')['ok']
        with pytest.raises(StreamStopped, match='connection changed'):
            agent.stream_input(stream, packet, 200, 'click', {}, check_current=Mock())
    agent.close()
    assert [r['cmd'] for r in original()] == ['hello', 'window_info', 'stream_input']
    assert [r['cmd'] for r in replacement()] == ['hello', 'ping']


def test_first_frame_timeout_revokes_before_stopping(peer):
    queue, frames, _ = peer
    requests = queue(HELLO, WINDOW, STARTED, STOPPED)
    frames.wait_next.return_value = None
    with pytest.raises(StreamError, match='first frame'):
        client.AgentClient('project').start_stream(first_frame_timeout=0)
    frames.stop.assert_called_once()
    frames.close.assert_called_once()
    assert requests()[-1]['cmd'] == 'stream_stop'


def test_cancel_before_connect_skips_stream_start(peer):
    _, _, connect = peer
    cancelled = ExitEvent()
    cancelled.set()
    with pytest.raises(StreamStopped, match='cancelled'):
        client.AgentClient('project').start_stream(cancelled=cancelled)
    connect.assert_not_called()
    FrameStream.create.assert_not_called()


@pytest.mark.parametrize('arrives', [False, True])
def test_cancel_first_wait_stops_even_if_first_frame_arrives(peer, arrives):
    queue, frames, _ = peer
    requests = queue(HELLO, WINDOW, STARTED, STOPPED)
    cancelled = ExitEvent()
    invalidated = Mock()

    def wait(*args, timeout):
        assert timeout == 60
        cancelled.set()
        frames.stop.assert_called_once()
        if not arrives:
            raise StreamStopped()
        return object()

    frames.wait_next.side_effect = wait
    with pytest.raises(StreamStopped, match='cancelled'):
        client.AgentClient('project').start_stream(
            first_frame_timeout=60, cancelled=cancelled, on_invalidated=invalidated)
    invalidated.assert_called_once_with()
    assert not cancelled.to_stops
    frames.close.assert_called_once()
    assert [r['cmd'] for r in requests()] == ['hello', 'window_info', 'stream_start', 'stream_stop']


def test_local_check_does_not_consume_or_query_and_close_only_notifies_once(peer):
    queue, frames, _ = peer
    requests = queue(HELLO, WINDOW, STARTED, STOPPED)
    invalidated = Mock()
    with client.AgentClient('project').start_stream(on_invalidated=invalidated) as stream:
        stream.check_running()
        frames.check_running.assert_called_once()
        invalidated.assert_not_called()
    stream.close()
    with pytest.raises(StreamStopped):
        stream.check_running()
    invalidated.assert_called_once_with()
    frames.wait_next.assert_called_once()
    assert [r['cmd'] for r in requests()] == ['hello', 'window_info', 'stream_start', 'stream_stop']


@pytest.mark.parametrize('reply', [[], [dict(error='busy')]])
def test_start_failure_releases_slot_without_replaying(peer, reply):
    queue, frames, connect = peer
    requests = queue(HELLO, WINDOW, *reply, eof=True)
    with pytest.raises(protocol.AgentError):
        client.AgentClient('project').start_stream()
    frames.close.assert_called_once()
    assert connect.call_count == 1
    assert [r['cmd'] for r in requests()] == ['hello', 'window_info', 'stream_start']


@pytest.mark.parametrize('last', [[], [None], [dict(len=-1)], [dict(ok=True, state='failed', error_type='capture')]])
def test_heartbeat_revokes_on_disconnect_or_failure(peer, monkeypatch, last):
    queue, frames, connect = peer
    requests = queue(HELLO, WINDOW, STARTED, *last, eof=True)
    monkeypatch.setattr(client, 'HEARTBEAT_INTERVAL', 0.01)
    revoked = threading.Event()
    invalidated = Mock(side_effect=revoked.set)
    with client.AgentClient('project').start_stream(on_invalidated=invalidated) as stream:
        assert revoked.wait(2)
        frames.close.assert_called_once()
        with pytest.raises(StreamStopped):
            stream.status()
    invalidated.assert_called_once_with()
    assert connect.call_count == 1
    assert [r['cmd'] for r in requests()] == ['hello', 'window_info', 'stream_start', 'stream_status']


def test_failed_heartbeat_during_probe_preserves_agent_error(peer, monkeypatch):
    queue, frames, _ = peer
    requests = queue(HELLO, WINDOW, STARTED, dict(ok=True, state='failed', error_type='CaptureUnavailable'))
    monkeypatch.setattr(client, 'HEARTBEAT_INTERVAL', .01)
    cancelled = ExitEvent()

    def wait(*args, **kwargs):
        assert cancelled.wait(2)
        raise StreamStopped()

    frames.wait_next.side_effect = wait
    with pytest.raises(StreamStopped, match='CaptureUnavailable'):
        client.AgentClient('project').start_stream(cancelled=cancelled, on_invalidated=cancelled.set)
    assert requests()[-1]['cmd'] == 'stream_status'


@pytest.mark.parametrize('immediate', [True, False])
def test_native_startup_error_reaches_caller(peer, immediate):
    queue, frames, _ = peer
    failure = dict(ok=True, state='failed', error_type='CaptureUnavailable')
    replies = [failure, STOPPED] if immediate else [STARTED, failure]
    requests = queue(HELLO, WINDOW, *replies)
    frames.wait_next.side_effect = StreamStopped()
    with pytest.raises((protocol.AgentError, StreamStopped), match='CaptureUnavailable'):
        client.AgentClient('project').start_stream()
    assert requests()[-1]['cmd'] == ('stream_stop' if immediate else 'stream_status')
