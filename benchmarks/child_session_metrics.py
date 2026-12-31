"""Statistics from decoded window counters, independent of WGC and Windows."""

from dataclasses import dataclass, field

import numpy as np


def percentiles(samples):
    if not samples:
        return None
    return [round(float(x), 3) for x in np.percentile(samples, [50, 95])]


@dataclass
class Frames:
    start_ns: int
    draw: int
    seq: int | None
    last_change_ns: int = field(init=False)
    reads: int = 0
    changes: int = 0
    draw_gaps: int = 0
    seq_gaps: int = 0
    longest_ns: int = 0
    timeouts: int = 0
    ages: list = field(default_factory=list)

    def __post_init__(self):
        self.last_change_ns = self.start_ns

    def observe(self, now_ns, draw, packet):
        if draw < self.draw:
            raise ValueError('window counter moved backwards')
        if packet is not None:
            if packet.seq <= self.seq or not packet.capture_ns <= packet.publish_ns <= packet.receive_ns <= now_ns:
                raise ValueError('invalid stream sequence or times')
            self.ages.append((packet.receive_ns - packet.capture_ns) / 1e6)
            self.seq_gaps += packet.seq - self.seq - 1
            self.seq = packet.seq
        self.reads += 1
        if draw > self.draw:
            self.draw_gaps += draw - self.draw - 1
            self.changes += 1
            self.longest_ns = max(self.longest_ns, now_ns - self.last_change_ns)
            self.last_change_ns = now_ns
            self.draw = draw

    def summary(self, now_ns):
        seconds = (now_ns - self.start_ns) / 1e9
        return dict(seconds=round(seconds, 5), reads=self.reads, changes=self.changes,
                    fps=round(self.changes / seconds, 3), draw_gaps=self.draw_gaps,
                    seq_gaps=self.seq_gaps if self.seq is not None else None, timeouts=self.timeouts,
                    age_ms=percentiles(self.ages),
                    pause_ms=round(max(self.longest_ns, now_ns - self.last_change_ns) / 1e6, 3))
