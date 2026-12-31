"""Native input timing over socket pairs and Global mappings, with no desktop input."""

import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from unittest.mock import Mock, call

import pytest

from ok.child_session import client, protocol, relative_mouse, stream_worker
from ok.child_session.stream import StreamStopped
from test_child_session_stream_input import child_task, decision, development, inputs, server

pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Windows Agent and shared memory')


@pytest.fixture
def native(child_task, inputs, monkeypatch):
    from ok.child_session import agent_server

    dev, agent = child_task
    _, _, agent.input = inputs
    del agent.input._blocker  # Include the real foreground check, even for a same-PID dialog.
    agent.pid, agent.foreground, agent.state = 3, 4, 'Active'
    monkeypatch.setattr('win32process.GetWindowThreadProcessId', lambda hwnd: (0, agent.pid))
    monkeypatch.setattr('win32gui.GetForegroundWindow', lambda: agent.foreground)
    monkeypatch.setattr('win32gui.IsIconic', lambda hwnd: False)
    monkeypatch.setattr(agent_server.win_api, 'session_state', lambda session: agent.state)
    agent.window.client_size.return_value = (17, 11)
    agent.validate_target = agent_server.Agent.validate_target.__get__(agent)
    agent.submit = Mock(return_value=1)
    agent.load = Mock(return_value=agent.submit)
    monkeypatch.setattr(relative_mouse, '_send_input', agent.load)
    return dev, agent


@contextmanager
def blocked_move(send, gate):
    """Pause either before the final guard (load) or inside SendInput (submit)."""
    entered, resume = threading.Event(), threading.Event()

    def pause(*args):
        entered.set()
        assert resume.wait(10)
        return gate.return_value

    gate.side_effect = pause
    with ThreadPoolExecutor(3) as pool:
        pending = pool.submit(send, protocol.RELATIVE_MOUSE_COMMAND, dx=7, dy=-11, no_coalesce=True)
        try:
            assert entered.wait(2)
            yield pending, pool
        finally:
            resume.set()


@pytest.mark.parametrize('change', [
    'hwnd', 'pid', 'foreground', 'size', 'session', 'rdp', 'expired', 'evicted', 'stopped', 'replaced',
])
def test_recheck_bound_move_at_injection(native, monkeypatch, change):
    dev, agent = native
    with decision(dev) as (stream, packet, send), ExitStack() as stack:
        worker = agent._worker
        worker.check_input = Mock(wraps=worker.check_input)
        agent.window_info = Mock(wraps=agent.window_info)
        agent._inputs.ordinary = Mock(wraps=agent._inputs.ordinary)
        with blocked_move(send, agent.load) as (pending, pool):
            agent.window_info.assert_called_once()
            worker.check_input.assert_called_once()
            if change == 'hwnd':
                agent.window.hwnd = 9
            elif change in ('pid', 'foreground', 'session'):
                setattr(agent, change, 9)
            elif change == 'size':
                agent.window.client_size.return_value = (18, 11)
            elif change == 'rdp':
                agent.state = 'Disconnected'
            elif change == 'expired':
                # Advance only the Agent clock to the exclusive deadline.
                clock = Mock(wraps=time)
                clock.perf_counter_ns.return_value = worker.check_input.call_args.args[-1]
                monkeypatch.setattr(stream_worker, 'time', clock)
            elif change == 'evicted':
                # Publish through the real writer until it forgets this decision.
                capacity = len(worker._stream._publications)
                for _ in range(capacity):
                    dev.app.publish(3)
                last = packet.seq + capacity
                assert stream.wait_next(after_seq=last - 1, timeout=3).seq == last
            else:
                pool.submit(stream.close).result(timeout=2)
                assert not worker.thread.is_alive()
                if change == 'replaced':
                    current, new_packet, _ = stack.enter_context(decision(dev))
                    assert new_packet.generation != packet.generation

        reason = {'expired': 'expired', 'evicted': 'stale or unknown'}.get(change, 'stopped')
        with pytest.raises(protocol.AgentError, match=reason) as error:
            pending.result()
        assert not isinstance(error.value, protocol.InputOutcomeUnknown)
        assert worker.check_input.call_count == 2
        agent.load.assert_called_once()
        agent.submit.assert_not_called()
        agent.input.mouse.move.assert_not_called()
        agent._inputs.ordinary.assert_not_called()
        if change in ('expired', 'evicted'):
            assert stream.status()['state'] == 'running'
        else:
            with pytest.raises(StreamStopped):
                stream.wait_next(timeout=1)
        if change == 'replaced':
            assert current.status()['state'] == 'running'


def test_blocked_move_serializes_input_but_allows_frames_heartbeat_and_stop(native, server, monkeypatch):
    dev, agent = native
    _, _, legacy, _ = server
    device = agent.input
    queued, heartbeat, released = threading.Event(), threading.Event(), threading.Event()
    monkeypatch.setattr(client, 'HEARTBEAT_INTERVAL', .02)
    with decision(dev) as (stream, _, send):
        assert send('key_down', key='a')['ok']
        assert send('key_down', key='b')['ok']
        # A legacy press takes ownership of b. Stream teardown must leave it held.
        assert legacy.call('key_down', key='b')['ok']
        device.bring_to_front.assert_called_once_with(4, None)
        device.bring_to_front.reset_mock()
        device.keyboard.release.side_effect = lambda key: released.set()
        ordinary, status = agent._inputs.ordinary, stream.status

        def enqueue(*args):
            queued.set()
            return ordinary(*args)

        def beat():
            reply = status()
            if reply['state'] == 'running' and reply['seq'] == 3:
                heartbeat.set()
            return reply

        with blocked_move(send, agent.submit) as (pending, pool):
            monkeypatch.setattr(agent._inputs, 'ordinary', enqueue)
            monkeypatch.setattr(stream, 'status', beat)
            move = pool.submit(legacy.call, 'move_relative', dx=2, dy=-3)
            assert queued.wait(2)
            dev.app.publish(3)
            packet = stream.wait_next(timeout=2)
            assert packet.seq == 3 and (packet.image == 3).all()
            assert heartbeat.wait(2)
            pool.submit(stream.close).result(timeout=2)
            assert not agent._worker.thread.is_alive()
            assert not move.done() and not pending.done()
            device.mouse.move.assert_not_called()
            device.bring_to_front.assert_not_called()
            device.keyboard.release.assert_not_called()

        assert pending.result()['ok'] and move.result()['ok']
        agent.submit.assert_called_once()
        device.mouse.move.assert_called_once_with(2, -3)
        device.bring_to_front.assert_called_once_with(4, None)
        device.bring_to_front.reset_mock()
        assert released.wait(2)
        device.keyboard.release.assert_called_once_with('a')
        assert legacy.call('key_up', key='b')['ok']
        assert device.keyboard.release.call_args_list == [call('a'), call('b')]
