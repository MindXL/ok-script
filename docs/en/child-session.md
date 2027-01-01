# Child session

A child session is a second Windows session of the same user, nested in the
current one. ok-script can run a Windows game there: the game, screen capture and
mouse and keyboard input all stay inside the child session, so automation never
moves the user's own mouse or types on their keyboard.

The feature is optional. An application opts in with a `child_session` section in
its config. That adds a **ChildSession** capture method and a **ChildSession**
interaction to the PC game window; the user opts in by selecting the ChildSession
capture (the interaction follows it).

## Requirements

- Windows 10 or 11 Pro, Enterprise or Education.
- Child sessions enabled once on the computer (the Child Session page has an
  **Enable** button; it needs ok-script to run as admin once).
- For accounts that cannot sign in automatically via Windows CredSSP (such as a
  Microsoft account signed in with a Windows Hello PIN), ok-script offers a password
  prompt and saves the credential in Windows Credential Manager.

## Application config

```python
config = {
    'windows': {
        'exe': 'Game.exe',
        'hwnd_class': 'UnrealWindow',
        # ... the usual Windows game settings
    },
    'child_session': {
        'resolution': (1920, 1080),   # the child session's screen size
        'nick': 'Game (Child Session)',
    },
}
```

The child session uses the `windows` section to find and start the game, including
`calculate_pc_exe_path` and `launch_arguments`.

## How it works

- The **Child Session** page (Run section) sets things up and embeds the child
  session's screen. Starting a task with the ChildSession capture selected connects it
  if needed and starts the game inside the child session. Closing or
  minimizing the view keeps the session and the game running; capture is faster
  when the view is hidden.
- **Start** pre-trusts the local Remote Desktop certificate and connects automatically
  via CredSSP (using a saved credential in Windows Credential Manager if present, or
  attempting passwordless sign-in first). If automatic sign-in fails, ok-script offers
  to save your Windows account password (`ok-script/child-session/localhost`).
- Once the desktop connects, the host checks for an existing agent. It can
  launch one directly or through a one-shot `SYSTEM` scheduled task. A temporary
  Startup shortcut provides a fallback at sign-in. Windows may ask for UAC
  approval on the host or in the child session.
- The agent finds the game window and captures it with Windows Graphics Capture.
  It uses pynput for ordinary controls and Win32 `SendInput` for native relative
  mouse moves, all inside the child session. ok-script talks to it over localhost
  with a random token.
- While the child session signs in, ok-script briefly suppresses Windows `Run`
  startup entries (`DisableCurrentUserRun` / `DisableLocalMachineRun`) and the agent
  also closes any remaining configured startup apps (QQ, OneDrive, ...) in the child
  session only, plus dismisses the error boxes of Windows system apps that cannot run
  in a child session.
- **View only** blocks your mouse and keyboard from reaching the session while the
  agent runs, so a hand over the view cannot disturb a task.

## Agent permissions and recovery

**Run the agent as admin** is on by default. Leave it on for elevated games.
The page shows **Running** only after the host verifies the agent's response
for this project, Windows session and permission setting. A connected desktop
can still be waiting for the agent. Turning the option off allows either an
ordinary or an elevated agent.

Stop running tasks, cancel queued work and release held keys and mouse buttons
before changing permissions. Pausing a task can leave work queued. Close any
active capture stream and allow its worker to finish releasing capture and input.
When switching to admin, the host can ask an idle ordinary agent to exit and
launch a replacement without signing out the desktop. A busy agent or an older
agent without this capability stays in place. Close other clients using this
project and retry starting the task. For an older agent, close it normally
when idle and start again with the updated version.

After a disconnect or permission change, wait for a fresh agent response.
Open a new stream and make decisions from new packets. Discard old input
bindings. Use `recover_frame()` only after leaving the stream context, within
the same task run and on the original device and target. It cannot restore a
stream across a pause, device change or session loss.

If startup times out, check `logs/child_session_agent.log` in the project and
`%LOCALAPPDATA%\ok-script\child_session\agent-boot.log`. Check for denied access,
cancelled elevation or an existing instance. A missing reply to input or an
application launch leaves its outcome unknown. Check the application before
retrying. The client does not automatically repeat these commands.

These Windows settings do not apply to the [macOS helper](../macos.md).

### Cancelling a pending Windows command

`AgentClient.invalidate_connection()` revokes the current connection immediately.
It does not wait for a pending reply. Pending business commands cannot follow
a replacement connection. New requests may authenticate again. If a command
depends on an earlier observation, keep the non-null `client.connection_id`
and pass it as `expected_connection` to `call()` or `request()`. A connection
identifier alone cannot establish that the task, target window or frame is
still current. For capture streams use `stream.input_for(packet, max_age=...)`
or [authorize a single frame-bound action](#authorize-a-single-frame-bound-action).

The host commits one write after encoding and checking the command, immediately
before calling `sendall`. Once committed, a command can reach the agent even
after invalidation returns. A successful input receipt still counts. A missing
or ambiguous receipt raises `InputOutcomeUnknown` at the client. Never replay
that input. Catch `InputOutcomeUnknown` before `AgentError` to distinguish it
from an explicit refusal. Legacy unbound interaction methods can log and swallow client
errors. Use the client directly when an explicit receipt is required.

Release ordinary holds in `finally`. A queued release can reconnect to the same
verified agent. Bound holds are also cleaned up by the agent on disconnect
or stream termination. Always start a new stream after losing the input
connection, including before the first decision is submitted.

## Authorize one Windows command

Use `AgentClient.call_once()` when an application must check or consume a
one-use permit immediately before sending input. Start with a live connection
and keep its non-null `connection_id` with the observation that informed the
action. The example assumes the application supplies `permit.consume_if_current`.

```python
client.call("ping")
connection = client.connection_id
if connection is None:
    raise RuntimeError("Lost the child session")
info = client.call("window_info", expected_connection=connection)
if not info.get("foreground") or not info.get("pid"):
    raise RuntimeError("Cannot verify the foreground window")
window = (info["session"], info["pid"], info["hwnd"], info["width"], info["height"])

client.call_once("click", params={"x": 10, "y": 20},
                 expected_connection=connection, expected_window=window,
                 before_send=permit.consume_if_current)
```

The client snapshots scalar parameters before waiting for the connection.
It never connects or retries on this path. With `expected_window` it first
requests fresh window information on that connection and checks focus, session,
target process, handle and client size. In a `window_info` reply, `pid` identifies
the process that owns the target window and `agent_pid` identifies the agent.
If the agent reports no target PID, the check fails before `before_send` runs.
Omit `expected_window` to skip this observation when launching an application.

MindXL clients expose the same window `pid` in `window_info`, `StreamSpec.pid`
and the second element of `expected_window`. When upgrading from
`3.0.39+mindxl.1` or `.2`, change application reads of `target_pid` to `pid`
and reads of the agent's process ID to `agent_pid`. The updated client can
read those older agents. Upgrade the host before starting a new agent.

After encoding and verifying the agent and elevation policy, the client calls
`before_send()` at most once under the connection lock. This optional callback
must be synchronous and brief. Check cancellation, device ownership and
observation age here. Consume the application permit atomically and return
`None` to proceed. Any other result raises `AgentError`. A raised exception
propagates unchanged. Neither refusal sends the action. Do not wait for I/O,
acquire a contended lock or call a client from the callback. Nested requests
on the same thread are rejected.

The client rechecks local connection validity after the callback. Revocation
can still prevent a write after the permit was consumed. The window can change
after observation, and the application owns permit reuse across calls.
An ambiguous input receipt raises `InputOutcomeUnknown`. A lost launch reply
raises `AgentError` and the application may already have started.

Supported commands are `click`, `mouse_down`, `move`, `move_relative`,
`move_relative_native`, `scroll`, `swipe`, `key_down`, `send_key`, `input_text`
and `launch`. Use integer coordinates
and seconds for timing fields, including `swipe` duration. For `launch`, pass
`path` and optionally `args` and `cwd` as strings. Keep cleanup independent
of authorization by calling `client.call("key_up", key=...)` or
`client.call("mouse_up", key=...)` in a `finally` block.

For `key_down` and `send_key` use a single character, a Windows pynput key
name, an agent alias such as `lctrl` or a supported mouse side button.
Absolute coordinates start at zero. With a known client size, both axes must
fall inside the window. For `click`, `mouse_down` and `scroll`, omit both
coordinates or pass `(-1, -1)` to use the current pointer. Relative deltas
and wheel amounts remain signed. Invalid keys or coordinates fail before
the callback or any window probe.

### Authorize a single frame-bound action

In a MindXL capture stream, use `submit_input()` with the latest packet and
the input connection that was current when you obtained it. Here the task's
`plan_move` returns the deltas and an application permit for this decision.

```python
client = self.executor.interaction.client
client.call("ping")
connection = client.connection_id
if connection is None:
    raise RuntimeError("Lost the input connection")

with self.capture_stream() as stream:
    packet = stream.wait_next(timeout=2)
    if packet is not None:
        dx, dy, permit = self.plan_move(packet.image)
        reply = stream.submit_input(
            packet, "move_relative_native", max_age=0.2,
            params={"dx": dx, "dy": dy}, expected_connection=connection,
            before_send=permit.consume_if_current,
        )
```

The stream builds the decision fields and checks the target, task, device,
both connections and frame age before calling the permit. The age limit is
in seconds from capture. A pause, device change, stop or expired frame can
still prevent a write after consumption. Discard a stale decision and observe
again. Keep releases on the interaction returned by `input_for()` so that
expiry or refusal of a new action cannot block cleanup. Launch and management
commands are unavailable on this path.

Both authorization methods return the agent's reply dictionary. For
`move_relative_native`, supply signed 32-bit integer deltas and optionally
the boolean `no_coalesce` (default `False`). Invalid parameters or missing
capabilities raise `AgentError` before the callback. A successful receipt
still requires independent confirmation of the effect.

## Native relative mouse input

Use `move_relative_native(dx, dy, *, no_coalesce=False)` on a ChildSession
interaction when the game needs relative mouse events. The existing task method
`self.move_relative(x, y)` positions the pointer at fractions of the client width
and height. The interaction's `move_relative(dx, dy)` still uses pynput.

For an ordinary move, pass the deltas chosen by your task directly to the
interaction. Both examples use a task-defined `effect_visible(image)` check.

```python
self.executor.interaction.move_relative_native(dx, dy)
feedback = self.next_frame()
if feedback is None or not self.effect_visible(feedback):
    raise AssertionError("Move sent but effect unconfirmed")
```

For a decision based on continuous capture, use the interaction bound to the
exact packet you analyzed. The current task opens the stream on its executor
thread with paired ChildSession capture and input. It supplies
`decide_move(image)` and chooses the wait timeout and maximum frame age in
seconds. The age limit starts at capture.

```python
import time

with self.capture_stream() as stream:
    packet = stream.wait_next(timeout=timeout)
    if packet is not None:
        dx, dy = self.decide_move(packet.image)
        inputs = stream.input_for(packet, max_age=max_age)
        inputs.move_relative_native(dx, dy, no_coalesce=True)
        after_move = time.perf_counter_ns()
        feedback = stream.wait_next(min_capture_ns=after_move, timeout=timeout)
        if feedback is None or not self.effect_visible(feedback.image):
            raise AssertionError("Move sent but effect unconfirmed")
```

- Use signed 32-bit Python integers in Windows relative input units. Positive
  `dx` moves right and positive `dy` moves down. Zero is valid on either or both
  axes. The agent submits one event without reading, centering or restoring the
  pointer. Windows pointer settings can affect the resulting pixel distance.
- The optional keyword-only boolean `no_coalesce=True` asks Windows to keep
  `WM_MOUSEMOVE` messages separate. Raw Input delivery and the game's response
  need independent verification. Invalid values, including floats and boolean
  deltas, raise `ValueError` before sending.
- Keep the exact target window in the foreground inside the child session.
  The agent rechecks the window and process before submission and never takes
  focus for these moves. The bound path also checks the session, window size,
  stream and decision frame.
- The host checks for `relative_mouse_v1` on the current input connection.
  Bound moves also require `frame_stream_input_v1` and a running capture stream
  (`frame_stream_v1`). Missing support raises `AgentError` before the action
  is sent. Update the framework and restart the agent with matching support.

### Handle the result

A normal return (`None`) confirms that Windows accepted one event. Focus can
still change after the last check. A timeout on the first `wait_next` skips
the move. A timeout after submission leaves the effect unconfirmed. If the
application needs more time, keep observing within a deadline without
repeating the move.

- On `ok.child_session.stream.StaleDecision`, discard the decision and analyze
  a new packet. On `StreamStopped`, exit the context and recheck the target
  before opening a new stream.
- Catch `InputOutcomeUnknown` before its parent `AgentError` (both from
  `ok.child_session.protocol`), or let it stop the task. A lost or inconsistent
  reply can mean the move already happened. The client closes the input
  connection. Never resend the move. Establish the outcome from fresh
  observations before making another decision.
- Other `AgentError` exceptions report a failure, including a confirmed
  `SendInput` return of zero even with `WinError 0`. Check the reported cause
  before proceeding. For either input error on a bound move, leave the stopped
  stream context. Never substitute an unbound call or the old movement method.

## Limitations

- If Remote Desktop Services stops and Windows cannot identify the current
  child session, the host cannot verify the agent for sign-out. The session
  may remain signed in. Wait for the service to recover, reconnect and check
  the session before trying **Stop** again.
- Tasks that call Win32 functions or Pynput on the host directly (for example to
  read a window handle or move the real cursor) do not reach the child session.
  Use the task's interaction methods instead.
- The game's own popup windows (for example a web announcement page) are separate
  windows and can cover the game; tasks should handle them as usual.
