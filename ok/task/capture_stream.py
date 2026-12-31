"""One consuming cursor for a single execution of a ChildSession task."""

import threading
import time

from ok.child_session.protocol import AgentError
from ok.child_session.stream import FramePacket, StreamBusy, StreamError, StreamStopped
from ok.task.exceptions import FinishedException, TaskDisabledException
from ok.util.handler import ExitEvent


class StreamPaused(StreamStopped):
    """The task may open a fresh stream after resuming."""


class TaskCaptureStream:
    """Task-facing context. The device owns the client, including its cursor."""

    def __init__(self, task, first_frame_timeout):
        self.task = task
        self.executor = executor = task.executor
        self.job = executor.current_job
        self._run = executor._capture_run
        self._first_frame_timeout = first_frame_timeout
        self._cancelled = ExitEvent()
        self._interrupted_by_pause = False
        self._client = None
        self._check_task()

    def _same_run(self):
        executor = self.executor
        return (executor.current_task is self.task and executor.current_job is self.job
                and executor._capture_run == self._run and self.task.running)

    def _check_task(self):
        executor = self.executor
        if executor.exit_event.is_set() or getattr(executor, '_destroyed', False):
            raise FinishedException()
        if not executor.is_executor_thread() or not self._same_run():
            raise StreamStopped('capture stream requires the current running task on its executor thread')
        if not self.task.enabled:
            raise TaskDisabledException()
        executor.check_enabled(check_pause=False)
        if self._interrupted_by_pause or executor.blocked_by_pause() or self.task.paused:
            raise StreamPaused('capture stream interrupted by pause')

    def __enter__(self):
        from ok.device.capture_methods.child_session import ChildSessionCaptureMethod

        self._check_task()
        executor = self.executor
        if executor._capture_stream is not None:
            raise StreamBusy('the task already has a capture stream')
        if self._cancelled.is_set():
            raise StreamStopped('capture stream context already closed')
        self._capture = executor.method
        self._interaction = executor.interaction
        if (not isinstance(self._capture, ChildSessionCaptureMethod)
                or not self._capture.is_stream_pair(self._interaction)):
            raise StreamError('capture stream requires paired ChildSession capture and interaction')

        # Only the executor thread can enter. Reserve before starting so a
        # concurrent pause/cancel can interrupt the first-frame wait too.
        with executor.lock:
            executor._capture_stream = self
            executor._clear_frame_cache_locked()
        try:
            executor.reset_scene(check_enabled=False)
            if hasattr(executor.exit_event, 'bind_stop'):
                executor.exit_event.bind_stop(self)
            self._check_task()
            self._client = self._capture.start_stream(
                first_frame_timeout=self._first_frame_timeout, on_invalidated=self._invalidate,
                cancelled=self._cancelled)
            self._check_active()
            return self
        except BaseException as error:
            self.finish()
            if isinstance(error, (AgentError, StreamError)):
                # Cancellation can race a failed handshake or startup probe.
                self._check_task()
            raise

    def _invalidate(self):
        # May run on a heartbeat/device thread. Never call the backend, scene
        # or task code from here. A delayed callback cannot clear a newer run.
        self._cancelled.set()
        with self.executor.lock:
            if self.executor._capture_stream is self:
                self.executor._clear_frame_cache_locked()

    def has_live_frame(self):
        """Snapshot readers can see a shared stop before the next heartbeat."""
        client = self._client
        if client is None or self._cancelled.is_set():
            return False
        if not self._same_run() or self.executor.exit_event.is_set():
            self._invalidate()
            return False
        try:
            client.check_running()
        except StreamError:
            self._invalidate()
            return False
        return True

    def stop(self, *, paused=False):
        """Revoke and wake readers, retaining the scope until its owner exits."""
        if paused:
            # Resume may race the wake-up, but it cannot revive this scope.
            self._interrupted_by_pause = True
        self._invalidate()
        with self.executor.lock:
            client, self._client = self._client, None
        if client is not None:
            self._capture.stop_stream(client)

    def finish(self):
        executor = self.executor
        try:
            self.stop()
        finally:
            if hasattr(executor.exit_event, 'unbind_stop'):
                executor.exit_event.unbind_stop(self)
            with executor.lock:
                owned = executor._capture_stream is self
                if owned:
                    executor._capture_stream = None
            if owned:
                executor.reset_scene(check_enabled=False)

    def __exit__(self, *exc):
        self.finish()

    def _check_active(self):
        if not self.executor.is_executor_thread():
            raise StreamBusy('only the executor thread can consume a capture stream')
        try:
            self._check_task()
            client = self._client
            if (client is None or self._cancelled.is_set() or self.executor._capture_stream is not self
                    or self.executor.method is not self._capture or self.executor.interaction is not self._interaction
                    or not self._capture.is_stream_pair(self._interaction)):
                raise StreamStopped('capture stream is no longer active for this task and device')
            client.check_running()
            return client
        except (StreamError, TaskDisabledException, FinishedException):
            self.stop()
            raise

    def wait_next(self, after_seq=None, min_capture_ns=None, *, timeout=6) -> FramePacket | None:
        """Share the task's next_frame cursor. An ordinary timeout changes no cache."""
        client = self._check_active()
        if timeout is not None and not 0 <= timeout <= threading.TIMEOUT_MAX:
            raise ValueError('invalid timeout')
        executor = self.executor
        # ExitEvent wakes us directly. A plain threading.Event has no stop
        # callback, so bound individual waits for embedders using that instead.
        limit = threading.TIMEOUT_MAX if hasattr(executor.exit_event, 'bind_stop') else 0.1
        deadline = None if timeout is None else time.monotonic() + timeout
        remaining = timeout
        try:
            while True:
                step = limit if remaining is None else min(limit, remaining)
                packet = client.wait_next(after_seq=after_seq, min_capture_ns=min_capture_ns, timeout=step)
                if packet is not None:
                    self._capture.update_stream_size(client, packet.image)
                    executor.reset_scene(check_enabled=False)
                    executor._publish_frame(packet.image, stream=self)
                    self._check_active()
                    return packet
                self._check_active()
                if deadline is not None:
                    if step == remaining:
                        return None
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
        except StreamError:
            self.stop()
            self._check_task()
            raise

    def read_frame(self, task=None, *, cached=False, timeout=6):
        executor = self.executor
        if not executor.is_executor_thread() or (task is not None and task is not self.task):
            if executor.is_executor_thread():
                self._check_active()
            # Legacy debug readers use the agent's non-consuming snapshot.
            method = executor.method
            return method.get_frame() if method is not None else None
        if cached:
            self._check_active()
            frame = executor._frame
            if frame is not None:
                return frame
        packet = self.wait_next(timeout=timeout)
        return packet.image if packet is not None else None
