"""Host-side client for the child-session agent."""

import socket
import threading
import time

import numpy as np

from ok.child_session import protocol
from ok.child_session.protocol import AgentError
from ok.child_session.stream import FrameStream, StreamError, StreamSpec, StreamStopped
from ok.util.logger import Logger

logger = Logger.get_logger(__name__)

CONNECT_TIMEOUT = 3
CALL_TIMEOUT = 15
STREAM_CALL_TIMEOUT = 3
HEARTBEAT_INTERVAL = protocol.STREAM_IDLE_TIMEOUT / 4


class AgentClient:
    """Thread-safe connection to the agent of one project. Reconnects on demand."""

    def __init__(self, project_dir: str):
        self.project_dir = project_dir
        self._lock = threading.RLock()
        self._sock = None
        self._reader = None
        self._agent = None
        self._hello = None
        self.last_error = None

    def agent_info(self):
        """The agent's state file (port, pid, session, elevated), or None."""
        return protocol.read_json(protocol.agent_file(self.project_dir))

    def close(self):
        with self._lock:
            if self._reader is not None:
                try:
                    self._reader.close()
                except OSError:
                    pass
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
            self._sock = None
            self._reader = None
            self._agent = None
            self._hello = None

    def _connect(self, timeout=CALL_TIMEOUT):
        info = self.agent_info()
        if not info or not info.get('port'):
            raise AgentError('child-session agent is not running')
        if self._sock is not None and self._agent == (info.get('pid'), info.get('port')):
            return
        self.close()
        try:
            sock = socket.create_connection((protocol.HOST, int(info['port'])), timeout=CONNECT_TIMEOUT)
        except OSError as e:
            raise AgentError(f'cannot reach the child-session agent: {e}') from e
        self._sock = sock
        try:
            sock.settimeout(timeout)
            self._reader = sock.makefile('rb')
            reply, _ = self._exchange('hello', token=info.get('token'), version=protocol.PROTOCOL_VERSION)
            if reply.get('error'):
                raise AgentError(reply['error'])
        except BaseException:
            self.close()
            raise
        self._hello = reply
        self._agent = (info.get('pid'), info.get('port'))
        logger.info(f'connected to child-session agent pid={info.get("pid")} session={reply.get("session")} '
                    f'elevated={reply.get("elevated")}')

    def _exchange(self, cmd, **kwargs):
        protocol.send_message(self._sock, dict(kwargs, cmd=cmd))
        return protocol.read_message(self._reader)

    def request(self, cmd: str, **kwargs):
        """Send one command; returns ``(reply, payload)``. Raises AgentError."""
        with self._lock:
            for attempt in (1, 2):
                try:
                    self._connect()
                    reply, payload = self._exchange(cmd, **kwargs)
                    break
                except (OSError, ConnectionError, ValueError) as e:
                    self.close()
                    if attempt == 2:
                        self.last_error = str(e)
                        raise AgentError(f'child-session agent call {cmd} failed: {e}') from e
            if reply.get('error'):
                self.last_error = reply['error']
                raise AgentError(reply['error'])
            self.last_error = None
            return reply, payload

    def call(self, cmd: str, **kwargs) -> dict:
        return self.request(cmd, **kwargs)[0]

    def try_call(self, cmd: str, **kwargs):
        try:
            return self.call(cmd, **kwargs)
        except AgentError:
            return None

    def frame(self):
        reply, payload = self.request('frame')
        if not payload:
            return None
        return np.frombuffer(payload, np.uint8).reshape(reply['h'], reply['w'], 3)

    def start_stream(self, first_frame_timeout=3.0):
        """Open a fresh authenticated control connection, independent of input."""
        return StreamClient(self.project_dir, first_frame_timeout)

    def wait_until_reachable(self, timeout: float, exit_event=None, cancelled=None) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if (exit_event is not None and exit_event.is_set()) or (cancelled and cancelled()):
                return False
            if self.try_call('ping') is not None:
                return True
            time.sleep(1)
        return False


class StreamClient:
    """One connection and generation. Never retry commands on a new socket."""

    def __init__(self, project_dir, first_frame_timeout):
        self._control = AgentClient(project_dir)
        self._closed = threading.Event()
        self._frames = None
        self._accepted = False
        self.last_status = None
        self._heartbeat = threading.Thread(target=self._monitor, name='ChildStreamHeartbeat', daemon=True)
        try:
            self._start(first_frame_timeout)
        except BaseException:
            self.close()
            raise

    def _start(self, timeout):
        try:
            self._control._connect(timeout=STREAM_CALL_TIMEOUT)
        except (OSError, ValueError) as e:
            raise AgentError('stream handshake failed') from e
        hello = self._control._hello
        if protocol.STREAM_CAPABILITY not in (hello.get('capabilities') or ()):
            raise AgentError('child-session agent does not support frame streaming')
        window = self._call('window_info')
        if (not window.get('exists') or not window.get('foreground')
                or window.get('session') != hello.get('session')):
            raise AgentError('stream requires a foreground game window in the agent session')
        try:
            self.spec = StreamSpec(window.get('session'), window.get('pid'), window.get('hwnd'),
                                   window.get('width'), window.get('height'))
        except ValueError as e:
            raise AgentError('invalid stream target') from e
        self._frames = FrameStream.create(self.spec)
        reply = self._call('stream_start', **protocol.stream_request(self.spec))
        self._accepted = True
        if reply.get('state') not in ('starting', 'running'):
            raise AgentError(f"agent failed to start the stream: {reply.get('error_type') or reply.get('state')}")
        self._heartbeat.start()
        # Consume the probe. The task's first wait must still get a fresh frame.
        try:
            first = self.wait_next(timeout=timeout)
        except StreamStopped as exc:
            # A native startup failure can signal stop before the next heartbeat.
            try:
                self.status()
            except (StreamStopped, AgentError):
                pass
            reason = self.last_status.get('error_type')
            if reason:
                raise StreamStopped(f'stream startup failed: {reason}') from exc
            raise
        if first is None:
            raise StreamError('timed out waiting for the first frame')

    def _call(self, cmd, **kwargs):
        try:
            reply, _ = self._control._exchange(cmd, **kwargs)
        except (OSError, ValueError) as e:
            self._control.close()
            raise AgentError(f'{cmd} connection failed') from e
        if reply.get('error'):
            raise AgentError(reply['error'])
        if cmd != 'window_info':
            if reply.get('ok') is not True:
                raise AgentError(f'{cmd} failed')
            self.last_status = reply
        return reply

    def _monitor(self):
        while not self._closed.wait(HEARTBEAT_INTERVAL):
            try:
                self.status()
            except (AgentError, StreamStopped):
                return

    def status(self):
        with self._control._lock:
            if self._closed.is_set():
                raise StreamStopped('stream closed')
            try:
                reply = self._call('stream_status', generation=self.spec.generation.hex())
            except AgentError:
                self._revoke()
                raise
            if reply.get('state') not in ('starting', 'running'):
                self._revoke()
            return reply

    def latest(self):
        return self._frames.latest()

    def wait_next(self, after_seq=None, min_capture_ns=None, *, timeout):
        return self._frames.wait_next(after_seq, min_capture_ns, timeout=timeout)

    def _revoke(self):
        self._closed.set()
        try:
            if self._frames is not None:
                self._frames.close()
        finally:
            self._control.close()

    def close(self):
        # Wake local readers before waiting for a pending status exchange.
        self._closed.set()
        try:
            if self._frames is not None:
                self._frames.stop()
        finally:
            with self._control._lock:
                try:
                    if self._accepted and self._control._sock is not None:
                        self._call('stream_stop', generation=self.spec.generation.hex())
                except AgentError:
                    # Disconnect also revokes ownership on the agent.
                    pass
                finally:
                    self._revoke()
        if self._heartbeat.is_alive():
            self._heartbeat.join(STREAM_CALL_TIMEOUT)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
