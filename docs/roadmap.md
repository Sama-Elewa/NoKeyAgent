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
