"""Exercise the S5 target protocol and example without a desktop or input device."""

import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import numpy as np
import pytest

from benchmarks import child_session_target as target
from examples.child_session_stream import Task


def _image(draws=42, inputs=3, width=1280, height=720):
    pixels = np.empty((height, width), dtype='<u4')
    target._paint(pixels, draws, inputs)
    return pixels.view(np.uint8).reshape(height, width, 4)


@pytest.mark.parametrize('width,height', [(1280, 720), (1920, 1080), (701, 405)])
def test_decode_bgr_and_bgra(width, height):
    image = _image(0xfedcba98, 0x12345678, width, height)
    assert target.decode(image) == (0xfedcba98, 0x12345678)
    assert target.decode(image[:, :, :3].copy()) == (0xfedcba98, 0x12345678)


def test_decode_rejects_tearing_bad_checksum_and_missing_or_damaged_markers():
    torn = _image()
    torn[360:] = _image(43)[360:]
    bad_crc = _image()
    left, cell, _ = target._layout(1280, 720)
    bad_crc[:, left:left + cell, :3] ^= 255  # Flip the same bit in both copies.
    dim = _image()
    dim[:180, :, :3] = 127
    for image in (torn, bad_crc, dim, np.zeros_like(dim), dim[:10], dim[:, :, 0], None):
        with pytest.raises(ValueError):
            target.decode(image)


def test_static_resize_input_and_resume_keep_the_same_counters(monkeypatch, tmp_path):
    window = Mock(hwnd=123, inputs=0, repaint=False)
    window.foreground.return_value = True
    frames = []

    def present(pixels):
        frames.append(target.decode(pixels.view(np.uint8).reshape(*pixels.shape, 4)))
        return True

    window.present.side_effect = present
    command = tmp_path / 'command.json'
    clock = SimpleNamespace(now=1.)
    monkeypatch.setattr(target, 'time', Mock(wraps=target.time,
        perf_counter=lambda: clock.now, perf_counter_ns=lambda: int(clock.now * 1e9)))

    def status():
        return json.loads((tmp_path / 'target.json').read_text(encoding='utf-8'))

    def steps():
        yield True
        assert status() == dict(id=0, width=1280, height=720, fps=30, dynamic=True, stop=False,
                                pid=os.getpid(), hwnd=123, foreground=True, sampled_ns=10**9, inputs=0, draws=1)
        clock.now = 1.04
        yield True
        assert frames == [(1, 0), (2, 0)]
        command.write_text('{"id":1,"width":1920,"height":1080,"fps":60,"dynamic":false}')
        clock.now = 1.06
        yield True
        assert status()['id'] == 1 and status()['fps'] == 60
        window.resize.assert_called_with(1920, 1080)
        command.write_text('{"id":1,"dynamic":true}')  # Duplicate ids are ignored.
        clock.now = 1.22
        yield True
        assert status()['sampled_ns'] == 1220000000 and status()['dynamic'] is False
        assert len(frames) == 3
        window.inputs = 1
        clock.now = 1.23
        yield True
        assert frames[-1] == (4, 1) and status()['inputs'] == 1
        command.write_text('{"id":2,"dynamic":true}')
        clock.now = 1.30
        yield True
        clock.now = 1.32
        yield True
        assert frames[-2:] == [(5, 1), (6, 1)]
        command.write_text('{"id":3,"stop":true}')
        clock.now = 1.36
        yield True

    window.pump.side_effect = steps()
    target._run(tmp_path, window)
    assert status()['id'] == 3 and status()['stop'] and status()['draws'] == 6
    assert not (tmp_path / 'target.tmp').exists()


def test_clipped_static_frame_retries_without_advancing_draws(tmp_path):
    (tmp_path / 'command.json').write_text('{"id":1,"dynamic":false}')
    window = Mock(hwnd=123, inputs=0, repaint=False)
    window.foreground.return_value = False
    window.present.side_effect = [False, False, True]

    def steps():
        yield True
        assert json.loads((tmp_path / 'target.json').read_text())['draws'] == 0
        window.inputs = 1
        yield True
        status = json.loads((tmp_path / 'target.json').read_text())
        assert status['draws'] == 0 and status['inputs'] == 1
        yield True
        pixels = window.present.call_args.args[0]
        assert target.decode(pixels.view(np.uint8).reshape(*pixels.shape, 4)) == (1, 1)
        yield False

    window.pump.side_effect = steps()
    target._run(tmp_path, window)
    assert window.present.call_count == 3


def test_only_first_foreground_f8_keydown_counts():
    window = target._Window.__new__(target._Window)
    window.con = SimpleNamespace(WM_DESTROY=2, WM_PAINT=15, WM_KEYDOWN=256, VK_F8=119)
    window.gui = Mock()
    window.gui.GetForegroundWindow.return_value = 123
    window.inputs = 0
    window._message(123, 256, 119, 0)
    window._message(123, 256, 119, 1 << 30)
    window._message(123, 256, 118, 0)
    window.gui.GetForegroundWindow.return_value = 321
    window._message(123, 256, 119, 0)
    assert window.inputs == 1
    window.gui.SetForegroundWindow.assert_not_called()


@pytest.mark.parametrize('timeout', [False, True])
def test_read_only_example_closes_stream_on_success_and_timeout(timeout):
    task = MagicMock()
    task.next_frame.return_value = _image()
    stream = task.capture_stream.return_value.__enter__.return_value
    stream.wait_next.return_value = None if timeout else SimpleNamespace(image=_image(), seq=2, capture_ns=300)
    Task.reset_to_start(task)
    Task.verify_start_state(task)
    if timeout:
        with pytest.raises(TimeoutError):
            Task.run(task)
        assert task.next_frame.call_count == 1
    else:
        Task.run(task)
        assert stream.wait_next.call_count == 3 and task.next_frame.call_count == 2
    task.capture_stream.return_value.__exit__.assert_called_once()
    stream.input_for.assert_not_called()
