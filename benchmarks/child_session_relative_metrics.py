"""R4 measurement schedule and offline replay. No desktop or ok-script imports."""

import argparse
import json
import sys
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

if __package__:
    from .child_session_metrics import Frames, percentiles
    from .child_session_mouse import summarize
else:
    sys.path.append(str(Path(__file__).resolve().parent))
    from child_session_metrics import Frames, percentiles
    from child_session_mouse import summarize

METHODS = ('legacy', 'move', 'no_coalesce')
MOVES = ((7, 0), (-7, 0), (0, 5), (0, -5), (7, -5), (-7, 5), (7, 5), (-7, -5), (0, -5), (0, 5))
INTERVAL_NS = {'single': 100_000_000, 'paced': 40_000_000}
DRAIN_NS = 75_000_000


def schedule():
    # Rotate the first method. Split the isolated samples into 3 x 20 so
    # every method occupies each position once, even in the latency test.
    for bound in (False, True):
        for phase in ('single', 'paced', 'serial'):
            for i in range(3):
                for method in METHODS[i:] + METHODS[:i]:
                    yield dict(phase=phase, bound=bound, round=i + 1, method=method)
    modes = ('baseline', *METHODS)
    for i in range(4):
        for bound in (bool(i % 2), not bool(i % 2)):
            for method in modes[i:] + modes[:i]:
                yield dict(phase='capture', bound=bound, round=i + 1, method=method)


def check(condition, message):
    if not condition:
        raise ValueError(message)


def _ms(values):
    return percentiles([ns / 1e6 for ns in values])


def _frames(frames):
    first, last = frames[0], frames[-1]
    stats = Frames(first['end_ns'], first['draw'], first['seq'])
    publication, consumer = [], []
    for a, b in pairwise(frames):
        stats.observe(b['end_ns'], b['draw'], SimpleNamespace(**b))
        stats.timeouts += len(b['timeouts'])
        # A skipped sequence hides at least one publication. Never interpret
        # that span as a single writer stall.
        if b['seq'] == a['seq'] + 1:
            publication.append(b['publish_ns'] - a['publish_ns'])
        consumer.append(b['start_ns'] - a['end_ns'])
    return dict(**stats.summary(last['end_ns']),
                client_max_ms=round(max(consumer) / 1e6, 3), publish_pairs=len(publication),
                publish_max_ms=round(max(publication) / 1e6, 3) if publication else None)


def _motion(vectors):
    signs = Counter(''.join('+' if v > 0 else '-' if v < 0 else '0' for v in pair) for pair in vectors)
    return dict(count=len(vectors), directions=dict(signs),
                net=[sum(v[i] for v in vectors) for i in (0, 1)],
                absolute_sum=[sum(abs(v[i]) for v in vectors) for i in (0, 1)])


def _messages(batches, kind, single):
    vectors, latency, flags = [], [], Counter()
    deficit = excess = absolute = matching_sequences = 0
    outcomes = Counter()
    for batch in batches:
        calls = batch['calls']
        events = [e for e in batch['events'] if e['kind'] == kind]
        if kind == 'raw':
            flags.update(e['flags'] for e in events)
            absolute += sum(not e['relative'] for e in events)
            delta = [(e['x'], e['y']) for e in events if e['relative']]
        else:
            # A missed isolated message must not change the next call's origin.
            delta = []
            x, y = batch['cursor']
            pending = iter(calls if single else ())
            call = next(pending, None)
            for e in events:
                while call and call['start_ns'] <= e['ns']:
                    x, y = call['x'], call['y']
                    call = next(pending, None)
                delta.append((e['x'] - x, e['y'] - y))
                x, y = e['x'], e['y']
        vectors.extend(delta)
        if calls and delta == [(c['dx'], c['dy']) for c in calls]:
            matching_sequences += 1
        deficit += max(0, len(calls) - len(delta))
        excess += max(0, len(delta) - len(calls))
        if single:
            result = batch['matches'][kind]
            latency.extend(result['latency_ns'])
            outcomes.update({k: result[k] for k in ('matched', 'missing', 'ambiguous', 'mismatched')})
    return dict(**_motion(vectors), deficit=deficit, excess=excess, absolute=absolute, flags=dict(flags),
                matching_sequences=matching_sequences, **outcomes, latency_ms=_ms(latency))


def _summary(key, batches):
    phase, bound, method = key
    calls = [c for b in batches for c in b['calls']]
    intervals = [c['start_ns'] - a['start_ns'] for b in batches for a, c in pairwise(b['calls'])]
    seconds = sum(b['end'] - b['start'] for b in batches) / 1e9
    offset = 1 if phase == 'capture' else 0
    reads = [f for b in batches for f in b['frames'][offset:]]
    waits = [f['end_ns'] - f['start_ns'] for f in reads]
    ages = [c['start_ns'] - c['action']['decision']['capture_ns'] for c in calls if bound]
    result = dict(phase=phase, bound=bound, method=method, rounds=len(batches), seconds=round(seconds, 6),
                  draw_hz=round(sum(b['draws'] for b in batches) / seconds, 3),
                  submitted=_motion([(c['dx'], c['dy']) for c in calls]),
                  ack_ms=_ms(c['ack_ns'] - c['start_ns'] for c in calls),
                  rate=round(len(calls) / seconds, 3), interval_ms=_ms(intervals),
                  wait_ms=_ms(waits), wait_total_ms=round(sum(waits) / 1e6, 3), decision_ms=_ms(ages),
                  timeouts=sum(len(f['timeouts']) for f in reads),
                  move=_messages(batches, 'move', phase == 'single'),
                  raw=_messages(batches, 'raw', phase == 'single'))
    if phase == 'capture':
        rows = [_frames(b['frames']) for b in batches]
        result['capture'] = dict(
            fps=round(sum(r['changes'] for r in rows) / seconds, 3),
            age_ms=_ms(f['receive_ns'] - f['capture_ns'] for f in reads),
            **{k: sum(r[k] for r in rows) for k in ('changes', 'reads', 'draw_gaps', 'seq_gaps',
                                                    'timeouts', 'publish_pairs')},
            **{k: max((r[k] for r in rows if r[k] is not None), default=None)
               for k in ('pause_ms', 'publish_max_ms', 'client_max_ms')})
    return result


def _call(row, point, method, bound, index, spec):
    call = row['call']
    dx, dy = MOVES[index % len(MOVES)]
    params = dict(dx=dx, dy=dy)
    cmd = 'move_relative'
    if method != 'legacy':
        cmd += '_native'
        params['no_coalesce'] = method == 'no_coalesce'
    if bound:
        frame = row['frame']
        decision = dict(spec, seq=frame['seq'], capture_ns=frame['capture_ns'],
                        expires_ns=frame['capture_ns'] + 500_000_000)
        check(call['start_ns'] < decision['expires_ns'], 'expired decision')
        expected = dict(cmd='stream_input', action=cmd, params=params, decision=decision)
    else:
        expected = dict(cmd=cmd, **params)
    check((dx, dy) == (call['dx'], call['dy']) and call['action'] == dict(expected, reply={'ok': True}),
          'wrong command, decision or acknowledgement')
    ns, x, y = point
    check(call['start_ns'] <= ns <= call['ack_ns'], 'agent position outside call')
    check(64 <= x < spec['width'] - 64 and 64 <= y < spec['height'] - 64, 'pointer at edge')
    return dict(call, x=x, y=y, guard_ns=ns, end_ns=call['ack_ns'] + DRAIN_NS)


def _rows(rows, case, positions, spec, previous, start, end, warm):
    capture = case['phase'] == 'capture'
    n = 10 if warm else 20 if case['phase'] == 'single' else 100
    check(len(rows) == n + int(capture and not warm), 'unexpected sample count')
    frames, calls = [], []
    now = start
    for i, row in enumerate(rows):
        check(('frame' in row) == (capture or case['bound'])
              and ('call' in row) == (case['method'] != 'baseline' and i < n), 'missing or extra frame or input')
        if 'frame' in row:
            f = row['frame']
            times = [f['start_ns'], *f['timeouts'], f['receive_ns']]
            check(now <= f['start_ns'] <= f['receive_ns'] <= f['end_ns'] <= end
                  and previous['seq'] < f['seq'] and previous['draw'] <= f['draw']
                  and previous['publish_ns'] <= f['capture_ns'] <= f['publish_ns'] <= f['receive_ns']
                  and times == sorted(times),
                  'invalid frame clock or sequence')
            previous, now = f, f['end_ns']
            frames.append(f)
        if 'call' in row:
            point = next(positions, None)
            check(point is not None, 'missing agent position')
            c = _call(row, point, case['method'], case['bound'], i, spec)
            check(now <= c['start_ns'] and c['end_ns'] <= end, 'input outside observation period')
            if case['phase'] == 'single' and not warm and calls:
                check(calls[-1]['end_ns'] < c['start_ns'], 'overlapping single inputs')
            calls.append(c)
            now = c['ack_ns']
    return frames, calls, previous


def _batch(case, frames, calls, cursor, journal, times, draws):
    if case['phase'] == 'capture':
        start, end = frames[0]['end_ns'], frames[-1]['end_ns']
    else:
        start = frames[0]['start_ns'] if frames else calls[0]['start_ns']
        end = calls[-1]['ack_ns']
    if case['phase'] == 'single':
        spans = [(c['start_ns'], c['end_ns']) for c in calls]
    elif calls:
        spans = [(calls[0]['start_ns'], calls[-1]['end_ns'])]
    else:
        spans = [(start, end)]
    events = [event for a, b in spans for event in journal[bisect_left(times, a):bisect_right(times, b)]]
    batch = dict(start=start, end=end, draws=bisect_right(draws, end) - bisect_right(draws, start),
                 frames=frames, calls=calls, events=events, cursor=(calls[0]['x'], calls[0]['y']) if calls else cursor)
    if case['phase'] == 'single':
        # Sequence numbers span both message types and background traffic.
        # Keep the journal contiguous for R3's integrity and matching checks.
        lo, hi = bisect_left(times, spans[0][0]), bisect_right(times, spans[-1][1])
        batch['matches'] = summarize(calls, journal[lo:hi])
        for c in calls:
            check(bisect_left(times, c['start_ns']) == bisect_left(times, c['guard_ns']),
                  'background message before injection in isolated sample')
    return batch


def replay(directory):
    def load(name):
        data = (directory / name).read_text(encoding='utf-8')
        if name.endswith('.jsonl'):
            return [json.loads(line) for line in data.splitlines()]
        return json.loads(data)

    records = load('events.jsonl')
    journal = load('mouse.jsonl')
    target, draws = load('target.json'), load('draws.json')
    points = load('agent/positions.json')
    positions = iter(points)
    times = [e['ns'] for e in journal]
    check(target['stop'] and target['mouse']['count'] == len(journal) and not target['mouse']['focus_lost']
          and target['draws'] == len(draws) and all(a < b for a, b in pairwise(draws))
          and all(e['seq'] == i for i, e in enumerate(journal, 1))
          and not summarize([], journal)['clock_regressions'], 'incomplete or unordered window journal')
    host, initial, agent = records[:3]
    check([r['event'] for r in records[:3]] == ['host', 'target', 'agent']
          and host['session'] != host['child'] == agent['session'] and host['admin'] and not agent['admin']
          and host['isolated'] and agent['isolated'] and host['version'] == agent['version']
          and all(initial[k] == target[k] for k in ('pid', 'hwnd', 'width', 'height', 'fps'))
          and [r['event'] for r in records[-5:]] == ['status', 'released', 'agent_removed', 'target_removed', 'done']
          and records[-1]['state'] == 'Disconnected' and records[-1]['child'] == host['child']
          and records[-3]['pid'] == agent['pid'] and records[-2]['pid'] == target['pid'], 'unfinished or wrong run')
    stream, = [r for r in records if r['event'] == 'stream']
    spec = stream['spec']
    check(spec['session_id'] == host['child'] and spec['generation'] == records[-4]['generation']
          and all(spec[k] == target[k] for k in ('pid', 'hwnd', 'width', 'height')), 'wrong stream target')
    previous = stream['frame']
    by_case = defaultdict(list)
    rounds = []
    pointer_differences = []
    warm_events = Counter()
    outside = Counter(e['kind'] for e in journal)
    groups = [r for r in records if r['event'] == 'group']
    begins = [r for r in records if r['event'] == 'begin']
    last = 0
    for case, begin, group in zip(schedule(), begins, groups, strict=True):
        check(all(group[k] == begin[k] == v for k, v in case.items()), 'unexpected schedule')
        first, a, b = begin['before'], group['before'], group['after']
        for state in (first, a, b):
            check(last <= state['start'] <= state['sampled'] <= state['end'] and not state['focus_lost']
                  and state['registered'] and state['pointer'] == target['mouse']['pointer']
                  and state['count'] == bisect_right(times, state['sampled']), 'invalid window checkpoint')
            last = state['end']
        _, warm, previous = _rows(group['warm'], case, positions, spec, previous, first['end'], a['start'], True)
        if warm:
            lo, hi = bisect_left(times, warm[0]['start_ns']), bisect_right(times, warm[-1]['end_ns'])
            warm_events.update(e['kind'] for e in journal[lo:hi])
        frames, calls, previous = _rows(group['rows'], case, positions, spec, previous, a['end'], b['start'], False)
        # This diagnostic uses positions independent of the message stream.
        # Pointer settings can scale relative input. A difference is not an
        # injection failure and must never cause a repeat.
        ends = [(c['x'], c['y']) for c in calls[1:]] + [tuple(b['cursor'])]
        for i, (c, (x, y)) in enumerate(zip(calls, ends), 1):
            actual = (x - c['x'], y - c['y'])
            if actual != (c['dx'], c['dy']):
                pointer_differences.append(dict(**case, index=i, requested=[c['dx'], c['dy']], observed=list(actual)))
        batch = _batch(case, frames, calls, a['cursor'], journal, times, draws)
        outside.subtract(e['kind'] for e in batch['events'])
        key = case['phase'], case['bound'], case['method']
        by_case[key].append(batch)
        rounds.append(dict(_summary(key, [batch]), round=case['round']))
    check(next(positions, None) is None and previous['seq'] <= records[-5]['seq'], 'unexpected position or frame')
    outside.subtract(warm_events)
    return dict(messages=len(journal), warm=dict(warm_events), outside=dict(outside), guards=len(points),
                pointer_differences=pointer_differences,
                groups=[_summary(k, batches) for k, batches in by_case.items()], rounds=rounds)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    print(json.dumps(replay(parser.parse_args().directory), indent=2))
