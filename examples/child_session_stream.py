"""Read-only MCP task for a dynamic, foreground ChildSession target.

Configure paired ChildSession capture and interaction with a stream-capable
Agent. Pass this file's absolute path to run_task. No input is sent.
"""

from ok import BaseTask


class Task(BaseTask):
    def reset_to_start(self):
        # Observation leaves the target unchanged.
        self.log_info('Checking ChildSession capture')

    def verify_start_state(self):
        frame = self.next_frame()  # Default on-demand capture.
        assert frame is not None and frame.size, 'Initial capture unavailable'

    def run(self):
        with self.capture_stream(first_frame_timeout=3) as stream:
            for _ in range(3):
                packet = stream.wait_next(timeout=1)
                if packet is None:
                    raise TimeoutError('No new ChildSession frame within one second')
                height, width = packet.image.shape[:2]
                self.log_info(f'{width}x{height}, seq={packet.seq}, capture_ns={packet.capture_ns}')

        frame = self.next_frame()  # Normal scope exit restores on-demand capture.
        assert frame is not None and frame.size, 'On-demand capture did not resume'
