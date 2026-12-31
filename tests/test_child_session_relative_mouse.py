"""Shared native relative mouse cases for the host and Agent."""

import pytest

from ok.child_session import protocol


VALID_MOVES = [
    (0, 0, False),
    (7, 0, False), (-7, 0, True), (0, 11, True), (0, -11, False),
    (7, 11, False), (7, -11, True), (-7, 11, True), (-7, -11, False),
    (-2147483648, 2147483647, False), (2147483647, -2147483648, True),
]
INVALID_MOVES = [
    (value, 0, False) for value in (-2147483649, 2147483648, 1.0, True, False, '1', None)
] + [
    (0, value, True) for value in (-2147483649, 2147483648, -0.5, False, True, '0', None)
] + [
    (1, -1, value) for value in (0, 1, 0.0, 'false', None)
]


@pytest.mark.parametrize('dx, dy, no_coalesce', VALID_MOVES)
def test_relative_mouse_parameters(dx, dy, no_coalesce):
    params = dict(dx=dx, dy=dy, no_coalesce=no_coalesce)
    protocol.validate_relative_mouse(**params)
    assert protocol.parse_relative_mouse(params) == (dx, dy, no_coalesce)
    assert protocol.parse_relative_mouse(dict(cmd='move_relative_native', **params)) == (dx, dy, no_coalesce)


@pytest.mark.parametrize('dx, dy, no_coalesce', INVALID_MOVES)
def test_relative_mouse_rejects_coercion(dx, dy, no_coalesce):
    params = dict(dx=dx, dy=dy, no_coalesce=no_coalesce)
    with pytest.raises(ValueError):
        protocol.validate_relative_mouse(**params)
    with pytest.raises(ValueError):
        protocol.parse_relative_mouse(params)


@pytest.mark.parametrize('params', [
    None, [], {}, dict(dx=0, dy=0), dict(dx=0, no_coalesce=False), dict(dy=0, no_coalesce=False),
])
def test_relative_mouse_requires_complete_wire_parameters(params):
    with pytest.raises(ValueError):
        protocol.parse_relative_mouse(params)
