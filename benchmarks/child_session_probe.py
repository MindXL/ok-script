"""Isolate GraphicsCaptureItem creation in the child-session test window."""

import ctypes as ct
import json
import os
import sys
import time
import traceback
import uuid
from pathlib import Path

from ok.child_session import protocol, win_api


def _method(obj, index, *args):
    pointer = ct.c_void_p
    table = ct.cast(obj, ct.POINTER(ct.POINTER(pointer))).contents
    return ct.WINFUNCTYPE(ct.c_long, pointer, *args)(table[index])


def _release(obj):
    _method(obj, 2)(obj)  # IUnknown::Release


def _once(api, name, hwnd):
    # IGraphicsCaptureItemInterop and IGraphicsCaptureItem from the Windows SDK.
    interop = uuid.UUID('3628e81b-3cac-4c60-b7f4-23ce0e0c3356').bytes_le
    iid = uuid.UUID('79c3f95b-31f7-4ec2-a464-632ef5d30760').bytes_le
    pointer = ct.c_void_p
    factory = pointer()
    api.RoGetActivationFactory(name, interop, ct.byref(factory))
    try:
        if hwnd is not None:
            item = pointer()
            create_for_window = _method(factory, 3, pointer, pointer, pointer)
            hr = create_for_window(factory, hwnd, iid, ct.byref(item))
            if hr < 0:
                raise OSError(f'CreateForWindow failed 0x{hr & 0xffffffff:08x}')
            _release(item)
    finally:
        _release(factory)


def run(folder, child, pid, hwnd):
    import win32gui
    import win32process
    from child_session_handles import census
    from child_session_lab import installed, require
    from child_session_target import WINDOW_CLASS, WINDOW_TITLE

    build = installed()
    require(build['session'] == child and win_api.in_child_session()[0], 'wrong test session')

    def validate():
        require(win_api.session_state(child) == 'Active' and win32gui.GetForegroundWindow() == hwnd
                and win32process.GetWindowThreadProcessId(hwnd)[1] == pid
                and win32gui.GetClassName(hwnd) == WINDOW_CLASS and win32gui.GetWindowText(hwnd) == WINDOW_TITLE,
                'test window changed or lost focus')

    def sample(stage, batch, number):
        data = dict(stage=stage, batch=batch, number=number, time=time.monotonic(), types=census(os.getpid()))
        with (folder / 'item.jsonl').open('a', encoding='utf-8') as output:
            print(json.dumps(data), file=output)

    validate()
    api = ct.OleDLL('combase')
    cookie = ct.c_void_p()
    api.CoIncrementMTAUsage(ct.byref(cookie))
    try:
        class_name = 'Windows.Graphics.Capture.GraphicsCaptureItem'
        name = ct.c_void_p()
        api.WindowsCreateString(class_name, len(class_name), ct.byref(name))
        try:
            for batch, count in enumerate((30, 155, 155)):
                stage = 'create' if batch else 'factory'
                sample(stage, batch, 0)
                for number in range(1, count + 1):
                    validate()
                    _once(api, name, hwnd if batch else None)
                    sample(stage, batch, number)
                    if number in (5, 35, 65, 95, 125):
                        time.sleep(1)
                if batch:
                    # Keep process, apartment and target alive across both bursts.
                    start = time.monotonic()
                    for delay in range(181):
                        time.sleep(max(0, start + delay - time.monotonic()))
                        sample('idle', batch, delay)
                    validate()
        finally:
            api.WindowsDeleteString(name)
    finally:
        api.CoDecrementMTAUsage(cookie)
    return build


if __name__ == '__main__':
    directory = Path(sys.argv[1])
    sys.path.append(str(Path(__file__).resolve().parent))
    try:
        protocol.write_json(directory / 'item.json', run(directory, *map(int, sys.argv[2:])))
    except BaseException:
        (directory / 'item-error.txt').write_text(traceback.format_exc(), encoding='utf-8')
        raise
