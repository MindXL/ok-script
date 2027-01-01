"""R3 smoke test. Use -I with two installed wheels and an idle, disconnected child session."""

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import traceback
from contextlib import closing
from itertools import islice
from pathlib import Path
from time import perf_counter_ns as clock
from types import SimpleNamespace

from ok.child_session import protocol, win_api
from ok.child_session.client import AgentClient
from ok.child_session.stream_win32 import StreamPermissionError
from ok.device.capture_methods.child_session import ChildSessionCaptureMethod, ChildSessionWindow
from ok.device.interaction_methods.child_session import ChildSessionInteraction
from ok.task.TaskExecutor import TaskExecutor
from ok.task.task import BaseTask
from ok.util.handler import ExitEvent

if __package__:
    from . import child_session_lab as lab
    from .child_session_mouse import summarize
    from .child_session_stream import checked_decode, log, released
    from .child_session_target import WINDOW_CLASS
else:
    sys.path.append(str(Path(__file__).resolve().parent))
    import child_session_lab as lab
    from child_session_mouse import summarize
    from child_session_stream import checked_decode, log, released
    from child_session_target import WINDOW_CLASS

require = lab.require
SAMPLES = ((7, 0), (-7, 0), (0, 5), (0, -5), (7, -5), (-7, 5))
CAPABILITY = 'relative_mouse_v1'  # The old installation does not define this constant.
OLD = '3.0.37+r3.f3d50b7'  # Recorded wheel, source 6ffa215
NEW = '3.0.37+r3.a4bad30'  # Recorded wheel, source 0761e75


class ObservedClient(AgentClient):
    """The legacy ordinary interaction swallows AgentError. Require an actual acknowledgement."""

    def __init__(self, project):
        super().__init__(str(project))
        self.actions = []

    def _exchange(self, cmd, /, *context, **params):
        if cmd not in protocol.INPUT_COMMANDS and cmd != 'stream_input':
            return super()._exchange(cmd, *context, **params)
        action = dict(cmd=cmd, **params)
        self.actions.append(action)
        reply, payload = super()._exchange(cmd, *context, **params)
        action['reply'] = reply
        return reply, payload


def task_for(client):
    # Run the installed task context synchronously on this thread, without
    # starting a GUI, OCR, scheduler or other tasks.
    event = ExitEvent()
    window = ChildSessionWindow(client, event)
    capture = ChildSessionCaptureMethod(client, window, event)
    device = SimpleNamespace(capture_method=capture, interaction=ChildSessionInteraction(capture, window, client))
    executor = TaskExecutor(device, exit_event=event, config={}, global_config=SimpleNamespace(get_config=lambda _: {}))
    executor.thread = threading.current_thread()
    executor.paused = False
    task = executor.current_task = BaseTask(executor, SimpleNamespace(tr=str))
    task._enabled = task.running = True
    return task


def checkpoint(folder, child, target, client):
    # An echoed command guarantees a fresh sample and a flushed prefix. Bound
    # the target's QPC reading between two host readings before comparing times.
    start = clock()
    state = lab.configure(folder)
    end = clock()
    require(start <= state['sampled_ns'] <= end, 'host and window clocks disagree')
    lab.check_child(child, 'Active')
    info = client.call('window_info')
    require(info['session'] == child == win_api.process_session_id(target['pid'])
            and info['window_class'] == WINDOW_CLASS and info['foreground'] and state['foreground']
            and lab.target_pid(info) == state['pid'] == target['pid']
            and all(info[k] == state[k] == target[k] for k in ('hwnd', 'width', 'height'))
            and state['inputs'] == target['inputs'] == 0 and not state['stop']
            and not state['mouse']['focus_lost'] and state['mouse']['cursor'] is not None,
            'target changed or lost focus')
    return dict(start=start, sampled=state['sampled_ns'], end=end, **state['mouse'])


def draw(image, target):
    require(image is not None and image.shape == (target['height'], target['width'], 3), 'bad WGC frame')
    number, inputs = checked_decode(image)
    require(inputs == 0, 'unexpected keyboard input')
    return number


def submit(client, inputs, method, dx, dy, bound, unsupported):
    client.actions.clear()
    start = clock()
    try:
        if method == 'legacy':
            inputs.move_relative(dx, dy)
        else:
            inputs.move_relative_native(dx, dy, no_coalesce=method == 'no_coalesce')
    except protocol.AgentError as exc:
        if (unsupported and type(exc) is protocol.AgentError and str(exc) == f'agent does not support {CAPABILITY}'
                and not client.actions):
            log('unsupported', bound=bound, error=str(exc), sent=0)
            return None
        raise
    ack = clock()
    require(not unsupported and len(client.actions) == 1, 'unexpected input exchange count')
    action, = client.actions
    command = 'move_relative' if method == 'legacy' else 'move_relative_native'
    require(action['cmd'] == ('stream_input' if bound else command)
            and (not bound or action['action'] == command) and action.get('reply') == {'ok': True},
            f'unconfirmed input, stopping without retry: {action}')
    return dict(start_ns=start, ack_ns=ack, dx=dx, dy=dy, action=action)


def group(folder, task, child, target, method, *, stream=None, unsupported=False):
    client = task.executor.interaction.client
    bound = stream is not None
    before = checkpoint(folder, child, target, client)
    log('begin', method=method, bound=bound, before=before)
    calls = []
    for dx, dy in SAMPLES[:1] if unsupported else SAMPLES:
        inputs = task.executor.interaction
        decision = None
        if bound:
            packet = stream.wait_next(timeout=3)
            require(packet is not None, 'missing decision frame')
            decision = draw(packet.image, target)
            inputs = stream.input_for(packet, max_age=.5)
        sample = checkpoint(folder, child, target, client)
        call = submit(client, inputs, method, dx, dy, bound, unsupported)
        if unsupported:
            return  # The task retires this stream after the capability refusal.
        log('ack', method=method, bound=bound, sample=sample, draw=decision, **call)
        time.sleep(.075)
        after = checkpoint(folder, child, target, client)
        x, y = sample['cursor']
        calls.append(dict(**call, x=x, y=y, end_ns=after['sampled'], cursor_after=after['cursor']))

    first, last = before['count'], after['count']
    with (folder / 'mouse.jsonl').open(encoding='utf-8') as source:
        events = [json.loads(line) for line in islice(source, first, last)]
    require([e['seq'] for e in events] == list(range(first + 1, last + 1)), 'incomplete window journal')
    stats = summarize(calls, events)
    log('group', method=method, bound=bound, first=first, last=last, calls=calls, stats=stats)


def exercise(folder, project, child, target, agent, *, old_host=False):
    host = lab.installed()
    require(host['isolated'] and agent['isolated'] and host['version'] == (OLD if old_host else NEW)
            and host['session'] != child == agent['session']
            and hasattr(ChildSessionInteraction, 'move_relative_native') != old_host, 'wrong host installation')
    with closing(ObservedClient(project)) as client:
        ping = client.call('ping')
        capabilities = ping['capabilities']
        native = agent['version'] != OLD
        require(ping['session'] == child and client.agent_info()['pid'] == agent['pid']
                and client._hello['capabilities'] == capabilities
                and {protocol.STREAM_CAPABILITY, protocol.STREAM_INPUT_CAPABILITY} <= set(capabilities)
                and (CAPABILITY in capabilities) == native, 'wrong agent or capabilities')
        before = checkpoint(folder, child, target, client)
        first = draw(client.frame(), target)
        log('pair', host=host, agent=agent, capabilities=capabilities, draw=first, before=before)
        x, y = before['cursor']
        if not (128 <= x < target['width'] - 128 and 128 <= y < target['height'] - 128):
            # A newly connected session can park the pointer at a corner.
            # This separate absolute setup move is outside every sample.
            checkpoint(folder, child, target, client)
            reply = client.call('move', x=target['width'] // 2, y=target['height'] // 2)
            require(reply == {'ok': True}, 'could not prepare the test pointer')
            log('setup', reply=reply, after=checkpoint(folder, child, target, client))

        task = task_for(client)

        def groups(stream=None):
            group(folder, task, child, target, 'legacy', stream=stream)
            if not old_host:
                group(folder, task, child, target, 'move', stream=stream, unsupported=not native)
                if native:
                    group(folder, task, child, target, 'no_coalesce', stream=stream)

        with closing(task.executor.method):
            groups()
            second = draw(client.frame(), target)
            require(second > first, 'no on-demand draw progress')
            log('ordinary', draw=second)
            spec = None
            try:
                with task.capture_stream() as stream:
                    packet = stream.wait_next(timeout=3)
                    require(packet is not None, 'missing initial stream frame')
                    spec = packet.spec
                    log('stream', draw=draw(packet.image, target), seq=packet.seq, generation=spec.generation.hex())
                    groups(stream)
            except StreamPermissionError as exc:
                if spec is not None or host['admin']:
                    raise
                log('denied', reason=str(exc))
            if spec is not None:
                released(spec)
                log('released', generation=spec.generation.hex(), draw=draw(stream.recover_frame(), target))
            after = draw(client.frame(), target)
            require(after > second, 'on-demand did not resume')
            log('after', draw=after, sample=checkpoint(folder, child, target, client))


def run(folder, old_python):
    host = lab.installed()
    require(host['isolated'] and host['version'] == NEW
            and hasattr(ChildSessionInteraction, 'move_relative_native'), 'use -I with new wheel')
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
            for name, python in (('old', old_python), ('new', sys.executable)):
                project = folder / name
                with lab.agent_client(project, python, child, target, False) as (_, agent):
                    expected = OLD if name == 'old' else host['version']
                    require(agent['version'] == expected, 'wrong agent installation')
                    if name == 'new':
                        # Old host, new agent. Only one client runs at a time.
                        data = json.dumps(dict(child=child, target=target, agent=agent))
                        subprocess.run([old_python, '-I', __file__, '--directory', folder, '--legacy-host'],
                                       input=data.encode(), timeout=90, check=True)
                    exercise(folder, project, child, target, agent)
                require(not Path(protocol.agent_file(str(project))).exists(), 'agent state file survived')
                log('agent_removed', pid=agent['pid'])
        log('target_removed', pid=target['pid'])
    finally:
        viewer.disconnect()
        log('disconnected', child=child, state=viewer.state())
    lab.check_child(child, 'Disconnected')
    log('done')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', required=True, type=Path)
    roles = parser.add_mutually_exclusive_group(required=True)
    roles.add_argument('--old-python', type=Path)
    roles.add_argument('--legacy-host', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    folder = args.directory.resolve()
    if not args.legacy_host:
        old = args.old_python.resolve(strict=True)
        folder.mkdir(parents=True)
    os.chdir(folder)
    try:
        if args.legacy_host:
            exercise(folder, folder / 'new', old_host=True, **json.load(sys.stdin))
        else:
            run(folder, old)
    except BaseException:
        name = 'legacy-error.txt' if args.legacy_host else 'error.txt'
        (folder / name).write_text(traceback.format_exc(), encoding='utf-8')
        raise


if __name__ == '__main__':
    main()
