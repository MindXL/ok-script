"""Host-only checks for one caller-authorized Windows command."""

import threading
from collections.abc import Callable, Mapping

from ok.child_session.protocol import AgentError, RELATIVE_MOUSE_COMMAND, parse_relative_mouse


# Required and optional wire fields. Releases must remain available independently
# of a task's permission to initiate another action.
_FIELDS = {
    'click': ((), ('x', 'y', 'key', 'down_time')),
    'mouse_down': ((), ('x', 'y', 'key')),
    'move': (('x', 'y'), ()),
    'move_relative': (('dx', 'dy'), ()),
    'scroll': (('amount',), ('x', 'y')),
    'swipe': (('from_x', 'from_y', 'to_x', 'to_y'), ('duration', 'settle_time')),
    'key_down': (('key',), ()),
    'send_key': (('key',), ('down_time',)),
    'input_text': (('text',), ()),
    'launch': (('path',), ('args', 'cwd')),
}
_local = threading.local()


def check_not_authorizing() -> None:
    # Check before waiting for any client lock, including a different client's.
    if getattr(_local, 'authorizing', False):
        raise AgentError('nested child-session request from before_send')


def authorize(callback: Callable[[], object]) -> None:
    check_not_authorizing()
    _local.authorizing = True
    try:
        if callback() is not None:
            raise AgentError('before_send must return None to authorize the command')
    finally:
        del _local.authorizing


def snapshot(cmd: str, params: Mapping[str, object], *, bound=False) -> dict:
    """Copy only scalar protocol values, so queued work cannot change in place."""
    if (type(cmd) is not str or (cmd not in _FIELDS and cmd != RELATIVE_MOUSE_COMMAND)
            or (bound and cmd == 'launch')):
        raise AgentError('unsupported authorized command')
    if not isinstance(params, Mapping):
        raise AgentError('authorized command params must be a mapping')
    values = dict(params)
    if cmd == RELATIVE_MOUSE_COMMAND:
        values.setdefault('no_coalesce', False)
        if values.keys() != {'dx', 'dy', 'no_coalesce'}:
            raise AgentError('invalid native relative mouse fields')
        try:
            dx, dy, no_coalesce = parse_relative_mouse(values)
        except ValueError as exc:
            raise AgentError(str(exc)) from exc
        return dict(dx=dx, dy=dy, no_coalesce=no_coalesce)
    required, optional = _FIELDS[cmd]
    if (not all(k in values for k in required) or ('x' in values) != ('y' in values)
            or any(type(k) is not str or k not in required + optional for k in values)):
        raise AgentError(f'invalid fields for {cmd}')
    for name, value in values.items():
        if name in ('path', 'args', 'cwd', 'key', 'text'):
            valid = type(value) is str and '\0' not in value
            if name == 'key' and cmd in ('click', 'mouse_down'):
                # The driver falls back to a left click for unknown buttons.
                from ok.device.interaction_methods.keys import is_mouse_button
                valid = valid and (value in ('left', 'middle', 'right') or is_mouse_button(value))
            elif name in ('path', 'key'):
                valid = valid and bool(value)
        elif name in ('duration', 'settle_time', 'down_time'):
            valid = (type(value) is int or type(value) is float) and 0 <= value <= threading.TIMEOUT_MAX
        else:
            valid = type(value) is int and -(1 << 31) <= value < 1 << 31
        if not valid:
            raise AgentError(f'invalid {cmd} parameter: {name}')
    return values
