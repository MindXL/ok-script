"""One consuming cursor for a single execution of a ChildSession task."""

import threading
import time
from collections.abc import Callable, Mapping

from ok.child_session import authorization
from ok.child_session.client import StreamClient, _TaskInputCheck
from ok.child_session.protocol import RELEASE_COMMANDS, AgentError, InputOutcomeUnknown
from ok.child_session.stream import FramePacket, StaleDecision, StreamBusy, StreamError, StreamStopped
from ok.device.interaction_methods.child_session import ChildSessionInteraction
from ok.task.exceptions import FinishedException, TaskDisabledException
from ok.util.handler import ExitEvent


class StreamPaused(StreamStopped):
    """The task may open a fresh stream after resuming."""


def _cleanup_preserving_input_error(cleanup, error):
    try:
        cleanup()
    except Exception as exc:
        if not isinstance(error, AgentError):
            raise
        # A teardown failure must not hide an input outcome or its transport cause.
        error.add_note(f'Capture stream cleanup failed: {exc!r}')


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
        self._packet: FramePacket | None = None
        self._spec = None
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
            self._spec = self._check_active().spec
            return self
        except BaseException as error:
            self.finish()
            if isinstance(error, (AgentError, StreamError)):
                # Cancellation can race a failed handshake or startup probe.
                self._check_task()
            raise

    def _revoke_input(self):
        client = self._client
        if isinstance(client, StreamClient):
            client.revoke_input()

    def _invalidate(self):
        # May run on a heartbeat/device thread. Never call the backend, scene
        # or task code from here. A delayed callback cannot clear a newer run.
        self._revoke_input()
        self._cancelled.set()
        with self.executor.lock:
            self._packet = None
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

    def __exit__(self, exc_type, error, traceback):
        _cleanup_preserving_input_error(self.finish, error)

    def _require_local_owner(self):
        self._check_task()
        client = self._client
        if (client is None or self._cancelled.is_set() or self.executor._capture_stream is not self
                or self.executor.method is not self._capture or self.executor.interaction is not self._interaction
                or not self._capture.is_stream_pair(self._interaction)):
            raise StreamStopped('capture stream is no longer active for this task and device')
        return client

    def _require_active(self):
        client = self._require_local_owner()
        client.check_running()
        return client

    def _check_active(self):
        if not self.executor.is_executor_thread():
            raise StreamBusy('only the executor thread can consume a capture stream')
        try:
            return self._require_active()
        except (StreamError, TaskDisabledException, FinishedException):
            self.stop()
            raise

    def _decision(self, packet: FramePacket, max_age: float):
        authorization.check_not_authorizing()
        stream = self._check_active()
        if type(max_age) not in (int, float) or not 0 < max_age <= threading.TIMEOUT_MAX:
            raise ValueError('invalid maximum decision frame age')
        if packet is not self._packet or packet is None:
            raise StaleDecision('expected the most recent packet from this task')
        expires_ns = packet.capture_ns + int(max_age * 1e9)
        return stream, expires_ns, self._interaction.client

    def _input_check(self, stream, client, packet: FramePacket, expires_ns, release):
        def check_local():
            # Defer teardown until the input connection lock is free.
            if self._require_local_owner() is not stream or self._interaction.client is not client:
                raise StreamStopped('stream input device changed')
            if not release and (packet is not self._packet or self.executor._frame is not packet.image
                                or not packet.capture_ns <= time.perf_counter_ns() < expires_ns):
                raise StaleDecision('decision frame expired or replaced')

        return _TaskInputCheck(stream, check_local)

    def submit_input(self, packet: FramePacket, action: str, /, *, max_age: float,
                     params: Mapping[str, object], expected_connection: object,
                     before_send: Callable[[], None] | None = None) -> dict:
        """Authorize one input for the latest decision frame on a pinned connection.

        Age is in seconds from capture. The callback runs at most once, under
        the input connection lock. It must return None or raise without blocking.
        Use input_for() for unconditional releases.
        """
        authorization.check_not_authorizing()
        if expected_connection is None:
            raise AgentError('submit_input requires an authenticated connection')
        if before_send is not None and not callable(before_send):
            raise AgentError('before_send must be callable')
        spec = self._spec
        size = (spec.width, spec.height) if spec is not None else None
        values = authorization.snapshot(action, params, bound=True, size=size)
        stream, expires_ns, client = self._decision(packet, max_age)
        check = self._input_check(stream, client, packet, expires_ns, False)
        refused = False

        def consume():
            nonlocal refused
            # Business exceptions, including AgentError, must propagate intact
            # without revoking a healthy stream or interfering with releases.
            if before_send is not None:
                refused = True
                authorization.authorize(before_send)
                refused = False

        try:
            check()
            return client._stream_input(stream, packet, expires_ns, action, values, check,
                                        expected_connection=expected_connection,
                                        consume=consume if before_send is not None else None)
        except StaleDecision:
            raise
        except (StreamError, AgentError, TaskDisabledException, FinishedException) as error:
            if not refused:
                _cleanup_preserving_input_error(self.stop, error)
            raise

    def input_for(self, packet: FramePacket, *, max_age: float) -> ChildSessionInteraction:
        """Bind ChildSession input to this task's latest packet. Age is in seconds from capture."""
        stream, expires_ns, client = self._decision(packet, max_age)

        def send(action, **params):
            authorization.check_not_authorizing()
            release = action in RELEASE_COMMANDS
            if release and self._cancelled.is_set():
                # Revocation owns the old generation's releases. A late up
                # must never reach the next task's input session.
                return
            self._check_active()

            try:
                check_current = self._input_check(stream, client, packet, expires_ns, release)
                check_current()
                return client.stream_input(stream, packet, expires_ns, action, params, check_current=check_current)
            except StaleDecision:
                raise
            except (StreamError, AgentError, TaskDisabledException, FinishedException) as error:
                _cleanup_preserving_input_error(self.stop, error)
                if not isinstance(error, InputOutcomeUnknown):
                    self._check_task()
                raise

        return ChildSessionInteraction(self._capture, self._interaction.hwnd_window, client, bound_call=send)

    def recover_frame(self):
        """After leaving the scope, explicitly obtain a new on-demand frame of the same target."""
        executor = self.executor

        def check_recovery():
            self._check_task()
            if (self._spec is None or not self._cancelled.is_set() or executor._capture_stream is not None
                    or executor.method is not self._capture or executor.interaction is not self._interaction
                    or not self._capture.is_stream_pair(self._interaction)):
                raise StreamStopped('recovery requires the original device and a closed stream')

        check_recovery()
        epoch = executor._frame_epoch
        executor.reset_scene(check_enabled=False)
        image = self._capture.client.recover_frame(self._spec)
        try:
            frame = executor._publish_frame(image, epoch=epoch, check_recovery=check_recovery)
            if frame is None:
                raise StreamStopped('recovery interrupted')
            # The blur callback runs outside the cache lock and may itself
            # switch devices. Never discard a newer publication on its behalf.
            check_recovery()
            return frame
        except BaseException:
            with executor.lock:
                if executor._frame_epoch == epoch and executor._last_frame is image:
                    executor._clear_frame_cache_locked()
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
                    self._packet = None
                    executor.reset_scene(check_enabled=False)
                    executor._publish_frame(packet.image, stream=self)
                    self._packet = packet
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
