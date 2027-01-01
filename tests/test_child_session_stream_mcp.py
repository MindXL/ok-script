"""MCP task -> executor -> child capture -> real control sockets and Global Win32 slot."""

import queue
import sys
import threading
import time

import numpy as np
import pytest
from PIL import Image

from ok.device.capture_methods.child_session import ChildSessionCaptureMethod, ChildSessionWindow
from ok.device.interaction_methods.child_session import ChildSessionInteraction
from ok.util.handler import ExitEvent
from test_child_session_stream_agent import IMAGE, server
from test_child_session_stream_win32 import require_global_mapping
from test_mcp_runner import development, wait_run, write_task

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows Agent and shared memory')


@pytest.fixture
def child_task(server, development):
    agent, client, _, _ = server
    dev = development
    dev.executor.exit_event = ExitEvent()
    manager = dev.executor.device_manager
    manager.hwnd_window = ChildSessionWindow(client, dev.executor.exit_event)
    manager.capture_method = ChildSessionCaptureMethod(client, manager.hwnd_window, dev.executor.exit_event)
    manager.interaction = ChildSessionInteraction(manager.capture_method, manager.hwnd_window)
    frames = queue.Queue()
    dev.app.publish = lambda value: frames.put(np.full_like(IMAGE, value))

    def capture(timeout, *, cancelled, pinned_session):
        while not cancelled():
            try:
                return frames.get(timeout=.01)
            except queue.Empty:
                pass

    agent.probe.get_frame_for_probe.side_effect = capture
    yield dev, agent
    manager.capture_method.close()


def assert_fresh_idle_screenshot(dev):
    # The future publishes the terminal state before the executor clears its job.
    deadline = time.monotonic() + 2
    while dev.executor.current_job is not None and time.monotonic() < deadline:
        time.sleep(.01)
    assert dev.executor.current_job is None
    assert not dev.runner.screenshot()['cached']


def test_mcp_rejects_ordinary_agent_before_task_reset(child_task):
    dev, agent = child_task
    agent.elevated = False
    path = write_task(dev.root)
    result = wait_run(dev.runner, dev.runner.run_task(str(path))['run_id'])
    assert result['state'] == 'failed'
    assert dev.app.events == ['cleanup']
    assert dev.executor.exclusive_owner is None
    agent.legacy.do_get_frame_wait.assert_not_called()
    assert agent._worker is None


def test_stream_observation_and_return_to_on_demand(child_task):
    require_global_mapping()
    dev, agent = child_task
    dev.app.publish(1)  # The first packet belongs to the startup probe.
    run = dev.runner.run_code("""
with self.capture_stream() as stream:
    self._app.publish(2)
    packet = stream.wait_next(timeout=2)
    assert packet.seq == 2 and packet.image is self.frame
    self._app.publish(3)
    assert (self.next_frame() == 3).all()
    self._app.started.set()
    assert self._app.release.wait(3)
    assert stream.wait_next(timeout=.01) is None
    self._app.publish(4)
    assert stream.wait_next(timeout=2).seq == 4
assert self.executor.get_frame_snapshot() is None
""")
    try:
        assert dev.app.started.wait(2), dev.runner.get_run_status(run['run_id'])
        observation = dev.runner.screenshot()
        assert observation['cached']
        with Image.open(observation['path']) as image:
            assert (np.asarray(image) == 3).all()
        agent.legacy.do_get_frame_wait.assert_not_called()
    finally:
        dev.app.release.set()
    result = wait_run(dev.runner, run['run_id'])
    assert result['state'] == 'succeeded', result
    agent.probe.close.assert_called_once()
    assert_fresh_idle_screenshot(dev)
    agent.legacy.do_get_frame_wait.assert_called_once()


def test_task_binds_input_to_consumed_packet_and_recovers_with_new_pixels(child_task):
    require_global_mapping()
    dev, agent = child_task
    dev.app.publish(1)
    run = dev.runner.run_code("""
from ok.child_session.stream import StaleDecision, StreamStopped
with self.capture_stream() as stream:
    self._app.publish(2)
    packet = stream.wait_next(timeout=2)
    inputs = stream.input_for(packet, max_age=2)
    inputs.click(10, 8, key='right')
    inputs.send_key_down('a')
    self._app.publish(3)
    assert (self.next_frame() == 3).all()
    inputs.send_key_up('a')
    try:
        inputs.click(1, 2)
    except StaleDecision:
        pass
    else:
        raise AssertionError('previous task packet accepted')
    try:
        stream.recover_frame()
    except StreamStopped:
        pass
    else:
        raise AssertionError('recovered while stream was active')
frame = stream.recover_frame()
assert self.frame is frame and (frame == 71).all()
""")
    result = wait_run(dev.runner, run['run_id'])
    assert result['state'] == 'succeeded', result
    agent.input.click.assert_called_once_with(4, 10, 8, 'right', .05)
    agent.input.key_down.assert_called_once_with(4, 'a')
    agent.input.key_up.assert_called_once_with(4, 'a')
    agent.legacy.do_get_frame_wait.assert_called_once()


def test_old_agent_allows_explicit_on_demand_capture_after_start_failure(child_task, monkeypatch):
    dev, agent = child_task
    handle = agent.handle

    def legacy(cmd, request):
        reply, payload = handle(cmd, request)
        if cmd == 'hello':
            reply.pop('capabilities')
        return reply, payload

    monkeypatch.setattr(agent, 'handle', legacy)
    run = dev.runner.run_code("""
from ok.child_session.protocol import AgentError
assert self.next_frame() is not None
try:
    with self.capture_stream():
        raise AssertionError('unexpected stream')
except AgentError as error:
    assert 'does not support' in str(error)
assert self.executor.get_frame_snapshot() is None
assert self.next_frame() is not None
""")
    result = wait_run(dev.runner, run['run_id'])
    assert result['state'] == 'succeeded', result
    agent.open_capture.assert_not_called()
    assert agent.legacy.do_get_frame_wait.call_count == 2


@pytest.mark.parametrize('revocation', ['stop', 'elevation', 'replacement'])
def test_stopped_generation_cannot_supply_cached_screenshots_between_heartbeats(child_task, monkeypatch, revocation):
    from ok.child_session import host, recovery
    from ok.child_session.client import AgentClient

    require_global_mapping()
    dev, agent = child_task
    monkeypatch.setattr('ok.child_session.client.HEARTBEAT_INTERVAL', 60)
    if revocation == 'elevation':
        agent.elevated = False
        monkeypatch.setattr(host, 'settings', lambda: {'elevate': False})
    dev.app.publish(1)
    run = dev.runner.run_code("""
from ok.child_session.stream import StreamStopped
with self.capture_stream() as stream:
    self._app.publish(2)
    assert stream.wait_next(timeout=2).seq == 2
    self._app.started.set()
    assert self._app.release.wait(3)
    try:
        self.frame
    except StreamStopped:
        pass
    else:
        raise AssertionError('revoked stream returned a frame')
""")
    try:
        assert dev.app.started.wait(2), dev.runner.get_run_status(run['run_id'])
        assert dev.executor.get_frame_snapshot() is not None
        with pytest.raises(recovery.AgentBusy):
            recovery.require_idle(dev.executor)
        if revocation == 'stop':
            assert agent._worker.stop()
        elif revocation == 'elevation':
            monkeypatch.setattr(host, 'settings', lambda: {'elevate': True})
        else:
            state = dev.executor.device_manager.capture_method.client.agent_info()
            monkeypatch.setattr(AgentClient, 'agent_info', lambda self: dict(state, instance='replacement'))
        with pytest.raises(RuntimeError, match='No target frame'):
            dev.runner.screenshot()
        assert dev.executor.nullable_frame() is None
    finally:
        dev.app.release.set()
    result = wait_run(dev.runner, run['run_id'])
    assert result['state'] == 'succeeded', result
    assert dev.executor.exclusive_owner is None
    agent.legacy.do_get_frame_wait.assert_not_called()


@pytest.mark.parametrize('opening', [True, False])
def test_cancel_during_start_or_next_frame(child_task, monkeypatch, opening):
    require_global_mapping()
    from ok.child_session.stream_win32 import Win32Transport

    dev, agent = child_task
    waiting = threading.Event()
    wait = Win32Transport.wait

    def observe_wait(transport, timeout):
        if opening or dev.app.started.is_set():
            assert timeout > 1  # Prove that cancellation wakes a long wait.
            waiting.set()
        return wait(transport, timeout)

    monkeypatch.setattr(Win32Transport, 'wait', observe_wait)
    if not opening:
        dev.app.publish(1)
    run = dev.runner.run_code("""
with self.capture_stream(first_frame_timeout=10) as stream:
    self._app.started.set()
    stream.wait_next(timeout=10)
""")
    assert waiting.wait(2), dev.runner.get_run_status(run['run_id'])
    start = time.monotonic()
    dev.runner.stop_task(run['run_id'])
    result = wait_run(dev.runner, run['run_id'])
    assert time.monotonic() - start < 1
    assert result['state'] == 'cancelled', result
    assert not agent._worker.thread.is_alive()
    assert dev.executor.get_frame_snapshot() is None
    assert dev.executor.exclusive_owner is None


def test_session_invalidation_wakes_mcp_reader_and_clears_snapshots(child_task):
    require_global_mapping()
    from ok.device.DeviceManager import DeviceManager

    dev, agent = child_task
    executor = dev.executor
    manager = DeviceManager.__new__(DeviceManager)
    manager.capture_method, manager.interaction = executor.method, executor.interaction
    manager._child_session_client = manager.capture_method.client
    manager.executor = executor
    executor.device_manager = manager
    dev.app.publish(1)
    run = dev.runner.run_code("""
with self.capture_stream() as stream:
    self._app.publish(2)
    assert stream.wait_next(timeout=2).seq == 2
    self._app.started.set()
    stream.wait_next(timeout=10)
""")
    assert dev.app.started.wait(2)
    assert executor.get_frame_snapshot() is not None
    manager.invalidate_child_session()
    assert executor.get_frame_snapshot() is None
    result = wait_run(dev.runner, run['run_id'])
    assert result['state'] == 'failed' and 'StreamStopped' in result['error'], result
    assert executor.exclusive_owner is None
    agent._worker.thread.join(2)
    assert not agent._worker.thread.is_alive()
    assert manager.child_session_client().call('ping')['ok']


def test_leaked_stream_is_revoked_before_failed_task_cleanup(child_task):
    require_global_mapping()
    dev, agent = child_task
    dev.app.publish(1)
    path = write_task(dev.root, """self.context = self.capture_stream()
        stream = self.context.__enter__()
        self._app.publish(2)
        assert stream.wait_next(timeout=2).seq == 2
        raise RuntimeError('after packet')""")
    with path.open('a', encoding='utf-8') as output:
        output.write("        assert self.executor.get_frame_snapshot() is None\n"
                     "        assert self.executor.nullable_frame() is None\n")
    result = wait_run(dev.runner, dev.runner.run_task(str(path))['run_id'])
    assert result['state'] == 'failed' and 'after packet' in result['error'], result
    assert dev.app.events[-1] == 'cleanup'
    assert not agent._worker.thread.is_alive()
    assert_fresh_idle_screenshot(dev)
