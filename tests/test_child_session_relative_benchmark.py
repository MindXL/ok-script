"""Exercise the R3 orchestration with no live Windows input or RDP connection."""

import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from test_child_session_dispatch import wire

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows benchmark')


@pytest.fixture
def bench(monkeypatch):
    from benchmarks import child_session_relative_input as smoke

    monkeypatch.setattr(smoke, 'log', Mock())
    return smoke


@pytest.mark.parametrize('change', ['child', 'session', 'user', 'state', None])
def test_requires_existing_same_user_child(bench, monkeypatch, change):
    import win32api
    import win32ts

    monkeypatch.setattr(win32api, 'GetUserNameEx', lambda _: 'PC\\User')
    monkeypatch.setattr(win32ts, 'WTSQuerySessionInformation',
                        lambda server, child, field: 'pc' if field == win32ts.WTSDomainName else 'user')
    monkeypatch.setattr(bench.win_api, 'current_session_id', lambda: 2 if change == 'session' else 1)
    monkeypatch.setattr(bench.win_api, 'child_session_id', lambda: 3 if change == 'child' else 2)
    monkeypatch.setattr(bench.win_api, 'session_state', lambda _: 'Active' if change == 'state' else 'Disconnected')
    if change == 'user':
        monkeypatch.setattr(win32api, 'GetUserNameEx', lambda _: 'OTHER\\User')
    if change:
        with pytest.raises(RuntimeError):
            bench.lab.check_child(2, 'Disconnected')
    else:
        bench.lab.check_child(2, 'Disconnected')


@pytest.mark.parametrize('field,value', [
    ('pid', 9), ('target_pid', 9), ('hwnd', 8), ('session', 7), ('width', 50), ('height', 4),
    ('foreground', False), ('window_class', 'other'), ('sampled_ns', 99), ('sampled_ns', 201),
    ('focus_lost', 1), ('cursor', None), ('stop', True), ('inputs', 1),
])
def test_group_stops_before_submission_on_changed_target_or_clock(bench, monkeypatch, tmp_path, field, value):
    target = dict(pid=3, hwnd=4, width=1280, height=720, inputs=0)
    state = dict(**target, foreground=True, stop=False, sampled_ns=150, mouse=dict(focus_lost=0, cursor=[100, 200]))
    info = dict(**target, foreground=True, session=2, window_class=bench.WINDOW_CLASS)
    if field == 'target_pid':
        info.update(project='agent', target_pid=target['pid'])
    del info['inputs']  # Only the independent window reports F8 count.
    if field in info:
        info[field] = value
    elif field in state:
        state[field] = value
    else:
        state['mouse'][field] = value
    monkeypatch.setattr(bench, 'clock', Mock(side_effect=[100, 200]))
    monkeypatch.setattr(bench.lab, 'configure', lambda _: state)
    monkeypatch.setattr(bench.lab, 'check_child', Mock())
    monkeypatch.setattr(bench.win_api, 'process_session_id', lambda _: 2)
    task = Mock()
    inputs = task.executor.interaction
    inputs.client.call.return_value = info
    with pytest.raises(RuntimeError):
        bench.group(tmp_path, task, 2, target, 'move')
    inputs.move_relative_native.assert_not_called()


@pytest.mark.parametrize('failure', ['focus', 'hit', 'edge', None])
def test_agent_rechecks_before_effect_and_preserves_wheel_guard(bench, monkeypatch, failure):
    import win32gui
    from ok.child_session.agent_input import NotInFront

    monkeypatch.setattr(win32gui, 'GetCursorPos', lambda: (300, 200))
    monkeypatch.setattr(win32gui, 'WindowFromPoint', lambda _: 5 if failure == 'hit' else 4)
    monkeypatch.setattr(win32gui, 'ScreenToClient', lambda _, pos: (10, 10) if failure == 'edge' else pos)
    monkeypatch.setattr(win32gui, 'GetClientRect', lambda _: (0, 0, 1280, 720))
    original = Mock()
    agent = SimpleNamespace(input=SimpleNamespace(_before=original), window_info=Mock())
    bench.lab._guard_mouse(agent, lambda hwnd: failure != 'focus')
    if failure:
        with pytest.raises(NotInFront):
            agent.input._before(4)
        original.assert_not_called()
    else:
        agent.input._before(4)
        original.assert_called_once_with(4, None, down=None)


@pytest.mark.parametrize('method', ['legacy', 'move', 'no_coalesce'])
def test_missing_receipt_stops_even_if_legacy_interaction_swallows_error(bench, monkeypatch, tmp_path, method, wire):
    client = bench.ObservedClient('project')
    task = bench.task_for(client)
    monkeypatch.setattr(bench, 'checkpoint', Mock(return_value=dict(cursor=[100, 200])))
    # Drop the reply only after the peer receives the command. Replacing
    # _exchange would also bypass the client's unknown-outcome handling.
    wire.lose_reply = True
    error = RuntimeError if method == 'legacy' else bench.protocol.InputOutcomeUnknown
    with pytest.raises(error):
        bench.group(tmp_path, task, 2, {}, method)
    command = 'move_relative' if method == 'legacy' else 'move_relative_native'
    assert wire.received == ['hello', command] and wire.effects == [command]
    assert client.connection_id is None
    assert len(client.actions) == 1 and 'reply' not in client.actions[0]
    bench.log.assert_called_once()


def test_incompatible_agent_rejection_has_no_wire_action(bench, monkeypatch, tmp_path):
    client = bench.ObservedClient(tmp_path)
    task = bench.task_for(client)
    monkeypatch.setattr(bench, 'checkpoint', Mock())
    monkeypatch.setattr(client, '_connect', Mock())
    monkeypatch.setattr(client, '_hello', dict(ok=True, capabilities=['frame_stream_v1', 'frame_stream_input_v1']))
    exchange = Mock()
    monkeypatch.setattr(bench.AgentClient, '_exchange', exchange)
    bench.group(tmp_path, task, 2, {}, 'move', unsupported=True)
    exchange.assert_not_called()
    assert not client.actions
    bench.log.assert_called_with('unsupported', bound=False, sent=0, error='agent does not support relative_mouse_v1')
