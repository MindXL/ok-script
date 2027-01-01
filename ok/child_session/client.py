"""Host-side client for the child-session agent."""

import socket
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import BinaryIO

import numpy as np

from ok.child_session import authorization, protocol
from ok.child_session.protocol import AgentError, InputOutcomeUnknown
from ok.util.logger import Logger

logger = Logger.get_logger(__name__)

CONNECT_TIMEOUT = 3
CALL_TIMEOUT = 15
_RETRYABLE = frozenset({'ping', 'window_info', 'top_windows', 'frame'})


@dataclass(frozen=True)
class _AgentIdentity:
    agent_pid: int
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
        # Preserve the last WTS-verified identity across a socket close for sign-out only.
        self._verified_agent = None
        self._hello = None
        # Order revocation and admission without holding this lock across I/O.
        self._dispatch_lock = threading.Lock()
        self._generation = self._socket_generation = 0
        self.connection_id: object | None = None
        self.last_error: str | None = None

    def agent_info(self):
        """The agent's state file (port, pid, session, elevated), or None."""
        return protocol.read_json(protocol.agent_file(self.project_dir))

    @property
    def verified_session(self):
        """Snapshot the last verified sign-out target without waiting for a pending call."""
        agent = self._verified_agent
        return agent.session if agent is not None else None

    def invalidate_connection(self):
        """Cancel pending commands. A write already admitted may still take effect."""
        with self._dispatch_lock:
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
            with self._dispatch_lock:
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

    def _check_session(self, identity, session, *, sign_out=False):
        if type(session) is int and session == identity.session:
            return
        # TermService may be down. Never infer the target from a state file alone.
        if session is None and sign_out and self._verified_agent == identity:
            return
        if session is not None:
            self._verified_agent = None
        raise AgentNotReady('Windows child session changed')

    def _validate_status(self, reply, identity, *, window=False, sign_out=False):
        from ok.child_session import win_api
        hello = self._hello
        session = win_api.child_session_id()
        if (self._identity() != identity
                or not isinstance(reply, dict) or reply.get('instance') != identity.instance
                or (identity.instance is not None and ('project' not in reply or 'agent_pid' not in reply))
                or reply.get('unknown', False) is not False
                or (hello is not None and reply.get('elevated') is not hello.get('elevated'))):
            self._verified_agent = None
            raise AgentNotReady('child session, agent or elevation requirement changed')
        issue = protocol.agent_issue(reply, identity.session, self.project_dir, identity.require_admin,
                                     agent_pid=identity.agent_pid, window=window)
        if issue:
            self._verified_agent = None
        self._check_session(identity, session, sign_out=sign_out)
        self._check_generation(self._socket_generation)
        if issue:
            error = AgentNotReady(issue, reply)
            if (identity.require_admin and reply.get('elevated') is False and reply.get('retire_idle') is True
                    and isinstance(identity.instance, str) and identity.instance
                    and reply.get('agent_pid') == identity.agent_pid and 'project' in reply
                    and protocol.agent_issue(reply, identity.session, self.project_dir, False,
                                             agent_pid=identity.agent_pid) is None):
                error.status['retire_idle'] = True
            raise error
        self._verified_agent = identity

    def _connect(self, *, sign_out=False, expected_session=None):
        from ok.child_session import win_api

        generation = self._generation
        identity = self._identity()
        self._check_generation(generation)
        if identity != self._verified_agent:
            self._verified_agent = None
        if identity is None:
            self.close()
            raise AgentError('child-session agent is not running')
        if expected_session is not None and (type(expected_session) is not int
                                             or identity.session != expected_session):
            self._verified_agent = None
            raise AgentNotReady('sign-out target session changed')
        if self._sock is not None and self._agent == identity and self._socket_generation == self._generation:
            self._check_session(identity, win_api.child_session_id(), sign_out=sign_out)
            return
        self.close()
        self._socket_generation = self._generation
        try:
            self._sock = socket.create_connection((protocol.HOST, identity.port), timeout=CONNECT_TIMEOUT)
        except OSError as e:
            raise AgentError(f'cannot reach the child-session agent: {e}') from e
        try:
            self._sock.settimeout(CALL_TIMEOUT)
            self._reader = self._sock.makefile('rb')
            reply, _ = self._exchange('hello', token=identity.token, require_admin=identity.require_admin,
                                      version=protocol.PROTOCOL_VERSION)
            self._validate_status(reply, identity, sign_out=sign_out)
            with self._dispatch_lock:
                self._check_generation(self._socket_generation)
                self._hello = reply
                self._agent = identity
                self.connection_id = object()
        except BaseException:
            self.close()
            raise
        logger.info(f'connected to child-session agent, agent_pid={identity.agent_pid} session={identity.session} '
                    f'elevated={reply.get("elevated")}')

    def _check_agent(self, *, sign_out=False):
        identity = self._agent
        if identity is None or self.connection_id is None or self._sock is None:
            raise AgentNotReady('missing authenticated agent identity')
        self._validate_status(self._hello, identity, sign_out=sign_out)

    def _prepare(self, cmd, params):
        # Even serialization can yield. Finish fallible preparation before
        # admitting a write so a local failure is never an unknown outcome.
        try:
            data = protocol._encode_message(dict(params, cmd=cmd))
            if self.windows_session and (cmd != 'hello' or self._agent is not None):
                self._check_agent(sign_out=cmd == 'sign_out')
        except (OSError, TypeError, ValueError, OverflowError, RecursionError) as exc:
            raise AgentError(f'child-session {cmd} preparation failed') from exc
        return data

    def _exchange(self, cmd, /, **params):
        authorization.check_not_authorizing()
        sock, connection = self._sock, self.connection_id
        if sock is None:
            raise AgentNotReady('missing child-session socket')
        data = self._prepare(cmd, params)
        return self._dispatch(cmd, sock, connection, data)

    def _check_dispatch(self, sock, connection):
        with self._dispatch_lock:
            self._check_generation(self._socket_generation)
            if self._sock is not sock or self.connection_id is not connection:
                raise AgentNotReady('child-session connection changed during authorization')

    def _dispatch(self, cmd, sock, connection, data):
        """Admit prepared bytes on the original socket, then collect one receipt."""
        is_input = self.windows_session and (cmd in protocol.INPUT_COMMANDS or cmd == 'front')
        if self.windows_session:
            self._check_dispatch(sock, connection)
        try:
            # Admission above commits this one write. Revocation may now run,
            # but cannot replace the socket or discard an input acknowledgement.
            sock.sendall(data)
            reply, payload = protocol.read_message(self._reader, allow_payload=cmd == 'frame')
            if is_input:
                self._validate_input_receipt(cmd, reply, payload)
            elif self.windows_session and self._agent is not None and cmd in ('hello', 'ping', 'window_info'):
                self._validate_status(reply, self._agent, window=cmd == 'window_info')
            elif self.windows_session and cmd == 'frame':
                self._check_agent()
            if self.windows_session and cmd == 'launch' and (
                    reply.get('unknown', False) is not False or (reply.get('ok') is True and 'error' in reply)
                    or (reply.get('ok') is not True and not reply.get('error'))):
                self.close()
                raise AgentError(f'unconfirmed {cmd} response')
        except (OSError, ValueError) as exc:
            if not is_input:
                raise
            self.close()
            self.last_error = f'child-session {cmd} outcome unknown, input was not retried'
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

    def request(self, cmd: str, *, expected_connection=None, **kwargs):
        """Send one command; returns ``(reply, payload)``. Raises AgentError."""
        authorization.check_not_authorizing()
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
            if release_owner is not None and self._agent is not None and self._agent != release_owner:
                raise AgentNotReady('child-session agent changed before release')
            for attempt in range(1, attempts + 1):
                try:
                    if self.windows_session and cmd == 'sign_out':
                        self._connect(sign_out=True, expected_session=kwargs.pop('expected_session', None))
                    else:
                        self._connect()
                    if pinned:
                        self._check_generation(generation)
                    if release_owner is not None and self._agent != release_owner:
                        raise AgentNotReady('child-session agent changed before release')
                    if expected_connection is not None and self.connection_id is not expected_connection:
                        raise AgentNotReady('child-session connection changed before command dispatch')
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
            sock = self._sock
            if (expected_connection is None or self.connection_id is not expected_connection
                    or sock is None or self._reader is None):
                raise AgentNotReady('call_once requires the original authenticated connection')
            try:
                if expected_window is not None:
                    self._confirm_window(expected_window)
                data = self._prepare(cmd, values)
                self._check_dispatch(sock, expected_connection)
            except AgentNotReady:
                self.close()
                raise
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
