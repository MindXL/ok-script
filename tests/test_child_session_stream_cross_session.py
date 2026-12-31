"""Opt-in Global mapping check with an existing Windows child session.

Only control messages go through a temporary directory. Pixels, sequence
numbers, timestamps and the terminal stop signal use the production transport.
"""

import os
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from contextlib import contextmanager
from pathlib import Path

import numpy as np
import pytest

from ok.child_session import protocol
from ok.child_session.stream import FrameStream, StreamSpec, StreamStopped

WIDTH, HEIGHT, COUNT = 1920, 1080, 12


def _pattern(i):
    pixels = np.empty((HEIGHT, WIDTH, 3), dtype=np.uint8)
    pixels[:, :, 0] = i
    pixels[:, :, 1] = np.arange(WIDTH, dtype=np.uint8) + i
    pixels[:, :, 2] = np.arange(HEIGHT, dtype=np.uint8)[:, None] ^ i
    return pixels


def _wait(folder, name):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if (folder / 'error').exists():
            raise RuntimeError(protocol.read_json(folder / 'error')['message'])
        if (folder / name).exists():
            return protocol.read_json(folder / name)
        time.sleep(0.01)
    raise TimeoutError(f'no {name} from peer')


def _writer(folder):
    import win32api
    import win32con
    import win32gui
    from ok.child_session import win_api

    hwnd = win32gui.CreateWindow('STATIC', 'S1', 0, 0, 0, 0, 0, win32con.HWND_MESSAGE, 0, 0, None)
    try:
        session = win_api.current_session_id()
        protocol.write_json(folder / 'ready', dict(session=session, pid=os.getpid(), hwnd=hwnd,
                                                   user=win32api.GetUserNameEx(2), admin=win_api.is_elevated()))
        generation = bytes.fromhex(_wait(folder, 'start')['generation'])
        spec = StreamSpec(session, os.getpid(), hwnd, WIDTH, HEIGHT, generation)
        with FrameStream.attach(spec) as agent:
            for i in range(1, COUNT + 1):
                data = _pattern(i)
                if agent.publish(data, time.perf_counter_ns()) != i:
                    raise RuntimeError('writer sequence mismatch')
                _wait(folder, f'ack-{i}')
    finally:
        win32gui.DestroyWindow(hwnd)
    protocol.write_json(folder / 'done', {'published': COUNT})


@contextmanager
def _scheduled_writer(folder, session, user):
    # Demand-only, current interactive account, restricted to the selected child session.
    from win32com.client import Dispatch

    service = Dispatch('Schedule.Service')
    service.Connect()
    root = service.GetFolder('\\')
    task = service.NewTask(0)
    task.Principal.UserId = user
    task.Principal.LogonType = 3  # TASK_LOGON_INTERACTIVE_TOKEN
    task.Principal.RunLevel = 1  # TASK_RUNLEVEL_HIGHEST
    task.Settings.ExecutionTimeLimit = 'PT1M'
    task.Settings.DisallowStartIfOnBatteries = False
    action = task.Actions.Create(0)
    action.Path = str(Path(sys.executable).with_name('pythonw.exe'))
    action.WorkingDirectory = str(Path(__file__).resolve().parents[1])
    action.Arguments = subprocess.list2cmdline(['-m', 'tests.test_child_session_stream_cross_session', str(folder)])
    name = 'ok-stream-test-' + uuid.uuid4().hex
    registered = root.RegisterTaskDefinition(name, task, 2, user, None, 3)  # TASK_CREATE
    try:
        registered.RunEx(None, 4, session, user)  # TASK_RUN_USE_SESSION_ID
        yield
    finally:
        try:
            if registered.GetInstances(0).Count:
                registered.Stop(0)
        finally:
            root.DeleteTask(name, 0)


@pytest.mark.skipif(sys.platform != 'win32' or os.getenv('OK_CHILD_SESSION_STREAM_TEST') != '1',
                    reason='requires explicit opt-in, administrator and an existing Windows child session')
def test_global_cross_session():
    import win32api
    from ok.child_session import win_api

    host_session = win_api.current_session_id()
    child = win_api.child_session_id()
    user = win32api.GetUserNameEx(2)
    assert win_api.is_elevated()
    assert child and child != host_session
    with tempfile.TemporaryDirectory() as tmp, _scheduled_writer(Path(tmp), child, user):
        folder = Path(tmp)
        peer = _wait(folder, 'ready')
        assert peer['session'] == win_api.process_session_id(peer['pid']) == child
        assert peer['user'] == user and peer['admin']
        spec = StreamSpec(child, peer['pid'], peer['hwnd'], WIDTH, HEIGHT)
        with FrameStream.create(spec) as host:
            protocol.write_json(folder / 'start', {'generation': spec.generation.hex()})
            for i in range(1, COUNT + 1):
                packet = host.wait_next(timeout=5)
                if (folder / 'error').exists():
                    pytest.fail(protocol.read_json(folder / 'error')['message'])
                assert packet is not None and packet.seq == i and packet.spec == spec
                assert packet.capture_ns <= packet.publish_ns <= packet.receive_ns
                np.testing.assert_array_equal(packet.image, _pattern(i), strict=True)
                protocol.write_json(folder / f'ack-{i}', {})
            with pytest.raises(StreamStopped):
                host.wait_next(timeout=5)
            assert _wait(folder, 'done')['published'] == COUNT
        np.testing.assert_array_equal(packet.image, _pattern(COUNT), strict=True)
        with FrameStream.create(spec):  # Both processes released every named object.
            pass
        print(f'Global host={host_session} writer={child} pid={peer["pid"]} '
              f'same_user=True elevated=True verified={COUNT} frames {WIDTH}x{HEIGHT}')


if __name__ == '__main__':
    work = Path(sys.argv[1])
    try:
        _writer(work)
    except Exception:
        protocol.write_json(work / 'error', {'message': traceback.format_exc()})
        raise
