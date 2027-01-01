"""Capture and window state of a game running in a child session.

The agent captures with Windows Graphics Capture. On-demand frames arrive over
localhost TCP. A task can also open a dedicated shared-memory stream.
"""

import threading
import time
from dataclasses import dataclass
from typing import Callable

from ok.child_session.client import StreamClient
from ok.child_session.protocol import AgentError
from ok.child_session.stream import StreamBusy, StreamStopped
from ok.device.capture_methods.base import BaseCaptureMethod
from ok.device.interaction_methods.child_session import ChildSessionInteraction
from ok.util.handler import ExitEvent
from ok.util.logger import Logger

logger = Logger.get_logger(__name__)

INFO_TTL = 1.0


class ChildSessionWindow:
    """Stands in for ``HwndWindow`` while the game runs in the child session.

    ``hwnd`` is 0 on the host on purpose: the game's window handle only exists in the
    child session, so host-side Win32 code must not act on it.
    """

    is_child_session = True

    def __init__(self, client, exit_event):
        self.client = client
        self.app_exit_event = exit_event
        self.hwnd = 0
        self.hwnds = None
        self.top_hwnd = 0
        self.exe_full_path = None
        self.pos_valid = True
        self.scaling = 1.0
        self.x = self.y = 0
        # HwndWindow fields read by start checks; the game's frame needs no host-side fixing.
        self.frame_aspect_ratio = 0
        self.frame_width = self.frame_height = 0
        self.real_x_offset = self.real_y_offset = 0
        self.title = None
        self._info = {}
        self._info_time = 0
        self._info_connection = None
        self._generation = 0
        self._lock = threading.Lock()

    def invalidate(self):
        # A status request may still own the lock on a background thread.
        self._generation += 1
        self._info_time = 0

    def info(self, refresh=False) -> dict:
        with self._lock:
            generation = self._generation
            if (refresh or getattr(self.client, 'connection_id', None) is not self._info_connection
                    or time.monotonic() - self._info_time > INFO_TTL):
                try:
                    self._info = self.client.call('window_info')
                except AgentError as e:
                    logger.debug(f'child session window_info failed: {e}')
                    self._info = {}
                self._info_connection = getattr(self.client, 'connection_id', None)
                self._info_time = time.monotonic()
                if generation != self._generation:
                    self._info_time = 0
                    return {}
            return self._info

    def do_update_window_size(self):
        self.info(refresh=True)

    @property
    def exists(self) -> bool:
        return bool(self.info().get('exists'))

    @property
    def visible(self) -> bool:
        return self.exists

    @property
    def width(self) -> int:
        return int(self.info().get('width') or 0)

    @property
    def height(self) -> int:
        return int(self.info().get('height') or 0)

    window_width = width
    window_height = height

    @property
    def hwnd_title(self) -> str:
        return self.info().get('title') or ''

    @property
    def capture_target_signature(self):
        info = self.info()
        return info.get('hwnd'), info.get('width'), info.get('height')

    def is_foreground(self) -> bool:
        return bool(self.info().get('foreground'))

    def bring_to_front(self) -> bool:
        try:
            return bool(self.client.call('front').get('ok'))
        except AgentError as e:
            logger.warning(f'child session bring_to_front failed: {e}')
            return False

    @property
    def real_width(self) -> int:
        return self.width

    @property
    def real_height(self) -> int:
        return self.height

    def try_resize_to(self, resize_to) -> bool:
        return False

    def update_frame_size(self, width, height):
        pass

    def update_window(self, *args, **kwargs):
        pass

    def get_abs_cords(self, x, y):
        return x, y

    def stop(self):
        pass

    def __str__(self):
        info = self.info()
        return f'ChildSessionWindow(hwnd={info.get("hwnd")}, {info.get("width")}x{info.get("height")})'


@dataclass
class _StreamOwner:
    """Reserve the capture even while the client waits for its first frame."""

    cancelled: ExitEvent
    on_invalidated: Callable[[], None]
    stream: StreamClient | None = None
    closing: bool = False


class ChildSessionCaptureMethod(BaseCaptureMethod):
    name = 'Child Session'
    description = 'Windows Graphics Capture inside the child session'

    def __init__(self, client, window: ChildSessionWindow, exit_event):
        super().__init__()
        self.client = client
        self.hwnd_window = window
        self.exit_event = exit_event
        self._stream_lock = threading.Lock()
        self._stream_owner = None
        self._closed = False

    def is_stream_pair(self, interaction) -> bool:
        return (not self._closed and self.client is not None
                and isinstance(self.hwnd_window, ChildSessionWindow)
                and self.hwnd_window.client is self.client
                and isinstance(interaction, ChildSessionInteraction)
                and interaction.capture is self and interaction.hwnd_window is self.hwnd_window
                and interaction.client is self.client)

    def start_stream(self, *, first_frame_timeout=3.0, on_invalidated, cancelled: ExitEvent) -> StreamClient:
        with self._stream_lock:
            if self._closed or self.exit_event.is_set() or cancelled.is_set():
                raise StreamStopped('child-session capture stopped')
            if self._stream_owner is not None:
                raise StreamBusy('child-session capture already has a stream owner')
            owner = self._stream_owner = _StreamOwner(cancelled, on_invalidated)

        stream = None
        try:
            stream = self.client.start_stream(first_frame_timeout=first_frame_timeout, cancelled=cancelled,
                                              on_invalidated=lambda: self._invalidate(owner))
            stream.check_running()
            with self._stream_lock:
                if (self._stream_owner is not owner or owner.closing or self._closed
                        or self.exit_event.is_set() or cancelled.is_set()):
                    raise StreamStopped('child-session stream stopped during startup')
                owner.stream = stream
            return stream
        except BaseException:
            try:
                self._invalidate(owner)
            finally:
                if stream is not None:
                    stream.close()
            raise

    def _invalidate(self, owner, *, close=False, abort=False):
        # Keep the reservation until close returns. The client's own callback
        # can run synchronously during close or arrive later on a heartbeat.
        with self._stream_lock:
            if self._stream_owner is not owner or owner.closing:
                return
            owner.closing = True
        try:
            if close and owner.stream is None:
                owner.cancelled.set()
            try:
                owner.on_invalidated()
            finally:
                if close and owner.stream is not None:
                    if abort and isinstance(owner.stream, StreamClient):
                        owner.stream.abort()
                    else:
                        owner.stream.close()
        finally:
            with self._stream_lock:
                self._stream_owner = None

    def stop_stream(self, stream):
        with self._stream_lock:
            owner = self._stream_owner
            if owner is None or stream is None or owner.stream is not stream:
                return
        self._invalidate(owner, close=True)

    def invalidate_session(self):
        """Revoke the current owner but allow a fresh stream after reconnect."""
        self.hwnd_window.invalidate()
        with self._stream_lock:
            owner = self._stream_owner
        if owner is not None:
            self._invalidate(owner, close=True, abort=True)

    def update_stream_size(self, stream, image):
        stream.check_running()
        with self._stream_lock:
            owner = self._stream_owner
            if (self._closed or owner is None or owner.closing or owner.stream is not stream
                    or owner.cancelled.is_set() or self.exit_event.is_set()):
                raise StreamStopped('child-session stream is no longer active')
            self._size = (image.shape[1], image.shape[0])

    def close(self):
        with self._stream_lock:
            self._closed = True
            owner = self._stream_owner
        if owner is not None:
            self._invalidate(owner, close=True)

    def do_get_frame(self):
        # The agent handles debug readers without consuming the task's cursor.
        if self._closed:
            return None
        try:
            return self.client.frame()
        except AgentError as e:
            logger.debug(f'child session frame failed: {e}')
            return None

    def connected(self) -> bool:
        return not self._closed and self.hwnd_window.exists

    def clickable(self) -> bool:
        return self.connected()

    def get_abs_cords(self, x, y):
        return x, y
