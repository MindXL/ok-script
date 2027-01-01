"""Capture failure and recovery across real sockets and Global Win32 slots."""

import multiprocessing
import os
import queue
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pytest

from ok.child_session import client, protocol, stream_worker
from ok.child_session.stream import FrameStream, StreamBusy, StreamSpec, StreamStopped
from test_child_session_stream_agent import IMAGE, server
from test_child_session_stream_win32 import require_global_mapping

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows Agent and shared memory')
NEW_IMAGE = np.full_like(IMAGE, 92)


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    require_global_mapping()
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    # Inspect errors on demand except in the test exercising a real heartbeat.
    monkeypatch.setattr(client, 'HEARTBEAT_INTERVAL', 60)


@pytest.fixture
def finish_capture(server):
    """Block a single in-flight driver call after publishing the startup frame."""
    agent, *_ = server
    result = queue.Queue()
    probe = agent.probe.get_frame_for_probe
    original = probe.side_effect

    def capture(timeout, *, cancelled, pinned_session):
        if probe.call_count != 2:
            return original(timeout, cancelled=cancelled, pinned_session=pinned_session)
        probe.side_effect = original
        agent.waiting.set()
        value = result.get(timeout=10)  # Deliberately ignore cancellation.
        if isinstance(value, Exception):
            raise value
        return value

    probe.side_effect = capture
    yield result.put
    result.put(None)


def _assert_released(spec):
    # Exclusive creation fails if either endpoint still holds any of the four objects.
    with FrameStream.create(spec) as fresh:
        assert fresh.latest() is None


def _press(inputs, packet):
    # Send directly so the agent must reject a queued decision even after host invalidation.
    decision = protocol.decision_request(packet, packet.capture_ns + 60_000_000_000)
    return inputs.call('stream_input', decision=decision, action='key_down', params={'key': 'a'})


@pytest.mark.parametrize('fault', ['RuntimeError', 'StreamLockTimeout'])
def test_capture_failure_revokes_input_and_allows_fresh_recovery(server, finish_capture, monkeypatch, fault):
    agent, owner, debug, inputs = server
    released = threading.Event()
    agent.input.key_up.side_effect = lambda *args: released.set()
    with owner.start_stream() as stream:
        assert agent.waiting.wait(2)
        packet = stream.latest()
        assert _press(inputs, packet)['ok']
        lock = nullcontext()
        outcome = RuntimeError('simulated capture failure')
        if fault == 'StreamLockTimeout':
            monkeypatch.setattr('ok.child_session.stream._LOCK_TIMEOUT', .05)
            lock = stream._frames._transport.locked(1)
            outcome = NEW_IMAGE
        with lock:
            finish_capture(outcome)
            agent._worker.thread.join(2)
            assert not agent._worker.thread.is_alive()
        with pytest.raises(StreamStopped):
            stream.latest()
        status = stream.status()
        assert status['state'] == 'failed' and status['error_type'] == fault
        assert status['seq'] == 1
        with pytest.raises(protocol.AgentError, match='stopped'):
            _press(inputs, packet)
        assert released.wait(2)
        agent.input.key_down.assert_called_once_with(4, 'a')
        agent.input.key_up.assert_called_once_with(4, 'a')
    agent.probe.close.assert_called_once()
    assert not agent._capture_lock.locked()
    _assert_released(stream.spec)
    agent.legacy.do_get_frame_wait.assert_not_called()
    agent.legacy.do_get_frame_wait.return_value = NEW_IMAGE
    np.testing.assert_array_equal(debug.recover_frame(stream.spec), NEW_IMAGE)
    agent.legacy.do_get_frame_wait.assert_called_once()
    np.testing.assert_array_equal(packet.image, IMAGE)


@pytest.mark.parametrize('trigger', ['heartbeat', 'input', 'debug'])
def test_stalled_writer_is_revoked_but_capture_stays_exclusive(server, finish_capture, monkeypatch, trigger):
    agent, owner, debug, inputs = server
    clock = Mock(return_value=100.)
    monkeypatch.setattr(stream_worker, 'time', SimpleNamespace(monotonic=clock, perf_counter_ns=time.perf_counter_ns))
    if trigger == 'heartbeat':
        monkeypatch.setattr(client, 'HEARTBEAT_INTERVAL', .02)
    invalidated = threading.Event()
    with owner.start_stream(on_invalidated=invalidated.set) as stream:
        assert agent.waiting.wait(2)
        packet = stream.latest()
        clock.return_value += stream_worker.STALL_TIMEOUT - .5
        assert stream.status()['state'] == 'running'
        clock.return_value += .5
        if trigger == 'input':
            with pytest.raises(protocol.AgentError, match='stopped'):
                _press(inputs, packet)
        elif trigger == 'debug':
            assert debug.frame() is None
        if trigger != 'heartbeat':
            # Prove this command revoked the slot before asking the owner for status.
            with pytest.raises(StreamStopped):
                stream.latest()
            stream.status()
        assert invalidated.wait(2)
        assert stream.last_status['state'] == 'stopping'
        assert stream.last_status['error_type'] == 'CaptureStalled'
        with pytest.raises(StreamStopped):
            stream.latest()
        assert debug.call('ping')['ok']
        assert debug.frame() is None
        with pytest.raises(protocol.AgentError, match='stopped'):
            _press(inputs, packet)
        agent.input.key_down.assert_not_called()
        with pytest.raises(protocol.AgentError, match='released capture'):
            debug.recover_frame(stream.spec)
        with pytest.raises(protocol.AgentError, match='busy'):
            debug.start_stream()
        agent.open_capture.assert_called_once()
        agent.legacy.do_get_frame_wait.assert_not_called()
        assert agent._capture_lock.locked()
        with pytest.raises(StreamBusy):
            FrameStream.create(stream.spec)
        finish_capture(NEW_IMAGE)
        agent._worker.thread.join(2)
        assert not agent._worker.thread.is_alive()
        assert agent._worker.status()['seq'] == 1
        agent.probe.close.assert_called_once()
    _assert_released(stream.spec)
    agent.probe.get_frame_for_probe.reset_mock()
    with owner.start_stream() as replacement:
        assert replacement.spec != stream.spec
        assert replacement.latest().seq == 1
        with pytest.raises(protocol.AgentError, match='replaced'):
            _press(inputs, packet)
    _assert_released(replacement.spec)


def test_stop_wakes_reader_before_driver_returns_and_discards_late_frame(server, finish_capture, monkeypatch):
    agent, owner, _, _ = server
    spec = StreamSpec(2, 3, 4, 17, 11)
    with FrameStream.create(spec) as reader, ThreadPoolExecutor(2) as pool:
        owner.call('stream_start', **protocol.stream_request(spec))
        assert reader.wait_next(timeout=2).seq == 1
        assert agent.waiting.wait(2)
        waiting = threading.Event()
        wait = reader._transport.wait

        def observe_wait(timeout):
            waiting.set()
            return wait(timeout)

        monkeypatch.setattr(reader._transport, 'wait', observe_wait)
        pending = pool.submit(reader.wait_next, timeout=10)
        try:
            assert waiting.wait(2)
            stop = pool.submit(owner.call, 'stream_stop', generation=spec.generation.hex())
            with pytest.raises(StreamStopped):
                pending.result(2)
            assert agent._worker.thread.is_alive()
            agent.probe.close.assert_not_called()
        finally:
            finish_capture(NEW_IMAGE)
        reply = stop.result(2)
        assert reply['state'] == 'stopped' and reply['seq'] == 1
        agent.probe.close.assert_called_once()
        with pytest.raises(StreamStopped):
            reader.latest()
    _assert_released(spec)


@pytest.mark.parametrize('when', ['before', 'during'])
def test_recovery_rechecks_original_target_on_both_sides_of_capture(server, monkeypatch, when):
    import win32gui
    import win32process
    from ok.child_session import win_api

    agent, owner, debug, _ = server
    # Restore the actual Agent.validate_target against a simulated window.
    del agent.validate_target
    agent.window.client_size.return_value = (17, 11)
    monkeypatch.setattr(win_api, 'session_state', lambda session: 'Active')
    monkeypatch.setattr(win32process, 'GetWindowThreadProcessId', lambda hwnd: (1, 3))
    monkeypatch.setattr(win32gui, 'GetForegroundWindow', lambda: 4)
    with owner.start_stream() as stream:
        assert agent.waiting.wait(2)

    def resize_during_capture(timeout):
        agent.window.client_size.return_value = (18, 11)
        return NEW_IMAGE

    if when == 'before':
        monkeypatch.setattr(win32process, 'GetWindowThreadProcessId', lambda hwnd: (1, 9))
    else:
        agent.legacy.do_get_frame_wait.side_effect = resize_during_capture
    with pytest.raises(protocol.AgentError, match='target changed'):
        debug.recover_frame(stream.spec)
    assert agent.legacy.do_get_frame_wait.call_count == (0 if when == 'before' else 1)
    assert not agent._capture_lock.locked()
    _assert_released(stream.spec)


def test_new_stream_during_recovery_discards_in_flight_image(server):
    agent, owner, debug, other = server
    with owner.start_stream() as old:
        assert agent.waiting.wait(2)
    entered, resume = threading.Event(), threading.Event()

    def delayed(timeout):
        entered.set()
        assert resume.wait(5)
        return NEW_IMAGE

    agent.legacy.do_get_frame_wait.side_effect = delayed
    agent.probe.get_frame_for_probe.reset_mock()
    spec = StreamSpec(2, 3, 4, 17, 11)
    with FrameStream.create(spec) as reader, ThreadPoolExecutor(1) as pool:
        recovering = pool.submit(debug.recover_frame, old.spec)
        try:
            assert entered.wait(2)
            assert other.call('stream_start', **protocol.stream_request(spec))['state'] == 'starting'
            agent.open_capture.assert_called_once()
        finally:
            resume.set()
        with pytest.raises(protocol.AgentError, match='replaced during recovery'):
            recovering.result(2)
        np.testing.assert_array_equal(reader.wait_next(timeout=2).image, IMAGE)
        agent.legacy.close.assert_called_once()
        assert other.call('stream_stop', generation=spec.generation.hex())['state'] == 'stopped'
    with pytest.raises(protocol.AgentError, match='replaced'):
        debug.recover_frame(old.spec)
    agent.legacy.do_get_frame_wait.assert_called_once()
    _assert_released(old.spec)
    _assert_released(spec)


def _exit_with_live_stream(control, project_dir, info, ready, exit_now):
    with (patch('ok.child_session.host.settings', return_value={'elevate': True}),
          patch('ok.child_session.win_api.child_session_id', return_value=info['session']),
          patch.object(socket, 'create_connection', return_value=control),
          patch.object(client.AgentClient, 'agent_info', return_value=info)):
        stream = client.AgentClient(project_dir).start_stream()
        assert stream.latest().seq == 1
        ready.set()
        assert exit_now.wait(10)
        os._exit(23)  # No stop, context exit, socket close or atexit callbacks.


def test_host_process_exit_releases_agent_and_named_objects(server, tmp_path):
    agent, _, debug, inputs = server
    released = threading.Event()
    agent.input.key_up.side_effect = lambda *args: released.set()
    control, peer = socket.socketpair()
    serving = threading.Thread(target=agent.serve_connection, args=(peer,), daemon=True)
    serving.start()
    ctx = multiprocessing.get_context('spawn')
    ready, exit_now = ctx.Event(), ctx.Event()
    host = ctx.Process(target=_exit_with_live_stream, args=(control, str(tmp_path), debug.agent_info(), ready, exit_now))
    try:
        host.start()
        control.close()
        # The producer can enter its second probe before stream_start has
        # assigned Agent._worker. Wait for the actual owner to accept the frame.
        assert ready.wait(10) and agent.waiting.wait(2)
        # Keep the input connection open. Only loss of the owner can release this key.
        packet = agent._worker._stream.latest()
        assert _press(inputs, packet)['ok']
        exit_now.set()
        host.join(15)
        assert host.exitcode == 23
        serving.join(2)  # Must detect socket loss well before the 10-second idle timeout.
        assert not serving.is_alive()
        assert not agent._worker.thread.is_alive()
        assert released.wait(2)
        with pytest.raises(protocol.AgentError, match='stopped'):
            _press(inputs, packet)
        agent.input.key_down.assert_called_once_with(4, 'a')
        agent.input.key_up.assert_called_once_with(4, 'a')
        agent.probe.close.assert_called_once()
        _assert_released(agent._worker.spec)
        np.testing.assert_array_equal(debug.frame(), IMAGE)
    finally:
        control.close()
        if host.is_alive():
            host.kill()
            host.join(5)
        host.close()
