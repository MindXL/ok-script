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
- The agent finds the game window, captures it with Windows Graphics Capture, and
  sends input with pynput, all inside the child session. ok-script talks to it over
  localhost with a random token.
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

Stop tasks and release held keys and mouse buttons before changing permissions.
When switching to admin, the host can ask an idle ordinary agent to exit and
launch a replacement without signing out the desktop. A busy agent or an older
agent without this capability stays in place. Close other clients using this
project and retry starting the task. For an older agent, close it normally
when idle and start again with the updated version.

If startup times out, check `logs/child_session_agent.log` in the project and
`%LOCALAPPDATA%\ok-script\child_session\agent-boot.log`. Check for denied access,
cancelled elevation or an existing instance. A missing reply to input or an
application launch leaves its outcome unknown. Check the application before
retrying. The client does not automatically repeat these commands.

Disconnecting cancels pending input and launch requests. A command already
cleared for sending can still take effect. A queued key or mouse release can
reconnect to the same agent instance to release a held button.

When calling `AgentClient.call()` directly, catch `InputOutcomeUnknown` before
`AgentError` to distinguish a missing or ambiguous input receipt from an
explicit refusal. Check the application state before deciding what to do next.

These Windows settings do not apply to the [macOS helper](../macos.md).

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

Supported commands are `click`, `mouse_down`, `move`, `move_relative`, `scroll`,
`swipe`, `key_down`, `send_key`, `input_text` and `launch`. Use integer coordinates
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

## Limitations

- Tasks that call Win32 functions or Pynput on the host directly (for example to
  read a window handle or move the real cursor) do not reach the child session.
  Use the task's interaction methods instead.
- The game's own popup windows (for example a web announcement page) are separate
  windows and can cover the game; tasks should handle them as usual.
- Relative mouse moves are scaled by Windows pointer acceleration.
