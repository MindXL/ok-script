"""Decision checks at the actual input primitives, with no desktop access."""

import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from ok.child_session import protocol
from ok.child_session.agent_input import Input
from ok.child_session.stream import StreamError, StreamSpec, StreamStopped
from ok.child_session.stream_input import AgentInputs


def request(worker, action, **params):
    decision = dict(protocol.stream_request(worker.spec), seq=2, capture_ns=100, expires_ns=200)
    return dict(action=action, params=params, decision=decision)


@pytest.fixture
def inputs():
    device = Input.__new__(Input)  # Exercise Input itself without constructing pynput controllers.
    device.mouse = Mock(position=(5, 5))
    device.keyboard = Mock()
    device._mouse_module = Mock()
    device._keyboard_module = Mock()
    device._screen = lambda hwnd, x, y: (x, y)
    device._sleep = Mock()
    device._blocker = Mock(return_value=None)
    device.bring_to_front = Mock()
    agent = Mock(input=device, _stream_lock=threading.Lock())
    worker = Mock()
    worker.spec = StreamSpec(2, 3, 4, 17, 11)
    agent._active_worker.return_value = worker
    yield AgentInputs(agent), worker, device
    device.bring_to_front.assert_not_called()
    assert device.guard is None


@pytest.mark.parametrize('action', ['front', 'configure', 'stream_input', 'quit', [], 'key_down'])
def test_only_input_with_required_parameters_is_allowed(inputs, action):
    dispatcher, worker, device = inputs
    response = dispatcher.bound(request(worker, action), object())
    assert 'error' in response and 'unknown' not in response
    worker.check_input.assert_not_called()


def test_covered_click_is_rejected_without_focus_recovery(inputs):
    dispatcher, worker, device = inputs
    device._blocker.return_value = 50
    response = dispatcher.bound(request(worker, 'click', x=4, y=3), object())
    assert 'error' in response and 'unknown' not in response
    assert device.mouse.position == (5, 5)
    device.mouse.press.assert_not_called()


def test_failed_pre_press_lookup_must_not_release_unowned_button(inputs):
    dispatcher, worker, device = inputs
    device._screen = Mock(side_effect=OSError('window disappeared'))
    reply = dispatcher.bound(request(worker, 'click', x=4, y=3), object())
    assert 'error' in reply and 'unknown' not in reply
    device.mouse.press.assert_not_called()
    device.mouse.release.assert_not_called()


def test_expiration_after_hover_prevents_press(inputs):
    dispatcher, worker, device = inputs

    def hover(delay):
        if device.mouse.position == (4, 3):
            worker.check_input.side_effect = StreamError('decision frame expired')

    device._sleep.side_effect = hover
    response = dispatcher.bound(request(worker, 'click', x=4, y=3), object())
    assert response == dict(error='decision frame expired', unknown=True)  # The cursor already moved.
    device.mouse.press.assert_not_called()
    device.mouse.release.assert_not_called()
    worker.check_input.assert_called_with(worker.spec, 2, 100, 200)


def test_pointer_moved_during_hover_prevents_press(inputs):
    dispatcher, worker, device = inputs
    device._sleep.side_effect = lambda _: setattr(device.mouse, 'position', (9, 9))
    response = dispatcher.bound(request(worker, 'click', x=4, y=3), object())
    assert response['unknown']  # The cursor was moved but the press was withheld.
    device.mouse.press.assert_not_called()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows hit testing')
def test_unconfirmed_window_under_pointer_prevents_press(inputs, monkeypatch):
    dispatcher, worker, device = inputs
    del device._blocker
    monkeypatch.setattr('win32gui.GetForegroundWindow', lambda: 4)
    monkeypatch.setattr('win32gui.IsIconic', lambda hwnd: False)
    monkeypatch.setattr('win32gui.WindowFromPoint', lambda point: 0)
    assert 'error' in dispatcher.bound(request(worker, 'mouse_down'), object())
    device.mouse.press.assert_not_called()


def test_case_sensitive_holds_and_text_release_use_the_sent_key(inputs):
    dispatcher, worker, device = inputs
    for char in ('a', 'A'):
        assert dispatcher.bound(request(worker, 'key_down', key=char), object())['ok']
    assert dispatcher.bound(request(worker, 'input_text', text='a'), object())['ok']
    device.keyboard.release.assert_called_once_with('a')
    dispatcher.release(worker=worker).join(1)
    assert [call.args[0] for call in device.keyboard.release.call_args_list] == ['a', 'A']


@pytest.mark.parametrize('action, params, controller', [
    ('click', {}, 'mouse'), ('mouse_down', {}, 'mouse'),
    ('swipe', dict(from_x=2, from_y=2, to_x=8, to_y=4), 'mouse'),
    ('key_down', dict(key='a'), 'keyboard'), ('send_key', dict(key='a'), 'keyboard'),
    ('input_text', dict(text='abc'), 'keyboard'),
])
def test_press_may_have_been_sent_before_driver_failed(inputs, action, params, controller):
    dispatcher, worker, device = inputs
    driver = getattr(device, controller)
    driver.press.side_effect = OSError('private input detail')
    response = dispatcher.bound(request(worker, action, **params), object())
    assert response == dict(unknown=True, error='stream input failed')
    driver.press.assert_called_once()
    driver.release.assert_called_once_with(*driver.press.call_args.args)
    assert dispatcher.release(worker=worker) is None


@pytest.mark.parametrize('action, params', [
    ('input_text', dict(text='abc')), ('scroll', dict(amount=3)),
    ('swipe', dict(from_x=2, from_y=2, to_x=8, to_y=4)),
])
def test_compound_input_stops_before_the_next_effect(inputs, monkeypatch, action, params):
    dispatcher, worker, device = inputs
    monkeypatch.setattr('ok.device.interaction_methods.drag.drag_threshold', lambda: 4)

    def stop(*_):
        worker.check_input.side_effect = StreamStopped('stream stopped')

    device.keyboard.press.side_effect = device.mouse.scroll.side_effect = device.mouse.press.side_effect = stop
    response = dispatcher.bound(request(worker, action, **params), object())
    assert response == dict(unknown=True, error='stream stopped')
    if action == 'input_text':
        device.keyboard.press.assert_called_once_with('a')
        device.keyboard.release.assert_called_once_with('a')
    elif action == 'scroll':
        device.mouse.scroll.assert_called_once_with(0, 1)
    else:
        assert device.mouse.position == (2, 2)
        device.mouse.release.assert_called_once()


def test_delayed_release_cannot_undo_new_generation_or_legacy_press(inputs):
    dispatcher, old, device = inputs
    new = Mock()
    new.spec = StreamSpec(2, 3, 4, 17, 11)
    for worker in (old, new):
        dispatcher.agent._active_worker.return_value = worker
        assert dispatcher.bound(request(worker, 'key_down', key='mouse4'), object())['ok']
    device.mouse.release.assert_called_once()  # Before the new generation pressed.
    device.mouse.release.reset_mock()
    dispatcher.release(worker=old).join(1)
    assert dispatcher.bound(request(old, 'mouse_up', key='xbutton1'), object())['ok']
    device.mouse.release.assert_not_called()
    new.check_input.side_effect = StreamStopped('lost focus')
    assert dispatcher.bound(request(new, 'mouse_up', key='xbutton1'), object())['ok']
    device.mouse.release.assert_called_once()
    assert dispatcher.release(worker=new) is None

    new.check_input.side_effect = None
    device._keyboard_module.Key = {'shift': 'shift', 'shift_l': 'shift'}
    assert dispatcher.bound(request(new, 'key_down', key='shift'), object())['ok']
    device.bring_to_front.return_value = True
    dispatcher.ordinary(4, 'key_down', dict(key='lshift'))
    device.bring_to_front.reset_mock()
    assert dispatcher.release(worker=new) is None
    device.keyboard.release.assert_not_called()


def test_failed_modifier_cleanup_blocks_a_different_generation(inputs):
    dispatcher, old, device = inputs
    device._keyboard_module.Key = {'ctrl': 'ctrl'}
    assert dispatcher.bound(request(old, 'key_down', key='ctrl'), object())['ok']
    device.keyboard.release.side_effect = [OSError(), OSError(), None, None]
    dispatcher.release(worker=old).join(1)
    new = Mock()
    new.spec = StreamSpec(2, 3, 4, 17, 11)
    dispatcher.agent._active_worker.return_value = new
    action = request(new, 'send_key', key='a')
    assert 'error' in dispatcher.bound(action, object())
    device.keyboard.press.assert_called_once_with('ctrl')
    assert dispatcher.bound(action, object())['ok']
    assert [call.args[0] for call in device.keyboard.release.call_args_list] == ['ctrl', 'ctrl', 'ctrl', 'a']


@pytest.mark.parametrize('action,key,controller', [('key_down', 'a', 'keyboard'), ('click', 'right', 'mouse')])
def test_uncertain_ordinary_press_survives_stream_cleanup_until_shutdown(inputs, action, key, controller):
    dispatcher, worker, device = inputs
    driver = getattr(device, controller)
    driver.press.side_effect = OSError('driver failed after submission')
    try:
        reply = dispatcher.ordinary(4, action, dict(key=key))
    finally:
        device.bring_to_front.reset_mock()
    assert reply.get('unknown') is True and dispatcher.busy()
    assert dispatcher.release(worker=worker) is None
    assert dispatcher.release(connection=object()) is None
    driver.release.assert_not_called()
    dispatcher.release().join(1)
    driver.release.assert_called_once_with(*driver.press.call_args.args)
    assert not dispatcher.busy()


def test_ordinary_modifier_cannot_be_released_by_a_stream_or_its_disconnect(inputs):
    dispatcher, worker, device = inputs
    device._keyboard_module.Key = {'ctrl_l': 'ctrl_l'}
    try:
        assert dispatcher.ordinary(4, 'key_down', dict(key='lctrl'))['ok']
    finally:
        device.bring_to_front.reset_mock()
    connection = object()
    assert dispatcher.bound(request(worker, 'key_down', key='a'), connection)['ok']
    assert dispatcher.bound(request(worker, 'key_up', key='ctrl_l'), connection)['ok']
    dispatcher.release(connection=connection).join(1)
    device.keyboard.release.assert_called_once_with('a')
    assert dispatcher.busy()
    assert dispatcher.ordinary(4, 'key_up', dict(key='ctrl_l'))['ok']
    assert not dispatcher.busy()


def test_stop_during_press_schedules_cleanup_without_blocking(inputs):
    dispatcher, worker, device = inputs
    entered, resume = threading.Event(), threading.Event()

    def press(key):
        entered.set()
        assert resume.wait(3)

    device.keyboard.press.side_effect = press
    with ThreadPoolExecutor(2) as pool:
        action = pool.submit(dispatcher.bound, request(worker, 'key_down', key='a'), object())
        try:
            assert entered.wait(1)
            cleanup = pool.submit(dispatcher.release, worker=worker).result(timeout=1)
            device.keyboard.release.assert_not_called()
        finally:
            resume.set()
        assert action.result(timeout=1)['ok']
        cleanup.join(1)
        device.keyboard.release.assert_called_once_with('a')


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows Agent')
def test_front_command_uses_the_input_lock(inputs):
    from ok.child_session.agent_server import Agent

    dispatcher, _, device = inputs
    agent = dispatcher.agent
    agent._inputs = dispatcher
    agent.window.hwnd = 4

    def focus(hwnd):
        assert dispatcher._lock.locked()
        assert device.guard is None
        return True

    device.bring_to_front.side_effect = focus
    assert Agent.handle(agent, 'front', {}) == ({'ok': True}, None)
    device.bring_to_front.assert_called_once_with(4)
    device.bring_to_front.reset_mock()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows Agent')
@pytest.mark.parametrize('state', ['Disconnected', 'Connected', None])
def test_agent_rejects_inactive_or_unknown_session(monkeypatch, state):
    from ok.child_session import agent_server

    agent = Mock(session=2)
    agent.window.hwnd = 4
    agent.window.client_size.return_value = (17, 11)
    monkeypatch.setattr('win32gui.GetForegroundWindow', lambda: 4)
    monkeypatch.setattr('win32process.GetWindowThreadProcessId', lambda h: (0, 3))
    monkeypatch.setattr(agent_server.win_api, 'session_state', lambda session: 'Active')
    spec = StreamSpec(2, 3, 4, 17, 11)
    agent_server.Agent.validate_target(agent, spec)
    monkeypatch.setattr(agent_server.win_api, 'session_state', lambda session: state)
    with pytest.raises(ValueError):
        agent_server.Agent.validate_target(agent, spec)
