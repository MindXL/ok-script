"""Offline contract for the final Windows input authorization boundary."""

import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import MappingProxyType
from unittest.mock import Mock

import pytest

from ok.child_session import client, protocol
from ok.child_session.protocol import AgentError, InputOutcomeUnknown
from test_child_session_dispatch import Pause, wire


WINDOW = (2, 3, 4, 17, 11)


@pytest.fixture
def connected(wire):
    wire.agent.call('ping')
    wire.connection = wire.agent.connection_id
    wire.permit = Mock(return_value=None)
    wire.received.clear()
    wire.writes.clear()
    return wire


def submit(peer, cmd='click', params=None, **options):
    options.setdefault('expected_connection', peer.connection)
    options.setdefault('before_send', peer.permit)
    return peer.agent.call_once(cmd, params={} if params is None else params, **options)


@pytest.mark.parametrize('cmd,params', [
    ('click', dict(x=1, y=2, key='right', down_time=.05)),
    ('mouse_down', dict(key='left')),
    ('move', dict(x=5, y=6)),
    ('move_relative', dict(dx=2, dy=-3)),
    ('scroll', dict(amount=-1)),
    ('swipe', dict(from_x=0, from_y=1, to_x=2, to_y=3, duration=.25, settle_time=0)),
    ('key_down', dict(key='shift')),
    ('send_key', dict(key='a', down_time=.1)),
    ('input_text', dict(text='hello')),
    ('launch', dict(path='app.exe', args='--open', cwd='work')),
])
def test_only_wire_fields_reach_original_socket(connected, cmd, params):
    peer = connected
    original = peer.agent._sock
    assert submit(peer, cmd, MappingProxyType(params)) == {'ok': True}
    peer.permit.assert_called_once_with()
    assert peer.effects == [cmd]
    (sock, data), = peer.writes
    assert sock is original
    assert protocol.parse_message_line(data) == dict(params, cmd=cmd)


@pytest.mark.parametrize('cmd', [
    'hello', 'ping', 'window_info', 'frame', 'front', 'key_up', 'mouse_up',
    'configure', 'close_windows', 'sign_out', 'restart', 'quit', 'retire_idle', 'other',
])
def test_read_management_and_release_commands_cannot_consume_authorization(connected, cmd):
    with pytest.raises(AgentError):
        submit(connected, cmd, expected_window=WINDOW)
    connected.permit.assert_not_called()
    assert not connected.writes


@pytest.mark.parametrize('cmd,params', [
    ('click', {'key': 'invalid'}), ('click', []), ('click', {'cmd': 'quit'}), ('click', {'before_send': True}),
    ('click', {'x': -2, 'y': 8}), ('move', {'x': 1, 'y': -1}),
    ('click', {'x': 1}), ('click', {'x': False, 'y': 2}), ('click', {'key': []}),
    ('input_text', {'text': '\ud800'}), ('input_text', {'text': {'nested': True}}),
    ('move', {'x': 1, 'y': 1 << 31}), ('move_relative', {'dy': 2}),
    ('scroll', {'amount': 1.2}), ('swipe', {}), ('mouse_down', {'key': ''}),
    ('send_key', {'key': 'a', 'down_time': float('nan')}), ('click', {'down_time': -1}),
    ('launch', {'path': ''}), ('launch', {'path': 'a\0b'}), ('launch', {'path': 'x', 'args': []}),
])
def test_invalid_parameters_never_consume_a_permit(connected, cmd, params):
    with pytest.raises(AgentError) as exc:
        submit(connected, cmd, params)
    assert not isinstance(exc.value, InputOutcomeUnknown)
    connected.permit.assert_not_called()
    assert not connected.writes


@pytest.mark.parametrize('cmd', ['send_key', 'key_down'])
@pytest.mark.parametrize('key', ['not_a_key', 'ctrl+a', 'F25', ' enter ', 'mouse6', 'ab'])
def test_unresolvable_key_does_not_reach_the_driver(connected, cmd, key):
    with pytest.raises(AgentError, match='key'):
        submit(connected, cmd, dict(key=key), expected_window=WINDOW)
    connected.permit.assert_not_called()
    assert not connected.writes


@pytest.mark.parametrize('key', ['a', 'A', ' ', 'F24', 'sHift', 'lCTRL', 'Return', 'mouse4', 'XBUTTON2'])
def test_preserve_agent_key_names_aliases_and_character_case(connected, key):
    assert submit(connected, 'key_down', dict(key=key))['ok']
    connected.permit.assert_called_once_with()
    assert protocol.parse_message_line(connected.writes[-1][1])['key'] == key


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows keyboard names')
def test_named_keys_agree_with_windows_driver():
    from pynput.keyboard import Key
    from ok.child_session import authorization
    from ok.child_session.agent_input import KEY_MAP

    assert authorization._WINDOWS_KEYS == set(Key.__members__)
    for key in (*Key.__members__, *KEY_MAP):
        assert authorization.snapshot('send_key', {'key': key}) == {'key': key}


@pytest.mark.parametrize('cmd,params', [
    ('click', dict(x=-2, y=8)), ('click', dict(x=-1, y=0)), ('mouse_down', dict(x=0, y=-1)),
    ('scroll', dict(x=-2, y=-2, amount=-1)), ('move', dict(x=-1, y=-1)),
    ('swipe', dict(from_x=0, from_y=-1, to_x=4, to_y=2)),
    ('swipe', dict(from_x=0, from_y=1, to_x=-1, to_y=2)),
    ('click', dict(x=17, y=0)), ('mouse_down', dict(x=0, y=11)), ('move', dict(x=17, y=10)),
    ('scroll', dict(x=0, y=11, amount=1)), ('swipe', dict(from_x=0, from_y=1, to_x=1, to_y=11)),
])
def test_invalid_client_point_fails_before_window_probe(connected, cmd, params):
    with pytest.raises(AgentError, match='coordinates'):
        submit(connected, cmd, params, expected_window=WINDOW)
    connected.permit.assert_not_called()
    assert not connected.writes


@pytest.mark.parametrize('cmd,params', [
    ('click', {}), ('mouse_down', dict(x=-1, y=-1)), ('scroll', dict(x=-1, y=-1, amount=-2)),
    ('move', dict(x=0, y=0)), ('swipe', dict(from_x=0, from_y=0, to_x=16, to_y=10)),
    ('move_relative', dict(dx=-17, dy=-11)),
])
def test_preserve_cursor_sentinel_edges_and_relative_deltas(connected, cmd, params):
    assert submit(connected, cmd, params, expected_window=WINDOW)['ok']
    connected.permit.assert_called_once_with()
    assert connected.effects == [cmd]


@pytest.mark.parametrize('options', [
    dict(expected_connection=None), dict(expected_connection=object()), dict(before_send=1),
    dict(expected_window=(2, 3)), dict(expected_window=(2, 3, 4, 17, True)),
    dict(expected_window=(2, 0, 4, 17, 11)),
])
def test_bad_preconditions_do_not_close_an_unrelated_connection(connected, options):
    with pytest.raises(AgentError):
        submit(connected, **options)
    assert connected.agent.connection_id is connected.connection
    connected.permit.assert_not_called()
    assert not connected.writes


def test_no_handshake_or_platform_fallback(wire):
    for windows in (True, False):
        wire.agent.windows_session = windows
        with pytest.raises(AgentError):
            wire.agent.call_once('click', expected_connection=object(), params={})
    assert not wire.writes


def test_final_authorization_follows_all_blocking_work(connected, monkeypatch):
    peer = connected
    events = []
    params = dict(x=1, y=2)

    def record(name, func):
        def observe(*args, **kwargs):
            events.append(name)
            return func(*args, **kwargs)
        return observe

    peer.window.side_effect = lambda: events.append('window')
    monkeypatch.setattr(peer.agent, 'agent_info', record('identity', peer.agent.agent_info))
    monkeypatch.setattr(peer.host, 'settings', record('policy', peer.host.settings))
    monkeypatch.setattr(protocol, '_encode_message', record('encode', protocol._encode_message))
    monkeypatch.setattr(peer.agent._sock, 'sendall', record('write', peer.agent._sock.sendall))

    def consume():
        assert not peer.agent._dispatch_lock.locked()
        assert peer.received == ['window_info']
        params['x'] = 99
        events.append('consume')

    peer.permit.side_effect = consume
    assert submit(peer, params=params, expected_window=WINDOW)['ok']
    assert events == [
        'encode', 'identity', 'policy', 'write', 'window', 'identity', 'policy',
        'encode', 'identity', 'policy', 'consume', 'write',
    ]
    peer.permit.assert_called_once_with()
    assert peer.received == ['window_info', 'click']
    assert protocol.parse_message_line(peer.writes[-1][1])['x'] == 1


@pytest.mark.parametrize('change', [
    dict(exists=False), dict(foreground=False), dict(pid=5), dict(pid=3.0), dict(pid='3'), dict(hwnd=9),
    dict(width=18), dict(height=12), dict(session=42), dict(elevated=False),
    dict(instance='different'), dict(width=17.0), dict(unknown=True), dict(ok=False),
])
def test_changed_window_or_agent_stops_before_callback(connected, change):
    connected.target.update(change)
    with pytest.raises(AgentError):
        submit(connected, expected_window=WINDOW)
    connected.permit.assert_not_called()
    assert connected.received == ['window_info']


@pytest.mark.parametrize('fallback', [{}, {'target_pid': 5}])
def test_missing_window_pid_cannot_be_inferred_from_other_fields(connected, fallback):
    del connected.target['pid']
    connected.target.update(fallback)
    with pytest.raises(AgentError, match='target changed'):
        submit(connected, expected_window=(2, 5, 4, 17, 11))
    connected.permit.assert_not_called()
    assert connected.received == ['window_info']
    assert connected.agent.connection_id is connected.connection


@pytest.mark.parametrize('agent_pid', [None, 3])
def test_matching_window_cannot_authorize_an_unverified_agent(connected, agent_pid):
    if agent_pid is None:
        del connected.status['agent_pid']
    else:
        connected.status['agent_pid'] = agent_pid
    with pytest.raises(client.AgentNotReady):
        submit(connected, expected_window=WINDOW)
    connected.permit.assert_not_called()
    assert connected.received == ['window_info']
    assert connected.agent.connection_id is None


def test_explicit_window_pid_can_match_the_agent_pid(connected):
    connected.target['pid'] = connected.status['agent_pid']
    assert submit(connected, expected_window=(2, 5, 4, 17, 11))['ok']
    connected.permit.assert_called_once_with()
    assert connected.received == ['window_info', 'click']


@pytest.mark.parametrize('phase', ['preflight', 'encode', 'identity', 'policy', 'callback'])
def test_revocation_up_to_final_admission_prevents_write(connected, monkeypatch, phase):
    peer = connected
    pause = Pause()
    if phase == 'preflight':
        peer.window.side_effect = pause
    elif phase == 'encode':
        encode = protocol._encode_message
        monkeypatch.setattr(protocol, '_encode_message', lambda msg: pause() or encode(msg))
    elif phase == 'identity':
        monkeypatch.setattr(peer.agent, 'agent_info', lambda: pause() or peer.info.copy())
    elif phase == 'policy':
        monkeypatch.setattr(peer.host, 'settings', lambda: pause() or {'elevate': True})
    else:
        peer.permit.side_effect = pause
    target = WINDOW if phase == 'preflight' else None
    error = pause.race(lambda: submit(peer, expected_window=target), peer.agent.invalidate_connection)
    assert isinstance(error, client.AgentNotReady)
    assert peer.permit.call_count == int(phase == 'callback')
    assert peer.received == (['window_info'] if target else [])
    assert not peer.effects


@pytest.mark.parametrize('reason', ['pause', 'cancel', 'device', 'expired'])
def test_business_state_is_checked_after_window_observation(connected, reason):
    state: dict[str, str] = {}
    connected.window.side_effect = lambda: state.update(refused=reason)

    def consume():
        if state.get('refused'):
            raise RuntimeError(state['refused'])

    with pytest.raises(RuntimeError, match=reason):
        submit(connected, expected_window=WINDOW, before_send=consume)
    assert connected.received == ['window_info']


@pytest.mark.parametrize('value', [True, False, 0, '', object()])
def test_non_none_result_is_a_refusal(connected, value):
    connected.permit.return_value = value
    with pytest.raises(AgentError, match='before_send'):
        submit(connected)
    connected.permit.assert_called_once_with()
    assert not connected.writes


@pytest.mark.parametrize('exc', [OSError('cancelled'), ValueError('expired'), client.AgentNotReady('paused')])
def test_callback_exception_is_preserved_and_does_not_block_cleanup(connected, exc):
    connected.permit.side_effect = exc
    with pytest.raises(type(exc)) as caught:
        submit(connected)
    assert caught.value is exc
    assert connected.agent.connection_id is connected.connection
    assert connected.agent.call('mouse_up')['ok']
    assert connected.received == ['mouse_up']
    connected.permit.assert_called_once_with()


@pytest.mark.parametrize('entry', ['call', 'call_once', 'request', 'probe', 'try_call', '_exchange'])
@pytest.mark.parametrize('other', [False, True])
def test_nested_requests_rejected_before_taking_any_client_lock(connected, entry, other):
    nested = client.AgentClient('other') if other else connected.agent

    def consume():
        if entry == 'call_once':
            nested.call_once('click', expected_connection=connected.connection, params={})
        elif entry == 'probe':
            nested.probe()
        else:
            getattr(nested, entry)('click')

    with pytest.raises(AgentError, match='nested'):
        submit(connected, before_send=consume)
    assert not connected.writes
    assert submit(connected, before_send=None)['ok']


def test_caller_owned_single_permit_serializes_competing_submissions(connected):
    consumed = False
    entered = threading.Event()
    resume = threading.Event()

    def consume():
        nonlocal consumed
        if consumed:
            assert connected.effects == ['click']
            raise RuntimeError('already consumed')
        consumed = True
        entered.set()
        assert resume.wait(4)

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(submit, connected, before_send=consume)
        try:
            assert entered.wait(3)
            assert not connected.agent._lock.acquire(blocking=False)
            second = pool.submit(submit, connected, before_send=consume)
        finally:
            resume.set()
        assert first.result(3)['ok']
        with pytest.raises(RuntimeError, match='already consumed'):
            second.result(3)
    assert connected.received == ['click']


@pytest.mark.parametrize('lost', [False, True])
def test_revocation_after_effect_cannot_erase_receipt_or_replay(connected, lost):
    pause = Pause()
    connected.after_effect.side_effect = pause
    connected.lose_reply = lost
    error = pause.race(lambda: submit(connected), connected.agent.invalidate_connection)
    assert isinstance(error, InputOutcomeUnknown) if lost else error is None
    assert connected.received == connected.effects == ['click']
    connected.permit.assert_called_once_with()


@pytest.mark.parametrize('receipt', [b'{}\n', b'{"ok":true,"unknown":true}\n', b'{"ok":true}'])
def test_unconfirmed_input_is_unknown(connected, receipt):
    connected.receipt = receipt
    with pytest.raises(InputOutcomeUnknown):
        submit(connected)
    assert connected.received == ['click']
    connected.permit.assert_called_once_with()


@pytest.mark.parametrize('cmd,params', [('launch', dict(path='app.exe')), ('click', {})])
def test_refusal_is_distinct_from_a_lost_reply(connected, cmd, params):
    connected.receipt = b'{"error":"refused"}\n'
    with pytest.raises(AgentError, match='refused') as caught:
        submit(connected, cmd, params)
    assert not isinstance(caught.value, InputOutcomeUnknown)
    assert connected.received == [cmd]
    connected.permit.assert_called_once_with()


def test_launch_never_reconnects_or_retries_on_lost_reply(connected):
    connected.lose_reply = True
    with pytest.raises(AgentError) as caught:
        submit(connected, 'launch', dict(path='app.exe'))
    assert not isinstance(caught.value, InputOutcomeUnknown)
    assert connected.agent.connection_id is None
    assert connected.received == connected.effects == ['launch']
    connected.permit.assert_called_once_with()


@pytest.mark.parametrize('replace', [False, True])
def test_snapshot_and_connection_are_pinned_before_waiting(connected, monkeypatch, replace):
    agent = connected.agent
    params = {'x': 1, 'y': 2}
    lock = agent._lock
    queued = threading.Event()

    class ObservedLock:
        def __enter__(self):
            queued.set()
            return lock.__enter__()

        def __exit__(self, *exc):
            return lock.__exit__(*exc)

    monkeypatch.setattr(agent, '_lock', ObservedLock())
    with ThreadPoolExecutor(1) as pool:
        with lock:
            pending = pool.submit(submit, connected, params=params)
            assert queued.wait(3)
            params['x'] = 99
            if replace:
                agent.close()
                agent.call('ping')
        if replace:
            with pytest.raises(client.AgentNotReady):
                pending.result(3)
            connected.permit.assert_not_called()
            assert connected.received == ['hello', 'ping']
            assert agent.connection_id is not None and agent.connection_id is not connected.connection
        else:
            assert pending.result(3)['ok']
            assert protocol.parse_message_line(connected.writes[-1][1])['x'] == 1


@pytest.mark.parametrize('change', ['session', 'policy', 'token', 'instance'])
def test_identity_rechecked_after_window_read_before_authorization(connected, monkeypatch, change):
    def change_identity():
        if change == 'policy':
            monkeypatch.setattr(connected.host, 'settings', lambda: {'elevate': False})
        else:
            connected.info[change] = 3 if change == 'session' else 'replacement'

    connected.window.side_effect = change_identity
    with pytest.raises(client.AgentNotReady):
        submit(connected, expected_window=WINDOW)
    connected.permit.assert_not_called()
    assert connected.received == ['window_info']


@pytest.mark.parametrize('preflight', [True, False])
def test_transport_error_is_unknown_only_for_the_business_write(connected, monkeypatch, preflight):
    write = Mock(side_effect=OSError('write failed'))
    monkeypatch.setattr(connected.agent._sock, 'sendall', write)
    with pytest.raises(AgentError) as caught:
        submit(connected, expected_window=WINDOW if preflight else None)
    assert isinstance(caught.value, InputOutcomeUnknown) is not preflight
    assert connected.permit.call_count == int(not preflight)
    assert connected.agent.connection_id is None
    assert write.call_count == 1
    assert protocol.parse_message_line(write.call_args.args[0])['cmd'] == ('window_info' if preflight else 'click')


def test_legacy_calls_cannot_invoke_an_authorization_callback(connected):
    with pytest.raises(AgentError):
        connected.agent.call('click', before_send=connected.permit)
    connected.permit.assert_not_called()
    assert not connected.writes
    assert connected.agent.call('click')['ok']
    assert connected.received == ['click']
