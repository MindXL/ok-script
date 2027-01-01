"""Offline task integration, with a real cursor and a memory-backed frame slot."""

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from ok.child_session.protocol import AgentError, InputOutcomeUnknown
from ok.child_session.stream import FrameStream, StaleDecision, StreamBusy, StreamError, StreamStopped
from ok.device.DeviceManager import DeviceManager
from ok.device.capture_methods.child_session import ChildSessionCaptureMethod, ChildSessionWindow
from ok.device.interaction_methods.child_session import ChildSessionInteraction
from ok.task.exceptions import FinishedException, TaskDisabledException
from ok.task.task import BaseTask, TriggerTask
from ok.util.handler import ExitEvent
from test_child_session_stream import SPEC, Slot, pattern
from test_executor_jobs import make_test_executor


@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.setattr('ok.task.TaskExecutor.prevent_sleeping', Mock())
    event = ExitEvent()
    client = Mock()
    client.call.return_value = {'exists': True}
    client.frame.return_value = np.zeros((20, 30, 3), dtype=np.uint8)
    window = ChildSessionWindow(client, event)
    capture = ChildSessionCaptureMethod(client, window, event)
    executor = make_test_executor(capture, ChildSessionInteraction(capture, window))
    executor.exit_event = event
    executor.scene = Mock()
    executor.blur_overlay_processor = Mock()
    executor.sleep = Mock(side_effect=AssertionError('unexpected retry sleep'))
    executor.enable_frame_snapshots()
    app = SimpleNamespace(tr=str)

    def start(**kwargs):
        slot = app.slot = Slot()
        reader = resources.enter_context(FrameStream.create(SPEC, transport=slot.reader, clock=slot.clock))
        writer = resources.enter_context(FrameStream.attach(SPEC, transport=slot.writer, clock=slot.clock))
        app.publish = lambda n: writer.publish(pattern(n), n * 10)
        app.publish(1)
        reader.wait_next(timeout=0)  # Client startup consumes the probe.
        slot.ready.clear()
        return reader

    client.start_stream.side_effect = start
    with ExitStack() as resources:
        try:
            yield executor, client, app
        finally:
            executor.stop()
            if executor.thread and executor.thread is not threading.current_thread():
                executor.thread.join(2)
                assert not executor.thread.is_alive()
            capture.close()


@pytest.fixture
def running(runtime):
    executor, client, app = runtime
    executor.paused = False
    executor.thread = threading.current_thread()
    task = executor.current_task = BaseTask(executor, app)
    task.running = task._enabled = True
    return task, executor, client, app


def assert_empty(executor):
    assert executor.nullable_frame() is executor._last_frame is None
    assert executor._last_frame_time == 0
    assert executor.get_frame_snapshot() is None


def test_stopping_a_child_task_does_not_resume_the_paused_queue(running):
    task, executor, _, _ = running
    executor.pause()
    task.disable()
    task.unpause()
    assert executor.paused and not task.paused


@pytest.mark.parametrize('trigger', [False, True])
def test_task_rechecks_windows_agent_on_dispatch(running, trigger):
    _, executor, client, _ = running
    client.windows_session = True
    client.call.side_effect = AgentError('agent no longer ready')
    with pytest.raises(AgentError, match='no longer ready'):
        executor._prepare_task_for_run(trigger)
    client.call.assert_called_once_with('ping')
    client.frame.assert_not_called()


def test_queued_and_ordinary_tasks_never_request_a_stream(runtime):
    executor, client, app = runtime
    task = BaseTask(executor, app)
    task.config = {}
    task.capture_config = {'method': 'ChildSession'}
    executor.device_manager.ensure_capture = Mock()
    executor.onetime_tasks.append(task)
    frames = []

    def run():
        frames.extend([task.frame, task.frame, task.next_frame()])
        executor.stop()

    task.run = run
    task.enable()
    executor.device_manager.ensure_capture.assert_called_once_with(task.capture_config)
    assert executor.onetime_task_queue == [task]
    with pytest.raises(StreamStopped):
        task.capture_stream()
    executor.start()
    executor.thread.join(2)
    assert not executor.thread.is_alive()
    assert frames[0] is frames[1] is client.frame.return_value
    assert frames[2] is executor._last_frame
    assert client.frame.call_count == executor.blur_overlay_processor.next_frame.call_count == 2
    client.start_stream.assert_not_called()


def test_trigger_rerun_cannot_inherit_leaked_or_deferred_context(runtime):
    executor, client, app = runtime
    task = TriggerTask(executor, app)
    task.config = {}
    executor.trigger_tasks.append(task)
    old = []
    completed = threading.Event()

    def run():
        if not old:
            old.extend([task.capture_stream(), task.capture_stream().__enter__()])
            app.publish(2)
            task.next_frame()
            return False  # Leave the context to the scheduler.
        assert app.slot.stopped
        assert task.frame is client.frame.return_value
        with pytest.raises(StreamStopped):
            old[0].__enter__()
        with task.capture_stream() as stream:
            app.publish(2)
            with pytest.raises(StreamStopped):
                old[1].wait_next(timeout=0)
            assert stream.wait_next(timeout=0).seq == 2
        task.disable()
        completed.set()

    task.run = run
    task.enable()
    executor.start()
    assert completed.wait(2), task.info
    assert client.frame.call_count == client.start_stream.call_count == 2
    assert_empty(executor)


def test_unhandled_pause_allows_same_onetime_task_to_run_again(runtime, monkeypatch):
    executor, client, app = runtime
    notify = Mock()
    monkeypatch.setattr('ok.task.TaskExecutor.communicate.notification.emit', notify)
    task = BaseTask(executor, app)
    task.config = {}
    executor.onetime_tasks.append(task)
    started, finished = threading.Event(), threading.Event()

    def run():
        with task.capture_stream() as stream:
            if not started.is_set():
                started.set()
                stream.wait_next(timeout=10)
                raise AssertionError('pause did not interrupt the wait')
            app.publish(2)
            assert stream.wait_next(timeout=0).seq == 2
        finished.set()

    task.run = run
    task.start()
    assert started.wait(2) and app.slot.waiting.wait(2)
    task.pause()
    executor.submit(lambda: None).future.result(2)  # Barrier after scheduler cleanup.
    assert app.slot.stopped and not task.enabled and not task.running
    assert not any(call.args[2] for call in notify.call_args_list)
    assert_empty(executor)
    task.start()
    assert finished.wait(2), task.info
    assert client.start_stream.call_count == 2


def test_shared_cursor_filters_timeout_and_publication(running):
    task, executor, client, app = running
    task.next_frame()
    with task.capture_stream(first_frame_timeout=.25) as stream:
        assert client.start_stream.call_args.kwargs['first_frame_timeout'] == .25
        assert_empty(executor)
        executor.scene.reset.reset_mock()
        blur = executor.blur_overlay_processor.next_frame
        blur.reset_mock()
        app.publish(2)
        packet = stream.wait_next(timeout=0)
        assert packet.image is task.frame is executor._last_frame
        assert (executor.method.width, executor.method.height) == (SPEC.width, SPEC.height)
        timestamp = executor._last_frame_time
        packet.image.fill(0)
        app.publish(3)
        assert stream.wait_next(after_seq=3, timeout=0) is None
        assert stream.wait_next(min_capture_ns=31, timeout=0) is None
        assert task.frame is packet.image
        snapshot, captured_at = executor.get_frame_snapshot()
        np.testing.assert_array_equal(snapshot, pattern(2))
        assert captured_at == timestamp == executor._last_frame_time
        assert blur.call_count == executor.scene.reset.call_count == 1
        assert blur.call_args.args[0] is packet.image
        image = task.next_frame()
        assert stream.wait_next(after_seq=0, timeout=0) is None
        assert executor.next_frame(time_out=0) is None
        np.testing.assert_array_equal(image, pattern(3))
        np.testing.assert_array_equal(executor.get_frame_snapshot()[0], image)
        assert task.frame is executor.frame is blur.call_args.args[0] is image
        assert blur.call_count == executor.scene.reset.call_count == 2
    assert_empty(executor)
    assert task.frame is client.frame.return_value
    assert client.frame.call_count == 2


def test_other_readers_do_not_consume_or_overwrite_task_frame(running):
    task, executor, client, app = running
    other = BaseTask(executor, app)
    with task.capture_stream() as stream, ThreadPoolExecutor(1) as pool:
        app.publish(2)
        first = task.next_frame()
        app.publish(3)
        with pytest.raises(StreamBusy):
            task.capture_stream().__enter__()
        with pytest.raises(StreamBusy):
            pool.submit(stream.wait_next, timeout=0).result(1)
        with pytest.raises(StreamStopped):
            other.capture_stream()
        assert other.frame is other.next_frame() is client.frame.return_value
        assert pool.submit(task.next_frame).result(1) is client.frame.return_value
        assert task.frame is first
        np.testing.assert_array_equal(executor.get_frame_snapshot()[0], first)
        assert stream.wait_next(timeout=0).seq == 3


def test_decision_requires_exact_task_packet_and_valid_capture_age(running, monkeypatch):
    task, executor, client, app = running
    with task.capture_stream() as stream, ThreadPoolExecutor(1) as pool:
        app.publish(2)
        packet = stream.wait_next(timeout=0)
        monkeypatch.setattr('ok.task.capture_stream.time.perf_counter_ns', app.slot.clock)
        for age in (True, 0, -1, float('nan'), float('inf')):
            with pytest.raises(ValueError):
                stream.input_for(packet, max_age=age)
        with pytest.raises(StaleDecision):
            stream.input_for(replace(packet), max_age=.2)
        inputs = stream.input_for(packet, max_age=.2)
        with pytest.raises(StreamBusy):
            pool.submit(inputs.click, 1, 2).result(1)
        client.stream_input.assert_not_called()
        app.publish(3)
        assert stream.wait_next(after_seq=3, timeout=0) is None
        inputs.send_key_down('a')
        assert client.stream_input.call_args.args[1:] == (packet, 200000020, 'key_down', {'key': 'a'})
        app.slot.now = 200000020
        with pytest.raises(StaleDecision):
            inputs.move_relative(5, 6)
        assert task.frame is packet.image
        longer = stream.input_for(packet, max_age=1)
        assert task.next_frame() is not packet.image
        with pytest.raises(StaleDecision):
            longer.click(4, 5)
        inputs.send_key_up('a')  # Cleanup survives both age and cursor changes.
        assert client.stream_input.call_args.args[3] == 'key_up'
    with pytest.raises(StreamStopped):
        longer.send_key('a')
    inputs.send_key_up('a')  # Revocation already owns this release.
    assert client.stream_input.call_count == 2
    assert_empty(executor)


@pytest.mark.parametrize('outcome_type', [AgentError, InputOutcomeUnknown])
def test_failed_teardown_preserves_native_input_outcome(running, monkeypatch, outcome_type):
    task, executor, client, app = running
    outcome = outcome_type('input error')
    close = Mock(side_effect=StreamError('SetEvent failed'))
    with pytest.raises(outcome_type) as raised, task.capture_stream() as stream:
        app.publish(2)
        packet = stream.wait_next(timeout=0)
        monkeypatch.setattr('ok.task.capture_stream.time.perf_counter_ns', app.slot.clock)
        client.stream_input.side_effect = outcome
        executor.scene.reset.side_effect = RuntimeError('scene reset failed')
        with monkeypatch.context() as patch:
            patch.setattr(stream._client, 'close', close)
            stream.input_for(packet, max_age=1).move_relative_native(2, 3)
    assert raised.value is outcome
    assert any('SetEvent failed' in note for note in outcome.__notes__)
    assert any('scene reset failed' in note for note in outcome.__notes__)
    client.stream_input.assert_called_once()
    close.assert_called_once()
    assert_empty(executor)


def test_stream_exit_still_reports_teardown_failure_without_input_error(running):
    task, executor, _, _ = running
    with pytest.raises(RuntimeError, match='scene reset failed'), task.capture_stream():
        executor.scene.reset.side_effect = RuntimeError('scene reset failed')


def test_decision_rechecks_task_after_waiting_for_input_connection(running, monkeypatch):
    task, executor, client, app = running
    with task.capture_stream() as stream:
        app.publish(2)
        packet = stream.wait_next(timeout=0)
        monkeypatch.setattr('ok.task.capture_stream.time.perf_counter_ns', app.slot.clock)

        def delayed(*args, check_current):
            executor.pause()
            check_current()
            pytest.fail('sent a pending input across pause')

        client.stream_input.side_effect = delayed
        with pytest.raises(StreamStopped):
            stream.input_for(packet, max_age=.1).click(4, 5)
        assert app.slot.stopped
        assert_empty(executor)


@pytest.mark.parametrize('action,error', [
    ('pause', StreamStopped), ('task_pause', StreamStopped),
    ('disable', TaskDisabledException), ('stop', FinishedException),
])
def test_cancel_wait_wakes_next_frame_without_retry(running, action, error):
    task, executor, client, app = running
    interrupt = dict(pause=executor.pause, task_pause=task.pause, disable=task.disable, stop=executor.stop)

    def cancel():
        assert app.slot.waiting.wait(2)
        interrupt[action]()

    with task.capture_stream(), ThreadPoolExecutor(1) as pool:
        app.publish(2)
        task.next_frame()
        future = pool.submit(cancel)
        with pytest.raises(error):
            task.next_frame()
        future.result(2)
        assert_empty(executor)
        assert app.slot.stopped
    client.frame.assert_not_called()
    executor.sleep.assert_not_called()
    if error is StreamStopped:
        task.unpause()
        with task.capture_stream():
            assert_empty(executor)
            app.publish(2)
            np.testing.assert_array_equal(task.next_frame(), pattern(2))


def test_replacement_during_publication_rejects_the_in_flight_packet(running):
    task, executor, client, app = running
    manager = DeviceManager.__new__(DeviceManager)
    manager.capture_method, manager.interaction = executor.method, executor.interaction
    executor.device_manager = manager
    with task.capture_stream() as stream:
        app.publish(2)
        task.next_frame()
        app.publish(3)
        # reset_scene runs between local packet copy and cache publication.
        executor.scene.reset.side_effect = lambda: setattr(manager, 'capture_method', None)
        with pytest.raises(StreamStopped):
            stream.wait_next(timeout=0)
        assert_empty(executor)
        assert app.slot.stopped
        with pytest.raises(StreamStopped):
            task.next_frame()
    executor.blur_overlay_processor.next_frame.assert_called_once()
    client.frame.assert_not_called()


@pytest.mark.parametrize('boundary', ['disconnect', 'pause', 'replacement', 'finish'])
def test_closed_context_cannot_recover_across_a_lifecycle_change(running, boundary):
    task, executor, client, app = running
    manager = DeviceManager.__new__(DeviceManager)
    manager.capture_method, manager.interaction = executor.method, executor.interaction
    manager.executor = executor
    manager._child_session_client = client
    executor.device_manager = manager
    with task.capture_stream() as old:
        app.publish(2)
        packet = old.wait_next(timeout=0)
        bound = old.input_for(packet, max_age=1)
    client.recover_frame.return_value = pattern(3)
    assert old.recover_frame() is client.recover_frame.return_value
    assert executor.get_frame_snapshot() is not None
    if boundary == 'pause':
        executor.pause()
        task.unpause()
    elif boundary == 'replacement':
        manager.capture_method = None
    elif boundary == 'finish':
        executor._finish_capture_stream()
    else:
        manager.invalidate_child_session()
    assert_empty(executor)
    with pytest.raises(StreamStopped):
        old.recover_frame()
    client.recover_frame.assert_called_once()
    if boundary in ('disconnect', 'pause'):
        with task.capture_stream() as fresh:
            app.publish(2)
            assert fresh.wait_next(timeout=0) is not packet
            with pytest.raises(StreamStopped):
                bound.click(1, 2)
            client.stream_input.assert_not_called()


def test_in_flight_on_demand_frame_cannot_repopulate_cache_after_stream(running):
    task, executor, client, app = running

    def capture():
        with task.capture_stream():
            app.publish(2)
            task.next_frame()
        return pattern(9)

    client.frame.side_effect = capture
    assert task.next_frame() is None
    assert_empty(executor)
    executor.blur_overlay_processor.next_frame.assert_called_once()


@pytest.mark.parametrize('when', ['copy', 'blur', 'pause'])
def test_recovery_revoked_during_snapshot_or_blur_does_not_publish(running, when):
    task, executor, client, app = running
    manager = DeviceManager.__new__(DeviceManager)
    manager.capture_method, manager.interaction = executor.method, executor.interaction
    executor.device_manager = manager
    with task.capture_stream() as stream:
        app.publish(2)
        stream.wait_next(timeout=0)

    class InterruptedImage(np.ndarray):
        def copy(self):
            if when == 'copy':
                manager.capture_method = None
            if when == 'pause':
                executor.pause()
            return super().copy()

    if when == 'blur':
        executor.blur_overlay_processor.next_frame.side_effect = lambda _: setattr(manager, 'capture_method', None)
    client.recover_frame.return_value = pattern(3).view(InterruptedImage)
    with pytest.raises(StreamStopped):
        stream.recover_frame()
    assert_empty(executor)
