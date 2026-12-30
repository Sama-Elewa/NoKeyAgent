# NoKeyAgent

Zero-API local tool loop connecting web AI chats (tested with Google Gemini in Mozilla Firefox on Windows) to a local Python orchestrator using AutoHotkey v2 as lightweight UI glue.

No API keys are required. AutoHotkey handles only window focus, pasting prompts, detecting when generation finishes, and copying replies. Python owns everything else: state management, atomic file IPC, UTF-8/BOM sanitization, workspace sandboxing, tool dispatch, and circuit breakers.

## New Here? Start With This

NoKeyAgent lets a web-based AI chat work with files and commands in a folder on your Windows computer. It sends prompts to the browser chat you already use, reads the reply, and runs the AI's requested tools through a local Python program. It does not download or run a local AI model, and it does not need an API key. Built-in model templates are included for `gemini`, `gemini_click`, `chatgpt`, `copilot`, and `duck_ai` (plus legacy alias `gemini_firefox`); **Google Gemini in Mozilla Firefox on Windows is currently the only setup tested end-to-end live.**

### First Run

1. **Install the prerequisites:** Windows 10 or 11, Python 3.10 or newer, AutoHotkey v2, and a desktop browser (Mozilla Firefox with Google Gemini is the tested default). Sign in to your web AI chat and leave its chat tab open. See [Prerequisites](#prerequisites) for details.
2. **Get the project:** Clone this repository or download and extract its ZIP file. Open the project folder in File Explorer.
3. **Choose what the AI can work on:** By default, its file tools are limited to the repository's `workspace/` folder. To work on another existing folder, use the `--workspace "D:\path\to\your\project"` launch option. Keep the NoKeyAgent program files outside the chosen workspace.
4. **Write your task:** Open `ipc\task.txt` and enter what you want the AI to do. For example: `Summarize the Python files in this folder and suggest improvements.`
5. **Start safely:** From the project folder, double-click `launch_agent.bat` or run this in Command Prompt:
   ```bat
   launch_agent.bat --fresh --mode guarded
   ```
   The `guarded` mode lets the AI inspect files automatically but asks before it changes files or runs commands. Before your first task, focus your chat browser window and press **`Ctrl+Alt+C`** for each dynamic calibration step shown by the tooltips (`2 + click_point` steps from the active model's `copy_steps`: chat input box, idle Stop/Send pixel, and any `click_point` labels). When calibration is complete, focus the chat window and press **`Ctrl+Alt+S`** to start the task (or click **Start** in the GUI, which auto-triggers when calibrated).
6. **Stay with the run:** Leave the mouse and keyboard alone while NoKeyAgent enters prompts and copies replies. Review approval prompts in the console when using `guarded` mode. The run finishes when the AI is done, or pauses for your answer if it asks a question. For a new browser chat thread, open that thread in your browser and start NoKeyAgent with `--fresh` again.

**Prefer a window instead of the console?** Run `launch_agent.bat --gui`. The 4-tab GUI (**Live Run View**, **Outgoing**, **Project Memory**, **Saved Routines**) plus the top menu bar (**File**, **Settings**, **Tools**) lets you choose a workspace, task, workflow, permission mode, and skill; run a sequential task queue; inspect and copy outgoing prompts; open the singleton **Settings** dialog (with scrollable **Basic** and **Advanced** tabs) to configure model templates, `copy_steps`, and `config\settings.json` with **Test Copy**; and manage calibration, memory, routines, logs, and run history/undo.

**Before allowing changes:** `run_command` runs real commands with your Windows user privileges. Start with `guarded` (or `read_only` if you only want inspection), use a workspace you are comfortable letting the AI access, and review the [Safety Notes](#safety-notes).

## Features

- **Zero-API local tool loop:** Drive a browser chat session with a structured JSON tool protocol (`list_dir`, `search_files`, `read_file`, `write_file`, `replace_in_file`, `run_command`, `ask_user`, `finish`).
- **Portable out of the box:** Paths in `config/settings.json`, `ahk/bridge.ahk`, and `launch_agent.bat` resolve automatically relative to the repository folder.
- **Multi-model templates & composable `copy_steps`:** Bundles `gemini` (default keyboard copy: `Shift+Tab` x3 -> `Enter`), `gemini_click`, `chatgpt`, `copilot`, and `duck_ai` (plus legacy alias `gemini_firefox`). Models define ordered `copy_steps` (`click_point`, `wait`, `key_repeat`, `hotkey`), editable in **Settings -> Model & Navigation** and testable live with **Test Copy**.
- **Dynamic `Ctrl+Alt+C` calibration:** Steps through `2 + click_point` prompts from the active model's `copy_steps` (chat input box, idle Stop/Send pixel, then each `click_point` label), saves to `state/calibrations/<model_id>.json` (falling back to `state/ahk_calibration.json` for `gemini`/`gemini_firefox`), and restarts at Step 1 if you switch windows mid-calibration.
- **Manual clipboard rescue (`Ctrl+Alt+M`):** If someone touches the laptop or auto-copy misses a turn, copy the AI reply manually and press `Ctrl+Alt+M` to cancel any in-flight capture and feed the reply directly into Python (works mid-capture, in `enter`, `blocked waiting`, and `blocked suspended`).
- **Workspace sandbox:** File paths are restricted to `workspace/` with checks against `..` traversal, absolute escapes, sibling prefix collisions, symlink escapes, null bytes, and reserved Windows device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1`-`COM9`, `LPT1`-`LPT9`).
- **Windows-safe sanitization & atomic IPC:** All IPC writes use `.tmp` + atomic replace (`os.replace` / `FileMove`). Strips UTF-8 BOMs and invisible characters, extracts balanced JSON objects from fenced replies (even when JSON strings contain inner triple backticks), and writes `.bat`/`.cmd` files with CRLF endings while keeping all other files on LF.
- **7-state orchestrator & circuit breakers:** Tracks `first_run`, turn count, consecutive errors, sandbox violations, and timeouts.
- **4-tab desktop control GUI & Settings dialog:** Manage runs and a sequential task queue (**Live Run View**), inspect/copy outgoing prompts (**Outgoing** and top **Copy Outgoing** button), edit workspace notes (**Project Memory**), manage reusable recipes (**Saved Routines**), and open the singleton **Settings** dialog from the menu bar for model templates, copy steps, permissions, limits, timing, and read-only paths.
- **Sequential task queue:** Run multiple tasks in order from **Live Run View** (`state/task_queue.json`). Earlier queued tasks clear `state/session.json`, inject a standalone-task notice, and continue without exiting AHK; only the final task triggers full exit.
- **Optional project memory:** Keep editable, workspace-specific notes outside the project folder and opt in to including a size-limited copy in the initial prompt.
- **Reusable saved routines:** Save task templates with a workspace, workflow, permission preset, optional skill, and memory setting, then explicitly launch them from the CLI or GUI.
- **Undo and run history:** Inspect prior runs, restore pre-edit backups, and remove newly created files that have not been modified since the run.

## Project Structure

```text
.
|-- ahk/
|   |-- bridge.ahk               # AutoHotkey v2 UI glue, hotkeys, dynamic calibrator, status poller
|   `-- profiles/                # Built-in model/browser templates (6 files)
|       |-- chatgpt.json         # ChatGPT template
|       |-- copilot.json         # Microsoft Copilot template
|       |-- duck_ai.json         # Duck.ai template (Ctrl+Shift+C, focus input first)
|       |-- gemini.json          # Tested default: Google Gemini (Keyboard)
|       |-- gemini_click.json    # Google Gemini (Scroll + Copy Click)
|       `-- gemini_firefox.json  # Legacy alias -> gemini
|-- config/
|   `-- settings.json            # Portable paths, limits, active profile, permissions, memory, history & AHK
|-- core/                        # 16 .py files (including __init__.py)
|   |-- __init__.py
|   |-- doc_reader.py            # Optional read-only .docx / .pdf text extraction
|   |-- doctor.py                # Local environment, schema, model, copy_steps & calibration diagnostics
|   |-- gui.py                   # 4-tab tkinter desktop control window
|   |-- history.py               # Pre-edit backups, created-file manifest, JSONL ledger & undo
|   |-- main.py                  # Orchestrator entry point
|   |-- memory.py                # Opt-in, workspace-specific Markdown project memory
|   |-- permissions.py           # Permission presets, overrides & inline console approvals
|   |-- profiles.py              # Model templates, copy_steps validator, overrides & calibration paths
|   |-- routines.py              # Validation and management for saved manual routines
|   |-- sandbox.py               # WorkspaceSandbox path enforcement
|   |-- sanitizer.py             # BOM/invisible stripping, JSON extraction, atomic I/O
|   |-- skills.py                # Declarative skill loader, validator & summaries
|   |-- state_machine.py         # 7-state execution loop & IPC handshake
|   |-- task_queue.py            # Sequential task queue persistence & state transitions
|   `-- tools.py                 # ToolDispatcher & payload schema validation
|-- skills/                      # Built-in declarative skills (skill.json + prompt.md)
|   |-- debug_project/
|   |-- draft_from_notes/
|   |-- folder_brief/
|   `-- tidy_folder_plan/
|-- ipc/
|   |-- prompt_init.txt          # System prompt template sent once on first_run
|   |-- task.txt                 # Your task instructions (input)
|   |-- outgoing.txt             # Generated payload pasted into chat (runtime)
|   |-- incoming.json            # Captured model reply (runtime)
|   |-- status.json              # Python <-> AHK command handshake (runtime)
|   `-- ahk_event.json           # Hotkey event channel (runtime)
|-- docs/
|   `-- roadmap.md               # Phases 8-12 Implemented; Scheduled Background Tasks Deferred
|-- logs/
|   `-- agent.log                # Timestamped orchestrator log (runtime)
|-- state/
|   |-- ahk_calibration.json     # Legacy fallback calibration for gemini/gemini_firefox (runtime)
|   |-- ahk_runtime.json         # Exported merged runtime config read by bridge.ahk (gitignored)
|   |-- backups/                 # Per-run pre-edit snapshots & manifest.json (gitignored)
|   |-- calibrations/            # Per-model calibration JSONs (<model_id>.json, gitignored)
|   |-- history/                 # Per-run JSONL tool ledger logs (gitignored)
|   |-- memory/                  # Optional workspace-specific Markdown notes (gitignored)
|   |-- models/                  # User model overrides & custom templates (gitignored)
|   |-- orchestrator.heartbeat   # Live orchestrator heartbeat checked by AHK (gitignored)
|   |-- routines/                # Saved manual task routines (gitignored)
|   |-- session.json             # Turn, first_run, error counters, context (runtime)
|   `-- task_queue.json          # Sequential task queue state (gitignored)
|-- tests/                       # Unit test suite (16 test modules + __init__.py, 17 .py files total; includes test_phase9_task_queue.py..test_phase12_settings.py)
|-- workspace/                   # Sandboxed root directory accessible to the AI
|-- ahk_python_runner.ps1        # Starts and stops AHK v2 and Python together
|-- launch_agent.bat             # Auto-detects AHK v2 & Python and launches CLI or --gui
|-- local_paths.bat              # Optional gitignored overrides for custom AHK_EXE / PY_EXE
`-- requirements.txt             # Optional .docx / .pdf dependencies (commented out)
```

## Prerequisites

- **Windows 10 / 11**
- **Python 3.10+** (tested with Python 3.12 via MSYS2 MinGW64)
- **AutoHotkey v2.0** (`AutoHotkey64.exe`)
- **Desktop browser** logged into a web AI chat UI — built-in model templates are included for **`gemini`**, **`gemini_click`**, **`chatgpt`**, **`copilot`**, and **`duck_ai`** (plus legacy alias **`gemini_firefox`**), though **Google Gemini in Mozilla Firefox on Windows** is currently the only setup tested end-to-end live. Calibrate other models with `Ctrl+Alt+C` and verify them with **Test Copy** in the GUI.

## Setup

1. **Clone this repository** anywhere on Windows.
2. **Python dependencies (optional):** Core NoKeyAgent uses only the Python 3.10+ standard library; no `pip install` is required. To let `read_file` extract text from `.docx` or `.pdf` files, install the optional packages noted in `requirements.txt` (`python-docx>=1.1.0`, `pypdf>=4.0.0`).
3. **Custom install paths (optional):** `launch_agent.bat` automatically checks `PATH` and standard AutoHotkey v2 / Python install locations. If yours live somewhere custom, create a gitignored `local_paths.bat` next to `launch_agent.bat`:
   ```bat
   set "AHK_EXE=D:\Tools\AutoHotkey\v2\AutoHotkey64.exe"
   set "PY_EXE=D:\Tools\Python\python.exe"
   ```
   - **Finding `AutoHotkey64.exe` / `python.exe`:**
     - **Start menu:** Search `AutoHotkey`, right-click it -> **Open file location** (if it opens a shortcut folder, right-click the shortcut -> **Open file location** again), then open the `v2` folder to find `AutoHotkey64.exe`.
     - **Command line:** Run `dir /s /b C:\AutoHotkey64.exe` or `dir /s /b C:\python.exe` (swap `C:\` for another drive letter if installed elsewhere; ignore `WindowsApps\python.exe` stubs).
     - **`PATH` vs `local_paths.bat`:** Add only the **folder** (e.g., `C:\Program Files\AutoHotkey\v2`) to Windows `PATH` (no trailing `.exe` and no quotes), then open a new `cmd` window and confirm with `where AutoHotkey64.exe`. Use the **full `.exe` path** only inside `local_paths.bat`.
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
- **Target an external project folder, permission mode, and/or workflow** (flags work in any order):
  ```bat
  launch_agent.bat --fresh --workspace "D:\Projects\my_app" --mode guarded
  launch_agent.bat --mode read_only --workspace "D:\Projects\my_app"
  launch_agent.bat --fresh --workflow ask --workspace "D:\Projects\my_app"
  launch_agent.bat --fresh --workflow plan --mode guarded --workspace "D:\Projects\my_app"
  ```
  Recommended for everyday/shared use: **`guarded`** (auto-allows reads, prompts before edits and commands).

You can also start the two processes manually from the repository root:

```bat
"C:\Path\To\AutoHotkey64.exe" "ahk\bridge.ahk"
python "core\main.py"
```

### Calibrate (`Ctrl+Alt+C`)

Calibration is dynamic: `Ctrl+Alt+C` walks through **`2 + click_point`** steps derived from the active model's `copy_steps`. Hover over the target browser window and follow the tooltips (step prompts stay visible until the next `Ctrl+Alt+C` press):

1. **Step 1 — Chat input box:** Hover over the prompt input box and press `Ctrl+Alt+C`. Saves `chat_hwnd`, `chat_window_title_hint`, `chat_input_x`, and `chat_input_y`.
2. **Step 2 — Idle Stop/Send pixel:** Make sure the model is **idle**, hover over the Stop/Send button area, and press `Ctrl+Alt+C`. Saves `stop_btn_x`, `stop_btn_y`, and `stop_btn_idle_color`.
3. **Steps 3..N — Each `click_point` in `copy_steps` (dynamic):** If the active model includes `click_point` steps (for example, `gemini_click`), tooltips prompt you for each step's label in order and save its coordinates. Models without `click_point` steps finish immediately after Step 2.

Per-model calibrations are saved to `state\calibrations\<model_id>.json` (falling back to legacy `state\ahk_calibration.json` for `gemini`/`gemini_firefox` when no per-model file exists). Recalibrating over a new browser window updates the active model's calibration file and reloads the config; switching windows mid-calibration restarts at Step 1. Run `launch_agent.bat --fresh` (or click **Fresh** / delete `state\session.json`) when switching to a brand-new chat thread.

Use **Test Copy** under **Settings -> Model & Navigation** in the GUI to verify the copy pipeline live before starting a run.

### Run the Loop

1. Confirm the task instructions are saved in `ipc\task.txt` (or enter it in the GUI).
2. In the GUI, click **Start** (auto-triggers `ipc\ahk_event.json` when calibrated). For CLI or manual triggering, focus the target window (captured as `enter_context`) and press **`Ctrl+Alt+S`**.
3. Leave mouse and keyboard idle while AHK pastes `ipc\outgoing.txt`, waits for generation to finish (default `match_idle`: until the Stop pixel matches its idle color), re-activates the window, executes the active model's `copy_steps` (default `gemini`: `Shift+Tab` x3 -> `Enter`), and writes `ipc\incoming.json`.
4. Python validates the JSON, runs all tool calls in `workspace/`, logs results to `logs\agent.log`, and sends `tool_results` back until the model calls `finish` or `ask_user`.

## Hotkeys

Defined at the top of `ahk\bridge.ahk`:

| Hotkey | Action |
| :--- | :--- |
| `Ctrl+Alt+S` | **Trigger / Resume:** Captures `enter_context` in `enter`, or resumes from `ready suspended`, `blocked waiting`, and `blocked suspended`. |
| `Ctrl+Alt+C` | **Calibrate:** Dynamic wizard (`2 + click_point` steps from the active model's `copy_steps`: chat input, idle Stop/Send pixel, then each `click_point` label). Saves to `state\calibrations\<model_id>.json` (legacy fallback `state\ahk_calibration.json` for `gemini`/`gemini_firefox`) and restarts at Step 1 if you switch windows mid-calibration. |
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
| `exit` | Reached on `finish` or `Ctrl+Alt+Q`. For sequential task queues, `finish` only enters true exit (and sends `quit_ahk` when `quit_ahk_on_finish` is `true`) after the final queued task; earlier queued tasks delete `state\session.json`, inject the standalone-task notice (`"Previous task is finished; treat this as a new standalone task."`), and continue with `quit_ahk_on_exit=False`. For standalone runs, sends `quit_ahk` if `quit_ahk_on_finish` is `true`, otherwise `notify`. |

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

Up to `max_tool_calls_per_turn` calls (default `20`) run sequentially per turn:

| Tool | Arguments | Purpose |
| :--- | :--- | :--- |
| `list_dir` | `path` (opt, `"."`), `max_depth` (opt, `1`-`4`) | List files and directories inside `workspace/`. |
| `search_files` | `query`, `regex` (opt), `case_sensitive` (opt), `path` (opt), `glob` (opt), `max_results` (opt, `50`) | Read-only search inside `workspace/`; skips binaries and ignored dirs (`.git`, `__pycache__`, `node_modules`). |
| `read_file` | `path`, `start_line` (opt, `1`), `end_line` (opt, `400`) | Read 1-indexed inclusive UTF-8 line range; optional read-only `.docx` (`python-docx`) / `.pdf` (`pypdf`) extraction. |
| `write_file` | `path`, `content` | Create parent folders and write atomically (UTF-8 no BOM; CRLF for `.bat`/`.cmd`, LF otherwise). |
| `replace_in_file` | `path`, `search`, `replace` | Replace `search` only if it appears **exactly once**. |
| `run_command` | `cmd`, `timeout` (opt, `1`-`120`), `shell` (`"cmd"` \| `"powershell"`) | Run a command with `cwd` forced to `workspace/`; returns `exit_code`, `stdout`, `stderr`, `timed_out`. |
| `ask_user` | `question`, `options` (opt) | Stop the batch and pause in `blocked waiting` for human input. |
| `finish` | `summary` | Stop the batch and exit cleanly. |

## Configuration (`config\settings.json`)

All paths default to relative values resolved against the repository root (`"."`, `"workspace"`, `"ipc"`, `"state"`, `"logs/agent.log"`), while absolute overrides remain supported. Below is an excerpt of the key sections (see `config\settings.json` for `limits`, `enter`, `permissions`, `history`, and `memory`):

```json
{
  "paths": {
    "base_dir": ".",
    "workspace_root": "workspace",
    "ipc_dir": "ipc",
    "state_dir": "state",
    "log_file": "logs/agent.log"
  },
  "orchestrator": {
    "poll_interval_ms": 250,
    "capture_timeout_sec": 240,
    "needs_attention_failures": 2,
    "auto_exit_on_finish": true,
    "semi_manual": false,
    "semi_manual_action": "paste_only"
  },
  "profile": "gemini_firefox",
  "ahk": {
    "poll_interval_ms": 250,
    "color_tolerance": 18,
    "start_appear_timeout_ms": 10000,
    "response_timeout_ms": 180000,
    "fixed_delay_ms": 5000,
    "post_stop_delay_ms": 250,
    "copy_retries": 3,
    "clip_wait_sec": 3.0,
    "paste_settle_ms": 150,
    "click_settle_ms": 120,
    "quit_ahk_on_finish": true
  }
}
```

### Model Templates & Browser Profiles (`ahk\profiles\` & `state\models\`)

Built-in model templates live in `ahk\profiles\<model_id>.json` and define composable `copy_steps` (`click_point`, `wait`, `key_repeat`, `hotkey`), window hints, stop detection, and send method. The top-level `profile` key in `config\settings.json` picks the default model (and both `launch_agent.bat` and `core\main.py` accept `--model <MODEL_ID>`). Effective settings merge in strict order:

1. Built-in defaults (`DEFAULT_AHK_CONFIG` in `core\profiles.py`)
2. Built-in template `ahk\profiles\<model_id>.json` (legacy `gemini_firefox` aliases to `gemini`)
3. User override or custom model in `state\models\<model_id>.json`
4. `config\settings.json` -> `ahk` (optional local overrides)
5. Exported runtime snapshot `state\ahk_runtime.json` (merged snapshot of layers 1-4 written for `ahk\bridge.ahk`; bridge falls back to `config\settings.json` + profile if absent)
6. Per-model calibration `state\calibrations\<model_id>.json` (highest priority; falls back to legacy `state\ahk_calibration.json` for `gemini`/`gemini_firefox` when no per-model file exists)

**Built-in model templates (6 files in `ahk\profiles\`):**

| Model ID | Notes & Live Test Status |
| :--- | :--- |
| `gemini` | Default Google Gemini template (`keyboard` copy via `Shift+Tab` x3 -> `Enter`, `match_idle` stop detection). **Only setup tested end-to-end live** (Mozilla Firefox on Windows). |
| `gemini_click` | Alternative Google Gemini template using `click_point` copy steps calibrated via `Ctrl+Alt+C`. Not tested end-to-end live as the default. |
| `chatgpt` | Built-in ChatGPT template. Not tested end-to-end live — calibrate with `Ctrl+Alt+C` and verify with **Test Copy**. |
| `copilot` | Built-in Microsoft Copilot template. Not tested end-to-end live — calibrate with `Ctrl+Alt+C` and verify with **Test Copy**. |
| `duck_ai` | Built-in Duck.ai template (`Ctrl+Shift+C` with `focus_input_before_copy: true` so the shortcut targets Duck.ai rather than browser DevTools). Not tested end-to-end live — calibrate with `Ctrl+Alt+C` and verify with **Test Copy**. |
| `gemini_firefox` | Legacy compatibility alias that resolves to `gemini` (and falls back to `state\ahk_calibration.json`). |

- **Click-based Copy caveat:** Fixed-coordinate Copy button clicks can miss on very short Turn-1 replies where the button sits higher up.
- **Duck.ai focus requirement:** Keep **Focus chat input box before executing copy steps** enabled so `Ctrl+Shift+C` is handled by Duck.ai instead of opening browser DevTools.
- **Customizing models:** Use **Settings -> Model & Navigation** (**New Model...**, visual **Copy Steps Pipeline** builder, **Save Changes**, **Apply & Reload Bridge**, **Test Copy**) instead of editing built-in JSON files by hand.

### Connection Health Status (`ipc\status.json`)

Both `core\state_machine.py` and `ahk\bridge.ahk` write explicit `health`, `health_detail`, and `consecutive_failures` fields into `ipc\status.json` and surface honest tooltip/console messages instead of silently guessing:

| Health State | Meaning |
| :--- | :--- |
| `uncalibrated` | `state\calibrations\<model_id>.json` (or legacy `state\ahk_calibration.json` for `gemini`/`gemini_firefox`) is missing, or required points (`chat_input_x/y`, `stop_btn_x/y`, or any `click_point` step in `copy_steps`) are missing / `(0, 0)`. |
| `window_missing` | The locked `chat_hwnd` and fallback `chat_window_title_hint` do not match any open window. |
| `ready` | Calibration exists and the target chat window is detected (resets after a successful capture, manual rescue, or recalibration). |
| `busy` | `send_and_capture` is actively pasting, waiting for generation, or copying a reply. |
| `needs_attention` | Triggered by a bad/missing profile config or after `orchestrator.needs_attention_failures` (default `2`) consecutive capture failures / copy misses. |

### Diagnostics (`--doctor`)

Run local pre-flight checks without modifying repository files:

```bat
python core\main.py --doctor
```

Checks Python version (`3.10+`), `config\settings.json` schema, repo-relative paths, active model resolution (including `state\models\` overrides and `gemini_firefox` -> `gemini` aliasing), `copy_steps` validation, optional document dependencies (`python-docx`, `pypdf`), per-model calibration completeness (presence/age, `chat_input`, `stop_btn`, and missing `click_point` labels/ids), `ipc\prompt_init.txt` presence/non-empty content, and the last reported `status.json` health state. Prints concrete fix steps for each warning/failure and exits non-zero (`1`) only on hard errors.

### Permissions & Inline Approvals (`permissions`)

`config\settings.json` supports a `permissions` block (overridable per run with `--mode auto|guarded|read_only`):

```json
"permissions": {
  "preset": "auto",
  "overrides": {}
}
```

- **`auto` (default for backward compatibility; use `guarded` for everyday runs):** Allows all tools inside the workspace with zero prompts.
- **`guarded` (recommended preset):** Auto-allows `list_dir`, `search_files`, and `read_file`; prompts inline in the console before `write_file` (path, new vs overwrite, line count), `replace_in_file` (path and unified diff), and `run_command` (command, shell, cwd, timeout).
- **`read_only`:** Auto-allows `list_dir`, `search_files`, and `read_file`; denies `write_file`, `replace_in_file`, and `run_command` without crashing or tripping the error circuit breaker.
- **Per-tool `overrides`:** Optional map of tool name (`list_dir`, `search_files`, `read_file`, `write_file`, `replace_in_file`, `run_command`) to `"allow"`, `"ask"`, or `"deny"`.
- **Approval prompt keys:** `[y]` approve once, `[a]` allow this tool for the current session, `[n]` deny (optional one-line reason sent back to the model), `[v]` view full preview/diff, `[q]` abort cleanly to `exit`. User and policy denials do **not** count toward `max_consecutive_errors`.

### Workflows (`--workflow ask|plan|do`)

Orthogonal to `--mode` (defaults to `do` so existing launches behave identically):

- **`ask`:** Forces `read_only` permissions and injects an addendum directing the model to inspect files with `list_dir` / `search_files` / `read_file`, cite relative filenames + line numbers, and call `finish`.
- **`plan`:** Starts `read_only` and asks the model to submit a structured plan (steps, files to read, files to change, commands needed, risks) via `ask_user`. Approving (`[y]`) transitions automatically to `do` under your chosen `--mode` (`guarded` or `auto`) without restarting; declining (`[e]`) sends feedback back and keeps the session in `plan` (`read_only`).
- **`do`:** Standard execution using the chosen `--mode` preset.

### Built-In Skills (`--list-skills`, `--skill <name>`)

Declarative skills live under `skills/<name>/` with two files only (no executable code):

- `skill.json`: `name`, `description`, `default_workflow`, `recommended_preset`, `declares_read`, `declares_write`, `needs_commands`.
- `prompt.md`: concise instructions appended before the initial context JSON.

```bat
python core\main.py --list-skills
launch_agent.bat --list-skills
launch_agent.bat --fresh --skill folder_brief --workspace "D:\Projects\my_app"
launch_agent.bat --fresh --skill debug_project --workspace "D:\Projects\my_app"
```

Before starting a run with `--skill`, NoKeyAgent prints what the skill can read, what it can change, and whether it uses commands. When `--mode` is omitted, it tightens overly permissive presets (e.g. `auto` -> `read_only` or `guarded`) and never silently upgrades a more restrictive preset like `read_only`.

### Desktop GUI (`--gui`)

Start the desktop control window alongside the AutoHotkey bridge:

```bat
launch_agent.bat --gui
```

The top **Setup** strip and task box provide Workspace (`Browse...`, `Default`), health badge, `Workflow` (`Ask`, `Plan`, or `Do`), `Permissions` (`auto`, `guarded`, `read_only`), optional `Skill`, task text, **`Start`**, **`Stop`**, **`Manual Capture`**, **`Copy Outgoing`**, **`Reset Turns`**, **`Clear Task.txt`**, and an unchecked-by-default **`Manual Mode`** checkbox. Key controls across the main window, queue, quick actions bar, and **Settings** dialog include short delayed hover tooltips explaining what each option does. Clicking **`Start`** automatically writes `ipc\ahk_event.json` (`trigger`) when the active model is calibrated (use **`Ctrl+Alt+S`** as manual trigger/resume). Clicking **`Manual Capture`** (the GUI equivalent of **`Ctrl+Alt+M`**) works both while running and from idle: it caches and validates your clipboard first, and if no run is active it cold-starts one directly into `process` (`auto_trigger=False`, without triggering the chat window paste/send/copy cycle) before writing `ipc\incoming.json` and emitting `manual_capture` to `ipc\ahk_event.json` (warning if no `{` is found). When **`Manual Mode`** is checked, `ipc\outgoing.txt` is automatically copied to your clipboard when ready and each step pauses until you paste it into your chat, copy the reply, and press **`Ctrl+Alt+M`** or click **`Manual Capture`** to continue. If **`Semi-manual mode (when calibrated)`** is enabled in **Settings -> Advanced -> Orchestrator** and the active model is calibrated, AHK automates the selected action (`paste_only`, `paste_and_send`, or `full_cycle`), falling back to full Manual Mode if uncalibrated.

A top menu bar provides **`File`** (`Open Outgoing File`, `Open Logs`, `Exit`), **`Settings`** (`Open Settings...`, `Calibrate Target Window...`), and **`Tools`** (`Undo Last Run`, `History`, `Run Doctor`). The main window is organized into **4 tabs**:

1. **`Live Run View`:**
   - **Task Queue** (sequential execution persisted in `state\task_queue.json`; each queued task deletes `state\session.json` to start in a fresh session, injects `"Previous task is finished; treat this as a new standalone task."` on subsequent tasks, and exits AHK only after the final task). Controls: **`Add`**, **`Edit`**, **`Remove`**, **`Up`**, **`Down`**, **`Clear Done`**, **`Clear`**, **`Auto-advance`** (default on), **`Pause after current`**, **`Run Queue`**, plus failure/pause recovery banner buttons **`Retry`**, **`Skip`**, and **`Stop Queue`**.
   - **Current Plan / Step**
   - **Log Output**
2. **`Outgoing`:** Auto-refreshing preview of `ipc\outgoing.txt` with header metadata, paired with the top **`Copy Outgoing`** button for quick manual copying.
3. **`Project Memory`:** View, edit, and save workspace-specific Markdown notes under `state\memory\`.
4. **`Saved Routines`:** Save, load, run, or delete manual task routines under `state\routines\`.

Opening **`Settings -> Open Settings...`** launches a singleton non-modal **`NoKeyAgent Settings`** dialog with two scrollable tabs:
- **`Basic`:** **Model & Navigation** (active model selector, **`Apply & Reload Bridge`**, **`New Model...`**, **`Test Copy`**, **`Refresh`**, **`Focus chat input box before executing copy steps`**, template fields, visual **`Copy Steps Pipeline`** builder, **`How to Find Copy Steps...`**, **`Advanced JSON`** toggle, **`Save Changes`**, **`Reset / Delete Override`**; **`Test Copy`** sends `test_copy` to AHK and previews up to **300 chars** in the GUI / **400 chars** from AHK while restoring the prior clipboard unless cancelled), **Permissions & Safety** (preset and per-tool overrides), and **Limits & Memory** (turn/error/tool/timeout/read/output limits, default Project Memory toggle, Memory Max Chars, and History Max Runs Kept).
- **`Advanced`:** **Orchestrator** (including **Semi-manual mode (when calibrated)** and its `Action` dropdown: `paste_only`, `paste_and_send`, `full_cycle`), **AHK Timing** (including cancelable `fixed_delay_ms` for `fixed_delay` stop detection and `quit_ahk_on_finish`), **Enter Trigger**, and read-only `paths.*` display.
- **Shared Footer (`config\settings.json`):** **`Save Settings`**, **`Reload from Disk`**, **`Reset Settings to Defaults`**, and **`Close`**.

Bottom **Quick Actions** bar: **`Undo Last Run`**, **`History`**, **`Open Logs`**, **`Run Doctor`**, and **`Calibrate...`**.

### Project Memory

Project memory is an editable Markdown note stored under `state\memory\`, keyed to the selected workspace and kept outside that workspace. It is **off by default**; when enabled, up to `memory.max_chars` (default `2000`) is included as reference in the initial prompt. Memory does not override permissions or workflow settings. Edit it in the GUI's **Project Memory** tab or use these CLI commands:

```bat
python core\main.py --show-memory --workspace "D:\Projects\my_app"
python core\main.py --edit-memory --workspace "D:\Projects\my_app"
python core\main.py --clear-memory --workspace "D:\Projects\my_app"
launch_agent.bat --fresh --use-memory --workspace "D:\Projects\my_app"
```

The `--workspace` option should identify the same folder whose notes you want to view or edit. `--use-memory` opts in for a run, and `--no-memory` disables memory for that run even if enabled in settings.

### Saved Manual Routines

Save a task setup from the GUI's **Saved Routines** tab, including its task template, workspace, workflow, permission preset, optional skill, optional model template, and memory choice. Routines are stored under `state\routines\` and run only when you explicitly select **Run Selected Routine** in the GUI or invoke them from the command line:

```bat
python core\main.py --list-routines
launch_agent.bat --run-routine folder_review
```

A routine honors its saved permission preset and does not silently approve writes or commands. Routines are manual recipes; scheduled or unattended runs are **not implemented**.

### Automatic Backups, Undo & Run History (`history`)

Before `write_file` overwrites an existing file or `replace_in_file` edits a file, NoKeyAgent saves a pre-edit snapshot under `state\backups\<run_id>\turn_<N>\` and logs bounded tool activity to `state\history\<run_id>.jsonl` (both excluded from git and kept outside the target workspace). Backup failures refuse the edit rather than silently continuing.

```json
"history": {
  "max_runs_kept": 20
}
```

CLI commands:

```bat
python core\main.py --list-runs
python core\main.py --undo-run <run_id> --dry-run
python core\main.py --undo-run <run_id>
python core\main.py --undo-last --dry-run
python core\main.py --undo-last
```

Newly created files are tracked in `manifest.json` and deleted during undo only if unmodified after creation (pass `--force` to delete anyway).

Other top-level sections:

- **`enter`:** `keyword_regex`, `capture_selection`.
- **`orchestrator`:** `poll_interval_ms`, `capture_timeout_sec`, `needs_attention_failures`, `auto_exit_on_finish`, `semi_manual` (default `false`), `semi_manual_action` (`paste_only`, `paste_and_send`, or `full_cycle`; default `paste_only`).
- **`limits`:** `max_turns`, `max_consecutive_errors`, `max_tool_calls_per_turn`, command timeouts, stdout/stderr truncation limits, `max_file_read_lines`, `max_list_dir_entries`, `max_list_dir_depth`.

## Troubleshooting

- **Wrong window gets pasted into (or nothing happens):** `bridge.ahk` locks onto `chat_hwnd` in `state\calibrations\<model_id>.json` first (legacy fallback `state\ahk_calibration.json` for `gemini`/`gemini_firefox`), then falls back to `chat_window_title_hint`. Run `Ctrl+Alt+C` on the window you want to target (keep that chat as the active tab). Closing and reopening a browser window changes its `hwnd`.
- **Copy steps miss the Copy button (or wrong shortcut fires):** Open **Settings -> Model & Navigation**, adjust the active model's **Copy Steps Pipeline** (or toggle **Focus chat input box before executing copy steps** — required for Duck.ai's `Ctrl+Shift+C`), click **Save Changes** and **Apply & Reload Bridge**, then verify live with **Test Copy**. If you use `click_point` steps, rerun `Ctrl+Alt+C` when moving/resizing the browser window; note fixed-coordinate Copy clicks can also miss on very short Turn-1 replies where the button sits higher up.
- **Auto-copy failed or someone moved the mouse:** Copy the latest AI reply in the browser and press `Ctrl+Alt+M` to feed it directly into `ipc\incoming.json` and continue without re-sending the prompt.
- **`protocol_error` on valid-looking JSON:** Make sure `ipc\prompt_init.txt` requires a triple-backtick `json` fence, and confirm `core\sanitizer.py` uses balanced-brace extraction rather than a non-greedy regex.

## Publishing to GitHub (`.gitignore`)

The included `.gitignore` excludes local session state, window handles, logs, runtime IPC files, sandbox outputs, and optional `local_paths.bat` overrides.

## Safety Notes

This tool executes real `cmd` / `powershell` commands on your machine with working directory forced to `workspace/` (or your `--workspace` folder).

- Keep `launch_agent.bat`, `ahk/`, `config/`, and `core/` **outside** `workspace/` so the model cannot modify its own orchestrator or guardrails.
- Although file tools enforce `WorkspaceSandbox`, commands invoked via `run_command` still run with your Windows user privileges. Only run tasks you trust and review `logs\agent.log` after runs.
- Use `Ctrl+Alt+Q` at any time to stop both Python and AutoHotkey.
