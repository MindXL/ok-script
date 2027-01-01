"""Exercise Windows agent admission over isolated sockets with no live desktop."""
import os
import socket
import sys
import threading
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

if sys.platform != 'win32':
    pytest.skip('Windows agent admission requires Win32 process tokens and file locks', allow_module_level=True)

from ok.child_session import agent_server, host, protocol, recovery, win_api
from ok.child_session.agent_input import Input as AgentInput
from ok.child_session.client import AgentClient
from ok.child_session.protocol import AgentError
from ok.child_session.stream import FramePacket, FrameStream, StreamSpec


@pytest.mark.parametrize('mismatch', ['user', 'session', 'elevated', 'abnormal_exit', None])
def test_pin_only_an_ordinary_process_for_the_same_user_and_session(monkeypatch, mismatch):
    import win32api
    import win32event
    import win32process
    import win32security

    process = Mock()
    monkeypatch.setattr(win32api, 'OpenProcess', Mock(return_value=process))
    monkeypatch.setattr(win_api, 'process_session_id', lambda pid: 43 if mismatch == 'session' else 42)
    monkeypatch.setattr(win32security, 'OpenProcessToken', lambda handle, rights: Mock(handle=handle))
    monkeypatch.setattr(win32security, 'ConvertSidToStringSid', str)

    def query(token, field):
        if field == win32security.TokenElevation:
            return int(mismatch == 'elevated')
        return ('another' if mismatch == 'user' and token.handle is process else 'owner'), 0

    monkeypatch.setattr(win32security, 'GetTokenInformation', query)
    monkeypatch.setattr(win32event, 'WaitForSingleObject', lambda handle, timeout: win32event.WAIT_OBJECT_0)
    monkeypatch.setattr(win32process, 'GetExitCodeProcess', lambda handle: int(mismatch == 'abnormal_exit'))
    with pytest.raises(AgentError) if mismatch else nullcontext():
        with recovery._ordinary_process(7, 42) as exited:
            assert mismatch in (None, 'abnormal_exit') and exited(100)
    process.Close.assert_called_once()


def _publish_state(agent, port):
    with patch('socket.socket') as server:
        server.return_value.getsockname.return_value = (protocol.HOST, port)
        agent._listen()
    return protocol.read_json(protocol.agent_file(agent.project_dir))


@pytest.fixture
def pair(tmp_path, monkeypatch):
    project = str(tmp_path)
    monkeypatch.setattr(protocol, 'state_dir', lambda: project)
    monkeypatch.setattr(win_api, 'current_session_id', lambda: 42)
    monkeypatch.setattr(win_api, 'child_session_id', lambda: 42)
    monkeypatch.setattr(win_api, 'is_elevated', lambda: False)
    monkeypatch.setattr(host, 'settings', lambda: {'elevate': True})
    monkeypatch.setattr('ok.child_session.agent_input.Input', lambda *args: Mock())
    host.write_agent_config(project, {}, [], elevate=True)
    agent = agent_server.Agent(project, Mock())
    agent.window = Mock(hwnd=1)
    client = AgentClient(project)
    state = _publish_state(agent, 12345)
    path = protocol.agent_file(project)
    executor = SimpleNamespace(current_task=None, current_job=None, exclusive_owner=None, _job_queue=[],
                               get_all_tasks=lambda: [], paused=True)
    threads = []
    sockets = []

    def connect(*args, **kwargs):
        local, remote = socket.socketpair()
        local.settimeout(2)
        sockets.append(local)
        worker = threading.Thread(target=agent.serve_connection, args=(remote,), daemon=True)
        threads.append(worker)
        worker.start()
        return local

    def join(thread=None):
        thread = thread or threads[-1]
        thread.join(3)
        assert not thread.is_alive()

    def exited(timeout):
        if timeout == 0:
            return False
        join()
        assert agent.exit_event.is_set()
        agent._shutdown()
        return True

    monkeypatch.setattr(socket, 'create_connection', connect)
    process = Mock(side_effect=exited)
    monkeypatch.setattr(recovery, '_ordinary_process', lambda pid, session: nullcontext(process))
    info = client.probe()
    join()
    assert info['retire_idle'] and info['elevated'] is False and 'token' not in info
    assert client.connection_id is None

    def retire():
        recovery.retire_idle(client, executor, project, 42, info, lambda: True)

    try:
        yield SimpleNamespace(agent=agent, client=client, executor=executor, project=project, state=state, path=path,
                              connect=connect, threads=threads, join=join, exited=exited, process=process,
                              info=info, retire=retire)
    finally:
        client.close()
        for sock in sockets:
            sock.close()
        for thread in threads:
            thread.join(3)
            assert not thread.is_alive()


def test_idle_agent_stops_admitting_clients_and_releases_its_state(pair):
    assert pair.state['pid'] == os.getpid() and 'agent_pid' not in pair.state
    assert pair.info['agent_pid'] == pair.state['pid'] and 'pid' not in pair.info
    capture = pair.agent._capture = Mock()
    pair.agent._retire_idle = Mock(wraps=pair.agent._retire_idle)
    pair.retire()
    request = pair.agent._retire_idle.call_args.args[1]
    assert request['agent_pid'] == pair.state['pid'] and 'pid' not in request
    capture.close.assert_called_once_with()
    assert pair.agent.exit_event.is_set()
    assert not os.path.exists(pair.path)
    assert not pair.agent._clients
    assert pair.process.call_args.args == (5000,)


def test_legacy_retirement_uses_the_pid_layout_of_the_control_handshake(pair):
    handle = pair.agent.handle
    retire = pair.agent._retire_idle

    def legacy_status(cmd, req):
        reply, payload = handle(cmd, req)
        reply['pid'] = reply.pop('agent_pid')
        return reply, payload

    def legacy_retire(conn, request):
        assert 'agent_pid' not in request and request['pid'] == pair.state['pid']
        request['agent_pid'] = request.pop('pid')
        reply = retire(conn, request)
        reply['pid'] = reply.pop('agent_pid')
        return reply

    pair.agent.handle = legacy_status
    pair.agent._retire_idle = Mock(side_effect=legacy_retire)
    info = pair.client.probe()
    pair.join()
    assert info['agent_pid'] == pair.state['pid'] and 'pid' not in info
    recovery.retire_idle(pair.client, pair.executor, pair.project, 42, info, lambda: True)
    pair.agent._retire_idle.assert_called_once()
    assert not os.path.exists(pair.path)


def test_revocation_during_final_process_check_cancels_retirement(pair):
    def invalidate(timeout):
        if timeout == 0:
            pair.client.invalidate_connection()
        return pair.exited(timeout)

    pair.process.side_effect = invalidate
    with pytest.raises(AgentError):
        pair.retire()
    pair.join()
    assert not pair.agent.exit_event.is_set()
    assert protocol.read_json(pair.path) == pair.state


def test_state_file_requires_the_original_pid_key(pair):
    state = pair.state.copy()
    state['agent_pid'] = state.pop('pid')
    protocol.write_json(pair.path, state)
    assert pair.client._identity() is None
    pair.agent._shutdown()
    assert protocol.read_json(pair.path) == state


def test_recovery_requires_agent_pid_in_probe(pair):
    pair.info['pid'] = pair.info.pop('agent_pid')
    with pytest.raises(AgentError, match='identity'):
        pair.retire()
    pair.process.assert_not_called()
    assert not pair.agent.exit_event.is_set()


def test_agent_refuses_retirement_with_only_pid(pair):
    with pair.connect() as sock, sock.makefile('rb') as reader:
        _command(sock, reader, 'hello', token=pair.agent.token)
        request = dict(pair.agent._identity(), cmd='retire_idle')
        request['pid'] = request.pop('agent_pid')
        protocol.send_message(sock, request)
        assert 'identity' in protocol.read_message(reader)[0]['error']
    pair.join()
    assert not pair.agent.exit_event.is_set()


@pytest.mark.parametrize('resource', ['client', 'background'])
def test_retirement_does_not_queue_behind_other_work(pair, resource):
    started = threading.Event()
    release = threading.Event()

    def wait():
        started.set()
        assert release.wait(3)

    def work():
        if resource == 'client':
            with pair.client._lock:
                wait()
        else:
            pair.agent._background_action(wait)

    thread = threading.Thread(target=work)
    thread.start()
    try:
        assert started.wait(2)
        with pytest.raises(recovery.AgentBusy, match=resource):
            pair.retire()
        assert not pair.agent.exit_event.is_set()
        pair.join()
    finally:
        release.set()
        pair.join(thread)
    pair.retire()
    assert not pair.agent._background_action(lambda: pytest.fail('cleanup admitted after exit'))


def test_worker_with_failed_teardown_retains_ownership(pair):
    worker = pair.agent._worker = Mock(cleanup_failed=True)
    worker.thread.is_alive.return_value = False
    with pytest.raises(recovery.AgentBusy, match='capture'):
        pair.retire()
    pair.join()
    assert not pair.agent.exit_event.is_set()
    assert pair.agent._active_worker() is worker
    worker.stop.assert_not_called()


def test_exit_wait_releases_client_lock_and_rejects_new_handshakes(pair):
    def exited(timeout):
        if not timeout:
            return False
        pair.join()
        acquired = []

        def check_lock():
            if pair.client._lock.acquire(blocking=False):
                acquired.append(True)
                pair.client._lock.release()

        probe = threading.Thread(target=check_lock)
        probe.start()
        pair.join(probe)
        assert acquired == [True]
        with pair.connect() as sock:
            pair.join()
            assert sock.recv(1) == b''
        return pair.exited(timeout)

    pair.process.side_effect = exited
    pair.retire()
    assert not pair.agent._connections


def test_shutdown_drains_idle_reader_and_releases_owned_inputs(pair):
    with pair.connect() as sock, sock.makefile('rb') as reader:
        _command(sock, reader, 'hello', token=pair.agent.token, require_admin=False)
        _command(sock, reader, 'mouse_down', key='right')
        pair.agent._shutdown()
        pair.join()
    pair.agent.input.mouse_up.assert_called_once_with(1, 'right')
    assert not pair.agent._connections and not pair.agent._clients
    assert not os.path.exists(pair.path)


def test_shutdown_can_drain_a_partial_request_without_a_socket_wakeup(pair, monkeypatch):
    with pair.connect() as sock, sock.makefile('rb') as reader:
        # A pending Windows receive need not wake on shutdown from another
        # thread. Leave the peer open until the server has drained the reader.
        monkeypatch.setattr(socket.socket, 'shutdown', lambda *args: None)
        protocol.send_message(sock, dict(cmd='hello', token=pair.agent.token))
        sock.sendall(b'{"cmd":"ping"}\n{"cmd":"key_down","key":"a"}')
        assert protocol.read_message(reader)[0]['ok']
        assert protocol.read_message(reader)[0]['ok']
        pair.agent._shutdown()
        pair.join()
    pair.agent.input.key_down.assert_not_called()
    assert not pair.agent._connections


@pytest.mark.parametrize('change', [dict(instance='new'), dict(token='new'), dict(session=43),
                                   dict(elevated=True), dict(project='other'), dict(pid=True),
                                   dict(pid=os.getpid() + 1, agent_pid=os.getpid())])
def test_shutdown_never_removes_a_replacement_publication(pair, change):
    state = dict(pair.state, **change)
    protocol.write_json(pair.path, state)
    pair.agent._shutdown()
    assert protocol.read_json(pair.path) == state


@pytest.mark.parametrize('resource', ['worker_timeout', 'input_release', 'capture_close'])
def test_shutdown_never_confirms_incomplete_cleanup(pair, resource):
    if resource == 'worker_timeout':
        worker = pair.agent._worker = Mock(cleanup_failed=False)
        worker.thread.is_alive.return_value = True
        worker.stop.return_value = False
    elif resource == 'input_release':
        pair.agent.handle('key_down', {'key': 'a'})
        pair.agent.input.key_up.side_effect = OSError('driver failed')
    else:
        pair.agent._capture = Mock()
        pair.agent._capture.close.side_effect = RuntimeError('capture failed')
    with pytest.raises(RuntimeError):
        pair.agent._shutdown()
    assert protocol.read_json(pair.path) == pair.state


@pytest.mark.parametrize('invalid', [dict(unknown=True), dict(elevated=0), dict(busy=True),
                                    dict(busy=1), dict(retiring=False), dict(agent_pid=True),
                                    dict(agent_pid=os.getpid() + 1, pid=os.getpid()), dict(pid=os.getpid())])
def test_unconfirmed_retirement_is_not_replayed_or_treated_as_exit(pair, invalid):
    pair.agent._retire_idle = Mock(return_value=dict(pair.agent._identity(), ok=True, retiring=True))
    pair.agent._retire_idle.return_value.update(invalid)
    with pytest.raises(AgentError):
        pair.retire()
    pair.join()
    pair.agent._retire_idle.assert_called_once()
    pair.process.assert_called_once_with(0)
    assert protocol.read_json(pair.path) == pair.state


@pytest.mark.parametrize('attr', ['current_task', 'current_job', 'exclusive_owner', '_job_queue'])
def test_local_work_prevents_retirement(pair, attr):
    setattr(pair.executor, attr, object())
    with pytest.raises(AgentError, match='busy'):
        pair.retire()
    pair.process.assert_not_called()
    assert not pair.agent.exit_event.is_set()


def test_paused_executor_keeps_queued_work_busy_until_cancelled():
    from test_executor_jobs import FakeOnetimeTask, make_test_executor

    executor = make_test_executor(None, None)
    queued = FakeOnetimeTask('queued')
    executor.onetime_tasks.append(queued)
    queued._enabled = True
    assert executor.paused and executor.enqueue_onetime_task(queued)
    with pytest.raises(recovery.AgentBusy):
        recovery.require_idle(executor)
    queued.disable()
    assert executor.remove_onetime_task(queued)
    recovery.require_idle(executor)


def test_recovery_refuses_an_executor_transition_without_waiting():
    from test_executor_jobs import make_test_executor

    executor = make_test_executor(None, None)
    with executor.lock, pytest.raises(recovery.AgentBusy, match='executor state'):
        recovery.require_idle(executor)
    recovery.require_idle(executor)


def test_job_cannot_appear_idle_between_dequeue_and_execution(monkeypatch):
    from test_executor_jobs import make_test_executor

    executor = make_test_executor(None, None)
    dequeued, resume = threading.Event(), threading.Event()
    run_job = executor._run_job
    action = Mock()

    def begin(job):
        dequeued.set()
        assert resume.wait(5)
        run_job(job)

    monkeypatch.setattr(executor, '_run_job', begin)
    monkeypatch.setattr('ok.task.TaskExecutor.prevent_sleeping', Mock())
    job = executor.submit(action)
    try:
        assert dequeued.wait(2)
        with pytest.raises(recovery.AgentBusy):
            recovery.require_idle(executor)
    finally:
        executor.cancel_job(job)
        resume.set()
        executor.stop()
        executor.thread.join(3)
        assert not executor.thread.is_alive()
    action.assert_not_called()
    assert executor.current_job is None
    recovery.require_idle(executor)


@pytest.mark.parametrize('command', ['frame', 'stream_recover_frame', 'click', 'ping'])
def test_connected_client_and_inflight_work_prevent_retirement(pair, command):
    started, resume = threading.Event(), threading.Event()
    spec = StreamSpec(42, 3, 1, 17, 11)

    def block(*args, recovery=None):
        if command == 'stream_recover_frame':
            assert recovery == spec
        started.set()
        assert resume.wait(3)

    pair.agent.frame = block
    pair.agent.input.click.side_effect = block
    with pair.connect() as sock, sock.makefile('rb') as reader:
        protocol.send_message(sock, dict(cmd='hello', token=pair.agent.token))
        assert protocol.read_message(reader)[0]['ok']
        params = protocol.stream_request(spec) if command == 'stream_recover_frame' else {}
        protocol.send_message(sock, dict(cmd=command, **params))
        if command == 'ping':
            assert protocol.read_message(reader)[0]['ok']
        else:
            assert started.wait(2)
        try:
            with pytest.raises(AgentError, match='refused'):
                pair.retire()
            assert not pair.agent.exit_event.is_set()
        finally:
            resume.set()
        if command != 'ping':
            protocol.read_message(reader)


def _command(sock, reader, cmd, **params):
    protocol.send_message(sock, dict(cmd=cmd, **params))
    reply, _ = protocol.read_message(reader)
    assert reply.get('ok') is True, reply
    return reply


@pytest.mark.parametrize('phase', ['first_frame', 'teardown', 'stopped'])
def test_retirement_waits_for_both_stream_owner_and_worker(pair, monkeypatch, phase):
    import numpy as np
    from ok.child_session import stream_worker
    from test_child_session_stream_win32 import require_global_mapping

    require_global_mapping()
    spec = StreamSpec(42, 3, 1, 17, 11)
    blocked, resume, closing = threading.Event(), threading.Event(), threading.Event()
    capture = Mock()
    pair.agent.validate_target = Mock()
    monkeypatch.setattr(stream_worker, '_open_capture', lambda window: capture)

    def block(event):
        event.set()
        assert resume.wait(12)

    def probe(*args, **kwargs):
        if phase == 'first_frame':
            block(blocked)
        elif capture.get_frame_for_probe.call_count == 1:
            return np.zeros((11, 17, 3), dtype=np.uint8)
        else:
            blocked.set()
            with pair.agent._stream_lock:
                worker = pair.agent._worker
            assert worker._stop.wait(12)

    capture.get_frame_for_probe.side_effect = probe
    if phase == 'teardown':
        capture.close.side_effect = lambda: block(closing)
    with FrameStream.create(spec) as frames:
        try:
            with pair.connect() as sock, sock.makefile('rb') as reader:
                owner = pair.threads[-1]
                _command(sock, reader, 'hello', token=pair.agent.token, require_admin=False)
                _command(sock, reader, 'stream_start', **protocol.stream_request(spec))
                worker = pair.agent._worker
                assert blocked.wait(3)
                if phase != 'first_frame':
                    assert frames.wait_next(timeout=1).seq == 1
                with pytest.raises(recovery.AgentBusy):
                    pair.retire()
                pair.join()
                assert not worker._stop.is_set()
                if phase != 'first_frame':
                    status = _command(sock, reader, 'stream_stop', generation=spec.generation.hex())
                    if phase == 'teardown':
                        assert closing.is_set()
                        assert status['state'] == 'stopping' and status['error_type'] == 'TimeoutError'
                    else:
                        assert status['state'] == 'stopped'
                        with pytest.raises(recovery.AgentBusy):
                            pair.retire()
                        pair.join()
            pair.join(owner)
            if phase != 'stopped':
                assert worker.thread.is_alive() and not pair.agent._clients
                with pytest.raises(recovery.AgentBusy):
                    pair.retire()
                pair.join()
                assert not pair.agent.exit_event.is_set()
        finally:
            resume.set()
            if pair.agent._worker:
                pair.agent._worker.stop(timeout=3)
        assert not worker.thread.is_alive()
        capture.close.assert_called_once()
    pair.retire()


@pytest.mark.parametrize('kind,key', [('key', 'a'), ('mouse', 'right')])
@pytest.mark.parametrize('cleanup', ['pending', 'failed', 'released'])
def test_disconnected_bound_press_blocks_retirement_until_released(pair, kind, key, cleanup):
    spec = StreamSpec(42, 3, 1, 17, 11)
    packet = FramePacket(spec, 1, 100, 110, 120, Mock())
    worker = Mock(cleanup_failed=False)
    worker.spec = spec
    worker.thread.is_alive.return_value = True
    pair.agent._worker = worker
    entered, resume = threading.Event(), threading.Event()
    release = getattr(pair.agent.input, kind + '_up')
    threads = []

    def release_button(hwnd, button):
        threads.append(threading.current_thread())
        entered.set()
        if cleanup == 'pending':
            assert resume.wait(6)
        if cleanup == 'failed':
            raise OSError('release failed')

    release.side_effect = release_button
    try:
        with pair.connect() as sock, sock.makefile('rb') as reader:
            _command(sock, reader, 'hello', token=pair.agent.token, require_admin=False)
            _command(sock, reader, 'stream_input', action=kind + '_down', params=dict(key=key),
                     decision=protocol.decision_request(packet, 200))
        pair.join()
        worker.thread.is_alive.return_value = False
        assert entered.wait(2)
        if cleanup != 'pending':
            pair.join(threads[0])
        if cleanup == 'released':
            pair.retire()
        else:
            with pytest.raises(recovery.AgentBusy):
                pair.retire()
            assert not pair.agent.exit_event.is_set()
        release.assert_called_once_with(spec.hwnd, key)
    finally:
        resume.set()
        for thread in threads:
            pair.join(thread)


def test_retirement_leaves_other_project_in_same_session_untouched(pair):
    other_project = os.path.join(pair.project, 'other')
    other = agent_server.Agent(other_project, Mock())
    other.window = Mock(hwnd=2)
    other_path = protocol.agent_file(other_project)
    state = _publish_state(other, 12346)
    assert other.session == pair.agent.session
    other.handle('mouse_down', {'key': 'right'})
    pair.retire()
    assert not other.exit_event.is_set()
    assert protocol.read_json(other_path) == state
    other.input.mouse_up.assert_not_called()


def test_capture_reservation_prevents_retirement_without_waiting_for_capture(pair):
    with pair.agent._capture_lock:
        with pytest.raises(recovery.AgentBusy):
            pair.retire()
    pair.join()
    assert not pair.agent.exit_event.is_set()
    pair.retire()


def test_pending_release_is_busy_even_before_it_takes_the_input_lock(pair, monkeypatch):
    from ok.child_session import stream_input

    entered, resume = threading.Event(), threading.Event()

    class DelayedCleanup(threading.Thread):
        def run(self):
            entered.set()
            assert resume.wait(5)
            super().run()

    inputs = pair.agent._inputs
    with monkeypatch.context() as patch:
        patch.setattr(stream_input, 'threading', SimpleNamespace(Thread=DelayedCleanup))
        with inputs._lock:
            cleanup = inputs.release(connection=object())
    try:
        assert entered.wait(2)
        with pytest.raises(recovery.AgentBusy):
            pair.retire()
        pair.join()
        assert not pair.agent.exit_event.is_set()
    finally:
        resume.set()
        pair.join(cleanup)
    pair.retire()


def test_failed_press_keeps_agent_busy_until_release(pair):
    driver = pair.agent.input = AgentInput.__new__(AgentInput)
    driver._front = Mock()
    driver._button = Mock(return_value='left')
    driver.mouse = Mock()
    driver.mouse.press.side_effect = OSError('driver failed after press')
    reply, _ = pair.agent.handle('click', {})
    assert reply.get('unknown') is True
    with pytest.raises(recovery.AgentBusy):
        pair.retire()
    pair.join()
    assert pair.agent.handle('mouse_up', {})[0]['ok']
    driver.mouse.release.assert_called_once_with('left')
    pair.retire()


def test_held_input_prevents_retirement_even_after_disconnect(pair):
    pair.agent.handle('key_down', {'key': 'a'})
    with pytest.raises(AgentError, match='refused'):
        pair.retire()
    assert not pair.agent.exit_event.is_set()
    pair.agent.handle('key_up', {'key': 'a'})
    pair.join()
    pair.retire()


@pytest.mark.parametrize('down,key,alias', [('key_down', 'lctrl', 'ctrl_l'), ('mouse_down', 'mouse4', 'xbutton1')])
def test_ordinary_release_under_equivalent_name_clears_busy_state(pair, down, key, alias):
    assert pair.agent.handle(down, {'key': key})[0]['ok']
    with pytest.raises(recovery.AgentBusy):
        pair.retire()
    pair.join()
    assert pair.agent.handle('key_up', {'key': alias})[0]['ok']
    pair.retire()


@pytest.mark.parametrize('change', ['instance', 'project', 'legacy', 'policy', 'session', 'during', 'after'])
def test_recovery_stops_when_identity_or_policy_changes(pair, change, monkeypatch):
    if change == 'project':
        pair.info['project'] = protocol.project_key('other')
    elif change == 'legacy':
        pair.info.pop('retire_idle')
    elif change == 'policy':
        host.write_agent_config(pair.project, {}, [], elevate=False)
    elif change == 'session':
        monkeypatch.setattr(win_api, 'child_session_id', lambda: 43)
    elif change == 'instance':
        protocol.write_json(pair.path, dict(pair.state, instance='replacement'))
    elif change == 'during':
        original = pair.agent._retire_idle

        def replace(conn, req):
            protocol.write_json(pair.path, dict(pair.state, token='replacement'))
            return original(conn, req)
        pair.agent._retire_idle = replace
    else:
        def replace_after_exit(timeout):
            if timeout:
                pair.exited(timeout)
                protocol.write_json(pair.path, dict(pair.state, instance='replacement'))
            return bool(timeout)
        pair.process.side_effect = replace_after_exit
    with pytest.raises(AgentError):
        pair.retire()
    pair.join()
    assert os.path.exists(pair.path)
    assert pair.agent.exit_event.is_set() == (change == 'after')


def test_exit_timeout_never_removes_the_original_state(pair):
    pair.process.side_effect = lambda timeout: False
    with pytest.raises(AgentError, match='timed out'):
        pair.retire()
    assert protocol.read_json(pair.path) == pair.state


def test_simultaneous_clients_cannot_both_claim_idle_retirement(pair):
    sockets = [pair.connect(), pair.connect()]
    readers = [sock.makefile('rb') for sock in sockets]
    try:
        for sock, reader in zip(sockets, readers):
            protocol.send_message(sock, dict(cmd='hello', token=pair.agent.token))
            assert protocol.read_message(reader)[0]['ok']
        for sock in sockets:
            protocol.send_message(sock, dict(pair.agent._identity(), cmd='retire_idle'))
        results = [protocol.read_message(reader)[0] for reader in readers]
        assert sum(reply.get('retiring') is True for reply in results) <= 1
        assert any('busy' in reply.get('error', '') for reply in results)
    finally:
        for reader in readers:
            reader.close()


def test_driver_error_reports_unknown_without_replay(pair, monkeypatch):
    monkeypatch.setattr(host, 'settings', lambda: {'elevate': False})
    pair.agent.input.click.side_effect = OSError('driver failed')
    with pytest.raises(protocol.InputOutcomeUnknown):
        pair.client.call('click')
    pair.agent.input.click.assert_called_once()
    assert pair.client.connection_id is None


def test_window_info_reports_target_pid_separately_from_agent_identity(pair, monkeypatch):
    lookup = Mock(return_value=(8, 1234))
    monkeypatch.setattr('win32process.GetWindowThreadProcessId', lookup)
    monkeypatch.setattr('win32gui.GetWindowText', lambda hwnd: 'target')
    monkeypatch.setattr('win32gui.GetForegroundWindow', lambda: 1)
    monkeypatch.setattr(agent_server, 'ctypes', Mock())
    pair.agent.window.client_size.return_value = (800, 600)
    info = pair.agent.window_info()
    assert info['agent_pid'] == os.getpid()
    assert 'target_pid' not in info
    assert (info['pid'], info['hwnd'], info['width'], info['height']) == (1234, 1, 800, 600)
    pair.agent.window.client_size.assert_called_once_with(1)
    pair.agent.window.hwnd = 0
    empty = pair.agent.window_info()
    assert empty['agent_pid'] == os.getpid()
    assert 'pid' not in empty and 'target_pid' not in empty
    lookup.assert_called_once_with(1)


def test_authorized_press_and_unconditional_release_share_the_agent_socket(pair, monkeypatch):
    monkeypatch.setattr(host, 'settings', lambda: {'elevate': False})
    lookup = Mock(return_value=(8, 1234))
    monkeypatch.setattr('win32process.GetWindowThreadProcessId', lookup)
    monkeypatch.setattr('win32gui.GetWindowText', lambda hwnd: 'target')
    monkeypatch.setattr('win32gui.GetForegroundWindow', lambda: 1)
    metrics = Mock()
    metrics.windll.user32.GetSystemMetrics.return_value = 1000
    monkeypatch.setattr(agent_server, 'ctypes', metrics)
    pair.agent.window.client_size.return_value = (800, 600)
    client = pair.client
    client.call('ping')
    connection = client.connection_id
    approved = Mock(return_value=None)
    params = dict(expected_connection=connection, expected_window=(42, 1234, 1, 800, 600),
                  params={'key': 'a'}, before_send=approved)
    assert client.call_once('key_down', **params)['ok']
    pair.agent.input.key_down.assert_called_once_with(1, 'a')
    assert pair.agent._inputs.busy()
    lookup.return_value = (8, 5678)
    with pytest.raises(AgentError, match='target changed'):
        client.call_once('key_down', **params)
    lookup.return_value = (8, 1234)
    pair.agent.window.client_size.return_value = (640, 480)
    with pytest.raises(AgentError, match='target changed'):
        client.call_once('key_down', **params)
    approved.assert_called_once_with()
    pair.agent.input.key_down.assert_called_once_with(1, 'a')
    assert client.call('key_up', key='a')['ok']
    pair.agent.input.key_up.assert_called_once_with(1, 'a')
    assert not pair.agent._inputs.busy()
    assert client.connection_id is connection
