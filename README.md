# Local Web AI Tool Loop (Windows)

A lightweight, bidirectional automation loop that connects a **web AI chat UI** (tested with Google Gemini in Mozilla Firefox on Windows) to a **local Python orchestrator** using **AutoHotkey v2** as minimal UI glue.

No API keys are required. AutoHotkey handles only window focus, pasting prompts, detecting when generation finishes, scrolling, and copying replies. Python owns everything else: state management, atomic file IPC, UTF-8/BOM sanitization, workspace sandboxing, tool dispatch, and circuit breakers.

## Features

- **Zero-API local tool loop:** Drive a browser chat session with a structured JSON tool protocol (`list_dir`, `read_file`, `write_file`, `replace_in_file`, `run_command`, `ask_user`, `finish`).
- **Keyboard-based Copy support:** Uses `Shift+Tab` x3 + `Enter` from the chat input box by default, so variable-height responses never break Copy button targeting. Pixel-click Copy mode is still available.
- **Mode-aware calibration:** `Ctrl+Alt+C` automatically runs a 3-step calibration in `keyboard` copy mode (or 4 steps in `click` mode) and restarts if you switch windows mid-calibration.
- **Manual clipboard rescue (`Ctrl+Alt+M`):** If someone touches the laptop or auto-copy misses a turn, copy the AI reply manually and press `Ctrl+Alt+M` to cancel any in-flight capture and feed the reply directly into Python (works mid-capture, in `blocked waiting`, `blocked suspended`, and `enter`).
- **Workspace sandbox:** File paths are restricted to `workspace/` with checks against `..` traversal, absolute escapes, sibling prefix collisions, symlink escapes, null bytes, and reserved Windows device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1`-`COM9`, `LPT1`-`LPT9`).
- **Windows-safe sanitization & atomic IPC:** All IPC writes use `.tmp` + atomic replace (`os.replace` / `FileMove`). Strips UTF-8 BOMs and invisible characters, extracts balanced JSON objects from fenced replies (even when JSON strings contain inner triple backticks), and writes `.bat`/`.cmd` files with CRLF endings while keeping all other files on LF.
- **7-state orchestrator & circuit breakers:** Tracks `first_run`, turn count, consecutive errors, sandbox violations, and timeouts (terminating timed-out command trees).

## Project Structure

```text
.
|-- ahk/
|   `-- bridge.ahk               # AutoHotkey v2 UI glue, hotkeys, calibrator, status poller
|-- config/
|   `-- settings.json            # Paths, limits, timeouts, orchestrator & AHK settings
|-- core/
|   |-- __init__.py
|   |-- main.py                  # Orchestrator entry point
|   |-- sandbox.py               # WorkspaceSandbox path enforcement
|   |-- sanitizer.py             # BOM/invisible stripping, JSON extraction, atomic I/O
|   |-- state_machine.py         # 7-state execution loop & IPC handshake
|   `-- tools.py                 # ToolDispatcher & payload schema validation
|-- ipc/
|   |-- prompt_init.txt          # System prompt template sent once on first_run
|   |-- task.txt                 # Your task instructions (input)
|   |-- outgoing.txt             # Generated payload pasted into chat (runtime)
|   |-- incoming.json            # Captured model reply (runtime)
|   |-- status.json              # Python <-> AHK command handshake (runtime)
|   `-- ahk_event.json           # Hotkey event channel (runtime)
|-- logs/
|   `-- agent.log                # Timestamped orchestrator log (runtime)
|-- state/
|   |-- ahk_calibration.json     # Locked window hwnd, coordinates, idle pixel (runtime)
|   `-- session.json             # Turn, first_run, error counters, context (runtime)
|-- workspace/                   # Sandboxed root directory accessible to the AI
|-- launch_agent.bat             # Starts AHK bridge + Python orchestrator (--fresh option)
|-- requirements.txt
`-- setup_tree.bat
```

## Prerequisites

- **Windows 10 / 11**
- **Python 3.10+** (tested with Python 3.12 via MSYS2 MinGW64)
- **AutoHotkey v2.0** (`AutoHotkey64.exe`)
- **Desktop browser** logged into a web AI chat UI (tested with Mozilla Firefox and Google Gemini)

## Setup

1. **Clone or copy this repository** to a folder of your choice (for example, `C:\Agent`).
2. **Install Python dependencies** (if any are listed in `requirements.txt`):
   ```bat
   pip install -r requirements.txt
   ```
3. **Update hardcoded local paths** to match your machine:
   - `ahk\bridge.ahk`: set `BASE_DIR` to your repo folder (e.g., `BASE_DIR := "C:\Agent"`).
   - `launch_agent.bat`: update `AHK_EXE`, `AHK_SCRIPT`, `PY_EXE`, `PY_SCRIPT`, `AGENT_DIR`, and `SESSION_FILE`.
   - `config\settings.json`: verify the `paths` entries (`base_dir`, `workspace_root`, `ipc_dir`, `state_dir`, `log_file`).
4. **Keep the target chat as the active tab** in its browser window. AutoHotkey switches *windows* (via `hwnd`/title), not background tabs inside a window.
5. **Write your initial prompt** in `ipc\task.txt`.
6. **Verify `ipc\prompt_init.txt`** instructs the model to respond with **only one valid JSON object wrapped inside a triple-backtick `json` code fence** (this prevents web UI copy rendering from mangling backslashes, underscores, or `$`).

## Quick Start

### Launch

- **Resume / continue current chat session:**
  ```bat
  launch_agent.bat
  ```
- **Start a brand-new chat** (deletes `state\session.json` so `first_run=true` sends `ipc\prompt_init.txt`):
  ```bat
  launch_agent.bat --fresh
  ```

You can also start the two processes manually:

```bat
"C:\Path\To\AutoHotkey64.exe" "C:\Agent\ahk\bridge.ahk"
"C:\Path\To\python.exe" "C:\Agent\core\main.py"
```

*(Run `main.py` with the repository root as the working directory.)*

### Calibrate (`Ctrl+Alt+C`)

Hover over the target browser window and press `Ctrl+Alt+C` at each step. Tooltips guide you through the exact count:

1. **Step 1 — Chat input box:** Hover over the prompt input box and press `Ctrl+Alt+C`. Saves `chat_hwnd`, `chat_window_title_hint`, `chat_input_x`, and `chat_input_y`.
2. **Step 2 — Idle Stop/Send pixel:** Make sure the model is **idle**, hover over the Stop/Send button area, and press `Ctrl+Alt+C`. Saves `stop_btn_x`, `stop_btn_y`, and `stop_btn_idle_color`.
3. **Step 3 — Scroll area:** Hover over empty background inside the chat transcript pane (not the sidebar or input box) and press `Ctrl+Alt+C`. Saves `scroll_click_x` and `scroll_click_y`.
   - In **`keyboard` copy mode** (default), calibration finishes here (**3/3**) and preserves any previously saved Copy coordinates.
4. **Step 4 — Copy button (`click` mode only):** Scroll to the bottom, hover over the Copy button, and press `Ctrl+Alt+C`. Saves `copy_btn_x` and `copy_btn_y` (**4/4**).

Recalibrating over a new browser window automatically overwrites `state\ahk_calibration.json` and reloads the config. Remember to run with `--fresh` (or delete `state\session.json`) if switching to a brand-new chat thread.

### Run the Loop

1. Confirm the task instructions are saved in `ipc\task.txt`.
2. Focus the target window (captured as `enter_context`) and press **`Ctrl+Alt+S`**.
3. Leave mouse and keyboard idle while AHK pastes `ipc\outgoing.txt`, waits for the Stop pixel to return to idle, scrolls to the bottom, copies the reply, and writes `ipc\incoming.json`.
4. Python validates the JSON, runs all tool calls in `workspace/`, logs results to `logs\agent.log`, and sends `tool_results` back until the model calls `finish` or `ask_user`.

## Hotkeys

Defined at the top of `ahk\bridge.ahk`:

| Hotkey | Action |
| :--- | :--- |
| `Ctrl+Alt+S` | **Trigger / Resume:** Captures `enter_context` in `enter`, or resumes from `ready suspended`, `blocked waiting`, and `blocked suspended`. |
| `Ctrl+Alt+C` | **Calibrate:** 3-step (`keyboard` copy) or 4-step (`click` copy) wizard. Restarts at Step 1 if you switch windows mid-calibration. |
| `Ctrl+Alt+M` | **Manual capture:** Writes your current clipboard to `ipc\incoming.json`, cancels any in-flight auto-copy, and emits `manual_capture` (`enter`, `blocked waiting`, `blocked suspended`, or during active capture). |
| `Ctrl+Alt+R` | **Safety restart:** Signals Python to reset error counters and return to `enter`, then reloads `bridge.ahk`. |
| `Ctrl+Alt+Q` | **Safety quit:** Signals Python to exit and closes `bridge.ahk`. |

## State Machine

| State | Behavior |
| :--- | :--- |
| `enter` | Waits for `Ctrl+Alt+S` (captures `enter_context`) or `Ctrl+Alt+M` (jumps directly to `process` after a restart using existing `session.json` turn/context). |
| `ready` | Builds `ipc\outgoing.txt` from `prompt_init.txt` + `task.txt` on `first_run`, or reuses pending `outgoing.txt` / follow-up `task.txt`, then triggers `send_and_capture`. |
| `ready suspended` | Waits when `task.txt` (and `outgoing.txt`) are empty. Edit `ipc\task.txt` and press `Ctrl+Alt+S`. |
| `process` | Extracts/validates JSON, runs tool calls sequentially, tracks circuit breakers (`max_turns`, `max_consecutive_errors`, sandbox violations), and sends `tool_results` back. |
| `blocked waiting` | Paused on `ask_user`. Edit `ipc\outgoing.txt` with your answer and press `Ctrl+Alt+S`, or copy a reply and press `Ctrl+Alt+M`. |
| `blocked suspended` | Paused on capture failure, timeout, or circuit breaker. Inspect the tooltip / `logs\agent.log`, then press `Ctrl+Alt+S` to retry or `Ctrl+Alt+M` to rescue with clipboard text. |
| `exit` | Reached on `finish` or `Ctrl+Alt+Q`. Sends `quit_ahk` if `quit_ahk_on_finish` is `true`, otherwise `notify`. |

## Tool Protocol & Available Tools

Each turn, the model must return one JSON object (protocol version `1`) wrapped in a triple-backtick `json` fence:

```json
{
  "protocol_version": 1,
  "thought": "Optional short note (max 300 chars).",
  "calls": [
    {
      "id": "c1",
      "tool": "list_dir",
      "args": { "path": ".", "max_depth": 2 }
    }
  ]
}
```

Up to `max_tool_calls_per_turn` calls (default `15`) run sequentially per turn:

| Tool | Arguments | Purpose |
| :--- | :--- | :--- |
| `list_dir` | `path` (opt, `"."`), `max_depth` (opt, `1`-`4`) | List files and directories inside `workspace/`. |
| `read_file` | `path`, `start_line` (opt, `1`), `end_line` (opt, `400`) | Read 1-indexed inclusive UTF-8 line range. |
| `write_file` | `path`, `content` | Create parent folders and write atomically (UTF-8 no BOM; CRLF for `.bat`/`.cmd`, LF otherwise). |
| `replace_in_file` | `path`, `search`, `replace` | Replace `search` only if it appears **exactly once**. |
| `run_command` | `cmd`, `timeout` (opt, `1`-`120`), `shell` (`"cmd"` \| `"powershell"`) | Run a command with `cwd` forced to `workspace/`; returns `exit_code`, `stdout`, `stderr`, `timed_out`. |
| `ask_user` | `question`, `options` (opt) | Stop the batch and pause in `blocked waiting` for human input. |
| `finish` | `summary` | Stop the batch and exit cleanly. |

## Configuration (`config\settings.json`)

Key settings inside the `"ahk"` section (merged with overrides from `state\ahk_calibration.json`):

```json
{
  "ahk": {
    "poll_interval_ms": 250,
    "chat_window_title_hint": "Gemini",
    "stop_detect_mode": "match_idle",
    "color_tolerance": 18,
    "start_appear_timeout_ms": 10000,
    "response_timeout_ms": 180000,
    "post_stop_delay_ms": 250,
    "scroll_end_key": "End",
    "scroll_settle_ms": 750,
    "copy_mode": "keyboard",
    "copy_anchor": "chat_input",
    "copy_focus_key": "Tab",
    "copy_focus_steps": 3,
    "copy_focus_step_delay_ms": 120,
    "copy_activate_key": "Enter",
    "copy_activate_delay_ms": 120,
    "copy_retries": 3,
    "clip_wait_sec": 3.0,
    "send_method": "enter",
    "paste_settle_ms": 150,
    "click_settle_ms": 120,
    "quit_ahk_on_finish": false
  }
}
```

Other top-level sections:

- **`paths`:** `base_dir`, `workspace_root`, `ipc_dir`, `state_dir`, `log_file`.
- **`enter`:** `keyword_regex`, `capture_selection`.
- **`orchestrator`:** `poll_interval_ms`, `capture_timeout_sec`.
- **`limits`:** `max_turns`, `max_consecutive_errors`, `max_tool_calls_per_turn`, command timeouts, stdout/stderr truncation limits, `max_file_read_lines`, `max_list_dir_entries`, `max_list_dir_depth`.

## Troubleshooting

- **Wrong window gets pasted into (or nothing happens):** `bridge.ahk` locks onto `chat_hwnd` in `state\ahk_calibration.json` first, falling back to `chat_window_title_hint`. Run `Ctrl+Alt+C` on the window you want to target (keep that chat as the active tab). Closing and reopening a browser window changes its `hwnd`.
- **Scrolling (`End`) does not reach the bottom:**
  - Make sure `scroll_click_x`/`scroll_click_y` lands inside the open message column, not the sidebar.
  - If using `"scroll_end_key": "NumpadEnd"` with NumLock **on**, it sends `1` instead of navigating. Switch to `"End"`.
  - Increase `scroll_settle_ms` (e.g., `750`-`1000`) if Firefox smooth scrolling is still moving when Copy runs.
- **Keyboard Copy misses the Copy button:** Web UIs occasionally add or remove toolbar icons (e.g., sources/canvas buttons). Adjust `copy_focus_steps` (e.g., `2` or `4`) in `config\settings.json` and press `Ctrl+Alt+R`. Note that `bridge.ahk` uses `SendEvent` + `{Blind}` so `Shift` stays held across all presses.
- **Auto-copy failed or someone moved the mouse:** Copy the latest AI reply in the browser and press `Ctrl+Alt+M` to feed it directly into `ipc\incoming.json` and continue without re-sending the prompt.
- **`protocol_error` on valid-looking JSON:** Make sure `ipc\prompt_init.txt` requires a triple-backtick `json` fence, and confirm `core\sanitizer.py` uses balanced-brace extraction rather than a non-greedy regex.
- **Batch file errors:** `write_file` enforces CRLF line endings for `.bat`/`.cmd` files automatically. Double-check `pause` lines if double-clicking `launch_agent.bat` closes the window too quickly.

## Publishing to GitHub (Recommended `.gitignore`)

Avoid committing local session state, window handles, logs, or sandboxed outputs:

```gitignore
state/session.json
state/ahk_calibration.json
logs/*.log
ipc/outgoing.txt
ipc/incoming.json
ipc/status.json
ipc/ahk_event.json
workspace/*
__pycache__/
*.pyc
*.tmp
```

## Safety Notes

This tool executes real `cmd` / `powershell` commands on your machine inside `workspace/`.

- Keep `launch_agent.bat`, `ahk/`, `config/`, and `core/` **outside** `workspace/` so the model cannot modify its own orchestrator or guardrails.
- Although file tools enforce `WorkspaceSandbox`, commands invoked via `run_command` still run with your Windows user privileges. Only run tasks you trust and review `logs\agent.log` after runs.
- Use `Ctrl+Alt+Q` at any time to stop both Python and AutoHotkey.
