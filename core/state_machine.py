from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from core.history import DEFAULT_MAX_RUNS_KEPT, RunHistory, format_run_summary
from core.memory import (
    format_memory_prompt_block,
    parse_memory_config,
    read_memory,
)
from core.permissions import (
    PermissionGate,
    PermissionPreview,
    normalize_approval_response,
    parse_permissions_config,
)
from core.profiles import (
    calibration_completeness,
    export_runtime_config,
    extract_click_points,
    load_effective_ahk_config,
    normalize_profile_name,
    resolve_calibration_path,
)
from core.sandbox import WorkspaceSandbox
from core.skills import (
    Skill,
    format_skill_summary,
    load_skill,
    resolve_skill_preset,
)
from core.sanitizer import (
    atomic_write_json,
    atomic_write_text,
    parse_model_json,
    safe_read_json,
    safe_read_text,
)
from core.tools import ToolDispatcher, validate_response_payload


class State(str, Enum):
    ENTER = "enter"
    READY = "ready"
    READY_SUSPENDED = "ready suspended"
    PROCESS = "process"
    BLOCKED_WAITING = "blocked waiting"
    BLOCKED_SUSPENDED = "blocked suspended"
    EXIT = "exit"


PROTECTED_REPO_DIRS = ("core", "ahk", "config", "state", "ipc", ".git")
VALID_WORKFLOWS = ("ask", "plan", "do")
VALID_HEALTH_STATES = (
    "uncalibrated",
    "window_missing",
    "ready",
    "busy",
    "needs_attention",
)
MUTATING_TOOLS = frozenset({"write_file", "replace_in_file", "run_command"})
WORKFLOW_PLACEHOLDER = "{{WORKFLOW_ADDENDUM}}"

WORKFLOW_ADDENDUMS: dict[str, str] = {
    "ask": (
        "WORKFLOW: ask (read-only)\n"
        "- Write/edit tools and run_command are disabled by policy for this run.\n"
        "- Use list_dir, search_files, and read_file to inspect files.\n"
        "- Cite exact relative filenames and line numbers for every finding.\n"
        "- Do not attempt write_file, replace_in_file, or run_command.\n"
        "- Call finish with a clear, concise answer."
    ),
    "plan": (
        "WORKFLOW: plan (read-only until approved, then transitions to do)\n"
        "- Phase 1 (read-only): inspect with list_dir, search_files, and read_file. "
        "Do not call write_file, replace_in_file, or run_command yet.\n"
        "- Submit a structured step-by-step plan via ask_user covering:\n"
        "  1. Steps (ordered)\n"
        "  2. Files to read\n"
        "  3. Files to change\n"
        "  4. Commands needed\n"
        "  5. Risks / edge cases\n"
        "- Put the full plan in ask_user.question with options [\"Approve plan\", \"Revise plan\"].\n"
        "- After approval, the orchestrator transitions automatically to 'do' under the user's chosen permission mode; "
        "if feedback is returned, revise and re-submit via ask_user."
    ),
    "do": "",
}


def normalize_workflow(raw: Any) -> str:
    """Validate and normalize workflow name ('ask' | 'plan' | 'do')."""
    if raw is None:
        return "do"
    if not isinstance(raw, str):
        raise ValueError("Workflow must be a string ('ask', 'plan', or 'do').")
    wf = raw.strip().lower()
    if wf not in VALID_WORKFLOWS:
        raise ValueError(
            f"Invalid workflow {raw!r}. Expected one of: {', '.join(VALID_WORKFLOWS)}."
        )
    return wf


def get_workflow_addendum(workflow: str) -> str:
    return WORKFLOW_ADDENDUMS.get(normalize_workflow(workflow), "")


def _build_read_only_gate(
    base_overrides: dict[str, str],
    input_fn: Callable[[str], str],
    output_fn: Callable[[str], Any],
    on_approval_request: Callable[[PermissionPreview], Any] | None = None,
) -> PermissionGate:
    ro_overrides = dict(base_overrides)
    for tool_name in MUTATING_TOOLS:
        if tool_name in ro_overrides and ro_overrides[tool_name] != "deny":
            ro_overrides[tool_name] = "deny"
    return PermissionGate(
        preset="read_only",
        overrides=ro_overrides,
        input_fn=input_fn,
        output_fn=output_fn,
        on_approval_request=on_approval_request,
    )


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _paths_overlap(a: Path, b: Path) -> bool:
    """Return True if resolved path a is equal to, inside, or contains resolved path b."""
    na = os.path.normcase(str(a))
    nb = os.path.normcase(str(b))
    try:
        common = os.path.commonpath([na, nb])
    except ValueError:
        return False
    return common == na or common == nb


def validate_workspace_path(
    workspace_path: Path | str,
    repo_root: Path,
    *,
    must_exist: bool = True,
) -> Path:
    """Validate an explicit --workspace target against existence and repo self-protection rules."""
    if not isinstance(workspace_path, (Path, str)):
        raise ValueError("Workspace path must be a string or Path.")
    raw_str = str(workspace_path).strip()
    if not raw_str:
        raise ValueError("Workspace path cannot be empty.")
    if "\x00" in raw_str:
        raise ValueError("Workspace path contains a null byte.")

    resolved_repo = repo_root.resolve(strict=False)
    resolved_ws = Path(raw_str).expanduser().resolve(strict=False)

    if must_exist:
        if not resolved_ws.exists():
            raise ValueError(f"Workspace path does not exist: {resolved_ws}")
        if not resolved_ws.is_dir():
            raise ValueError(f"Workspace path is not a directory: {resolved_ws}")

    ws_norm = os.path.normcase(str(resolved_ws))
    repo_norm = os.path.normcase(str(resolved_repo))
    if ws_norm == repo_norm:
        raise ValueError(
            f"Refusing to use NoKeyAgent repository root as workspace: {resolved_ws}"
        )

    try:
        if os.path.commonpath([ws_norm, repo_norm]) == ws_norm:
            raise ValueError(
                f"Refusing to use workspace '{resolved_ws}' because it contains the NoKeyAgent "
                f"repository root ({resolved_repo}) and overlaps protected directories."
            )
    except ValueError as exc:
        if "Refusing to use workspace" in str(exc):
            raise

    for dirname in PROTECTED_REPO_DIRS:
        protected = (resolved_repo / dirname).resolve(strict=False)
        if _paths_overlap(resolved_ws, protected):
            raise ValueError(
                f"Refusing to use workspace '{resolved_ws}' because it overlaps protected "
                f"NoKeyAgent directory '{dirname}/' ({protected})."
            )

    return resolved_ws


class AgentStateMachine:
    def __init__(
        self,
        settings: dict[str, Any],
        workspace_override: Path | str | None = None,
        mode_override: str | None = None,
        permission_gate: PermissionGate | None = None,
        run_history: RunHistory | None = None,
        workflow_override: str | None = None,
        input_fn: Callable[[str], str] | None = None,
        output_fn: Callable[[str], Any] | None = None,
        skill: Skill | str | None = None,
        skills_dir: Path | str | None = None,
        on_status_change: Callable[[str, str, str, int], Any] | None = None,
        on_approval_request: Callable[[PermissionPreview], Any] | None = None,
        on_log: Callable[[str, str], Any] | None = None,
        on_finish: Callable[[dict[str, Any]], Any] | None = None,
        stop_event: threading.Event | None = None,
        use_memory_override: bool | None = None,
        quit_ahk_on_exit: bool | None = None,
        standalone_task_notice: str | None = None,
        fail_on_blocked: bool = False,
        model_override: str | None = None,
        manual_mode: bool = False,
        gui_mode: bool = False,
        suppress_tooltips: bool | None = None,
    ) -> None:
        self.settings = settings
        self._on_status_change = on_status_change
        self._on_log = on_log
        self._on_finish = on_finish
        self.stop_event: threading.Event = (
            stop_event if stop_event is not None else threading.Event()
        )
        self._stop_reason = "Stopped by user."
        self.quit_ahk_on_exit: bool | None = quit_ahk_on_exit
        self.gui_mode: bool = bool(gui_mode)
        self.suppress_tooltips: bool = (
            bool(suppress_tooltips) if suppress_tooltips is not None else bool(gui_mode)
        )
        self._waiting_reason: str = ""
        self.standalone_task_notice: str = (
            standalone_task_notice.strip()
            if isinstance(standalone_task_notice, str) and standalone_task_notice.strip()
            else ""
        )
        self.fail_on_blocked: bool = bool(fail_on_blocked)
        self.manual_mode: bool = bool(manual_mode)
        self.last_run_summary: dict[str, Any] | None = None
        paths = settings["paths"]
        self.limits = settings["limits"]
        raw_hist = settings.get("history")
        self.history_cfg = raw_hist if isinstance(raw_hist, dict) else {}
        raw_memory = settings.get("memory")
        self.memory_cfg = raw_memory if isinstance(raw_memory, dict) else {}
        self.use_memory, self.memory_max_chars = parse_memory_config(
            self.memory_cfg,
            use_memory_override=use_memory_override,
        )
        self.orch = settings["orchestrator"]
        self.ahk_cfg = dict(settings.get("ahk", {})) if isinstance(settings.get("ahk"), dict) else {}

        repo_root = Path(__file__).resolve().parent.parent
        if skill is None:
            self.skill: Skill | None = None
        elif isinstance(skill, Skill):
            self.skill = skill
        else:
            resolved_skills_dir = (
                Path(skills_dir) if skills_dir is not None else (repo_root / "skills")
            )
            self.skill = load_skill(skill, skills_dir=resolved_skills_dir)

        if workflow_override is not None:
            self.workflow: str = normalize_workflow(workflow_override)
        elif self.skill is not None:
            self.workflow = normalize_workflow(self.skill.default_workflow)
        else:
            self.workflow = normalize_workflow(settings.get("workflow", "do"))

        raw_base = Path(paths.get("base_dir", "."))
        base_dir = raw_base if raw_base.is_absolute() else (repo_root / raw_base).resolve()

        def resolve_path(value: str) -> Path:
            p = Path(value)
            return p if p.is_absolute() else (base_dir / p).resolve()

        if permission_gate is not None:
            raw_preset = permission_gate.preset
            target_overrides = dict(permission_gate.overrides)
            io_in = input_fn if input_fn is not None else permission_gate._input_fn
            io_out = output_fn if output_fn is not None else permission_gate._output_fn
        else:
            raw_preset, target_overrides = parse_permissions_config(
                settings.get("permissions"), mode_override=mode_override
            )
            io_in = input_fn if input_fn is not None else input
            io_out = output_fn if output_fn is not None else print

        target_preset, skill_note = resolve_skill_preset(
            raw_preset,
            self.skill,
            explicit_mode=(mode_override is not None),
        )
        self._target_preset: str = target_preset
        self._target_overrides: dict[str, str] = target_overrides
        self._skill_permission_note: str = skill_note
        self._input_fn: Callable[[str], str] = io_in
        self._output_fn: Callable[[str], Any] = io_out
        self._on_approval_request: Callable[[PermissionPreview], Any] | None = (
            on_approval_request
            if on_approval_request is not None
            else (permission_gate._on_approval_request if permission_gate is not None else None)
        )

        if self.workflow in ("ask", "plan"):
            self.permission_gate = _build_read_only_gate(
                self._target_overrides,
                self._input_fn,
                self._output_fn,
                on_approval_request=self._on_approval_request,
            )
        elif permission_gate is not None and self._target_preset == permission_gate.preset:
            if (
                self._on_approval_request is not None
                and permission_gate._on_approval_request is None
            ):
                permission_gate._on_approval_request = self._on_approval_request
            self.permission_gate = permission_gate
        else:
            self.permission_gate = PermissionGate(
                preset=self._target_preset,
                overrides=self._target_overrides,
                input_fn=self._input_fn,
                output_fn=self._output_fn,
                on_approval_request=self._on_approval_request,
            )

        if workspace_override is not None:
            workspace_root = validate_workspace_path(
                workspace_override, repo_root, must_exist=True
            )
        else:
            workspace_root = resolve_path(paths["workspace_root"])

        self.repo_root = repo_root
        self.base_dir = base_dir
        self.ipc_dir = resolve_path(paths["ipc_dir"])
        self.state_dir = resolve_path(paths["state_dir"])
        self.log_file = resolve_path(paths["log_file"])

        self.prompt_init_path = self.ipc_dir / "prompt_init.txt"
        self.task_path = self.ipc_dir / "task.txt"
        self.outgoing_path = self.ipc_dir / "outgoing.txt"
        self.incoming_path = self.ipc_dir / "incoming.json"
        self.status_path = self.ipc_dir / "status.json"
        self.ahk_event_path = self.ipc_dir / "ahk_event.json"
        self.session_path = self.state_dir / "session.json"
        raw_profile = model_override if model_override is not None else settings.get("profile")
        self.active_profile = (
            normalize_profile_name(raw_profile)
            if isinstance(raw_profile, str) and raw_profile.strip()
            else None
        )
        self.calibration_path = resolve_calibration_path(
            self.state_dir, self.active_profile
        )
        self.ahk_cfg, self._profile_warnings = load_effective_ahk_config(
            settings,
            repo_root,
            state_dir=self.state_dir,
            model_id=self.active_profile,
            calibration_path=self.calibration_path,
        )
        self.needs_attention_failures = max(
            1,
            int(
                self.orch.get(
                    "needs_attention_failures",
                    self.ahk_cfg.get("needs_attention_failures", 2),
                )
            ),
        )
        self._consecutive_capture_failures = 0
        self.health, self._health_detail = self._compute_initial_health()

        self.ipc_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        self._export_runtime_config()

        max_runs_kept = int(self.history_cfg.get("max_runs_kept", DEFAULT_MAX_RUNS_KEPT))
        if run_history is not None:
            self.run_history = run_history
        else:
            self.run_history = RunHistory(self.state_dir, max_runs_kept=max_runs_kept)
        self._run_status = "completed"

        self.sandbox = WorkspaceSandbox(workspace_root)
        self.dispatcher = ToolDispatcher(
            self.sandbox,
            self.limits,
            permission_gate=self.permission_gate,
            run_history=self.run_history,
        )

        self.poll_sec = max(0.05, float(self.orch.get("poll_interval_ms", 250)) / 1000.0)
        self.capture_timeout_sec = float(self.orch.get("capture_timeout_sec", 240))

        self.session = self._load_session()
        self.state = State.ENTER
        self._last_cmd_id = self._init_command_id()
        self._last_block_reason = ""
        self._clear_stale_ahk_event()

    # ---------- Logging & persistence ----------

    def request_stop(self, reason: str = "Stopped by user.") -> None:
        """Signal the state machine to stop cooperatively and exit cleanly."""
        if reason:
            self._stop_reason = reason
        self.stop_event.set()

    def _emit_status(self, message: str = "") -> None:
        cb = self._on_status_change
        if cb is None:
            return
        try:
            cb(
                self.state.value,
                self.health,
                message,
                int(self.session.get("turn", 0)),
            )
        except Exception:
            pass

    def log(self, level: str, msg: str) -> None:
        line = f"[{_now_iso()}] [{level}] [{self.state.value}] {msg}"
        print(line, flush=True)
        try:
            with self.log_file.open("a", encoding="utf-8", newline="\n") as f:
                f.write(line + "\n")
        except OSError:
            pass
        if self._on_log is not None:
            try:
                self._on_log(level, msg)
            except Exception:
                pass

    def _load_session(self) -> dict[str, Any]:
        default = {
            "first_run": True,
            "state": State.ENTER.value,
            "turn": 0,
            "last_command_id": 0,
            "consecutive_errors": 0,
            "last_error_signature": "",
            "enter_context": {},
        }
        try:
            loaded = safe_read_json(self.session_path, default=None)
        except Exception as exc:
            print(f"Warning: session.json unreadable ({exc}); resetting defaults.", flush=True)
            loaded = None
        if not isinstance(loaded, dict):
            atomic_write_json(self.session_path, default)
            return default
        for k, v in default.items():
            loaded.setdefault(k, v)
        return loaded

    def _save_session(self) -> None:
        self.session["state"] = self.state.value
        self.session["last_command_id"] = self._last_cmd_id
        atomic_write_json(self.session_path, self.session)

    def _mark_first_run_done(self) -> None:
        if self.session.get("first_run", True):
            self.session["first_run"] = False
            self._save_session()

    def _has_nonempty_incoming(self) -> bool:
        if not self.incoming_path.exists():
            return False
        try:
            return bool(safe_read_text(self.incoming_path).strip())
        except Exception:
            return False

    def _init_command_id(self) -> int:
        status_id = 0
        try:
            st = safe_read_json(self.status_path, default=None)
            if isinstance(st, dict):
                status_id = int(st.get("command_id", 0))
        except Exception:
            status_id = 0
        return max(int(self.session.get("last_command_id", 0)), status_id)

    def _clear_stale_ahk_event(self) -> None:
        if self.ahk_event_path.exists():
            try:
                self.ahk_event_path.unlink(missing_ok=True)
            except OSError:
                pass

    # ---------- Health & IPC helpers ----------

    def _is_chat_input_calibrated(self) -> bool:
        if not self.calibration_path.exists():
            return False
        try:
            x = int(self.ahk_cfg.get("chat_input_x", 0))
            y = int(self.ahk_cfg.get("chat_input_y", 0))
        except (TypeError, ValueError):
            return False
        return not (x == 0 and y == 0)

    def _export_runtime_config(self) -> Path | None:
        try:
            return export_runtime_config(
                self.settings,
                self.repo_root,
                state_dir=self.state_dir,
                model_id=self.active_profile,
                gui_mode=getattr(self, "gui_mode", False),
                suppress_tooltips=getattr(self, "suppress_tooltips", getattr(self, "gui_mode", False)),
            )
        except Exception as exc:
            self.log("WARN", f"Could not export state\\ahk_runtime.json: {exc}")
            return None

    def _compute_initial_health(self) -> tuple[str, str]:
        if self._profile_warnings:
            return "needs_attention", "; ".join(self._profile_warnings)
        if not self.calibration_path.exists():
            if self.active_profile in (None, "gemini", "gemini_firefox"):
                return (
                    "uncalibrated",
                    f"Calibration file not found ({self.calibration_path.name} or legacy state\\ahk_calibration.json). Run Ctrl+Alt+C in bridge.ahk.",
                )
            return (
                "uncalibrated",
                f"Calibration file not found: {self.calibration_path}. Run Ctrl+Alt+C in bridge.ahk.",
            )
        if (
            int(self.ahk_cfg.get("chat_input_x", 0)) == 0
            and int(self.ahk_cfg.get("chat_input_y", 0)) == 0
        ):
            return (
                "uncalibrated",
                "Chat input coordinates are (0, 0). Run Ctrl+Alt+C in bridge.ahk.",
            )
        comp = calibration_completeness(self.ahk_cfg, self.ahk_cfg)
        if not comp["complete"]:
            click_points = extract_click_points(self.ahk_cfg.get("copy_steps"))
            legacy_copy_ok = (
                comp["missing_step_ids"] == ["copy_button"]
                and not any(cp["id"] != "copy_button" for cp in click_points)
                and (
                    int(self.ahk_cfg.get("copy_btn_x", 0)) != 0
                    or int(self.ahk_cfg.get("copy_btn_y", 0)) != 0
                )
            )
            if not legacy_copy_ok:
                missing_txt = ", ".join(comp["missing_labels"])
                return (
                    "uncalibrated",
                    f"Calibration incomplete ({comp['completed_steps']}/{comp['total_steps']}). Missing: {missing_txt}. Run Ctrl+Alt+C.",
                )
        return "ready", "Calibrated; waiting for bridge confirmation."

    def _record_capture_success(self, detail: str) -> None:
        self._consecutive_capture_failures = 0
        self.health = "ready"
        self._health_detail = detail
        self._emit_status(detail)

    def _record_capture_failure(
        self, err_msg: str, *, ahk_health: str = "", ahk_detail: str = ""
    ) -> None:
        if ahk_health in ("uncalibrated", "window_missing"):
            self.health = ahk_health
            self._health_detail = ahk_detail or err_msg
            self.log("WARN", f"Bridge health -> {self.health}: {self._health_detail}")
            return
        self._consecutive_capture_failures += 1
        if (
            ahk_health == "needs_attention"
            or self._consecutive_capture_failures >= self.needs_attention_failures
        ):
            self.health = "needs_attention"
            self._health_detail = ahk_detail or (
                f"{self._consecutive_capture_failures} consecutive capture failures "
                f"(last: {err_msg}). Check the chat tab, press Ctrl+Alt+C to recalibrate, "
                "or use Ctrl+Alt+M for manual rescue."
            )
            self.log("ERROR", f"Bridge health -> needs_attention: {self._health_detail}")
        else:
            self.health = "ready"
            self._health_detail = (
                f"Capture failure {self._consecutive_capture_failures}/"
                f"{self.needs_attention_failures}: {err_msg}"
            )
            self.log("WARN", f"Bridge health warning: {self._health_detail}")

    def _write_status(
        self,
        command: str,
        message: str = "",
        bump_id: bool = False,
        health: str | None = None,
        health_detail: str | None = None,
    ) -> int:
        if bump_id:
            self._last_cmd_id += 1
        if health is not None:
            self.health = health
        if health_detail is not None:
            self._health_detail = health_detail
        payload = {
            "state": self.state.value,
            "turn": int(self.session.get("turn", 0)),
            "command": command,
            "command_id": self._last_cmd_id,
            "message": message,
            "health": self.health,
            "health_detail": self._health_detail,
            "consecutive_failures": self._consecutive_capture_failures,
            "updated_at": _now_iso(),
            "source": "python",
        }
        atomic_write_json(self.status_path, payload)
        self._save_session()
        self._emit_status(message)
        return self._last_cmd_id

    def _pop_ahk_event(self) -> dict[str, Any] | None:
        if not self.ahk_event_path.exists():
            return None
        try:
            data = safe_read_json(self.ahk_event_path, default=None)
        except Exception:
            return None
        for _ in range(3):
            try:
                self.ahk_event_path.unlink(missing_ok=True)
                break
            except OSError:
                time.sleep(0.02)
        return data if isinstance(data, dict) else None

    def _handle_global_event(self, evt: dict[str, Any]) -> State | None:
        event_name = evt.get("event")
        if event_name == "quit":
            self.log("INFO", "Quit hotkey received from AHK.")
            self._run_status = "quit_hotkey"
            return State.EXIT
        if event_name == "restart":
            self.log("INFO", "Restart hotkey received from AHK. Resetting error counters -> enter.")
            self.session["consecutive_errors"] = 0
            self.session["last_error_signature"] = ""
            self._last_block_reason = ""
            self._consecutive_capture_failures = 0
            self.health, self._health_detail = self._compute_initial_health()
            self._save_session()
            return State.ENTER
        return None

    def _wait_for_trigger(
        self, notify_msg: str, allow_manual: bool = False
    ) -> tuple[dict[str, Any] | None, State | None]:
        """Notify AHK and block until user presses Trigger, optional Manual Capture, Restart, or Quit."""
        if self.stop_event.is_set():
            reason = getattr(self, "_stop_reason", "Stopped by user.")
            self._run_status = "aborted"
            self._finish_summary = reason
            self.log("INFO", f"Stop requested while waiting: {reason}")
            return None, State.EXIT
        self._write_status(command="notify", message=notify_msg, bump_id=True)
        self.log("INFO", notify_msg)
        while True:
            if self.stop_event.is_set():
                reason = getattr(self, "_stop_reason", "Stopped by user.")
                self._run_status = "aborted"
                self._finish_summary = reason
                self.log("INFO", f"Stop requested while waiting: {reason}")
                return None, State.EXIT
            evt = self._pop_ahk_event()
            if evt:
                override = self._handle_global_event(evt)
                if override is not None:
                    return None, override
                event_name = evt.get("event")
                if event_name == "trigger":
                    return evt, None
                if event_name == "manual_capture":
                    if allow_manual:
                        return evt, None
                    ignore_msg = f"Ignored Ctrl+Alt+M in '{self.state.value}' state."
                    self.log("WARN", ignore_msg)
                    self._write_status("notify", ignore_msg, bump_id=True)
            self.stop_event.wait(self.poll_sec)

    def _send_and_capture(self) -> tuple[bool, str, State | None]:
        """Send ipc/outgoing.txt via AHK and wait for ipc/incoming.json capture or manual_capture event."""
        if self.stop_event.is_set():
            reason = getattr(self, "_stop_reason", "Stopped by user.")
            self._run_status = "aborted"
            self._finish_summary = reason
            self.log("INFO", f"Stop requested before send/capture: {reason}")
            return False, "stopped", State.EXIT
        self._export_runtime_config()
        send_cmd = "send_and_capture"
        if self.manual_mode:
            semi_enabled = bool(self.orch.get("semi_manual", False))
            semi_action = str(self.orch.get("semi_manual_action", "paste_only")).strip().lower()
            action_to_cmd = {
                "paste_only": "paste_only",
                "paste_and_send": "send_only",
                "full_cycle": "send_and_capture",
            }
            if semi_enabled and semi_action in action_to_cmd:
                cal_status, cal_detail = self._compute_initial_health()
                if cal_status == "ready":
                    send_cmd = action_to_cmd[semi_action]
                    self.log("INFO", f"Semi-manual Mode active ({semi_action}) -> dispatching '{send_cmd}'.")
                else:
                    self.log("WARN", f"Semi-manual Mode requested ({semi_action}) but uncalibrated ({cal_detail}); falling back to full Manual Mode.")
                    semi_enabled = False
            else:
                semi_enabled = False
            if not semi_enabled:
                wait_msg = (
                    f"Turn {self.session['turn']}: Manual Mode — outgoing.txt ready (auto-copied to clipboard). "
                    "Paste it into your chat, then copy the reply and press Ctrl+Alt+M (or click Manual Capture)."
                )
                self._pending_question = wait_msg
                self._waiting_reason = "manual_mode_outgoing_ready"
                self.log("INFO", wait_msg)
                self._write_status(
                    command="notify",
                    message=wait_msg,
                    bump_id=True,
                    health="ready",
                    health_detail=wait_msg,
                )
                return False, "manual_mode_outgoing_ready", State.BLOCKED_WAITING
        busy_detail = f"Turn {self.session['turn']}: sending outgoing.txt to chat..."
        cmd_id = self._write_status(
            command=send_cmd,
            message=busy_detail,
            bump_id=True,
            health="busy",
            health_detail=busy_detail,
        )
        deadline = time.monotonic() + self.capture_timeout_sec

        while time.monotonic() < deadline:
            if self.stop_event.is_set():
                reason = getattr(self, "_stop_reason", "Stopped by user.")
                self._run_status = "aborted"
                self._finish_summary = reason
                self.log("INFO", f"Stop requested during send/capture: {reason}")
                return False, "stopped", State.EXIT
            evt = self._pop_ahk_event()
            if evt:
                override = self._handle_global_event(evt)
                if override is not None:
                    return False, "interrupted", override
                if evt.get("event") == "manual_capture":
                    if self._has_nonempty_incoming():
                        raw_len = len(safe_read_text(self.incoming_path)) if self.incoming_path.exists() else 0
                        self._record_capture_success("Manual capture succeeded.")
                        self.log("INFO", f"manual_capture received (state={self.state.value}, chars={raw_len}) -> process.")
                        return True, "manual", None
                    err = "Manual capture fired, but ipc\\incoming.json is empty."
                    self.log("WARN", err)
                    self._record_capture_failure(err)
                    return False, err, None

            try:
                st = safe_read_json(self.status_path, default=None)
            except Exception:
                st = None

            if isinstance(st, dict) and st.get("source") == "ahk" and int(st.get("command_id", -1)) == cmd_id:
                cmd = st.get("command")
                if cmd == "send_done":
                    wait_msg = (
                        f"Turn {self.session['turn']}: Sent outgoing.txt (auto-copy skipped in Manual Mode). "
                        "Manually copy the reply, then press Ctrl+Alt+M (or click Manual Capture) to continue."
                    )
                    self._pending_question = wait_msg
                    self._waiting_reason = "manual_mode_outgoing_ready"
                    self._record_capture_success("Sent outgoing.txt. Waiting for manual copy + Ctrl+Alt+M (Manual Mode).")
                    self.log("INFO", "Manual Mode: sent outgoing.txt (no auto-copy) -> waiting for manual copy + Ctrl+Alt+M.")
                    return False, "manual_mode_outgoing_ready", State.BLOCKED_WAITING
                if cmd == "capture_done":
                    if self.manual_mode:
                        wait_msg = (
                            f"Turn {self.session['turn']}: Response copied. "
                            "Review or re-copy if needed, then press Ctrl+Alt+M (or click Manual Capture) to continue."
                        )
                        self._pending_question = wait_msg
                        self._waiting_reason = "manual_mode_post_copy"
                        self._record_capture_success("Response copied. Waiting for Ctrl+Alt+M (Manual Mode).")
                        self.log("INFO", "Manual Mode: response copied -> waiting for Ctrl+Alt+M (or Manual Capture) to continue.")
                        return False, "manual_mode_post_copy", State.BLOCKED_WAITING
                    self._record_capture_success("Last capture succeeded.")
                    return True, "", None
                if cmd == "capture_failed":
                    err = str(st.get("message") or "AHK reported capture_failed.")
                    self._record_capture_failure(
                        err,
                        ahk_health=str(st.get("health", "") or ""),
                        ahk_detail=str(st.get("health_detail", "") or ""),
                    )
                    return False, err, None

            self.stop_event.wait(self.poll_sec)

        timeout_msg = f"Timed out after {self.capture_timeout_sec:.0f}s waiting for AHK capture."
        self._record_capture_failure(timeout_msg)
        return False, timeout_msg, None

    def _record_error(self, signature: str, force_increment: bool = False) -> int:
        if force_increment or signature == self.session.get("last_error_signature", ""):
            count = int(self.session.get("consecutive_errors", 0)) + 1
        else:
            count = 1
        self.session["consecutive_errors"] = count
        self.session["last_error_signature"] = signature
        self._save_session()
        return count

    def _reset_errors(self) -> None:
        self.session["consecutive_errors"] = 0
        self.session["last_error_signature"] = ""
        self._save_session()

    # ---------- Payload builders ----------

    def _build_initial_outgoing(self, task_text: str) -> str:
        init_template = safe_read_text(self.prompt_init_path).strip()
        if not init_template:
            raise ValueError("ipc\\prompt_init.txt is empty.")
        addendum = get_workflow_addendum(self.workflow)
        if WORKFLOW_PLACEHOLDER in init_template:
            if addendum:
                rendered = init_template.replace(WORKFLOW_PLACEHOLDER, addendum)
            else:
                rendered = init_template.replace(f"{WORKFLOW_PLACEHOLDER}\n\n", "").replace(
                    WORKFLOW_PLACEHOLDER, ""
                )
            init_template = rendered.strip()
        elif addendum:
            marker = "--- INITIAL CONTEXT ---"
            if marker in init_template:
                before, after = init_template.rsplit(marker, 1)
                init_template = f"{before.rstrip()}\n\n{addendum}\n\n{marker}{after}".strip()
            else:
                init_template = f"{init_template}\n\n{addendum}".strip()
        if self.skill is not None:
            skill_block = self.skill.prompt.strip()
            marker = "--- INITIAL CONTEXT ---"
            if marker in init_template:
                before, after = init_template.rsplit(marker, 1)
                init_template = f"{before.rstrip()}\n\n{skill_block}\n\n{marker}{after}".strip()
            else:
                init_template = f"{init_template}\n\n{skill_block}".strip()
        memory_injected = False
        if self.use_memory:
            raw_notes = read_memory(self.state_dir, self.sandbox.root)
            memory_block = format_memory_prompt_block(
                raw_notes, max_chars=self.memory_max_chars
            )
            if memory_block:
                memory_injected = True
                marker = "--- INITIAL CONTEXT ---"
                if marker in init_template:
                    before, after = init_template.rsplit(marker, 1)
                    init_template = f"{before.rstrip()}\n\n{memory_block}\n\n{marker}{after}".strip()
                else:
                    init_template = f"{init_template}\n\n{memory_block}".strip()
        context_obj: dict[str, Any] = {
            "type": "initial_task",
            "turn": 1,
            "workflow": self.workflow,
            "permission_mode": self.permission_gate.preset,
            "workspace_root": str(self.sandbox.root),
            "enter_context": self.session.get("enter_context", {}),
            "task": task_text,
        }
        if self.skill is not None:
            context_obj["skill"] = self.skill.name
        if memory_injected:
            context_obj["memory_injected"] = True
        if self.standalone_task_notice:
            context_obj["note"] = self.standalone_task_notice
        return f"{init_template}\n\n{json.dumps(context_obj, indent=2, ensure_ascii=False)}\n"

    def _build_followup_task(self, task_text: str) -> str:
        obj: dict[str, Any] = {
            "type": "new_task",
            "turn": int(self.session.get("turn", 0)) + 1,
            "workflow": self.workflow,
            "permission_mode": self.permission_gate.preset,
            "workspace_root": str(self.sandbox.root),
            "enter_context": self.session.get("enter_context", {}),
            "task": task_text,
        }
        if self.skill is not None:
            obj["skill"] = self.skill.name
        return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"

    def format_active_skill_summary(self) -> str:
        if self.skill is None:
            return ""
        return format_skill_summary(
            self.skill,
            effective_workflow=self.workflow,
            active_preset=self.permission_gate.preset,
            target_preset=self._target_preset,
            permission_note=self._skill_permission_note,
        )

    def _transition_plan_to_do(self) -> None:
        """Switch workflow from 'plan' to 'do' under the user's chosen permission preset."""
        prev_workflow = self.workflow
        prev_mode = self.permission_gate.preset
        self.workflow = "do"
        self.permission_gate = PermissionGate(
            preset=self._target_preset,
            overrides=self._target_overrides,
            input_fn=self._input_fn,
            output_fn=self._output_fn,
            on_approval_request=self._on_approval_request,
        )
        self.dispatcher.permission_gate = self.permission_gate
        self.log(
            "INFO",
            f"Workflow transition: {prev_workflow} -> {self.workflow} "
            f"(permission mode: {prev_mode} -> {self.permission_gate.preset})",
        )

    def _handle_plan_approval(
        self,
        completed_results: list[dict[str, Any]],
        plan_question: str,
        options: list[str],
        max_turns: int,
    ) -> State:
        if self._on_approval_request is not None:
            summary_lines = [
                f"Plan approval required (target mode: {self._target_preset}).",
                "Approve to switch workflow from 'plan' to 'do', or Deny with revision notes.",
            ]
            if self._target_preset == "read_only":
                summary_lines.append(
                    "Note: target mode is 'read_only'; writes/commands remain denied."
                )
            detail_parts = [plan_question]
            if options:
                detail_parts.append("Options:\n" + "\n".join(f"  - {opt}" for opt in options))
            preview = PermissionPreview(
                tool="approve_plan",
                summary="\n".join(summary_lines),
                full_detail="\n\n".join(detail_parts),
            )
            try:
                raw_resp = self._on_approval_request(preview)
            except (EOFError, KeyboardInterrupt):
                raw_resp = ("abort", "Plan approval interrupted by user.")
            except Exception as exc:
                raw_resp = ("abort", f"Plan approval callback error: {exc}")
            action, feedback_note = normalize_approval_response(raw_resp)
            if action in ("approve_once", "allow_session"):
                self._transition_plan_to_do()
                reply_payload: dict[str, Any] = {
                    "type": "user_reply",
                    "turn": int(self.session.get("turn", 0)),
                    "workflow": "do",
                    "permission_mode": self.permission_gate.preset,
                    "plan_approved": True,
                    "completed_results": completed_results,
                    "question": plan_question,
                    "options": options,
                    "answer": (
                        f"Plan approved. Workflow transitioned from 'plan' to 'do' "
                        f"(permission mode: '{self.permission_gate.preset}'). Proceed with execution."
                    ),
                }
                success_log = (
                    f"Plan approved; continuing in 'do' workflow ({self.permission_gate.preset}) -> process."
                )
            elif action == "deny":
                feedback = feedback_note or (
                    "Plan declined. Please revise the plan and re-submit via ask_user."
                )
                self.log("INFO", "Plan feedback received; staying in 'plan' workflow (read_only).")
                reply_payload = {
                    "type": "user_reply",
                    "turn": int(self.session.get("turn", 0)),
                    "workflow": "plan",
                    "permission_mode": self.permission_gate.preset,
                    "plan_approved": False,
                    "completed_results": completed_results,
                    "question": plan_question,
                    "options": options,
                    "answer": feedback,
                }
                success_log = "Plan feedback sent; staying in 'plan' workflow -> process."
            else:
                reason = feedback_note or "Plan aborted by user."
                self.log("INFO", f"Plan aborted by user: {reason}")
                self._run_status = "aborted"
                self._finish_summary = reason
                atomic_write_text(self.outgoing_path, "")
                self._reset_errors()
                self._last_block_reason = ""
                return State.EXIT

            self._reset_errors()
            self._last_block_reason = ""
            if not bool(self.limits.get("ignore_max_turns", False)) and int(self.session.get("turn", 0)) >= max_turns:
                msg = f"Reached max_turns ({max_turns}) at plan approval. Inspect outputs before continuing."
                self._last_block_reason = msg
                self.log("WARN", msg)
                reply_payload["notes"] = msg
                atomic_write_json(self.outgoing_path, reply_payload)
                return State.BLOCKED_SUSPENDED
            self.session["turn"] = int(self.session.get("turn", 0)) + 1
            atomic_write_json(self.outgoing_path, reply_payload)
            self._save_session()
            ok, send_err, override = self._send_and_capture()
            if override is not None:
                return override
            if not ok:
                self._last_block_reason = send_err
                self.log("ERROR", f"Send/capture failed after plan response: {send_err}")
                return State.BLOCKED_SUSPENDED
            self.log("INFO", success_log)
            return State.PROCESS

        out = self._output_fn
        out("")
        out("=" * 60)
        out(f"=== PLAN APPROVAL REQUIRED (target mode: {self._target_preset}) ===")
        out(plan_question)
        if options:
            out("Options:")
            for opt in options:
                out(f"  - {opt}")
        if self._target_preset == "read_only":
            out("Note: target mode is 'read_only'; writes/commands will remain denied after approval.")
        out("-" * 60)

        while True:
            try:
                choice_raw = self._input_fn(
                    f"[y] Approve & switch to 'do' ({self._target_preset} mode)  "
                    "[e] Edit/decline with feedback  [q] Abort > "
                )
            except (EOFError, KeyboardInterrupt):
                out("\n[PLAN] Input aborted; exiting cleanly.")
                self._run_status = "aborted"
                self._finish_summary = "Plan approval interrupted by user."
                atomic_write_text(self.outgoing_path, "")
                self._reset_errors()
                self._last_block_reason = ""
                return State.EXIT

            choice = choice_raw.strip().lower()
            if choice in ("y", "yes", "approve"):
                self._transition_plan_to_do()
                reply_payload: dict[str, Any] = {
                    "type": "user_reply",
                    "turn": int(self.session.get("turn", 0)),
                    "workflow": "do",
                    "permission_mode": self.permission_gate.preset,
                    "plan_approved": True,
                    "completed_results": completed_results,
                    "question": plan_question,
                    "options": options,
                    "answer": (
                        f"Plan approved. Workflow transitioned from 'plan' to 'do' "
                        f"(permission mode: '{self.permission_gate.preset}'). Proceed with execution."
                    ),
                }
                success_log = (
                    f"Plan approved; continuing in 'do' workflow ({self.permission_gate.preset}) -> process."
                )
                break
            if choice in ("e", "edit", "n", "no", "decline", "revise"):
                try:
                    feedback_raw = self._input_fn("Feedback / edits to revise the plan: ")
                except (EOFError, KeyboardInterrupt):
                    out("\n[PLAN] Input aborted; exiting cleanly.")
                    self._run_status = "aborted"
                    self._finish_summary = "Plan feedback interrupted by user."
                    atomic_write_text(self.outgoing_path, "")
                    self._reset_errors()
                    self._last_block_reason = ""
                    return State.EXIT
                feedback = feedback_raw.strip() or (
                    "Plan declined. Please revise the plan and re-submit via ask_user."
                )
                self.log("INFO", "Plan feedback received; staying in 'plan' workflow (read_only).")
                reply_payload = {
                    "type": "user_reply",
                    "turn": int(self.session.get("turn", 0)),
                    "workflow": "plan",
                    "permission_mode": self.permission_gate.preset,
                    "plan_approved": False,
                    "completed_results": completed_results,
                    "question": plan_question,
                    "options": options,
                    "answer": feedback,
                }
                success_log = "Plan feedback sent; staying in 'plan' workflow -> process."
                break
            if choice in ("q", "quit", "abort"):
                out("[PLAN] Aborting run cleanly.")
                self.log("INFO", "Plan aborted by user.")
                self._run_status = "aborted"
                self._finish_summary = "Plan aborted by user."
                atomic_write_text(self.outgoing_path, "")
                self._reset_errors()
                self._last_block_reason = ""
                return State.EXIT
            out("Invalid choice. Enter y, e, or q.")

        self._reset_errors()
        self._last_block_reason = ""
        if not bool(self.limits.get("ignore_max_turns", False)) and int(self.session.get("turn", 0)) >= max_turns:
            msg = f"Reached max_turns ({max_turns}) at plan approval. Inspect outputs before continuing."
            self._last_block_reason = msg
            self.log("WARN", msg)
            reply_payload["notes"] = msg
            atomic_write_json(self.outgoing_path, reply_payload)
            return State.BLOCKED_SUSPENDED

        self.session["turn"] = int(self.session.get("turn", 0)) + 1
        atomic_write_json(self.outgoing_path, reply_payload)
        self._save_session()
        ok, send_err, override = self._send_and_capture()
        if override is not None:
            return override
        if not ok:
            self._last_block_reason = send_err
            self.log("ERROR", f"Send/capture failed after plan response: {send_err}")
            return State.BLOCKED_SUSPENDED
        self.log("INFO", success_log)
        return State.PROCESS

    def _build_tool_results(self, results: list[dict[str, Any]], notes: str = "") -> str:
        obj = {
            "type": "tool_results",
            "turn": int(self.session.get("turn", 0)),
            "results": results,
            "notes": notes,
        }
        return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"

    def _build_protocol_error(self, error_msg: str) -> str:
        obj = {
            "type": "protocol_error",
            "turn": int(self.session.get("turn", 0)),
            "error": error_msg,
            "reminder": 'Respond ONLY with one valid JSON object wrapped inside a ```json ... ``` code fence matching {"protocol_version": 1, "calls": [...]}. "calls" must be non-empty; do not write prose summaries or assume you ran out of tool calls—call ask_user or finish only when appropriate.',
        }
        return json.dumps(obj, indent=2, ensure_ascii=False) + "\n"

    # ---------- Main 7-state loop ----------

    def run(self) -> None:
        self.log("INFO", f"Agent orchestrator started. Workspace root: {self.sandbox.root}")
        overrides_note = (
            f" | overrides={self.permission_gate.overrides}"
            if self.permission_gate.overrides
            else ""
        )
        self.log("INFO", f"Permission mode: {self.permission_gate.preset}{overrides_note}")
        if self.workflow == "plan":
            self.log(
                "INFO",
                f"Workflow: plan (active mode: {self.permission_gate.preset}, "
                f"target mode after approval: {self._target_preset})",
            )
        else:
            self.log("INFO", f"Workflow: {self.workflow}")
        if self.skill is not None:
            self.log(
                "INFO",
                f"Skill: {self.skill.name} (default_workflow={self.skill.default_workflow}, "
                f"recommended_preset={self.skill.recommended_preset}, "
                f"needs_commands={self.skill.needs_commands})",
            )
            if self._skill_permission_note:
                level = "WARN" if self._skill_permission_note.startswith("WARNING:") else "INFO"
                self.log(level, self._skill_permission_note)
        if self.use_memory:
            has_notes = bool(read_memory(self.state_dir, self.sandbox.root).strip())
            self.log(
                "INFO",
                f"Project memory: enabled (max_chars={self.memory_max_chars}, "
                f"notes={'present' if has_notes else 'empty'})",
            )
        task_preview = ""
        if self.task_path.exists():
            try:
                task_preview = safe_read_text(self.task_path).strip()
            except OSError:
                task_preview = ""
        try:
            self.run_history.start_run(
                workspace_root=self.sandbox.root,
                mode=self.permission_gate.preset,
                overrides=self.permission_gate.overrides,
                task_preview=task_preview,
            )
            self.log("INFO", f"Run ID: {self.run_history.run_id}")
        except OSError as exc:
            self.log("WARN", f"Could not initialize run history: {exc}")
        profile_label = self.active_profile or "built-in defaults"
        self.log(
            "INFO",
            f"Profile: {profile_label} | health={self.health} ({self._health_detail})",
        )
        for warn in self._profile_warnings:
            self.log("WARN", warn)
        self.log("INFO", f"first_run={self.session['first_run']} | trigger hotkey in bridge.ahk")
        self._emit_status("Orchestrator started")

        while True:
            if self.state != State.EXIT and self.stop_event.is_set():
                reason = getattr(self, "_stop_reason", "Stopped by user.")
                self._run_status = "aborted"
                self._finish_summary = reason
                self.log("INFO", f"Stop requested: {reason}")
                self.state = State.EXIT

            self._save_session()
            prev_state = self.state

            if self.state == State.ENTER:
                self.state = self._do_enter()
            elif self.state == State.READY:
                self.state = self._do_ready()
            elif self.state == State.READY_SUSPENDED:
                self.state = self._do_ready_suspended()
            elif self.state == State.PROCESS:
                self.state = self._do_process()
            elif self.state == State.BLOCKED_WAITING:
                self.state = self._do_blocked_waiting()
            elif self.state == State.BLOCKED_SUSPENDED:
                self.state = self._do_blocked_suspended()
            elif self.state == State.EXIT:
                self._do_exit()
                break

            if self.state != prev_state:
                self._emit_status("")

    def _trim_log_file_if_needed(self, max_lines: int = 2000, keep_lines: int = 1000) -> None:
        if not self.log_file.exists():
            return
        try:
            raw = self.log_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        lines = raw.splitlines(keepends=True)
        if len(lines) <= max_lines:
            return
        kept = lines[-keep_lines:] if keep_lines > 0 else []
        try:
            atomic_write_text(self.log_file, "".join(kept))
            self.log("INFO", f"Trimmed {len(lines) - len(kept)} oldest lines from agent log (kept {len(kept)}).")
        except OSError as exc:
            self.log("WARN", f"Could not trim agent log: {exc}")

    def _do_enter(self) -> State:
        self._trim_log_file_if_needed()
        evt, override = self._wait_for_trigger(
            "ENTER: Focus target window + Ctrl+Alt+S, or copy a reply + Ctrl+Alt+M to jump straight to process.",
            allow_manual=True,
        )
        if override is not None:
            return override
        assert evt is not None

        if evt.get("event") == "manual_capture":
            if not self._has_nonempty_incoming():
                self.log("WARN", "Manual capture ignored in enter: ipc\\incoming.json is empty.")
                return State.ENTER
            raw_len = len(safe_read_text(self.incoming_path)) if self.incoming_path.exists() else 0
            self._reset_errors()
            self._last_block_reason = ""
            self._record_capture_success("Manual capture succeeded.")
            self._mark_first_run_done()
            self.session["turn"] = max(1, int(self.session.get("turn", 0)))
            self._save_session()
            self.log("INFO", f"manual_capture received (state=enter, chars={raw_len}) -> process.")
            return State.PROCESS

        self.session["enter_context"] = {
            "hwnd": evt.get("hwnd", 0),
            "title": evt.get("title", ""),
            "process": evt.get("process", ""),
            "keyword_match": evt.get("keyword_match", ""),
            "captured_at": evt.get("timestamp", _now_iso()),
        }
        self._save_session()
        self.log("INFO", f"Captured enter context: {self.session['enter_context']}")
        return State.READY

    def _do_ready(self) -> State:
        task_text = safe_read_text(self.task_path).strip() if self.task_path.exists() else ""
        outgoing_text = safe_read_text(self.outgoing_path).strip() if self.outgoing_path.exists() else ""
        is_first = bool(self.session.get("first_run", True))

        if is_first:
            if not task_text:
                self.log("WARN", "ipc\\task.txt is empty on first run.")
                return State.READY_SUSPENDED
            try:
                payload = self._build_initial_outgoing(task_text)
            except Exception as exc:
                self._last_block_reason = f"Cannot build initial prompt: {exc}"
                self.log("ERROR", self._last_block_reason)
                return State.BLOCKED_SUSPENDED
            atomic_write_text(self.outgoing_path, payload)
            self.session["turn"] = 1
        else:
            if outgoing_text:
                self.session["turn"] = max(1, int(self.session.get("turn", 0)))
            elif task_text:
                payload = self._build_followup_task(task_text)
                atomic_write_text(self.outgoing_path, payload)
                self.session["turn"] = int(self.session.get("turn", 0)) + 1
            else:
                self.log("WARN", "Both ipc\\task.txt and ipc\\outgoing.txt are empty.")
                return State.READY_SUSPENDED

        self._save_session()
        ok, err, override = self._send_and_capture()
        if override is not None:
            return override
        if not ok:
            self._last_block_reason = err
            self.log("ERROR", f"Initial send/capture failed: {err}")
            return State.BLOCKED_SUSPENDED

        self._last_block_reason = ""
        self._mark_first_run_done()
        self.log("INFO", "Response captured -> process.")
        return State.PROCESS

    def _do_ready_suspended(self) -> State:
        _, override = self._wait_for_trigger(
            "READY SUSPENDED: Write instructions into ipc\\task.txt, then press Trigger hotkey."
        )
        if override is not None:
            return override
        return State.READY

    def _do_process(self) -> State:
        max_turns = int(self.limits.get("max_turns", 25))
        ignore_max_turns = bool(self.limits.get("ignore_max_turns", False))
        max_consec = int(self.limits.get("max_consecutive_errors", 3))
        max_calls = int(self.limits.get("max_tool_calls_per_turn", 20))

        if not ignore_max_turns and int(self.session.get("turn", 0)) > max_turns:
            msg = f"Circuit breaker: exceeded max_turns ({max_turns})."
            self._last_block_reason = msg
            self.log("WARN", msg)
            atomic_write_json(self.outgoing_path, {"type": "paused", "reason": msg})
            return State.BLOCKED_SUSPENDED

        raw_incoming = safe_read_text(self.incoming_path) if self.incoming_path.exists() else ""
        try:
            parsed = parse_model_json(raw_incoming)
            calls, thought = validate_response_payload(parsed, max_calls)
        except ValueError as exc:
            err_msg = str(exc)
            self.run_history.record_error_event(
                int(self.session.get("turn", 0)), "protocol_error", err_msg
            )
            count = self._record_error("protocol_error", force_increment=True)
            self.log("WARN", f"Protocol/JSON error ({count}/{max_consec}): {err_msg}")
            if count >= max_consec:
                self._last_block_reason = f"Protocol error circuit breaker ({count}/{max_consec}): {err_msg}"
                atomic_write_text(
                    self.outgoing_path,
                    self._build_protocol_error(
                        f"Circuit breaker tripped after {count} protocol errors. Last error: {err_msg}"
                    ),
                )
                return State.BLOCKED_SUSPENDED
            if not ignore_max_turns and int(self.session.get("turn", 0)) >= max_turns:
                msg = f"Reached max_turns ({max_turns}) on protocol error retry."
                self._last_block_reason = msg
                self.log("WARN", msg)
                atomic_write_text(self.outgoing_path, self._build_protocol_error(msg))
                return State.BLOCKED_SUSPENDED
            self.session["turn"] = int(self.session.get("turn", 0)) + 1
            atomic_write_text(self.outgoing_path, self._build_protocol_error(err_msg))
            self._save_session()
            ok, send_err, override = self._send_and_capture()
            if override is not None:
                return override
            if not ok:
                self._last_block_reason = send_err
                self.log("ERROR", f"Send/capture failed on protocol retry: {send_err}")
                return State.BLOCKED_SUSPENDED
            return State.PROCESS

        if thought:
            self.log("INFO", f"Model thought: {thought}")
        tool_names = ", ".join(str(c.get("tool", "?")) for c in calls)
        self.log("INFO", f"Incoming parsed: {len(calls)} tool call(s) [{tool_names}]")
        self.log("INFO", f"Executing {len(calls)} tool call(s)...")

        try:
            self.run_history.ensure_started(
                workspace_root=self.sandbox.root,
                mode=self.permission_gate.preset,
                overrides=self.permission_gate.overrides,
            )
        except OSError as exc:
            self.log("WARN", f"Could not start run history ledger: {exc}")
        current_turn = int(self.session.get("turn", 0))
        outcome = self.dispatcher.execute_batch(calls, turn=current_turn)

        for r in outcome.results:
            if r.get("backup_failed"):
                status_note = " (backup_failed)"
                self.log("ERROR", f"Backup failed for [{r['id']}] {r['tool']}: {r.get('error', '')}")
            elif r.get("aborted_by_user"):
                status_note = " (aborted_by_user)"
            elif r.get("denied_by_user"):
                status_note = " (denied_by_user)"
            elif r.get("denied_by_policy"):
                status_note = " (denied_by_policy)"
            else:
                status_note = ""
            self.log("INFO", f"  [{r['id']}] {r['tool']} -> ok={r['ok']}{status_note}")

        if outcome.control == "abort":
            reason = (
                outcome.control_payload.get("reason", "Aborted by user at permission prompt.")
                if outcome.control_payload
                else "Aborted by user at permission prompt."
            )
            self.log("INFO", f"Run aborted cleanly: {reason}")
            self._run_status = "aborted"
            self._finish_summary = reason
            atomic_write_text(self.outgoing_path, "")
            self._reset_errors()
            self._last_block_reason = ""
            return State.EXIT

        if outcome.control == "ask_user":
            assert outcome.control_payload is not None
            if self.workflow == "plan":
                return self._handle_plan_approval(
                    outcome.results,
                    outcome.control_payload["question"],
                    outcome.control_payload["options"],
                    max_turns,
                )
            reply_template = {
                "type": "user_reply",
                "turn": int(self.session.get("turn", 0)),
                "completed_results": outcome.results,
                "question": outcome.control_payload["question"],
                "options": outcome.control_payload["options"],
                "answer": "REPLACE_WITH_YOUR_DECISION",
            }
            atomic_write_json(self.outgoing_path, reply_template)
            self._reset_errors()
            self._last_block_reason = ""
            self._pending_question = outcome.control_payload["question"]
            return State.BLOCKED_WAITING

        if outcome.control == "finish":
            assert outcome.control_payload is not None
            summary = outcome.control_payload["summary"]
            self.log("INFO", f"Model called finish: {summary}")
            self._finish_summary = summary
            atomic_write_text(self.outgoing_path, "")
            self._reset_errors()
            self._last_block_reason = ""
            return State.EXIT

        # Error / circuit breaker tracking (user/policy denials do not count)
        if outcome.error_signature:
            sig = "sandbox_violation" if outcome.had_sandbox_error else outcome.error_signature
            count = self._record_error(sig, force_increment=outcome.had_sandbox_error)
            self.log("WARN", f"Batch error count {count}/{max_consec} (sig={sig[:80]})")
            if count >= max_consec:
                self._last_block_reason = f"Batch error circuit breaker ({count}/{max_consec})."
                atomic_write_text(
                    self.outgoing_path,
                    self._build_tool_results(
                        outcome.results,
                        notes=f"Circuit breaker tripped after {count} consecutive errors. Inspect logs\\agent.log.",
                    ),
                )
                return State.BLOCKED_SUSPENDED
        elif outcome.had_denial:
            self.log("INFO", "Permission denial(s) not counted toward consecutive error limit.")
        else:
            self._reset_errors()

        # Check turn ceiling before issuing the next request
        if not ignore_max_turns and int(self.session.get("turn", 0)) >= max_turns:
            msg = f"Reached max_turns ({max_turns}) after executing batch. Inspect outputs before continuing."
            self._last_block_reason = msg
            self.log("WARN", msg)
            atomic_write_text(self.outgoing_path, self._build_tool_results(outcome.results, notes=msg))
            return State.BLOCKED_SUSPENDED

        self.session["turn"] = int(self.session.get("turn", 0)) + 1
        atomic_write_text(self.outgoing_path, self._build_tool_results(outcome.results))
        self._save_session()

        ok, send_err, override = self._send_and_capture()
        if override is not None:
            return override
        if not ok:
            self._last_block_reason = send_err
            self.log("ERROR", f"Send/capture failed: {send_err}")
            return State.BLOCKED_SUSPENDED
        self._last_block_reason = ""
        return State.PROCESS

    def _do_blocked_waiting(self) -> State:
        q = getattr(self, "_pending_question", "Model requires a decision.")
        evt, override = self._wait_for_trigger(
            f"BLOCKED WAITING: {q[:100]} — Edit ipc\\outgoing.txt (Ctrl+Alt+S), or copy chat reply (Ctrl+Alt+M).",
            allow_manual=True,
        )
        if override is not None:
            return override
        assert evt is not None

        if evt.get("event") == "manual_capture":
            if not self._has_nonempty_incoming():
                self.log("WARN", "Manual capture ignored in blocked waiting: ipc\\incoming.json is empty.")
                return State.BLOCKED_WAITING
            raw_len = len(safe_read_text(self.incoming_path)) if self.incoming_path.exists() else 0
            waiting_reason = getattr(self, "_waiting_reason", "")
            self._waiting_reason = ""
            self._reset_errors()
            self._last_block_reason = ""
            self._record_capture_success("Manual capture succeeded.")
            self._mark_first_run_done()
            if waiting_reason not in ("manual_mode_post_copy", "manual_mode_outgoing_ready"):
                self.session["turn"] = int(self.session.get("turn", 0)) + 1
            self._save_session()
            self.log("INFO", f"manual_capture received (state=blocked waiting, chars={raw_len}) -> process.")
            return State.PROCESS

        if not self.outgoing_path.exists() or not safe_read_text(self.outgoing_path).strip():
            self.log("WARN", "ipc\\outgoing.txt is empty; staying in blocked waiting.")
            return State.BLOCKED_WAITING
        self.session["turn"] = int(self.session.get("turn", 0)) + 1
        self._save_session()
        ok, err, override = self._send_and_capture()
        if override is not None:
            return override
        if not ok:
            self._last_block_reason = err
            self.log("ERROR", f"Send/capture failed after user reply: {err}")
            return State.BLOCKED_SUSPENDED
        self._last_block_reason = ""
        self._mark_first_run_done()
        return State.PROCESS

    def _do_blocked_suspended(self) -> State:
        reason = getattr(self, "_last_block_reason", "").strip()
        if self.fail_on_blocked:
            fail_msg = reason or "Task entered blocked suspended state."
            self._run_status = "failed"
            self._finish_summary = fail_msg
            self.log("ERROR", f"Task failed (queue mode): {fail_msg}")
            return State.EXIT
        if reason:
            msg = f"BLOCKED SUSPENDED ({reason[:100]}) — Ctrl+Alt+S to resume, or copy reply + Ctrl+Alt+M."
        else:
            msg = "BLOCKED SUSPENDED: Check logs\\agent.log. Ctrl+Alt+S to resume, or copy reply + Ctrl+Alt+M."
        evt, override = self._wait_for_trigger(msg, allow_manual=True)
        if override is not None:
            return override
        assert evt is not None
        self._reset_errors()
        self._last_block_reason = ""

        if evt.get("event") == "manual_capture":
            if not self._has_nonempty_incoming():
                self._last_block_reason = "Manual capture fired with empty ipc\\incoming.json."
                self.log("WARN", self._last_block_reason)
                return State.BLOCKED_SUSPENDED
            raw_len = len(safe_read_text(self.incoming_path)) if self.incoming_path.exists() else 0
            self._record_capture_success("Manual capture succeeded.")
            self._mark_first_run_done()
            self.session["turn"] = max(1, int(self.session.get("turn", 0)))
            self._save_session()
            self.log("INFO", f"manual_capture received (state=blocked suspended, chars={raw_len}) -> process.")
            return State.PROCESS

        outgoing = safe_read_text(self.outgoing_path).strip() if self.outgoing_path.exists() else ""
        if not outgoing:
            return State.READY
        self.session["turn"] = max(1, int(self.session.get("turn", 0)))
        self._save_session()
        ok, err, override = self._send_and_capture()
        if override is not None:
            return override
        if not ok:
            self._last_block_reason = err
            self.log("ERROR", f"Send/capture failed on resume: {err}")
            return State.BLOCKED_SUSPENDED
        self._mark_first_run_done()
        self.log("INFO", "Response captured on resume -> process.")
        return State.PROCESS

    def _do_exit(self) -> None:
        summary = getattr(self, "_finish_summary", "Exited cleanly.")
        run_status = getattr(self, "_run_status", "completed")
        turns_used = max(
            int(self.session.get("turn", 0)),
            int(self.run_history.stats.get("turns_used", 0)),
        )
        run_summary = self.run_history.end_run(
            status=run_status,
            turns_used=turns_used,
            mode=self.permission_gate.preset,
            finish_summary=summary,
        )
        self.last_run_summary = dict(run_summary)
        summary_block = format_run_summary(run_summary)
        print(summary_block, flush=True)
        try:
            with self.log_file.open("a", encoding="utf-8", newline="\n") as f:
                f.write(summary_block + "\n")
        except OSError:
            pass

        should_quit_ahk = (
            bool(self.quit_ahk_on_exit)
            if self.quit_ahk_on_exit is not None
            else bool(self.ahk_cfg.get("quit_ahk_on_finish", True))
        )
        cmd = "quit_ahk" if should_quit_ahk else "notify"
        self._write_status(command=cmd, message=f"EXIT: {summary}", bump_id=True)
        self.log("INFO", f"Done. {summary}")
        try:
            self.session_path.unlink(missing_ok=True)
            self.log("INFO", "Cleared state\\session.json on exit.")
        except OSError as exc:
            self.log("WARN", f"Could not delete state\\session.json: {exc}")
        if self._on_finish is not None:
            try:
                self._on_finish(dict(run_summary))
            except Exception:
                pass
