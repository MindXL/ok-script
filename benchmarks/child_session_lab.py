"""Windows lab for the stream and relative mouse benchmarks. Run peers from installed wheels."""

import os
import subprocess
import sys
import threading
import time
import traceback
import uuid
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path

from ok.child_session import protocol, win_api
from ok.child_session.client import AgentClient

HERE = Path(__file__).resolve().parent


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def target_pid(info):
    # Older wheel pairs report only the window PID. A modern agent's own
    # process ID must never substitute for a missing target.
    if 'agent_pid' in info:
        return info.get('pid')
    if 'target_pid' in info or 'project' in info or 'instance' in info:
        return info.get('target_pid')
    return info.get('pid')


def wait_for(check, message, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        result = check()
        if result:
            return result
        time.sleep(.05)
    raise TimeoutError(message)


def installed():
    from ok import _native

    native = _native.load_native()
    for module in (protocol, native):
        require(Path(module.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()),
                f'expected an installed wheel, loaded {module.__file__}')
    return dict(version=version('ok-script'), native=Path(native.__file__).name,
                isolated=bool(sys.flags.isolated), protocol_path=protocol.__file__, native_path=native.__file__,
                session=win_api.current_session_id(), pid=os.getpid(), admin=win_api.is_elevated())


def check_child(child, state):
    """Bind the run to an existing child of this console and the same interactive user."""
    import win32api
    import win32ts

    require(child and child != win_api.current_session_id() and win_api.child_session_id() == child
            and win_api.session_state(child) == state, f'expected the original {state} child session')
    domain, name = (win32ts.WTSQuerySessionInformation(None, child, field)
                    for field in (win32ts.WTSDomainName, win32ts.WTSUserName))
    require(f'{domain}\\{name}'.casefold() == win32api.GetUserNameEx(2).casefold(), 'wrong child user')


def _view(folder):
    from PySide6.QtWidgets import QApplication, QWidget
    from ok.child_session import credentials
    from ok.ui.qt.child_session.rdp_view import RdpView

    app = QApplication([])
    parent = QWidget()
    view = RdpView(parent)
    view.set_view_only(True)
    closed = threading.Event()

    def watch_parent():
        sys.stdin.read(1)
        closed.set()

    threading.Thread(target=watch_parent, daemon=True).start()
    view.login_complete.connect(lambda: protocol.write_json(folder / 'login.json', {'ok': True}))
    view.disconnected.connect(lambda reason: print('RDP disconnected', reason, flush=True))
    try:
        view.connect_session(1920, 1080, *(credentials.load_for_connect() or (None, None)))
        while not closed.wait(.01):
            app.processEvents()
    finally:
        view.dispose()
        app.processEvents()


class Viewer:
    """Own one hidden, view-only RDP connection. Never sign out or start a new session."""

    def __init__(self, folder):
        self.folder = folder
        self.child = win_api.child_session_id()
        self.process = None
        require(self.child and self.child != win_api.current_session_id(), 'need a signed-in child session')

    def state(self):
        return win_api.session_state(self.child)

    def connect(self):
        require(self.process is None and self.state() == 'Disconnected', 'need an idle disconnected child')
        login = self.folder / 'login.json'
        login.unlink(missing_ok=True)
        with (self.folder / 'rdp.log').open('a') as log:
            self.process = subprocess.Popen([sys.executable, '-I', '-u', __file__, 'view', str(self.folder)],
                                            cwd=self.folder, stdin=subprocess.PIPE, stdout=log, stderr=log,
                                            creationflags=subprocess.CREATE_NO_WINDOW)
        wait_for(lambda: login.exists() and self.state() == 'Active', 'child login failed, see rdp.log')
        require(win_api.child_session_id() == self.child, 'child session changed')

    def disconnect(self):
        if self.process:
            self.process.stdin.close()
            try:
                self.process.wait(8)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                self.process.wait(5)
            self.process = None
            wait_for(lambda: self.state() == 'Disconnected', 'viewer did not disconnect')

    def interrupt(self):
        """Leave the RDP client alive to observe any native automatic recovery."""
        import win32ts

        require(self.process and self.process.poll() is None and self.state() == 'Active'
                and win_api.child_session_id() == self.child, 'no active test session')
        win32ts.WTSDisconnectSession(0, self.child, True)
        wait_for(lambda: self.state() == 'Disconnected', 'child did not disconnect')


@contextmanager
def scheduled(folder, python, session, elevated, script, *args):
    """One demand-only, same-user task, in a specified existing session."""
    import win32api
    from win32com.client import Dispatch

    service = Dispatch('Schedule.Service')
    service.Connect()
    root = service.GetFolder('\\')
    task = service.NewTask(0)
    user = win32api.GetUserNameEx(2)
    task.Principal.UserId = user
    task.Principal.LogonType = 3  # TASK_LOGON_INTERACTIVE_TOKEN
    task.Principal.RunLevel = int(elevated)
    task.Settings.ExecutionTimeLimit = 'PT2H'
    task.Settings.DisallowStartIfOnBatteries = False
    task.Settings.StopIfGoingOnBatteries = False
    action = task.Actions.Create(0)
    action.Path = str(Path(python).with_name('pythonw.exe'))
    action.WorkingDirectory = str(folder)
    action.Arguments = subprocess.list2cmdline(['-I', str(script), *map(str, args)])
    name = 'ok-stream-bench-' + uuid.uuid4().hex
    registered = root.RegisterTaskDefinition(name, task, 2, user, None, 3)
    try:
        registered.RunEx(None, 4, session, user)
        yield
    finally:
        try:
            if registered.GetInstances(0).Count:
                registered.Stop(0)
        finally:
            root.DeleteTask(name, 0)


def result(folder, role, path, timeout=20):
    def check():
        error = folder / f'{role}-error.txt'
        if error.exists():
            raise RuntimeError(error.read_text(encoding='utf-8'))
        return protocol.read_json(path)

    return wait_for(check, f'no {role} result', timeout)


def wait_exit(folder, role, pid):
    # Let the window unregister Raw Input and the Agent close WGC before
    # scheduled() reaps any remaining task instances.
    import psutil

    wait_for(lambda: not psutil.pid_exists(pid), f'{role} still running', 5)
    error = folder / f'{role}-error.txt'
    if error.exists():
        raise RuntimeError(error.read_text(encoding='utf-8'))


@contextmanager
def target_window(folder, child, *, mouse=False):
    options = ['--mouse'] if mouse else []
    with scheduled(folder, sys.executable, child, False, HERE / 'child_session_target.py',
                   '--directory', folder, *options):
        status = result(folder, 'target', folder / 'target.json')
        require(win_api.process_session_id(status['pid']) == child and status['foreground'],
                'test window did not acquire foreground in the child session')
        try:
            yield status
        finally:
            configure(folder, stop=True)
            if mouse:
                wait_exit(folder, 'target', status['pid'])


def configure(folder, **kwargs):
    path = folder / 'target.json'
    index = result(folder, 'target', path)['id'] + 1
    command = folder / 'command.json'
    wait_for(lambda: _send_command(command, dict(id=index, **kwargs)), 'cannot write window command', 2)

    def applied():
        status = result(folder, 'target', path)
        if status['id'] == index:
            require(status['stop'] or status['foreground'], 'test window lost focus')
            return status

    return wait_for(applied, 'window command timed out', 5)


def _send_command(path, data):
    try:
        protocol.write_json(path, data)
        return True
    except PermissionError:  # Windows readers can momentarily block os.replace.
        return False


@contextmanager
def agent_client(folder, python, child, target, elevated=True):
    folder.mkdir()
    with scheduled(folder, python, child, elevated, __file__, 'agent', folder, child, target['pid'], target['hwnd'],
                   int('mouse' in target)):
        build = result(folder, 'agent', folder / 'build.json')
        require(build['session'] == child and build['admin'] == elevated, 'unexpected agent token')
        client = AgentClient(str(folder))
        state_file = Path(protocol.agent_file(str(folder)))
        info = result(folder, 'agent', state_file)
        require(info['pid'] == build['pid'] and win_api.process_session_id(info['pid']) == child,
                'wrong child agent')
        try:
            yield client, build
        finally:
            try:
                client.try_call('quit')
                wait_for(lambda: not state_file.exists(), 'agent did not quit', 5)
                if 'mouse' in target:
                    wait_exit(folder, 'agent', build['pid'])
            finally:
                client.close()
                if (protocol.read_json(state_file) or {}).get('pid') == build['pid']:
                    state_file.unlink(missing_ok=True)


def host_probe(folder, python, role):
    session = win_api.current_session_id()
    with scheduled(folder, python, session, False, __file__, role, folder):
        data = result(folder, role, folder / f'{role}.json', 360 if role == 'normal' else 20)
        require(data['session'] == session and not data['admin'], 'expected ordinary host process')
        return data


def _guard_mouse(agent, focused):
    """Extra lab checks for both installed versions, including unguarded legacy moves."""
    import win32gui
    from ok.child_session.agent_input import NotInFront

    info = agent.window_info
    before = agent.input._before
    positions = []

    def window_info():
        data = info()
        require(focused(data['hwnd']), 'test target changed or lost focus')
        data['window_class'] = win32gui.GetClassName(data['hwnd'])
        return data

    def checked(hwnd, point=None, *, down=None):
        # For the optional setup move, check the destination. For relative
        # input, check the current hit target and leave room for acceleration.
        pos = win32gui.GetCursorPos() if point is None else point
        if not focused(hwnd) or win32gui.WindowFromPoint(pos) != hwnd:
            raise NotInFront('mouse is not over the original foreground test window')
        x, y = win32gui.ScreenToClient(hwnd, pos)
        _, _, w, h = win32gui.GetClientRect(hwnd)
        if not (64 <= x < w - 64 and 64 <= y < h - 64):
            raise NotInFront('mouse too close to test window edge')
        if point is None:
            # Reuse the safety check's coordinates. No additional round trip
            # or file write in the input interval. Exclude absolute setup.
            positions.append((time.perf_counter_ns(), x, y))
        before(hwnd, point, down=down)

    agent.window_info = window_info
    agent.input._before = checked
    return positions


def _agent(folder, child, pid, hwnd, mouse=0):
    import win32gui
    import win32process
    from ok.child_session.agent import _use_physical_pixels
    from ok.child_session.agent_server import Agent, AgentLog
    from child_session_target import WINDOW_CLASS, WINDOW_TITLE

    _use_physical_pixels()
    require(win_api.current_session_id() == child and win_api.in_child_session()[0], 'wrong agent session')
    os.environ['OK_WGC_BACKEND'] = 'native'
    agent = Agent(str(folder), AgentLog(str(folder)))
    agent.window.configure(dict(hwnd_class=WINDOW_CLASS, title=WINDOW_TITLE))

    # Ordinary input can normally raise windows or clear popups. In the lab,
    # allow only the original foreground window and never try to reacquire it.
    def focused(target, point=None):
        return (target == hwnd == win32gui.GetForegroundWindow()
                and win32process.GetWindowThreadProcessId(hwnd)[1] == pid
                and win_api.process_session_id(pid) == child
                and win32gui.GetClassName(hwnd) == WINDOW_CLASS
                and win_api.session_state(child) == 'Active')

    agent.input.bring_to_front = focused
    require(focused(agent.window.hwnd), 'test target is not in front')
    positions = _guard_mouse(agent, focused) if mouse else None
    protocol.write_json(folder / 'build.json', installed())
    try:
        agent.serve()  # No sign-in hooks, app cleanup or dialog dismissal.
    finally:
        if mouse:
            protocol.write_json(folder / 'positions.json', positions)


def _probe(folder, legacy):
    from child_session_target import decode

    client = AgentClient(str(folder))
    result = installed()
    try:
        result['before'] = decode(client.frame())
        if not legacy:
            from ok.child_session.stream_win32 import StreamPermissionError
            try:
                with client.start_stream() as stream:
                    result['stream'] = decode(stream.latest().image)
            except StreamPermissionError as exc:
                result['denied'] = str(exc)
        result['after'] = decode(client.frame())
        if not legacy:
            # The elevated orchestrator waits for this ordinary-token process
            # to finish its matrix before taking back the single WGC owner.
            from child_session_stream import matrix
            os.chdir(folder.parent)
            matrix(folder.parent, client, 'stream' in result)
        protocol.write_json(folder / ('legacy.json' if legacy else 'normal.json'), result)
    finally:
        client.close()


if __name__ == '__main__':
    role, directory, *params = sys.argv[1:]
    work = Path(directory)
    sys.path.append(str(HERE))  # -I keeps the repository's ok/ off sys.path.
    try:
        if role == 'view':
            _view(work)
        elif role == 'agent':
            _agent(work, *map(int, params))
        elif role in ('legacy', 'normal'):
            _probe(work, role == 'legacy')
        else:
            raise ValueError(role)
    except BaseException:
        (work / f'{role}-error.txt').write_text(traceback.format_exc(), encoding='utf-8')
        raise
