"""The agent's work inside the child session. Started by ``agent.py``."""

import ctypes
import os
import secrets
import select
import socket
import subprocess
import sys
import threading
import time
import traceback

from ok.child_session import protocol, win_api

AGENT_VERSION = 1
STARTUP_CLEANUP_SECONDS = 180
LOG_MAX_BYTES = 2 * 1024 * 1024
# How often the game's overlay windows (top_hwnd_class) are looked up again.
OVERLAY_REFRESH_SECONDS = 0.5


class AgentLog:
    def __init__(self, project_dir):
        folder = os.path.join(project_dir, 'logs')
        os.makedirs(folder, exist_ok=True)
        self.path = os.path.join(folder, 'child_session_agent.log')
        self._lock = threading.Lock()
        try:
            if os.path.getsize(self.path) > LOG_MAX_BYTES:
                os.replace(self.path, self.path + '.1')
        except OSError:
            pass

    def __call__(self, *parts):
        line = time.strftime('%Y-%m-%d %H:%M:%S ') + ' '.join(str(p) for p in parts)
        with self._lock:
            try:
                with open(self.path, 'a', encoding='utf-8') as f:
                    f.write(line + '\n')
            except OSError:
                pass


class GameWindow:
    """Finds the game window in this session and gives WGC the window object it needs.

    With ``top_hwnd_class`` configured, ``hwnds`` lists the game window and its overlays
    (login and agreement dialogs, see ``find_overlay_hwnds``), so the capture composites
    them over the game and input treats them as the game."""

    def __init__(self, exit_event, log=None):
        self.app_exit_event = exit_event
        self.hwnds = None
        self.exe_names = []
        self.hwnd_class = None
        self.title = None
        self.top_hwnd_class = None
        self._hwnd = 0
        self._matched_target = None
        self._overlays_time = 0
        self._overlay_log = None
        self._log = log or (lambda *args: None)

    def configure(self, spec):
        exe = spec.get('exe') or []
        self.exe_names = [e.lower() for e in ([exe] if isinstance(exe, str) else exe)]
        self.hwnd_class = spec.get('hwnd_class')
        self.title = spec.get('title')
        self.top_hwnd_class = protocol.class_patterns_from_json(spec.get('top_hwnd_class'))
        self._hwnd = 0
        self._matched_target = None
        self.hwnds = None
        self._overlays_time = 0

    def _matches(self, hwnd, pid):
        import win32gui
        if self.hwnd_class and win32gui.GetClassName(hwnd) != self.hwnd_class:
            return False
        if self.title and self.title not in win32gui.GetWindowText(hwnd):
            return False
        if self.exe_names:
            import psutil
            try:
                if not pid or psutil.Process(pid).name().lower() not in self.exe_names:
                    return False
            except Exception:
                return False
        return bool(self.exe_names or self.hwnd_class or self.title)

    @property
    def hwnd(self):
        import win32gui
        if self._hwnd and win32gui.IsWindow(self._hwnd) and win32gui.IsWindowVisible(self._hwnd):
            return self._hwnd
        import win32process
        best, best_pid, best_area = 0, 0, 0
        found = []
        win32gui.EnumWindows(lambda h, _: found.append(h), None)
        for h in found:
            if not win32gui.IsWindowVisible(h):
                continue
            try:
                _, pid = win32process.GetWindowThreadProcessId(h)
            except Exception:
                pid = 0  # Class/title-only legacy lookups can still match.
            if self._matches(h, pid):
                left, top, right, bottom = win32gui.GetClientRect(h)
                area = (right - left) * (bottom - top)
                if area > best_area:
                    best, best_pid, best_area = h, pid, area
        self._matched_target = best, best_pid
        self._hwnd = best
        return best

    def matches_cached_target(self, hwnd, pid):
        """A visible HWND can have been reused since the original match."""
        if self._hwnd != hwnd:
            return False
        if self._matched_target == (hwnd, pid):
            return True
        # Only a subsequent request may discover a replacement.
        self._hwnd = 0
        return False

    @property
    def exists(self):
        return bool(self.hwnd)

    @property
    def x(self):
        return self._client_origin()[0]

    @property
    def y(self):
        return self._client_origin()[1]

    def _client_origin(self):
        import win32gui
        hwnd = self.hwnd
        if not hwnd:
            return 0, 0
        try:
            return win32gui.ClientToScreen(hwnd, (0, 0))
        except Exception:
            return 0, 0

    def refresh_overlays(self, force=False):
        """Look up the overlay windows again, at most every OVERLAY_REFRESH_SECONDS."""
        now = time.monotonic()
        if not force and now - self._overlays_time < OVERLAY_REFRESH_SECONDS:
            return self.hwnds
        self._overlays_time = now
        hwnd = self.hwnd
        hwnds = None
        if hwnd and self.top_hwnd_class:
            try:
                from ok.util.win32_window import find_overlay_hwnds, get_exe_by_hwnd, hwnd_info
                main = hwnd_info(hwnd, get_exe_by_hwnd(hwnd)[1])
                hwnds = find_overlay_hwnds(main, self.top_hwnd_class)
            except Exception as e:
                self._log(f'overlay lookup failed: {e!r}')
        self.hwnds = hwnds
        overlays = tuple((w.hwnd, w.class_name) for w in hwnds or () if w.hwnd != hwnd)
        if overlays != self._overlay_log:
            self._overlay_log = overlays
            self._log(f'overlay windows: {list(overlays) or "none"}')
        return hwnds

    def game_windows(self):
        """The game window and its overlays, for input."""
        hwnd = self.hwnd
        windows = {hwnd} if hwnd else set()
        windows.update(w.hwnd for w in self.refresh_overlays() or ())
        return windows

    def front_window(self):
        """The window to bring to the foreground: the topmost overlay, else the game."""
        import win32con
        import win32gui
        hwnd = self.hwnd
        for w in self.refresh_overlays() or ():
            if w.hwnd != hwnd:
                # The list also holds the dialogs' child controls; only a top-level
                # window can take the foreground.
                try:
                    root = win32gui.GetAncestor(w.hwnd, win32con.GA_ROOT) or w.hwnd
                except Exception:
                    root = w.hwnd
                if root != hwnd:
                    return root
        return hwnd

    def client_size(self, hwnd=None):
        import win32gui
        if hwnd is None:
            hwnd = self.hwnd
        if not hwnd:
            return 0, 0
        left, top, right, bottom = win32gui.GetClientRect(hwnd)
        return right - left, bottom - top

    @property
    def width(self):
        return self.client_size()[0]

    @property
    def height(self):
        return self.client_size()[1]

    @property
    def capture_target_signature(self):
        return (self.hwnd,) + self.client_size()


class Agent:
    def __init__(self, project_dir, log):
        self.project_dir = project_dir
        self.log = log
        self.exit_event = threading.Event()
        self.window = GameWindow(self.exit_event, log)
        self.token = secrets.token_hex(16)
        self.instance = secrets.token_hex(16)
        self._admission = threading.Condition()
        self._connections = set()
        self._clients = set()
        self._background_actions = 0
        self._retiring = False
        self.session = win_api.current_session_id()
        self.elevated = win_api.is_elevated()
        self._capture = None
        self._capture_hwnd = 0
        self._capture_lock = threading.Lock()
        self._stream_lock = threading.Condition()
        self._worker = None
        from ok.child_session.agent_input import Input
        from ok.child_session.stream_input import AgentInputs
        self.input = Input(log, self.window)
        self._inputs = AgentInputs(self)
        self.close_apps = []

    # --- capture --------------------------------------------------------------

    def _close_capture(self):
        if self._capture is not None:
            self._capture.close()
            self._capture = None

    def validate_target(self, spec):
        import win32gui
        import win32process
        if (spec.session_id != self.session or win_api.session_state(self.session) != 'Active'
                or spec.hwnd != self.window.hwnd
                or win32process.GetWindowThreadProcessId(spec.hwnd)[1] != spec.pid
                or not self.window.matches_cached_target(spec.hwnd, spec.pid)
                or self.window.client_size() != (spec.width, spec.height)
                or win32gui.GetForegroundWindow() != spec.hwnd):
            raise ValueError('stream target changed or lost focus')

    def release_stream_inputs(self, worker):
        self._inputs.release(worker=worker)

    def _stream_command(self, owner, cmd, req):
        from ok.child_session.stream_worker import StreamWorker

        if cmd == 'stream_start':
            spec = protocol.parse_stream_request(req)
            with self._stream_lock:
                worker = self._worker
                if self.exit_event.is_set():
                    return {'error': 'agent stopping'}
                if worker and worker.spec.generation == spec.generation:
                    if worker.owner is not owner or worker.spec != spec:
                        return {'error': 'stream generation already used'}
                elif self._active_worker():
                    return {'error': 'capture stream busy'}
                else:
                    worker = StreamWorker(self, owner, spec)
                    worker.start()
                    self._worker = worker
                    self._stream_lock.notify_all()
        else:
            with self._stream_lock:
                worker = self._worker
                if (not worker or worker.owner is not owner
                        or req.get('generation') != worker.spec.generation.hex()):
                    return {'error': 'unknown capture stream'}
            if cmd == 'stream_stop':
                worker.stop()
        return worker.status()

    def _stop_stream(self, owner=None):
        with self._stream_lock:
            worker = self._worker
        if worker and (owner is None or worker.owner is owner) and worker.thread.is_alive():
            return worker.stop()
        return True

    def _active_worker(self):
        # Under _stream_lock, retain ownership through native teardown even
        # if a bounded stop already returned to the controlling connection.
        if self._worker and (self._worker.thread.is_alive() or self._worker.cleanup_failed):
            return self._worker

    def frame(self, *, recovery=None):
        # Reserve a turn under the same gate as stream_start. Queued callers
        # switch to snapshots when a writer takes over from an in-flight frame.
        with self._stream_lock:
            while not self.exit_event.is_set():
                worker = self._active_worker()
                if recovery is not None and (worker or not self._worker or self._worker.spec != recovery):
                    raise ValueError('original stream has not released capture or was replaced')
                if worker:
                    break
                if self._capture_lock.acquire(blocking=False):
                    break
                if recovery is not None:
                    raise ValueError('capture busy during recovery')
                self._stream_lock.wait()
            else:
                return None
        if worker is not None:
            return worker.latest()
        try:
            if recovery is not None:
                self.validate_target(recovery)
            if self._capture is None or self._capture_hwnd != self.window.hwnd:
                self._close_capture()
                from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod
                self._capture = WindowsGraphicsCaptureMethod(self.window)
                self._capture_hwnd = self.window.hwnd
            # The capture composites the overlay windows listed in window.hwnds.
            self.window.refresh_overlays()
            image = self._capture.do_get_frame_wait(2)
            if recovery is not None:
                self.validate_target(recovery)
                with self._stream_lock:
                    if self.exit_event.is_set() or self._worker.spec != recovery:
                        raise ValueError('stream replaced during recovery')
            return image
        finally:
            with self._stream_lock:
                self._capture_lock.release()
                self._stream_lock.notify_all()

    # --- windows in this session ---------------------------------------------

    def top_windows(self, limit=12):
        import win32gui
        result = []

        def collect(h, _):
            if win32gui.IsWindowVisible(h) and win32gui.GetWindowText(h):
                result.append({'hwnd': h, 'class': win32gui.GetClassName(h), 'title': win32gui.GetWindowText(h),
                               'rect': list(win32gui.GetWindowRect(h))})
        win32gui.EnumWindows(collect, None)
        return result[:limit]

    def _identity(self):
        return {'project': protocol.project_key(self.project_dir), 'agent_pid': os.getpid(), 'instance': self.instance,
                'session': self.session, 'elevated': self.elevated}

    def window_info(self):
        import win32gui
        import win32process
        hwnd = self.window.hwnd
        info = dict(self._identity(), hwnd=hwnd, exists=bool(hwnd))
        if hwnd:
            width, height = self.window.client_size(hwnd)
            foreground = win32gui.GetForegroundWindow()
            info.update(pid=win32process.GetWindowThreadProcessId(hwnd)[1],
                        title=win32gui.GetWindowText(hwnd), width=width, height=height,
                        foreground=foreground == hwnd,
                        foreground_window=None if foreground == hwnd else {
                            'class': win32gui.GetClassName(foreground) if foreground else '',
                            'title': win32gui.GetWindowText(foreground) if foreground else ''})
        info['screen'] = [ctypes.windll.user32.GetSystemMetrics(0), ctypes.windll.user32.GetSystemMetrics(1)]
        return info

    def close_windows(self, cls, title_contains=None):
        import win32con
        import win32gui
        targets = []

        def collect(h, _):
            if (win32gui.IsWindowVisible(h) and win32gui.GetClassName(h) == cls
                    and (not title_contains or title_contains.lower() in win32gui.GetWindowText(h).lower())):
                targets.append(h)
        win32gui.EnumWindows(collect, None)
        for h in targets:
            win32gui.PostMessage(h, win32con.WM_CLOSE, 0, 0)
        return len(targets)

    # --- background cleanup (this session only) -------------------------------

    def _background_action(self, action, *args):
        # Reserve only the operation that affects the desktop, not the
        # lifetime of a periodic monitor. Never hold admission over Win32.
        with self._admission:
            if self._retiring or self.exit_event.is_set():
                return False
            self._background_actions += 1
        try:
            action(*args)
            return True
        finally:
            with self._admission:
                self._background_actions -= 1
                self._admission.notify_all()

    def close_startup_apps(self):
        import psutil
        if not self.close_apps:
            return
        deadline = time.time() + STARTUP_CLEANUP_SECONDS
        closed = 0
        while time.time() < deadline and not self.exit_event.is_set():
            for proc in psutil.process_iter(['pid', 'name']):
                name = (proc.info['name'] or '').lower()
                if name in self.close_apps and win_api.process_session_id(proc.info['pid']) == self.session:
                    try:
                        if not self._background_action(proc.kill):
                            return
                        closed += 1
                        self.log(f'closed startup app {proc.info["name"]} pid={proc.info["pid"]}')
                    except Exception as e:
                        self.log(f'could not close {proc.info["name"]}: {e}')
            self.exit_event.wait(2)
        self.log(f'startup app cleanup finished, closed {closed}')

    def dismiss_system_app_errors(self):
        """Windows keeps retrying packaged system apps that cannot run in a child session
        (ClickToDo, AIXHost, CrossDeviceResume); each failure leaves an error box over the
        game that can take focus. Close only visible dialogs titled with a SystemApps path."""
        import win32con
        import win32gui
        marker = '\\systemapps\\'
        while not self.exit_event.is_set():
            found = []

            def collect(h, _):
                if (win32gui.IsWindowVisible(h) and win32gui.GetClassName(h) == '#32770'
                        and marker in win32gui.GetWindowText(h).lower()):
                    found.append(h)
            try:
                win32gui.EnumWindows(collect, None)
                for h in found:
                    title = win32gui.GetWindowText(h)
                    if not self._background_action(win32gui.PostMessage, h, win32con.WM_CLOSE, 0, 0):
                        return
                    self.log('dismissed system app error box:', title.rsplit('\\', 1)[-1])
            except Exception as e:
                self.log('dismiss error:', repr(e))
            self.exit_event.wait(2)

    # --- commands -------------------------------------------------------------

    def handle(self, cmd, req, *, connection=None):
        if cmd in ('hello', 'ping'):
            return dict(self._identity(), ok=True, version=AGENT_VERSION, retire_idle=True,
                        capabilities=[protocol.STREAM_CAPABILITY, protocol.STREAM_INPUT_CAPABILITY,
                                      protocol.RELATIVE_MOUSE_CAPABILITY]), None
        if cmd == 'stream_input':
            return self._inputs.bound(req, connection), None
        if cmd == 'configure':
            with self._stream_lock:
                while self._capture_lock.locked() and not self._active_worker() and not self.exit_event.is_set():
                    self._stream_lock.wait()
                if self._active_worker() or self.exit_event.is_set():
                    return {'error': 'capture stream busy'}, None
                self.window.configure(req.get('window') or {})
            return {'ok': True}, None
        hwnd = self.window.hwnd
        if cmd == 'window_info':
            return self.window_info(), None
        if cmd == 'top_windows':
            return {'windows': self.top_windows()}, None
        if cmd == 'launch':
            kwargs = {'arguments': req.get('args') or ''}
            if req.get('cwd'):
                kwargs['cwd'] = req['cwd']
            os.startfile(req['path'], **kwargs)
            self.log(f'launched {req["path"]} {req.get("args") or ""}')
            return {'ok': True}, None
        if cmd in ('frame', 'stream_recover_frame'):
            if not hwnd:
                return {'error': 'game window not found in the child session'}, None
            import numpy as np
            recovery = protocol.parse_stream_request(req) if cmd == 'stream_recover_frame' else None
            frame = self.frame(recovery=recovery)
            if frame is None:
                return {'ok': False, 'w': 0, 'h': 0}, None
            frame = np.ascontiguousarray(frame)
            return {'ok': True, 'w': frame.shape[1], 'h': frame.shape[0]}, frame.tobytes()
        if cmd == 'close_windows':
            return {'closed': self.close_windows(req['cls'], req.get('title_contains'))}, None
        if cmd == 'front':
            return {'ok': self._inputs.front(hwnd)}, None
        if cmd in protocol.INPUT_COMMANDS:
            if not hwnd and cmd not in protocol.RELEASE_COMMANDS:
                return {'error': 'game window not found in the child session'}, None
            from ok.child_session.agent_input import NotInFront
            try:
                return self._inputs.ordinary(hwnd, cmd, req), None
            except NotInFront as e:
                self.log(f'{cmd} not sent: {e}')
                return {'error': str(e)}, None
        if cmd == 'sign_out':
            # Reply first: signing out ends this process.
            threading.Timer(0.5, self.sign_out).start()
            return {'ok': True}, None
        if cmd == 'restart':
            self.restart()
            return {'ok': True}, None
        if cmd == 'quit':
            self.exit_event.set()
            return {'ok': True}, None
        return {'error': f'unknown command {cmd}'}, None

    def sign_out(self):
        self.log('signing out this child session')
        if not win_api.sign_out_current_session():
            self.log('sign-out failed')

    def restart(self):
        """Start a fresh copy in this session (it inherits elevation) once the port is free."""
        agent = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'agent.py')
        flag = ' --elevated' if self.elevated else ''
        command = (f'cmd.exe /c timeout /t 2 /nobreak >nul & start "" "{sys.executable}" "{agent}" '
                   f'--project "{self.project_dir}"{flag}')
        subprocess.Popen(command, creationflags=subprocess.CREATE_NO_WINDOW)
        self.log('restarting')
        self.exit_event.set()

    def _busy_reason(self, conn):
        # Admission is closed to new clients. Each existing client stays
        # registered through its reply and scheduling of any disconnect cleanup.
        if self._retiring or self.exit_event.is_set():
            return 'agent stopping'
        if self._clients != {conn}:
            return 'another client is connected'
        if self._background_actions:
            return 'background cleanup in progress'
        # A bounded stop can return before native capture or teardown finishes.
        # Do not nest the stream and input locks or wait for a driver here.
        if not self._stream_lock.acquire(blocking=False):
            return 'capture transition in progress'
        try:
            if self._active_worker() or self._capture_lock.locked():
                return 'capture or stream cleanup in progress'
        finally:
            self._stream_lock.release()
        if self._inputs.busy():
            return 'input held or cleanup in progress'
        return None

    def _retire_idle(self, conn, req):
        with self._admission:
            if reason := self._busy_reason(conn):
                return {'busy': True, 'error': f'agent busy: {reason}'}
            if self.elevated or any(type(req.get(k)) is not type(v) or req[k] != v
                                    for k, v in self._identity().items()):
                return {'error': 'agent identity changed'}
            with protocol.config_lock(self.project_dir):
                state = protocol.read_json(protocol.agent_file(self.project_dir))
                if (not self._owns_state(state)
                        or _startup_config(self.project_dir).get('elevate') is not True):
                    return {'error': 'agent state or elevation policy changed'}
                self._retiring = True
            self.log(f'retiring idle agent pid={os.getpid()} session={self.session}')
            return dict(self._identity(), ok=True, retiring=True)

    def _owns_state(self, state):
        if not isinstance(state, dict) or state.get('token') != self.token:
            return False
        identity = self._identity()
        # The state file keeps its original PID key.
        identity['pid'] = identity.pop('agent_pid')
        # Older state files are scoped by their path and omit the project key.
        if 'project' not in state:
            del identity['project']
        return all(type(state.get(k)) is type(v) and state[k] == v for k, v in identity.items())

    def serve_connection(self, conn):
        # Only authenticated peers can reserve work. Track all readers so
        # shutdown can wake even a peer that has not yet sent its hello.
        with self._admission:
            if self.exit_event.is_set() or self._retiring:
                conn.close()
                return
            self._connections.add(conn)
        try:
            with conn:
                self._serve_commands(conn)
        finally:
            with self._admission:
                self._clients.discard(conn)
                self._connections.discard(conn)
                self._admission.notify_all()

    def _requests(self, conn):
        # Windows shutdown may leave a synchronous receive pending. Poll
        # between chunks, including when the peer only sent part of a line.
        pending = bytearray()
        while not self.exit_event.is_set():
            timeout = conn.gettimeout()
            deadline = time.monotonic() + timeout if timeout is not None else None
            while not self.exit_event.is_set():
                wait = .5 if deadline is None else min(.5, deadline - time.monotonic())
                if wait <= 0:
                    raise socket.timeout('agent connection idle')
                if select.select([conn], [], [], wait)[0]:
                    break
            else:
                return
            chunk = conn.recv(65536)
            if not chunk:
                return
            for part in chunk.splitlines(keepends=True):
                if self.exit_event.is_set():
                    return
                pending.extend(part)
                if part.endswith(b'\n'):
                    yield protocol.parse_message_line(bytes(pending))
                    pending.clear()

    def _serve_commands(self, conn):
        authed = False
        legacy_window_pid = False
        control = False
        stream_input = False
        retiring = False
        try:
            for req in self._requests(conn):
                cmd = req.pop('cmd', None)
                if not authed:
                    if cmd != 'hello' or req.get('token') != self.token:
                        protocol.send_message(conn, {'error': 'unauthorized'})
                        return
                    with self._admission:
                        if self._retiring or self.exit_event.is_set():
                            return
                        self._clients.add(conn)
                    legacy_window_pid = 'require_admin' not in req
                    authed = True
                try:
                    if cmd in ('stream_start', 'stream_status', 'stream_stop'):
                        control = True
                        conn.settimeout(protocol.STREAM_IDLE_TIMEOUT)
                        reply, payload = self._stream_command(conn, cmd, req), None
                    elif control:
                        reply, payload = {'error': 'dedicated stream connection'}, None
                    elif cmd == 'stream_input':
                        stream_input = True
                        reply, payload = self.handle(cmd, req, connection=conn)
                    elif cmd == 'retire_idle':
                        reply, payload = self._retire_idle(conn, req), None
                        retiring = reply.get('retiring') is True
                    else:
                        reply, payload = self.handle(cmd, req)
                        # Earlier clients use window_info.pid as the stream target.
                        if legacy_window_pid and cmd == 'window_info' and 'target_pid' in reply:
                            reply['pid'] = reply['target_pid']
                except Exception as e:
                    # Expected rejections return a reply. An unexpected failure
                    # here can happen after the driver already accepted input.
                    unknown = cmd in protocol.INPUT_COMMANDS or cmd in ('stream_input', 'front')
                    reason = type(e).__name__ if control or unknown else repr(e)
                    self.log(f'command {cmd} failed: {reason}')
                    reply, payload = {'error': f'{cmd} failed: {reason}'}, None
                    if unknown:
                        reply['unknown'] = True
                protocol.send_message(conn, reply, payload)
                if cmd in ('quit', 'restart', 'retire_idle') or (
                        cmd == 'hello' and req.get('require_admin') and not self.elevated):
                    return
        except (OSError, ValueError) as e:
            self.log(f'connection closed: {e!r}')
        finally:
            try:
                if control:
                    self._stop_stream(conn)
            finally:
                if stream_input:
                    self._inputs.release(connection=conn)
                if retiring:
                    self.exit_event.set()

    def _listen(self):
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            server.bind((protocol.HOST, 0))
            server.listen(4)
            server.settimeout(1)
            port = server.getsockname()[1]
            protocol.write_json(protocol.agent_file(self.project_dir), {
                'port': port, 'token': self.token, 'instance': self.instance, 'pid': os.getpid(), 'session': self.session,
                'elevated': self.elevated, 'version': AGENT_VERSION, 'started': time.time()})
            return server, port
        except OSError as exc:
            server.close()
            self.log(f'cannot publish agent state: session={self.session} elevated={self.elevated} '
                     f'integrity={win_api.process_integrity_sid()} error={exc}')
            raise

    def serve(self):
        # Input initialization may take time. Check the current policy again and
        # publish under the same lock as the host's config replacement.
        with protocol.config_lock(self.project_dir):
            config = _startup_config(self.project_dir)
            if not self.elevated and config.get('elevate') is not False:
                raise PermissionError('agent requires admin rights before listening')
            self.window.configure(config.get('window') or {})
            self.close_apps = [name.lower() for name in config.get('close_apps') or []]
            server, port = self._listen()
        self.log(f'listening on {port}, session={self.session} elevated={self.elevated}')
        try:
            threading.Thread(target=self.close_startup_apps, daemon=True).start()
            threading.Thread(target=self.dismiss_system_app_errors, daemon=True).start()
            while not self.exit_event.is_set():
                try:
                    conn, _ = server.accept()
                except socket.timeout:
                    continue
                conn.settimeout(None)
                threading.Thread(target=self.serve_connection, args=(conn,), daemon=True).start()
        finally:
            self.exit_event.set()
            server.close()
            self._shutdown()

    def _shutdown(self):
        """Drain owned resources before withdrawing this instance's publication."""
        self.exit_event.set()
        with self._admission:
            connections = tuple(self._connections)
        # A queued frame or configure request may be waiting on a driver
        # that has not returned. Let the waiter see the stop signal now.
        with self._stream_lock:
            self._stream_lock.notify_all()
        # Serving threads own their readers, sockets and disconnect cleanup.
        for conn in connections:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        with self._admission:
            drained = self._admission.wait_for(
                lambda: not self._connections and not self._background_actions, timeout=2)
        try:
            stopped = self._stop_stream()
            acquired = self._capture_lock.acquire(timeout=1)
            if acquired:
                try:
                    self._close_capture()
                finally:
                    self._capture_lock.release()
        finally:
            cleanup = self._inputs.release()
            if cleanup is not None:
                cleanup.join(1)
        if (not drained or not stopped or not acquired or self._inputs.busy()
                or (self._worker and self._worker.cleanup_failed)):
            raise RuntimeError('agent cleanup incomplete, retaining publication')
        with protocol.config_lock(self.project_dir):
            path = protocol.agent_file(self.project_dir)
            if self._owns_state(protocol.read_json(path)):
                os.remove(path)
        self.log('agent stopped')


def _startup_config(project_dir):
    config = protocol.read_json(protocol.config_file(project_dir))
    return config if isinstance(config, dict) else {}


def _relaunch_elevated(project_dir, log) -> bool:
    from ok.child_session import launcher
    agent = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'agent.py')
    params = f'"{agent}" --project "{project_dir}" --elevated'
    process, error = launcher.request_elevation(sys.executable, params, project_dir)
    if not process:
        log(f'Startup elevation request failed: {error}')
        return False
    launcher._kernel32().CloseHandle(process)
    log('Startup elevation request accepted, waiting for publication')
    return True


def _mutex_name(project_dir):
    return f'Local\\ok-script-child-session-agent-{protocol.project_key(project_dir)}'


def _already_starting(project_dir):
    """Observe the service mutex without creating it from an ordinary Startup process."""
    import win32con
    import win32event
    import winerror
    try:
        handle = win32event.OpenMutex(win32con.SYNCHRONIZE, False, _mutex_name(project_dir))
    except win32event.error as exc:
        if exc.winerror == winerror.ERROR_FILE_NOT_FOUND:
            return False
        raise
    handle.Close()
    return True


def _single_instance(project_dir):
    """A per-session mutex so only one agent of a project runs in a session."""
    import win32api
    import win32event
    import winerror
    handle = win32event.CreateMutex(None, False, _mutex_name(project_dir))
    if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
        # Keeping this handle open would keep the old mutex alive across our retry.
        handle.Close()
        return None
    return handle


def run(project_dir, elevated_relaunch=False, any_session=False, no_elevate=False):
    log = AgentLog(project_dir)
    is_child, reason = win_api.in_child_session()
    elevated = win_api.is_elevated()
    log(f'agent start pid={os.getpid()} session={win_api.current_session_id()} child={is_child} ({reason}) '
        f'project={protocol.project_key(project_dir)} elevated={elevated}')
    if not is_child and not any_session:
        log('not in a child session, exiting')
        return 0
    if elevated_relaunch and not elevated:
        log('agent launched with --elevated lacks admin rights, exiting')
        return 1
    mutex = None
    try:
        for attempt in range(2):
            if attempt:
                # A restart may still be shutting down the previous agent.
                time.sleep(3)
            with protocol.config_lock(project_dir):
                requirement = _startup_config(project_dir).get('elevate')
                log(f'admission attempt={attempt + 1} admin_required={requirement is not False} '
                    f'elevated={elevated} relaunch={elevated_relaunch} no_prompt={no_elevate}')
                if elevated or requirement is False:
                    mutex = _single_instance(project_dir)
                    if mutex is not None:
                        break
                    log('service mutex already held for this project and session')
                    continue
            # Never hold the configuration lock across a UAC prompt.
            if requirement is not True:
                log('missing or invalid elevation setting, refusing to start an ordinary agent')
                return 1
            if no_elevate:
                log('configuration requires admin rights but --no-elevate prevents a prompt, exiting')
                return 1
            with protocol.launch_lock(project_dir, win_api.current_session_id()):
                if _already_starting(project_dir):
                    log('Startup skipped elevation: another agent already holds the service mutex')
                    return 0
                if _startup_config(project_dir).get('elevate') is not True:
                    continue
                if not _relaunch_elevated(project_dir, log):
                    return 1
                protocol.wait_for_publication(project_dir, win_api.current_session_id())
                return 0
        else:
            log('another agent of this project is running in this session, exiting')
            return 0
        agent = Agent(project_dir, log)
        if elevated_relaunch and not agent.elevated:
            log('agent lost admin rights during startup, exiting')
            return 1
        agent.serve()
    except Exception:
        log('agent failed:\n' + traceback.format_exc())
        return 1
    finally:
        if mutex is not None:
            mutex.Close()
    return 0
