"""Deterministic tests of the acceptance harness. No live capture or input."""

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from benchmarks.child_session_metrics import Frames


def test_passive_counters_distinguish_duplicates_draw_gaps_and_publication_gaps():
    frames = Frames(0, 3, 4)
    frames.observe(10_000_000, 3, SimpleNamespace(seq=5, capture_ns=4_000_000,
                                               publish_ns=6_000_000, receive_ns=8_000_000))
    frames.observe(50_000_000, 7, SimpleNamespace(seq=7, capture_ns=40_000_000,
                                               publish_ns=44_000_000, receive_ns=46_000_000))
    assert frames.summary(200_000_000) == dict(seconds=.2, reads=2, changes=1, fps=5.0, draw_gaps=3,
                                               seq_gaps=1, timeouts=0, age_ms=[5, 5.9], pause_ms=150)
    with pytest.raises(ValueError):
        frames.observe(210_000_000, 6, None)
    with pytest.raises(ValueError):
        frames.observe(210_000_000, 8, SimpleNamespace(seq=7))


def test_demand_has_no_invented_sequence_or_age():
    frames = Frames(0, 3, None)
    frames.observe(10_000_000, 3, None)
    stats = frames.summary(20_000_000)
    assert stats['age_ms'] is stats['seq_gaps'] is None
    assert stats['fps'] == 0 and stats['pause_ms'] == 20


@pytest.fixture
def bench():
    if sys.platform != 'win32':
        pytest.skip('Windows benchmark orchestrator')
    from benchmarks import child_session_stream
    return child_session_stream


def test_target_check_distinguishes_agent_and_window_processes(bench, monkeypatch):
    monkeypatch.setattr(bench.win_api, 'process_session_id', lambda pid: 2)
    window = dict(hwnd=4, width=1280, height=720)
    target = dict(window, pid=3)
    client = MagicMock()
    report = dict(window, foreground=True, session=2)
    for identity in (dict(pid=3), dict(pid=7, project='agent', target_pid=3), dict(target_pid=3),
                     dict(agent_pid=7, project='agent', pid=3)):
        client.call.return_value = dict(report, **identity)
        bench.check_target(client, target)
    for wrong in (dict(pid=3, project='agent'), dict(pid=3, target_pid=7),
                  dict(agent_pid=3), dict(agent_pid=3, pid=7), dict(agent_pid=3, target_pid=3)):
        client.call.return_value = dict(report, **wrong)
        with pytest.raises(RuntimeError, match='target changed'):
            bench.check_target(client, target)


def test_feedback_timeout_stops_without_another_input(bench, monkeypatch, tmp_path):
    target = dict(width=1280, height=720, fps=30, inputs=0)
    client = MagicMock()
    client.call.return_value = dict(elevated=True)
    events = []
    now = 0

    def advance(*_):
        nonlocal now
        now += 100_000_000
        return now, now // 100_000_000, 0, None

    monkeypatch.setattr(bench, 'clock', lambda: now)
    monkeypatch.setattr(bench, 'log', lambda event, **data: events.append((event, data)))
    monkeypatch.setattr(bench, 'read', advance)
    monkeypatch.setattr(bench, 'check_target', lambda *_: None)
    monkeypatch.setattr(bench.lab, 'result', lambda *_: dict(draws=now // 100_000_000, sampled_ns=now))
    with pytest.raises(TimeoutError, match='without retry'):
        bench.measure(tmp_path, client, target, False, False)
    assert events[-1][0] == 'feedback_timeout'
    assert events[-1][1]['sent'] == 1 and events[-1][1]['seen'] == 0
    assert [c.args[0] for c in client.call.call_args_list] == ['ping', 'send_key']


def test_long_run_bins_by_elapsed_time_and_closes_one_generation(bench, monkeypatch):
    now = 0
    client = MagicMock()
    events = []
    releases = []

    def read(*_):
        nonlocal now
        now += 1_000_000_000
        return now, now // 1_000_000_000, 0, None

    monkeypatch.setattr(bench, 'read', read)
    monkeypatch.setattr(bench, 'baseline', lambda *_: (Frames(0, 0, None), None))
    monkeypatch.setattr(bench, 'clock', lambda: now)
    monkeypatch.setattr(bench, 'released', releases.append)
    monkeypatch.setattr(bench, 'log', lambda event, **data: events.append((event, data)))
    bench.long_run(client, dict(inputs=0), {})
    blocks = [b for k, b in events if k == 'block']
    assert len(blocks) == 12 and all(b['changes'] == 300 for b in blocks)
    assert blocks[-1]['elapsed'] == 3600
    assert len([k for k, _ in events if k == 'resource']) == 721
    assert releases == [client.start_stream.return_value.__enter__.return_value.spec]
    client.start_stream.assert_called_once()
    client.start_stream.return_value.__exit__.assert_called_once()


def test_cycle_probe_compares_idle_batches_without_input(bench, monkeypatch, tmp_path):
    from benchmarks import child_session_handles
    monkeypatch.setattr(child_session_handles, 'census', lambda _: {'Event': 2})
    connections = MagicMock()
    monkeypatch.setattr(bench, 'AgentClient', connections)
    events = []
    measured = []
    client = MagicMock()
    target = dict(pid=23, inputs=0)
    now = 0

    def advance(seconds):
        nonlocal now
        now += round(seconds * 1e9)

    monkeypatch.setattr(bench, 'clock', lambda: now)
    monkeypatch.setattr(bench.time, 'sleep', advance)
    monkeypatch.setattr(bench.lab, 'configure', lambda *a, **kw: target)
    monkeypatch.setattr(bench.psutil, 'Process', MagicMock())
    monkeypatch.setattr(bench, 'log', lambda event, **data: events.append((event, data)))
    monkeypatch.setattr(bench, 'baseline', lambda *_: None)
    monkeypatch.setattr(bench, 'check_target', lambda *_: None)
    monkeypatch.setattr(bench, 'released', measured.append)
    monkeypatch.setattr(bench, 'resources', lambda *_: {})
    monkeypatch.setattr(bench, 'decode', lambda _: (345, 0))
    bench.endurance(tmp_path, None, client, dict(pid=17), cycles_only=True)
    assert len(measured) == 155
    assert [d['number'] for k, d in events if k == 'cycle'] == list(range(1, 156))
    for batch in range(6):
        samples = [d['seconds'] for k, d in events if k == 'idle' and d['batch'] == batch]
        assert samples == [0, 1, 5, 15, 30] + (list(range(35, 181, 5)) if batch == 5 else [])
    assert [d['delay'] for k, d in events if k == 'connections'] == [0, 5]
    assert all(d['agent_types'] == {'Event': 2} for k, d in events if k in ('idle', 'connections'))
    assert connections.call_count == connections.return_value.close.call_count == 30
    client.call.assert_not_called()
    client.stream_input.assert_not_called()
    client.frame.assert_called_once()


@pytest.mark.skipif(sys.platform != 'win32' or sys.maxsize < 2**32, reason='Windows x64 handle diagnostics')
def test_handle_snapshot_identifies_and_releases_an_event():
    import os
    import win32event
    from benchmarks.child_session_handles import handle_table

    event = win32event.CreateEvent(None, True, False, None)
    value = int(event)
    try:
        assert handle_table(os.getpid())[value][0] == 'Event'
    finally:
        event.Close()
    assert handle_table(os.getpid()).get(value, (None,))[0] != 'Event'


def test_item_probe_runs_in_child_without_agent(bench, monkeypatch, tmp_path):
    lab = MagicMock()
    lab.installed.return_value = dict(version='test', admin=False)
    lab.Viewer.return_value.child = 2
    lab.target_window.return_value.__enter__.return_value = dict(pid=7, hwnd=8)
    lab.configure.return_value = dict(pid=7, hwnd=8)
    lab.result.return_value = dict(session=2, version='test')
    monkeypatch.setattr(bench, 'lab', lab)
    log = MagicMock()
    monkeypatch.setattr(bench, 'log', log)
    bench.run(tmp_path, 'item', None)
    assert lab.scheduled.call_args.args[2:4] == (2, False)
    assert lab.scheduled.call_args.args[-3:] == (2, 7, 8)
    lab.agent_client.assert_not_called()
    lab.Viewer.return_value.disconnect.assert_called_once()
    log.assert_any_call('item', session=2, version='test')


@pytest.mark.parametrize('hwnd, status, releases', [(None, 0, [1]), (9, 0, [2, 1]), (9, -1, [1])])
def test_item_probe_releases_each_acquired_reference(bench, monkeypatch, hwnd, status, releases):
    from benchmarks import child_session_probe as probe

    def factory(_name, _iid, output):
        output._obj.value = 1

    def create(_factory, window, _iid, output):
        assert window == 9
        if not status:
            output._obj.value = 2
        return status

    released = []
    api = SimpleNamespace(RoGetActivationFactory=factory)
    monkeypatch.setattr(probe, '_method', lambda *_: create)
    monkeypatch.setattr(probe, '_release', lambda obj: released.append(obj.value))
    if status:
        with pytest.raises(OSError, match='CreateForWindow'):
            probe._once(api, None, hwnd)
    else:
        probe._once(api, None, hwnd)
    assert released == releases
