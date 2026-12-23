from __future__ import annotations

import argparse
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.permissions import VALID_PRESETS
from core.sanitizer import safe_read_json
from core.state_machine import AgentStateMachine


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
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    args = build_arg_parser().parse_args(argv)

    settings_path = BASE_DIR / "config" / "settings.json"
    try:
        settings = safe_read_json(settings_path, default=None)
    except (ValueError, OSError) as exc:
        print(f"ERROR: Could not read valid JSON from {settings_path}: {exc}", file=sys.stderr)
        return 1
    if not isinstance(settings, dict):
        print(f"ERROR: Could not read valid JSON from {settings_path}", file=sys.stderr)
        return 1

    try:
        machine = AgentStateMachine(
            settings,
            workspace_override=args.workspace,
            mode_override=args.mode,
        )
    except (ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    try:
        machine.run()
        return 0
    except KeyboardInterrupt:
        print("\nInterrupted by user (Ctrl+C).")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
