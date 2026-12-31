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

## Native relative input

For a target that consumes Windows relative mouse events, call
`move_relative_native(dx, dy, *, no_coalesce=False)` on the bound interaction.
This helper assumes the running task provides `decide_move(image)` and
`effect_visible(image)`. Pass the latest packet from a successful wait and
choose a positive age limit and a finite feedback timeout in seconds.

```python
import time


def move_from_packet(self, stream, packet, *, max_age, timeout):
    dx, dy = self.decide_move(packet.image)
    inputs = stream.input_for(packet, max_age=max_age)
    inputs.move_relative_native(dx, dy, no_coalesce=True)
    after_move = time.perf_counter_ns()
    feedback = stream.wait_next(min_capture_ns=after_move, timeout=timeout)
    if feedback is None or not self.effect_visible(feedback.image):
        raise AssertionError("Move sent but effect unconfirmed")
```

- Supply signed 32-bit Python `int` deltas in Windows relative input units
  (positive right and down). Either or both may be zero. Pointer settings can
  change the resulting pixel distance. Floats, boolean deltas, out-of-range
  values and non-boolean flags raise `ValueError` before submission.
- The agent submits one `SendInput` event inside the child session. The
  optional keyword `no_coalesce=True` requests separate `WM_MOUSEMOVE` messages.
  Check Raw Input reception separately if relevant. A normal return of `None`
  confirms insertion only. If the effect takes time, wait for more fresh
  packets within a deadline without repeating the move.
- The host checks the current input connection for `relative_mouse_v1` and,
  for bound moves, `frame_stream_input_v1`. Missing support raises `AgentError`
  before sending the action. Streaming support alone is insufficient. Both
  native paths check window and process identity and require the exact target
  to be foreground. Neither tries to restore focus.
- Handle `InputOutcomeUnknown` first as described below. Other `AgentError`
  failures include an explicit `SendInput` zero return, even with `WinError 0`.
  Both errors stop the bound stream. Exit the context and investigate. Never
  replay the move through ordinary input or pynput.

## Bind actions and handle interruptions

- Use `stream.input_for(packet, max_age=...)` for decisions based on the latest
  delivered packet. Ordinary `self.click()` remains unbound. The age budget in
  seconds starts at `packet.capture_ns` and covers recognition and transport
  up to the final check before submission. Consuming a new frame or resetting
  the scene invalidates the old decision. On `StaleDecision`, observe and
  decide again.
- For held keys or buttons, use `try/finally` and release with the same bound
  object's `send_key_up` or `mouse_up`, even if another frame was consumed.
- Let `ok.child_session.protocol.InputOutcomeUnknown` stop the task or catch it
  before its parent `AgentError` from the same module. The action may already
  have occurred. Never resend it. Establish its result from a fresh observation
  before considering another action.
- On `StreamBusy`, check ownership. On `ok.task.capture_stream.StreamPaused`
  or `ok.child_session.stream.StreamStopped`, leave the old context. Recheck
  the target and request a new stream when execution resumes. Propagate task
  cancellation and shutdown to the executor.
- After a capture fault in a successfully opened stream, exit the context
  first. To resume on demand in the same task run, call
  `image = stream.recover_frame()` and recognize the new image. Stop if
  recovery fails. Ordinary `self.next_frame()` follows the current device
  without verifying the original stream target.
