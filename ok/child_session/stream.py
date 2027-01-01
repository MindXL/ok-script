"""Single-slot BGR stream shared by a host reader and one child-session writer.

The mutex protects the entire slot. Notifications are hints for one consumer.
The manual-reset stop event is terminal, even when the mutex is unavailable.
"""

import math
import secrets
import struct
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable, ContextManager, Protocol

import numpy as np


class StreamError(Exception):
    """The transport could not be created or operated."""


class StreamStopped(StreamError):
    """The generation was revoked or the endpoint was closed."""


class StaleDecision(StreamError):
    """The decision frame expired or is no longer the task's current packet."""


class InvalidFrame(StreamError):
    """The slot or frame does not match the negotiated contract."""


class StreamBusy(StreamError):
    """Another writer or consuming reader already owns this slot."""


class StreamLockTimeout(StreamError):
    """Mutex contention, distinct from an ordinary wait without a new frame."""


# v1: magic, version, header bytes, total bytes, generation, session, PID,
# HWND, width, height, stride, format. Compare all immutable fields at once.
_BINDING = struct.Struct('<4sHHQ16sIIQIIII')
_FRAME = struct.Struct('<IIQQQ')  # state, payload bytes, capture_ns, publish_ns, seq
HEADER_SIZE = _BINDING.size + _FRAME.size
_BGR8 = 1
_CREATED, _ATTACHED, _PUBLISHED = range(3)
_U64_MAX = (1 << 64) - 1
_LOCK_TIMEOUT = 1.0
MAX_DIMENSION = 16384
MAX_PAYLOAD = 128 * 1024 * 1024


def _check_int(name, value, lower, upper):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f'invalid {name}')


@dataclass(frozen=True)
class StreamSpec:
    session_id: int
    pid: int
    hwnd: int
    width: int
    height: int
    generation: bytes = field(default_factory=lambda: secrets.token_bytes(16), repr=False)
    # Host-only provenance for explicit recovery after the control socket closes.
    # Not part of the shared layout, wire contract or target equality.
    _source: bytes | None = field(default=None, repr=False, compare=False, kw_only=True)

    def __post_init__(self):
        _check_int('session_id', self.session_id, 1, 0xfffffffe)
        _check_int('pid', self.pid, 1, 0xffffffff)
        _check_int('hwnd', self.hwnd, 1, _U64_MAX)
        _check_int('width', self.width, 1, MAX_DIMENSION)
        _check_int('height', self.height, 1, MAX_DIMENSION)
        if self.payload_size > MAX_PAYLOAD:
            raise ValueError('frame exceeds stream capacity limit')
        if not isinstance(self.generation, bytes) or len(self.generation) != 16:
            raise ValueError('invalid generation')

    @property
    def payload_size(self) -> int:
        return self.width * self.height * 3

    @property
    def capacity(self) -> int:
        return HEADER_SIZE + self.payload_size

    def binding(self) -> bytes:
        return _BINDING.pack(b'OKFS', 1, HEADER_SIZE, self.capacity, self.generation,
                             self.session_id, self.pid, self.hwnd, self.width, self.height,
                             self.width * 3, _BGR8)


@dataclass(frozen=True)
class FramePacket:
    spec: StreamSpec
    seq: int
    capture_ns: int
    publish_ns: int
    receive_ns: int
    image: np.ndarray = field(repr=False, compare=False)

    @property
    def generation(self) -> bytes:
        return self.spec.generation


class StreamTransport(Protocol):
    """Owned by one endpoint. Only locked() may expose the mapped bytes.

    Stop must interrupt both waits. Abandonment must signal stop before
    releasing the mutex. close() releases local resources without signalling.
    """

    def locked(self, timeout: float) -> ContextManager[memoryview]: ...
    def wait(self, timeout: float) -> bool: ...
    def notify(self) -> None: ...
    def check_running(self) -> None: ...
    def stop(self) -> None: ...
    def close(self) -> None: ...


class FrameStream:
    """Use create() on the host and attach() on the agent. Close both endpoints."""

    @classmethod
    def create(cls, spec: StreamSpec, **kwargs):
        return cls(spec, writer=False, **kwargs)

    @classmethod
    def attach(cls, spec: StreamSpec, **kwargs):
        return cls(spec, writer=True, **kwargs)

    def __init__(self, spec: StreamSpec, *, writer: bool, transport: StreamTransport | None = None,
                 clock: Callable[[], int] = time.perf_counter_ns):
        self.spec = spec
        self._binding = spec.binding()
        self._writer = writer
        self._clock = clock
        self._consumer = threading.Lock()
        self._cursor = 0
        self._observed = 0
        # Only the writer authenticates decision timestamps. Retain bounded
        # metadata, never old images or references to the mapped view.
        self._publications = [None] * 1024 if writer else None
        self._lifetime = threading.Lock()
        self._closed = False
        self._active = 0
        if transport is None:
            from .stream_win32 import Win32Transport
            transport = Win32Transport(spec, create=not writer)
        self._transport = transport
        try:
            with transport.locked(_LOCK_TIMEOUT) as slot:
                if len(slot) != spec.capacity:
                    raise InvalidFrame('incorrect mapping size')
                if writer:
                    state, *_ = self._header(slot)
                    if state != _CREATED:
                        raise StreamBusy('stream already has a writer')
                    _FRAME.pack_into(slot, _BINDING.size, _ATTACHED, 0, 0, 0, 0)
                else:
                    slot[:_BINDING.size] = self._binding
                    _FRAME.pack_into(slot, _BINDING.size, _CREATED, 0, 0, 0, 0)
        except BaseException:
            # A failed second attach must not revoke the owner's generation.
            transport.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    @contextmanager
    def _operation(self):
        # Pin handles/views across waits and copies. Never hold this lock
        # while waiting for the peer or the mapping mutex.
        with self._lifetime:
            if self._closed:
                raise StreamStopped('stream closed')
            self._active += 1
        try:
            yield self._transport
        finally:
            with self._lifetime:
                self._active -= 1
                if self._closed and not self._active:
                    self._transport.close()

    def check_running(self):
        """Check peer cancellation even when capture has no pixels to publish."""
        with self._operation() as transport:
            transport.check_running()

    def stop(self):
        with self._lifetime:
            if not self._closed:
                self._transport.stop()

    def close(self):
        """Revoke both sides now. The last local operation releases the handles."""
        with self._lifetime:
            if not self._closed:
                self._closed = True
                try:
                    self._transport.stop()
                finally:
                    if not self._active:
                        self._transport.close()

    def _header(self, slot):
        if len(slot) != self.spec.capacity or slot[:_BINDING.size] != self._binding:
            raise InvalidFrame('stream layout or target mismatch')
        state, size, capture, publish, seq = _FRAME.unpack_from(slot, _BINDING.size)
        if state == _PUBLISHED:
            if size != self.spec.payload_size or seq == 0 or not 0 < capture <= publish <= self._clock():
                raise InvalidFrame('invalid published frame')
        elif state not in (_CREATED, _ATTACHED) or size or capture or publish or seq:
            raise InvalidFrame('invalid stream state')
        return state, capture, publish, seq

    def _active_header(self, slot):
        try:
            state, capture, publish, seq = self._header(slot)
            # Readers may skip frames. Only this writer can advance the slot.
            if self._writer and (state == _CREATED or seq != self._observed):
                raise InvalidFrame('unexpected writer state or sequence')
            if seq < self._observed:
                raise InvalidFrame('frame sequence regressed')
            self._observed = seq
            return capture, publish, seq
        except InvalidFrame:
            # Revoke before unlocking so another reader cannot use the bad slot.
            self._transport.stop()
            raise

    def was_published(self, seq: int, capture_ns: int) -> bool:
        """Check a recent publication without contending with the next pixel copy."""
        records = self._publications
        return records is not None and records[seq % len(records)] == (seq, capture_ns)

    def publish(self, image: np.ndarray, capture_ns: int) -> int:
        """Publish one packed BGR image. Conversion belongs outside the mutex."""
        if not self._writer:
            raise StreamError('only the agent may publish')
        with self._operation() as transport:
            try:
                if (not isinstance(image, np.ndarray) or image.dtype != np.uint8
                        or image.shape != (self.spec.height, self.spec.width, 3)
                        or not image.flags.c_contiguous):
                    raise InvalidFrame('expected contiguous BGR8 at the bound size')
                with transport.locked(_LOCK_TIMEOUT) as slot:
                    _, _, seq = self._active_header(slot)
                    if seq == _U64_MAX:
                        raise InvalidFrame('frame sequence overflow')
                    # Invalidate the old publication before touching its pixels.
                    _FRAME.pack_into(slot, _BINDING.size, _ATTACHED, 0, 0, 0, 0)
                    slot[HEADER_SIZE:] = memoryview(image).cast('B')
                    publish_ns = self._clock()
                    if type(capture_ns) is not int or not 0 < capture_ns <= publish_ns <= _U64_MAX:
                        raise InvalidFrame('invalid frame time')
                    _FRAME.pack_into(slot, _BINDING.size, _PUBLISHED, self.spec.payload_size,
                                     capture_ns, publish_ns, seq + 1)
                    self._observed = seq + 1
                    # A polling reader can act immediately after unlock, even
                    # before notify() returns. Replace a whole immutable pair.
                    self._publications[(seq + 1) % len(self._publications)] = (seq + 1, capture_ns)
                transport.check_running()
                transport.notify()
                return seq + 1
            except BaseException:
                transport.stop()
                raise

    def _read(self, transport, timeout, after, earliest):
        image = None
        with transport.locked(timeout) as slot:
            capture, publish, seq = self._active_header(slot)
            if seq > after and capture >= earliest:
                image = np.ndarray((self.spec.height, self.spec.width, 3), dtype=np.uint8,
                                   buffer=slot, offset=HEADER_SIZE).copy()
                received = self._clock()
        transport.check_running()
        if image is None:
            return None
        return FramePacket(self.spec, seq, capture, publish, received, image)

    def latest(self) -> FramePacket | None:
        """Non-consuming snapshot for debug readers and legacy frame requests."""
        with self._operation() as transport:
            return self._read(transport, _LOCK_TIMEOUT, 0, 0)

    def wait_next(self, after_seq: int | None = None, min_capture_ns: int | None = None,
                  *, timeout: float) -> FramePacket | None:
        """Wait at most timeout seconds. A zero timeout polls the slot once."""
        if self._writer:
            raise StreamError('only the host may consume notifications')
        if not 0 <= timeout <= threading.TIMEOUT_MAX:
            raise ValueError('invalid timeout')
        if after_seq is not None:
            _check_int('after_seq', after_seq, 0, _U64_MAX)
        if min_capture_ns is not None:
            _check_int('min_capture_ns', min_capture_ns, 0, _U64_MAX)
        deadline = self._clock() + math.ceil(timeout * 1e9)
        if not self._consumer.acquire(blocking=False):
            raise StreamBusy('another consumer is waiting')
        try:
            with self._operation() as transport:
                after = max(self._cursor, after_seq or 0)
                remaining = timeout
                while True:
                    packet = self._read(transport, min(remaining, _LOCK_TIMEOUT), after, min_capture_ns or 0)
                    if packet is not None:
                        # Lock acquisition or copying can straddle the deadline.
                        # Leave late frames available for a subsequent poll.
                        if timeout > 0 and packet.receive_ns > deadline:
                            return None
                        self._cursor = packet.seq
                        return packet
                    remaining = (deadline - self._clock()) / 1e9
                    if remaining <= 0 or not transport.wait(remaining):
                        return None
                    remaining = (deadline - self._clock()) / 1e9
                    if remaining <= 0:
                        return None
        finally:
            self._consumer.release()
