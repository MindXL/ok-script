"""Wire format and shared files between the host and the child-session agent.

Each request is one JSON line. Each reply is one JSON line; when it has ``len`` > 0,
that many bytes of payload follow (a raw BGR frame). The first request on a connection
must be ``hello`` with the agent's token. Windows status and idle retirement
messages identify the agent process with ``agent_pid``. When a target window
exists, ``window_info`` reports its owner process as ``pid``.

Both sessions belong to the same Windows user, so they share ``%LOCALAPPDATA%``:
- ``<key>.agent.json`` — written by the agent: port, token, pid, session, elevated.
- ``<key>.config.json`` — written by the host: game window and startup-app settings the
  agent needs before the host connects.
"""

import hashlib
import json
import os
import re
import socket
import tempfile
import time
from contextlib import contextmanager

PROTOCOL_VERSION = 1
HOST = '127.0.0.1'
STREAM_CAPABILITY = 'frame_stream_v1'
STREAM_INPUT_CAPABILITY = 'frame_stream_input_v1'
RELATIVE_MOUSE_CAPABILITY = 'relative_mouse_v1'
RELATIVE_MOUSE_COMMAND = 'move_relative_native'
STREAM_IDLE_TIMEOUT = 10
# The largest supported on-demand macOS BGR frame also covers a Windows stream slot.
MAX_FRAME_BYTES = 8192 * 8192 * 3
RELEASE_COMMANDS = frozenset({'key_up', 'mouse_up'})
INPUT_COMMANDS = RELEASE_COMMANDS | {'click', 'mouse_down', 'move', 'move_relative', 'scroll',
                                    'swipe', 'key_down', 'send_key', 'input_text', RELATIVE_MOUSE_COMMAND}


class AgentError(Exception):
    """The agent replied with an error, or could not be reached."""


class InputOutcomeUnknown(AgentError):
    """Input may already have taken effect. Never retry it automatically."""


def validate_relative_mouse(dx: int, dy: int, no_coalesce: bool) -> None:
    """Check before serialization or ctypes can coerce an invalid value."""
    for name, value in (('dx', dx), ('dy', dy)):
        if type(value) is not int or not -(1 << 31) <= value < (1 << 31):
            raise ValueError(f'{name} must be a signed 32-bit integer')
    if type(no_coalesce) is not bool:
        raise ValueError('no_coalesce must be a boolean')


def parse_relative_mouse(req: dict) -> tuple[int, int, bool]:
    """Both wire paths carry all three fields, including the caller's default."""
    if not isinstance(req, dict):
        raise ValueError('missing relative mouse parameters')
    dx, dy, no_coalesce = req.get('dx'), req.get('dy'), req.get('no_coalesce')
    validate_relative_mouse(dx, dy, no_coalesce)
    return dx, dy, no_coalesce


def stream_request(spec) -> dict:
    """The generation also identifies all four named kernel objects."""
    return dict(generation=spec.generation.hex(), layout=1, capacity=spec.capacity,
                session_id=spec.session_id, pid=spec.pid, hwnd=spec.hwnd,
                width=spec.width, height=spec.height)


def parse_stream_request(req: dict):
    from .stream import StreamSpec

    generation = req.get('generation')
    if not isinstance(generation, str) or not re.fullmatch('[0-9a-f]{32}', generation):
        raise ValueError('invalid stream generation')
    spec = StreamSpec(req.get('session_id'), req.get('pid'), req.get('hwnd'),
                      req.get('width'), req.get('height'), bytes.fromhex(generation))
    if (type(req.get('layout')) is not int or req['layout'] != 1
            or type(req.get('capacity')) is not int or req['capacity'] != spec.capacity):
        raise ValueError('invalid stream layout or capacity')
    return spec


def decision_request(packet, expires_ns: int) -> dict:
    return dict(stream_request(packet.spec), seq=packet.seq, capture_ns=packet.capture_ns, expires_ns=expires_ns)


def parse_decision(req: dict):
    if not isinstance(req, dict):
        raise ValueError('missing decision frame')
    spec = parse_stream_request(req)
    seq, capture, expires = (req.get(key) for key in ('seq', 'capture_ns', 'expires_ns'))
    if (any(type(value) is not int or not 0 < value < 1 << 64 for value in (seq, capture, expires))
            or expires <= capture):
        raise ValueError('invalid decision sequence or lifetime')
    return spec, seq, capture, expires


def legacy_agent_pid_layout(hello):
    """Recognize the 3.0.39+mindxl.1/.2 layout only on the initial handshake."""
    if not isinstance(hello, dict):
        return False
    capabilities = hello.get('capabilities')
    return ('agent_pid' not in hello and 'pid' in hello and 'target_pid' not in hello
            and 'project' in hello and isinstance(hello.get('instance'), str) and bool(hello['instance'])
            and type(hello.get('version')) is int and hello['version'] == 1 and hello.get('retire_idle') is True
            and isinstance(capabilities, list) and STREAM_CAPABILITY in capabilities)


def normalize_legacy_status(reply, *, window=False):
    """Translate one legacy reply without inferring either PID from the other."""
    if (not isinstance(reply, dict) or 'agent_pid' in reply or 'pid' not in reply
            or (not window and 'target_pid' in reply)):
        raise AgentError('unexpected legacy agent PID layout')
    status = reply.copy()
    status['agent_pid'] = status.pop('pid')
    if window and 'target_pid' in status:
        status['pid'] = status.pop('target_pid')
    return status


def agent_identity_issue(reply, session, project, agent_pid=None, *, window=False):
    """Legacy agents authenticate through the project's state file but omit project and PID."""
    if type(session) is not int or type(reply.get('session')) is not int or reply['session'] != session:
        return f'agent does not match child session {session}'
    if 'project' in reply and reply['project'] != project_key(project):
        return 'agent belongs to a different project'
    # Early streaming agents can report a window owner without an agent PID.
    if 'pid' in reply and (not window or 'target_pid' in reply):
        return 'unexpected child-session PID layout'
    if any(key in reply for key in ('project', 'instance', 'agent_pid')):
        reported = reply.get('agent_pid')
        if type(reported) is not int or reported <= 0 or (agent_pid is not None and reported != agent_pid):
            return 'child-session agent instance changed'
    return None


def agent_issue(reply, session, project, elevate, *, agent_pid=None, window=False):
    """Check a Windows hello, ping or window report. Only window reports may omit ok."""
    if not isinstance(reply, dict) or reply.get('error') or reply.get('ok', window) is not True:
        return 'invalid child-session agent response'
    issue = agent_identity_issue(reply, session, project, agent_pid, window=window)
    if issue:
        return issue
    if type(reply.get('elevated')) is not bool:
        return 'invalid child-session agent elevation'
    if elevate is not False and not reply['elevated']:
        return f'agent in session {session} lacks required admin rights'
    return None


def state_dir() -> str:
    base = os.environ.get('LOCALAPPDATA') or tempfile.gettempdir()
    path = os.path.join(base, 'ok-script', 'child_session')
    os.makedirs(path, exist_ok=True)
    return path


def project_key(project_dir: str) -> str:
    normalized = os.path.normcase(os.path.abspath(project_dir))
    return hashlib.sha1(normalized.encode('utf-8')).hexdigest()[:12]


def agent_file(project_dir: str) -> str:
    return os.path.join(state_dir(), f'{project_key(project_dir)}.agent.json')


def config_file(project_dir: str) -> str:
    return os.path.join(state_dir(), f'{project_key(project_dir)}.config.json')


def config_lock(project_dir: str):
    """Serialize host config replacement with agent admission across Windows sessions.

    Lock a stable sibling file because the config itself is atomically replaced.
    Closing the handle releases the byte lock, including on process exit.
    """
    return _file_lock(config_file(project_dir) + '.lock', 0.25, 0.005)


def launch_lock(project_dir: str, session: int):
    """Coordinate the two launchers without blocking agent admission or config writes."""
    return _file_lock(os.path.join(state_dir(), f'{project_key(project_dir)}.{session}.launch.lock'), 45, 0.1)


def wait_for_publication(project_dir, session, cancelled=None):
    """Give a scheduled process time to publish before another launcher requests UAC.

    This only coalesces launch requests. A live handshake still decides readiness.
    """
    path = agent_file(project_dir)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not (cancelled and cancelled()):
        state = read_json(path)
        if isinstance(state, dict) and state.get('session') == session and state.get('elevated') is True:
            return
        time.sleep(0.1)


@contextmanager
def _file_lock(path, timeout, interval):
    import msvcrt
    with open(path, 'a+b') as lock:
        lock.seek(0)
        deadline = time.monotonic() + timeout
        while True:
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(interval)
        yield


def read_json(path: str):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_json(path: str, data) -> None:
    tmp = f'{path}.{os.getpid()}.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def class_patterns_to_json(patterns):
    """``top_hwnd_class`` as JSON: a string stays an exact class name, a compiled
    pattern becomes ``{'regex': pattern}``. None when not configured."""
    if patterns is None:
        return None
    if not isinstance(patterns, (list, tuple)):
        patterns = [patterns]
    result = []
    for pattern in patterns:
        if isinstance(pattern, str):
            result.append(pattern)
        elif hasattr(pattern, 'pattern'):
            result.append({'regex': pattern.pattern})
    return result or None


def class_patterns_from_json(patterns):
    """The reverse of ``class_patterns_to_json``, in the form ``find_hwnd`` matches."""
    if not patterns:
        return None
    result = []
    for pattern in patterns:
        if isinstance(pattern, str):
            result.append(pattern)
        elif isinstance(pattern, dict) and isinstance(pattern.get('regex'), str):
            result.append(re.compile(pattern['regex']))
    return result or None


def _encode_message(message: dict, payload: bytes | None = None) -> bytes:
    if payload:
        message = dict(message, len=len(payload))
    data = json.dumps(message, ensure_ascii=False).encode('utf-8') + b'\n'
    return data + payload if payload else data


def send_message(sock: socket.socket, message: dict, payload: bytes | None = None) -> None:
    sock.sendall(_encode_message(message, payload))


def _unique_fields(pairs):
    # json.loads normally keeps the last value, hiding conflicting input
    # parameters or an earlier "unknown": true in an acknowledgement.
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('duplicate message field')
    return fields


def parse_message_line(line: bytes) -> dict:
    """A partial write followed by EOF must never count as a request or an ack."""
    if not line.endswith(b'\n'):
        raise ValueError('incomplete message')
    try:
        message = json.loads(line, object_pairs_hook=_unique_fields)
    except RecursionError as exc:
        raise ValueError('invalid message nesting') from exc
    if not isinstance(message, dict):
        raise ValueError('invalid message')
    return message


def read_message(reader, *, allow_payload=True, max_payload=MAX_FRAME_BYTES):
    """Read one reply from a binary file object; returns ``(message, payload)``."""
    line = reader.readline()
    if not line:
        raise ConnectionError('agent closed the connection')
    message = parse_message_line(line)
    length = message.get('len', 0)
    if type(length) is not int or not 0 <= length <= max_payload or (length and not allow_payload):
        raise ValueError('invalid agent payload length')
    payload = b''
    while len(payload) < length:
        chunk = reader.read(length - len(payload))
        if not chunk:
            raise ConnectionError('agent closed the connection during a payload')
        payload += chunk
    return message, payload
