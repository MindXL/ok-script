"""One-use permits for MindXL frame-bound and native input."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from ok.child_session import client, protocol
from ok.child_session.stream import FramePacket, StaleDecision, StreamStopped
from ok.device.capture_methods.child_session import ChildSessionCaptureMethod, ChildSessionWindow
from ok.device.interaction_methods.child_session import ChildSessionInteraction
from ok.task import capture_stream
from ok.task.task import BaseTask
from ok.util.handler import ExitEvent
from test_child_session_dispatch import Pause, wire
from test_executor_jobs import make_test_executor


@pytest.fixture
def decision(wire, monkeypatch):
    event = ExitEvent()
    window = ChildSessionWindow(wire.agent, event)
    capture = ChildSessionCaptureMethod(wire.agent, window, event)
    executor = make_test_executor(capture, ChildSessionInteraction(capture, window))
    executor.thread = threading.current_thread()
    executor.exit_event = event
    executor.paused = False
    task = executor.current_task = BaseTask(executor, SimpleNamespace(tr=str))
    task.running = task._enabled = True
    wire.agent.call('ping')
    wire.connection = wire.agent.connection_id
    with task.capture_stream() as stream:
        wire.now = time.perf_counter_ns()
        monkeypatch.setattr(capture_stream, 'time', SimpleNamespace(perf_counter_ns=lambda: wire.now,
                                                                     monotonic=time.monotonic))
        packet = FramePacket(stream._spec, 2, wire.now, wire.now, wire.now, np.zeros((11, 17, 3), np.uint8))
        wire.control = stream._client
        wire.control._frames.wait_next.return_value = packet
        wire.packet = stream.wait_next(timeout=1)
        wire.stream = stream
        wire.permit = Mock(return_value=None)
        wire.options = dict(max_age=.2, params={}, expected_connection=wire.connection, before_send=wire.permit)
        wire.writes.clear()
        wire.received.clear()
        yield wire


def submit(d, action='click', **options):
    return d.stream.submit_input(d.packet, action, **(d.options | options))


@pytest.mark.parametrize('change', ['agent', 'window', 'missing'])
def test_pid_mismatch_prevents_consuming_a_stream_permit(decision, change):
    d = decision
    assert d.packet.spec.pid == d.target['pid'] != d.status['agent_pid']
    if change == 'agent':
        d.status['agent_pid'] = d.packet.spec.pid
    elif change == 'window':
        d.target['pid'] = d.status['agent_pid']
    else:
        d.target['target_pid'] = d.target.pop('pid')
    with pytest.raises(StreamStopped):
        submit(d)
    d.permit.assert_not_called()
    assert d.received == ['window_info', 'stream_stop'] and not d.effects


def test_permit_follows_probes_and_encoding_on_original_socket(decision, monkeypatch):
    d = decision
    params = dict(dx=5, dy=-6)
    sock = d.agent._sock

    def consume():
        assert d.received == ['window_info']
        assert d.control._input_socket is None
        assert not client._dispatch_lock.locked()
        params.update(dx=999)
        patch.setattr(client.AgentClient, 'agent_info', lambda self: pytest.fail('late identity read'))
        patch.setattr(protocol, '_encode_message', lambda *a: pytest.fail('late encoding'))

    d.permit.side_effect = consume
    with monkeypatch.context() as patch:
        assert submit(d, 'move_relative_native', params=params) == {'ok': True}
    d.permit.assert_called_once_with()
    assert d.received == ['window_info', 'stream_input']
    assert d.writes[-1][0] is d.control._input_socket is sock
    assert protocol.parse_message_line(d.writes[-1][1]) == dict(
        cmd='stream_input', action='move_relative_native', params=dict(dx=5, dy=-6, no_coalesce=False),
        decision=protocol.decision_request(d.packet, d.now + 200_000_000))


@pytest.mark.parametrize('action,params', [
    ('launch', {'path': 'a'}), ('key_up', {'key': 'a'}), ('mouse_up', {}), ('front', {}),
    ('key_down', {'key': 'not_a_key'}), ('send_key', {'key': 'ctrl+a'}),
    ('click', dict(x=-2, y=8)), ('mouse_down', dict(x=0, y=-1)), ('move', dict(x=17, y=0)),
    ('scroll', dict(x=16, y=11, amount=1)), ('swipe', dict(from_x=0, from_y=0, to_x=17, to_y=10)),
    ('stream_stop', {}), ('stream_input', {}), ('click', {'decision': {}}),
    ('move_relative_native', {'dx': True, 'dy': 1}), ('move_relative_native', {'dx': 1 << 31, 'dy': 1}),
    ('move_relative_native', {'dx': 1, 'dy': 2, 'no_coalesce': 0}),
    ('move_relative_native', {'dx': 1, 'dy': 2, 'extra': False}),
])
def test_reject_unbound_or_malformed_request(decision, action, params):
    with pytest.raises(protocol.AgentError):
        submit(decision, action, params=params)
    decision.permit.assert_not_called()
    assert not decision.received


@pytest.mark.parametrize('change', ['missing', 'closed', 'reconnected', 'focus', 'target', 'revoke',
                                    'control', 'native', 'bound', 'age', 'foreign', 'encoding'])
def test_failed_preflight_does_not_consume_or_reconnect(decision, change):
    d = decision
    if change == 'missing':
        d.options['expected_connection'] = None
    elif change == 'closed':
        d.agent.close()
    elif change == 'reconnected':
        d.agent.close()
        d.agent.call('ping')
        d.received.clear()
        d.writes.clear()
    elif change == 'focus':
        d.target['foreground'] = False
    elif change == 'target':
        d.target['pid'] += 1
    elif change == 'revoke':
        d.window.side_effect = d.agent.invalidate_connection
    elif change == 'control':
        d.window.side_effect = d.control._control.invalidate_connection
    elif change in ('native', 'bound'):
        capability = protocol.RELATIVE_MOUSE_CAPABILITY if change == 'native' else protocol.STREAM_INPUT_CAPABILITY
        d.agent._hello['capabilities'].remove(capability)
    elif change == 'age':
        d.now += 200_000_000
    elif change == 'foreign':
        d.packet = object()
    with pytest.raises((StreamStopped, StaleDecision, protocol.AgentError)):
        if change == 'encoding':
            submit(d, 'input_text', params={'text': '\ud800'})
        else:
            submit(d, 'move_relative_native', params=dict(dx=1, dy=2))
    d.permit.assert_not_called()
    assert not d.effects and 'hello' not in d.received and 'stream_input' not in d.received


@pytest.mark.parametrize('change', ['pause', 'run', 'device', 'frame', 'age', 'stop', 'control', 'input'])
def test_local_revocation_after_consumption_blocks_write(decision, change):
    d = decision
    executor = d.stream.executor

    def interrupt():
        if change == 'pause':
            executor.paused = True
        elif change == 'run':
            executor._capture_run += 1
        elif change == 'device':
            executor.device_manager.interaction = object()
        elif change == 'frame':
            executor._frame = None
        elif change == 'age':
            d.now += 200_000_000
        elif change == 'stop':
            d.control._frames.check_running.side_effect = StreamStopped()
        else:
            target = d.agent if change == 'input' else d.control._control
            target.invalidate_connection()

    def consume():
        pool.submit(interrupt).result(timeout=2)

    d.permit.side_effect = consume
    with ThreadPoolExecutor(1) as pool, pytest.raises((StreamStopped, StaleDecision, client.AgentNotReady)):
        submit(d)
    d.permit.assert_called_once_with()
    assert not d.effects and 'stream_input' not in d.received


@pytest.mark.parametrize('error', [False, True, protocol.AgentError('refuse'), OSError('refuse'), StreamStopped()])
def test_refusal_preserves_exception_and_release_path(decision, error):
    d = decision
    inputs = d.stream.input_for(d.packet, max_age=.2)
    assert submit(d, 'key_down', params={'key': 'a'}, before_send=None)['ok']
    if isinstance(error, Exception):
        d.permit.side_effect = error
    else:
        d.permit.return_value = error
    with pytest.raises(type(error) if isinstance(error, Exception) else protocol.AgentError) as raised:
        submit(d)
    if isinstance(error, Exception):
        assert raised.value is error
    d.permit.assert_called_once_with()
    d.now += 200_000_000
    inputs.send_key_up('a')
    assert d.effects == ['key_down', 'key_up']


@pytest.mark.parametrize('nested', ['client', 'control', 'bound', 'authorized'])
def test_no_reentry_or_automatic_reuse(decision, nested):
    d = decision
    inputs = d.stream.input_for(d.packet, max_age=.2)
    d.permit.side_effect = {'client': lambda: d.agent.call('click'), 'control': d.control.status,
                            'bound': lambda: inputs.send_key('a'),
                            'authorized': lambda: submit(d)}[nested]
    with pytest.raises(protocol.AgentError, match='nested'):
        submit(d)
    assert d.received == ['window_info'] and not d.effects
    d.permit.side_effect = [None, protocol.AgentError('already consumed')]
    assert submit(d)['ok']
    with pytest.raises(protocol.AgentError, match='already consumed'):
        submit(d)
    assert d.effects == ['click'] and d.permit.call_count == 3


def test_unconfirmed_action_closes_stream_without_retry(decision):
    d = decision
    d.lose_reply = True
    with pytest.raises(protocol.InputOutcomeUnknown):
        submit(d)
    d.permit.assert_called_once_with()
    assert d.effects == ['click'] and d.received.count('stream_input') == 1
    assert d.stream._client is d.agent.connection_id is None


@pytest.mark.parametrize('options,error', [
    (dict(max_age=True), ValueError), (dict(max_age=float('nan')), ValueError),
    (dict(max_age=0), ValueError), (dict(before_send=False), protocol.AgentError),
])
def test_invalid_options_leave_stream_usable(decision, options, error):
    with pytest.raises(error):
        submit(decision, **options)
    decision.permit.assert_not_called()
    assert not decision.received
    assert submit(decision)['ok']


def test_ordinary_native_requires_support_on_the_pinned_socket(wire):
    wire.agent.call('ping')
    wire.agent._hello['capabilities'].remove(protocol.RELATIVE_MOUSE_CAPABILITY)
    permit = Mock(return_value=None)
    with pytest.raises(protocol.AgentError, match=protocol.RELATIVE_MOUSE_CAPABILITY):
        wire.agent.call_once('move_relative_native', params=dict(dx=1, dy=2),
                             expected_connection=wire.agent.connection_id, before_send=permit)
    permit.assert_not_called()
    assert wire.received == ['hello', 'ping'] and not wire.effects


@pytest.mark.parametrize('change', ['policy', 'paused', 'revoked'])
def test_last_identity_read_can_still_cancel_the_permit(decision, monkeypatch, change):
    d = decision
    pause = Pause(2)  # Verify the window reply, then prepare the input.
    d.window.side_effect = lambda: monkeypatch.setattr(d.agent, 'agent_info', lambda: pause() or d.info.copy())

    def send():
        d.stream.executor.thread = threading.current_thread()
        submit(d)

    def cancel():
        if change == 'policy':
            d.host.settings = lambda: {'elevate': False}
        elif change == 'paused':
            d.stream.executor.paused = True
        else:
            d.agent.invalidate_connection()

    error = pause.race(send, cancel)
    assert isinstance(error, (StreamStopped, client.AgentNotReady))
    if change == 'policy':
        assert d.agent.connection_id is None
    d.permit.assert_not_called()
    assert 'stream_input' not in d.received and not d.effects


@pytest.mark.parametrize('entry,admit', [
    ('authorized', False), ('authorized', True), ('no_callback', True), ('legacy', True), ('release', True),
])
def test_frame_invalidation_between_local_check_and_admission(decision, monkeypatch, entry, admit):
    d = decision
    executor = d.stream.executor
    capture = executor.method
    inputs = d.stream.input_for(d.packet, max_age=.2)
    if entry == 'release':
        inputs.send_key_down('a')
    pause = Pause()
    check = d.agent._check_dispatch

    def at_admission(sock, connection, stream=None, params=None, *, bind=False):
        # Suspend the sender after its last local check, before taking the
        # dispatch lock. The capture owner must be able to revoke in this gap.
        if stream is d.control and bind == admit:
            pause()
        return check(sock, connection, stream, params, bind=bind)

    monkeypatch.setattr(d.agent, '_check_dispatch', at_admission)

    def send():
        executor.thread = threading.current_thread()
        if entry == 'release':
            inputs.send_key_up('a')
        elif entry == 'legacy':
            inputs.send_key('a')
        elif entry == 'no_callback':
            submit(d, before_send=None)
        else:
            submit(d)

    error = pause.race(send, lambda: executor.invalidate_child_capture(capture))
    assert executor._frame is None and executor._capture_run != d.stream._run
    assert d.permit.call_count == int(entry == 'authorized' and admit)
    if entry == 'release':
        assert error is None and d.effects == ['key_down', 'key_up']
    else:
        assert isinstance(error, StreamStopped)
        assert not d.effects and 'stream_input' not in d.received
        assert d.control._input_socket is None


@pytest.mark.parametrize('lost', [False, True])
def test_invalidation_after_admission_preserves_the_receipt(decision, lost):
    d = decision
    executor = d.stream.executor
    d.after_effect.side_effect = lambda: executor.invalidate_child_capture(executor.method)
    d.lose_reply = lost
    if lost:
        with pytest.raises(protocol.InputOutcomeUnknown):
            submit(d)
    else:
        assert submit(d) == {'ok': True}
    assert executor._frame is None and d.effects == ['click']
    d.permit.assert_called_once_with()
    assert d.received.count('stream_input') == 1
