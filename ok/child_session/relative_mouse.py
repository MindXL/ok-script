"""Submit a single relative mouse event in the child-session agent."""

import ctypes
from collections.abc import Callable
from functools import cache

from . import protocol

_INPUT_MOUSE = 0
_MOUSEEVENTF_MOVE = 0x0001
_MOUSEEVENTF_MOVE_NOCOALESCE = 0x2000


def _input_type(ulong_ptr):
    """Use Windows field widths even when inspecting the layout on other hosts."""
    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ('dx', ctypes.c_int32), ('dy', ctypes.c_int32),
            ('mouseData', ctypes.c_uint32), ('dwFlags', ctypes.c_uint32),
            ('time', ctypes.c_uint32), ('dwExtraInfo', ulong_ptr),
        ]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ('wVk', ctypes.c_uint16), ('wScan', ctypes.c_uint16),
            ('dwFlags', ctypes.c_uint32), ('time', ctypes.c_uint32),
            ('dwExtraInfo', ulong_ptr),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ('uMsg', ctypes.c_uint32), ('wParamL', ctypes.c_uint16), ('wParamH', ctypes.c_uint16),
        ]

    class InputData(ctypes.Union):
        _fields_ = [('mi', MOUSEINPUT), ('ki', KEYBDINPUT), ('hi', HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [('type', ctypes.c_uint32), ('data', InputData)]

    return INPUT


INPUT = _input_type(ctypes.c_size_t)


class SendInputFailed(protocol.AgentError):
    """SendInput explicitly reported that it inserted no events."""

    def __init__(self, winerror: int):
        self.winerror = winerror
        super().__init__(f'SendInput failed (WinError {winerror})')


@cache
def _send_input():
    send = ctypes.WinDLL('user32', use_last_error=True).SendInput
    send.argtypes = (ctypes.c_uint32, ctypes.POINTER(INPUT), ctypes.c_int)
    send.restype = ctypes.c_uint32
    return send


def send_relative_mouse(dx: int, dy: int, *, no_coalesce: bool = False,
                        before_send: Callable[[], None] | None = None) -> None:
    """Finish preparation before the caller's final target and freshness check."""
    protocol.validate_relative_mouse(dx, dy, no_coalesce)
    event = INPUT(type=_INPUT_MOUSE)
    mouse = event.data.mi
    mouse.dx, mouse.dy = dx, dy
    mouse.dwFlags = _MOUSEEVENTF_MOVE
    if no_coalesce:
        mouse.dwFlags |= _MOUSEEVENTF_MOVE_NOCOALESCE

    pointer, size = ctypes.byref(event), ctypes.sizeof(INPUT)
    send = _send_input()
    if before_send is not None:
        before_send()
    ctypes.set_last_error(0)
    try:
        count = send(1, pointer, size)
    except Exception as exc:
        raise protocol.InputOutcomeUnknown('SendInput raised during submission') from exc
    if type(count) is int and count == 0:
        raise SendInputFailed(ctypes.get_last_error())
    if type(count) is not int or count != 1:
        raise protocol.InputOutcomeUnknown(f'SendInput returned an unexpected count: {count!r}')
