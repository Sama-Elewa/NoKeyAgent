# NoKeyAgent

Zero-API local tool loop connecting web AI chats (tested with Google Gemini in Mozilla Firefox on Windows) to a local Python orchestrator using AutoHotkey v2 as lightweight UI glue.

No API keys are required. AutoHotkey handles only window focus, pasting prompts, detecting when generation finishes, and copying replies. Python owns everything else: state management, atomic file IPC, UTF-8/BOM sanitization, workspace sandboxing, tool dispatch, and circuit breakers.

## Table of Contents

- [New Here? Start With This](#new-here-start-with-this)
- [Features](#features)
- [Project Structure](#project-structure)
- [Prerequisites and Setup](#prerequisites-and-setup)
- [Quick Start](#quick-start)
- [CLI Reference](#cli-reference)
- [Hotkeys](#hotkeys)
- [State Machine](#state-machine)
- [Tool Protocol and Available Tools](#tool-protocol-and-available-tools)
- [Configuration](#configuration)
- [Desktop GUI](#desktop-gui)
- [Process Supervision and IPC Protocol](#process-supervision-and-ipc-protocol)
- [Running Tests](#running-tests)
- [Troubleshooting](#troubleshooting)
- [Publishing to GitHub](#publishing-to-github)
- [Safety Notes](#safety-notes)

## New Here? Start With This

NoKeyAgent lets a web-based AI chat work with files and commands in a folder on your Windows computer. It sends prompts to the browser chat you already use, reads the reply, and runs the AI's requested tools through a local Python program. It does not download or run a local AI model, and it does not need an API key. Built-in model templates are included for `gemini`, `gemini_click`, `chatgpt`, `copilot`, and `duck_ai` (plus legacy alias `gemini_firefox`); **Google Gemini in Mozilla Firefox on Windows is currently the only setup tested end-to-end live.**

### First Run

1. **Complete [Prerequisites and Setup](#prerequisites-and-setup):** Install Python 3.10+ and AutoHotkey v2, clone/extract the repository, sign in to your web AI chat (leaving it as the active browser tab), and put your task in `ipc\task.txt` (or type it in the GUI).
2. **Start safely:** From the project folder, run `launch_agent.bat --fresh --mode guarded` in Command Prompt (or double-click `launch_agent.bat` for defaults). To target a folder other than `workspace/`, add `--workspace "D:\path\to\your\project"` (keep NoKeyAgent's files outside the workspace). For a window instead of the console, run `launch_agent.bat --gui`.
3. **Calibrate and trigger:** Focus your chat window and press **`Ctrl+Alt+C`** for each tooltip prompt (see [Calibrate](#calibrate-ctrlaltc)). Then press **`Ctrl+Alt+S`** to start the task (or click **Start** in the GUI, which auto-triggers when calibrated).
4. **Stay with the run:** Leave the mouse and keyboard idle while prompts are pasted and replies copied, and review approval prompts in `guarded` mode. For a brand-new browser chat thread later, open that thread and launch with `--fresh`.

**Before allowing changes:** `run_command` executes real commands with your Windows user privileges. Start with `guarded` (or `read_only` for inspection only) and review [Safety Notes](#safety-notes).

## Features

- **Zero-API local tool loop:** Drives a browser chat session with a structured JSON tool protocol (`list_dir`, `search_files`, `read_file`, `write_file`, `replace_in_file`, `run_command`, `ask_user`, `finish`).
- **Portable out of the box:** Paths in `config/settings.json`, `ahk/bridge.ahk`, and `launch_agent.bat` resolve automatically relative to the repository folder.
- **Multi-model templates & composable `copy_steps`:** Bundles `gemini` (default keyboard copy: `Shift+Tab` x3 -> `Enter`), `gemini_click`, `chatgpt`, `copilot`, and `duck_ai` (plus legacy alias `gemini_firefox`). Models define ordered `copy_steps` (`click_point`, `wait`, `key_repeat`, `hotkey`), editable in **Settings -> Model & Navigation** and testable live with **Test Copy**.
- **Dynamic `Ctrl+Alt+C` calibration:** Steps through `2 + click_point` prompts from the active model's `copy_steps` (chat input box, idle Stop/Send pixel, then each `click_point` label), saves to `state/calibrations/<model_id>.json` (falling back to `state/ahk_calibration.json` for `gemini`/`gemini_firefox`), and restarts at Step 1 if you switch windows mid-calibration.
- **Manual clipboard rescue (`Ctrl+Alt+M`):** Copy the AI reply manually and press `Ctrl+Alt+M` (or click **Manual Capture** in the GUI) to cancel any in-flight auto-copy and feed the reply directly into Python (works mid-capture, in `enter`, `blocked waiting`, and `blocked suspended`).
- **Workspace sandbox:** File paths are restricted to `workspace/` (or `--workspace`) with checks against `..` traversal, absolute escapes, sibling prefix collisions, symlink escapes, null bytes, and reserved Windows device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1`-`COM9`, `LPT1`-`LPT9`).
- **Windows-safe sanitization & atomic IPC:** All IPC writes use `.tmp` + atomic replace (`os.replace` / `FileMove`). Strips UTF-8 BOMs and invisible characters, extracts balanced JSON objects from fenced replies (even when JSON strings contain inner triple backticks), and writes `.bat`/`.cmd` files with CRLF endings while keeping all other files on LF.
- **7-state orchestrator & circuit breakers:** Tracks `first_run`, turn count (with optional `limits.ignore_max_turns`), consecutive errors, sandbox violations, and timeouts.
- **4-tab desktop control GUI & Settings dialog:** Manage runs and a sequential task queue (**Live Run View**), inspect/copy outgoing prompts (**Outgoing** and top **Copy Outgoing** button), edit workspace notes (**Project Memory**), manage reusable recipes (**Saved Routines**), and open the singleton **Settings** dialog from the menu bar for model templates, copy steps, permissions, limits, timing, and read-only paths.
- **GUI tooltip suppression & notice routing:** In GUI runs started via **Start**, non-calibration AHK tooltips are suppressed and routed through `ipc/status.json` (`last_notice`) into the GUI status bar and `[AHK]` log lines, while active `Ctrl+Alt+C` step prompts stay visible until the next step.
- **Sequential task queue:** Run multiple tasks in order from **Live Run View** (`state/task_queue.json`). Queued tasks delete `state/session.json` to start fresh, inject a standalone-task notice on subsequent tasks, and run with `quit_ahk_on_exit=False` (writing `command="notify"` on queue stop/completion) so AHK stays running for the GUI session. `ahk.quit_ahk_on_finish` applies only to CLI runs.
- **Optional project memory:** Keep editable, workspace-specific notes outside the project folder and opt in to including a size-limited copy in the initial prompt.
- **Reusable saved routines:** Save task templates with a workspace, workflow, permission preset, optional skill, optional model template, and memory setting, then explicitly launch them from the CLI or GUI.
- **Undo and run history:** Inspect prior runs, restore pre-edit backups, and remove newly created files that have not been modified since the run.

## Project Structure

```text
.
|-- ahk/
|   |-- bridge.ahk               # AutoHotkey v2 UI glue, hotkeys, dynamic calibrator, status poller
|   `-- profiles/                # Built-in model/browser templates (6 files)
|       |-- chatgpt.json         # ChatGPT template (scroll + copy click)
|       |-- copilot.json         # Microsoft Copilot template (scroll + copy click)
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
|   |-- task.txt                 # Your task instructions (input; not listed in .gitignore)
|   |-- outgoing.txt             # Generated payload pasted into chat (runtime)
|   |-- incoming.json            # Captured model reply (runtime)
|   |-- status.json              # Python <-> AHK command handshake (runtime)
|   `-- ahk_event.json           # Hotkey event channel (runtime)
|-- docs/
|   `-- roadmap.md               # Phase roadmap (see notes in repo docs)
|-- logs/
|   `-- agent.log                # Timestamped orchestrator log (runtime)
|-- state/
|   |-- ahk_calibration.json     # Legacy fallback calibration for gemini/gemini_firefox (runtime)
|   |-- ahk_restart.flag         # Signal file written on Ctrl+Alt+R for runner reattach (gitignored)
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
|-- tests/                       # Unit test suite (16 test modules + __init__.py, 17 .py files total)
|-- workspace/                   # Sandboxed root directory accessible to the AI
|-- ahk_python_runner.ps1        # Starts, supervises, reattaches, and stops AHK v2 and Python together
|-- launch_agent.bat             # Auto-detects AHK v2 & Python and launches CLI or --gui
|-- local_paths.bat              # Optional gitignored overrides for custom AHK_EXE / PY_EXE
`-- requirements.txt             # Commented-out optional .docx / .pdf dependencies only
```

## Prerequisites and Setup

- **OS & tools:** Windows 10 or 11, **Python 3.10+** (tested with Python 3.12 via MSYS2 MinGW64), and **AutoHotkey v2.0** (`AutoHotkey64.exe`).
- **Python dependencies (none required):** Core NoKeyAgent uses only the Python 3.10+ standard library; `requirements.txt` contains **only commented-out optional dependencies** (`python-docx>=1.1.0`, `pypdf>=4.0.0`) for optional read-only `.docx` and `.pdf` text extraction in `read_file`.
- **Browser:** Desktop browser signed into a web AI chat UI. Built-in templates cover `gemini`, `gemini_click`, `chatgpt`, `copilot`, and `duck_ai` (plus legacy alias `gemini_firefox`), though **Google Gemini in Mozilla Firefox on Windows** is the only setup tested end-to-end live. Keep the target chat as the **active tab** in its browser window — AutoHotkey switches *windows* (via `hwnd`/title), not background tabs.
- **Executable discovery (`launch_agent.bat`):**
  1. Loads `local_paths.bat` first if present next to `launch_agent.bat`.
  2. Auto-detects `AHK_EXE` from `PATH` (`AutoHotkey64.exe`), then `%ProgramFiles%\AutoHotkey\v2\AutoHotkey64.exe`, `%ProgramFiles(x86)%\AutoHotkey\v2\AutoHotkey64.exe`, and `%LocalAppData%\Programs\AutoHotkey\v2\AutoHotkey64.exe`.
  3. Auto-detects `PY_EXE` from `PATH` (`python.exe`), then `C:\msys64\mingw64\bin\python.exe`.
  - If installed elsewhere, create a gitignored `local_paths.bat` next to `launch_agent.bat`:
    ```bat
    set "AHK_EXE=D:\Tools\AutoHotkey\v2\AutoHotkey64.exe"
    set "PY_EXE=D:\Tools\Python\python.exe"
    ```
  - To locate them: search `AutoHotkey` in Start Menu -> **Open file location** (follow the shortcut to the `v2` folder), or run `dir /s /b C:\AutoHotkey64.exe` / `dir /s /b C:\python.exe` (swap drive letters as needed and ignore `WindowsApps\python.exe` stubs).
  - When editing Windows `PATH`, add only the **folder** (e.g., `C:\Program Files\AutoHotkey\v2`, no `.exe` and no quotes), then reopen `cmd` and check `where AutoHotkey64.exe`. Full `.exe` paths belong only inside `local_paths.bat`.
- **Task & system prompt files:**
  - Write your task instructions in `ipc\task.txt` (or enter them in the GUI task box).
  - Confirm `ipc\prompt_init.txt` instructs the model to respond with **only one valid JSON object wrapped inside a triple-backtick `json` code fence** (prevents web UI copy rendering from mangling backslashes, underscores, or `$`).

## Quick Start

### Launch

```bat
REM Resume current chat session (CLI)
launch_agent.bat

REM Start a brand-new chat (deletes state\session.json so first_run=true sends ipc\prompt_init.txt)
launch_agent.bat --fresh

REM Target an external folder, permission mode, workflow, skill, and/or model
launch_agent.bat --fresh --workspace "D:\Projects\my_app" --mode guarded
launch_agent.bat --mode read_only --workspace "D:\Projects\my_app"
launch_agent.bat --fresh --workflow ask --workspace "D:\Projects\my_app"
launch_agent.bat --fresh --workflow plan --mode guarded --workspace "D:\Projects\my_app"
launch_agent.bat --fresh --skill folder_brief --workspace "D:\Projects\my_app"
launch_agent.bat --fresh --model chatgpt --mode guarded

REM Launch the desktop GUI
launch_agent.bat --gui
```

`launch_agent.bat` opens a new console window via `start "<title>" /d "<agent_dir>" cmd /k powershell -NoProfile -ExecutionPolicy Bypass -File "ahk_python_runner.ps1" ...` (window title: `Agent Orchestrator` for CLI, `NoKeyAgent GUI` for `--gui`). See [CLI Reference](#cli-reference) for the full flag matrix.

You can also start both processes manually from the repository root (without `ahk_python_runner.ps1` supervision):

```bat
"C:\Path\To\AutoHotkey64.exe" "ahk\bridge.ahk"
python "core\main.py"
```

### Calibrate (`Ctrl+Alt+C`)

Calibration is dynamic: `Ctrl+Alt+C` walks through **`2 + click_point`** steps derived from the active model's `copy_steps`. Hover over the target browser window and follow the tooltips (calibration step prompts stay visible with `ms = 0` until the next `Ctrl+Alt+C` press, even when GUI tooltip suppression is active):

1. **Step 1 — Chat input box:** Hover over the prompt input box and press `Ctrl+Alt+C`. Saves `chat_hwnd`, `chat_window_title_hint`, `chat_input_x`, and `chat_input_y`.
2. **Step 2 — Idle Stop/Send pixel:** Make sure the model is **idle**, hover over the Stop/Send button area, and press `Ctrl+Alt+C`. Saves `stop_btn_x`, `stop_btn_y`, and `stop_btn_idle_color`.
3. **Steps 3..N — Each `click_point` in `copy_steps` (dynamic):** Models with `click_point` steps (`chatgpt`, `copilot`, `gemini_click`) prompt for `Scroll to bottom button` and `Copy button` (**4 steps total**). Keyboard-only models (`gemini`, `duck_ai`) have no `click_point` steps and finish immediately after Step 2 (**2 steps total**).

Per-model calibrations are saved to `state\calibrations\<model_id>.json` (falling back to legacy `state\ahk_calibration.json` for `gemini`/`gemini_firefox` when no per-model file exists). Recalibrating over a new browser window updates the active model's calibration file and reloads the config; switching windows mid-calibration restarts at Step 1.

When switching to a brand-new chat thread, run `launch_agent.bat --fresh` or delete `state\session.json` so `first_run=true` resends `ipc\prompt_init.txt`. Note that the GUI's **`Reset Turns`** button calls `reset_turns()` (`core\gui.py`), which only sets `turn = 0` in the active run or saved `state\session.json` — it does **not** delete `state\session.json` or reset `first_run`.

Use **Test Copy** under **Settings -> Basic -> Model & Navigation** in the GUI to verify the copy pipeline live before starting a run.

### Run the Loop

1. Ensure your task is saved in `ipc\task.txt` (or typed into the GUI).
2. In the GUI, click **Start** (auto-writes `ipc\ahk_event.json` with `trigger` when calibrated). For CLI or manual triggering, focus the target window (captured as `enter_context`) and press **`Ctrl+Alt+S`**.
3. Leave mouse and keyboard idle while AHK pastes `ipc\outgoing.txt`, waits for generation to finish (default `match_idle`: until the Stop pixel matches its idle color), re-activates the window, executes the active model's `copy_steps` (default `gemini`: `Shift+Tab` x3 -> `Enter`), and writes `ipc\incoming.json`.
4. Python validates the JSON, runs all tool calls in `workspace/`, logs results to `logs\agent.log`, and sends `tool_results` back until the model calls `finish` or `ask_user`.

## CLI Reference

| Flag | `launch_agent.bat` | `core\main.py` | Purpose |
| :--- | :---: | :---: | :--- |
| `--fresh` | Yes | No | Deletes `state\session.json` before launching so `first_run=true`. |
| `--gui` | Yes | Yes | Launches the desktop control GUI. |
| `--workspace <PATH>` | Yes | Yes | Sandboxes file/command tools to an existing directory instead of `workspace/`. |
| `--mode auto\|guarded\|read_only` | Yes | Yes | Overrides `permissions.preset` for this run. |
| `--workflow ask\|plan\|do` | Yes | Yes | Sets workflow mode (defaults to `do`). |
| `--skill <NAME>` | Yes | Yes | Runs a declarative built-in skill from `skills/<name>/`. |
| `--model <ID>` | Yes | Yes | Selects a built-in or user model template (persisted via `state\ahk_runtime.json`). |
| `--use-memory` / `--no-memory` | Yes | Yes | Enables or disables workspace project memory for this run. |
| `--run-routine <NAME>` | Yes | Yes | Launches a saved routine from `state\routines\`. |
| `--list-skills` | Yes | Yes | Lists available built-in skills and exits. |
| `--doctor` | No | Yes | Runs environment, config, model, `copy_steps`, and calibration diagnostics. |
| `--list-runs` | No | Yes | Lists recorded runs from `state\history\`. |
| `--undo-run <RUN_ID>` | No | Yes | Restores backups and deletes unmodified created files for a run. |
| `--undo-last` | No | Yes | Undoes the most recent modifying run. |
| `--dry-run` | No | Yes | Previews `--undo-run` / `--undo-last` without modifying files. |
| `--force` | No | Yes | Allows undo even when files changed after the run. |
| `--show-memory` | No | Yes | Prints project memory for the current/specified workspace. |
| `--edit-memory` | No | Yes | Opens workspace project memory for editing. |
| `--clear-memory` | No | Yes | Clears workspace project memory. |
| `--list-routines` | No | Yes | Lists saved routines in `state\routines\`. |

### `launch_agent.bat` Mutual-Exclusion Rules

- `--use-memory` cannot be combined with `--no-memory`.
- `--gui` cannot be combined with `--run-routine` or `--list-skills`.
- `--list-skills` cannot be combined with `--gui`, `--skill`, `--run-routine`, `--use-memory`, or `--no-memory`.

### Diagnostics, History, Memory & Routines Commands

```bat
REM Health check
python core\main.py --doctor
python core\main.py --doctor --workspace "D:\Projects\my_app"

REM Undo & history
python core\main.py --list-runs
python core\main.py --undo-last --dry-run
python core\main.py --undo-last
python core\main.py --undo-run <RUN_ID> --dry-run
python core\main.py --undo-run <RUN_ID> --force

REM Project memory (off by default; capped by memory.max_chars = 2000)
python core\main.py --show-memory --workspace "D:\Projects\my_app"
python core\main.py --edit-memory --workspace "D:\Projects\my_app"
python core\main.py --clear-memory --workspace "D:\Projects\my_app"
launch_agent.bat --fresh --use-memory --workspace "D:\Projects\my_app"
launch_agent.bat --fresh --no-memory --workspace "D:\Projects\my_app"

REM Saved routines (explicit launch only; never widens permissions)
python core\main.py --list-routines
launch_agent.bat --run-routine <name>
```

## Hotkeys

Configured via `HOTKEY_*` constants at the top of `ahk\bridge.ahk`:

| Hotkey | Constant | Default | Action |
| :--- | :--- | :--- | :--- |
| **`Ctrl+Alt+S`** | `HOTKEY_TRIGGER` | `^!s` | Captures active window title/process/regex match (`enter_context`) and triggers/resumes capture. |
| **`Ctrl+Alt+C`** | `HOTKEY_CALIBRATE` | `^!c` | Dynamic `2 + click_point` calibration wizard (chat input, idle Stop/Send pixel, then each `click_point` step). |
| **`Ctrl+Alt+M`** | `HOTKEY_MANUAL` | `^!m` | Manual clipboard rescue — writes clipboard to `ipc\incoming.json`, cancels in-flight capture if busy, and emits `manual_capture`. |
| **`Ctrl+Alt+R`** | `HOTKEY_RESTART` | `^!r` | Writes `restart` event, creates `state\ahk_restart.flag`, and reloads AHK (runner reattaches within 5 seconds). |
| **`Ctrl+Alt+Q`** | `HOTKEY_QUIT` | `^!q` | Removes `state\ahk_restart.flag`, writes `quit` event, and exits AHK. |

## State Machine

| State | Behavior |
| :--- | :--- |
| `enter` | Waits for `Ctrl+Alt+S` (or GUI **Start** auto-trigger), `Ctrl+Alt+M`, or `quit`/`restart`. |
| `prepare` | Builds `ipc\outgoing.txt` (includes `ipc\prompt_init.txt` + `ipc\task.txt` + optional memory/skill/workflow addendum on `first_run`, or pending `tool_results` afterward). |
| `send_capture` | In normal mode, sends `send_and_capture` via `ipc\status.json` and waits for `capture_done`, failure, or `manual_capture`. In Manual Mode, checks `orchestrator.semi_manual` (if calibrated, sends `paste_only`, `send_only`, or `send_and_capture`; otherwise auto-copies `ipc\outgoing.txt` and parks in `blocked_waiting` with `manual_mode_outgoing_ready`). |
| `process` | Parses and validates `ipc\incoming.json`, enforces `max_tool_calls_per_turn`, dispatches tools, and applies `max_turns` (unless `limits.ignore_max_turns` is `true`) and error circuit breakers. |
| `blocked_waiting` | Waits for user input (`ask_user`), manual clipboard capture (`manual_mode_outgoing_ready` / `manual_mode_post_copy`), or a resume trigger (`Ctrl+Alt+S` / `Ctrl+Alt+M`). Resuming from either manual wait reason via `manual_capture` does not increment `turn`. |
| `blocked_suspended` | Circuit-breaker pause (timeout, repeated capture/parse failures, or exceeded error/tool limits). Press `Ctrl+Alt+S` to retry or `Ctrl+Alt+M` to supply a reply manually. |
| `exit` | Saves `state\session.json`. In **CLI mode** (`quit_ahk_on_exit=None`), sends `quit_ahk` if `ahk.quit_ahk_on_finish` is `true`. In **GUI mode** (single runs and queued tasks), `quit_ahk_on_exit=False` is hardcoded, keeping AHK running until the GUI closes. |

## Tool Protocol and Available Tools

The model must reply with **one** valid JSON object inside a ```` ```json ```` code fence:

```json
{
  "protocol_version": 1,
  "thought": "brief plan",
  "calls": [
    { "id": "c1", "tool": "list_dir", "args": { "path": "." } }
  ]
}
```

| Tool | Purpose |
| :--- | :--- |
| `list_dir` | Lists files/folders inside the workspace (relative path, capped by `max_list_entries`). |
| `search_files` | Case-insensitive text search across workspace files (skips binaries / large files, capped by `max_search_results`). |
| `read_file` | Reads line ranges (`start_line`, `end_line`) from text files, plus optional read-only `.docx` / `.pdf` extraction when `python-docx` / `pypdf` are installed. |
| `write_file` | Creates or overwrites a file atomically inside the workspace (LF endings; CRLF for `.bat`/`.cmd`). |
| `replace_in_file` | Replaces an exact unique snippet inside an existing workspace file. |
| `run_command` | Runs a shell command with `cwd` inside the workspace and returns `exit_code`, `stdout`, and `stderr` (clipped to `output_tail_chars`). |
| `ask_user` | Pauses in `blocked_waiting` to ask a question or present a plan for approval (`[y]` / `[e]` / `[n]`). |
| `finish` | Completes the run with a final summary message. |

### Workflows (`--workflow ask|plan|do`)

Orthogonal to `--mode` (defaults to `do`):

- **`ask`:** Forces `read_only` permissions and asks the model to inspect files with `list_dir` / `search_files` / `read_file`, cite relative filenames + line numbers, and call `finish`.
- **`plan`:** Starts `read_only` and requests a structured plan via `ask_user`. Approving (`[y]`) transitions automatically to `do` under your chosen `--mode` (`guarded` or `auto`) without restarting; declining (`[e]`) sends feedback back and keeps the session in `plan` (`read_only`).
- **`do`:** Standard execution using the chosen `--mode` preset.

### Built-In Skills (`--skill <name>`)

Declarative skills live under `skills/<name>/` with two files only (`skill.json` and `prompt.md`, no executable code). Before starting, NoKeyAgent prints what the skill can read/write and whether it uses commands; when `--mode` is omitted, it tightens overly permissive presets without silently upgrading stricter presets like `read_only`.

| Skill | Default Workflow | Recommended Preset | Needs Commands | Description |
| :--- | :--- | :--- | :---: | :--- |
| `debug_project` | `plan` | `guarded` | Yes | Inspect code, reproduce or locate errors, propose minimal edits, and run tests. |
| `draft_from_notes` | `plan` | `guarded` | No | Read selected notes or docs and draft a new report, checklist, or brief. |
| `folder_brief` | `ask` | `read_only` | No | Inspect a folder and produce a cited read-only summary. |
| `tidy_folder_plan` | `plan` | `guarded` | Yes | Propose a folder organization or rename plan before making any changes. |

## Configuration

### `config/settings.json`

All editable settings live in `config\settings.json` (most can also be edited in **Settings -> Open Settings...** in the GUI). Excerpt showing the actual keys on disk:

```json
{
  "paths": {
    "base_dir": ".",
    "workspace_root": "workspace",
    "ipc_dir": "ipc",
    "state_dir": "state",
    "log_file": "logs/agent.log"
  },
  "profile": "gemini_firefox",
  "permissions": {
    "preset": "auto",
    "tools": {
      "list_dir": "allow",
      "search_files": "allow",
      "read_file": "allow",
      "write_file": "allow",
      "replace_in_file": "allow",
      "run_command": "allow",
      "ask_user": "allow",
      "finish": "allow"
    }
  },
  "limits": {
    "max_turns": 25,
    "ignore_max_turns": false,
    "max_consecutive_errors": 3,
    "max_tool_calls_per_turn": 20,
    "command_timeout_sec": 30,
    "max_read_bytes": 200000,
    "max_read_lines": 400,
    "max_list_entries": 200,
    "max_search_results": 50,
    "output_tail_chars": 4000
  },
  "memory": {
    "use_memory": false,
    "max_chars": 2000
  },
  "history": {
    "max_runs_kept": 20
  },
  "orchestrator": {
    "poll_interval_ms": 250,
    "capture_timeout_sec": 240,
    "needs_attention_failures": 2,
    "auto_exit_on_finish": true
  },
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
  },
  "enter": {
    "keyword_regex": "(?i)(error|exception|failed|bug|todo|task|untitled|blender|vscode|cmd|powershell)",
    "capture_selection": false
  }
}
```

Key notes:
- **Why `"profile": "gemini_firefox"` while `DEFAULT_MODEL_ID = "gemini"`:** `config\settings.json` retains `"gemini_firefox"` for backward compatibility. `core\profiles.py` defines `DEFAULT_MODEL_ID = "gemini"` and `LEGACY_ALIAS_MAP = {"gemini_firefox": "gemini"}`, resolving `gemini_firefox` to `gemini` and checking legacy `state\ahk_calibration.json` as a fallback.
- **Optional `orchestrator` code defaults (not currently in `config\settings.json` on disk):** `semi_manual` (default `false`) and `semi_manual_action` (default `"paste_only"`; valid values: `"paste_only"`, `"paste_and_send"`, `"full_cycle"`). Saving settings from the GUI writes these keys into `config\settings.json`.
- **`limits.ignore_max_turns`:** Defaults to `false`. When `true` (or when **Ignore Max Turns** is checked in **Settings -> Basic -> Limits & Memory**), `max_turns` enforcement is bypassed and the `Max Turns` field is disabled until turned back off.
- **`ahk.quit_ahk_on_finish`:** Controls CLI exit only (`core\main.py` leaves `quit_ahk_on_exit=None`). GUI single runs and queued tasks pass `quit_ahk_on_exit=False`.
- **`ahk.fixed_delay_ms`:** Cancelable wait duration (`SleepCancelable`, default `5000` ms) used when `stop_detect_mode` is `fixed_delay`.

### Permission Presets

| Preset | Behavior |
| :--- | :--- |
| `auto` | Allows all tools automatically (default in `config\settings.json`). |
| `guarded` | Allows read-only tools automatically; prompts before `write_file`, `replace_in_file`, and `run_command`. |
| `read_only` | Allows read-only tools; denies `write_file`, `replace_in_file`, and `run_command`. |

### Model Templates & `copy_steps`

Built-in templates in `ahk\profiles\`:

| Model ID | Copy Steps | Calibration Steps | Status |
| :--- | :--- | :---: | :--- |
| `gemini` | `key_repeat` (`Shift+Tab` x3, 120 ms) -> `hotkey` (`Enter`) | 2 | Default, live-tested (Firefox) |
| `gemini_click` | `click_point` (`scroll_bottom`) -> `wait` (2000 ms) -> `click_point` (`copy_button`) | 4 | Template (needs calibration) |
| `chatgpt` | `click_point` (`scroll_bottom`) -> `wait` (2000 ms) -> `click_point` (`copy_button`) | 4 | Template (needs calibration) |
| `copilot` | `click_point` (`scroll_bottom`) -> `wait` (2000 ms) -> `click_point` (`copy_button`) | 4 | Template (needs calibration) |
| `duck_ai` | `hotkey` (`Ctrl+Shift+C`) | 2 | Template (needs calibration) |
| `gemini_firefox` | Legacy alias -> `gemini` | 2 | Legacy alias |

Supported `copy_steps` step types and validation caps (`core\profiles.py`):
- **`click_point`:** `{ "type": "click_point", "id": "...", "label": "..." }` — adds a `Ctrl+Alt+C` calibration prompt.
- **`wait`:** `{ "type": "wait", "duration_ms": 2000 }` — `0` to `30000` ms (`MAX_WAIT_MS = 30000`).
- **`key_repeat`:** `{ "type": "key_repeat", "modifiers": [...], "key": "Tab", "count": 3, "step_delay_ms": 120 }` — `count` `1` to `50` (`MAX_KEY_REPEAT_COUNT = 50`), `step_delay_ms` `0` to `2000` ms (`MAX_STEP_DELAY_MS = 2000`).
- **`hotkey`:** `{ "type": "hotkey", "modifiers": [...], "key": "Enter" }` — `key` must be a lowercase letter `a`-`z` or one of `Enter`, `Space`, `Escape`, `Tab`.

User overrides and custom models are saved under `state\models\<model_id>.json` (gitignored); built-in JSON files under `ahk\profiles\` are never overwritten.

### Manual Mode & Semi-Manual Mode

- **Full Manual Mode (`Manual Mode` checkbox checked, `semi_manual` off or model uncalibrated):** `ipc\outgoing.txt` is auto-copied to your clipboard and the run pauses in `blocked_waiting` (`manual_mode_outgoing_ready`). Paste into your chat, copy the reply, and press **`Ctrl+Alt+M`** or click **Manual Capture**. Toggling **Manual Mode** immediately exports `state\ahk_runtime.json`.
- **Semi-Manual Mode (`orchestrator.semi_manual: true` when calibrated):** Mapped in `core\state_machine.py` from `orchestrator.semi_manual_action`:
  - `paste_only` -> `paste_only` (pastes outgoing text, waits for manual send + `Ctrl+Alt+M`)
  - `paste_and_send` -> `send_only` (pastes and sends, waits for manual copy + `Ctrl+Alt+M`, parked in `manual_mode_outgoing_ready`)
  - `full_cycle` -> `send_and_capture` (automates full send/wait/copy; if paused post-copy in Manual Mode, parks in `manual_mode_post_copy`)
- If Semi-Manual Mode is enabled while uncalibrated, it logs a warning and falls back to full Manual Mode.

## Desktop GUI

Launch with:

```bat
launch_agent.bat --gui
```

- **Top Setup strip & task box:** Workspace (`Browse...`, `Default`), health badge, `Workflow` (`Ask`, `Plan`, `Do`), `Permissions` (`auto`, `guarded`, `read_only`), optional `Skill`, task text (with **`Pop Out`**), **`Start`**, **`Stop`**, **`Manual Capture`**, **`Copy Outgoing`**, **`Reset Turns`**, **`Clear Task.txt`**, and unchecked-by-default **`Manual Mode`**. Delayed hover tooltips explain controls across the window and Settings dialog.
  - **`Start`** auto-writes `ipc\ahk_event.json` (`trigger`) when calibrated and starts with `gui_mode=True`, `suppress_tooltips=True`, and `quit_ahk_on_exit=False`.
  - **`Manual Capture`** validates/caches the clipboard first and works from both running and idle states (cold-starting directly into `process` with `auto_trigger=False` if idle, warning if no `{` is found).
  - **`Reset Turns`** calls `reset_turns()` (`turn = 0` only; does not delete `state\session.json` or reset `first_run`).
- **Menu bar:**
  - **`File`:** `Open Outgoing File`, `Open Logs`, `Exit`.
  - **`Settings`:** `Open Settings...`, `Calibrate Target Window...`.
  - **`Tools`:** `Undo Last Run`, `History`, `Run Doctor`.
- **4 main tabs:**
  1. **`Live Run View`:**
     - **Task Queue** (persisted in `state\task_queue.json`; each queued task deletes `state\session.json` to start fresh, injects `"Previous task is finished; treat this as a new standalone task."` on task 2+, and uses `quit_ahk_on_exit=False`, writing `command="notify"` on queue stop/completion). Controls: **`Add`**, **`Edit`** (also double-click row), **`Remove`**, **`Up`**, **`Down`**, **`Clear Done`**, **`Clear`**, **`Auto-advance`** (default on), **`Pause after current`**, **`Run Queue`**, plus failure/pause banner buttons **`Retry`**, **`Skip`**, and **`Stop Queue`**.
     - **Current Plan / Step** (with **`Pop Out`** button).
     - **Log Output** (with **`Pop Out`** button; receives routed `[AHK]` notices).
  2. **`Outgoing`:** Auto-refreshing preview of `ipc\outgoing.txt` with turn/char/timestamp header and buttons **`Copy Outgoing`**, **`Open File`**, **`Refresh`**, and **`Pop Out`**.
  3. **`Project Memory`:** View, edit, and save workspace-specific Markdown notes under `state\memory\` (with **`Pop Out`**).
  4. **`Saved Routines`:** Buttons **`Run Selected Routine`** (also double-click row), **`Load Into Setup`**, **`Save Current As Routine...`**, **`Delete Selected`**, and **`Refresh`**.
- **Singleton non-modal `NoKeyAgent Settings` dialog (`Settings -> Open Settings...`):**
  - **`Basic` tab:** **Model & Navigation** (model selector, **`Apply & Reload Bridge`**, **`New Model...`**, **`Test Copy`**, **`Refresh`**, **`Display Name:`**, **`Window Title Hint:`**, **`Stop Detect Mode:`**, **`Send Method:`**, conditional **`Fixed Delay (s):`** shown when `Stop Detect Mode` is `fixed_delay` and saved to `ahk.fixed_delay_ms`, **`Focus chat input box before executing copy steps`**, visual **`Copy Steps Pipeline`** builder, **`How to Find Copy Steps...`**, **`Advanced JSON`** toggle with **`Pop Out`**, **`Save Changes`**, **`Reset / Delete Override`**; **`Test Copy`** previews up to **300 chars** in the GUI / **400 chars** from AHK and restores the prior clipboard unless cancelled), **Permissions & Safety** (preset + per-tool overrides), and **Limits & Memory** (including **`Ignore Max Turns`**, default Project Memory toggle, Memory Max Chars, and History Max Runs Kept).
  - **`Advanced` tab:** **Orchestrator** (`poll_interval_ms`, `capture_timeout_sec`, `needs_attention_failures`, `Auto-exit on finish` for CLI, `Semi-manual mode (when calibrated)` + `Action` dropdown), **AHK Timing** (including `fixed_delay_ms` and CLI `Quit AHK on finish`), **Enter Trigger** (`Keyword Regex`, `Capture selection on Enter`), and **Paths (Read-Only)** (`paths.*`).
  - **Shared Footer (`config\settings.json`):** **`Save Settings`**, **`Reload from Disk`**, **`Reset Settings to Defaults`**, and **`Close`**.
- **Bottom Quick Actions bar:** **`Undo Last Run`**, **`History`**, **`Open Logs`**, **`Run Doctor`**, and **`Calibrate...`**.
- **Closing the GUI (`_on_close`):** Destroys child pop-out/Settings windows and calls `controller.shutdown(timeout=3.0)` to stop any active worker cleanly; once Python exits, the runner/owner-PID watchdog terminates `bridge.ahk`.

## Process Supervision and IPC Protocol

### `ahk_python_runner.ps1` Supervision & Heartbeat Watchdog

- **`ahk_python_runner.ps1`:** Launches Python first, starts `ahk\bridge.ahk --owner-pid=<py_pid>`, removes stale `state\orchestrator.heartbeat` and `state\ahk_restart.flag` on startup/exit, reattaches to a restarted AHK process within **5 seconds** if `state\ahk_restart.flag` exists (from `Ctrl+Alt+R`), and terminates both processes cleanly on exit.
- **Heartbeat & watchdog:** `core\main.py` updates `state\orchestrator.heartbeat` every **2 seconds** (`_start_heartbeat_thread`). `ahk\bridge.ahk` checks `--owner-pid` every **1.5 seconds** and exits automatically if the owner PID dies or if `state\orchestrator.heartbeat` is stale by **greater than 8 seconds** (after a **10-second** startup grace period).

### Tooltip Suppression & `last_notice` Routing

When the GUI starts a run with `gui_mode=True` and `suppress_tooltips=True`, those flags are exported to `state\ahk_runtime.json`. In `ahk\bridge.ahk`, `ShowTip(text, ms, allowInGui)` checks `(!allowInGui && (gSuppressTooltips || gGuiMode))`: non-calibration notices are suppressed from screen tooltips and written via `RecordLastNotice(text)` to `ipc\status.json` `last_notice`. The GUI polls `last_notice` every **2 seconds** (`_poll_bridge_notice`) and displays new messages in the status bar and `[AHK]` log output. Active `Ctrl+Alt+C` step prompts pass `allowInGui = true` and `ms = 0`, so they remain visible until the next step.

### `ipc/status.json` Schema

Written atomically by both Python and AHK:
- Core fields: `state`, `turn`, `command`, `command_id`, `message`, `health`, `health_detail`, `consecutive_failures`, `updated_at`, `source`.
- Optional `last_notice` (written by AHK `RecordLastNotice`): `{ "id": <int>, "message": "...", "timestamp": "yyyy-MM-ddTHH:mm:ss" }`.
- Optional `test_copy_result` (written by AHK `WriteTestCopyStatus`): `{ "ok": <bool>, "char_count": <int>, "preview": "<up to 400 chars>", "error": "...", "timestamp": "yyyy-MM-ddTHH:mm:ss" }`.

### `ipc/ahk_event.json` Events

Written atomically by AHK hotkeys (or GUI **Start** / **Manual Capture**):
- **`trigger`:** `{ "event": "trigger", "hwnd": <int>, "title": "...", "process": "...", "keyword_match": "...", "timestamp": "..." }`
- **`manual_capture` / `restart` / `quit`:** `{ "event": "<name>", "timestamp": "..." }`

## Running Tests

Run the full unit test suite (16 test modules under `tests/`) from the repository root:

```bat
python -m unittest discover -s tests
```

## Troubleshooting

- **"Could not find AutoHotkey64.exe" / "Could not find python.exe":** Create `local_paths.bat` pointing to the full `.exe` paths, or add the install folders (without `.exe`) to Windows `PATH` and open a new `cmd` window.
- **AHK says uncalibrated or cannot find chat window:** Re-run `Ctrl+Alt+C` over the visible chat tab for the active model (2 steps for keyboard models, 4 steps for click models). Ensure the chat tab is active in its browser window.
- **Stuck waiting for generation to finish:** Check **Stop Detect Mode** (`match_idle` vs `fixed_delay`) and `color_tolerance` (`18` default) or set **Fixed Delay (s)** (`ahk.fixed_delay_ms`, default `5000` ms) in **Settings**. For immediate rescue, copy the reply manually and press `Ctrl+Alt+M`.
- **Copy step captures wrong text or misses the fence:** Test with **Settings -> Basic -> Model & Navigation -> Test Copy**. Check `Focus chat input box before executing copy steps` and confirm `ipc\prompt_init.txt` asks for a single fenced `json` code block.
- **Run hits `max_turns` unexpectedly:** Start a fresh run (`--fresh`), raise `limits.max_turns`, or check **Ignore Max Turns** (`limits.ignore_max_turns`) in **Settings -> Basic -> Limits & Memory**.
- **GUI shows no tooltips during a run:** Expected — non-calibration AHK notices are routed into the status bar and `[AHK]` log output via `last_notice`. Run `python core\main.py --doctor` if health stays degraded.
- **Bridge exits automatically after starting manually:** Remember `ahk_python_runner.ps1` manages `--owner-pid` and `core\main.py` updates `state\orchestrator.heartbeat`; ensure Python is running.

## Publishing to GitHub

`.gitignore` ignores **untracked** runtime files (`state/session.json`, `state/ahk_calibration.json`, `state/ahk_runtime.json`, `state/ahk_restart.flag`, `state/orchestrator.heartbeat`, `state/task_queue.json`, `state/calibrations/`, `state/models/`, `state/backups/`, `state/history/`, `state/memory/`, `state/routines/`, `logs/*.log`, `ipc/outgoing.txt`, `ipc/incoming.json`, `ipc/status.json`, `ipc/ahk_event.json`, `workspace/*`, `local_paths.bat`, `__pycache__/`, `*.pyc`, `*.tmp`).

**Important — tracked runtime files:** `.gitignore` does **not** untrack files that were already committed. In this repository snapshot:
- `ipc/incoming.json`, `ipc/outgoing.txt`, `ipc/status.json`, `logs/agent.log`, `state/session.json`, and `state/ahk_calibration.json` are already tracked in Git even though they are listed in `.gitignore` (`git status --short` currently shows modifications/deletion on the first five).
- `ipc/task.txt` is **not** listed in `.gitignore` (and `ipc/prompt_init.txt` is intentionally tracked).

If you want to stop tracking runtime artifacts before publishing without deleting your local copies, untrack them explicitly:

```bat
git rm --cached ipc/incoming.json ipc/outgoing.txt ipc/status.json logs/agent.log state/session.json state/ahk_calibration.json
```

Review `git status` and ensure no personal paths, logs, tokens, or workspace files remain staged before pushing.

## Safety Notes

- **Real command execution:** `run_command` executes shell commands under your Windows user account. Keep `guarded` or `read_only` enabled unless you fully trust the task and target workspace.
- **Separate NoKeyAgent from target projects:** Point `--workspace` to the project folder rather than placing the repository inside it (and vice versa). Do not point `--workspace` at system folders or sensitive personal directories.
- **External chat privacy:** Any file content, command output, or project memory read by tools is sent through `ipc\outgoing.txt` into the web AI chat UI you use.
- **Undo limits:** `--undo-last` / `--undo-run` restores tracked file edits from `state\backups\` and deletes unmodified created files, but it cannot revert side effects of arbitrary shell commands (e.g., network requests, deletions outside `write_file`/`replace_in_file`, or package installations).
