"""Synthetic R4 journals and calls. No live desktop or input."""

import json
import sys
from collections import Counter
from unittest.mock import MagicMock

import pytest

from benchmarks import child_session_relative_metrics as metrics

MS = 1_000_000


def test_schedule_rotates_every_position_and_balances_both_axes():
    cases = list(metrics.schedule())
    assert len(cases) == 86
    for bound in (False, True):
        for phase in ('single', 'paced', 'serial', 'capture'):
            methods = ['legacy', 'move', 'no_coalesce']
            if phase == 'capture':
                methods.append('baseline')
            order = [c['method'] for c in cases if c['bound'] == bound and c['phase'] == phase]
            for i in range(len(methods)):
                assert Counter(order[i::len(methods)]) == Counter(methods)
    assert len(metrics.MOVES) == 10 and all(sum(axis) == 0 for axis in zip(*metrics.MOVES))


def test_capture_excludes_anchor_and_separates_consumer_delay_from_writer_gaps():
    def frame(seq, draw, start, capture, end, timeouts=()):
        return dict(seq=seq, draw=draw, start_ns=start * MS, capture_ns=capture * MS, publish_ns=(capture + 1) * MS,
                    receive_ns=(end - 1) * MS, end_ns=end * MS, timeouts=timeouts)

    frames = [frame(1, 2, 0, 3, 10), frame(2, 2, 14, 23, 26), frame(5, 6, 40, 300, 310, [290 * MS])]
    batch = metrics._batch(dict(phase='capture'), frames, [], [100, 200], [], [], [10 * MS, 20 * MS, 310 * MS])
    info = metrics._summary(('capture', False, 'baseline'), [batch])
    assert info['draw_hz'] == 6.667 and info['wait_ms'] == [141, 257.1]
    assert info['capture'] == dict(fps=3.333, age_ms=[5.5, 8.65], reads=2, changes=1, draw_gaps=3, seq_gaps=2,
                                   timeouts=1, publish_pairs=1, publish_max_ms=20, client_max_ms=14, pause_ms=300)


def test_continuous_messages_are_aggregate_only_even_with_an_exact_count():
    calls = [dict(start_ns=10, end_ns=90, x=100, y=200, dx=7, dy=0),
             dict(start_ns=20, end_ns=100, ack_ns=24, dx=-7, dy=0)]
    events = [dict(kind='raw', ns=ns, x=x, y=0, relative=True, flags=8) for ns, x in ((14, 7), (25, -7))]
    events += [dict(kind='move', ns=26, x=100, y=200), dict(kind='move', ns=101, x=300, y=400)]
    batch = metrics._batch(dict(phase='serial'), [], calls, [], events, [e['ns'] for e in events], [])
    raw = metrics._messages([batch], 'raw', False)
    move = metrics._messages([batch], 'move', False)
    assert raw['net'] == move['net'] == [0, 0]
    assert raw['count'] == 2 and raw['flags'] == {8: 2} and raw['absolute_sum'] == [14, 0]
    assert raw['matching_sequences'] == 1 and move['matching_sequences'] == 0
    assert move['directions'] == {'00': 1} and move['deficit'] == 1
    assert raw['latency_ms'] is move['latency_ms'] is None


def test_single_matches_both_interleaved_channels_despite_background_between_calls():
    calls = [dict(start_ns=t, guard_ns=t + 1, ack_ns=t + 4, end_ns=t + 8, dx=7, dy=0, x=100, y=200)
             for t in (10, 20)]
    events = [dict(kind='raw', seq=1, ns=11, x=7, y=0, flags=0, relative=True),
              dict(kind='move', seq=2, ns=12, x=107, y=200),
              dict(kind='move', seq=3, ns=19, x=100, y=200),
              dict(kind='raw', seq=4, ns=21, x=7, y=0, flags=0, relative=True),
              dict(kind='move', seq=5, ns=22, x=107, y=200)]
    batch = metrics._batch(dict(phase='single'), [], calls, [], events, [e['ns'] for e in events], [])
    for kind in ('move', 'raw'):
        result = metrics._messages([batch], kind, True)
        assert result['matched'] == result['count'] == 2 and result['ambiguous'] == 0
        assert result['net'] == [14, 0]


def test_decision_requires_the_same_packet_and_a_guard_inside_the_call():
    spec = dict(width=1920, height=1080, generation='a')
    action = dict(cmd='stream_input', action='move_relative_native', params=dict(dx=7, dy=0, no_coalesce=True),
                  decision=dict(spec, seq=9, capture_ns=100, expires_ns=500_000_100), reply={'ok': True})
    row = dict(frame=dict(seq=9, capture_ns=100), call=dict(start_ns=120, ack_ns=150, dx=7, dy=0, action=action))
    assert metrics._call(row, (130, 500, 400), 'no_coalesce', True, 0, spec)['x'] == 500
    with pytest.raises(ValueError, match='outside call'):
        metrics._call(row, (160, 500, 400), 'no_coalesce', True, 0, spec)
    row['frame']['seq'] += 1
    with pytest.raises(ValueError, match='decision'):
        metrics._call(row, (130, 500, 400), 'no_coalesce', True, 0, spec)


@pytest.mark.parametrize('fault', [None, 'session', 'clock', 'truncated', 'ack', 'position', 'sequence', 'focus'])
def test_replay_checks_sources_and_keeps_warmup_and_background_outside_latency(monkeypatch, tmp_path, fault):
    case = dict(phase='single', bound=False, round=1, method='legacy')
    monkeypatch.setattr(metrics, 'schedule', lambda: [case])
    journal, positions = [], []

    def samples(offset, count):
        rows = []
        for i in range(count):
            start = (offset + 100 * i) * MS
            dx, dy = metrics.MOVES[i % 10]
            rows.append(dict(call=dict(start_ns=start, ack_ns=start + 2 * MS, dx=dx, dy=dy,
                                       action=dict(cmd='move_relative', dx=dx, dy=dy, reply={'ok': True}))))
            positions.append([start + 100, 500, 400])
            if offset == 10 or i:
                journal.append(dict(seq=len(journal) + 1, ns=start + MS, kind='move', x=500 + dx, y=400 + dy))
        return rows

    def checkpoint(t):
        return dict(start=t * MS, sampled=t * MS + 1, end=t * MS + 2, registered=True, focus_lost=0,
                    cursor=[500, 400], count=len(journal), pointer={})

    identity = dict(width=1920, height=1080, pid=7, hwnd=8, fps=60)
    peer = dict(isolated=True, version='test')
    begin = dict(event='begin', before=checkpoint(1), **case)
    warm = samples(10, 10)
    journal.append(dict(seq=11, ns=990 * MS, kind='move', x=10, y=10))
    group = dict(event='group', **case, warm=warm, before=checkpoint(1000),
                 rows=samples(1100, 20), after=checkpoint(3100))
    target = dict(**identity, stop=True, draws=1, mouse=checkpoint(3200))
    events = [dict(event='host', session=1, child=2, admin=True, **peer), dict(event='target', **identity),
              dict(event='agent', session=2, pid=3, admin=False, **peer), begin, group,
              dict(event='stream', spec=dict(**identity, generation='a', session_id=2), frame=dict(seq=2)),
              dict(event='status', seq=2), dict(event='released', generation='a'),
              dict(event='agent_removed', pid=3), dict(event='target_removed', pid=7),
              dict(event='done', child=2, state='Disconnected')]
    if fault == 'session':
        events[0]['session'] = 2
    elif fault == 'clock':
        group['before']['sampled'] = 0
    elif fault == 'truncated':
        journal.pop()
    elif fault == 'ack':
        warm[0]['call']['action']['reply'] = {'unknown': True}
    elif fault == 'position':
        positions.pop()
    elif fault == 'sequence':
        journal[2]['seq'] = 1
    elif fault == 'focus':
        group['after']['focus_lost'] = 1
    (tmp_path / 'agent').mkdir()
    for name, value in [('target', target), ('draws', [2]), ('agent/positions', positions)]:
        (tmp_path / f'{name}.json').write_text(json.dumps(value))
    for name, value in [('events', events), ('mouse', journal)]:
        (tmp_path / f'{name}.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in value))
    if fault:
        with pytest.raises(ValueError):
            metrics.replay(tmp_path)
    else:
        data = metrics.replay(tmp_path)
        assert data['outside'] == {'move': 1} and data['warm'] == {'move': 10}
        result, = data['groups']
        assert result['ack_ms'] == [2, 2] and result['move']['latency_ms'] == [1, 1]
        assert result['move']['matched'] == 19 and result['move']['missing'] == 1
        assert result['raw']['missing'] == 20 and result['raw']['latency_ms'] is None


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows benchmark orchestrator')
def test_capture_baseline_and_both_paths_use_same_reads_with_no_retry(monkeypatch):
    from benchmarks import child_session_relative_benchmark as bench

    task, stream = MagicMock(), MagicMock()
    submit = MagicMock()
    monkeypatch.setattr(bench.smoke, 'submit', submit)
    for method, bound in [('baseline', False), ('move', False), ('no_coalesce', True)]:
        read = MagicMock(side_effect=[(i, dict(seq=i)) for i in range(101)])
        monkeypatch.setattr(bench, 'read', read)
        case = dict(phase='capture', method=method, bound=bound)
        rows = []
        bench.sample(task, stream, {}, case, rows)
        assert [r['frame']['seq'] for r in rows] == list(range(101))
        assert submit.call_count == (0 if method == 'baseline' else 100)
        assert stream.input_for.call_count == (100 if bound else 0)
        submit.reset_mock()
    submit.side_effect = RuntimeError('unknown')
    monkeypatch.setattr(bench, 'read', MagicMock(return_value=(1, {})))
    with pytest.raises(RuntimeError, match='unknown'):
        bench.sample(task, stream, {}, case, [])
    submit.assert_called_once()
