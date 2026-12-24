# NoKeyAgent Roadmap

## Phase 8 (Implemented): Editable Project Memory & Manual Saved Routines

- **Project Memory (`core/memory.py`)**:
  - Stored per normalized workspace path hash under `state/memory/<hash>.md` (never writes hidden memory files inside user project folders).
  - Opt-in only (`memory.use_memory: false` by default in `config/settings.json`).
  - Size-capped injection (`memory.max_chars`, default `2000`) placed in the initial prompt as user-editable reference notes.
  - Managed via CLI (`--show-memory`, `--edit-memory`, `--clear-memory`, `--use-memory`, `--no-memory`) and the GUI **Project Memory** tab.
- **Manual Saved Routines (`core/routines.py`)**:
  - Reusable task recipes saved under `state/routines/*.json` (`name`, `workspace`, `workflow`, `preset`, `skill`, `task_template`, plus optional `description` and `use_memory`).
  - Launched strictly by explicit user action (`--run-routine <name>` or one click in the GUI **Saved Routines** tab).
  - Always honors the routine's permission preset and never silently widens permissions or auto-approves risky steps.

## Phase 9 (Implemented): Sequential Task Queue

- **Task Queue Model & Persistence (`core/task_queue.py`)**:
  - Schema v1 queue persisted atomically to `state/task_queue.json` (git-ignored) with CRUD, reordering, retry reset, progress formatting, and status transitions (`pending`, `running`, `done`, `paused`, `failed`, `skipped`).
- **Fresh Session Per Task & State Machine Hooks (`core/state_machine.py`)**:
  - Supports per-run `quit_ahk_on_exit`, `standalone_task_notice` (injected as `context.note` on auto-advanced task 2+), `fail_on_blocked`, and `last_run_summary`.
  - Each queued task clears `state/session.json` before starting so every task runs in a clean session.
- **Sequential Controller & GUI Panel (`core/gui.py`)**:
  - Shared workflow, workspace, permission preset, skill, and memory settings across the queue.
  - Gates `quit_ahk` until the final task finishes cleanly (or explicit user stop), supports **Auto-advance** and **Pause after current**, and surfaces **Retry / Skip / Stop** recovery banners on failed or paused tasks.
  - Automatically marks stale `running` items as `paused` on reload after an unexpected exit.

## Phase 10 (Implemented): Multi-Model Templates & Dynamic Calibration

- Built-in model templates (`gemini`, `gemini_click`, `chatgpt`, `copilot`, `duck_ai`, plus legacy `gemini_firefox` alias).
- Composable `copy_steps` pipeline (`click_point`, `wait`, `key_repeat`, `hotkey`), per-model calibrations in `state/calibrations/<model_id>.json` (legacy `state/ahk_calibration.json` fallback for `gemini`/`gemini_firefox`), and user overrides in `state/models/`.
- Dynamic `Ctrl+Alt+C` calibration wizard driven by the active model's `click_point` steps, plus `test_copy` command for live verification.

## Phase 11 (Implemented): Zero-JSON GUI Model Builder

- 4-tab desktop GUI: **Live Run View**, **Project Memory**, **Saved Routines**, and **Settings**.
- Visual **Copy Steps Pipeline** builder with add/edit/remove/reorder controls, calibration badges, and optional collapsed **Advanced JSON** escape hatch.
- Built-in walkthrough for finding copy steps on any AI chat site (including Duck.ai `Ctrl+Shift+C` focus behavior and short Turn-1 click-based Copy note).

## Phase 12 (Implemented): GUI Settings Editor, Doctor Sync & Zero-JSON Polish

- Completed the scrollable **Settings** tab with **Permissions & Safety**, **Limits & Memory**, collapsible **Advanced Timing & Paths** (read-only `paths.*`), and atomic Save / Reload / Reset footer controls.
- Synced `core/doctor.py` to validate active model resolution (`state/models/` overrides and `gemini_firefox` alias), `copy_steps` schema, and per-model calibration completeness with missing `click_point` labels.
- Synced all `launch_agent.bat` Usage lines to include `[--use-memory|--no-memory] [--run-routine <name>]`.

## Deferred: Scheduled Background Tasks

**Status:** Deferred (design note only — not implemented).

Unattended or scheduled background task execution (e.g., Windows Task Scheduler, cron-like triggers, or periodic polling loops) is intentionally deferred until all of the following prerequisites have proven rock-solid over weeks of real-world manual runs:

1. **Manual Saved Routines**: Saved routine definitions, workspace resolution, skill interaction, and preset enforcement must run reliably with no silent permission widening or broken state recovery.
2. **Global Stop / Pause Controls**: Cooperative Stop/Pause across the AHK bridge, orchestrator state machine, send/capture polling, and GUI approval modals must interrupt cleanly and leave workspaces consistent.
3. **Failure Notifications**: Unmissable alerting for `needs_attention`, `window_missing`, consecutive capture failures, circuit breaker trips, and aborted runs must be verified before anything runs unattended.

### Future Design Guardrails (when reconsidered)

- Default scheduled runs to `read_only` (or `ask` / `plan`) and never silently auto-approve writes or shell commands.
- Require a single-instance lockfile to prevent overlapping runs from fighting over the browser/clipboard/AHK bridge.
- Record explicit run outcomes and trigger visible failure notifications on timeout, abort, or error threshold.
- Keep per-routine audit logs linked to `state/history/` so every automated run remains inspectable and undoable.
