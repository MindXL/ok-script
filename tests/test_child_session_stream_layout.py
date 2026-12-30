from contextlib import nullcontext
from unittest.mock import Mock

import numpy as np

from ok.child_session.stream import FrameStream, StreamSpec


def test_v1_published_slot_bytes():
    spec = StreamSpec(0x01020304, 0x11223344, 0x1122334455667788, 3, 2, bytes(range(16)))
    slot = bytearray(114)
    transport = Mock()
    transport.locked.side_effect = lambda timeout: nullcontext(memoryview(slot))
    with FrameStream.create(spec, transport=transport, clock=lambda: 103) as host, \
            FrameStream.attach(spec, transport=transport, clock=lambda: 102) as agent:
        agent.publish(np.arange(18, dtype=np.uint8).reshape(2, 3, 3), 101)
        assert slot == bytes.fromhex(
            '4f4b4653010060007200000000000000 000102030405060708090a0b0c0d0e0f '
            '04030201443322118877665544332211 03000000020000000900000001000000 '
            '02000000120000006500000000000000 66000000000000000100000000000000 '
            '000102030405060708090a0b0c0d0e0f1011'
        )
        assert host.wait_next(timeout=0).receive_ns == 103
