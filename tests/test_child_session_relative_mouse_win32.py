"""Windows INPUT layouts and single-event submission without desktop input."""

import ctypes
import struct
from unittest.mock import ANY, Mock, call

import pytest

from ok.child_session import protocol, relative_mouse
from test_child_session_relative_mouse import INVALID_MOVES, VALID_MOVES


@pytest.mark.parametrize('pointer, mouse_size, extra_offset, data_offset, input_size', [
    pytest.param(ctypes.c_uint32, 24, 20, 4, 28, id='simulated-x86'),
    pytest.param(ctypes.c_uint64, 32, 24, 8, 40, id='simulated-x64'),
])
def test_windows_input_layout(pointer, mouse_size, extra_offset, data_offset, input_size):
    event = relative_mouse._input_type(pointer)
    data = type(event().data)
    mouse = type(data().mi)
    assert ctypes.sizeof(event) == input_size
    assert event.type.offset == 0 and event.data.offset == data_offset
    assert issubclass(data, ctypes.Union)
    assert data.mi.offset == data.ki.offset == data.hi.offset == 0
    assert ctypes.sizeof(data().hi) == 8
    keyboard = type(data().ki)
    assert ctypes.sizeof(keyboard) == (16 if pointer is ctypes.c_uint32 else 24)
    assert keyboard.dwExtraInfo.offset == (12 if pointer is ctypes.c_uint32 else 16)
    assert keyboard.dwExtraInfo.size == ctypes.sizeof(pointer)
    assert ctypes.sizeof(data) == ctypes.sizeof(mouse) == mouse_size
    assert ctypes.alignment(event) == ctypes.alignment(data) == ctypes.alignment(mouse) == data_offset
    assert mouse.dwExtraInfo.offset == extra_offset
    assert mouse.dwExtraInfo.size == ctypes.sizeof(pointer)
    value = mouse(-1, -2, 3, 4, 5, -1)
    assert (value.dx, value.dy, value.dwExtraInfo) == (-1, -2, pointer(-1).value)
    assert bytes(value) == struct.pack('<iiIII', -1, -2, 3, 4, 5) + bytes(extra_offset - 20) + bytes(pointer(-1))


@pytest.fixture
def win32(monkeypatch):
    api = Mock()
    api.WinDLL.return_value = api.user32
    # Trap both user32 access paths, including cursor queries and positioning.
    monkeypatch.setattr(ctypes, 'windll', api, raising=False)
    for name in ('WinDLL', 'set_last_error', 'get_last_error'):
        monkeypatch.setattr(ctypes, name, getattr(api, name), raising=False)
    relative_mouse._send_input.cache_clear()
    yield api
    relative_mouse._send_input.cache_clear()
    api.user32.GetCursorPos.assert_not_called()
    api.user32.SetCursorPos.assert_not_called()


LOAD = call.WinDLL('user32', use_last_error=True)
SIZE = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
SEND = call.user32.SendInput(1, ANY, SIZE)


@pytest.mark.parametrize('pointer, expected', [
    (ctypes.c_uint32, '00000000 07000000 f5ffffff 00000000 01200000 00000000 00000000'),
    (ctypes.c_uint64, '00000000 00000000 07000000 f5ffffff 00000000 01200000 00000000 00000000 0000000000000000'),
], ids=['x86', 'x64'])
def test_sdk_event_bytes(win32, monkeypatch, pointer, expected):
    # Captured from zero-initialized INPUTs in separate x86 and x64 Windows SDK programs.
    monkeypatch.setattr(relative_mouse, 'INPUT', relative_mouse._input_type(pointer))
    events = []

    def submit(count, address, size):
        events.append((count, size, bytes(ctypes.cast(address, ctypes.POINTER(relative_mouse.INPUT)).contents)))
        return 1

    win32.user32.SendInput.side_effect = submit
    relative_mouse.send_relative_mouse(7, -11, no_coalesce=True)
    raw = bytes.fromhex(expected)
    assert events == [(1, len(raw), raw)]


@pytest.mark.parametrize('dx, dy, no_coalesce', VALID_MOVES)
def test_one_native_event(win32, dx, dy, no_coalesce):
    events = []

    def submit(count, pointer, size):
        events.append(ctypes.string_at(pointer, SIZE))
        return 1

    send = win32.user32.SendInput
    send.side_effect = submit
    assert ctypes.sizeof(relative_mouse.INPUT) == SIZE
    assert relative_mouse.send_relative_mouse(dx, dy, no_coalesce=no_coalesce, before_send=win32.check) is None
    assert win32.mock_calls == [LOAD, call.check(), call.set_last_error(0), SEND]
    assert tuple(send.argtypes) == (ctypes.c_uint, ctypes.POINTER(relative_mouse.INPUT), ctypes.c_int)
    assert send.restype is ctypes.c_uint
    layout = '<I4xiiIII4xQ' if SIZE == 40 else '<IiiIIII'
    assert events == [struct.pack(layout, 0, dx, dy, 0, 0x2001 if no_coalesce else 0x0001, 0, 0)]


def test_default_move_does_not_inherit_previous_flags(win32):
    flags = []

    def submit(count, pointer, size):
        flags.append(ctypes.cast(pointer, ctypes.POINTER(relative_mouse.INPUT)).contents.data.mi.dwFlags)
        return 1

    win32.user32.SendInput.side_effect = submit
    relative_mouse.send_relative_mouse(1, 2, no_coalesce=True)
    relative_mouse.send_relative_mouse(1, 2)
    assert flags == [0x2001, 0x0001]
    assert win32.mock_calls == [LOAD, call.set_last_error(0), SEND, call.set_last_error(0), SEND]


@pytest.mark.parametrize('dx, dy, no_coalesce', INVALID_MOVES)
def test_rejected_before_loading_or_checking_target(win32, dx, dy, no_coalesce):
    with pytest.raises(ValueError):
        relative_mouse.send_relative_mouse(dx, dy, no_coalesce=no_coalesce, before_send=win32.check)
    assert win32.mock_calls == []


@pytest.mark.parametrize('stage', ['load', 'check'])
def test_preparation_failure_propagates_without_submission(win32, stage):
    error = OSError('unavailable') if stage == 'load' else protocol.AgentError('target changed')
    operation = win32.WinDLL if stage == 'load' else win32.check
    operation.side_effect = error
    with pytest.raises(type(error)) as raised:
        relative_mouse.send_relative_mouse(1, 2, before_send=win32.check)
    assert raised.value is error
    assert win32.mock_calls == ([LOAD] if stage == 'load' else [LOAD, call.check()])


@pytest.mark.parametrize('winerror', [0, 5, 87])
def test_zero_insertions_are_a_definite_failure_even_without_last_error(win32, winerror):
    win32.user32.SendInput.return_value = 0
    win32.get_last_error.return_value = winerror
    with pytest.raises(relative_mouse.SendInputFailed, match=rf'SendInput.*WinError\D*{winerror}\b') as raised:
        relative_mouse.send_relative_mouse(1, 2)
    assert isinstance(raised.value, protocol.AgentError)
    assert not isinstance(raised.value, protocol.InputOutcomeUnknown)
    assert raised.value.winerror == winerror
    assert 'UIPI' not in str(raised.value).upper()
    assert win32.mock_calls == [LOAD, call.set_last_error(0), SEND, call.get_last_error()]


@pytest.mark.parametrize('result', [-1, 2, None, True, False, 1.0, OSError('interrupted')])
def test_unknown_outcome_never_retries(win32, result):
    win32.user32.SendInput.side_effect = [result]
    with pytest.raises(protocol.InputOutcomeUnknown) as raised:
        relative_mouse.send_relative_mouse(1, 2)
    if isinstance(result, Exception):
        assert raised.value.__cause__ is result
    assert win32.mock_calls == [LOAD, call.set_last_error(0), SEND]
