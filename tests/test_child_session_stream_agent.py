"""Exercise both ends of the wire with real sockets and production Global mappings."""

import os
import socket
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import numpy as np
import pytest

from ok.child_session import protocol, stream_worker
from ok.child_session.client import AgentClient
from ok.child_session.stream import FrameStream, StreamSpec, StreamStopped
from test_child_session_stream_win32 import require_global_mapping

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows Agent and shared memory')
SPEC = StreamSpec(2, 3, 4, 17, 11)
IMAGE = np.full((11, 17, 3), 71, np.uint8)


@pytest.fixture
def server(monkeypatch, tmp_path):
    from ok.child_session import agent_input, host, win_api
    from ok.child_session.agent_server import Agent
    from ok.device.capture_methods import windows_graphics

    monkeypatch.setattr(agent_input, 'Input', Mock())
    monkeypatch.setattr(host, 'settings', lambda: {'elevate': True})
    monkeypatch.setattr(win_api, 'child_session_id', lambda: 2)
    monkeypatch.setattr(win_api, 'current_session_id', lambda: 2)
    agent = Agent(str(tmp_path), Mock())
    agent.elevated = True
    agent.window = Mock(hwnd=4)
    agent.validate_target = Mock()
    agent.window_info = lambda: dict(agent._identity(), exists=True, foreground=True, pid=3,
                                     hwnd=4, width=17, height=11)
    agent.probe = Mock()
    agent.waiting = threading.Event()

    def probe(timeout, *, cancelled, pinned_session):
        if agent.probe.get_frame_for_probe.call_count == 1:
            return IMAGE
        agent.waiting.set()
        threading.Event().wait(.05)

    agent.probe.get_frame_for_probe.side_effect = probe
    agent.legacy = Mock()
    agent.legacy.do_get_frame_wait.return_value = IMAGE
    monkeypatch.setattr(windows_graphics, 'WindowsGraphicsCaptureMethod', Mock(return_value=agent.legacy))
    agent.open_capture = Mock(return_value=agent.probe)
    monkeypatch.setattr(stream_worker, '_open_capture', agent.open_capture)
    threads = []

    def connect(*args, **kwargs):
        local, remote = socket.socketpair()
        thread = threading.Thread(target=agent.serve_connection, args=(remote,), daemon=True)
        thread.start()
        threads.append(thread)
        return local

    monkeypatch.setattr(socket, 'create_connection', connect)
    state = dict(port=1, token=agent.token, pid=os.getpid(), session=agent.session, instance=agent.instance)
    monkeypatch.setattr(AgentClient, 'agent_info', lambda self: state.copy())
    clients = [AgentClient(str(tmp_path)) for _ in range(3)]
    yield agent, *clients
    for client in clients:
        client.close()
    for thread in threads:
        thread.join(2)
        assert not thread.is_alive()


@pytest.mark.parametrize('wire', [
    b'{"cmd":"move_relative_native","dx":1,"dy":-1,"no_coalesce":false}',
    b'{"cmd":"move_relative_native","dx":1,"dx":2,"dy":-1,"no_coalesce":false}\n',
    b'{"cmd":"stream_input","action":"move_relative_native","params":{"dx":1,"dx":2}}\n',
])
def test_incomplete_or_conflicting_request_never_reaches_input(server, wire):
    agent, client, *_ = server
    agent._inputs = Mock()
    client._connect()
    client._sock.sendall(wire)
    client._sock.shutdown(socket.SHUT_WR)
    assert client._reader.readline() == b''
    agent._inputs.ordinary.assert_not_called()
    agent._inputs.bound.assert_not_called()


def test_input_status_and_legacy_snapshot_during_empty_wait(server):
    require_global_mapping()
    agent, client, debug, inputs = server
    np.testing.assert_array_equal(debug.frame(), IMAGE)
    with client.start_stream() as stream:
        assert agent.waiting.wait(1)
        agent.legacy.close.assert_called_once()
        with ThreadPoolExecutor(3) as pool:
            frame = pool.submit(debug.frame)
            action = pool.submit(inputs.call, 'key_down', key='a')
            status = pool.submit(stream.status)
            assert status.result(1)['seq'] == 1
            assert action.result(1)['ok']
            np.testing.assert_array_equal(frame.result(1), IMAGE)
        agent.input.key_down.assert_called_once_with(4, 'a')
        agent.legacy.do_get_frame_wait.assert_called_once()
        assert stream.wait_next(timeout=.01) is None
        with pytest.raises(protocol.AgentError):
            debug.call('configure', window={})
    agent.probe.close.assert_called_once()
    np.testing.assert_array_equal(debug.frame(), IMAGE)
    assert agent.legacy.do_get_frame_wait.call_count == 2


@pytest.mark.parametrize('disconnect', [True, False])
def test_only_owner_can_stop_and_disconnect_or_idle_revokes(server, monkeypatch, disconnect):
    require_global_mapping()
    agent, owner, other, debug = server
    if not disconnect:
        monkeypatch.setattr(protocol, 'STREAM_IDLE_TIMEOUT', .5)
    with FrameStream.create(SPEC) as reader:
        req = protocol.stream_request(SPEC)
        owner.call('stream_start', **req)
        assert reader.wait_next(timeout=2) is not None
        owner.call('stream_start', **req)
        with pytest.raises(protocol.AgentError):
            other.call('stream_stop', generation=req['generation'])
        with pytest.raises(protocol.AgentError):
            owner.call('stream_stop', generation='ff' * 16)
        assert owner.call('stream_status', generation=req['generation'])['state'] == 'running'
        agent.open_capture.assert_called_once()
        if disconnect:
            owner.close()
        with pytest.raises(StreamStopped):
            reader.wait_next(timeout=2)
        agent._worker.thread.join(1)
        assert not agent._worker.thread.is_alive()
        np.testing.assert_array_equal(debug.frame(), IMAGE)


def test_handoff_does_not_block_control_or_start_second_capture(server):
    require_global_mapping()
    agent, owner, debug, inputs = server
    entered, resume = threading.Event(), threading.Event()

    def delayed(timeout):
        entered.set()
        assert resume.wait(3)
        return IMAGE

    agent.legacy.do_get_frame_wait.side_effect = delayed
    with ThreadPoolExecutor(1) as pool, FrameStream.create(SPEC) as reader:
        pending = pool.submit(debug.frame)
        try:
            assert entered.wait(1)
            assert owner.call('stream_start', **protocol.stream_request(SPEC))['state'] == 'starting'
            assert inputs.frame() is None
            agent.open_capture.assert_not_called()
            assert inputs.call('key_up', key='a')['ok']
        finally:
            resume.set()
        np.testing.assert_array_equal(pending.result(1), IMAGE)
        assert reader.wait_next(timeout=2) is not None
        agent.legacy.close.assert_called_once()
        agent.open_capture.assert_called_once()


def test_stuck_teardown_prevents_fallback_and_replacement(server):
    require_global_mapping()
    agent, owner, debug, other = server
    release = threading.Event()
    agent.probe.close.side_effect = lambda: release.wait(5)
    with FrameStream.create(SPEC) as reader:
        owner.call('stream_start', **protocol.stream_request(SPEC))
        assert reader.wait_next(timeout=2) is not None
        try:
            reply = owner.call('stream_stop', generation=SPEC.generation.hex())
            assert reply['state'] == 'stopping'
            assert reply['error_type'] == 'TimeoutError'
            assert debug.frame() is None
            agent.legacy.do_get_frame_wait.assert_not_called()
            with pytest.raises(protocol.AgentError, match='busy'):
                other.call('stream_start', **protocol.stream_request(StreamSpec(2, 3, 4, 17, 11)))
        finally:
            release.set()
        agent._worker.thread.join(1)
        np.testing.assert_array_equal(debug.frame(), IMAGE)


def test_new_generation_ignores_old_stop(server):
    require_global_mapping()
    agent, owner, debug, _ = server
    with FrameStream.create(SPEC) as reader:
        owner.call('stream_start', **protocol.stream_request(SPEC))
        assert reader.wait_next(timeout=2) is not None
        assert owner.call('stream_stop', generation=SPEC.generation.hex())['state'] == 'stopped'
    agent.probe.reset_mock()
    new = StreamSpec(2, 3, 4, 17, 11)
    with FrameStream.create(new) as reader:
        owner.call('stream_start', **protocol.stream_request(new))
        assert reader.wait_next(timeout=2) is not None
        with pytest.raises(protocol.AgentError):
            owner.call('stream_stop', generation=SPEC.generation.hex())
        np.testing.assert_array_equal(debug.frame(), IMAGE)
