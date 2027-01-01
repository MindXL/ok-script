"""Host-side client for the child-session agent."""

import socket
import threading
import time
from dataclasses import dataclass, field

import numpy as np

from ok.child_session import protocol
from ok.child_session.protocol import AgentError, InputOutcomeUnknown
from ok.child_session.stream import FrameStream, StaleDecision, StreamError, StreamSpec, StreamStopped
from ok.util.handler import ExitEvent
from ok.util.logger import Logger

logger = Logger.get_logger(__name__)

CONNECT_TIMEOUT = 3
CALL_TIMEOUT = 15
STREAM_CALL_TIMEOUT = 3
HEARTBEAT_INTERVAL = protocol.STREAM_IDLE_TIMEOUT / 4


def _relative_mouse_params(params):
    # Snapshot the validated values before a handshake or preflight can block.
    dx, dy, no_coalesce = protocol.parse_relative_mouse(params)
    return dict(dx=dx, dy=dy, no_coalesce=no_coalesce)


@dataclass(frozen=True)
class _AgentIdentity:
    pid: int
    port: int
    token: str = field(repr=False)
    session: int
    require_admin: bool
    instance: str | None


class AgentNotReady(AgentError):
    """An agent answered, but cannot be used for business commands."""

    def __init__(self, reason, reply=None):
        super().__init__(reason)
        self.status = {'error': reason}
        if isinstance(reply, dict):
            for field in ('session', 'elevated', 'project', 'pid', 'version', 'instance'):
                if field in reply:
                    self.status[field] = reply[field]


class AgentClient:
    """Thread-safe connection to the agent of one project. Reconnects on demand."""

    attempts = 2
    windows_session = True

    def __init__(self, project_dir: str):
        self.project_dir = project_dir
        self._lock = threading.RLock()
        self._sock = None
        self._reader = None
        self._agent = None
        self._hello = None
        self.connection_id = None
        self.last_error = None

    def agent_info(self):
        """The agent's state file (port, pid, session, elevated), or None."""
        return protocol.read_json(protocol.agent_file(self.project_dir))

    def close(self):
        with self._lock:
            self.connection_id = None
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

    def _identity(self):
        from ok.child_session import host
        info = self.agent_info()
        if (not isinstance(info, dict) or type(info.get('port')) is not int or not 0 < info['port'] <= 65535
                or type(info.get('pid')) is not int or info['pid'] <= 0 or type(info.get('session')) is not int
                or not isinstance(info.get('token'), str) or not info['token']):
            return None
        return _AgentIdentity(info['pid'], info['port'], info['token'], info['session'],
                              host.settings().get('elevate', True) is not False, info.get('instance'))

    def _validate_status(self, reply, identity, *, window=False):
        from ok.child_session import win_api
        session = win_api.child_session_id()
        if (session != identity.session or self._identity() != identity
                or not isinstance(reply, dict) or reply.get('instance') != identity.instance):
            raise AgentNotReady('child session, agent or elevation requirement changed')
        issue = protocol.agent_issue(reply, session, self.project_dir, identity.require_admin,
                                     pid=identity.pid, window=window)
        if issue:
            error = AgentNotReady(issue, reply)
            if (identity.require_admin and reply.get('elevated') is False and reply.get('retire_idle') is True
                    and isinstance(identity.instance, str) and identity.instance
                    and reply.get('pid') == identity.pid and 'project' in reply
                    and protocol.agent_issue(reply, session, self.project_dir, False, pid=identity.pid) is None):
                error.status['retire_idle'] = True
            raise error

    def _connect(self, timeout=CALL_TIMEOUT):
        from ok.child_session import win_api

        identity = self._identity()
        if identity is None:
            self.close()
            raise AgentError('child-session agent is not running')
        if self._sock is not None and self._agent == identity:
            if win_api.child_session_id() != identity.session:
                raise AgentNotReady('Windows child session changed')
            return
        self.close()
        try:
            self._sock = socket.create_connection((protocol.HOST, identity.port), timeout=CONNECT_TIMEOUT)
        except OSError as e:
            raise AgentError(f'cannot reach the child-session agent: {e}') from e
        try:
            self._sock.settimeout(timeout)
            self._reader = self._sock.makefile('rb')
            reply, _ = self._exchange('hello', token=identity.token, require_admin=identity.require_admin,
                                      version=protocol.PROTOCOL_VERSION)
            self._validate_status(reply, identity)
        except BaseException:
            self.close()
            raise
        self._hello = reply
        self._agent = identity
        self.connection_id = object()
        logger.info(f'connected to child-session agent pid={identity.pid} session={identity.session} '
                    f'elevated={reply.get("elevated")}')

    def _exchange(self, cmd, **kwargs):
        protocol.send_message(self._sock, dict(kwargs, cmd=cmd))
        reply, payload = protocol.read_message(self._reader, allow_payload=cmd in ('frame', 'stream_recover_frame'))
        if self.windows_session and cmd == 'window_info' and self._agent is not None:
            # Older streaming agents report the window PID but no agent PID.
            capabilities = self._hello.get('capabilities')
            if (self._agent.instance is None and 'project' not in reply and 'target_pid' not in reply
                    and 'pid' in reply and isinstance(capabilities, list) and protocol.STREAM_CAPABILITY in capabilities):
                reply['target_pid'] = reply.pop('pid')
        return reply, payload

    def _require_input_support(self, action, *, bound):
        # Only the hello on this input socket authorizes actions, even if the
        # stream's control socket or an earlier connection advertised more.
        capabilities = self._hello.get('capabilities')
        if not isinstance(capabilities, list):
            capabilities = ()
        if bound and protocol.STREAM_INPUT_CAPABILITY not in capabilities:
            raise AgentError('agent does not support decision-bound input')
        if action == protocol.RELATIVE_MOUSE_COMMAND and (
                self._hello.get('ok') is not True or protocol.RELATIVE_MOUSE_CAPABILITY not in capabilities):
            raise AgentError(f'agent does not support {protocol.RELATIVE_MOUSE_CAPABILITY}')

    def request(self, cmd: str, *, expected_connection=None, **kwargs):
        """Send one command; returns ``(reply, payload)``. Raises AgentError."""
        # A failed write or missing reply does not tell us whether the agent acted.
        attempts = self.attempts if cmd in ('ping', 'window_info', 'top_windows', 'frame') else 1
        with self._lock:
            is_input = cmd in protocol.INPUT_COMMANDS or cmd in ('front', 'stream_input')
            if is_input:
                bound = cmd == 'stream_input'
                action = kwargs.get('action') if bound else cmd
                if action == protocol.RELATIVE_MOUSE_COMMAND:
                    if bound:
                        kwargs['params'] = _relative_mouse_params(kwargs.get('params'))
                    else:
                        kwargs = _relative_mouse_params(kwargs)
            for attempt in range(1, attempts + 1):
                try:
                    self._connect()
                    if expected_connection is not None and self.connection_id is not expected_connection:
                        raise AgentNotReady('child-session connection changed before command dispatch')
                    if is_input:
                        if action == protocol.RELATIVE_MOUSE_COMMAND:
                            self._require_input_support(action, bound=bound)
                        return self._input_once(cmd, **kwargs)
                    reply, payload = self._exchange(cmd, **kwargs)
                    if self.windows_session and cmd in ('ping', 'window_info'):
                        if self._agent is None:
                            raise AgentNotReady('missing authenticated agent identity')
                        self._validate_status(reply, self._agent, window=cmd == 'window_info')
                    break
                except AgentError as e:
                    if isinstance(e, AgentNotReady):
                        self.close()
                    self.last_error = str(e)
                    raise
                except (OSError, ConnectionError, ValueError) as e:
                    self.close()
                    if attempt == attempts:
                        self.last_error = str(e)
                        raise AgentError(f'child-session agent call {cmd} failed: {e}') from e
            if reply.get('error'):
                self.last_error = reply['error']
                raise AgentError(reply['error'])
            self.last_error = None
            return reply, payload

    def _input_once(self, cmd, **kwargs):
        # From sendall onwards, even a failed write may have reached the agent.
        # Input commands always have a single attempt.
        try:
            reply, payload = self._exchange(cmd, **kwargs)
            error = reply.get('error')
            accepted = reply.get('ok') is True and 'error' not in reply
            rejected = (reply.get('ok', False) is False and isinstance(error, str) and bool(error.strip()))
            if cmd == 'front' and reply.get('ok') is False and 'error' not in reply:
                rejected = True  # Legacy foreground query returns a boolean.
            if payload or reply.get('unknown', False) is not False or not (accepted or rejected):
                raise ValueError('unconfirmed input')
        except (OSError, ValueError) as exc:
            self.close()
            action = kwargs.get('action') if cmd == 'stream_input' else cmd
            self.last_error = f'child-session {action} outcome unknown, input was not retried'
            logger.error(self.last_error)
            raise InputOutcomeUnknown(self.last_error) from exc
        if error:
            self.last_error = error
            raise AgentError(error)
        self.last_error = None
        return reply, payload

    def stream_input(self, stream, packet, expires_ns, action, params, *, check_current):
        """Preflight and submit on the ordinary input socket, without reconnecting mid-action."""
        release = action in protocol.RELEASE_COMMANDS
        if action not in protocol.INPUT_COMMANDS:
            raise ValueError('invalid stream input command')
        if action == protocol.RELATIVE_MOUSE_COMMAND:
            params = _relative_mouse_params(params)
        spec = stream.spec
        if packet.spec != spec:
            raise StaleDecision('decision frame belongs to a different stream')
        decision = protocol.decision_request(packet, expires_ns)
        with self._lock:
            try:
                self._connect()
                if (self._agent != stream._control._agent or self._hello.get('session') != spec.session_id):
                    raise StreamStopped('child-session agent changed')
                self._require_input_support(action, bound=True)
                if stream._input_socket is not None and stream._input_socket is not self._sock:
                    raise StreamStopped('stream input connection changed')
                input_socket = self._sock
                if not release:
                    # ChildSessionWindow.info() can be cached for a second.
                    window, _ = self._exchange('window_info')
                    if (not window.get('exists') or not window.get('foreground')
                            or window.get('session') != spec.session_id or window.get('target_pid') != spec.pid
                            or window.get('hwnd') != spec.hwnd or window.get('width') != spec.width
                            or window.get('height') != spec.height):
                        raise StreamStopped('stream target changed or lost focus')
            except (OSError, ValueError) as exc:
                self.close()
                raise AgentError('stream input preflight failed') from exc
            # The task may have been paused or replaced while queued on this
            # connection or during the target query. Never hold a frame mutex.
            check_current()
            if self._sock is not input_socket:
                raise StreamStopped('stream input connection changed')
            if not release and not packet.capture_ns <= time.perf_counter_ns() < expires_ns:
                raise StaleDecision('decision frame expired')
            stream._input_socket = self._sock
            return self._input_once('stream_input', action=action, params=params, decision=decision)[0]

    def call(self, cmd: str, **kwargs) -> dict:
        return self.request(cmd, **kwargs)[0]

    def try_call(self, cmd: str, **kwargs):
        try:
            return self.call(cmd, **kwargs)
        except AgentError:
            return None

    def probe(self, *, window=False):
        """Keep an unsuitable agent visible to the UI without authorizing commands."""
        with self._lock:
            try:
                info = self.call('window_info' if window else 'ping')
            except AgentNotReady as exc:
                return exc.status
            except AgentError:
                return None
            return dict(info, _connection=self.connection_id)

    def frame(self):
        reply, payload = self.request('frame')
        if not payload:
            return None
        return np.frombuffer(payload, np.uint8).reshape(reply['h'], reply['w'], 3)

    def recover_frame(self, spec: StreamSpec):
        """One fresh on-demand capture, only after the named writer has exited."""
        reply, payload = self.request('stream_recover_frame', **protocol.stream_request(spec))
        if (reply.get('ok') is not True or reply.get('w') != spec.width or reply.get('h') != spec.height
                or len(payload) != spec.payload_size):
            raise StreamStopped('could not recover a fresh frame for the original target')
        return np.frombuffer(payload, np.uint8).reshape(spec.height, spec.width, 3)

    def start_stream(self, first_frame_timeout=3.0, *, on_invalidated=None, cancelled: ExitEvent | None = None):
        """Open an independent control connection. Cancellation covers startup.

        The owner closes the returned stream to interrupt subsequent waits.
        on_invalidated runs once, possibly on the heartbeat thread.
        """
        return StreamClient(self.project_dir, first_frame_timeout, on_invalidated=on_invalidated, cancelled=cancelled)

    def wait_until_reachable(self, timeout: float, exit_event=None, cancelled=None) -> bool:
        def stopped():
            return (exit_event is not None and exit_event.is_set()) or (cancelled and cancelled())

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if stopped():
                return False
            # Each platform validates its own handshake and ping.
            if self.try_call('ping') is not None:
                return time.monotonic() < deadline and not stopped()
            time.sleep(1)
        return False


class StreamClient:
    """One connection and generation. Never retry commands on a new socket."""

    def __init__(self, project_dir, first_frame_timeout, *, on_invalidated=None, cancelled=None):
        self._control = AgentClient(project_dir)
        # Bind at the first guarded action. The device owns the socket.
        self._input_socket = None
        self._closed = threading.Event()
        self._callback_lock = threading.Lock()
        self._on_invalidated = on_invalidated
        self._frames = None
        self._accepted = False
        self.last_status = None
        self._heartbeat = threading.Thread(target=self._monitor, name='ChildStreamHeartbeat', daemon=True)
        try:
            self._start(first_frame_timeout, cancelled)
        except BaseException:
            self.close()
            raise

    def _start(self, timeout, cancelled):
        def check_cancelled():
            if cancelled is not None and cancelled.is_set():
                raise StreamStopped('stream startup cancelled')

        if not 0 <= timeout <= threading.TIMEOUT_MAX:
            raise ValueError('invalid first frame timeout')
        check_cancelled()
        try:
            self._control._connect(timeout=STREAM_CALL_TIMEOUT)
        except (OSError, ValueError) as e:
            raise AgentError('stream handshake failed') from e
        hello = self._control._hello
        if protocol.STREAM_CAPABILITY not in (hello.get('capabilities') or ()):
            raise AgentError('child-session agent does not support frame streaming')
        check_cancelled()
        window = self._call('window_info')
        if (not window.get('exists') or not window.get('foreground')
                or window.get('session') != hello.get('session')):
            raise AgentError('stream requires a foreground game window in the agent session')
        try:
            self.spec = StreamSpec(window.get('session'), window.get('target_pid'), window.get('hwnd'),
                                   window.get('width'), window.get('height'))
        except ValueError as e:
            raise AgentError('invalid stream target') from e
        check_cancelled()
        self._frames = FrameStream.create(self.spec)
        check_cancelled()
        reply = self._call('stream_start', **protocol.stream_request(self.spec))
        self._accepted = True
        if reply.get('state') not in ('starting', 'running'):
            raise AgentError(f"agent failed to start the stream: {reply.get('error_type') or reply.get('state')}")
        self._heartbeat.start()
        # Consume the probe. The task's first wait must still get a fresh frame.
        # Before start_stream returns the owner can't close this client yet.
        # Bind the stop event directly so cancellation interrupts either wait
        # (slot mutex or new frame), without polling or shortening the timeout.
        if cancelled is not None:
            cancelled.bind_stop(self._frames)
        try:
            first = self.wait_next(timeout=timeout)
        except StreamStopped as exc:
            # A failed heartbeat also notifies the task, which sets the same
            # cancellation event. Preserve the agent's startup error in that case.
            if not self._closed.is_set():
                check_cancelled()
            # A native startup failure can signal stop before the next heartbeat.
            try:
                self.status()
            except (StreamStopped, AgentError):
                pass
            reason = self.last_status.get('error_type')
            if reason:
                raise StreamStopped(f'stream startup failed: {reason}') from exc
            raise
        finally:
            if cancelled is not None:
                cancelled.unbind_stop(self._frames)
        check_cancelled()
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
        try:
            return self._query_status()
        finally:
            if self._closed.is_set():
                self._notify_invalidated()

    def _query_status(self):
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

    def _notify_invalidated(self):
        # A heartbeat failure and an explicit close may race. Never call the
        # owner with a socket or transport lock held.
        with self._callback_lock:
            callback, self._on_invalidated = self._on_invalidated, None
        if callback is not None:
            try:
                callback()
            except Exception as error:
                logger.error(f'stream invalidation callback failed: {type(error).__name__}')

    def check_running(self):
        """Check the local stop event without a control round trip."""
        if self._closed.is_set():
            raise StreamStopped('stream closed')
        self._frames.check_running()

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
            self._notify_invalidated()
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
