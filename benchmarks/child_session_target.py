"""Independent Windows target for the ChildSession comparison.

Start pythonw.exe child_session_target.py --directory ABSOLUTE_RUN_DIRECTORY
in the test session, using a fresh directory. Atomically replace command.json
with e.g. {"id": 1, "width": 1920, "height": 1080, "fps": 60, "dynamic": true}.
Wait for target.json to echo that id before issuing a higher id. Omitted fields
retain their values. Use {"id": 2, "dynamic": false} to freeze, then press F8
to change the response counter and redraw once. Stop with {"id": 3, "stop": true}.
The controller can import decode() without importing Win32 or the framework.
"""

import argparse
import ctypes
import json
import math
import os
import struct
import time
import traceback
import uuid
import zlib
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import numpy as np

WINDOW_CLASS = 'OkChildSessionStreamTarget'
WINDOW_TITLE = 'ok-script ChildSession Stream Target'
_BITS = 96  # two uint32 counters and their CRC32


def _layout(width, height):
    if not (2 * _BITS <= width <= 16384 and 64 <= height <= 16384 and width * height * 4 <= 128 << 20):
        raise ValueError(f'unsupported target size {width}x{height}')
    cell = width // _BITS
    return (width - cell * _BITS) // 2, cell, height // 8


def _paint(pixels, draws, inputs):
    """Build one complete top-down BGRA frame."""
    height, width = pixels.shape
    left, cell, band = _layout(width, height)
    data = struct.pack('>II', draws, inputs)
    marker = data + struct.pack('>I', zlib.crc32(data))
    bits = np.unpackbits(np.frombuffer(marker, np.uint8))
    strip = np.repeat(np.where(bits, 0xffeeeeee, 0xff101010), cell)
    pixels.fill(0xff152535)
    pixels[band:2 * band, left:left + strip.size] = strip
    pixels[-2 * band:-band, left:left + strip.size] = strip
    # A moving bar and alternating response colour are visible in a preview.
    x = draws * 13 % (width - width // 8)
    pixels[3 * band:-3 * band, x:x + width // 8] = 0xffecaa47 if inputs & 1 else 0xff42bfaa


def decode(image: np.ndarray) -> tuple[int, int]:
    """Read (draw number, F8 count) from a full-size BGR or BGRA capture."""
    if (not isinstance(image, np.ndarray) or image.ndim != 3 or image.shape[2] not in (3, 4)
            or image.dtype != np.uint8):
        raise ValueError('expected a uint8 BGR or BGRA target image')
    height, width = image.shape[:2]
    left, cell, band = _layout(width, height)
    # Sample the centres of both strips. Avoid a full-frame copy in the timed loop.
    y = band + band // 2
    samples = image[[y, -y - 1], left + cell // 2:left + cell * _BITS:cell, :3]
    bits = samples[0, :, 0] > 128
    if not np.where(bits[:, None], samples >= 192, samples <= 64).all():
        raise ValueError('invalid or inconsistent target markers')
    marker = np.packbits(bits).tobytes()
    draws, inputs, crc = struct.unpack('>III', marker)
    if not draws or zlib.crc32(marker[:8]) != crc:
        raise ValueError('invalid target counters or checksum')
    return draws, inputs


@dataclass(frozen=True)
class _Settings:
    id: int = 0
    width: int = 1280
    height: int = 720
    fps: int = 30
    dynamic: bool = True
    stop: bool = False

    def read_command(self, path):
        try:
            command = json.loads(path.read_text(encoding='utf-8-sig'))
        except (FileNotFoundError, PermissionError):
            return self
        if type(command['id']) is not int:
            raise ValueError('command id must be an integer')
        if command['id'] <= self.id:
            return self
        settings = replace(self, **command)
        if (type(settings.width) is not int or type(settings.height) is not int
                or type(settings.fps) is not int or settings.fps <= 0
                or type(settings.dynamic) is not bool or type(settings.stop) is not bool):
            raise ValueError('invalid target command')
        _layout(settings.width, settings.height)
        return settings


def _publish(directory, status):
    temp = directory / 'target.tmp'
    temp.write_text(json.dumps(status), encoding='utf-8')
    # Windows readers may briefly hold the previous file without delete sharing.
    deadline = time.monotonic() + .1
    while True:
        try:
            temp.replace(directory / 'target.json')
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(.002)


def _run(directory, window):
    settings = _Settings()
    draws = inputs = 0
    next_draw = next_command = next_status = 0
    pixels = None
    pending = False
    while window.pump():
        now = time.perf_counter()
        changed = pixels is None
        if now >= next_command:
            new = settings.read_command(directory / 'command.json')
            changed |= new != settings
            settings = new
            next_command = now + .05
        if not settings.stop:
            size = settings.height, settings.width
            if pixels is None or pixels.shape != size:
                pixels = np.empty(size, dtype='<u4')
                window.resize(settings.width, settings.height)
            if changed or (settings.dynamic and now >= next_draw):
                pending = True
                period = 1 / settings.fps
                # Keep the original cadence, skipping missed ticks after a stall.
                if changed or now >= next_draw + period:
                    next_draw = now
                next_draw += period
            if inputs < window.inputs:
                pending = True
                next_status = 0
            if pending:
                while True:
                    if inputs < window.inputs:
                        inputs += 1
                    _paint(pixels, draws + 1, inputs)
                    pending = not window.present(pixels)
                    if not pending:
                        draws += 1
                    if inputs == window.inputs:
                        break
            elif window.repaint:
                window.present(pixels)
        if changed or now >= next_status:
            _publish(directory, dict(**asdict(settings), pid=os.getpid(), hwnd=window.hwnd,
                                     sampled_ns=time.perf_counter_ns(),
                                     foreground=window.foreground(), inputs=inputs, draws=draws))
            next_status = now + .15
        if settings.stop:
            return
        deadline = min(next_command, next_status, next_draw if settings.dynamic else math.inf)
        window.wait(max(0, math.ceil((deadline - time.perf_counter()) * 1000)))


class _SwapChain:
    """Flip complete frames. WGC can observe a partial GDI or layered-window blit."""

    # Windows SDK dxgi.h and d3d11.h. Keep this helper self-contained so the
    # target can run in the installed wheel environment without a compiler.
    class _Desc(ctypes.Structure):
        _fields_ = [('width', ctypes.c_uint), ('height', ctypes.c_uint),
                    ('refresh', ctypes.c_uint * 2), ('format', ctypes.c_uint),
                    ('scanline', ctypes.c_uint), ('scaling', ctypes.c_uint),
                    ('samples', ctypes.c_uint), ('quality', ctypes.c_uint),
                    ('usage', ctypes.c_uint), ('count', ctypes.c_uint),
                    ('hwnd', ctypes.c_void_p), ('windowed', ctypes.c_int),
                    ('effect', ctypes.c_uint), ('flags', ctypes.c_uint)]

    def __init__(self, hwnd, width, height):
        ptr, uint = ctypes.c_void_p, ctypes.c_uint
        self.swap, self.device, self.context, self.buffer = ptr(), ptr(), ptr(), ptr()
        self.d3d = ctypes.WinDLL('d3d11')
        create = self.d3d.D3D11CreateDeviceAndSwapChain
        create.argtypes = [ptr, uint, ptr, uint, ptr, uint, uint, ptr, ptr, ptr, ptr, ptr]
        # B8G8R8A8_UNORM, render target output, FLIP_DISCARD, two buffers.
        desc = self._Desc(width=width, height=height, format=87, samples=1, usage=32,
                          count=2, hwnd=hwnd, windowed=1, effect=4)
        try:
            self._check(create(None, 1, None, 0, None, 0, 7, ctypes.byref(desc), ctypes.byref(self.swap),
                               ctypes.byref(self.device), None, ctypes.byref(self.context)))
            self._get_buffer()
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _check(hr):
        if hr < 0:
            raise OSError(f'D3D11 target failure 0x{hr & 0xffffffff:08x}')

    @staticmethod
    def _call(obj, index, types=(), *args, result=ctypes.c_int):
        ptr = ctypes.c_void_p
        vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ptr))).contents
        return ctypes.WINFUNCTYPE(result, ptr, *types)(vtable[index])(obj, *args)

    def _get_buffer(self):
        iid = uuid.UUID('6f15aaf2-d208-4e89-9ab4-489535d34f9c').bytes_le  # ID3D11Texture2D
        self._check(self._call(self.swap, 9, (ctypes.c_uint, ctypes.c_char_p, ctypes.c_void_p),
                               0, iid, ctypes.byref(self.buffer)))

    def _release(self, obj):
        if obj.value:
            self._call(obj, 2)
            obj.value = None

    def resize(self, width, height):
        self._release(self.buffer)
        self._check(self._call(self.swap, 13, (ctypes.c_uint,) * 5, 0, width, height, 0, 0))
        self._get_buffer()

    def present(self, pixels):
        ptr, uint = ctypes.c_void_p, ctypes.c_uint
        # ID3D11DeviceContext::UpdateSubresource, IDXGISwapChain::Present
        self._call(self.context, 48, (ptr, uint, ptr, ptr, uint, uint), self.buffer, 0, None,
                   pixels.ctypes.data, pixels.strides[0], 0, result=None)
        hr = self._call(self.swap, 8, (uint, uint), 0, 0)
        self._check(hr)
        return hr != 0x087a0001  # DXGI_STATUS_OCCLUDED

    def close(self):
        for obj in (self.buffer, self.swap, self.context, self.device):
            self._release(obj)


class _Window:
    def __init__(self):
        import win32api
        import win32con as con
        import win32gui as gui

        self.gui = gui
        self.con = con
        self.inputs = 0
        self.repaint = False
        self.user = ctypes.WinDLL('user32', use_last_error=True)
        set_dpi = self.user.SetThreadDpiAwarenessContext
        set_dpi.argtypes = [ctypes.c_void_p]
        set_dpi.restype = ctypes.c_void_p
        if not set_dpi(-4):  # per-monitor aware v2
            raise ctypes.WinError(ctypes.get_last_error())
        self.surface = None
        wc = gui.WNDCLASS()
        wc.hInstance = win32api.GetModuleHandle(None)
        wc.lpszClassName = WINDOW_CLASS
        wc.lpfnWndProc = self._message
        atom = gui.RegisterClass(wc)
        self.hwnd = gui.CreateWindowEx(0, atom, WINDOW_TITLE, con.WS_POPUP, 0, 0,
                                       _Settings.width, _Settings.height, 0, 0, wc.hInstance, None)
        gui.ShowWindow(self.hwnd, con.SW_SHOW)
        if not self.foreground():
            # Activation can be denied. Expose the actual result and never retry.
            self.user.SetForegroundWindow(ctypes.c_void_p(self.hwnd))

    def _message(self, hwnd, message, key, flags):
        if message == self.con.WM_DESTROY:
            self.gui.PostQuitMessage(0)
        elif message == self.con.WM_PAINT:
            self.repaint = True
        elif message == self.con.WM_KEYDOWN and key == self.con.VK_F8:
            if not flags & (1 << 30) and self.gui.GetForegroundWindow() == hwnd:
                self.inputs += 1
            return 0
        return self.gui.DefWindowProc(hwnd, message, key, flags)

    def foreground(self):
        return self.gui.GetForegroundWindow() == self.hwnd

    def resize(self, width, height):
        self.gui.SetWindowPos(self.hwnd, 0, 0, 0, width, height, self.con.SWP_NOZORDER | self.con.SWP_NOACTIVATE)
        if self.gui.GetClientRect(self.hwnd)[2:] != (width, height):
            raise RuntimeError('unexpected client size after resize')
        if self.surface is None:
            self.surface = _SwapChain(self.hwnd, width, height)
        else:
            self.surface.resize(width, height)

    def present(self, pixels):
        self.repaint = False
        return self.surface.present(pixels)

    def wait(self, milliseconds):
        if self.user.MsgWaitForMultipleObjects(0, None, False, milliseconds, self.con.QS_ALLINPUT) == -1:
            raise ctypes.WinError(ctypes.get_last_error())

    def pump(self):
        return not self.gui.PumpWaitingMessages()

    def close(self):
        if self.surface:
            self.surface.close()
        if self.gui.IsWindow(self.hwnd):
            self.gui.DestroyWindow(self.hwnd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', required=True, type=Path)
    directory = parser.parse_args().directory
    if not directory.is_absolute():
        parser.error('--directory must be absolute')
    directory.mkdir(parents=True, exist_ok=True)
    try:
        window = _Window()
        timer = ctypes.WinDLL('winmm')
        fine_timer = timer.timeBeginPeriod(1) == 0
        try:
            _run(directory, window)
        finally:
            if fine_timer:
                timer.timeEndPeriod(1)
            window.close()
    except Exception:
        (directory / 'target-error.txt').write_text(traceback.format_exc(), encoding='utf-8')
        raise


if __name__ == '__main__':
    main()
