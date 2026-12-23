from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from core.doctor import run_doctor
from core.history import (
    find_last_modifying_run,
    format_run_summary,
    list_runs,
    undo_run,
)
from core.permissions import PermissionPreview, VALID_PRESETS
from core.profiles import load_effective_ahk_config
from core.sanitizer import atomic_write_text, safe_read_json, safe_read_text
from core.skills import (
    DEFAULT_SKILLS_DIR,
    Skill,
    SkillError,
    list_skills,
    load_skill,
    resolve_skill_preset,
)
from core.state_machine import (
    AgentStateMachine,
    State,
    VALID_WORKFLOWS,
    normalize_workflow,
    validate_workspace_path,
)

APPROVAL_DECISIONS = ("approve_once", "allow_session", "deny", "abort")
WORKFLOW_LABELS = ("Ask", "Plan", "Do")
WORKFLOW_LABEL_TO_KEY = {"Ask": "ask", "Plan": "plan", "Do": "do"}
WORKFLOW_KEY_TO_LABEL = {"ask": "Ask", "plan": "Plan", "do": "Do"}

HEALTH_BADGE_STYLES: dict[str, tuple[str, str, str]] = {
    "ready": ("READY", "#1e7e34", "#ffffff"),
    "busy": ("BUSY", "#1167b1", "#ffffff"),
    "uncalibrated": ("UNCALIBRATED", "#c77700", "#ffffff"),
    "window_missing": ("WINDOW MISSING", "#c82333", "#ffffff"),
    "needs_attention": ("NEEDS ATTENTION", "#a71d2a", "#ffffff"),
    "unknown": ("UNKNOWN", "#5f6368", "#ffffff"),
}


def _resolve_path_from_base(value: str, base_dir: Path) -> Path:
    p = Path(value)
    return p if p.is_absolute() else (base_dir / p).resolve()


def resolve_runtime_paths(settings: dict[str, Any], repo_root: Path) -> dict[str, Path]:
    """Resolve agent directories and IPC files using the same logic as AgentStateMachine."""
    paths = settings.get("paths", {})
    raw_base = Path(paths.get("base_dir", "."))
    base_dir = raw_base if raw_base.is_absolute() else (repo_root / raw_base).resolve()
    ipc_dir = _resolve_path_from_base(paths.get("ipc_dir", "ipc"), base_dir)
    state_dir = _resolve_path_from_base(paths.get("state_dir", "state"), base_dir)
    workspace_root = _resolve_path_from_base(paths.get("workspace_root", "workspace"), base_dir)
    log_file = _resolve_path_from_base(paths.get("log_file", "logs/agent.log"), base_dir)
    return {
        "repo_root": repo_root.resolve(),
        "base_dir": base_dir,
        "workspace_root": workspace_root,
        "ipc_dir": ipc_dir,
        "state_dir": state_dir,
        "log_file": log_file,
        "task_path": ipc_dir / "task.txt",
        "status_path": ipc_dir / "status.json",
        "session_path": state_dir / "session.json",
        "calibration_path": state_dir / "ahk_calibration.json",
    }


def format_skill_permissions(skill: Skill | None) -> str:
    """Format a concise single-line readout of a skill's declared permissions."""
    if skill is None:
        return "Skill: none (standard orchestrator mode)"
    read_txt = ", ".join(skill.declares_read) if skill.declares_read else "none"
    write_txt = ", ".join(skill.declares_write) if skill.declares_write else "none (read-only)"
    cmd_txt = "yes" if skill.needs_commands else "no"
    return (
        f"Reads: {read_txt} | Writes: {write_txt} | Commands: {cmd_txt} | "
        f"Default: {skill.default_workflow}/{skill.recommended_preset}"
    )


def effective_mode_label(
    workflow: str,
    preset: str,
    skill: Skill | None = None,
) -> str:
    """Return a clear display label for the active workflow and effective permission mode."""
    wf = normalize_workflow(workflow)
    eff_preset, _ = resolve_skill_preset(preset, skill, explicit_mode=True)
    if wf == "ask":
        return f"ask / read_only (selected: {eff_preset})"
    if wf == "plan":
        return f"plan / read_only -> {eff_preset}"
    return f"do / {eff_preset}"


def classify_step_update(level: str, msg: str) -> str | None:
    """Extract a human-readable current step update from an orchestrator log message."""
    text = msg.strip()
    if not text:
        return None
    if text.startswith("Model thought:"):
        return text
    if text.startswith("Executing "):
        return text
    if text.startswith("[c") and "->" in text:
        return f"Tool: {text}"
    if text.startswith("Workflow transition:") or text.startswith("Plan "):
        return text
    if text.startswith("Model called finish:"):
        return text
    if text.startswith("Stop requested"):
        return text
    if text.startswith("Done."):
        return text
    if level == "ERROR":
        return f"ERROR: {text}"
    return None


def format_undo_preview_text(report: dict[str, Any]) -> str:
    """Format a dry-run undo report for confirmation dialogs."""
    run_id = report.get("run_id", "")
    lines = [f"Undo run: {run_id}"]
    ws = report.get("workspace_root", "")
    if ws:
        lines.append(f"Workspace: {ws}")
    would_restore = report.get("would_restore", [])
    would_delete = report.get("would_delete", [])
    skipped = report.get("skipped_modified", [])
    if would_restore:
        lines.append(f"\nWill restore ({len(would_restore)}):")
        lines.extend(f"  - {p}" for p in would_restore)
    if would_delete:
        lines.append(f"\nWill delete newly created ({len(would_delete)}):")
        lines.extend(f"  - {p}" for p in would_delete)
    if skipped:
        lines.append(f"\nWill skip (modified later, {len(skipped)}):")
        lines.extend(f"  - {p}" for p in skipped)
    if not would_restore and not would_delete:
        lines.append("\nNo files would be changed.")
    for warn in report.get("warnings", []):
        lines.append(f"\nWarning: {warn}")
    return "\n".join(lines)


@dataclass
class _PendingApproval:
    request_id: int
    preview: PermissionPreview
    event: threading.Event = field(default_factory=threading.Event)
    response: tuple[str, str] | None = None


class GuiController:
    """Display-free thread bridge between AgentStateMachine and the tkinter GUI.

    All callbacks from the worker thread push structured dicts onto ``event_queue``.
    Approval prompts block the worker thread on a ``threading.Event`` until the
    UI thread calls ``submit_approval()`` or ``request_stop()``.
    """

    def __init__(
        self,
        settings: dict[str, Any],
        repo_root: Path | None = None,
        *,
        skills_dir: Path | str | None = None,
        machine_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.settings = settings
        self.repo_root = (
            Path(repo_root).resolve()
            if repo_root is not None
            else Path(__file__).resolve().parent.parent
        )
        self.skills_dir = (
            Path(skills_dir).resolve() if skills_dir is not None else DEFAULT_SKILLS_DIR
        )
        self.paths = resolve_runtime_paths(settings, self.repo_root)
        self.event_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self.stop_event = threading.Event()
        self._stop_reason = "Stopped by user."
        self._approval_lock = threading.Lock()
        self._next_approval_id = 0
        self._pending_approval: _PendingApproval | None = None
        self._worker_lock = threading.Lock()
        self._worker_thread: threading.Thread | None = None
        self.machine: Any | None = None
        self._machine_factory = machine_factory or AgentStateMachine

    @property
    def running(self) -> bool:
        with self._worker_lock:
            return self._worker_thread is not None and self._worker_thread.is_alive()

    def load_available_skills(self) -> tuple[list[Skill], str]:
        """Return (skills, warning_message). Never raises on broken skill metadata."""
        try:
            return list_skills(self.skills_dir), ""
        except SkillError as exc:
            return [], f"Failed to load skills: {exc}"
        except OSError as exc:
            return [], f"Failed to read skills directory: {exc}"

    def read_initial_task(self) -> str:
        task_path = self.paths["task_path"]
        if not task_path.exists():
            return ""
        try:
            return safe_read_text(task_path)
        except OSError:
            return ""

    def write_task(self, text: str) -> Path:
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("Task text cannot be empty.")
        task_path = self.paths["task_path"]
        task_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(task_path, cleaned + "\n")
        return task_path

    def reset_session(self) -> bool:
        if self.running:
            raise RuntimeError("Cannot reset session while a run is active.")
        session_path = self.paths["session_path"]
        if not session_path.exists():
            return False
        session_path.unlink()
        return True

    def read_health_badge(self) -> dict[str, str]:
        """Read latest bridge/orchestrator health from status.json or calibration state."""
        status_path = self.paths["status_path"]
        try:
            status = safe_read_json(status_path, default=None)
        except Exception:
            status = None

        if isinstance(status, dict):
            health = str(status.get("health", "") or "").strip().lower()
            if health in HEALTH_BADGE_STYLES:
                return {
                    "health": health,
                    "detail": str(status.get("health_detail", "") or status.get("message", "") or ""),
                    "state": str(status.get("state", "") or ""),
                    "turn": str(status.get("turn", 0)),
                    "source": str(status.get("source", "") or ""),
                }

        try:
            ahk_cfg, warnings = load_effective_ahk_config(
                self.settings,
                self.repo_root,
                calibration_path=self.paths["calibration_path"],
            )
        except Exception as exc:
            return {
                "health": "needs_attention",
                "detail": f"Profile error: {exc}",
                "state": "",
                "turn": "0",
                "source": "local",
            }
        if warnings:
            return {
                "health": "needs_attention",
                "detail": "; ".join(warnings),
                "state": "",
                "turn": "0",
                "source": "local",
            }
        if not self.paths["calibration_path"].exists():
            return {
                "health": "uncalibrated",
                "detail": "state/ahk_calibration.json not found. Run Ctrl+Alt+C in bridge.ahk.",
                "state": "",
                "turn": "0",
                "source": "local",
            }
        if int(ahk_cfg.get("chat_input_x", 0)) == 0 and int(ahk_cfg.get("chat_input_y", 0)) == 0:
            return {
                "health": "uncalibrated",
                "detail": "Chat input coordinates are (0, 0). Run Ctrl+Alt+C in bridge.ahk.",
                "state": "",
                "turn": "0",
                "source": "local",
            }
        return {
            "health": "ready",
            "detail": "Calibrated; waiting for bridge confirmation.",
            "state": "",
            "turn": "0",
            "source": "local",
        }

    # ---------- Orchestrator callbacks (called from worker thread) ----------

    def on_status_change(self, state: str, health: str, message: str, turn: int) -> None:
        self.event_queue.put(
            {
                "type": "status",
                "state": str(state),
                "health": str(health),
                "message": str(message),
                "turn": int(turn),
            }
        )

    def on_log(self, level: str, msg: str) -> None:
        self.event_queue.put(
            {
                "type": "log",
                "level": str(level),
                "message": str(msg),
            }
        )

    def on_finish(self, summary_dict: dict[str, Any]) -> None:
        self.event_queue.put(
            {
                "type": "finish",
                "summary": dict(summary_dict),
            }
        )

    def on_approval_request(self, preview: PermissionPreview) -> tuple[str, str]:
        if self.stop_event.is_set():
            return "abort", self._stop_reason

        with self._approval_lock:
            self._next_approval_id += 1
            req_id = self._next_approval_id
            pending = _PendingApproval(request_id=req_id, preview=preview)
            self._pending_approval = pending

        self.event_queue.put(
            {
                "type": "approval_request",
                "request_id": req_id,
                "preview": preview,
            }
        )

        try:
            while not pending.event.wait(0.05):
                if self.stop_event.is_set():
                    return "abort", self._stop_reason
            if pending.response is not None:
                return pending.response
            return "abort", self._stop_reason
        finally:
            with self._approval_lock:
                if self._pending_approval is pending:
                    self._pending_approval = None

    def submit_approval(
        self,
        decision: str,
        reason: str = "",
        *,
        request_id: int | None = None,
    ) -> bool:
        """Unblock a pending approval prompt from the UI thread."""
        action = str(decision).strip().lower()
        if action not in APPROVAL_DECISIONS:
            raise ValueError(
                f"Invalid approval decision {decision!r}. Expected one of: {', '.join(APPROVAL_DECISIONS)}."
            )
        cleaned_reason = reason.strip()
        with self._approval_lock:
            pending = self._pending_approval
            if pending is None:
                return False
            if request_id is not None and pending.request_id != request_id:
                return False
            pending.response = (action, cleaned_reason)
            if action == "abort":
                self._stop_reason = cleaned_reason or "Stopped from approval dialog."
                self.stop_event.set()
            pending.event.set()
        return True

    # ---------- Worker lifecycle ----------

    def start_run(
        self,
        task_text: str,
        *,
        workspace_path: str | Path | None = None,
        workflow: str = "do",
        mode: str = "guarded",
        skill_name: str | None = None,
        fresh: bool = False,
    ) -> Any:
        """Write ipc/task.txt, construct AgentStateMachine, and run on a background thread."""
        if self.running:
            raise RuntimeError("An agent run is already in progress.")

        norm_wf = normalize_workflow(workflow)
        norm_mode = str(mode).strip().lower()
        if norm_mode not in VALID_PRESETS:
            raise ValueError(
                f"Invalid permission preset {mode!r}. Expected one of: {', '.join(VALID_PRESETS)}."
            )

        ws_override: Path | None = None
        if workspace_path is not None and str(workspace_path).strip():
            ws_override = validate_workspace_path(
                workspace_path, self.repo_root, must_exist=True
            )

        selected_skill: Skill | None = None
        if skill_name and str(skill_name).strip():
            selected_skill = load_skill(str(skill_name).strip(), skills_dir=self.skills_dir)

        self.write_task(task_text)
        if fresh:
            self.reset_session()

        self.stop_event.clear()
        self._stop_reason = "Stopped by user."

        machine = self._machine_factory(
            self.settings,
            workspace_override=ws_override,
            mode_override=norm_mode,
            workflow_override=norm_wf,
            skill=selected_skill,
            skills_dir=self.skills_dir,
            on_status_change=self.on_status_change,
            on_approval_request=self.on_approval_request,
            on_log=self.on_log,
            on_finish=self.on_finish,
            stop_event=self.stop_event,
        )
        self.machine = machine

        def _worker() -> None:
            error_msg = ""
            try:
                machine.run()
            except Exception as exc:
                error_msg = str(exc)
                self.event_queue.put(
                    {"type": "log", "level": "ERROR", "message": f"Worker crashed: {exc}"}
                )
            finally:
                self.event_queue.put({"type": "worker_exit", "error": error_msg})

        thread = threading.Thread(target=_worker, name="NoKeyAgentWorker", daemon=True)
        with self._worker_lock:
            self._worker_thread = thread
        thread.start()
        return machine

    def request_stop(self, reason: str = "Stopped by user.") -> None:
        """Signal cooperative shutdown and unblock any pending approval modal."""
        cleaned = reason.strip() or "Stopped by user."
        self._stop_reason = cleaned
        self.stop_event.set()
        machine = self.machine
        if machine is not None and hasattr(machine, "request_stop"):
            try:
                machine.request_stop(cleaned)
            except Exception:
                pass
        with self._approval_lock:
            pending = self._pending_approval
            if pending is not None:
                pending.response = ("abort", cleaned)
                pending.event.set()

    def shutdown(self, timeout: float = 3.0) -> bool:
        """Stop any running worker cleanly and join up to timeout seconds."""
        self.request_stop("GUI window closed by user.")
        with self._worker_lock:
            thread = self._worker_thread
        if thread is None:
            return True
        thread.join(timeout=max(0.0, float(timeout)))
        alive = thread.is_alive()
        if not alive:
            with self._worker_lock:
                if self._worker_thread is thread:
                    self._worker_thread = None
        return not alive

    def drain_events(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        while True:
            try:
                items.append(self.event_queue.get_nowait())
            except queue.Empty:
                break
        return items

    # ---------- Quick actions ----------

    def get_recent_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        return list_runs(self.paths["state_dir"], limit=limit)

    def get_last_undoable_run(self) -> str | None:
        return find_last_modifying_run(self.paths["state_dir"])

    def undo_run_by_id(
        self,
        run_id: str,
        *,
        dry_run: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        return undo_run(self.paths["state_dir"], run_id, dry_run=dry_run, force=force)

    def run_diagnostics(self, workspace_override: str | None = None) -> tuple[str, int]:
        ws = workspace_override.strip() if isinstance(workspace_override, str) and workspace_override.strip() else None
        report = run_doctor(self.repo_root, workspace_override=ws)
        return report.format_report(), report.exit_code


class _ApprovalModal:
    """Inline modal dialog displaying tool preview or plan approval controls."""

    def __init__(
        self,
        tk_mod: Any,
        ttk_mod: Any,
        parent: Any,
        request_id: int,
        preview: PermissionPreview,
        on_decide: Callable[[str, str, int], None],
    ) -> None:
        self.tk = tk_mod
        self.request_id = request_id
        self._on_decide = on_decide
        self._closed = False
        is_plan = preview.tool == "approve_plan"

        win = tk_mod.Toplevel(parent)
        self.win = win
        win.title("Plan Approval Required" if is_plan else f"Approval Required: {preview.tool}")
        win.geometry("760x500")
        win.minsize(560, 380)
        win.transient(parent)
        win.grab_set()
        win.protocol("WM_DELETE_WINDOW", self._on_close)

        container = ttk_mod.Frame(win, padding=12)
        container.pack(fill=tk_mod.BOTH, expand=True)
        container.columnconfigure(0, weight=1)
        container.rowconfigure(2, weight=1)

        header_text = (
            "Plan Approval Required (review before switching to 'do')"
            if is_plan
            else f"Permission Required for tool: {preview.tool}"
        )
        ttk_mod.Label(container, text=header_text, font=("Segoe UI", 11, "bold")).grid(
            row=0, column=0, sticky="w", pady=(0, 6)
        )

        summary_lbl = ttk_mod.Label(
            container, text=preview.summary, wraplength=720, justify=tk_mod.LEFT
        )
        summary_lbl.grid(row=1, column=0, sticky="ew", pady=(0, 8))

        preview_frame = ttk_mod.LabelFrame(
            container,
            text="Full Plan" if is_plan else "Diff / Content / Command Preview",
            padding=6,
        )
        preview_frame.grid(row=2, column=0, sticky="nsew")
        preview_frame.columnconfigure(0, weight=1)
        preview_frame.rowconfigure(0, weight=1)

        text_widget = tk_mod.Text(
            preview_frame, wrap=tk_mod.WORD, font=("Consolas", 9), height=14
        )
        scroll = ttk_mod.Scrollbar(preview_frame, orient=tk_mod.VERTICAL, command=text_widget.yview)
        text_widget.configure(yscrollcommand=scroll.set)
        text_widget.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        text_widget.insert("1.0", preview.full_detail or preview.summary)
        text_widget.configure(state=tk_mod.DISABLED)

        note_frame = ttk_mod.Frame(container)
        note_frame.grid(row=3, column=0, sticky="ew", pady=(10, 8))
        note_frame.columnconfigure(1, weight=1)
        note_label = (
            "Revision feedback (optional):"
            if is_plan
            else "Deny note (optional):"
        )
        ttk_mod.Label(note_frame, text=note_label).grid(row=0, column=0, padx=(0, 8), sticky="w")
        self.note_var = tk_mod.StringVar(value="")
        note_entry = ttk_mod.Entry(note_frame, textvariable=self.note_var)
        note_entry.grid(row=0, column=1, sticky="ew")

        btn_row = ttk_mod.Frame(container)
        btn_row.grid(row=4, column=0, sticky="e")
        approve_text = "Approve Plan" if is_plan else "Approve"
        ttk_mod.Button(
            btn_row, text=approve_text, command=lambda: self._finish("approve_once")
        ).pack(side=tk_mod.LEFT, padx=(0, 6))
        if not is_plan:
            ttk_mod.Button(
                btn_row, text="Allow for session", command=lambda: self._finish("allow_session")
            ).pack(side=tk_mod.LEFT, padx=(0, 6))
        deny_text = "Revise / Deny" if is_plan else "Deny"
        ttk_mod.Button(
            btn_row, text=deny_text, command=lambda: self._finish("deny")
        ).pack(side=tk_mod.LEFT, padx=(0, 6))
        ttk_mod.Button(
            btn_row, text="Stop", command=lambda: self._finish("abort")
        ).pack(side=tk_mod.LEFT)

        win.lift()
        win.focus_force()

    def _finish(self, decision: str) -> None:
        if self._closed:
            return
        self._closed = True
        note = self.note_var.get().strip()
        try:
            self.win.grab_release()
            self.win.destroy()
        except Exception:
            pass
        self._on_decide(decision, note, self.request_id)

    def _on_close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.win.grab_release()
            self.win.destroy()
        except Exception:
            pass
        self._on_decide("deny", "Approval dialog closed without approving.", self.request_id)

    def close_silently(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.win.grab_release()
            self.win.destroy()
        except Exception:
            pass


class NoKeyAgentGUI:
    """Lightweight stdlib tkinter/ttk desktop control window for NoKeyAgent."""

    def __init__(
        self,
        controller: GuiController,
        *,
        initial_workspace: str | None = None,
        initial_workflow: str | None = None,
        initial_mode: str | None = None,
        initial_skill: str | None = None,
    ) -> None:
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk

        self.tk = tk
        self.ttk = ttk
        self.filedialog = filedialog
        self.messagebox = messagebox
        self.controller = controller

        self.root = tk.Tk()
        self.root.title("NoKeyAgent Control Window")
        self.root.geometry("1060x760")
        self.root.minsize(880, 620)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._poll_job: str | None = None
        self._health_job: str | None = None
        self._active_modal: _ApprovalModal | None = None
        self._closing = False

        self._skills_list, skill_warn = self.controller.load_available_skills()
        self._skills_by_name: dict[str, Skill] = {s.name: s for s in self._skills_list}

        default_ws = str(self.controller.paths["workspace_root"])
        if initial_workspace:
            default_ws = str(Path(initial_workspace).expanduser())
        self.workspace_var = tk.StringVar(value=default_ws)

        settings_wf = normalize_workflow(self.controller.settings.get("workflow", "do"))
        start_wf = normalize_workflow(initial_workflow) if initial_workflow else settings_wf
        self.workflow_var = tk.StringVar(value=WORKFLOW_KEY_TO_LABEL[start_wf])

        raw_preset = str(
            initial_mode
            or (self.controller.settings.get("permissions", {}) or {}).get("preset", "guarded")
        ).strip().lower()
        if raw_preset not in VALID_PRESETS:
            raw_preset = "guarded"
        self.mode_var = tk.StringVar(value=raw_preset)

        skill_choices = ["(None)"] + [s.name for s in self._skills_list]
        start_skill = initial_skill if initial_skill in self._skills_by_name else "(None)"
        self.skill_var = tk.StringVar(value=start_skill)

        self.skill_info_var = tk.StringVar(value="")
        self.health_detail_var = tk.StringVar(value="")
        self.state_var = tk.StringVar(value="idle")
        self.turn_var = tk.StringVar(value="0")
        self.active_mode_var = tk.StringVar(value="")
        self.ws_boundary_var = tk.StringVar(value=default_ws)
        self.status_msg_var = tk.StringVar(value="Ready. Enter a task and click Start.")

        self._build_ui(skill_choices)
        self._update_skill_info()
        self._update_mode_display()
        self._refresh_health_badge()

        initial_task = self.controller.read_initial_task()
        if initial_task.strip():
            self.task_text.insert("1.0", initial_task.strip())

        if skill_warn:
            self._append_log("WARN", skill_warn)

        self._poll_job = self.root.after(100, self._poll_queue)
        self._health_job = self.root.after(2000, self._poll_health_idle)

    def _build_ui(self, skill_choices: list[str]) -> None:
        tk = self.tk
        ttk = self.ttk

        main = ttk.Frame(self.root, padding=10)
        main.pack(fill=tk.BOTH, expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(2, weight=1)

        # --- Row 0: Setup Strip ---
        setup = ttk.LabelFrame(main, text="Setup", padding=8)
        setup.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        setup.columnconfigure(1, weight=1)

        ttk.Label(setup, text="Workspace:").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.ws_entry = ttk.Entry(setup, textvariable=self.workspace_var)
        self.ws_entry.grid(row=0, column=1, columnspan=3, sticky="ew", padx=(0, 6))
        self.browse_btn = ttk.Button(setup, text="Browse...", command=self._browse_workspace)
        self.browse_btn.grid(row=0, column=4, padx=(0, 4))
        self.default_ws_btn = ttk.Button(setup, text="Default", command=self._reset_workspace)
        self.default_ws_btn.grid(row=0, column=5, padx=(0, 10))

        self.health_badge = tk.Label(
            setup,
            text="UNKNOWN",
            bg="#5f6368",
            fg="#ffffff",
            font=("Segoe UI", 8, "bold"),
            padx=10,
            pady=4,
        )
        self.health_badge.grid(row=0, column=6, sticky="e")

        controls_row = ttk.Frame(setup)
        controls_row.grid(row=1, column=0, columnspan=7, sticky="ew", pady=(8, 0))

        ttk.Label(controls_row, text="Workflow:").pack(side=tk.LEFT, padx=(0, 4))
        self.workflow_cb = ttk.Combobox(
            controls_row,
            textvariable=self.workflow_var,
            values=list(WORKFLOW_LABELS),
            state="readonly",
            width=8,
        )
        self.workflow_cb.pack(side=tk.LEFT, padx=(0, 12))
        self.workflow_cb.bind("<<ComboboxSelected>>", lambda _e: self._update_mode_display())

        ttk.Label(controls_row, text="Permissions:").pack(side=tk.LEFT, padx=(0, 4))
        self.mode_cb = ttk.Combobox(
            controls_row,
            textvariable=self.mode_var,
            values=list(VALID_PRESETS),
            state="readonly",
            width=12,
        )
        self.mode_cb.pack(side=tk.LEFT, padx=(0, 12))
        self.mode_cb.bind("<<ComboboxSelected>>", lambda _e: self._update_mode_display())

        ttk.Label(controls_row, text="Skill:").pack(side=tk.LEFT, padx=(0, 4))
        self.skill_cb = ttk.Combobox(
            controls_row,
            textvariable=self.skill_var,
            values=skill_choices,
            state="readonly",
            width=22,
        )
        self.skill_cb.pack(side=tk.LEFT, padx=(0, 12))
        self.skill_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_skill_changed())

        ttk.Label(
            controls_row,
            textvariable=self.health_detail_var,
            foreground="#444444",
        ).pack(side=tk.RIGHT, fill=tk.X, expand=True)

        ttk.Label(
            setup,
            textvariable=self.skill_info_var,
            foreground="#333333",
            font=("Segoe UI", 8),
        ).grid(row=2, column=0, columnspan=7, sticky="w", pady=(6, 0))

        # --- Row 1: Task Box + Start / Stop / Fresh ---
        task_frame = ttk.LabelFrame(main, text="Task (written to ipc/task.txt on Start)", padding=8)
        task_frame.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        task_frame.columnconfigure(0, weight=1)

        self.task_text = tk.Text(task_frame, height=4, wrap=tk.WORD, font=("Segoe UI", 9))
        task_scroll = ttk.Scrollbar(task_frame, orient=tk.VERTICAL, command=self.task_text.yview)
        self.task_text.configure(yscrollcommand=task_scroll.set)
        self.task_text.grid(row=0, column=0, sticky="ew")
        task_scroll.grid(row=0, column=1, sticky="ns", padx=(0, 8))

        run_btns = ttk.Frame(task_frame)
        run_btns.grid(row=0, column=2, sticky="ns")
        self.start_btn = ttk.Button(run_btns, text="Start", width=12, command=self._on_start)
        self.start_btn.pack(pady=(0, 4))
        self.stop_btn = ttk.Button(
            run_btns, text="Stop", width=12, command=self._on_stop, state=tk.DISABLED
        )
        self.stop_btn.pack(pady=(0, 4))
        self.fresh_btn = ttk.Button(run_btns, text="Fresh", width=12, command=self._on_fresh)
        self.fresh_btn.pack()

        # --- Row 2: Live Run View ---
        live = ttk.LabelFrame(main, text="Live Run View", padding=8)
        live.grid(row=2, column=0, sticky="nsew", pady=(0, 8))
        live.columnconfigure(0, weight=1)
        live.rowconfigure(2, weight=1)

        meta = ttk.Frame(live)
        meta.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        ttk.Label(meta, text="State:", font=("Segoe UI", 9, "bold")).pack(side=tk.LEFT)
        ttk.Label(meta, textvariable=self.state_var, width=18).pack(side=tk.LEFT, padx=(4, 12))
        ttk.Label(meta, text="Turn:", font=("Segoe UI", 9, "bold")).pack(side=tk.LEFT)
        ttk.Label(meta, textvariable=self.turn_var, width=6).pack(side=tk.LEFT, padx=(4, 12))
        ttk.Label(meta, text="Mode:", font=("Segoe UI", 9, "bold")).pack(side=tk.LEFT)
        ttk.Label(meta, textvariable=self.active_mode_var).pack(side=tk.LEFT, padx=(4, 12))

        meta_ws = ttk.Frame(live)
        meta_ws.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(meta_ws, text="Workspace boundary:", font=("Segoe UI", 8, "bold")).pack(
            side=tk.LEFT
        )
        ttk.Label(meta_ws, textvariable=self.ws_boundary_var, font=("Consolas", 8)).pack(
            side=tk.LEFT, padx=(6, 12)
        )
        ttk.Label(meta_ws, textvariable=self.status_msg_var, foreground="#444444").pack(
            side=tk.RIGHT
        )

        paned = ttk.PanedWindow(live, orient=tk.VERTICAL)
        paned.grid(row=2, column=0, sticky="nsew")

        plan_box = ttk.LabelFrame(paned, text="Current Plan / Step", padding=4)
        plan_box.columnconfigure(0, weight=1)
        plan_box.rowconfigure(0, weight=1)
        self.plan_text = tk.Text(
            plan_box, height=6, wrap=tk.WORD, font=("Consolas", 9), state=tk.DISABLED
        )
        plan_scroll = ttk.Scrollbar(plan_box, orient=tk.VERTICAL, command=self.plan_text.yview)
        self.plan_text.configure(yscrollcommand=plan_scroll.set)
        self.plan_text.grid(row=0, column=0, sticky="nsew")
        plan_scroll.grid(row=0, column=1, sticky="ns")
        paned.add(plan_box, weight=1)

        log_box = ttk.LabelFrame(paned, text="Log Output", padding=4)
        log_box.columnconfigure(0, weight=1)
        log_box.rowconfigure(0, weight=1)
        self.log_text = tk.Text(
            log_box, height=12, wrap=tk.WORD, font=("Consolas", 9), state=tk.DISABLED
        )
        self.log_text.tag_configure("INFO", foreground="#1f2328")
        self.log_text.tag_configure("WARN", foreground="#9a6700")
        self.log_text.tag_configure("ERROR", foreground="#cf222e")
        log_scroll = ttk.Scrollbar(log_box, orient=tk.VERTICAL, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_scroll.set)
        self.log_text.grid(row=0, column=0, sticky="nsew")
        log_scroll.grid(row=0, column=1, sticky="ns")
        paned.add(log_box, weight=3)

        # --- Row 3: Quick Actions ---
        actions = ttk.Frame(main)
        actions.grid(row=3, column=0, sticky="ew")
        ttk.Button(actions, text="Undo Last Run", command=self._on_undo_last).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(actions, text="History", command=self._on_open_history).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(actions, text="Open Logs", command=self._on_open_logs).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(actions, text="Run Doctor", command=self._on_run_doctor).pack(
            side=tk.LEFT, padx=(0, 6)
        )

    def _selected_skill(self) -> Skill | None:
        name = self.skill_var.get().strip()
        if not name or name == "(None)":
            return None
        return self._skills_by_name.get(name)

    def _on_skill_changed(self) -> None:
        skill = self._selected_skill()
        if skill is not None:
            self.workflow_var.set(WORKFLOW_KEY_TO_LABEL[skill.default_workflow])
        self._update_skill_info()
        self._update_mode_display()

    def _update_skill_info(self) -> None:
        self.skill_info_var.set(format_skill_permissions(self._selected_skill()))

    def _update_mode_display(self) -> None:
        wf = WORKFLOW_LABEL_TO_KEY.get(self.workflow_var.get(), "do")
        preset = self.mode_var.get().strip().lower() or "guarded"
        self.active_mode_var.set(effective_mode_label(wf, preset, self._selected_skill()))

    def _set_health_badge(self, health: str, detail: str = "") -> None:
        key = health.strip().lower() if health else "unknown"
        label, bg, fg = HEALTH_BADGE_STYLES.get(key, HEALTH_BADGE_STYLES["unknown"])
        self.health_badge.configure(text=label, bg=bg, fg=fg)
        short = detail.strip().replace("\n", " ")
        if len(short) > 90:
            short = short[:87] + "..."
        self.health_detail_var.set(short)

    def _refresh_health_badge(self) -> None:
        info = self.controller.read_health_badge()
        self._set_health_badge(info["health"], info["detail"])

    def _browse_workspace(self) -> None:
        chosen = self.filedialog.askdirectory(
            title="Select Workspace Folder",
            initialdir=self.workspace_var.get() or str(self.controller.paths["workspace_root"]),
        )
        if chosen:
            self.workspace_var.set(chosen)
            self.ws_boundary_var.set(chosen)

    def _reset_workspace(self) -> None:
        default_ws = str(self.controller.paths["workspace_root"])
        self.workspace_var.set(default_ws)
        self.ws_boundary_var.set(default_ws)

    def _set_running_ui(self, is_running: bool) -> None:
        tk = self.tk
        run_state = tk.DISABLED if is_running else tk.NORMAL
        combo_state = tk.DISABLED if is_running else "readonly"
        self.start_btn.configure(state=run_state)
        self.fresh_btn.configure(state=run_state)
        self.ws_entry.configure(state=run_state)
        self.browse_btn.configure(state=run_state)
        self.default_ws_btn.configure(state=run_state)
        self.workflow_cb.configure(state=combo_state)
        self.mode_cb.configure(state=combo_state)
        self.skill_cb.configure(state=combo_state)
        self.stop_btn.configure(state=tk.NORMAL if is_running else tk.DISABLED)

    def _set_plan_text(self, text: str) -> None:
        tk = self.tk
        self.plan_text.configure(state=tk.NORMAL)
        self.plan_text.delete("1.0", tk.END)
        self.plan_text.insert("1.0", text)
        self.plan_text.configure(state=tk.DISABLED)

    def _append_log(self, level: str, msg: str) -> None:
        tk = self.tk
        lvl = level.upper() if level else "INFO"
        tag = lvl if lvl in ("INFO", "WARN", "ERROR") else "INFO"
        stamp = time.strftime("%H:%M:%S")
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, f"[{stamp}] [{lvl}] {msg}\n", tag)
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _on_start(self) -> None:
        task_text = self.task_text.get("1.0", self.tk.END).strip()
        if not task_text:
            self.messagebox.showwarning("Missing Task", "Enter a task before clicking Start.")
            return
        ws_raw = self.workspace_var.get().strip()
        wf = WORKFLOW_LABEL_TO_KEY.get(self.workflow_var.get(), "do")
        preset = self.mode_var.get().strip().lower()
        skill = self._selected_skill()
        skill_name = skill.name if skill is not None else None
        try:
            machine = self.controller.start_run(
                task_text,
                workspace_path=ws_raw or None,
                workflow=wf,
                mode=preset,
                skill_name=skill_name,
            )
        except Exception as exc:
            self.messagebox.showerror("Cannot Start Run", str(exc))
            return
        self.ws_boundary_var.set(str(machine.sandbox.root))
        self.active_mode_var.set(effective_mode_label(wf, preset, skill))
        self.state_var.set(State.ENTER.value)
        self.turn_var.set(str(machine.session.get("turn", 0)))
        self.status_msg_var.set("Running... focus chat window and press Ctrl+Alt+S.")
        self._set_plan_text("Waiting for trigger (Ctrl+Alt+S in target window, or Ctrl+Alt+M for manual capture)...")
        self._set_running_ui(True)
        self._append_log("INFO", f"Saved task to {self.controller.paths['task_path']} and started run.")

    def _on_stop(self) -> None:
        self.controller.request_stop("Stop button clicked in GUI.")
        self.status_msg_var.set("Stopping...")
        self._append_log("INFO", "Stop requested from GUI.")

    def _on_fresh(self) -> None:
        try:
            removed = self.controller.reset_session()
        except Exception as exc:
            self.messagebox.showerror("Fresh Reset Failed", str(exc))
            return
        self.turn_var.set("0")
        self.state_var.set("idle")
        msg = "Cleared state/session.json for a fresh chat." if removed else "No session.json found (already fresh)."
        self.status_msg_var.set(msg)
        self._append_log("INFO", msg)

    def _on_modal_decision(self, decision: str, note: str, request_id: int) -> None:
        self._active_modal = None
        self.controller.submit_approval(decision, note, request_id=request_id)
        self._append_log("INFO", f"Approval decision submitted: {decision}" + (f" ({note})" if note else ""))

    def _poll_queue(self) -> None:
        if self._closing:
            return
        for evt in self.controller.drain_events():
            etype = evt.get("type")
            if etype == "status":
                state = evt.get("state", "")
                health = evt.get("health", "")
                message = evt.get("message", "")
                turn = evt.get("turn", 0)
                if state:
                    self.state_var.set(state)
                if health:
                    self._set_health_badge(health, message)
                self.turn_var.set(str(turn))
                if message:
                    self.status_msg_var.set(message)
            elif etype == "log":
                lvl = evt.get("level", "INFO")
                msg = evt.get("message", "")
                self._append_log(lvl, msg)
                step = classify_step_update(lvl, msg)
                if step:
                    self._set_plan_text(step)
            elif etype == "approval_request":
                req_id = int(evt["request_id"])
                preview = evt["preview"]
                if preview.tool == "approve_plan":
                    self._set_plan_text(preview.full_detail or preview.summary)
                if self._active_modal is not None:
                    self._active_modal.close_silently()
                self._active_modal = _ApprovalModal(
                    self.tk,
                    self.ttk,
                    self.root,
                    req_id,
                    preview,
                    self._on_modal_decision,
                )
            elif etype == "finish":
                summary = evt.get("summary", {})
                block = format_run_summary(summary)
                self._set_plan_text(block)
                self._append_log("INFO", f"Run finished with status={summary.get('status', 'done')}.")
            elif etype == "worker_exit":
                if self._active_modal is not None:
                    self._active_modal.close_silently()
                    self._active_modal = None
                self._set_running_ui(False)
                err = evt.get("error", "")
                if err:
                    self.status_msg_var.set(f"Worker error: {err}")
                else:
                    self.status_msg_var.set("Run exited.")
                self._refresh_health_badge()
        self._poll_job = self.root.after(100, self._poll_queue)

    def _poll_health_idle(self) -> None:
        if self._closing:
            return
        if not self.controller.running:
            self._refresh_health_badge()
        self._health_job = self.root.after(2000, self._poll_health_idle)

    # ---------- Quick actions ----------

    def _on_undo_last(self) -> None:
        if self.controller.running:
            self.messagebox.showwarning("Run Active", "Stop the active run before undoing.")
            return
        target_id = self.controller.get_last_undoable_run()
        if not target_id:
            self.messagebox.showinfo("Undo Last Run", "No undoable run with modified files found.")
            return
        self._undo_with_confirm(target_id)

    def _undo_with_confirm(self, run_id: str) -> None:
        try:
            preview = self.controller.undo_run_by_id(run_id, dry_run=True)
        except ValueError as exc:
            self.messagebox.showerror("Undo Error", str(exc))
            return
        if not preview.get("ok") and preview.get("error"):
            self.messagebox.showerror("Undo Error", str(preview["error"]))
            return
        if not self.messagebox.askyesno("Confirm Undo", format_undo_preview_text(preview)):
            return
        result = self.controller.undo_run_by_id(run_id, dry_run=False)
        if result.get("ok"):
            msg = (
                f"Undid run {run_id}: restored {len(result.get('restored', []))}, "
                f"deleted {len(result.get('deleted', []))}."
            )
            self._append_log("INFO", msg)
            self.messagebox.showinfo("Undo Complete", msg)
        else:
            err_text = "\n".join(result.get("errors", [])) or str(result.get("error", "Undo failed."))
            self._append_log("ERROR", f"Undo failed for {run_id}: {err_text}")
            self.messagebox.showerror("Undo Failed", err_text)

    def _on_open_history(self) -> None:
        tk = self.tk
        ttk = self.ttk
        win = tk.Toplevel(self.root)
        win.title("Run History")
        win.geometry("900x460")
        win.minsize(680, 320)

        frame = ttk.Frame(win, padding=10)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)

        cols = ("run_id", "date", "mode", "files", "status", "workspace")
        tree = ttk.Treeview(frame, columns=cols, show="headings", selectmode="browse")
        headings = {
            "run_id": ("Run ID", 200),
            "date": ("Date", 140),
            "mode": ("Mode", 80),
            "files": ("Files", 90),
            "status": ("Status", 120),
            "workspace": ("Workspace", 240),
        }
        for cid, (label, width) in headings.items():
            tree.heading(cid, text=label)
            tree.column(cid, width=width, anchor="w")

        scroll = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")

        detail_var = tk.StringVar(value="Select a run to view its task preview.")
        ttk.Label(frame, textvariable=detail_var, wraplength=850, justify=tk.LEFT).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(8, 6)
        )

        runs = self.controller.get_recent_runs(limit=50)
        runs_by_id = {str(r.get("run_id", "")): r for r in runs}
        for r in runs:
            rid = str(r.get("run_id", ""))
            started = str(r.get("started_at", "")).replace("T", " ")[:19] or "-"
            mode = str(r.get("mode", "")) or "-"
            touched = int(r.get("files_touched_count", 0))
            created = int(r.get("files_created_count", 0))
            modified = int(r.get("files_modified_count", 0))
            files_str = f"{touched} (+{created}/~{modified})"
            status = str(r.get("status", "unknown"))
            if not r.get("has_backup") and status not in ("undone",):
                status = f"{status} (pruned)"
            ws = str(r.get("workspace_root", ""))
            tree.insert("", tk.END, iid=rid, values=(rid, started, mode, files_str, status, ws))

        def _on_select(_e: Any) -> None:
            sel = tree.selection()
            if not sel:
                return
            entry = runs_by_id.get(sel[0], {})
            preview = str(entry.get("task_preview", "")).strip() or "(no task preview recorded)"
            detail_var.set(f"Task: {preview}")

        def _undo_selected() -> None:
            sel = tree.selection()
            if not sel:
                self.messagebox.showinfo("History", "Select a run first.")
                return
            if self.controller.running:
                self.messagebox.showwarning("Run Active", "Stop the active run before undoing.")
                return
            self._undo_with_confirm(sel[0])
            win.destroy()

        tree.bind("<<TreeviewSelect>>", _on_select)

        btn_row = ttk.Frame(frame)
        btn_row.grid(row=2, column=0, columnspan=2, sticky="e")
        ttk.Button(btn_row, text="Undo Selected", command=_undo_selected).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(btn_row, text="Close", command=win.destroy).pack(side=tk.LEFT)

    def _on_open_logs(self) -> None:
        log_path = self.controller.paths["log_file"]
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if not log_path.exists():
            log_path.write_text("", encoding="utf-8")
        try:
            if hasattr(os, "startfile"):
                os.startfile(str(log_path))  # type: ignore[attr-defined]
                return
            if sys.platform == "darwin":
                subprocess.Popen(["open", str(log_path)])
                return
        except OSError:
            pass

        tk = self.tk
        ttk = self.ttk
        win = tk.Toplevel(self.root)
        win.title(f"Agent Log: {log_path.name}")
        win.geometry("860x520")
        txt = tk.Text(win, wrap=tk.NONE, font=("Consolas", 9))
        scroll_y = ttk.Scrollbar(win, orient=tk.VERTICAL, command=txt.yview)
        txt.configure(yscrollcommand=scroll_y.set)
        txt.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll_y.pack(side=tk.RIGHT, fill=tk.Y)
        try:
            content = safe_read_text(log_path)
        except OSError as exc:
            content = f"Failed to read log file: {exc}"
        txt.insert("1.0", content)
        txt.see(tk.END)
        txt.configure(state=tk.DISABLED)

    def _on_run_doctor(self) -> None:
        tk = self.tk
        ttk = self.ttk
        ws_raw = self.workspace_var.get().strip()
        report_text, exit_code = self.controller.run_diagnostics(ws_raw or None)
        win = tk.Toplevel(self.root)
        win.title("NoKeyAgent Doctor Report")
        win.geometry("820x420")
        frame = ttk.Frame(win, padding=10)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        txt = tk.Text(frame, wrap=tk.WORD, font=("Consolas", 9))
        scroll = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=txt.yview)
        txt.configure(yscrollcommand=scroll.set)
        txt.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        txt.insert("1.0", report_text)
        txt.configure(state=tk.DISABLED)
        status_label = "No errors" if exit_code == 0 else "Errors detected (exit code 1)"
        bottom = ttk.Frame(frame)
        bottom.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Label(bottom, text=status_label).pack(side=tk.LEFT)
        ttk.Button(bottom, text="Close", command=win.destroy).pack(side=tk.RIGHT)

    def _on_close(self) -> None:
        if self._closing:
            return
        self._closing = True
        for job in (self._poll_job, self._health_job):
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
        if self._active_modal is not None:
            self._active_modal.close_silently()
            self._active_modal = None
        self.controller.shutdown(timeout=3.0)
        try:
            self.root.destroy()
        except Exception:
            pass

    def mainloop(self) -> None:
        self.root.mainloop()


def launch_gui(
    settings: dict[str, Any],
    repo_root: Path | None = None,
    *,
    workspace_override: str | None = None,
    mode_override: str | None = None,
    workflow_override: str | None = None,
    skill_name: str | None = None,
) -> int:
    """Create and run the tkinter desktop control window."""
    controller = GuiController(settings, repo_root=repo_root)
    app = NoKeyAgentGUI(
        controller,
        initial_workspace=workspace_override,
        initial_workflow=workflow_override,
        initial_mode=mode_override,
        initial_skill=skill_name,
    )
    app.mainloop()
    return 0
