"""Host-side client for the child-session agent."""

import hashlib
import json
import socket
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import BinaryIO

import numpy as np

from ok.child_session import authorization, protocol
from ok.child_session.protocol import AgentError, InputOutcomeUnknown
from ok.child_session.stream import MAX_PAYLOAD, FrameStream, StaleDecision, StreamError, StreamSpec, StreamStopped
from ok.util.handler import ExitEvent
from ok.util.logger import Logger

logger = Logger.get_logger(__name__)

CONNECT_TIMEOUT = 3
CALL_TIMEOUT = 15
STREAM_CALL_TIMEOUT = 3
HEARTBEAT_INTERVAL = protocol.STREAM_IDLE_TIMEOUT / 4
_STREAM_COMMANDS = frozenset({'stream_start', 'stream_status', 'stream_stop', 'stream_recover_frame', 'stream_input'})
_RETRYABLE = frozenset({'ping', 'window_info', 'top_windows', 'frame'})

# Order local revocation and transport admission across BOTH sockets. Never
# take a client lock, invoke callbacks or do I/O while holding this lock.
_dispatch_lock = threading.Lock()


def _relative_mouse_params(params):
    # Snapshot the validated values before a handshake or preflight can block.
    dx, dy, no_coalesce = protocol.parse_relative_mouse(params)
    return dict(dx=dx, dy=dy, no_coalesce=no_coalesce)


@dataclass(frozen=True)
class _AgentIdentity:
    agent_pid: int
    port: int
    token: str = field(repr=False)
    session: int
    require_admin: bool
    instance: str | None


@dataclass(frozen=True)
class _TaskInputCheck:
    """Only the framework's local task check may be repeated after authorization."""

    stream: 'StreamClient'
    check_local: Callable[[], None]

    def __call__(self):
        self.stream.check_running()
        self.check_local()


class AgentNotReady(AgentError):
    """An agent answered, but cannot be used for business commands."""

    def __init__(self, reason, reply=None):
        super().__init__(reason)
        self.status = {'error': reason}
        if isinstance(reply, dict):
            for field in ('session', 'elevated', 'project', 'agent_pid', 'version', 'instance'):
                if field in reply:
                    self.status[field] = reply[field]


class AgentClient:
    """Thread-safe connection to the agent of one project. Reconnects on demand."""

    attempts = 2
    windows_session = True

    def __init__(self, project_dir: str):
        self.project_dir = project_dir
        self._lock = threading.RLock()
        self._sock: socket.socket | None = None
        self._reader: BinaryIO | None = None
        self._agent = None
        self._hello = None
        self._legacy_pid_layout = False
        self._generation = self._socket_generation = 0
        self.connection_id: object | None = None
        self.last_error: str | None = None

    def agent_info(self):
        """The agent's state file (port, pid, session, elevated), or None."""
        return protocol.read_json(protocol.agent_file(self.project_dir))

    def invalidate_connection(self):
        """Cancel pending commands. A write already admitted may still take effect."""
        with _dispatch_lock:
            self._generation += 1
            self.connection_id = None

        def close_stale():
            with self._lock:
                if self._socket_generation != self._generation:
                    self.close()

        if self._lock.acquire(blocking=False):
            try:
                close_stale()
            finally:
                self._lock.release()
        else:
            threading.Thread(target=close_stale, name='ChildSessionDisconnect', daemon=True).start()

    def close(self):
        with self._lock:
            with _dispatch_lock:
                if self.windows_session and self.connection_id is not None:
                    self._generation += 1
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
            self._legacy_pid_layout = False

    def _check_generation(self, generation):
        if generation != self._generation:
            raise AgentNotReady('child-session connection changed before command dispatch')

    def _identity(self):
        from ok.child_session import host
        info = self.agent_info()
        if (not isinstance(info, dict) or type(info.get('port')) is not int or not 0 < info['port'] <= 65535
                or type(info.get('pid')) is not int or info['pid'] <= 0 or type(info.get('session')) is not int
                or not isinstance(info.get('token'), str) or not info['token']
                or ('instance' in info and (not isinstance(info['instance'], str) or not info['instance']))
                or ('project' in info and info['project'] != protocol.project_key(self.project_dir))):
            return None
        return _AgentIdentity(info['pid'], info['port'], info['token'], info['session'],
                              host.settings().get('elevate', True) is not False, info.get('instance'))

    def _validate_status(self, reply, identity, *, window=False):
        from ok.child_session import win_api
        hello = self._hello
        session = win_api.child_session_id()
        if (type(session) is not int or session != identity.session or self._identity() != identity
                or not isinstance(reply, dict) or reply.get('instance') != identity.instance
                or (identity.instance is not None and ('project' not in reply or 'agent_pid' not in reply))
                or reply.get('unknown', False) is not False
                or (hello is not None and reply.get('elevated') is not hello.get('elevated'))):
            raise AgentNotReady('child session, agent or elevation requirement changed')
        issue = protocol.agent_issue(reply, session, self.project_dir, identity.require_admin,
                                     agent_pid=identity.agent_pid, window=window)
        self._check_generation(self._socket_generation)
        if issue:
            error = AgentNotReady(issue, reply)
            if (identity.require_admin and reply.get('elevated') is False and reply.get('retire_idle') is True
                    and isinstance(identity.instance, str) and identity.instance
                    and reply.get('agent_pid') == identity.agent_pid and 'project' in reply
                    and protocol.agent_issue(reply, session, self.project_dir, False,
                                             agent_pid=identity.agent_pid) is None):
                error.status['retire_idle'] = True
            raise error

    def _connect(self, timeout=CALL_TIMEOUT):
        from ok.child_session import win_api

        generation = self._generation
        identity = self._identity()
        self._check_generation(generation)
        if identity is None:
            self.close()
            raise AgentError('child-session agent is not running')
        if self._sock is not None and self._agent == identity and self._socket_generation == self._generation:
            if win_api.child_session_id() != identity.session:
                self.close()
                raise AgentNotReady('Windows child session changed')
            return
        self.close()
        self._socket_generation = self._generation
        try:
            self._sock = socket.create_connection((protocol.HOST, identity.port), timeout=CONNECT_TIMEOUT)
        except OSError as e:
            raise AgentError(f'cannot reach the child-session agent: {e}') from e
        try:
            self._sock.settimeout(timeout)
            self._reader = self._sock.makefile('rb')
            reply, _ = self._exchange('hello', token=identity.token, require_admin=identity.require_admin,
                                      version=protocol.PROTOCOL_VERSION)
            self._legacy_pid_layout = protocol.legacy_agent_pid_layout(reply)
            if self._legacy_pid_layout:
                reply = protocol.normalize_legacy_status(reply)
            self._validate_status(reply, identity)
            with _dispatch_lock:
                self._check_generation(self._socket_generation)
                self._hello = reply
                self._agent = identity
                self.connection_id = object()
        except BaseException:
            self.close()
            raise
        logger.info(f'connected to child-session agent, agent_pid={identity.agent_pid} session={identity.session} '
                    f'elevated={reply.get("elevated")}')

    def _check_agent(self):
        identity = self._agent
        if identity is None or self.connection_id is None or self._sock is None:
            raise AgentNotReady('missing authenticated agent identity')
        self._validate_status(self._hello, identity)

    def _supports(self, capability):
        capabilities = (self._hello or {}).get('capabilities')
        return (isinstance(capabilities, list) and all(isinstance(item, str) for item in capabilities)
                and capability in capabilities)

    def _stream_source(self):
        # A spec may outlive its socket or be passed to a second client. Never
        # copy the authentication token into a packet, log or recovery request.
        agent = self._agent
        fields = (protocol.project_key(self.project_dir), agent.session, agent.agent_pid, agent.port, agent.instance,
                  agent.token, agent.require_admin, self._hello['elevated'])
        return hashlib.sha256(json.dumps(fields).encode()).digest()

    def _authorize(self, cmd, params):
        if self.windows_session:
            self._check_agent()
        if cmd == protocol.RELATIVE_MOUSE_COMMAND:
            self._require_input_support(cmd, bound=False)
        if cmd not in _STREAM_COMMANDS:
            return
        if not self.windows_session or not self._supports(protocol.STREAM_CAPABILITY):
            raise AgentError('agent does not support frame streaming')
        if cmd == 'stream_input':
            self._require_input_support(params.get('action'), bound=True)
            params = params.get('decision')
        if cmd in ('stream_start', 'stream_recover_frame', 'stream_input') and (
                not isinstance(params, dict) or type(params.get('session_id')) is not int
                or params['session_id'] != self._agent.session):
            raise AgentNotReady('stream belongs to a different Windows session')

    def _prepare(self, cmd, params, stream=None, check_local=None):
        # Even serialization can yield. Finish fallible preparation before
        # admitting a write so a local failure is never an unknown outcome.
        try:
            data = protocol._encode_message(dict(params, cmd=cmd))
            if cmd != 'hello' or self._agent is not None:
                self._authorize(cmd, params)
            if stream is not None and params['action'] not in protocol.RELEASE_COMMANDS:
                stream._frames.check_running()
            if check_local is not None:
                check_local()
        except (OSError, TypeError, ValueError, OverflowError, RecursionError) as exc:
            raise AgentError(f'child-session {cmd} preparation failed') from exc
        return data

    def _prepare_once(self, cmd, params, sock, connection, stream=None, check_local=None):
        try:
            data = self._prepare(cmd, params, stream, check_local)
            self._check_dispatch(sock, connection, stream, params)
            return data
        except AgentNotReady:
            self.close()
            raise

    def _exchange(self, cmd, stream=None, check_local=None, /, **params):
        authorization.check_not_authorizing()
        # Dedicated control and preflight calls bypass request(). Never reconnect
        # here: this particular socket authenticated the command and its reply.
        sock, connection = self._sock, self.connection_id
        try:
            if sock is None:
                raise AgentNotReady('missing child-session socket')
            data = self._prepare(cmd, params, stream, check_local)
            return self._dispatch(cmd, sock, connection, data, stream, params)
        except AgentNotReady:
            self.close()
            raise

    def _check_dispatch(self, sock, connection, stream=None, params=None, *, bind=False):
        with _dispatch_lock:
            self._check_generation(self._socket_generation)
            if self._sock is not sock or self.connection_id is not connection:
                raise AgentNotReady('child-session connection changed during authorization')
            if stream is not None:
                if (stream._closed.is_set() or stream._control.connection_id is not stream._connection_id
                        or stream._input_socket is not None and stream._input_socket is not sock):
                    raise StreamStopped('stream connection changed')
                decision = params['decision']
                if params['action'] not in protocol.RELEASE_COMMANDS:
                    if stream._input_revoked:
                        raise StreamStopped('task capture invalidated before input dispatch')
                    if not decision['capture_ns'] <= time.perf_counter_ns() < decision['expires_ns']:
                        raise StaleDecision('decision frame expired')
                if bind:
                    stream._input_socket = sock

    def _dispatch(self, cmd, sock, connection, data, stream=None, params=None):
        """Admit prepared bytes on the original socket, then collect one receipt."""
        is_input = cmd in protocol.INPUT_COMMANDS or cmd in ('front', 'stream_input')
        if self.windows_session:
            self._check_dispatch(sock, connection, stream, params, bind=True)
        try:
            # Admission above commits this one write. Revocation may now run,
            # but cannot replace the socket or discard an input acknowledgement.
            sock.sendall(data)
            if cmd == 'stream_recover_frame':
                reply, payload = protocol.read_message(self._reader, max_payload=MAX_PAYLOAD)
            else:
                reply, payload = protocol.read_message(self._reader, allow_payload=cmd == 'frame')
            if is_input:
                self._validate_input_receipt(cmd, reply, payload)
            elif self.windows_session and connection is not None and cmd in ('hello', 'ping', 'window_info'):
                # Only _connect negotiates the PID layout. A later hello is a status query.
                if self._legacy_pid_layout:
                    try:
                        reply = protocol.normalize_legacy_status(reply, window=cmd == 'window_info')
                    except AgentError as exc:
                        raise AgentNotReady(str(exc)) from exc
                elif cmd == 'window_info' and 'pid' in reply and 'agent_pid' not in reply:
                    # Only a pre-instance stream handshake permits a window PID on its own.
                    if (self._agent.instance is not None or not self._supports(protocol.STREAM_CAPABILITY)
                            or any(key in self._hello for key in ('project', 'instance', 'agent_pid'))):
                        raise AgentNotReady('missing child-session agent PID')
                self._validate_status(reply, self._agent, window=cmd == 'window_info')
            elif self.windows_session and cmd in ('frame', 'stream_recover_frame', 'stream_start', 'stream_status'):
                self._check_agent()
            if cmd in ('launch', 'stream_start', 'stream_status', 'stream_stop') and (
                    reply.get('unknown', False) is not False or (reply.get('ok') is True and 'error' in reply)
                    or (reply.get('ok') is not True and not reply.get('error'))):
                self.close()
                raise AgentError(f'unconfirmed {cmd} response')
        except (OSError, ValueError) as exc:
            if not is_input:
                raise
            self.close()
            action = params.get('action') if cmd == 'stream_input' else cmd
            self.last_error = f'child-session {action} outcome unknown, input was not retried'
            logger.error(self.last_error)
            raise InputOutcomeUnknown(self.last_error) from exc
        return reply, payload

    @staticmethod
    def _validate_input_receipt(cmd, reply, payload):
        error = reply.get('error')
        accepted = reply.get('ok') is True and 'error' not in reply
        rejected = (reply.get('ok', False) is False and isinstance(error, str) and bool(error.strip()))
        if cmd == 'front' and reply.get('ok') is False and 'error' not in reply:
            rejected = True  # Legacy foreground query returns a boolean.
        if payload or reply.get('unknown', False) is not False or not (accepted or rejected):
            raise ValueError('unconfirmed input')

    def _result(self, reply, payload):
        if reply.get('error'):
            self.last_error = reply['error']
            raise AgentError(reply['error'])
        self.last_error = None
        return reply, payload

    def _require_input_support(self, action, *, bound):
        # Only the hello on this input socket authorizes actions, even if the
        # stream's control socket or an earlier connection advertised more.
        if bound and not self._supports(protocol.STREAM_INPUT_CAPABILITY):
            raise AgentError('agent does not support decision-bound input')
        if action == protocol.RELATIVE_MOUSE_COMMAND and (
                not self.windows_session or not self._supports(protocol.RELATIVE_MOUSE_CAPABILITY)):
            raise AgentError(f'agent does not support {protocol.RELATIVE_MOUSE_CAPABILITY}')

    def request(self, cmd: str, *, expected_connection=None, expected_source=None, **kwargs):
        """Send one command; returns ``(reply, payload)``. Raises AgentError."""
        authorization.check_not_authorizing()
        if not self.windows_session and cmd in _STREAM_COMMANDS:
            raise AgentError('macOS child agent does not support frame streaming')
        # A failed write or missing reply does not tell us whether the agent acted.
        generation = self._generation
        # Ordinary holds survive disconnect. A queued up may use a new socket
        # to that same authenticated instance, never a replacement agent.
        release_owner = self._agent if self.windows_session and cmd in protocol.RELEASE_COMMANDS else None
        attempts = self.attempts if cmd in _RETRYABLE else 1
        with self._lock:
            # A stale caller has no claim on a newer client's authenticated socket.
            if expected_connection is not None and self.connection_id is not expected_connection:
                raise AgentNotReady('child-session connection changed before command dispatch')
            pinned = self.windows_session and cmd not in _RETRYABLE and release_owner is None
            if pinned:
                self._check_generation(generation)
            is_input = cmd in protocol.INPUT_COMMANDS or cmd in ('front', 'stream_input')
            if is_input:
                bound = cmd == 'stream_input'
                action = kwargs.get('action') if bound else cmd
                if action == protocol.RELATIVE_MOUSE_COMMAND:
                    if bound:
                        kwargs['params'] = _relative_mouse_params(kwargs.get('params'))
                    else:
                        kwargs = _relative_mouse_params(kwargs)
            if release_owner is not None and self._agent is not None and self._agent != release_owner:
                raise AgentNotReady('child-session agent changed before release')
            for attempt in range(1, attempts + 1):
                try:
                    self._connect()
                    if pinned:
                        self._check_generation(generation)
                    if release_owner is not None and self._agent != release_owner:
                        raise AgentNotReady('child-session agent changed before release')
                    if expected_connection is not None and self.connection_id is not expected_connection:
                        raise AgentNotReady('child-session connection changed before command dispatch')
                    if expected_source is not None and (
                            not self.windows_session or self._stream_source() != expected_source):
                        raise AgentNotReady('stream agent changed before command dispatch')
                    if is_input and action == protocol.RELATIVE_MOUSE_COMMAND:
                        self._require_input_support(action, bound=bound)
                    reply, payload = self._exchange(cmd, **kwargs)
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
            return self._result(reply, payload)

    def _confirm_window(self, expected):
        info, payload = self._exchange('window_info')
        target = tuple(info.get(k) for k in ('session', 'pid', 'hwnd', 'width', 'height'))
        if (payload or 'error' in info or info.get('exists') is not True or info.get('foreground') is not True
                or any(type(value) is not int for value in target) or target != expected):
            raise AgentError('child-session target changed or lost focus')

    def _require_connection(self, expected):
        if (expected is None or self.connection_id is not expected
                or self._sock is None or self._reader is None or self._agent is None):
            raise AgentNotReady('expected the original authenticated connection')
        return self._sock

    def call_once(self, cmd: str, /, *, params: Mapping[str, object], expected_connection: object,
                  expected_window: tuple[int, int, int, int, int] | None = None,
                  before_send: Callable[[], None] | None = None) -> dict:
        """Submit one Windows input or launch on an already authenticated connection.

        Optionally recheck (session, pid, hwnd, width, height) and focus.
        The PID belongs to the process that owns the target window.
        The synchronous callback runs at most once under the connection lock.
        It must return None or raise, without blocking or calling a client.
        Revocation can still prevent the write after authorization is consumed.
        """
        authorization.check_not_authorizing()
        if not self.windows_session:
            raise AgentError('call_once requires a Windows child session')
        if before_send is not None and not callable(before_send):
            raise AgentError('before_send must be callable')
        if expected_window is not None and (
                type(expected_window) is not tuple or len(expected_window) != 5
                or any(type(v) is not int or v <= 0 for v in expected_window)):
            raise AgentError('invalid expected_window')
        size = expected_window[3:] if expected_window is not None else None
        values = authorization.snapshot(cmd, params, size=size)
        with self._lock:
            sock = self._require_connection(expected_connection)
            try:
                if expected_window is not None:
                    self._confirm_window(expected_window)
                data = self._prepare_once(cmd, values, sock, expected_connection)
            except (OSError, ValueError) as exc:
                self.close()
                raise AgentError('child-session window check failed') from exc

            # Keep business exceptions outside transport handlers. In particular,
            # an OSError from the callback does not imply any input was written.
            if before_send is not None:
                authorization.authorize(before_send)
            try:
                reply, payload = self._dispatch(cmd, sock, expected_connection, data)
            except (OSError, ValueError) as exc:
                self.close()
                raise AgentError(f'child-session agent call {cmd} failed: {exc}') from exc
            return self._result(reply, payload)[0]

    def stream_input(self, stream, packet, expires_ns, action, params, *, check_current):
        """Preflight and submit on the ordinary input socket, without reconnecting mid-action."""
        return self._stream_input(stream, packet, expires_ns, action, params, check_current)

    def _stream_input(self, stream, packet, expires_ns, action, params, check_current, *,
                      expected_connection=None, consume=None):
        authorization.check_not_authorizing()
        generation = self._generation
        if not self.windows_session:
            raise AgentError('macOS child agent does not support frame streaming')
        origin = stream._input_origin
        if origin is not None and origin[0] is self and origin[1] != generation:
            raise StreamStopped('stream input connection changed')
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
                self._check_generation(generation)
                if expected_connection is None:
                    self._connect()
                else:
                    self._require_connection(expected_connection)
                if (self._agent != stream._control._agent or self._hello.get('session') != spec.session_id
                        or (spec._source is not None and self._stream_source() != spec._source)):
                    raise StreamStopped('child-session agent changed')
                self._check_generation(generation)
                self._require_input_support(action, bound=True)
                if stream._input_socket is not None and stream._input_socket is not self._sock:
                    raise StreamStopped('stream input connection changed')
                input_socket = self._sock
                if not release:
                    # ChildSessionWindow.info() can be cached for a second.
                    window, _ = self._exchange('window_info')
                    target = (window.get('pid'), window.get('hwnd'), window.get('width'), window.get('height'))
                    if (window.get('exists') is not True or window.get('foreground') is not True
                            or any(type(value) is not int for value in target)
                            or target != (spec.pid, spec.hwnd, spec.width, spec.height)):
                        raise StreamStopped('stream target changed or lost focus')
            except AgentNotReady as exc:
                raise StreamStopped('stream agent changed during preflight') from exc
            except (OSError, ValueError) as exc:
                self.close()
                raise AgentError('stream input preflight failed') from exc
            # The task may have been paused or replaced while queued on this
            # connection or during the target query. Never hold a frame mutex.
            check_current()
            if (self._sock is not input_socket or self._agent != stream._control._agent
                    or stream._control.connection_id is not stream._connection_id):
                raise StreamStopped('stream input connection changed')
            request = dict(action=action, params=params, decision=decision)
            local = check_current.check_local if isinstance(check_current, _TaskInputCheck) else None
            if expected_connection is not None:
                if local is None:
                    raise AgentError('authorized stream input requires a task decision')
                # All control and business socket probes, serialization, identity
                # reads and capability checks precede the one-use permit.
                data = self._prepare_once('stream_input', request, input_socket, expected_connection, stream, local)
                if consume is not None:
                    consume()
                    # Poll only the local stop event here. check_running() on
                    # StreamClient would read the agent state and policy again.
                    stream._frames.check_running()
                    local()
                result = self._dispatch('stream_input', input_socket, expected_connection, data, stream, request)
                return self._result(*result)[0]
            try:
                result = self._exchange('stream_input', stream, local, **request)
                return self._result(*result)[0]
            except AgentNotReady as exc:
                raise StreamStopped('stream agent changed before dispatch') from exc

    def call(self, cmd: str, **kwargs) -> dict:
        return self.request(cmd, **kwargs)[0]

    def try_call(self, cmd: str, **kwargs):
        authorization.check_not_authorizing()
        try:
            return self.call(cmd, **kwargs)
        except AgentError:
            return None

    def probe(self, *, window=False):
        """Keep an unsuitable agent visible to the UI without authorizing commands."""
        authorization.check_not_authorizing()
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
        w, h = reply.get('w'), reply.get('h')
        if (type(w) is not int or type(h) is not int or w <= 0 or h <= 0 or len(payload) != w * h * 3
                or reply.get('ok', True) is not True or reply.get('unknown', False) is not False):
            raise AgentError('invalid child frame dimensions or length')
        return np.frombuffer(payload, np.uint8).reshape(h, w, 3)

    def recover_frame(self, spec: StreamSpec):
        """One fresh on-demand capture, only after the named writer has exited."""
        reply, payload = self.request('stream_recover_frame', expected_source=spec._source,
                                      **protocol.stream_request(spec))
        if (reply.get('ok') is not True or reply.get('unknown', False) is not False
                or type(reply.get('w')) is not int or type(reply.get('h')) is not int
                or reply['w'] != spec.width or reply['h'] != spec.height
                or len(payload) != spec.payload_size):
            raise StreamStopped('could not recover a fresh frame for the original target')
        return np.frombuffer(payload, np.uint8).reshape(spec.height, spec.width, 3)

    def start_stream(self, first_frame_timeout=3.0, *, on_invalidated=None, cancelled: ExitEvent | None = None):
        """Open an independent control connection. Cancellation covers startup.

        The owner closes the returned stream to interrupt subsequent waits.
        on_invalidated runs once, possibly on the heartbeat thread.
        """
        authorization.check_not_authorizing()
        generation = self._generation
        stream = StreamClient(self.project_dir, first_frame_timeout, on_invalidated=on_invalidated, cancelled=cancelled)
        # The device can lose its connection even before the first bound
        # action. Other clients still bind their own socket on first use.
        stream._input_origin = (self, generation)
        return stream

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
        self._connection_id = None
        self._input_origin: tuple[AgentClient, int] | None = None
        # Bind at the first guarded action. The device owns the socket.
        self._input_socket = None
        self._input_revoked = False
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

    def revoke_input(self):
        """Order task invalidation with both permit and write admission.

        A stream belongs to one capture run. Once revoked, it can only
        release holds. Never wait for the input socket or the agent here.
        """
        with _dispatch_lock:
            self._input_revoked = True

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
        self._connection_id = self._control.connection_id
        hello = self._control._hello
        if not self._control._supports(protocol.STREAM_CAPABILITY):
            raise AgentError('child-session agent does not support frame streaming')
        check_cancelled()
        window = self._call('window_info')
        if (window.get('exists') is not True or window.get('foreground') is not True
                or window.get('session') != hello.get('session')):
            raise AgentError('stream requires a foreground game window in the agent session')
        try:
            self.spec = StreamSpec(window.get('session'), window.get('pid'), window.get('hwnd'),
                                   window.get('width'), window.get('height'), _source=self._control._stream_source())
        except ValueError as e:
            raise AgentError('invalid stream target') from e
        check_cancelled()
        self._frames = FrameStream.create(self.spec)
        check_cancelled()
        reply = self._call('stream_start', check_local=check_cancelled, **protocol.stream_request(self.spec))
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

    def _call(self, cmd, *, check_local=None, **kwargs):
        if self._control.connection_id is not self._connection_id:
            raise AgentNotReady('stream control connection changed')
        try:
            reply, _ = self._control._exchange(cmd, None, check_local, **kwargs)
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
        authorization.check_not_authorizing()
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

    def _check_source(self):
        # No socket I/O or frame mutex here. A caller may be serving a cached
        # observation between heartbeats, or have just woken from a long wait.
        if self._closed.is_set():
            raise StreamStopped('stream closed')
        try:
            self._control._check_agent()
            if self._control.connection_id is not self._connection_id:
                raise AgentNotReady('stream control connection changed')
        except AgentNotReady as exc:
            with self._control._lock:
                self._revoke()
            self._notify_invalidated()
            raise StreamStopped(str(exc)) from exc

    def check_running(self):
        """Check the current agent and local stop event without a control round trip."""
        self._check_source()
        self._frames.check_running()

    def latest(self):
        packet = self._frames.latest()
        self._check_source()
        return packet

    def wait_next(self, after_seq=None, min_capture_ns=None, *, timeout):
        self._check_source()
        packet = self._frames.wait_next(after_seq, min_capture_ns, timeout=timeout)
        self._check_source()
        return packet

    def _revoke(self):
        self._closed.set()
        try:
            if self._frames is not None:
                self._frames.close()
        finally:
            self._control.close()

    def abort(self):
        """Revoke locally on session loss, without waiting for stream_stop or a heartbeat."""
        self._closed.set()
        try:
            if self._frames is not None:
                self._frames.close()
        finally:
            self._notify_invalidated()
            self._control.invalidate_connection()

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
