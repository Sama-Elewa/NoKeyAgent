from __future__ import annotations

import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from core.sanitizer import safe_read_json
from core.state_machine import AgentStateMachine


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    settings_path = BASE_DIR / "config" / "settings.json"
    settings = safe_read_json(settings_path, default=None)
    if not isinstance(settings, dict):
        print(f"ERROR: Could not read valid JSON from {settings_path}", file=sys.stderr)
        return 1

    try:
        machine = AgentStateMachine(settings)
        machine.run()
        return 0
    except KeyboardInterrupt:
        print("\nInterrupted by user (Ctrl+C).")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())