from __future__ import annotations

import argparse
import sys
import threading
import time
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.history import (
    find_last_modifying_run,
    format_runs_table,
    list_runs,
    undo_run,
)
from core.memory import (
    clear_memory,
    edit_memory_interactive,
    get_memory_path,
    parse_memory_config,
    read_memory,
)
from core.permissions import VALID_PRESETS
from core.routines import (
    RoutineError,
    format_routine_summary,
    format_routines_table,
    list_routines,
    load_routine,
    resolve_routine_preset,
)
from core.sanitizer import atomic_write_text, safe_read_json
from core.skills import (
    DEFAULT_SKILLS_DIR,
    SkillError,
    format_skills_table,
    list_skills,
    load_skill,
)
from core.state_machine import (
    AgentStateMachine,
    VALID_WORKFLOWS,
    validate_workspace_path,
)


class _TrackWorkflowAction(argparse.Action):
    """Store workflow value and mark that --workflow was explicitly provided."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        setattr(namespace, self.dest, values)
        setattr(namespace, "_workflow_explicit", True)


def resolve_state_dir(settings: dict[str, Any], repo_root: Path = BASE_DIR) -> Path:
    """Resolve state_dir using the same base_dir logic as AgentStateMachine."""
    paths = settings.get("paths", {})
    raw_base = Path(paths.get("base_dir", "."))
    base_dir = raw_base if raw_base.is_absolute() else (repo_root / raw_base).resolve()
    raw_state = Path(paths.get("state_dir", "state"))
    return raw_state if raw_state.is_absolute() else (base_dir / raw_state).resolve()


def resolve_workspace_root(
    settings: dict[str, Any],
    workspace_override: Path | str | None = None,
    repo_root: Path = BASE_DIR,
) -> Path:
    """Resolve workspace root using the same rules as AgentStateMachine."""
    if workspace_override is not None and str(workspace_override).strip():
        return validate_workspace_path(workspace_override, repo_root, must_exist=True)
    paths = settings.get("paths", {})
    raw_base = Path(paths.get("base_dir", "."))
    base_dir = raw_base if raw_base.is_absolute() else (repo_root / raw_base).resolve()
    raw_ws = Path(paths.get("workspace_root", "workspace"))
    return raw_ws if raw_ws.is_absolute() else (base_dir / raw_ws).resolve()


def _print_undo_report(report: dict[str, Any]) -> None:
    run_id = report.get("run_id", "")
    dry_run = bool(report.get("dry_run", False))
    if not report.get("ok") and report.get("error"):
        print(f"ERROR: {report['error']}", file=sys.stderr)
        return

    header = f"Undo dry-run for {run_id}" if dry_run else f"Undo complete for {run_id}"
    print(header)
    ws = report.get("workspace_root", "")
    if ws:
        print(f"Workspace: {ws}")

    def show_section(title: str, items: list[str]) -> None:
        if not items:
            return
        print(f"{title} ({len(items)}):")
        for item in items:
            print(f"  - {item}")

    if dry_run:
        show_section("Would restore", report.get("would_restore", []))
        show_section("Would delete (newly created)", report.get("would_delete", []))
    else:
        show_section("Restored", report.get("restored", []))
        show_section("Deleted (newly created)", report.get("deleted", []))

    show_section("Skipped (modified after creation)", report.get("skipped_modified", []))
    show_section("Already missing", report.get("already_missing", []))

    for warn in report.get("warnings", []):
        print(f"WARNING: {warn}", file=sys.stderr)
    for err in report.get("errors", []):
        print(f"ERROR: {err}", file=sys.stderr)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="NoKeyAgent local Python orchestrator for web AI tool loops."
    )
    parser.add_argument(
        "--workspace",
        default=None,
        metavar="PATH",
        help=(
            "Use an existing directory on disk as the sandboxed workspace root "
            "instead of the default workspace/ directory."
        ),
    )
    parser.add_argument(
        "--mode",
        choices=VALID_PRESETS,
        default=None,
        help=(
            "Permission preset for this run: auto (no prompts), guarded "
            "(prompt before writes/commands), or read_only (deny writes/commands). "
            "Overrides permissions.preset in config/settings.json."
        ),
    )
    parser.add_argument(
        "--workflow",
        choices=VALID_WORKFLOWS,
        default="do",
        action=_TrackWorkflowAction,
        help=(
            "Workflow mode (orthogonal to --mode): ask (read-only Q&A), plan "
            "(read-only until plan approved via console, then switches to do under --mode), "
            "or do (standard execution, default)."
        ),
    )
    parser.add_argument(
        "--skill",
        default=None,
        metavar="NAME",
        help="Load a declarative built-in skill from skills/<NAME>/ before starting the run.",
    )
    mem_toggle = parser.add_mutually_exclusive_group()
    mem_toggle.add_argument(
        "--use-memory",
        action="store_true",
        help="Opt in to injecting capped project memory notes into the initial prompt for this run.",
    )
    mem_toggle.add_argument(
        "--no-memory",
        action="store_true",
        help="Disable project memory injection for this run even if enabled in settings.",
    )
    history_group = parser.add_mutually_exclusive_group()
    history_group.add_argument(
        "--gui",
        action="store_true",
        help="Launch the lightweight tkinter desktop control window.",
    )
    history_group.add_argument(
        "--doctor",
        action="store_true",
        help="Run local environment, config, profile, calibration, and IPC diagnostics and exit.",
    )
    history_group.add_argument(
        "--list-skills",
        action="store_true",
        help="List available declarative skills under skills/ and exit.",
    )
    history_group.add_argument(
        "--list-runs",
        action="store_true",
        help="List recent runs recorded in state/backups/ and state/history/.",
    )
    history_group.add_argument(
        "--undo-run",
        default=None,
        metavar="RUN_ID",
        help="Restore pre-edit backups and remove unmodified created files from the specified run.",
    )
    history_group.add_argument(
        "--undo-last",
        action="store_true",
        help="Undo the most recent run with backups that modified files.",
    )
    history_group.add_argument(
        "--show-memory",
        action="store_true",
        help="Print saved editable Markdown project memory for the target workspace and exit.",
    )
    history_group.add_argument(
        "--edit-memory",
        action="store_true",
        help="Edit project memory notes under state/memory/<hash>.md for the target workspace and exit.",
    )
    history_group.add_argument(
        "--clear-memory",
        action="store_true",
        help="Delete saved project memory notes for the target workspace and exit.",
    )
    history_group.add_argument(
        "--list-routines",
        action="store_true",
        help="List saved manual routines under state/routines/*.json and exit.",
    )
    history_group.add_argument(
        "--run-routine",
        default=None,
        metavar="NAME",
        help="Load and run a saved routine from state/routines/<NAME>.json respecting its permission preset.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview what --undo-run or --undo-last would restore/delete without modifying disk.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Allow --undo-run / --undo-last to delete newly created files even if modified later.",
    )
    parser.add_argument(
        "--model",
        default=None,
        metavar="MODEL_ID",
        help="Override the active model template for this run (e.g., gemini, chatgpt, copilot, duck_ai).",
    )
    return parser


def _start_heartbeat_thread(
    heartbeat_path: Path | str,
    stop_event: threading.Event,
    interval_sec: float = 2.0,
) -> threading.Thread:
    hb = Path(heartbeat_path)
    hb.parent.mkdir(parents=True, exist_ok=True)

    def _write_beat() -> None:
        try:
            atomic_write_text(hb, f"{time.time():.3f}\n")
        except OSError:
            pass

    _write_beat()

    def _loop() -> None:
        while not stop_event.wait(interval_sec):
            _write_beat()
        try:
            hb.unlink(missing_ok=True)
        except OSError:
            pass

    t = threading.Thread(target=_loop, name="orchestrator-heartbeat", daemon=True)
    t.start()
    return t


def _stop_heartbeat_thread(
    heartbeat_path: Path | str,
    stop_event: threading.Event,
    thread: threading.Thread,
    timeout_sec: float = 2.0,
) -> None:
    stop_event.set()
    thread.join(timeout=timeout_sec)
    try:
        Path(heartbeat_path).unlink(missing_ok=True)
    except OSError:
        pass


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    args = build_arg_parser().parse_args(argv)

    if args.doctor:
        if args.skill is not None:
            print("ERROR: --doctor cannot be combined with --skill.", file=sys.stderr)
            return 1
        if args.dry_run or args.force:
            print("ERROR: --dry-run and --force require --undo-run or --undo-last.", file=sys.stderr)
            return 1
        from core.doctor import run_doctor

        report = run_doctor(BASE_DIR, workspace_override=args.workspace)
        print(report.format_report())
        return report.exit_code

    settings_path = BASE_DIR / "config" / "settings.json"
    try:
        settings = safe_read_json(settings_path, default=None)
    except (ValueError, OSError) as exc:
        print(f"ERROR: Could not read valid JSON from {settings_path}: {exc}", file=sys.stderr)
        return 1
    if not isinstance(settings, dict):
        print(f"ERROR: Could not read valid JSON from {settings_path}", file=sys.stderr)
        return 1

    if args.list_skills:
        if args.skill is not None:
            print("ERROR: --list-skills cannot be combined with --skill.", file=sys.stderr)
            return 1
        if args.dry_run or args.force:
            print("ERROR: --dry-run and --force require --undo-run or --undo-last.", file=sys.stderr)
            return 1
        try:
            skills = list_skills(DEFAULT_SKILLS_DIR)
        except SkillError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(format_skills_table(skills))
        return 0

    if args.list_runs:
        state_dir = resolve_state_dir(settings)
        print(format_runs_table(list_runs(state_dir)))
        return 0

    if args.undo_run is not None or args.undo_last:
        state_dir = resolve_state_dir(settings)
        if args.undo_last:
            target_id = find_last_modifying_run(state_dir)
            if not target_id:
                print("No undoable run with modified files found.", file=sys.stderr)
                return 1
        else:
            target_id = args.undo_run
        try:
            report = undo_run(
                state_dir,
                target_id,
                dry_run=args.dry_run,
                force=args.force,
            )
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        _print_undo_report(report)
        return 0 if report.get("ok") else 1

    if args.dry_run or args.force:
        print("ERROR: --dry-run and --force require --undo-run or --undo-last.", file=sys.stderr)
        return 1

    if args.show_memory or args.edit_memory or args.clear_memory:
        if args.skill is not None:
            print("ERROR: Memory commands cannot be combined with --skill.", file=sys.stderr)
            return 1
        if args.use_memory or args.no_memory:
            print("ERROR: --use-memory / --no-memory apply only to agent runs or --gui.", file=sys.stderr)
            return 1
        state_dir = resolve_state_dir(settings)
        try:
            ws_root = resolve_workspace_root(settings, workspace_override=args.workspace)
            mem_path = get_memory_path(state_dir, ws_root)
            if args.show_memory:
                _, max_chars = parse_memory_config(settings.get("memory"))
                notes = read_memory(state_dir, ws_root)
                print(f"Workspace: {ws_root}")
                print(f"Memory file: {mem_path}")
                print(f"Prompt cap: {max_chars} chars")
                if notes.strip():
                    print(f"Length: {len(notes.strip())} chars")
                    print("---")
                    print(notes.rstrip("\n"))
                else:
                    print("(No project memory saved for this workspace.)")
                return 0
            if args.edit_memory:
                saved_path = edit_memory_interactive(state_dir, ws_root)
                print(f"Saved project memory: {saved_path}")
                return 0
            removed = clear_memory(state_dir, ws_root)
            if removed:
                print(f"Cleared project memory: {mem_path}")
            else:
                print(f"No project memory file found to clear: {mem_path}")
            return 0
        except (ValueError, OSError, RuntimeError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    if args.list_routines:
        if args.skill is not None:
            print("ERROR: --list-routines cannot be combined with --skill.", file=sys.stderr)
            return 1
        if args.use_memory or args.no_memory:
            print("ERROR: --use-memory / --no-memory apply only to agent runs or --gui.", file=sys.stderr)
            return 1
        state_dir = resolve_state_dir(settings)
        try:
            routines = list_routines(state_dir)
        except RoutineError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(format_routines_table(routines))
        return 0

    use_memory_override: bool | None = None
    if args.use_memory:
        use_memory_override = True
    elif args.no_memory:
        use_memory_override = False

    if args.run_routine is not None:
        state_dir = resolve_state_dir(settings)
        try:
            routine = load_routine(state_dir, args.run_routine)
            ws_override = (
                args.workspace
                if args.workspace is not None
                else (routine.workspace or None)
            )
            workflow_override = (
                args.workflow
                if getattr(args, "_workflow_explicit", False)
                else routine.workflow
            )
            effective_mode, mode_note = resolve_routine_preset(
                routine.preset,
                mode_override=args.mode,
            )
            skill_name = args.skill if args.skill is not None else routine.skill
            selected_skill = (
                load_skill(skill_name, skills_dir=DEFAULT_SKILLS_DIR)
                if skill_name is not None
                else None
            )
            eff_mem_override = (
                use_memory_override
                if use_memory_override is not None
                else (True if routine.use_memory else None)
            )
            machine = AgentStateMachine(
                settings,
                workspace_override=ws_override,
                mode_override=effective_mode,
                workflow_override=workflow_override,
                skill=selected_skill,
                use_memory_override=eff_mem_override,
                model_override=(
                    args.model
                    if args.model is not None
                    else (routine.model or None)
                ),
            )
        except (RoutineError, SkillError, ValueError, OSError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

        atomic_write_text(machine.task_path, routine.task_template + "\n")
        if mode_note:
            stream = sys.stderr if mode_note.startswith("WARNING:") else sys.stdout
            print(mode_note, file=stream, flush=True)
        print(
            format_routine_summary(
                routine,
                effective_preset=machine.permission_gate.preset,
                effective_workflow=machine.workflow,
                note=mode_note,
            ),
            flush=True,
        )
        if machine.skill is not None:
            print(machine.format_active_skill_summary(), flush=True)
        hb_state_dir = getattr(machine, "state_dir", None) or resolve_state_dir(settings)
        hb_path = hb_state_dir / "orchestrator.heartbeat"
        hb_stop = threading.Event()
        hb_thread = _start_heartbeat_thread(hb_path, hb_stop)
        try:
            machine.run()
            return 0
        except KeyboardInterrupt:
            print("\nInterrupted by user (Ctrl+C).")
            return 130
        finally:
            _stop_heartbeat_thread(hb_path, hb_stop, hb_thread)

    selected_skill = None
    if args.skill is not None:
        try:
            selected_skill = load_skill(args.skill, skills_dir=DEFAULT_SKILLS_DIR)
        except SkillError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    workflow_override = (
        args.workflow if getattr(args, "_workflow_explicit", False) else None
    )

    if args.gui:
        try:
            from core.gui import launch_gui
        except ImportError as exc:
            print(f"ERROR: Could not load GUI (tkinter required): {exc}", file=sys.stderr)
            return 1
        hb_path = resolve_state_dir(settings) / "orchestrator.heartbeat"
        hb_stop = threading.Event()
        hb_thread = _start_heartbeat_thread(hb_path, hb_stop)
        try:
            return launch_gui(
                settings,
                repo_root=BASE_DIR,
                workspace_override=args.workspace,
                mode_override=args.mode,
                workflow_override=workflow_override,
                skill_name=selected_skill.name if selected_skill is not None else None,
                use_memory_override=use_memory_override,
                model_override=args.model,
            )
        finally:
            _stop_heartbeat_thread(hb_path, hb_stop, hb_thread)

    try:
        machine = AgentStateMachine(
            settings,
            workspace_override=args.workspace,
            mode_override=args.mode,
            workflow_override=workflow_override,
            skill=selected_skill,
            use_memory_override=use_memory_override,
            model_override=args.model,
        )
    except (ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if machine.skill is not None:
        print(machine.format_active_skill_summary(), flush=True)

    hb_state_dir = getattr(machine, "state_dir", None) or resolve_state_dir(settings)
    hb_path = hb_state_dir / "orchestrator.heartbeat"
    hb_stop = threading.Event()
    hb_thread = _start_heartbeat_thread(hb_path, hb_stop)
    try:
        machine.run()
        return 0
    except KeyboardInterrupt:
        print("\nInterrupted by user (Ctrl+C).")
        return 130
    finally:
        _stop_heartbeat_thread(hb_path, hb_stop, hb_thread)


if __name__ == "__main__":
    raise SystemExit(main())
