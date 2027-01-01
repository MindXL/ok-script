import sys
import threading
from unittest.mock import MagicMock, Mock

import numpy as np
import pytest

from ok.child_session import stream_worker
from ok.child_session.stream import StreamError, StreamSpec, StreamStopped
from ok.child_session.stream_worker import StreamWorker


@pytest.fixture
def worker(monkeypatch):
    agent = Mock(exit_event=threading.Event(), _capture_lock=threading.Lock())
    endpoint = MagicMock()
    endpoint.__enter__.return_value = endpoint
    monkeypatch.setattr(stream_worker.FrameStream, 'attach', Mock(return_value=endpoint))
    producer = StreamWorker(agent, object(), StreamSpec(2, 3, 4, 32, 24))
    yield producer, endpoint
    if producer.thread.is_alive():
        assert producer.stop()


@pytest.mark.parametrize('reason', ['expired', 'stale or unknown', 'stopping'])
def test_decision_invalidated_during_final_stop_check(worker, monkeypatch, reason):
    producer, endpoint = worker
    producer._state = 'running'
    producer._stream = endpoint
    # Isolate the final stop-event poll after the health check has passed.
    producer._check_health = Mock()
    endpoint.was_published.return_value = True
    clock = Mock()
    clock.perf_counter_ns.return_value = 150
    monkeypatch.setattr(stream_worker, 'time', clock)

    def poll():
        if reason == 'expired':
            clock.perf_counter_ns.return_value = 200
        elif reason == 'stopping':
            producer.agent.exit_event.set()
        else:
            endpoint.was_published.return_value = False

    endpoint.check_running.side_effect = poll
    with pytest.raises(StreamError, match=reason):
        producer.check_input(producer.spec, 1, 100, 200)
    assert producer._last_input_seq == 0


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows WGC implementation')
def test_stop_during_wgc_wait_cancels_locked_request(worker, monkeypatch):
    from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod

    producer, endpoint = worker
    window = producer.agent.window
    window.app_exit_event = producer.agent.exit_event
    window.exists = True
    waiting = threading.Event()
    session = Mock(closed=False, stale=False, failure='')
    captures = []

    def open_session(capture, *args):
        captures.append(capture)
        return session

    def no_frame(timeout):
        waiting.set()
        threading.Event().wait(timeout)

    session.wait.side_effect = no_frame
    monkeypatch.setattr(WindowsGraphicsCaptureMethod, 'get_capture_hwnd', lambda self: 4)
    monkeypatch.setattr(WindowsGraphicsCaptureMethod, '_open_session', open_session)
    producer.start()
    assert waiting.wait(2)
    assert not captures[0].get_frame_lock.acquire(blocking=False)
    assert producer.status()['state'] == 'starting'
    assert producer.latest() is None
    assert producer.stop(.5)
    assert producer.status()['state'] == 'stopped'
    assert not producer.agent.exit_event.is_set()
    session.cancel.assert_called()
    session.close.assert_called_once()
    endpoint.publish.assert_not_called()
    assert not producer.agent._capture_lock.locked()


def test_stop_timeout_keeps_capture_exclusive_until_close(worker, monkeypatch):
    producer, endpoint = worker
    capture = Mock()
    closing, release = threading.Event(), threading.Event()

    def close():
        closing.set()
        assert release.wait(2)

    capture.get_frame_for_probe.side_effect = RuntimeError('driver failure')
    capture.close.side_effect = close
    monkeypatch.setattr(stream_worker, '_open_capture', lambda window: capture)
    producer.start()
    try:
        assert closing.wait(1)
        endpoint.stop.assert_called()
        assert not producer.stop(.01)
        assert producer.agent._capture_lock.locked()
        assert producer.status()['state'] == 'stopping'
        assert producer.latest() is None
    finally:
        release.set()
    assert producer.stop()
    assert not producer.agent._capture_lock.locked()
    assert producer.status()['error_type'] == 'RuntimeError'
    assert not producer.cleanup_failed


@pytest.mark.parametrize('failure', ['capture', 'mapping', 'initialization'])
def test_failed_teardown_is_distinct_from_an_ordinary_capture_error(worker, monkeypatch, failure):
    producer, endpoint = worker
    capture = Mock()
    if failure == 'initialization':
        capture.session = None
    capture.get_frame_for_probe.side_effect = RuntimeError('driver failure')
    closer = endpoint.__exit__ if failure == 'mapping' else capture.close
    closer.side_effect = OSError('cleanup failure')
    monkeypatch.setattr(stream_worker, '_open_capture', lambda window: capture)
    producer.start()
    producer.thread.join(2)
    assert not producer.thread.is_alive()
    assert producer.cleanup_failed
    assert producer.status()['state'] == 'failed'
    assert not producer.agent._capture_lock.locked()
    capture.close.assert_called_once()
    endpoint.__exit__.assert_called_once()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows WGC implementation')
@pytest.mark.parametrize('blocked', ['cancel', 'close'])
def test_native_failure_revokes_input_before_blocking_teardown(worker, monkeypatch, blocked):
    from ok.device.capture_methods import windows_graphics as wgc

    producer, endpoint = worker
    producer.agent.window.app_exit_event = producer.agent.exit_event
    endpoint.publish.return_value = 1
    session = Mock(closed=False, stale=False, failure='')
    closing, resume = threading.Event(), threading.Event()

    def teardown():
        if session.closed:
            closing.set()
            assert resume.wait(3)

    def read(timeout):
        if session.wait.call_count == 1:
            return np.ones((24, 32, 3), np.uint8)
        session.closed = True
        session.failure = 'device removed'
        raise RuntimeError(session.failure)

    session.wait.side_effect = read
    getattr(session, blocked).side_effect = teardown
    monkeypatch.setattr(wgc.WindowsGraphicsCaptureMethod, 'get_capture_hwnd', lambda self: 4)
    monkeypatch.setattr(wgc.WindowsGraphicsCaptureMethod, '_open_session', lambda *args: session)
    monkeypatch.setattr(wgc.WindowsGraphicsCaptureMethod, 'crop_image', lambda self, frame: frame)
    monkeypatch.setattr(wgc, 'composite_hwnds', lambda frame, *args: frame)
    producer.start()
    try:
        assert closing.wait(2)
        assert producer.status()['state'] == 'stopping'
        assert producer.status()['error_type'] == 'RuntimeError'
        endpoint.stop.assert_called()
        captured = endpoint.publish.call_args.args[1]
        with pytest.raises(StreamStopped):
            producer.check_input(producer.spec, 1, captured, captured + 5_000_000_000)
        assert producer.agent._capture_lock.locked()
    finally:
        resume.set()
    assert producer.stop()
    session.close.assert_called_once()
    assert producer.status()['state'] == 'failed'


def test_target_changes_during_capture_discard_frame(worker, monkeypatch):
    producer, endpoint = worker
    capture = Mock()

    def replace_target(timeout, *, cancelled, pinned_session):
        producer.agent.validate_target.side_effect = ValueError('changed')
        return np.zeros((24, 32, 3), np.uint8)

    capture.get_frame_for_probe.side_effect = replace_target
    monkeypatch.setattr(stream_worker, '_open_capture', lambda window: capture)
    producer.start()
    producer.thread.join(1)
    assert producer.status()['state'] == 'failed'
    assert producer.status()['error_type'] == 'ValueError'
    endpoint.publish.assert_not_called()
    capture.close.assert_called_once()


@pytest.mark.parametrize('reopened', [True, False])
def test_native_session_retirement_ends_the_generation(worker, monkeypatch, reopened):
    producer, endpoint = worker
    capture = Mock()

    def lose_session(timeout, *, cancelled, pinned_session):
        capture.session = Mock() if reopened else None
        return np.zeros((24, 32, 3), np.uint8) if reopened else None

    capture.get_frame_for_probe.side_effect = lose_session
    monkeypatch.setattr(stream_worker, '_open_capture', lambda window: capture)
    producer.start()
    producer.thread.join(1)
    assert producer.status()['error_type'] == 'CaptureUnavailable'
    capture.get_frame_for_probe.assert_called_once()
    endpoint.publish.assert_not_called()
    capture.close.assert_called_once()


def test_host_revocation_during_empty_frames(worker, monkeypatch):
    producer, endpoint = worker
    capture = Mock()
    capture.get_frame_for_probe.return_value = None
    endpoint.check_running.side_effect = [None, StreamStopped()]
    monkeypatch.setattr(stream_worker, '_open_capture', lambda window: capture)
    producer.start()
    producer.thread.join(1)
    assert producer.status()['state'] == 'stopped'
    assert producer.status()['empty_frames'] == 1
    endpoint.publish.assert_not_called()
    capture.close.assert_called_once()


def test_stop_while_legacy_capture_is_in_flight(worker, monkeypatch):
    producer, endpoint = worker
    waiting = threading.Event()
    endpoint.check_running.side_effect = waiting.set
    open_capture = Mock()
    monkeypatch.setattr(stream_worker, '_open_capture', open_capture)
    with producer.agent._capture_lock:
        producer.start()
        assert waiting.wait(1)
        assert producer.stop(.5)
        assert producer.agent._capture_lock.locked()
    open_capture.assert_not_called()
    producer.agent._close_capture.assert_not_called()
    assert producer.status()['state'] == 'stopped'


def test_missing_native_session_fails_before_publication(worker, monkeypatch):
    producer, endpoint = worker
    monkeypatch.setattr(stream_worker, '_open_capture', Mock(side_effect=stream_worker.CaptureUnavailable))
    producer.start()
    producer.thread.join(1)
    assert producer.status()['state'] == 'failed'
    assert producer.status()['error_type'] == 'CaptureUnavailable'
    endpoint.publish.assert_not_called()
    endpoint.__exit__.assert_called_once()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows WGC implementation')
def test_slow_readback_survives_multiple_poll_intervals(worker, monkeypatch):
    from ok.device.capture_methods import windows_graphics as wgc

    producer, endpoint = worker
    window = producer.agent.window
    window.app_exit_event = producer.agent.exit_event
    window.exists = True
    session = Mock(closed=False, stale=False, failure='')
    image = np.ones((24, 32, 3), np.uint8)

    def slow_frame(timeout):
        if session.wait.call_count <= 2:
            threading.Event().wait(timeout)
            return None
        return image

    session.wait.side_effect = slow_frame
    monkeypatch.setattr(wgc.WindowsGraphicsCaptureMethod, 'get_capture_hwnd', lambda self: 4)
    monkeypatch.setattr(wgc.WindowsGraphicsCaptureMethod, '_open_session', lambda *args: session)
    monkeypatch.setattr(wgc.WindowsGraphicsCaptureMethod, 'crop_image', lambda self, frame: frame)
    monkeypatch.setattr(wgc, 'composite_hwnds', lambda frame, *args: frame)
    endpoint.publish.side_effect = StreamStopped
    producer.start()
    producer.thread.join(2)
    assert not producer.thread.is_alive()
    assert session.wait.call_count == 3
    session.request.assert_called_once()
    endpoint.publish.assert_called_once()
