"""Replay an R3 observation directory without loading Windows or ok-script."""

import argparse
import json
from bisect import bisect_right
from itertools import pairwise
from pathlib import Path


def _integers(record, *names):
    if any(type(record.get(name)) is not int for name in names):
        raise ValueError(f'expected integer fields {names}')


def _groups(calls):
    """Keep overlapping observation windows together, even for serial sends."""
    groups = []
    latest = -1
    for call in calls:
        _integers(call, 'start_ns', 'ack_ns', 'end_ns', 'x', 'y', 'dx', 'dy')
        start, end = call['start_ns'], call['end_ns']
        if not 0 <= start <= call['ack_ns'] <= end:
            raise ValueError('invalid call times')
        if groups and start < groups[-1][-1]['start_ns']:
            raise ValueError('calls out of order')
        if start > latest:
            groups.append([call])
            latest = end
        else:
            groups[-1].append(call)
            latest = max(latest, end)
    return groups


def _direction(delta):
    return [(v > 0) - (v < 0) for v in delta]


def _channel(kind, groups, events, intact):
    starts = [group[0]['start_ns'] for group in groups]
    ends = [max(c['end_ns'] for c in group) for group in groups]
    buckets = [[] for _ in groups]
    outside = absolute = 0
    for event in events:
        index = bisect_right(starts, event['ns']) - 1
        if index < 0 or event['ns'] > ends[index]:
            outside += 1
        else:
            buckets[index].append(event)

    matched = missing = ambiguous = mismatched = possible_merges = 0
    latency_ns = []
    total = [0, 0]
    for group, bucket in zip(groups, buckets):
        first = group[0]
        if kind == 'raw':
            observations = [e for e in bucket if e['relative']]
            absolute += len(bucket) - len(observations)
        else:
            observations = bucket
        if not observations:
            missing += len(group)
            continue
        if kind == 'raw':
            delta = [sum(e[axis] for e in observations) for axis in ('x', 'y')]
        else:
            delta = [observations[-1][axis] - first[axis] for axis in ('x', 'y')]
        total = [a + b for a, b in zip(total, delta)]
        expected = [sum(c[axis] for c in group) for axis in ('dx', 'dy')]
        if not intact or len(group) > 1 or len(bucket) > 1 or not any(expected):
            ambiguous += len(group)
            if (intact and len(group) > len(bucket) == len(observations)
                    and observations[-1]['ns'] >= group[-1]['start_ns'] and any(expected) and delta == expected):
                possible_merges += 1
        elif delta == expected or (kind == 'move' and _direction(delta) == _direction(expected)):
            matched += 1
            latency_ns.append(observations[0]['ns'] - first['start_ns'])
        else:
            mismatched += 1
    return dict(count=len(events), outside=outside, absolute=absolute, matched=matched, missing=missing,
                ambiguous=ambiguous, mismatched=mismatched, possible_merges=possible_merges,
                delta=total if intact else None, latency_ns=latency_ns)


def summarize(calls, events):
    """Compare serial calls and a contiguous slice of the target's mouse.jsonl.

    Times are perf_counter_ns on both sides. A reception can precede its ack.
    Windows span [start_ns, end_ns] and x,y are client coordinates before the
    call. Only an isolated, unique relative vector or same-direction pointer
    displacement contributes latency. An absolute packet is counted separately.
    Missing means no usable observation. Possible merges count ambiguous groups
    whose aggregate agrees with fewer messages, without inferring causality.
    """
    groups = _groups(calls)
    channels = {'raw': [], 'move': []}
    for event in events:
        _integers(event, 'seq', 'ns', 'x', 'y')
        if event['seq'] < 1 or event['ns'] < 0 or event.get('kind') not in channels:
            raise ValueError('invalid mouse event')
        if event['kind'] == 'raw':
            _integers(event, 'flags')
            relative = not (event['flags'] & 1)
            if not 0 <= event['flags'] <= 0xffff or event.get('relative') is not relative:
                raise ValueError('inconsistent raw mouse flags')
        channels[event['kind']].append(event)

    seq = {e['seq'] for e in events}
    gaps = max(seq) - min(seq) + 1 - len(seq) if seq else 0
    duplicates = len(events) - len(seq)
    order = sum(b['seq'] < a['seq'] for a, b in pairwise(events))
    regressions = sum(b['ns'] < a['ns'] for a, b in pairwise(events))
    intact = not (gaps or duplicates or order or regressions)
    return dict(calls=len(calls), events=len(events), seq_gaps=gaps, duplicates=duplicates,
                out_of_order=order, clock_regressions=regressions,
                **{kind: _channel(kind, groups, items, intact) for kind, items in channels.items()})


def replay(directory):
    """Recompute completed groups from the raw journal, including background message counts."""
    with (directory / 'mouse.jsonl').open(encoding='utf-8') as source:
        events = [json.loads(line) for line in source]
    state = json.loads((directory / 'target.json').read_text(encoding='utf-8'))
    if not state['stop'] or state['mouse']['count'] != len(events):
        raise ValueError('incomplete window journal')
    if any(e['seq'] != i for i, e in enumerate(events, 1)) or any(a['ns'] > b['ns'] for a, b in pairwise(events)):
        raise ValueError('invalid event order')
    groups = []
    previous = observed = 0
    with (directory / 'events.jsonl').open(encoding='utf-8') as source:
        records = [json.loads(line) for line in source]
    if not records or records[-1]['event'] != 'done':
        raise ValueError('unfinished run')
    for record in records:
        if record['event'] != 'group':
            continue
        first, last = record['first'], record['last']
        if not previous <= first <= last <= len(events):
            raise ValueError('invalid observation range')
        stats = summarize(record['calls'], events[first:last])
        if stats != record['stats']:
            raise ValueError('replayed statistics differ from live summary')
        groups.append(dict(method=record['method'], bound=record['bound'], **stats))
        observed += last - first - stats['raw']['outside'] - stats['move']['outside']
        previous = last
    return dict(groups=groups, messages=len(events), outside=len(events) - observed)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    print(json.dumps(replay(parser.parse_args().directory), indent=2))
