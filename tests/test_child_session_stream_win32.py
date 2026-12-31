"""Real kernel objects and process death, without a desktop or a running Agent."""

import multiprocessing
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import patch

import numpy as np
import pytest

from ok.child_session.stream import (
    FrameStream, InvalidFrame, StreamBusy, StreamError, StreamLockTimeout, StreamSpec, StreamStopped,
)

pytestmark = pytest.mark.skipif(sys.platform != 'win32' or sys.maxsize <= 2**32, reason='Windows x64')


def require_global_mapping():
    from ok.child_session.stream_win32 import StreamPermissionError
    try:
        with FrameStream.create(StreamSpec(1, 2, 3, 1, 1)):
            pass
    except StreamPermissionError as exc:
        from ok.child_session.win_api import is_elevated
        if is_elevated():
            raise
        pytest.skip(str(exc))


@pytest.fixture
def global_spec():
    require_global_mapping()
    return StreamSpec(1, 2, 3, 320, 180)


def test_global_creation_or_explicit_permission_failure():
    from ok.child_session.stream_win32 import StreamPermissionError, _object_name
    spec = StreamSpec(1, 2, 3, 2, 2)
    for kind in ('mapping', 'mutex', 'ready', 'stop'):
        assert _object_name(spec, kind).startswith('Global\\')
    try:
        host = FrameStream.create(spec)
    except StreamPermissionError as exc:
        from ok.child_session.win_api import is_elevated
        if is_elevated():
            raise
        assert spec.generation.hex() not in str(exc)
        assert 'Global' in str(exc)
        return
    with host, FrameStream.attach(spec) as agent:
        agent.publish(np.zeros((2, 2, 3), np.uint8), time.perf_counter_ns())
        assert host.wait_next(timeout=1).seq == 1


def test_exclusive_create_open_only_and_binding(global_spec):
    spec = global_spec
    with pytest.raises(StreamError):
        FrameStream.attach(spec)
    with FrameStream.create(spec) as host:
        with pytest.raises(StreamBusy) as error:
            FrameStream.create(spec)
        assert spec.generation.hex() not in str(error.value)
        with pytest.raises(InvalidFrame):
            FrameStream.attach(replace(spec, hwnd=4))
        with FrameStream.attach(spec) as agent:
            with pytest.raises(StreamBusy):
                FrameStream.attach(spec)
            assert host.latest() is None
            assert agent.latest() is None
    # Same names are reusable only after both endpoints have released all handles.
    with FrameStream.create(spec):
        pass


def test_handles_are_private_to_current_user_and_not_inheritable(global_spec):
    import win32api
    import win32security as security
    token = security.OpenProcessToken(win32api.GetCurrentProcess(), security.TOKEN_QUERY)
    try:
        user, _ = security.GetTokenInformation(token, security.TokenUser)
    finally:
        token.Close()
    with FrameStream.create(global_spec) as host:
        for key in ('_mapping', '_mutex', '_ready', '_stop'):
            handle = getattr(host._transport, key)
            assert not win32api.GetHandleInformation(handle) & 1  # HANDLE_FLAG_INHERIT
            info = security.GetSecurityInfo(handle, security.SE_KERNEL_OBJECT, security.DACL_SECURITY_INFORMATION)
            acl = info.GetSecurityDescriptorDacl()
            assert acl.GetAceCount() == 1
            (kind, _), _, sid = acl.GetAce(0)
            assert kind == security.ACCESS_ALLOWED_ACE_TYPE and sid == user


def test_partial_creation_unwinds_without_touching_existing_event(global_spec):
    import win32event
    from ok.child_session.stream_win32 import _object_name
    existing = win32event.CreateEvent(None, True, False, _object_name(global_spec, 'stop'))
    try:
        with pytest.raises(StreamBusy):
            FrameStream.create(global_spec)
        assert win32event.WaitForSingleObject(existing, 0) == win32event.WAIT_TIMEOUT
    finally:
        existing.Close()
    with FrameStream.create(global_spec):
        pass


def _child_writer(spec, finish, abandon):
    with FrameStream.attach(spec) as agent:
        image = np.empty((spec.height, spec.width, 3), np.uint8)
        for i in range(1, 41):
            image[:] = (i, i + 1, 255 - i)
            agent.publish(image, time.perf_counter_ns())
        if abandon:
            # Die halfway through changing the pixels of a valid publication.
            with agent._transport.locked(1) as slot:
                slot[-1] = 0
                os._exit(23)
        assert finish.wait(15)


@contextmanager
def child_writer(spec, *, abandon=False):
    ctx = multiprocessing.get_context('spawn')
    finish = ctx.Event()
    writer = ctx.Process(target=_child_writer, args=(spec, finish, abandon))
    writer.start()
    try:
        yield writer
    finally:
        finish.set()
        writer.join(5)
        if writer.is_alive():
            writer.kill()
            writer.join(5)
    assert writer.exitcode == (23 if abandon else 0)


def test_process_exit_holding_mutex_revokes_partial_frame(global_spec):
    with FrameStream.create(global_spec) as host:
        with child_writer(global_spec, abandon=True) as writer:
            writer.join(15)
            assert writer.exitcode == 23
        with pytest.raises(StreamStopped, match='abandon'):
            host.wait_next(timeout=1)
        with pytest.raises(StreamStopped):
            host.latest()
    with FrameStream.create(global_spec):
        pass


def test_concurrent_process_reads_only_complete_frames(global_spec):
    with FrameStream.create(global_spec) as host:
        with child_writer(global_spec):
            previous = 0
            while previous < 40:
                packet = host.wait_next(timeout=10)
                assert packet is not None and previous < packet.seq <= 40
                previous = packet.seq
                assert packet.capture_ns <= packet.publish_ns <= packet.receive_ns
                assert np.all(packet.image == (previous, previous + 1, 255 - previous))
            assert host.wait_next(timeout=0.02) is None
        with pytest.raises(StreamStopped):
            host.latest()
    assert np.all(packet.image == (40, 41, 215))


def test_close_interrupts_wait_before_local_handles_are_freed(global_spec):
    with FrameStream.create(global_spec) as host, FrameStream.attach(global_spec) as agent:
        entered = threading.Event()
        wait = host._transport.wait

        def waiting(timeout):
            entered.set()
            return wait(timeout)

        with patch.object(host._transport, 'wait', waiting), ThreadPoolExecutor(1) as pool:
            future = pool.submit(host.wait_next, timeout=5)
            assert entered.wait(2)
            host.close()
            with pytest.raises(StreamStopped):
                future.result(timeout=2)
        with pytest.raises(StreamStopped):
            agent.latest()
    with FrameStream.create(global_spec):
        pass


def test_stop_interrupts_mutex_wait(global_spec):
    with FrameStream.create(global_spec) as host, FrameStream.attach(global_spec) as agent:
        with ThreadPoolExecutor(1) as pool, agent._transport.locked(1):
            # A Win32 mutex is recursive on its owning thread.
            with pytest.raises(StreamLockTimeout):
                pool.submit(host.wait_next, timeout=0.01).result(timeout=2)
            entered = threading.Event()
            wait = host._transport._wait

            def waiting(timeout, other=None):
                if other == host._transport._mutex:
                    entered.set()
                return wait(timeout, other)

            with patch.object(host._transport, '_wait', waiting):
                future = pool.submit(host.wait_next, timeout=5)
                assert entered.wait(2)
                agent.stop()
                with pytest.raises(StreamStopped):
                    future.result(timeout=2)
