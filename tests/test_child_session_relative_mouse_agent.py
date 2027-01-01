"""Agent dispatch through the real input primitives, with a fake SendInput."""

import ctypes
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, call

import pytest

from ok.child_session import protocol, relative_mouse
from ok.child_session.stream import StreamSpec, StreamStopped
from test_child_session_bound_input import inputs, request
from test_child_session_relative_mouse import INVALID_MOVES, VALID_MOVES

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows Agent')
COMMAND = protocol.RELATIVE_MOUSE_COMMAND
MOVE = dict(dx=1, dy=-2, no_coalesce=True)


@pytest.fixture
def agent(inputs, monkeypatch):
    from ok.child_session.agent_server import Agent

    dispatcher, worker, device = inputs
    agent = dispatcher.agent
    agent._inputs = dispatcher
    agent.handle = Agent.handle.__get__(agent)
    agent._identity = Agent._identity.__get__(agent)
    agent.project_dir, agent.instance = 'project', 'instance'
    agent.window.hwnd = worker.spec.hwnd
    agent.session, agent.elevated = worker.spec.session_id, False
    agent.pid, agent.foreground = worker.spec.pid, worker.spec.hwnd
    monkeypatch.setattr('win32process.GetWindowThreadProcessId', lambda hwnd: (0, agent.pid))
    monkeypatch.setattr('win32gui.GetForegroundWindow', lambda: agent.foreground)
    monkeypatch.setattr('win32gui.IsIconic', lambda hwnd: False)
    del device._blocker  # Exercise foreground checks, including same-PID dialogs.
    device.mouse = object()  # No pointer properties or pynput methods.
    agent.submit = Mock(return_value=1)
    agent.load = Mock(return_value=agent.submit)
    monkeypatch.setattr(relative_mouse, '_send_input', agent.load)
    return agent


def move(agent, bound, params=MOVE):
    if bound:
        reply, payload = agent.handle('stream_input', request(agent._active_worker(), COMMAND, **params))
    else:
        reply, payload = agent.handle(COMMAND, params)
    assert payload is None
    return reply


@pytest.mark.parametrize('cmd', ['hello', 'ping'])
def test_advertises_native_moves_alongside_stream_capabilities(agent, cmd):
    reply, _ = agent.handle(cmd, {})
    assert reply['ok'] and reply['version'] == 1
    assert {'relative_mouse_v1', 'frame_stream_v1', 'frame_stream_input_v1'} <= set(reply['capabilities'])


@pytest.mark.parametrize('bound', [False, True])
@pytest.mark.parametrize('dx, dy, no_coalesce', VALID_MOVES)
def test_one_event_under_input_lock_after_final_check(agent, bound, dx, dy, no_coalesce):
    worker = agent._active_worker()

    def submit(count, pointer, size):
        assert agent._inputs._lock.locked() and not agent._stream_lock.locked()
        assert agent.input.guard.submitted
        assert worker.check_input.call_args_list == [call(worker.spec, 2, 100, 200)] * (2 if bound else 0)
        event = ctypes.cast(pointer, ctypes.POINTER(relative_mouse.INPUT)).contents.data.mi
        assert (count, event.dx, event.dy, event.dwFlags) == (1, dx, dy, 0x2001 if no_coalesce else 1)
        return 1

    agent.submit.side_effect = submit
    assert move(agent, bound, dict(dx=dx, dy=dy, no_coalesce=no_coalesce)) == {'ok': True}
    agent.submit.assert_called_once()


@pytest.mark.parametrize('bound', [False, True])
@pytest.mark.parametrize('params', [
    dict(dx=dx, dy=dy, no_coalesce=flag) for dx, dy, flag in INVALID_MOVES
] + [{k: v for k, v in MOVE.items() if k != missing} for missing in MOVE])
def test_invalid_request_fails_before_driver_or_decision_check(agent, bound, params):
    reply = move(agent, bound, params)
    assert set(reply) == {'error'} and reply['error']
    agent._active_worker().check_input.assert_not_called()
    agent.load.assert_not_called()
    agent.submit.assert_not_called()


@pytest.mark.parametrize('change', ['pid', 'hwnd', 'foreground'])
def test_ordinary_move_retains_original_target_while_queued(agent, monkeypatch, change):
    pinned = threading.Event()

    def process(hwnd):
        pid = agent.pid
        pinned.set()
        return 0, pid

    monkeypatch.setattr('win32process.GetWindowThreadProcessId', process)
    with ThreadPoolExecutor(1) as pool:
        with agent._inputs._lock:
            pending = pool.submit(move, agent, False)
            assert pinned.wait(2) and not pending.done()
            if change == 'hwnd':
                agent.window.hwnd = 9
            else:
                setattr(agent, change, 9)
        reply = pending.result(timeout=2)
    assert set(reply) == {'error'} and reply['error']
    agent.submit.assert_not_called()


@pytest.mark.parametrize('change', ['pid', 'hwnd'])
def test_ordinary_move_needs_an_identifiable_target(agent, change):
    setattr(agent.window if change == 'hwnd' else agent, change, 0)
    reply = move(agent, False)
    assert set(reply) == {'error'} and reply['error']
    agent.load.assert_not_called()


@pytest.fixture
def game_window(agent, monkeypatch):
    from ok.child_session import agent_server

    agent.window = agent.input.window = agent_server.GameWindow(threading.Event())
    agent.validate_target = agent_server.Agent.validate_target.__get__(agent)
    monkeypatch.setattr(agent_server.win_api, 'session_state', lambda session: 'Active')
    agent.enumerate = Mock(side_effect=lambda visit, arg: visit(4, arg))
    monkeypatch.setattr('win32gui.EnumWindows', agent.enumerate)
    monkeypatch.setattr('win32gui.IsWindow', lambda hwnd: True)
    monkeypatch.setattr('win32gui.IsWindowVisible', lambda hwnd: True)
    monkeypatch.setattr('win32gui.GetClientRect', lambda hwnd: (0, 0, 17, 11))
    agent.window_class = 'Game'
    monkeypatch.setattr('win32gui.GetClassName', lambda hwnd: agent.window_class)
    agent.process = Mock()
    agent.process.return_value.name.return_value = 'Game.exe'
    monkeypatch.setattr('psutil.Process', agent.process)
    return agent


@pytest.mark.parametrize('bound', [False, True])
@pytest.mark.parametrize('spec, replacement_class', [
    ({'hwnd_class': 'Game'}, 'Other'), ({'hwnd_class': 'Game'}, 'Game'), ({'exe': 'Game.exe'}, 'Game'),
])
def test_cached_hwnd_reused_before_request_is_rejected(game_window, bound, spec, replacement_class):
    agent = game_window
    agent.window.configure(spec)
    assert agent.window.hwnd == 4
    agent.pid, agent.window_class = 9, replacement_class
    if bound:
        # Even a stream created with the replacement's current PID is unsafe.
        with pytest.raises(ValueError):
            agent.validate_target(StreamSpec(2, 9, 4, 17, 11))
    else:
        reply = move(agent, False)
        assert set(reply) == {'error'} and reply['error']
    agent.enumerate.assert_called_once()
    agent.load.assert_not_called()
    agent.submit.assert_not_called()
    # Re-evaluate the configured filters only on the next lookup.
    assert agent.window.hwnd == (4 if replacement_class == 'Game' else 0)
    assert agent.enumerate.call_count == 2


def test_native_move_reuses_verified_process_without_repeating_exe_lookup(game_window):
    agent = game_window
    agent.window.configure({'exe': 'Game.exe'})
    assert move(agent, False) == {'ok': True}
    assert move(agent, False) == {'ok': True}
    agent.validate_target(StreamSpec(2, 3, 4, 17, 11))
    agent.enumerate.assert_called_once()
    agent.process.assert_called_once_with(3)


@pytest.mark.parametrize('bound', [False, True])
def test_revocation_while_preparing_driver_is_definite_rejection(agent, bound):
    def load():
        if bound:
            agent._active_worker().check_input.side_effect = StreamStopped('stopped')
        else:
            agent.foreground = 8  # Different foreground HWND, same PID.
        return agent.submit

    agent.load.side_effect = load
    reply = move(agent, bound)
    assert set(reply) == {'error'} and reply['error']
    agent.load.assert_called_once()
    agent.submit.assert_not_called()


@pytest.mark.parametrize('bound', [False, True])
@pytest.mark.parametrize('winerror', [0, 87])
def test_zero_return_is_definite_and_does_not_release_existing_hold(agent, bound, winerror, monkeypatch):
    worker = agent._active_worker()
    assert agent.handle('stream_input', request(worker, 'key_down', key='a')) == ({'ok': True}, None)
    agent.submit.return_value = 0
    monkeypatch.setattr(ctypes, 'get_last_error', lambda: winerror)
    assert move(agent, bound) == {'error': f'SendInput failed (WinError {winerror})'}
    agent.submit.assert_called_once()
    agent.input.keyboard.release.assert_not_called()
    agent._inputs.release(worker=worker).join(1)
    agent.input.keyboard.release.assert_called_once_with('a')


@pytest.mark.parametrize('bound', [False, True])
@pytest.mark.parametrize('result', [2, OSError('private driver details')])
def test_uncertain_submission_reports_unknown_once(agent, bound, result):
    agent.submit.side_effect = [result]
    reply = move(agent, bound)
    assert reply['unknown'] is True and reply['error'] and 'private' not in reply['error']
    assert 'ok' not in reply
    agent.submit.assert_called_once()


@pytest.mark.parametrize('bound', [False, True])
def test_only_unknown_bound_input_cleans_up_stream_holds(agent, bound):
    worker = agent._active_worker()
    assert agent.handle('stream_input', request(worker, 'key_down', key='a')) == ({'ok': True}, None)
    agent.submit.return_value = 2
    assert move(agent, bound)['unknown']
    if bound:
        assert agent._inputs.release(worker=worker) is None
    else:
        agent.input.keyboard.release.assert_not_called()
        agent._inputs.release(worker=worker).join(1)
    agent.input.keyboard.release.assert_called_once_with('a')


@pytest.mark.parametrize('bound', [False, True])
def test_driver_load_failure_is_definite(agent, bound):
    agent.load.side_effect = OSError('private driver details')
    reply = move(agent, bound)
    assert set(reply) == {'error'} and reply['error'] and 'private' not in reply['error']
    agent.submit.assert_not_called()


def test_legacy_move_keeps_pynput_and_foreground_recovery(agent):
    device = agent.input
    device.mouse = Mock()
    assert move(agent, False) == {'ok': True}
    assert agent.handle('move_relative', MOVE) == ({'ok': True}, None)
    device.bring_to_front.assert_called_once_with(agent.window.hwnd, None)
    device.bring_to_front.reset_mock()
    device.mouse.move.assert_called_once_with(1, -2)
    agent.submit.assert_called_once()
