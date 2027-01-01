"""Single-owner WGC producer for an authenticated ChildSession connection."""

import threading
import time
from contextlib import ExitStack

import numpy as np

from .stream import FrameStream, StreamError, StreamSpec, StreamStopped

# Allow a full WGC probe plus scheduling slack. Heartbeats can retire a
# stalled generation even when the native call never returns.
STALL_TIMEOUT = 5.0


class CaptureStalled(StreamError):
    """No publication for longer than a complete native probe."""


class CaptureUnavailable(StreamError):
    """The native WGC session could not start for the bound window."""


def _open_capture(window):
    from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod

    return WindowsGraphicsCaptureMethod(window, backend='native')


class StreamWorker:
    def __init__(self, agent, owner, spec: StreamSpec):
        self.agent = agent
        self.owner = owner
        self.spec = spec
        self.thread = threading.Thread(target=self._run, name='ChildSession stream', daemon=True)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._stream = None
        self._state = 'starting'
        self._seq = self._empty_frames = 0
        self._progress = time.monotonic()
        self._last_input_seq = 0
        self._error_type = None
        self.cleanup_failed = False

    def start(self):
        self.thread.start()

    def status(self):
        self._check_health()
        with self._lock:
            return dict(ok=True, state=self._state, seq=self._seq,
                        error_type=self._error_type, empty_frames=self._empty_frames)

    def _check_health(self):
        with self._lock:
            if self._state != 'running':
                return
            stream = self._stream
            stalled = time.monotonic() - self._progress >= STALL_TIMEOUT
        try:
            if stalled:
                raise CaptureStalled
            self.agent.validate_target(self.spec)
            stream.check_running()
        except StreamStopped:
            self._revoke()
        except Exception as exc:
            self._revoke(exc)

    def check_input(self, spec, seq, capture_ns, expires_ns):
        """Final gate on the input thread, independent of the capture lock."""
        if spec != self.spec:
            raise StreamStopped('stream target or generation changed')
        self._check_health()
        with self._lock:
            if self._state != 'running':
                raise StreamStopped('stream stopped or target unavailable')
            # Even the zero-timeout Win32 stop poll can yield the input thread.
            self._stream.check_running()
            if self._cancelled():
                raise StreamStopped('agent stopping')
            if seq < self._last_input_seq or not self._stream.was_published(seq, capture_ns):
                raise StreamError('decision frame is stale or unknown')
            if not capture_ns <= time.perf_counter_ns() < expires_ns:
                raise StreamError('decision frame expired')
            self._last_input_seq = seq

    def _revoke(self, error=None):
        with self._lock:
            first = not self._stop.is_set()
            self._stop.set()
            if error is not None and not self._error_type:
                self._error_type = type(error).__name__
            if self._state in ('starting', 'running'):
                self._state = 'stopping'
            stream = self._stream
        try:
            if stream is not None:
                stream.stop()
        finally:
            if first:
                self.agent.release_stream_inputs(self)

    def stop(self, timeout=1.0):
        self._revoke()
        self.thread.join(timeout)
        if self.thread.is_alive():
            with self._lock:
                if self._state == 'stopping':
                    self._error_type = self._error_type or 'TimeoutError'
            return False
        return True

    def latest(self):
        self._check_health()
        with self._lock:
            if self._state != 'running':
                return None
            stream = self._stream
        try:
            packet = stream.latest()
        except StreamStopped:
            return None
        except Exception as exc:
            self._revoke(exc)
            return None
        if packet is not None and not self._stop.is_set():
            return packet.image
        return None

    def _cancelled(self):
        return self._stop.is_set() or self.agent.exit_event.is_set()

    def _close_resource(self, resource):
        try:
            resource.close()
        except BaseException:
            # A capture failure can be recovered after teardown. A failed
            # teardown itself cannot authorize a second writer or retirement.
            self.cleanup_failed = True
            raise

    def _run(self):
        resources = ExitStack()
        try:
            try:
                stream = resources.enter_context(FrameStream.attach(self.spec))
                with self._lock:
                    self._stream = stream
                # A legacy frame request may still own the capture.
                while not self.agent._capture_lock.acquire(timeout=.05):
                    if self._cancelled():
                        return
                    stream.check_running()
                try:
                    if not self._cancelled():
                        self._produce(stream)
                finally:
                    self.agent._capture_lock.release()
            finally:
                self._close_resource(resources)
        except StreamStopped:
            pass
        except Exception as exc:
            with self._lock:
                self._error_type = type(exc).__name__
        finally:
            with self._lock:
                self._stream = None
                self._state = 'failed' if self._error_type else 'stopped'

    def _produce(self, stream):
        def cancelled():
            stream.check_running()
            self.agent.validate_target(self.spec)
            return self._cancelled()

        capture = None
        error = None
        try:
            self.agent.validate_target(self.spec)
            self.agent._close_capture()
            if self._cancelled():
                return
            capture = _open_capture(self.agent.window)
            session = capture.session
            if session is None:
                raise CaptureUnavailable
            while not self._cancelled():
                self.agent.validate_target(self.spec)
                self.agent.window.refresh_overlays()
                # Poll cancellation within a single request. Restarting it
                # every 50 ms would discard slower GPU readbacks indefinitely.
                image = capture.get_frame_for_probe(4, cancelled=cancelled, pinned_session=session)
                capture_ns = time.perf_counter_ns()
                if self._cancelled():
                    break
                # WGC's on-demand path can silently retire and reopen a failed
                # native session. A decision must never cross that boundary.
                if capture.session is not session:
                    raise CaptureUnavailable
                self.agent.validate_target(self.spec)
                if image is None:
                    stream.check_running()
                    with self._lock:
                        self._empty_frames += 1
                    self._stop.wait(.005)
                    continue
                seq = stream.publish(np.ascontiguousarray(image), capture_ns)
                with self._lock:
                    self._seq = seq
                    self._progress = time.monotonic()
                    if not self._stop.is_set():
                        self._state = 'running'
        except StreamStopped:
            pass
        except Exception as exc:
            error = exc
        finally:
            # Expose failures before waking the host, even if the driver
            # gets stuck during teardown.
            try:
                self._revoke(error)
            finally:
                if capture is not None:
                    self._close_resource(capture)
