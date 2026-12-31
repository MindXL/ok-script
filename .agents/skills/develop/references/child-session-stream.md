# Continuous capture in a Windows ChildSession

Use a stream during the part of a task that needs frequent visual feedback.
Keep ordinary navigation on demand. Check that the installed framework and
running Agent support streaming and that ChildSession capture and interaction
are paired. Keep the target foreground inside the child session.

## Open the stream in the running task

Enter the context in `run()` on the executor thread. Only the current task
can own it. Avoid nested streams and passing the stream to worker threads.
If an MCP harness is the current task, open the stream on the harness and
pass it to shared task logic. Calling a registered instance's `run()` directly
does not make that instance the executor's current task.

This example assumes the task provides `find_target(image)` returning client
pixel coordinates or `None`, and `effect_visible(image)` checking the expected
result. Choose timeouts and the age limit for the application.

```python
import time

from ok.child_session.stream import StaleDecision


def run(self):
    with self.capture_stream(first_frame_timeout=3.0) as stream:
        for _ in range(10):
            packet = stream.wait_next(timeout=0.15)
            if packet is None:
                continue
            point = self.find_target(packet.image)
            if point is None:
                continue
            try:
                inputs = stream.input_for(packet, max_age=0.5)
                inputs.click(*point)
            except StaleDecision:
                continue

            after_click = time.perf_counter_ns()
            for _ in range(10):
                feedback = stream.wait_next(
                    min_capture_ns=after_click, timeout=0.15
                )
                if feedback is not None and self.effect_visible(feedback.image):
                    return
            raise AssertionError("Click sent but effect unconfirmed")
        raise AssertionError("No fresh actionable target")
```

## Read fresh frames

- Entry validates a startup frame. The first `wait_next()` waits for a newer
  one. The stream delivers the latest complete frame and can skip sequences.
  Use `after_seq` for a sequence lower bound (exclusive) in the same stream
  and `min_capture_ns` for an earliest capture timestamp on the
  `time.perf_counter_ns()` clock. Always verify the visible effect.
- A wait timeout returns `None` and leaves the cursor and cache unchanged.
  After a successful read, `self.frame` returns `packet.image`.
  `self.next_frame()` advances the same cursor and returns just the image.
  Check recognition helpers for implicit frame advances or scene resets.

## Bind actions and handle interruptions

- Use `stream.input_for(packet, max_age=...)` for decisions based on the latest
  delivered packet. Ordinary `self.click()` remains unbound. The age budget
  starts at `packet.capture_ns` and includes recognition, transport and action
  time in seconds. A new consumed frame or scene reset invalidates the old
  decision. On `StaleDecision`, observe and decide again.
- For held keys or buttons, use `try/finally` and release with the same bound
  object's `send_key_up` or `mouse_up`, even if another frame was consumed.
- Let `ok.child_session.protocol.InputOutcomeUnknown` stop the task or catch it
  before `AgentError`. The action may already have occurred. Establish its
  result from a fresh observation before considering another action.
- On `StreamBusy`, check ownership. On `ok.task.capture_stream.StreamPaused`
  or `ok.child_session.stream.StreamStopped`, leave the old context. Recheck
  the target and request a new stream when execution resumes. Propagate task
  cancellation and shutdown to the executor.
- After a capture fault in a successfully opened stream, exit the context
  first. To resume on demand in the same task run, call
  `image = stream.recover_frame()` and recognize the new image. Stop if
  recovery fails. Ordinary `self.next_frame()` follows the current device
  without verifying the original stream target.
