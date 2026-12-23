from __future__ import annotations

import argparse
import sys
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
from core.permissions import VALID_PRESETS
from core.sanitizer import safe_read_json
from core.skills import (
    DEFAULT_SKILLS_DIR,
    SkillError,
    format_skills_table,
    list_skills,
    load_skill,
)
from core.state_machine import AgentStateMachine, VALID_WORKFLOWS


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
    return parser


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
        return launch_gui(
            settings,
            repo_root=BASE_DIR,
            workspace_override=args.workspace,
            mode_override=args.mode,
            workflow_override=workflow_override,
            skill_name=selected_skill.name if selected_skill is not None else None,
        )

    try:
        machine = AgentStateMachine(
            settings,
            workspace_override=args.workspace,
            mode_override=args.mode,
            workflow_override=workflow_override,
            skill=selected_skill,
        )
    except (ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if machine.skill is not None:
        print(machine.format_active_skill_summary(), flush=True)

    try:
        machine.run()
        return 0
    except KeyboardInterrupt:
        print("\nInterrupted by user (Ctrl+C).")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
