"""Opt-in Windows wheel acceptance run. See docs/maintainers/child-session-stream-s5.md."""

import argparse
import json
import os
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from pathlib import Path
from time import perf_counter_ns as clock

import psutil

from ok.child_session import protocol, win_api
from ok.child_session.client import AgentClient
from ok.child_session.stream import FrameStream, StreamBusy, StreamStopped
from ok.child_session.stream_win32 import StreamPermissionError

if __package__:
    from . import child_session_lab as lab
    from .child_session_metrics import Frames, percentiles
    from .child_session_target import decode
else:
    # The installed wheel is loaded with -I. Add just the benchmark helpers.
    sys.path.append(str(Path(__file__).resolve().parent))
    import child_session_lab as lab
    from child_session_metrics import Frames, percentiles
    from child_session_target import decode

require = lab.require


def log(event, **values):
    with open('events.jsonl', 'a', encoding='utf-8') as output:
        print(json.dumps(dict(event=event, at=time.strftime('%Y-%m-%d %H:%M:%S'), **values)), file=output)


def released(spec):
    # Exclusive creation fails if even one of the four named objects survived.
    def recreate():
        try:
            with FrameStream.create(spec):
                return True
        except StreamBusy:
            return False

    lab.wait_for(recreate, 'named objects were not released', 3)


def check_target(client, target):
    info = client.call('window_info')
    require(info['foreground'] and info['session'] == win_api.process_session_id(target['pid'])
            and lab.target_pid(info) == target['pid']
            and all(info[k] == target[k] for k in ('hwnd', 'width', 'height')),
            'test target changed or lost focus')


def checked_decode(image):
    try:
        return decode(image)
    except ValueError:
        import numpy as np
        np.save(f'bad-{clock()}.npy', image, allow_pickle=False)
        raise


def read(client, stream, target):
    if stream:
        packet = stream.wait_next(timeout=.25)
        if packet is None:
            return None
        image = packet.image
    else:
        packet = None
        image = client.frame()
        if image is None:
            return None
    now = clock()
    require(image.shape == (target['height'], target['width'], 3), 'unexpected frame dimensions')
    draws, inputs = checked_decode(image)
    return now, draws, inputs, packet


def baseline(client, stream, target):
    check_target(client, target)
    now, draw, inputs, packet = lab.wait_for(lambda: read(client, stream, target), 'no initial frame', 5)
    require(inputs == target['inputs'], 'unexpected initial F8 count')
    return Frames(now, draw, packet.seq if packet else None), packet


def debug_reader(project, stop):
    client = AgentClient(project)
    count = 0
    try:
        while not stop.is_set():
            start = clock()
            checked_decode(client.frame())
            count += 1
            stop.wait(max(0, .2 - (clock() - start) / 1e9))
    finally:
        client.close()
    return count


@contextmanager
def debug_capture(client, enabled):
    stop = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(debug_reader, client.project_dir, stop) if enabled else None
        try:
            yield future
        finally:
            stop.set()
            if future:
                future.result()


def send(client, stream, packet, target):
    check_target(client, target)
    start = clock()
    params = dict(key='f8', down_time=.01)
    if stream:
        client.stream_input(stream, packet, packet.capture_ns + 500_000_000,
                            'send_key', params, check_current=stream.check_running)
    else:
        client.call('send_key', **params)
    return start, clock()


def measure(folder, client, target, streaming, debug, count=60):
    mode = 'stream' if streaming else 'demand'
    case = dict(mode=mode, width=target['width'], height=target['height'], requested=target['fps'],
                debug=debug, admin=win_api.is_elevated(), agent_admin=client.call('ping')['elevated'])
    log('begin', **case)
    with client.start_stream() if streaming else nullcontext() as stream, debug_capture(client, debug) as reader:
        # Measure passive throughput separately. F8 forces an extra redraw.
        frames, packet = baseline(client, stream, target)
        before = lab.result(folder, 'target', folder / 'target.json')
        while clock() - frames.start_ns < 3_000_000_000:
            sample = read(client, stream, target)
            if sample is None:
                frames.timeouts += 1
                continue
            now, draw, inputs, packet = sample
            require(inputs == target['inputs'], 'unexpected input during passive read')
            frames.observe(now, draw, packet)
        passive = frames.summary(clock())
        after = lab.result(folder, 'target', folder / 'target.json')
        draw_hz = (after['draws'] - before['draws']) * 1e9 / (after['sampled_ns'] - before['sampled_ns'])
        require(frames.changes > 0, 'no visible progress during passive read')
        frames, packet = baseline(client, stream, target)
        times = []
        expected = target['inputs']
        for index in range(count):
            if reader and reader.done():
                reader.result()
            start, ack = send(client, stream, packet, target)
            expected += 1
            seen = None
            while seen is None or clock() - start < 100_000_000:
                sample = read(client, stream, target)
                if seen is None and (sample[0] if sample else clock()) - start > 2_000_000_000:
                    log('feedback_timeout', **case, sent=index + 1, ack=index + 1, seen=len(times))
                    raise TimeoutError('no visual response to F8, stopping without retry')
                if sample is None:
                    frames.timeouts += 1
                    continue
                now, draw, inputs, packet = sample
                frames.observe(now, draw, packet)
                require(inputs == expected or (seen is None and inputs == expected - 1),
                        'unexpected F8 counter, stopping without retry')
                if inputs == expected and seen is None:
                    seen = now
            times.append([start, ack, seen, expected])
        active = frames.summary(clock())
        check_target(client, target)
        status = lab.result(folder, 'target', folder / 'target.json')
        require(status['inputs'] == expected, 'window counter mismatch')
    if stream:
        released(stream.spec)
        require(decode(client.frame())[1] == expected, 'on-demand capture did not resume')
    log('case', **case, passive=passive, draw_hz=round(draw_hz, 3), active=active,
        debug_reads=reader.result() if reader else 0, sent=count, ack=len(times), seen=len(times),
        window=status['inputs'] - target['inputs'], feedback_timeouts=0,
        ack_ms=percentiles([(ack - start) / 1e6 for start, ack, _, _ in times]),
        feedback_ms=percentiles([(seen - start) / 1e6 for start, _, seen, _ in times]), samples=times)


def compatibility(folder, viewer, target, old_python):
    with lab.agent_client(folder / 'old', old_python, viewer.child, target, False) as (client, build):
        require(build['version'] == '3.0.37', 'expected official 3.0.37')
        # 3.0.37 predates the PID field. This pairing is read-only.
        info = client.call('window_info')
        require(info['foreground'] and info['session'] == viewer.child and info['hwnd'] == target['hwnd'],
                'wrong legacy window')
        before = decode(client.frame())
        try:
            with client.start_stream():
                raise RuntimeError('legacy agent unexpectedly supports streaming')
        except protocol.AgentError as exc:
            require('does not support' in str(exc), 'unexpected legacy agent rejection')
        log('old_agent', build=build, before=before, after=decode(client.frame()), unsupported=True)


def pairing(client, target, elevated):
    check_target(client, target)
    before = decode(client.frame())
    denial = None
    try:
        with client.start_stream() as stream:
            baseline(client, stream, target)
        released(stream.spec)
    except StreamPermissionError as exc:
        denial = str(exc)
    except StreamStopped as exc:
        if 'StreamPermissionError' not in str(exc):
            raise
        denial = str(exc)
    log('pair', admin=win_api.is_elevated(), agent_admin=elevated, before=before,
        denied=denial, after=decode(client.frame()))
    return denial is None


def matrix(folder, client, can_stream):
    for width, height in ((1280, 720), (1920, 1080)):
        for fps in (30, 60):
            for debug in (False, True):
                order = (True, False) if debug ^ (fps == 60) else (False, True)
                for streaming in order:
                    if streaming and not can_stream:
                        continue
                    target = lab.configure(folder, width=width, height=height, fps=fps, dynamic=True)
                    measure(folder, client, target, streaming, debug)


def resources(processes):
    data = {}
    for name, process in processes.items():
        with process.oneshot():
            cpu = process.cpu_times()
            mem = process.memory_info()
            data[name] = dict(cpu_s=cpu.user + cpu.system, handles=process.num_handles(), threads=process.num_threads(),
                              working_mib=round(mem.rss / 2**20, 3), private_mib=round(mem.private / 2**20, 3))
    return data


def long_run(client, target, processes, *, minutes=60):
    with client.start_stream() as stream:
        frames, _ = baseline(client, stream, target)
        start = frames.start_ns
        end = start + minutes * 60_000_000_000
        sample_at = start
        block = 1
        log('start_long', start_ns=start, minutes=minutes, target=target)
        while True:
            now = clock()
            if now >= sample_at or now >= end:
                log('resource', elapsed=(now - start) / 1e9, processes=resources(processes),
                    seq=frames.seq, draw=frames.draw)
                sample_at += 5_000_000_000
            if now >= start + block * 300_000_000_000 or now >= end:
                log('block', number=block, elapsed=(now - start) / 1e9, **frames.summary(now))
                if now >= end:
                    break
                # Bound memory and preserve the real gap across a block boundary.
                boundary = frames.last_change_ns
                frames = Frames(now, frames.draw, frames.seq)
                frames.last_change_ns = boundary
                block += 1
            sample = read(client, stream, target)
            if sample is None:
                frames.timeouts += 1
                continue
            now, draw, inputs, packet = sample
            require(inputs == target['inputs'], 'input counter changed during long run')
            frames.observe(now, draw, packet)
        log('end_long', elapsed=(clock() - start) / 1e9, status=stream.status())
    released(stream.spec)


def expect_revoked(stream):
    def stopped():
        try:
            stream.check_running()
        except StreamStopped:
            return True
        return False

    lab.wait_for(stopped, 'old stream still live', 6)
    try:
        stream.wait_next(timeout=0)
    except StreamStopped:
        return
    raise RuntimeError('revoked stream allowed a read')


def resize_and_freeze(folder, client):
    target = lab.configure(folder, width=1280, height=720, fps=30)
    with client.start_stream() as stream:
        baseline(client, stream, target)
        larger = lab.configure(folder, width=1920, height=1080, fps=60)
        expect_revoked(stream)
    released(stream.spec)
    with client.start_stream() as resized:
        require(resized.spec.generation != stream.spec.generation, 'resize reused a generation')
        baseline(client, resized, larger)
        frozen = lab.configure(folder, dynamic=False)
        end = clock() + 800_000_000
        repeated = 0
        while clock() < end:
            sample = read(client, resized, frozen)
            if sample:
                require(sample[1] <= frozen['draws'] and sample[2] == frozen['inputs'], 'invalid frozen frame')
                repeated += int(sample[1] == frozen['draws'])
        require(lab.result(folder, 'target', folder / 'target.json')['draws'] == frozen['draws'],
                'frozen window still drawing')
        active = lab.configure(folder, dynamic=True)
        lab.wait_for(lambda: (s := read(client, resized, active)) and s[1] > frozen['draws'],
                     'dynamic capture did not resume', 3)
        log('resize', revoked=True, static_samples=repeated, resumed=True)
    released(resized.spec)
    return active


def reconnect(viewer, client, target):
    service = win_api.termservice_pid()
    with client.start_stream() as stream:
        before, _ = baseline(client, stream, target)
        viewer.interrupt()
        expect_revoked(stream)
        require(win_api.process_session_id(target['pid']) == viewer.child, 'target exited on disconnect')
        log('disconnected', target_pid=target['pid'], state=viewer.state(), revoked=True)
    released(stream.spec)
    # Observe an ordinary disconnect before explicitly reconnecting. Do not
    # kill TermService to induce the GUI's service-restart recovery branch.
    time.sleep(15)
    auto = viewer.state() == 'Active'
    log('automatic', active=auto, service_restart=win_api.is_termservice_restart(service, win_api.termservice_pid()))
    if not auto:
        viewer.disconnect()
        viewer.connect()
    check_target(client, target)
    with client.start_stream() as fresh:
        require(fresh.spec.generation != stream.spec.generation, 'reconnected to old generation')
        frames, _ = baseline(client, fresh, target)
        require(frames.draw > before.draw, 'no fresh draw after reconnect')
        log('reconnected', explicit=not auto, pid=fresh.spec.pid, hwnd=fresh.spec.hwnd,
            before=before.draw, after=frames.draw)
    released(fresh.spec)


def cycles(client, target, processes, first=1, count=30):
    for number in range(first, first + count):
        start = clock()
        with client.start_stream() as stream:
            baseline(client, stream, target)
        released(stream.spec)
        log('cycle', number=number, ms=(clock() - start) / 1e6, processes=resources(processes))


def idle_sample(processes, event, **fields):
    if __package__:
        from .child_session_handles import census
    else:
        from child_session_handles import census
    log(event, **fields, processes=resources(processes), agent_types=census(processes['agent'].pid))


def endurance(folder, viewer, client, agent, *, cycles_only=False):
    target = (lab.configure(folder, width=1920, height=1080, fps=60) if cycles_only
              else resize_and_freeze(folder, client))
    processes = dict(host=psutil.Process(), agent=psutil.Process(agent['pid']), target=psutil.Process(target['pid']))
    if cycles_only:
        # Compare like-for-like idle states. WGC and the socket server can
        # still be releasing driver resources when the last mapping closes.
        first = 1
        for batch, count in enumerate((5, 30, 30, 30, 30, 30)):
            cycles(client, target, processes, first, count)
            first += count
            start = clock()
            delays = (0, 1, 5, 15, 30)
            if batch == 5:
                delays += tuple(range(35, 181, 5))
            for delay in delays:
                time.sleep(max(0, delay - (clock() - start) / 1e9))
                idle_sample(processes, 'idle', batch=batch, seconds=(clock() - start) / 1e9)
            check_target(client, target)
        # Each fresh connection exercises the server's per-client thread
        # and socket teardown without opening a capture or a frame mapping.
        for _ in range(30):
            probe = AgentClient(client.project_dir)
            try:
                check_target(probe, target)
            finally:
                probe.close()
        idle_sample(processes, 'connections', count=30, delay=0)
        time.sleep(5)
        idle_sample(processes, 'connections', count=30, delay=5)
        require(decode(client.frame())[1] == target['inputs'], 'on-demand failed after cycles')
        log('cycles_complete', count=first - 1)
        return
    long_run(client, target, processes)
    cycles(client, target, processes)
    require(decode(client.frame())[1] == target['inputs'], 'on-demand failed after cycles')
    reconnect(viewer, client, target)


def run(folder, mode, old_python):
    build = lab.installed()
    viewer = lab.Viewer(folder)
    log('host', **build, child=viewer.child, mode=mode)
    try:
        viewer.connect()
        with lab.target_window(folder, viewer.child) as target:
            log('target', **target)
            compare = mode in ('matrix', 'all')
            if compare:
                compatibility(folder, viewer, target, old_python)
            levels = [False, True] if build['admin'] else [False]
            if mode == 'item':
                levels = []
                target = lab.configure(folder, width=1920, height=1080, fps=60)
                with lab.scheduled(folder, sys.executable, viewer.child, False, lab.HERE / 'child_session_probe.py',
                                   folder, viewer.child, target['pid'], target['hwnd']):
                    probe = lab.result(folder, 'item', folder / 'item.json', 480)
                    require(probe['session'] == viewer.child and probe['version'] == build['version'],
                            'wrong probe session or build')
                    log('item', **probe)
            elif not compare:
                levels = [True]
            for elevated in levels:
                project = folder / ('high' if elevated else 'medium')
                with lab.agent_client(project, sys.executable, viewer.child, target, elevated) as (client, agent):
                    require(agent['version'] == build['version'], 'wrong agent build')
                    log('agent', **agent)
                    target = lab.configure(folder, width=1280, height=720, fps=30)
                    if compare:
                        old = lab.host_probe(project, old_python, 'legacy')
                        require(old['version'] == '3.0.37', 'wrong legacy client build')
                        log('old_client', agent_admin=elevated, **old)
                        if build['admin']:
                            log('normal_host', agent_admin=elevated,
                                **lab.host_probe(project, sys.executable, 'normal'))
                            target = lab.configure(folder, width=1280, height=720, fps=30)
                    can_stream = pairing(client, target, elevated)
                    if compare:
                        matrix(folder, client, can_stream)
                    if elevated and mode != 'matrix':
                        require(can_stream, 'unable to open a stream with both endpoints elevated')
                        endurance(folder, viewer, client, agent, cycles_only=mode == 'cycles')
    finally:
        viewer.disconnect()
    log('done', state=viewer.state())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', required=True, type=Path)
    parser.add_argument('--mode', choices=['matrix', 'endurance', 'cycles', 'item', 'all'], required=True)
    parser.add_argument('--old-python', type=Path)
    args = parser.parse_args()
    if args.mode not in ('matrix', 'item') and not win_api.is_elevated():
        parser.error('full acceptance needs an elevated host')
    if args.mode in ('matrix', 'all') and not (args.old_python and args.old_python.is_file()):
        parser.error('supply --old-python for the 3.0.37 checks')
    folder = args.directory.resolve()
    folder.mkdir(parents=True)
    old_python = args.old_python.resolve() if args.old_python else None
    os.chdir(folder)
    try:
        run(folder, args.mode, old_python)
    except BaseException:
        (folder / 'error.txt').write_text(traceback.format_exc(), encoding='utf-8')
        raise


if __name__ == '__main__':
    main()
