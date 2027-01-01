"""Agent-side input arbitration, separate from capture and control locks."""

import threading
from dataclasses import dataclass
from functools import partial

from ok.device.interaction_methods.keys import get_mouse_button

from . import protocol
from .agent_input import KEY_MAP, NotInFront
from .relative_mouse import SendInputFailed
from .stream import StreamError


def _arguments(action, req):
    """Keep the same argument order and defaults for both input paths."""
    if action in ('click', 'mouse_down'):
        args = req.get('x', -1), req.get('y', -1), req.get('key', 'left')
        return args + (req.get('down_time', .05),) if action == 'click' else args
    if action == 'mouse_up':
        return req.get('key', 'left'),
    if action == 'move':
        return req['x'], req['y']
    if action == 'move_relative':
        return req['dx'], req['dy']
    if action == protocol.RELATIVE_MOUSE_COMMAND:
        return protocol.parse_relative_mouse(req)
    if action == 'scroll':
        return req.get('x', -1), req.get('y', -1), req['amount']
    if action == 'swipe':
        return (req['from_x'], req['from_y'], req['to_x'], req['to_y'],
                req.get('duration', .5), req.get('settle_time', 0))
    if action == 'send_key':
        return req['key'], req.get('down_time', .02)
    if action == 'input_text':
        return req['text'],
    if action in ('key_down', 'key_up'):
        return req['key'],
    raise ValueError('unsupported input command')


def _button(action, key):
    """Map equivalent aliases and the two ways of pressing a side button."""
    if action == 'swipe':
        key = 'left'
    if action not in ('mouse_down', 'mouse_up', 'key_down', 'key_up', 'click', 'swipe', 'send_key'):
        return None
    if not isinstance(key, str):
        return None
    if side := get_mouse_button(key):
        return 'mouse', side
    if action in ('mouse_down', 'mouse_up', 'click', 'swipe'):
        return 'mouse', key if key in ('right', 'middle') else 'left'
    if len(key) == 1:
        # Single characters are passed verbatim to pynput, including case.
        return 'key', 'space' if key == ' ' else key
    name = KEY_MAP.get(key.lower(), key.lower())
    # The Windows controller maps these spellings to the same key.
    return 'key', {'shift': 'shift_l', 'cmd_l': 'cmd'}.get(name, name)


@dataclass
class _Hold:
    hwnd: int
    release: str
    key: str
    worker: object = None
    connection: object = None


class _Guard:
    def __init__(self, check, held):
        self.check = check
        self.submitted = False
        self.pending = None
        self._held = held

    def released(self, action, key):
        self.pending = None
        self._held.pop(_button(action, key), None)


class AgentInputs:
    def __init__(self, agent):
        self.agent = agent
        self._lock = threading.Lock()
        self._held = {}
        self._cleanup_lock = threading.Lock()
        self._pending_cleanup = 0

    def busy(self):
        """Never queue a retirement check behind a driver or a pending release."""
        if not self._lock.acquire(blocking=False):
            return True
        try:
            with self._cleanup_lock:
                return bool(self._held or self._pending_cleanup)
        finally:
            self._lock.release()

    def front(self, hwnd):
        with self._lock:
            return self.agent.input.bring_to_front(hwnd)

    def ordinary(self, hwnd, action, req):
        try:
            args = _arguments(action, req)
        except ValueError as exc:
            return {'error': str(exc)}
        if action == protocol.RELATIVE_MOUSE_COMMAND:
            import win32gui
            # Pin the original target before joining the input queue. A newly
            # discovered game window or even a same-process dialog is unsafe.
            device = self.agent.input
            pid = device._pid(hwnd)
            if not pid:
                return {'error': 'game window process not found'}
            if not self.agent.window.matches_cached_target(hwnd, pid):
                return {'error': 'game window process changed'}

            def check():
                if (self.agent.window.hwnd != hwnd or device._pid(hwnd) != pid
                        or win32gui.GetForegroundWindow() != hwnd):
                    raise NotInFront('relative mouse target changed or lost focus')

            with self._lock:
                return self._guarded(_Guard(check, self._held), hwnd, action, args)

        key = req.get('key', 'left')
        button = _button(action, key)
        if action in ('key_down', 'mouse_down') and button is None:
            return {'error': 'invalid key'}
        with self._lock:
            # Record the physical effect in the same order as driver calls.
            # Ordinary holds survive disconnect and never belong to a worker.
            device = self.agent.input
            device.pending = None
            try:
                getattr(device, action)(hwnd, *args)
            except Exception:
                if device.pending is None:
                    raise
                up, key = device.pending
                self._held[_button(up, key)] = _Hold(hwnd, up, key)
                return {'unknown': True, 'error': 'ordinary input press or release failed'}
            finally:
                device.pending = None
            if action in ('key_down', 'mouse_down'):
                up = 'key_up' if action == 'key_down' else 'mouse_up'
                self._held[button] = _Hold(hwnd, up, key)
            else:
                self._held.pop(button, None)
            return {'ok': True}

    def _guarded(self, guard, hwnd, action, args):
        """The caller owns the input lock and any stream hold bookkeeping."""
        device = self.agent.input
        native = action == protocol.RELATIVE_MOUSE_COMMAND
        try:
            device.guard = guard
            getattr(device, action)(hwnd, *args)
        except StreamError as exc:
            reason = str(exc) or 'stream input blocked'
        except NotInFront as exc:
            reason = (str(exc) or 'relative mouse input blocked') if native else 'stream input blocked'
        except Exception as exc:
            if native and isinstance(exc, SendInputFailed):
                # The guard ran, but SendInput explicitly inserted zero events.
                return {'error': str(exc)}
            if native and isinstance(exc, protocol.InputOutcomeUnknown):
                return {'unknown': True, 'error': str(exc) or 'input outcome unknown'}
            # The driver may have acted before raising. Never put arbitrary
            # driver exception text (possibly input data) on the wire.
            reason = 'relative mouse input failed' if native else 'stream input failed'
        else:
            return {'ok': True}
        finally:
            device.guard = None
        if guard.submitted:
            return {'unknown': True, 'error': reason}
        return {'error': reason}

    def bound(self, req, connection):
        action, params = req.get('action'), req.get('params')
        if (not isinstance(action, str) or action not in protocol.INPUT_COMMANDS
                or not isinstance(params, dict)):
            return {'error': 'invalid stream input'}
        try:
            decision = protocol.parse_decision(req.get('decision'))
            args = _arguments(action, params)
            key = params.get('key', 'left')
            if not isinstance(key, str):
                raise ValueError('invalid key')
            button = _button(action, key)
        except (ValueError, KeyError, TypeError):
            return {'error': 'invalid stream input or decision'}

        spec = decision[0]
        with self._lock:
            if action in protocol.RELEASE_COMMANDS:
                # Expiration, loss of focus and revocation must never veto an
                # up event. An old generation cannot release a later press.
                hold = self._held.get(button)
                if hold and hold.worker is not None and hold.worker.spec == spec:
                    if not self._release(button, hold):
                        return {'unknown': True, 'error': 'stream input release failed'}
                return {'ok': True}

            with self.agent._stream_lock:
                worker = self.agent._active_worker()
            if worker is None or worker.spec != spec:
                return {'error': 'stream stopped or replaced'}
            # Cleanup can still be queued on this lock or the driver may
            # have failed to release a modifier. Do not turn 'a' into Ctrl+A.
            for previous, hold in list(self._held.items()):
                if hold.worker is not None and hold.worker is not worker and not self._release(previous, hold):
                    return {'error': 'previous stream input release failed'}
            guard = _Guard(partial(worker.check_input, *decision), self._held)
            try:
                guard.check()
            except StreamError as exc:
                return {'error': str(exc) or 'stream input blocked'}
            reply = self._guarded(guard, spec.hwnd, action, args)
            if reply.get('ok'):
                if action in ('key_down', 'mouse_down'):
                    release = 'key_up' if action == 'key_down' else 'mouse_up'
                    self._held[button] = _Hold(spec.hwnd, release, key, worker, connection)
                else:
                    self._held.pop(button, None)
            elif reply.get('unknown'):
                if guard.pending:
                    up, key = guard.pending
                    self._held[_button(up, key)] = _Hold(spec.hwnd, up, key, worker, connection)
                self._cleanup(worker, None)
            return reply

    def _release(self, button, hold):
        try:
            getattr(self.agent.input, hold.release)(hold.hwnd, hold.key)
        except Exception as error:
            self.agent.log(f'input release failed: {type(error).__name__}')
            return False
        del self._held[button]
        return True

    def _cleanup(self, worker, connection):
        for button, hold in list(self._held.items()):
            if (worker is None or worker is hold.worker) and (
                    connection is None or connection is hold.connection):
                self._release(button, hold)

    def release(self, *, worker=None, connection=None):
        """Never wait for an input or a driver from WGC teardown or stop.

        If a press has passed its last check, it still owns _lock. Cleanup
        then waits off-thread and rechecks ownership after the press returns.
        """
        if self._lock.acquire(blocking=False):
            try:
                if not self._held or ((worker is not None or connection is not None)
                                      and all(h.worker is None for h in self._held.values())):
                    return
            finally:
                self._lock.release()

        def done():
            with self._cleanup_lock:
                self._pending_cleanup -= 1

        def cleanup():
            try:
                with self._lock:
                    self._cleanup(worker, connection)
            finally:
                done()

        thread = threading.Thread(target=cleanup, name='ChildSession input release', daemon=True)
        with self._cleanup_lock:
            self._pending_cleanup += 1
        try:
            thread.start()
        except BaseException:
            done()
            raise
        return thread
