"""R4. Run with -I from the R3 wheel, an elevated host and an idle disconnected child."""

import argparse
import os
import sys
import time
import traceback
from contextlib import closing
from pathlib import Path
from time import perf_counter_ns as clock

from ok.child_session import protocol

if __package__:
    from . import child_session_relative_input as smoke
    from .child_session_relative_metrics import DRAIN_NS, INTERVAL_NS, MOVES, schedule
else:
    sys.path.append(str(Path(__file__).resolve().parent))
    import child_session_relative_input as smoke
    from child_session_relative_metrics import DRAIN_NS, INTERVAL_NS, MOVES, schedule

lab, log, require = smoke.lab, smoke.log, smoke.require


def read(stream, target, *, fresh=False):
    # A timeout is a recorded read attempt, never a reason to repeat input.
    start = clock()
    timeouts = []
    while True:
        packet = stream.wait_next(timeout=.25, min_capture_ns=start if fresh else None)
        now = clock()
        if packet is not None:
            return packet, dict(start_ns=start, end_ns=now, timeouts=timeouts, seq=packet.seq,
                                capture_ns=packet.capture_ns, publish_ns=packet.publish_ns,
                                receive_ns=packet.receive_ns, draw=smoke.draw(packet.image, target))
        timeouts.append(now)
        require(now - start < 3_000_000_000, 'no decision frame for three seconds')


def sample(task, stream, target, case, rows, *, warm=False):
    bound, method, phase = case['bound'], case['method'], case['phase']
    capture = phase == 'capture'
    interval = 0 if warm else INTERVAL_NS.get(phase, 0)
    count = 10 if warm else 20 if phase == 'single' else 100
    start = clock()
    for i in range(count):
        if interval and i:
            deadline = start + i * interval
            if phase == 'single':
                deadline = max(deadline, rows[-1]['call']['ack_ns'] + DRAIN_NS)
            delay = (deadline - clock()) / 1e9
            if delay > 0:
                time.sleep(delay)

        row = {}
        rows.append(row)
        inputs = task.executor.interaction
        if bound or capture:
            packet, row['frame'] = read(stream, target, fresh=capture and i == 0)
            if bound and method != 'baseline':
                inputs = stream.input_for(packet, max_age=.5)
        if method != 'baseline':
            dx, dy = MOVES[i % len(MOVES)]
            row['call'] = smoke.submit(task.executor.interaction.client, inputs, method, dx, dy, bound, False)

    if capture and not warm:
        # 101 packets delimit 100 intervals. Include the last input in the
        # measurement, without adding an unmatched read to just the baseline.
        _, tail = read(stream, target)
        rows.append(dict(frame=tail))


def group(folder, child, target, task, stream, case):
    client = task.executor.interaction.client

    def check():
        state = smoke.checkpoint(folder, child, target, client)
        require(state['registered'] and state['pointer'] == target['mouse']['pointer'],
                'Raw Input unavailable or pointer settings changed')
        return state

    log('begin', **case, before=check())
    warm, rows = [], []
    try:
        sample(task, stream, target, case, warm, warm=True)
        time.sleep(DRAIN_NS / 1e9)
        before = check()
        sample(task, stream, target, case, rows)
        time.sleep(DRAIN_NS / 1e9)
        after = check()
    except BaseException as exc:
        log('aborted', **case, error=type(exc).__name__, warm=warm, rows=rows, last_exchange=client.actions)
        raise
    log('group', **case, warm=warm, before=before, rows=rows, after=after)


def measure(folder, child, target, client, agent):
    ping = client.call('ping')
    require(agent['isolated'] and agent['version'] == smoke.NEW and agent['session'] == child
            and client.agent_info()['pid'] == agent['pid'] and ping['session'] == child and not ping['elevated']
            and client._hello['capabilities'] == ping['capabilities']
            and {protocol.STREAM_CAPABILITY, protocol.STREAM_INPUT_CAPABILITY, smoke.CAPABILITY}
            <= set(ping['capabilities']), 'unexpected installation, session or capabilities')
    log('agent', **agent, capabilities=ping['capabilities'])
    before = smoke.checkpoint(folder, child, target, client)
    x, y = before['cursor']
    if not (128 <= x < target['width'] - 128 and 128 <= y < target['height'] - 128):
        reply = client.call('move', x=target['width'] // 2, y=target['height'] // 2)
        require(reply == {'ok': True}, 'could not prepare the test pointer')
        log('setup', reply=reply, after=smoke.checkpoint(folder, child, target, client))

    task = smoke.task_for(client)
    with closing(task.executor.method):
        cases = list(schedule())
        for case in cases:
            if not case['bound'] and case['phase'] != 'capture':
                group(folder, child, target, task, None, case)
        with task.capture_stream() as stream:
            first, frame = read(stream, target)
            log('stream', spec=protocol.stream_request(first.spec), frame=frame)
            for case in cases:
                if case['bound'] or case['phase'] == 'capture':
                    group(folder, child, target, task, stream, case)
            log('status', **stream._client.status())
        smoke.released(first.spec)
        recovered = smoke.draw(stream.recover_frame(), target)
        require(recovered > frame['draw'], 'no draw progress after stopping stream')
        log('released', draw=recovered, generation=first.spec.generation.hex(),
            after=smoke.checkpoint(folder, child, target, client))


def run(folder):
    host = lab.installed()
    require(host['isolated'] and host['admin'] and host['version'] == smoke.NEW,
            'use -I with elevated R3 wheel')
    viewer = lab.Viewer(folder)
    child = viewer.child
    lab.check_child(child, 'Disconnected')
    log('host', child=child, **host)
    try:
        viewer.connect()
        lab.check_child(child, 'Active')
        with lab.target_window(folder, child, mouse=True) as original:
            target = lab.configure(folder, width=1920, height=1080, fps=60)
            log('target', **target)
            require(all(original[k] == target[k] for k in ('pid', 'hwnd')), 'test window replaced')
            project = folder / 'agent'
            with lab.agent_client(project, sys.executable, child, target, False) as (_, agent):
                with closing(smoke.ObservedClient(project)) as client:
                    measure(folder, child, target, client, agent)
            require(not Path(protocol.agent_file(str(project))).exists(), 'agent state file survived')
            log('agent_removed', pid=agent['pid'])
        log('target_removed', pid=target['pid'])
    finally:
        viewer.disconnect()
    lab.check_child(child, 'Disconnected')
    log('done', child=child, state=viewer.state())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', required=True, type=Path)
    directory = parser.parse_args().directory.resolve()
    directory.mkdir(parents=True)
    os.chdir(directory)
    try:
        run(directory)
    except BaseException:
        (directory / 'error.txt').write_text(traceback.format_exc(), encoding='utf-8')
        raise
