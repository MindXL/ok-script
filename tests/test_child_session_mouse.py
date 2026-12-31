"""Offline mouse target and replay tests. No registration, desktop or input."""

import ctypes
import io
import json
import struct
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from benchmarks import child_session_target as target
from benchmarks.child_session_mouse import replay, summarize


@pytest.fixture
def window(monkeypatch):
    monkeypatch.setattr(ctypes, 'set_last_error', Mock(), raising=False)
    monkeypatch.setattr(ctypes, 'get_last_error', lambda: 87, raising=False)
    monkeypatch.setattr(ctypes, 'WinError', lambda n: OSError(n, 'mock error'), raising=False)
    w = target._Window.__new__(target._Window)
    w.hwnd = 123
    w.con = SimpleNamespace(WM_DESTROY=2, WM_PAINT=15, WM_KEYDOWN=256, VK_F8=119, WM_KILLFOCUS=8, WM_MOUSEMOVE=512)
    w.gui = Mock()
    w.gui.GetForegroundWindow.return_value = w.hwnd
    w.gui.GetCursorPos.return_value = (102, 211)
    w.gui.ScreenToClient.return_value = (100, 200)
    w.user = Mock()
    w.user.RegisterRawInputDevices.return_value = 1
    w.inputs = 0
    w.repaint = False
    w.surface = None
    return w


def _reader(flags=8, x=-7, y=5, kind=0, size=None, copied=None):
    def read(handle, command, data, length, header):
        assert handle == 77 and command == 0x10000003
        assert header == struct.calcsize('@IIPP')
        assert length._obj.value == header + 24
        packet = struct.pack('@IIPP', kind, size or header + 24, 123, 0)
        packet += struct.pack('<H2xIIiiI', flags, 0x10002, 34, x, y, 99)
        ctypes.memmove(data, packet, len(packet))
        return len(packet) if copied is None else copied

    return read


def test_journal_flushes_at_each_command_with_original_draw_markers(window, monkeypatch, tmp_path):
    ticks = iter([10, 22, 33, 40])
    monkeypatch.setattr(target, 'time', Mock(wraps=target.time, perf_counter_ns=lambda: next(ticks),
                                            perf_counter=Mock(side_effect=[0, 0, .06])))
    output = tmp_path / 'mouse.jsonl'
    window.user.GetRawInputData.side_effect = _reader()
    window.resize = Mock()
    window.wait = Mock()
    window.present = Mock(return_value=True)

    def steps():
        yield True
        status = json.loads((tmp_path / 'target.json').read_text())
        assert status['mouse'] == dict(count=0, registered=True, error=0, focus_lost=0, cursor=[100, 200])
        assert status['sampled_ns'] == 10 and status['draws'] == 1
        window._message(window.hwnd, 255, 0, 77)
        window._message(window.hwnd, 512, 0, (-21 << 16) | 0xfffb)
        (tmp_path / 'command.json').write_text('{"id": 1, "stop": true}')
        yield True

    window.pump = Mock(side_effect=steps())
    with output.open('x', encoding='utf-8') as stream:
        target._run(tmp_path, window, stream)
        status = json.loads((tmp_path / 'target.json').read_text())
        assert status['id'] == 1 and status['mouse']['count'] == 2 and status['sampled_ns'] == 40
        assert [json.loads(line) for line in output.read_text().splitlines()] == [
            dict(seq=1, ns=22, kind='raw', x=-7, y=5, flags=8, relative=True),
            dict(seq=2, ns=33, kind='move', x=-5, y=-21)]
    pixels = window.present.call_args.args[0]
    assert target.decode(pixels.view('uint8').reshape(720, 1280, 4)) == (1, 0)
    window.gui.ScreenToClient.assert_called_with(123, (102, 211))
    window.close()
    register, remove = window.user.RegisterRawInputDevices.call_args_list
    for call, flags, hwnd in ((register, 0, 123), (remove, 1, 0)):
        data, count, size = call.args
        assert count == 1 and size == struct.calcsize('@HHIP')
        assert bytes(data._obj) == struct.pack('@HHIP', 1, 2, flags, hwnd)


def test_failure_to_register_preserves_error_and_legacy_observations(window):
    window.user.RegisterRawInputDevices.return_value = 0
    window.mouse = target._MouseLog(window, io.StringIO())
    window._message(123, 512, 0, 1)
    assert window.mouse.status(window) == dict(count=1, registered=False, error=87, focus_lost=0, cursor=(100, 200))
    window.close()
    window.user.RegisterRawInputDevices.assert_called_once()


def test_unregister_error_does_not_prevent_window_cleanup(window):
    window.mouse = target._MouseLog(window, io.StringIO())
    window.user.RegisterRawInputDevices.return_value = 0
    window.surface = Mock()
    with pytest.raises(OSError):
        window.close()
    window.surface.close.assert_called_once()
    window.gui.DestroyWindow.assert_called_once_with(123)


def test_foreground_only_and_focus_loss_persists(window):
    window.mouse = target._MouseLog(window, io.StringIO())
    window._message(123, 255, 1, 77)  # RIM_INPUTSINK
    window._message(123, 8, 0, 0)
    window.gui.GetForegroundWindow.return_value = 999
    window._message(123, 255, 0, 77)
    window._message(123, 512, 0, 88)
    assert window.mouse.status(window)['cursor'] is None
    window.gui.GetCursorPos.assert_not_called()
    window.gui.GetForegroundWindow.return_value = 123
    assert window.mouse.status(window)['focus_lost'] == 1
    assert window.mouse.count == 0
    window.gui.SetForegroundWindow.assert_not_called()
    window.user.GetRawInputData.assert_not_called()


@pytest.mark.parametrize('flags,relative', [(0, True), (8, True), (1, False), (3, False)])
def test_raw_mouse_layout_and_signed_long(window, flags, relative):
    window.user.GetRawInputData.side_effect = _reader(flags, -(1 << 31), (1 << 31) - 1)
    window.mouse = target._MouseLog(window, io.StringIO())
    window._message(123, 255, 0, 77)
    window.gui.DefWindowProc.assert_called_once_with(123, 255, 0, 77)
    event = json.loads(window.mouse.output.getvalue())
    assert (event['x'], event['y'], event['flags'], event['relative']) == (-(1 << 31), (1 << 31) - 1, flags, relative)


@pytest.mark.parametrize('params', [dict(kind=1), dict(size=4), dict(copied=5), dict(copied=0xffffffff)])
def test_parse_error_survives_window_callback_and_default_cleanup(window, params):
    window.user.GetRawInputData.side_effect = _reader(**params)
    window.mouse = target._MouseLog(window, io.StringIO())
    window._message(123, 255, 0, 77)
    window.gui.DefWindowProc.assert_called_once_with(123, 255, 0, 77)
    with pytest.raises(OSError if params.get('copied') == 0xffffffff else ValueError):
        window.mouse.status(window)
    assert window.mouse.count == 0


def _call(start=10, dx=7, dy=0, end=20):
    return dict(start_ns=start, ack_ns=start + 4, end_ns=end, dx=dx, dy=dy, x=100, y=200)


def _raw(seq, ns, x=7, y=0, flags=0):
    return dict(kind='raw', seq=seq, ns=ns, x=x, y=y, flags=flags, relative=not (flags & 1))


def _move(seq, ns, x=107, y=200):
    return dict(kind='move', seq=seq, ns=ns, x=x, y=y)


@pytest.mark.parametrize('dx,dy', [(7, 0), (-7, 0), (0, 5), (0, -5), (7, -5), (-7, 5)])
def test_replay_accepts_before_ack_and_pointer_scaling(dx, dy):
    calls = [_call(dx=dx, dy=dy)]
    events = [_move(7, 9), _raw(8, 11, dx, dy), _move(9, 19, 100 + dx * 2, 200 + dy * 2), _raw(10, 21)]
    result = summarize(calls, events)
    assert result['calls'] == 1 and result['events'] == 4
    for kind, scale, time in [('raw', 1, 1), ('move', 2, 9)]:
        assert result[kind] == dict(count=2, outside=1, absolute=0, matched=1, missing=0, ambiguous=0,
                                    mismatched=0, possible_merges=0, delta=[dx * scale, dy * scale], latency_ns=[time])
    assert json.loads(json.dumps(result)) == result


def test_overlapping_calls_are_aggregate_only_even_when_totals_match():
    calls = [_call(), _call(17, 0, -5, 30)]
    result = summarize(calls, [_raw(1, 12), _raw(2, 22, 0, -5), _move(3, 23, 107, 195)])
    assert result['move']['possible_merges'] == 1
    assert result['raw']['possible_merges'] == 0
    for kind in ('raw', 'move'):
        assert result[kind]['delta'] == [7, -5]
        assert result[kind]['ambiguous'] == 2 and not result[kind]['latency_ns']
    early = summarize(calls, [_move(1, 16, 107, 195)])
    assert early['move']['possible_merges'] == 0


def test_missing_absolute_mismatched_and_extra_are_independent():
    calls = [_call(), _call(30, 0, -5, 40), _call(50, -7, 0, 60)]
    events = [_raw(1, 10, flags=1), _move(2, 15, 93), _move(3, 34, 100, 195), _move(4, 36, 100, 195), _raw(5, 60)]
    result = summarize(calls, events)
    raw, move = result['raw'], result['move']
    assert raw['absolute'] == 1 and raw['delta'] == [7, 0] and raw['missing'] == 2
    assert move['ambiguous'] == 1 and move['missing'] == 1
    assert raw['mismatched'] == move['mismatched'] == 1
    assert not raw['latency_ns'] and not move['latency_ns']
    assert summarize([], events)['raw']['outside'] == 2
    assert summarize(calls, [])['raw']['missing'] == 3


@pytest.mark.parametrize('seq,ns,key', [
    (4, 18, 'seq_gaps'), (2, 18, 'duplicates'), (1, 18, 'out_of_order'), (3, 11, 'clock_regressions')])
def test_journal_corruption_disallows_latency(seq, ns, key):
    result = summarize([_call()], [_raw(2, 12), _move(seq, ns)])
    assert result[key] == 1
    for kind in ('raw', 'move'):
        assert result[kind]['ambiguous'] == 1 and not result[kind]['latency_ns']
        assert result[kind]['delta'] is None


@pytest.mark.parametrize('calls,events', [
    ([_call() | dict(ack_ns=9)], []), ([_call(end=13)], []), ([_call(), _call(9)], []),
    ([_call(dx=True)], []), ([], [_raw(1, 10) | dict(relative=False)]),
    ([], [_move(1, 10) | dict(kind='other')]), ([], [_raw(0, 1)]), ([], [_move(1, -1)])])
def test_invalid_samples_fail_replay(calls, events):
    with pytest.raises(ValueError):
        summarize(calls, events)


@pytest.mark.parametrize('fault', [None, 'unfinished', 'truncated', 'order', 'range', 'stats'])
def test_replay_separates_background_and_checks_saved_results(tmp_path, fault):
    calls = [_call()]
    events = [_move(1, 6), _move(2, 9), _raw(3, 11), _move(4, 13), _move(5, 33)]
    group = dict(event='group', method='move', bound=True, first=1, last=4, calls=calls,
                 stats=summarize(calls, events[1:4]))
    records = [group, dict(event='done')]
    state = dict(stop=True, mouse=dict(count=len(events)))
    if fault == 'unfinished':
        records.pop()
    elif fault == 'truncated':
        events.pop()
    elif fault == 'order':
        events[0]['ns'] = 99
    elif fault == 'range':
        group['last'] = 6
    elif fault == 'stats':
        group['stats']['move']['matched'] = 0
    for name, data in [('mouse', events), ('events', records)]:
        (tmp_path / f'{name}.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in data))
    (tmp_path / 'target.json').write_text(json.dumps(state))
    if fault:
        with pytest.raises(ValueError):
            replay(tmp_path)
    else:
        assert replay(tmp_path) == dict(groups=[dict(method='move', bound=True, **group['stats'])],
                                        messages=5, outside=3)
