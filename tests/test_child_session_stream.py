import struct
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import Mock

import numpy as np
import pytest

from ok.child_session.stream import (
    HEADER_SIZE, MAX_DIMENSION, MAX_PAYLOAD, FrameStream, InvalidFrame, StreamBusy,
    StreamError, StreamLockTimeout, StreamSpec, StreamStopped, StreamTransport,
)

SPEC = StreamSpec(2, 3, 4, 17, 11, bytes(range(16)))
MS = 1_000_000


def pattern(seq):
    y, x = np.indices((SPEC.height, SPEC.width), dtype=np.uint8)
    return np.stack((np.full_like(x, seq), x + seq, y ^ seq), axis=-1)


class Slot:
    """Two local handles share the same bytes, lock and wakeup events."""

    def __init__(self):
        self.data = bytearray(SPEC.capacity)
        self.mutex = threading.Lock()
        self.ready = threading.Event()
        self.waiting = threading.Event()
        self.stopped = False
        self.now = 100
        self.reader = self.endpoint()
        self.writer = self.endpoint()

    def endpoint(self):
        return Mock(spec=StreamTransport, locked=self.locked, wait=self.wait,
                    check_running=self.check_running, notify=self.ready.set, stop=self.stop)

    def clock(self):
        return self.now

    def check_running(self):
        if self.stopped:
            raise StreamStopped

    @contextmanager
    def locked(self, timeout):
        if not self.mutex.acquire(timeout=timeout):
            raise StreamLockTimeout
        try:
            self.check_running()
            with memoryview(self.data) as view:
                yield view
        finally:
            self.mutex.release()

    def wait(self, timeout):
        self.waiting.set()
        signaled = self.ready.wait(timeout)
        self.ready.clear()
        self.check_running()
        return signaled

    def stop(self):
        self.stopped = True
        self.ready.set()

    @contextmanager
    def pause_before_unlock(self, endpoint, *, fail=False):
        paused, resume = threading.Event(), threading.Event()

        @contextmanager
        def locked(timeout):
            with self.locked(timeout) as view:
                yield view
                paused.set()
                assert resume.wait(3)
                if fail:
                    raise OSError('failed to release mapping')

        endpoint.locked = locked
        try:
            yield paused
        finally:
            resume.set()
            endpoint.locked = self.locked


@pytest.fixture
def stream():
    slot = Slot()
    with FrameStream.create(SPEC, transport=slot.reader, clock=slot.clock) as host, \
            FrameStream.attach(SPEC, transport=slot.writer, clock=slot.clock) as agent:
        yield host, agent, slot
    slot.reader.close.assert_called_once_with()
    slot.writer.close.assert_called_once_with()


@pytest.mark.parametrize('delay_ms', [0, 20, 50, 100, 500])
def test_latest_complete_frame_at_consumer_speed(stream, delay_ms):
    host, agent, slot = stream
    # The producer publishes every 10 ms, including while the consumer is busy.
    available = 0
    consumed = []
    for seq in range(1, 102):
        slot.now = seq * 10 * MS
        assert agent.publish(pattern(seq), slot.now - 1) == seq
        if slot.now < available:
            continue
        slot.now += 1
        packet = host.wait_next(timeout=0)
        assert packet.spec == SPEC and packet.generation == SPEC.generation
        assert packet.seq == seq
        assert (packet.capture_ns, packet.publish_ns, packet.receive_ns) == (slot.now - 2, slot.now - 1, slot.now)
        assert packet.image.flags.c_contiguous
        np.testing.assert_array_equal(packet.image, pattern(seq), strict=True)
        assert host.wait_next(timeout=0) is None
        consumed.append(seq)
        available = packet.publish_ns + delay_ms * MS
    assert consumed == list(range(1, 102, max(1, delay_ms // 10)))


def test_resume_reads_last_publication_and_snapshots_outlive_close(stream):
    host, agent, _ = stream
    source = pattern(1)
    agent.publish(source, 10)
    source.fill(0)
    first = host.wait_next(timeout=0)
    for seq in range(2, 13):
        agent.publish(pattern(seq), seq * 5 + 10)
    last = host.wait_next(timeout=0)
    assert last.seq == 12
    np.testing.assert_array_equal(last.image, pattern(12))
    assert host.wait_next(timeout=0) is None
    last.image.fill(0)
    copy = agent.latest()
    host.close()
    agent.close()
    np.testing.assert_array_equal(first.image, pattern(1))
    np.testing.assert_array_equal(copy.image, pattern(12))


def test_recent_publications_bind_the_exact_sequence_and_capture_time(stream):
    host, agent, _ = stream
    image = pattern(1)
    agent.publish(image, 10)
    assert agent.was_published(1, 10)
    assert not agent.was_published(1, 11)
    assert not agent.was_published(2, 10)
    assert not host.was_published(1, 10)
    for _ in range(1024):
        agent.publish(image, 20)
    assert not agent.was_published(1, 10)
    assert not agent.was_published(1, 20)
    assert agent.was_published(2, 20)
    assert agent.was_published(1025, 20)


def test_filters_and_debug_snapshots_do_not_consume(stream):
    host, agent, _ = stream
    assert host.latest() is None
    agent.publish(pattern(1), 60)
    assert host.wait_next(after_seq=1, timeout=0) is None
    assert host.wait_next(min_capture_ns=61, timeout=0) is None
    assert host.latest().seq == agent.latest().seq == 1
    assert host.wait_next(min_capture_ns=60, timeout=0).seq == 1
    assert host.wait_next(after_seq=0, timeout=0) is None
    agent.publish(pattern(1), 70)  # Static scene, new capture.
    assert host.wait_next(after_seq=1, timeout=0).seq == 2


def test_spurious_wakeups_share_one_deadline(stream):
    host, agent, slot = stream
    waits = []

    def wake(timeout):
        waits.append(timeout)
        assert len(waits) <= 3
        slot.now += 5 * MS
        return True

    slot.reader.wait = wake
    assert host.wait_next(timeout=0.015) is None
    assert waits == pytest.approx([0.015, 0.010, 0.005])
    agent.publish(pattern(1), slot.now)
    assert host.wait_next(timeout=0).seq == 1


def test_late_receive_does_not_advance_cursor(stream):
    host, agent, slot = stream
    agent.publish(pattern(1), 80)

    @contextmanager
    def delayed_read(timeout):
        with slot.locked(timeout) as view:
            slot.now += 2 * MS
            yield view

    slot.reader.locked = delayed_read
    assert host.wait_next(timeout=0.001) is None
    assert host.wait_next(timeout=0).seq == 1


def test_only_one_writer_and_unmatched_attach_does_not_revoke_owner(stream):
    host, agent, slot = stream
    for spec, error in [(replace(SPEC, generation=b'x' * 16), InvalidFrame), (SPEC, StreamBusy)]:
        other = slot.endpoint()
        with pytest.raises(error):
            FrameStream.attach(spec, transport=other, clock=slot.clock)
        other.close.assert_called_once_with()
    with pytest.raises(StreamError):
        host.publish(pattern(1), 80)
    with pytest.raises(StreamError):
        agent.wait_next(timeout=0)
    agent.publish(pattern(1), 90)
    assert host.wait_next(timeout=0).seq == 1


@pytest.mark.parametrize('change', [
    dict(session_id=0xffffffff), dict(pid=1 << 32), dict(hwnd=0), dict(hwnd=1 << 64),
    dict(width=True), dict(height=0), dict(width=MAX_DIMENSION + 1),
    dict(width=MAX_DIMENSION, height=MAX_PAYLOAD // (3 * MAX_DIMENSION) + 1),
    dict(generation=bytes(15)),
])
def test_spec_rejects_invalid_or_oversized_mapping(change):
    with pytest.raises(ValueError):
        replace(SPEC, **change)


@pytest.mark.parametrize('delta', [-1, 1])
def test_wrong_mapping_length_releases_local_handle(delta):
    slot = Slot()
    slot.data = bytearray(SPEC.capacity + delta)
    with pytest.raises(InvalidFrame):
        FrameStream.create(SPEC, transport=slot.reader)
    slot.reader.close.assert_called_once_with()


@pytest.mark.parametrize('offset', [
    0, 4, 6, 8, 16, 32, 36, 40, 48, 52, 56, 60,  # v1 binding fields
    64, 68, 73, 80, 88,  # unknown state, wrong size, future capture/publication, zero sequence
])
def test_corruption_revokes_before_delivery(stream, offset):
    host, agent, slot = stream
    agent.publish(pattern(1), 80)
    slot.data[offset] ^= 1
    with pytest.raises(InvalidFrame):
        host.wait_next(timeout=0)
    with pytest.raises(StreamStopped):
        agent.publish(pattern(2), 90)


@pytest.mark.parametrize('seq', [1, (1 << 64) - 1])
def test_sequence_regression_or_writer_overflow_is_terminal(stream, seq):
    host, agent, slot = stream
    agent.publish(pattern(1), 80)
    agent.publish(pattern(2), 90)
    assert host.latest().seq == 2
    struct.pack_into('<Q', slot.data, HEADER_SIZE - 8, seq)
    if seq != 1:
        agent._observed = seq  # Simulate reaching the limit without an external sequence change.
    with pytest.raises(InvalidFrame):
        if seq == 1:
            host.wait_next(timeout=0)
        else:
            agent.publish(pattern(3), 100)
    with pytest.raises(StreamStopped):
        host.latest()


@pytest.mark.parametrize('snapshot', [False, True])
def test_single_writer_rejects_external_sequence_advance(stream, snapshot):
    host, agent, slot = stream
    agent.publish(pattern(1), 80)
    struct.pack_into('<Q', slot.data, HEADER_SIZE - 8, 9)
    stopped_under_lock = []

    def stop():
        stopped_under_lock.append(slot.mutex.locked())
        slot.stop()

    slot.writer.stop = stop
    with pytest.raises(InvalidFrame):
        if snapshot:
            agent.latest()
        else:
            agent.publish(pattern(2), 90)
    assert stopped_under_lock[0]
    with pytest.raises(StreamStopped):
        host.latest()


@pytest.mark.parametrize('image, capture', [
    (pattern(1)[:, ::-1], 90), (pattern(1)[:-1], 90), (pattern(1).astype(np.float32), 90),
    (pattern(1), 0), (pattern(1), 101),
])
def test_invalid_publication_disables_previous_snapshot(stream, image, capture):
    host, agent, _ = stream
    agent.publish(pattern(1), 80)
    with pytest.raises(InvalidFrame):
        agent.publish(image, capture)
    with pytest.raises(StreamStopped):
        host.latest()


@pytest.mark.parametrize('stop', [False, True])
def test_waiter_is_exclusive_and_wakes_on_publication_or_stop(stream, stop):
    host, agent, slot = stream
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(host.wait_next, timeout=3)
        assert slot.waiting.wait(1)
        with pytest.raises(StreamBusy):
            host.wait_next(timeout=0)
        assert agent.latest() is None
        if stop:
            agent.stop()
            with pytest.raises(StreamStopped):
                result.result(timeout=1)
        else:
            agent.publish(pattern(1), 80)
            assert result.result(timeout=1).seq == 1


def test_close_during_read_pins_handles_and_revokes_pending_delivery(stream):
    host, agent, slot = stream
    agent.publish(pattern(1), 80)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with slot.pause_before_unlock(slot.reader) as copied:
            result = pool.submit(host.latest)
            assert copied.wait(1)
            host.close()
            slot.reader.close.assert_not_called()
        with pytest.raises(StreamStopped):
            result.result(timeout=1)
    slot.reader.close.assert_called_once_with()


def test_stop_during_empty_read_takes_precedence_over_deadline(stream):
    host, agent, slot = stream
    with ThreadPoolExecutor(max_workers=1) as pool:
        with slot.pause_before_unlock(slot.reader) as checked:
            result = pool.submit(host.wait_next, timeout=0.001)
            assert checked.wait(1)
            agent.stop()
            slot.now += 2 * MS
        with pytest.raises(StreamStopped):
            result.result(timeout=1)


@pytest.mark.parametrize('fail', [False, True])
def test_reader_cannot_deliver_a_frame_while_writer_holds_lock(stream, fail):
    host, agent, slot = stream
    agent.publish(pattern(1), 80)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with slot.pause_before_unlock(slot.writer, fail=fail) as written:
            result = pool.submit(agent.publish, pattern(2), 90)
            assert written.wait(1)
            with pytest.raises(StreamLockTimeout):
                host.wait_next(timeout=0)
        if fail:
            with pytest.raises(OSError):
                result.result(timeout=1)
            with pytest.raises(StreamStopped):
                host.latest()
        else:
            assert result.result(timeout=1) == 2
            packet = host.wait_next(timeout=0)
            assert packet.seq == 2
            np.testing.assert_array_equal(packet.image, pattern(2))
