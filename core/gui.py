from __future__ import annotations

import copy
import os
import queue
import re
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
from core.memory import (
    clear_memory,
    get_memory_path,
    parse_memory_config,
    read_memory,
    write_memory,
)
from core.permissions import PermissionPreview, VALID_PRESETS
from core.routines import (
    Routine,
    RoutineError,
    delete_routine,
    list_routines,
    load_routine,
    resolve_routine_preset,
    save_routine,
)
from core.profiles import (
    ProfileError,
    VALID_KEY_REPEAT_KEYS,
    VALID_HOTKEY_SPECIAL_KEYS,
    VALID_SEND_METHODS,
    VALID_STOP_DETECT_MODES,
    calibration_completeness,
    default_new_model_template,
    delete_or_reset_model,
    export_runtime_config,
    extract_click_points,
    format_copy_steps_summary,
    list_models,
    load_effective_ahk_config,
    load_model,
    normalize_copy_steps,
    normalize_profile_name,
    resolve_calibration_path,
    save_user_model,
)
from core.sanitizer import atomic_write_json, atomic_write_text, safe_read_json, safe_read_text, strip_bom_and_invisible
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
from core.task_queue import (
    QueueError,
    QueueItem,
    STANDALONE_TASK_NOTE,
    STATUS_LABELS,
    TaskQueue,
    add_item,
    clear_queue,
    edit_item,
    format_queue_progress,
    load_queue,
    mark_done,
    mark_failed,
    mark_paused,
    mark_running,
    mark_skipped,
    move_down,
    move_up,
    next_pending,
    queue_path as get_queue_path,
    remaining_pending_count,
    remove_item,
    reset_item_for_retry,
    save_queue,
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

STOP_DETECT_MODE_KEY_TO_LABEL: dict[str, str] = {
    "match_idle": "Wait until Stop/Send pixel matches idle color",
    "not_active": "Wait until active generating color disappears",
    "fixed_delay": "Wait a fixed delay",
}
STOP_DETECT_MODE_LABEL_TO_KEY: dict[str, str] = {
    v: k for k, v in STOP_DETECT_MODE_KEY_TO_LABEL.items()
}

SEND_METHOD_KEY_TO_LABEL: dict[str, str] = {
    "enter": "Enter",
    "ctrl_enter": "Ctrl+Enter",
}
SEND_METHOD_LABEL_TO_KEY: dict[str, str] = {
    v: k for k, v in SEND_METHOD_KEY_TO_LABEL.items()
}

HOTKEY_KEY_CHOICES: tuple[str, ...] = (
    tuple(chr(c) for c in range(ord("a"), ord("z") + 1)) + tuple(VALID_HOTKEY_SPECIAL_KEYS)
)

ROUTINE_ACTIVE_MODEL_LABEL = "(Use currently active model)"


def slugify_step_id(label: str, existing_ids: set[str] | None = None) -> str:
    """Generate a unique lowercase slug ID for a click_point step."""
    raw = re.sub(r"[^a-z0-9]+", "_", (label or "").strip().lower()).strip("_")
    base = raw or "click_point"
    if not base[0].isalnum():
        base = f"pt_{base}"
    used = set(existing_ids or ())
    if base not in used:
        return base
    idx = 2
    while f"{base}_{idx}" in used:
        idx += 1
    return f"{base}_{idx}"


def format_copy_step_label(step: dict[str, Any], index: int | None = None) -> str:
    """Format one copy_steps entry for the visual step builder list."""
    prefix = f"{index}. " if index is not None else ""
    stype = str(step.get("type", "")).strip().lower()
    if stype == "click_point":
        lbl = str(step.get("label") or step.get("id") or "Click point")
        return f"{prefix}Click point: \"{lbl}\""
    if stype == "wait":
        ms = int(step.get("duration_ms", 0) or 0)
        return f"{prefix}Wait {ms} ms"
    if stype in ("key_repeat", "hotkey"):
        mod_map = {"ctrl": "Ctrl", "shift": "Shift", "alt": "Alt"}
        raw_mods = {str(m).strip().lower() for m in (step.get("modifiers") or [])}
        mods = [mod_map[k] for k in ("ctrl", "shift", "alt") if k in raw_mods]
        raw_key = str(step.get("key", ""))
        disp_key = raw_key.upper() if len(raw_key) == 1 and raw_key.isalpha() else raw_key
        combo = "+".join([*mods, disp_key]) if disp_key else "(none)"
        if stype == "key_repeat":
            cnt = int(step.get("count", 1) or 1)
            delay = int(step.get("step_delay_ms", 120) or 0)
            return f"{prefix}Key repeat: {combo} x{cnt} ({delay}ms)"
        return f"{prefix}Hotkey: {combo}"
    return f"{prefix}{stype or 'Unknown step'}"


def format_model_choice_label(model: dict[str, Any]) -> str:
    """Return a user-friendly dropdown label for a model template."""
    mid = str(model.get("model_id", "")).strip()
    disp = str(model.get("display_name") or mid).strip()
    if model.get("is_builtin") and model.get("has_user_override"):
        tag = "built-in, modified"
    elif model.get("is_builtin"):
        tag = "built-in"
    else:
        tag = "custom"
    return f"{disp} [{mid}] ({tag})"


def format_calibration_badge(cal_info: dict[str, Any], health: str = "") -> tuple[str, str, str]:
    """Return (badge_text, bg_color, fg_color) for per-model calibration status."""
    h = (health or "").strip().lower()
    if h == "window_missing":
        return "Window Missing", "#c82333", "#ffffff"
    comp = cal_info.get("completeness") or {
        "complete": False,
        "missing_labels": [],
        "completed_steps": 0,
        "total_steps": 2,
    }
    done = int(comp.get("completed_steps", 0) or 0)
    total = int(comp.get("total_steps", 2) or 2)
    missing = [str(m) for m in (comp.get("missing_labels") or [])]
    if cal_info.get("calibrated"):
        return f"Ready ({done}/{total})", "#1e7e34", "#ffffff"
    if missing:
        return f"Needs Calibration (missing: {', '.join(missing)})", "#c77700", "#ffffff"
    if cal_info.get("warnings"):
        return "Needs Calibration (warning)", "#a71d2a", "#ffffff"
    return f"Needs Calibration ({done}/{total})", "#c77700", "#ffffff"


def build_calibration_guide_text(cal_info: dict[str, Any]) -> str:
    """Build dynamic plain-English calibration instructions from the model's click_point steps."""
    comp = cal_info.get("completeness") or {"total_steps": 2}
    click_points = cal_info.get("click_points") or []
    total_n = int(comp.get("total_steps", 2 + len(click_points)) or 2)
    lines = [
        "1. Make sure ahk\\bridge.ahk is running and your browser chat tab is open and visible.",
        f"2. Step 1/{total_n} (Chat Input): Hover over the prompt input box and press Ctrl+Alt+C.",
        f"3. Step 2/{total_n} (Stop/Send Pixel): Ensure the model is IDLE, hover over the Stop/Send icon/button,",
        "   and press Ctrl+Alt+C again to save coordinates and idle pixel color.",
    ]
    next_num = 4
    for idx, cp in enumerate(click_points, start=3):
        lbl = str(cp.get("label") or cp.get("id") or f"Point {idx}")
        lines.append(
            f"{next_num}. Step {idx}/{total_n} ({lbl}): Hover over \"{lbl}\" and press Ctrl+Alt+C."
        )
        next_num += 1
    lines.append(
        f"{next_num}. Click Refresh below to confirm all {total_n}/{total_n} points are saved."
    )
    lines.append(
        f"{next_num + 1}. Window matching: The bridge prefers the saved window handle (hwnd) and falls back to"
    )
    lines.append(
        "   the Window Title Hint after reopening the browser. Recalibrate when resizing/moving the window"
    )
    lines.append(
        "   or changing models/sites — you do not need to recalibrate for every new tab."
    )
    if click_points:
        lines.append(
            f"{next_num + 2}. Click-point tips: For a Scroll-to-Bottom spot, clicking harmless whitespace inside"
        )
        lines.append(
            "   the button area is safe when the chat is already scrolled down. Note that fixed-coordinate"
        )
        lines.append(
            "   Copy button clicks can miss on very short Turn-1 replies where the button sits higher up."
        )
        run_num = next_num + 3
    else:
        run_num = next_num + 2
    lines.append(
        f"{run_num}. Starting a run: When calibrated, clicking Start automatically triggers the run (no manual"
    )
    lines.append(
        "   hotkey needed). Use Ctrl+Alt+S as a manual trigger/resume, and Ctrl+Alt+M as a manual clipboard rescue."
    )
    return "\n".join(lines)


def build_ui_navigation_guide_text() -> str:
    """Return plain-English walkthrough text for discovering a model's copy_steps."""
    return "\n".join(
        [
            "How to Find Copy Steps for Any AI Chat Site",
            "",
            "1. Keyboard Navigation (Shift+Tab / Tab + Enter)",
            "   - Click inside the chat input box where you normally type prompts.",
            "   - Press Shift+Tab (or Tab) one press at a time and count how many presses it takes",
            "     until the Copy button on the latest reply highlights.",
            "   - Press Enter to confirm it copies the reply to your clipboard.",
            "   - Add: Key Repeat (Shift+Tab x N) -> Hotkey (Enter).",
            "",
            "2. Built-in Copy Shortcut (e.g., Duck.ai)",
            "   - Some sites copy the latest reply with a keyboard shortcut such as Ctrl+Shift+C.",
            "   - Enable 'Focus chat input box before executing copy steps' so the site receives the shortcut instead",
            "     of the browser opening DevTools.",
            "   - Add: Hotkey (Ctrl+Shift+C) and verify with the Test Copy button.",
            "",
            "3. Universal Click Fallback (ChatGPT / Copilot)",
            "   - Sites where keyboard focus shifts unpredictably work best with clicks:",
            "     Step 1: Click point 'Scroll to bottom button'",
            "     Step 2: Wait 2000 ms",
            "     Step 3: Click point 'Copy button'",
            "   - After saving, run Ctrl+Alt+C to record those spots on screen.",
            "",
            "4. Combining Steps",
            "   - You can mix clicks, waits, key repeats, and hotkeys in any order — for example:",
            "     Scroll to bottom -> Wait 1000 ms -> Shift+Tab x2 -> Enter.",
        ]
    )


def format_test_copy_result(result: dict[str, Any]) -> tuple[bool, str]:
    """Format a test_copy_result payload with preview text or troubleshooting hint."""
    if result.get("ok"):
        chars = int(result.get("char_count", 0) or 0)
        preview = str(result.get("preview", "") or "")
        if len(preview) > 300:
            preview = preview[:297] + "..."
        return True, f"Test Copy OK ({chars} chars):\n{preview}"
    err = str(result.get("error", "unknown error") or "unknown error")
    hint = (
        "Hint: Try adjusting the Tab count, make sure the chat window is focused so shortcuts like "
        "Duck.ai Ctrl+Shift+C are intercepted by the site (not DevTools), or re-run Ctrl+Alt+C."
    )
    return False, f"Test Copy FAILED: {err}\n{hint}"


SETTINGS_ACTION_TOOLS: tuple[str, ...] = (
    "list_dir",
    "search_files",
    "read_file",
    "write_file",
    "replace_in_file",
    "run_command",
)
PERMISSION_OVERRIDE_CHOICES: tuple[str, ...] = ("Inherit", "Allow", "Ask", "Deny")
_OVERRIDE_LABEL_TO_KEY = {"allow": "allow", "ask": "ask", "deny": "deny"}

DEFAULT_EDITABLE_SETTINGS: dict[str, Any] = {
    "permissions": {
        "preset": "auto",
        "overrides": {},
    },
    "limits": {
        "max_turns": 25,
        "ignore_max_turns": False,
        "max_consecutive_errors": 3,
        "max_tool_calls_per_turn": 20,
        "default_command_timeout_sec": 30,
        "max_command_timeout_sec": 120,
        "max_file_read_lines": 400,
        "max_list_dir_entries": 200,
        "max_list_dir_depth": 4,
        "max_output_chars": 12000,
        "output_head_chars": 4000,
        "output_tail_chars": 8000,
    },
    "memory": {
        "use_memory": False,
        "max_chars": 2000,
    },
    "history": {
        "max_runs_kept": 20,
    },
    "orchestrator": {
        "poll_interval_ms": 250,
        "capture_timeout_sec": 240,
        "needs_attention_failures": 2,
        "auto_exit_on_finish": True,
        "semi_manual": False,
        "semi_manual_action": "paste_only",
    },
    "ahk": {
        "poll_interval_ms": 250,
        "color_tolerance": 18,
        "start_appear_timeout_ms": 10000,
        "response_timeout_ms": 180000,
        "fixed_delay_ms": 5000,
        "calibration_tip_ms": 20,
        "post_stop_delay_ms": 250,
        "copy_retries": 3,
        "clip_wait_sec": 3.0,
        "paste_settle_ms": 150,
        "click_settle_ms": 120,
        "quit_ahk_on_finish": True,
    },
    "enter": {
        "keyword_regex": "(?i)(error|exception|failed|bug|todo|task|untitled|blender|vscode|cmd|powershell)",
        "capture_selection": False,
    },
}


def _parse_int_field(raw: Any, label: str, *, min_value: int = 1, max_value: int | None = None) -> int:
    text = str(raw).strip()
    if not text:
        raise ValueError(f"{label} is required.")
    try:
        val = int(text)
    except ValueError as exc:
        raise ValueError(f"{label} must be a whole number (got {raw!r}).") from exc
    if val < min_value:
        raise ValueError(f"{label} must be at least {min_value} (got {val}).")
    if max_value is not None and val > max_value:
        raise ValueError(f"{label} must be at most {max_value} (got {val}).")
    return val


def _parse_float_field(raw: Any, label: str, *, min_value: float = 0.1) -> float:
    text = str(raw).strip()
    if not text:
        raise ValueError(f"{label} is required.")
    try:
        val = float(text)
    except ValueError as exc:
        raise ValueError(f"{label} must be a number (got {raw!r}).") from exc
    if val < min_value:
        raise ValueError(f"{label} must be at least {min_value} (got {val}).")
    return val


def build_settings_update(base_settings: dict[str, Any], form_values: dict[str, Any]) -> dict[str, Any]:
    """Validate GUI Settings form values and merge into a copy of base_settings.

    Preserves all unknown top-level and nested keys.
    """
    updated = copy.deepcopy(base_settings) if isinstance(base_settings, dict) else {}

    perm_in = form_values.get("permissions") or {}
    preset = str(perm_in.get("preset", "auto")).strip().lower()
    if preset not in VALID_PRESETS:
        raise ValueError(
            f"Invalid permission preset {preset!r}. Expected one of: {', '.join(sorted(VALID_PRESETS))}."
        )
    perm_out = updated.setdefault("permissions", {})
    if not isinstance(perm_out, dict):
        perm_out = {}
        updated["permissions"] = perm_out
    perm_out["preset"] = preset

    existing_overrides = perm_out.get("overrides")
    overrides_out: dict[str, str] = dict(existing_overrides) if isinstance(existing_overrides, dict) else {}
    form_overrides = perm_in.get("overrides") or {}
    for tool_name in SETTINGS_ACTION_TOOLS:
        choice = str(form_overrides.get(tool_name, "Inherit")).strip().lower()
        if choice in ("", "inherit"):
            overrides_out.pop(tool_name, None)
        elif choice in _OVERRIDE_LABEL_TO_KEY:
            overrides_out[tool_name] = _OVERRIDE_LABEL_TO_KEY[choice]
        else:
            raise ValueError(f"Invalid override for {tool_name}: {choice!r}.")
    perm_out["overrides"] = overrides_out

    lim_in = form_values.get("limits") or {}
    lim_out = updated.setdefault("limits", {})
    if not isinstance(lim_out, dict):
        lim_out = {}
        updated["limits"] = lim_out
    int_limits = (
        ("max_turns", "Max Turns", 1, None),
        ("max_consecutive_errors", "Max Consecutive Errors", 1, None),
        ("max_tool_calls_per_turn", "Max Tool Calls / Turn", 1, None),
        ("default_command_timeout_sec", "Default Command Timeout (sec)", 1, None),
        ("max_command_timeout_sec", "Max Command Timeout (sec)", 1, None),
        ("max_file_read_lines", "Max File Read Lines", 1, None),
        ("max_list_dir_entries", "Max List Dir Entries", 1, None),
        ("max_list_dir_depth", "Max List Dir Depth", 1, None),
        ("max_output_chars", "Max Output Chars", 1, None),
        ("output_head_chars", "Output Head Chars", 0, None),
        ("output_tail_chars", "Output Tail Chars", 0, None),
    )
    for key, label, min_v, max_v in int_limits:
        lim_out[key] = _parse_int_field(lim_in.get(key), label, min_value=min_v, max_value=max_v)
    lim_out["ignore_max_turns"] = bool(lim_in.get("ignore_max_turns", False))

    if lim_out["default_command_timeout_sec"] > lim_out["max_command_timeout_sec"]:
        raise ValueError(
            "Default Command Timeout (sec) must be less than or equal to Max Command Timeout (sec)."
        )

    mem_in = form_values.get("memory") or {}
    mem_out = updated.setdefault("memory", {})
    if not isinstance(mem_out, dict):
        mem_out = {}
        updated["memory"] = mem_out
    mem_out["use_memory"] = bool(mem_in.get("use_memory", False))
    mem_out["max_chars"] = _parse_int_field(mem_in.get("max_chars"), "Memory Max Chars", min_value=1)

    hist_in = form_values.get("history") or {}
    hist_out = updated.setdefault("history", {})
    if not isinstance(hist_out, dict):
        hist_out = {}
        updated["history"] = hist_out
    hist_out["max_runs_kept"] = _parse_int_field(hist_in.get("max_runs_kept"), "History Max Runs Kept", min_value=1)

    orch_in = form_values.get("orchestrator") or {}
    orch_out = updated.setdefault("orchestrator", {})
    if not isinstance(orch_out, dict):
        orch_out = {}
        updated["orchestrator"] = orch_out
    orch_out["poll_interval_ms"] = _parse_int_field(orch_in.get("poll_interval_ms"), "Orchestrator Poll Interval (ms)", min_value=1)
    orch_out["capture_timeout_sec"] = _parse_int_field(orch_in.get("capture_timeout_sec"), "Capture Timeout (sec)", min_value=1)
    orch_out["needs_attention_failures"] = _parse_int_field(orch_in.get("needs_attention_failures"), "Needs Attention Failures", min_value=1)
    orch_out["auto_exit_on_finish"] = bool(orch_in.get("auto_exit_on_finish", True))
    orch_out["semi_manual"] = bool(orch_in.get("semi_manual", False))
    semi_action = str(orch_in.get("semi_manual_action", "paste_only")).strip().lower()
    if semi_action not in ("paste_only", "paste_and_send", "full_cycle"):
        raise ValueError(
            f"Invalid semi_manual_action {semi_action!r}. Expected: paste_only, paste_and_send, or full_cycle."
        )
    orch_out["semi_manual_action"] = semi_action

    ahk_in = form_values.get("ahk") or {}
    ahk_out = updated.setdefault("ahk", {})
    if not isinstance(ahk_out, dict):
        ahk_out = {}
        updated["ahk"] = ahk_out
    ahk_out["poll_interval_ms"] = _parse_int_field(ahk_in.get("poll_interval_ms"), "AHK Poll Interval (ms)", min_value=1)
    ahk_out["color_tolerance"] = _parse_int_field(ahk_in.get("color_tolerance"), "Color Tolerance", min_value=0, max_value=255)
    ahk_out["start_appear_timeout_ms"] = _parse_int_field(ahk_in.get("start_appear_timeout_ms"), "Start Appear Timeout (ms)", min_value=1)
    ahk_out["response_timeout_ms"] = _parse_int_field(ahk_in.get("response_timeout_ms"), "Response Timeout (ms)", min_value=1)
    ahk_out["fixed_delay_ms"] = _parse_int_field(ahk_in.get("fixed_delay_ms", 5000), "Fixed Delay (ms)", min_value=0)
    ahk_out["calibration_tip_ms"] = _parse_int_field(ahk_in.get("calibration_tip_ms", 20), "Calibration Tip (ms)", min_value=0)
    ahk_out["post_stop_delay_ms"] = _parse_int_field(ahk_in.get("post_stop_delay_ms"), "Post-Stop Delay (ms)", min_value=0)
    ahk_out["copy_retries"] = _parse_int_field(ahk_in.get("copy_retries"), "Copy Retries", min_value=1)
    ahk_out["clip_wait_sec"] = _parse_float_field(ahk_in.get("clip_wait_sec"), "Clipboard Wait (sec)", min_value=0.1)
    ahk_out["paste_settle_ms"] = _parse_int_field(ahk_in.get("paste_settle_ms"), "Paste Settle (ms)", min_value=0)
    ahk_out["click_settle_ms"] = _parse_int_field(ahk_in.get("click_settle_ms"), "Click Settle (ms)", min_value=0)
    ahk_out["quit_ahk_on_finish"] = bool(ahk_in.get("quit_ahk_on_finish", True))

    enter_in = form_values.get("enter") or {}
    enter_out = updated.setdefault("enter", {})
    if not isinstance(enter_out, dict):
        enter_out = {}
        updated["enter"] = enter_out
    keyword_regex = str(enter_in.get("keyword_regex", "")).strip()
    if keyword_regex:
        try:
            re.compile(keyword_regex)
        except re.error as exc:
            raise ValueError(f"Enter Keyword Regex is invalid: {exc}") from exc
    enter_out["keyword_regex"] = keyword_regex
    enter_out["capture_selection"] = bool(enter_in.get("capture_selection", False))

    return updated


def load_settings_from_disk(settings_path: Path) -> dict[str, Any]:
    data = safe_read_json(settings_path, default=None)
    if not isinstance(data, dict):
        raise ValueError(f"{settings_path.name} is empty or not a JSON object.")
    return data


def save_settings_atomic(settings_path: Path, data: dict[str, Any]) -> Path:
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(settings_path, data)
    return settings_path


def reset_settings_to_defaults(
    existing: dict[str, Any], *, active_model_id: str | None = None
) -> dict[str, Any]:
    """Reset editable sections to defaults while preserving paths, profile, and unknown keys."""
    result = copy.deepcopy(existing) if isinstance(existing, dict) else {}
    for section in ("permissions", "limits", "memory", "history", "orchestrator", "enter"):
        result[section] = copy.deepcopy(DEFAULT_EDITABLE_SETTINGS[section])
    ahk_section = result.get("ahk")
    if not isinstance(ahk_section, dict):
        ahk_section = {}
    else:
        ahk_section = copy.deepcopy(ahk_section)
    for k, v in DEFAULT_EDITABLE_SETTINGS["ahk"].items():
        ahk_section[k] = v
    result["ahk"] = ahk_section
    if active_model_id:
        result["profile"] = active_model_id
    return result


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


def format_undo_result_text(report: dict[str, Any]) -> tuple[str, bool]:
    """Format an executed undo report into (message, has_warnings)."""
    run_id = report.get("run_id", "")
    restored = report.get("restored", [])
    deleted = report.get("deleted", [])
    skipped = report.get("skipped_modified", [])
    already_missing = report.get("already_missing", [])
    warnings = report.get("warnings", [])
    errors = report.get("errors", [])
    has_warnings = bool(skipped or warnings)

    if not report.get("ok"):
        lines = [
            "\n".join(str(e) for e in errors)
            or str(report.get("error", "Undo failed."))
        ]
        if skipped:
            lines.append(f"\nSkipped (modified after creation, {len(skipped)}):")
            lines.extend(f"  - {p}" for p in skipped)
        for warn in warnings:
            lines.append(f"\nWarning: {warn}")
        return "\n".join(lines), True

    lines = [
        f"Undid run {run_id}: restored {len(restored)}, deleted {len(deleted)}."
    ]
    if skipped:
        lines.append(f"\nSkipped (modified after creation, {len(skipped)}):")
        lines.extend(f"  - {p}" for p in skipped)
    if already_missing:
        lines.append(f"\nAlready missing ({len(already_missing)}):")
        lines.extend(f"  - {p}" for p in already_missing)
    for warn in warnings:
        lines.append(f"\nWarning: {warn}")
    return "\n".join(lines), has_warnings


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
        model_id: str | None = None,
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
        raw_model = model_id if model_id is not None else settings.get("profile")
        self.active_model_id: str | None = (
            normalize_profile_name(raw_model)
            if isinstance(raw_model, str) and raw_model.strip()
            else None
        )
        self.event_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self.stop_event = threading.Event()
        self._stop_reason = "Stopped by user."
        self._approval_lock = threading.Lock()
        self._next_approval_id = 0
        self._pending_approval: _PendingApproval | None = None
        self._worker_lock = threading.Lock()
        self._worker_thread: threading.Thread | None = None
        self._queue_lock = threading.Lock()
        self._queue_active = False
        self._pause_after_current = False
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

    def reset_turns(self) -> bool:
        """Reset the turn counter to 0 for the active run or saved session.json."""
        machine = self.machine
        if machine is not None and isinstance(getattr(machine, "session", None), dict):
            machine.session["turn"] = 0
            if hasattr(machine, "_save_session"):
                try:
                    machine._save_session()
                except Exception:
                    pass
            return True
        session_path = self.paths["session_path"]
        if session_path.exists():
            data = safe_read_json(session_path, default=None)
            if isinstance(data, dict):
                data["turn"] = 0
                atomic_write_json(session_path, data)
                return True
        return False

    def read_health_badge(self) -> dict[str, str]:
        """Read latest bridge/orchestrator health from status.json or calibration state."""
        status_path = self.paths["status_path"]
        try:
            status = safe_read_json(status_path, default=None)
        except Exception:
            status = None

        if isinstance(status, dict):
            health = str(status.get("health", "") or "").strip().lower()
            state_val = str(status.get("state", "") or "").strip().lower()
            is_stale_exit_busy = (state_val == "exit" and health == "busy" and not self.running)
            if health in HEALTH_BADGE_STYLES and not is_stale_exit_busy:
                return {
                    "health": health,
                    "detail": str(status.get("health_detail", "") or status.get("message", "") or ""),
                    "state": str(status.get("state", "") or ""),
                    "turn": str(status.get("turn", 0)),
                    "source": str(status.get("source", "") or ""),
                }

        cal_path = self.get_calibration_path()
        try:
            ahk_cfg, warnings = load_effective_ahk_config(
                self.settings,
                self.repo_root,
                state_dir=self.paths["state_dir"],
                model_id=self.active_model_id,
                calibration_path=cal_path,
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
        if not cal_path.exists():
            detail_msg = (
                f"{cal_path} (or legacy state/ahk_calibration.json) not found. Run Ctrl+Alt+C in bridge.ahk."
                if self.active_model_id in (None, "gemini", "gemini_firefox")
                else f"{cal_path} not found. Run Ctrl+Alt+C in bridge.ahk."
            )
            return {
                "health": "uncalibrated",
                "detail": detail_msg,
                "state": "",
                "turn": "0",
                "source": "local",
            }
        comp = calibration_completeness(ahk_cfg, ahk_cfg)
        if not comp["complete"]:
            missing = ", ".join(comp["missing_labels"])
            return {
                "health": "uncalibrated",
                "detail": f"Incomplete calibration (missing: {missing}). Run Ctrl+Alt+C in bridge.ahk.",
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

    def get_calibration_path(self, model_id: str | None = None, *, for_write: bool = False) -> Path:
        eff_model = model_id if model_id is not None else self.active_model_id
        return resolve_calibration_path(self.paths["state_dir"], eff_model, for_write=for_write)

    def list_available_models(self) -> list[dict[str, Any]]:
        return list_models(repo_root=self.repo_root, state_dir=self.paths["state_dir"])

    def read_calibration_info(self, model_id: str | None = None) -> dict[str, Any]:
        """Read per-model (or legacy) calibration merged with effective profile settings for display."""
        eff_model = model_id if model_id is not None else self.active_model_id
        cal_path = self.get_calibration_path(eff_model)
        cal_exists = cal_path.exists()
        raw_cal: dict[str, Any] = {}
        warnings: list[str] = []
        if cal_exists:
            try:
                loaded = safe_read_json(cal_path, default=None)
                if isinstance(loaded, dict):
                    raw_cal = loaded
                else:
                    warnings.append("Calibration file is not a JSON object.")
            except Exception as exc:
                warnings.append(f"Could not read calibration file: {exc}")
        try:
            ahk_cfg, prof_warnings = load_effective_ahk_config(
                self.settings,
                self.repo_root,
                state_dir=self.paths["state_dir"],
                model_id=eff_model,
                calibration_path=cal_path,
            )
            warnings.extend(prof_warnings)
        except Exception as exc:
            ahk_cfg = {}
            warnings.append(f"Profile error: {exc}")

        chat_in_x = int(raw_cal.get("chat_input_x", 0) or 0)
        chat_in_y = int(raw_cal.get("chat_input_y", 0) or 0)
        stop_x = int(raw_cal.get("stop_btn_x", 0) or 0)
        stop_y = int(raw_cal.get("stop_btn_y", 0) or 0)
        copy_x = int(raw_cal.get("copy_btn_x", 0) or 0)
        copy_y = int(raw_cal.get("copy_btn_y", 0) or 0)
        hwnd = int(raw_cal.get("chat_hwnd", 0) or 0)
        copy_mode = str(ahk_cfg.get("copy_mode", "keyboard") or "keyboard").strip().lower()
        copy_steps = ahk_cfg.get("copy_steps") if isinstance(ahk_cfg.get("copy_steps"), list) else []
        comp = calibration_completeness(ahk_cfg, raw_cal)
        is_calibrated = cal_exists and bool(comp["complete"]) and not warnings
        return {
            "model_id": eff_model or "",
            "path": str(cal_path),
            "exists": cal_exists,
            "calibrated": is_calibrated,
            "chat_hwnd": hwnd,
            "chat_window_title_hint": str(raw_cal.get("chat_window_title_hint", "") or ""),
            "chat_input": (chat_in_x, chat_in_y),
            "stop_btn": (stop_x, stop_y),
            "stop_btn_idle_color": str(raw_cal.get("stop_btn_idle_color", "") or ""),
            "copy_btn": (copy_x, copy_y),
            "copy_mode": copy_mode,
            "copy_steps": copy_steps,
            "copy_steps_summary": format_copy_steps_summary(copy_steps),
            "step_coords": raw_cal.get("step_coords", {}) if isinstance(raw_cal.get("step_coords"), dict) else {},
            "click_points": extract_click_points(copy_steps),
            "completeness": comp,
            "warnings": warnings,
        }

    def clear_calibration(self, model_id: str | None = None) -> bool:
        """Delete the active model's calibration file so the user can recalibrate cleanly."""
        if self.running:
            raise RuntimeError("Cannot reset calibration while a run is active.")
        cal_path = self.get_calibration_path(model_id)
        if not cal_path.exists():
            return False
        cal_path.unlink()
        return True

    # ---------- Model template, runtime export & test_copy helpers ----------

    def load_model_template(self, model_id: str | None = None) -> dict[str, Any]:
        eff_model = model_id if model_id is not None else self.active_model_id
        if not eff_model:
            raise ProfileError("No active model selected.")
        return load_model(
            eff_model,
            repo_root=self.repo_root,
            state_dir=self.paths["state_dir"],
        )

    def export_runtime_config_for(self, model_id: str | None = None) -> Path:
        eff_model = model_id if model_id is not None else self.active_model_id
        return export_runtime_config(
            self.settings,
            self.repo_root,
            state_dir=self.paths["state_dir"],
            model_id=eff_model,
            gui_mode=True,
            suppress_tooltips=True,
        )

    def send_bridge_command(
        self,
        command: str,
        message: str = "",
        *,
        state: str | None = None,
        turn: int = 0,
    ) -> int:
        """Write a Python-sourced command to ipc/status.json for ahk/bridge.ahk."""
        status_path = self.paths["status_path"]
        last_id = 0
        try:
            existing = safe_read_json(status_path, default=None)
            if isinstance(existing, dict):
                last_id = int(existing.get("command_id", 0))
        except Exception:
            last_id = 0
        next_id = last_id + 1
        payload = {
            "state": str(state if state is not None else "idle"),
            "turn": int(turn),
            "command": str(command),
            "command_id": next_id,
            "message": str(message),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "source": "python",
        }
        status_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(status_path, payload)
        return next_id

    def reload_bridge_config(self, model_id: str | None = None) -> tuple[Path, int]:
        """Export state/ahk_runtime.json and ask ahk/bridge.ahk to reload it."""
        out_path = self.export_runtime_config_for(model_id=model_id)
        cmd_id = self.send_bridge_command(
            "reload_config",
            message=f"Reload config for model '{model_id or self.active_model_id or 'default'}'.",
        )
        return out_path, cmd_id

    def persist_active_model(self, model_id: str) -> Path:
        clean_id = normalize_profile_name(model_id)
        self.settings["profile"] = clean_id
        settings_path = self.repo_root / "config" / "settings.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(settings_path, self.settings)
        return settings_path

    def set_active_model(
        self,
        model_id: str,
        *,
        export_runtime: bool = True,
        notify_bridge: bool = False,
        persist_settings: bool = False,
    ) -> str:
        clean_id = normalize_profile_name(model_id)
        load_model(
            clean_id,
            repo_root=self.repo_root,
            state_dir=self.paths["state_dir"],
        )
        self.active_model_id = clean_id
        if persist_settings:
            self.persist_active_model(clean_id)
        if export_runtime:
            self.export_runtime_config_for(clean_id)
        if notify_bridge:
            self.send_bridge_command(
                "reload_config",
                message=f"Switched active model to '{clean_id}'.",
            )
        return clean_id

    def save_model_template(
        self,
        model_id: str,
        data: dict[str, Any],
        *,
        export_runtime: bool = True,
        notify_bridge: bool = False,
    ) -> Path:
        if self.running:
            raise RuntimeError("Cannot edit model templates while a run is active.")
        clean_id = normalize_profile_name(model_id)
        saved_path = save_user_model(
            clean_id,
            data,
            state_dir=self.paths["state_dir"],
            profiles_dir=self.repo_root / "ahk" / "profiles",
        )
        if export_runtime:
            self.export_runtime_config_for(self.active_model_id or clean_id)
        if notify_bridge:
            self.send_bridge_command(
                "reload_config",
                message=f"Saved override for model '{clean_id}'.",
            )
        return saved_path

    def reset_or_delete_model(
        self,
        model_id: str,
        *,
        export_runtime: bool = True,
        notify_bridge: bool = False,
    ) -> dict[str, Any]:
        if self.running:
            raise RuntimeError("Cannot reset model templates while a run is active.")
        clean_id = normalize_profile_name(model_id)
        result = delete_or_reset_model(
            clean_id,
            state_dir=self.paths["state_dir"],
            profiles_dir=self.repo_root / "ahk" / "profiles",
        )
        if export_runtime:
            self.export_runtime_config_for(self.active_model_id or clean_id)
        if notify_bridge:
            self.send_bridge_command(
                "reload_config",
                message=f"Reset model '{clean_id}'.",
            )
        return result

    def request_test_copy(self, model_id: str | None = None) -> int:
        """Ask ahk/bridge.ahk to execute the current copy_steps and report the clipboard preview."""
        if self.running:
            raise RuntimeError("Stop the active run before running Test Copy.")
        self.export_runtime_config_for(model_id=model_id)
        return self.send_bridge_command(
            "test_copy",
            message="Testing copy steps from Settings tab...",
        )

    def read_test_copy_result(self, command_id: int | None = None) -> dict[str, Any] | None:
        """Read test_copy_result from ipc/status.json if present (and optionally matching command_id)."""
        status_path = self.paths["status_path"]
        try:
            status = safe_read_json(status_path, default=None)
        except Exception:
            return None
        if not isinstance(status, dict):
            return None
        if status.get("command") != "test_copy_result":
            return None
        if command_id is not None and int(status.get("command_id", -1)) != int(command_id):
            return None
        res = status.get("test_copy_result")
        return dict(res) if isinstance(res, dict) else None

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

    def send_trigger_event(self, *, event_path: Path | None = None) -> bool:
        """Write an ahk_event.json trigger payload using saved calibration metadata (equivalent to Ctrl+Alt+S)."""
        info = self.read_calibration_info()
        if not info.get("calibrated"):
            return False
        target = event_path or (self.paths["ipc_dir"] / "ahk_event.json")
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "event": "trigger",
            "hwnd": int(info.get("chat_hwnd", 0) or 0),
            "title": str(info.get("chat_window_title_hint", "") or ""),
            "process": "gui",
            "keyword_match": "",
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        import json

        atomic_write_text(target, json.dumps(payload, indent=2) + "\n")
        return True

    def send_manual_capture_event(
        self,
        clipboard_text: str,
        *,
        incoming_path: Path | None = None,
        event_path: Path | None = None,
    ) -> dict[str, Any]:
        """Write clipboard text to ipc/incoming.json and emit manual_capture event (equivalent to Ctrl+Alt+M)."""
        candidate = strip_bom_and_invisible(clipboard_text)
        if not candidate.strip():
            return {
                "ok": False,
                "error": "Clipboard is empty. Copy the AI reply first, then click Manual Capture.",
                "chars": 0,
                "warn_no_brace": False,
            }
        inc_target = incoming_path or (self.paths["ipc_dir"] / "incoming.json")
        ev_target = event_path or (self.paths["ipc_dir"] / "ahk_event.json")
        inc_target.parent.mkdir(parents=True, exist_ok=True)
        ev_target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(inc_target, candidate)
        payload = {
            "event": "manual_capture",
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        atomic_write_json(ev_target, payload)
        return {
            "ok": True,
            "chars": len(candidate),
            "warn_no_brace": "{" not in candidate,
            "incoming_path": str(inc_target),
            "event_path": str(ev_target),
        }

    def start_run(
        self,
        task_text: str,
        *,
        workspace_path: str | Path | None = None,
        workflow: str = "do",
        mode: str = "guarded",
        skill_name: str | None = None,
        model_id: str | None = None,
        fresh: bool = False,
        use_memory: bool | None = None,
        auto_trigger: bool = True,
        manual_mode: bool = False,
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

        eff_model = model_id if model_id is not None else self.active_model_id
        machine = self._machine_factory(
            self.settings,
            workspace_override=ws_override,
            mode_override=norm_mode,
            workflow_override=norm_wf,
            skill=selected_skill,
            skills_dir=self.skills_dir,
            model_override=eff_model,
            on_status_change=self.on_status_change,
            on_approval_request=self.on_approval_request,
            on_log=self.on_log,
            on_finish=self.on_finish,
            stop_event=self.stop_event,
            use_memory_override=use_memory,
            quit_ahk_on_exit=False,
            manual_mode=manual_mode,
            gui_mode=True,
            suppress_tooltips=True,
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

        if auto_trigger:
            ev_path = getattr(machine, "ahk_event_path", None)
            if self.send_trigger_event(event_path=ev_path):
                self.event_queue.put(
                    {
                        "type": "log",
                        "level": "INFO",
                        "message": "Auto-sent trigger event on Start (equivalent to Ctrl+Alt+S).",
                    }
                )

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

    # ---------- Project memory helpers ----------

    def get_memory_config(self) -> tuple[bool, int]:
        return parse_memory_config(self.settings.get("memory"))

    def resolve_effective_workspace(self, workspace_path: str | Path | None = None) -> Path:
        if workspace_path is not None and str(workspace_path).strip():
            return validate_workspace_path(
                workspace_path, self.repo_root, must_exist=True
            )
        return self.paths["workspace_root"].resolve(strict=False)

    def get_memory_path_for(self, workspace_path: str | Path | None = None) -> Path:
        ws = self.resolve_effective_workspace(workspace_path)
        return get_memory_path(self.paths["state_dir"], ws)

    def read_project_memory(self, workspace_path: str | Path | None = None) -> tuple[Path, str, int]:
        ws = self.resolve_effective_workspace(workspace_path)
        _, max_chars = self.get_memory_config()
        mem_path = get_memory_path(self.paths["state_dir"], ws)
        content = read_memory(self.paths["state_dir"], ws)
        return mem_path, content, max_chars

    def save_project_memory(
        self, content: str, workspace_path: str | Path | None = None
    ) -> Path:
        ws = self.resolve_effective_workspace(workspace_path)
        return write_memory(self.paths["state_dir"], ws, content)

    def clear_project_memory(self, workspace_path: str | Path | None = None) -> tuple[Path, bool]:
        ws = self.resolve_effective_workspace(workspace_path)
        mem_path = get_memory_path(self.paths["state_dir"], ws)
        removed = clear_memory(self.paths["state_dir"], ws)
        return mem_path, removed

    # ---------- Saved routines helpers ----------

    def load_saved_routines(self) -> tuple[list[Routine], str]:
        """Return (routines, warning_message). Never raises on corrupt routine files."""
        try:
            return list_routines(self.paths["state_dir"]), ""
        except RoutineError as exc:
            return [], f"Failed to load routines: {exc}"
        except OSError as exc:
            return [], f"Failed to read routines directory: {exc}"

    def save_saved_routine(self, routine: Routine | dict[str, Any]) -> Path:
        return save_routine(self.paths["state_dir"], routine)

    def delete_saved_routine(self, name: str) -> bool:
        return delete_routine(self.paths["state_dir"], name)

    def start_routine(
        self,
        name: str,
        *,
        workspace_override: str | Path | None = None,
        workflow_override: str | None = None,
        mode_override: str | None = None,
        skill_override: str | None = None,
        model_override: str | None = None,
        use_memory: bool | None = None,
        fresh: bool = False,
    ) -> tuple[Any, Routine, str]:
        """Load a saved routine and start it while honoring its permission preset."""
        routine = load_routine(self.paths["state_dir"], name)
        ws_raw: str | Path | None = (
            workspace_override
            if workspace_override is not None and str(workspace_override).strip()
            else (routine.workspace or None)
        )
        eff_wf = (
            normalize_workflow(workflow_override)
            if workflow_override is not None
            else routine.workflow
        )
        eff_mode, mode_note = resolve_routine_preset(
            routine.preset,
            mode_override=mode_override,
        )
        eff_skill = skill_override if skill_override is not None else routine.skill
        eff_model = (
            model_override
            if model_override is not None and str(model_override).strip()
            else (routine.model or self.active_model_id)
        )
        eff_mem = (
            use_memory
            if use_memory is not None
            else (True if routine.use_memory else None)
        )
        machine = self.start_run(
            routine.task_template,
            workspace_path=ws_raw,
            workflow=eff_wf,
            mode=eff_mode,
            skill_name=eff_skill,
            model_id=eff_model,
            fresh=fresh,
            use_memory=eff_mem,
        )
        return machine, routine, mode_note

    # ---------- Sequential task queue helpers ----------

    @property
    def queue_running(self) -> bool:
        return self._queue_active and self.running

    def get_task_queue_path(self) -> Path:
        return get_queue_path(self.paths["state_dir"])

    def _should_quit_ahk(self) -> bool:
        cal_path = self.get_calibration_path()
        try:
            ahk_cfg, _ = load_effective_ahk_config(
                self.settings,
                self.repo_root,
                state_dir=self.paths["state_dir"],
                model_id=self.active_model_id,
                calibration_path=cal_path,
            )
            return bool(ahk_cfg.get("quit_ahk_on_finish", True))
        except Exception:
            raw_ahk = self.settings.get("ahk", {})
            return bool((raw_ahk if isinstance(raw_ahk, dict) else {}).get("quit_ahk_on_finish", True))

    def _delete_session_file_silent(self) -> None:
        session_path = self.paths["session_path"]
        try:
            session_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _write_terminal_status(
        self,
        *,
        command: str,
        message: str,
        turn: int = 0,
    ) -> int:
        status_path = self.paths["ipc_dir"] / "status.json"
        last_id = 0
        try:
            existing = safe_read_json(status_path, default=None)
            if isinstance(existing, dict):
                last_id = int(existing.get("command_id", 0))
        except Exception:
            last_id = 0
        next_id = last_id + 1
        payload = {
            "state": State.EXIT.value,
            "turn": int(turn),
            "command": command,
            "command_id": next_id,
            "message": message,
            "health": "ready",
            "health_detail": message,
            "consecutive_failures": 0,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "source": "python",
        }
        status_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(status_path, payload)
        return next_id

    def _emit_queue_update(
        self,
        q: TaskQueue,
        *,
        current_index: int | None = None,
        paused_reason: str = "",
    ) -> None:
        self.event_queue.put(
            {
                "type": "queue_update",
                "queue": q.to_dict(),
                "progress": format_queue_progress(q, current_index=current_index),
                "paused_reason": paused_reason,
                "queue_active": self._queue_active,
            }
        )

    def load_task_queue(self, *, recover_running: bool = False) -> tuple[TaskQueue, str]:
        with self._queue_lock:
            try:
                q = load_queue(self.paths["state_dir"])
            except QueueError as exc:
                return TaskQueue(), f"Failed to load task queue: {exc}"
            except OSError as exc:
                return TaskQueue(), f"Failed to read task queue file: {exc}"
            if recover_running and not self.running:
                recovered = False
                for item in q.items:
                    if item.status == "running":
                        mark_paused(
                            q,
                            item.id,
                            error="Interrupted before completion.",
                        )
                        recovered = True
                if recovered:
                    q.pause_after_current = False
                    save_queue(self.paths["state_dir"], q)
            self._pause_after_current = bool(q.pause_after_current)
            return q, ""

    def save_task_queue(self, q: TaskQueue) -> Path:
        with self._queue_lock:
            self._pause_after_current = bool(q.pause_after_current)
            return save_queue(self.paths["state_dir"], q)

    def add_queue_task(self, text: str) -> tuple[TaskQueue, QueueItem]:
        with self._queue_lock:
            q = load_queue(self.paths["state_dir"])
            item = add_item(q, text)
            save_queue(self.paths["state_dir"], q)
        self._emit_queue_update(q)
        return q, item

    def edit_queue_task(self, index_or_id: int | str, new_text: str) -> TaskQueue:
        with self._queue_lock:
            q = load_queue(self.paths["state_dir"])
            if self.running:
                for idx, it in enumerate(q.items):
                    if it.status == "running" and (it.id == index_or_id or idx == index_or_id):
                        raise QueueError("Cannot edit a currently running task.")
            edit_item(q, index_or_id, new_text)
            save_queue(self.paths["state_dir"], q)
        self._emit_queue_update(q)
        return q

    def remove_queue_task(self, index_or_id: int | str) -> TaskQueue:
        with self._queue_lock:
            q = load_queue(self.paths["state_dir"])
            if self.running:
                for idx, it in enumerate(q.items):
                    if it.status == "running" and (it.id == index_or_id or idx == index_or_id):
                        raise QueueError("Cannot remove a currently running task.")
            remove_item(q, index_or_id)
            save_queue(self.paths["state_dir"], q)
        self._emit_queue_update(q)
        return q

    def move_queue_task_up(self, index_or_id: int | str) -> TaskQueue:
        with self._queue_lock:
            q = load_queue(self.paths["state_dir"])
            if self.running:
                for idx, it in enumerate(q.items):
                    if it.status == "running" and (it.id == index_or_id or idx == index_or_id):
                        raise QueueError("Cannot reorder a currently running task.")
            move_up(q, index_or_id)
            save_queue(self.paths["state_dir"], q)
        self._emit_queue_update(q)
        return q

    def move_queue_task_down(self, index_or_id: int | str) -> TaskQueue:
        with self._queue_lock:
            q = load_queue(self.paths["state_dir"])
            if self.running:
                for idx, it in enumerate(q.items):
                    if it.status == "running" and (it.id == index_or_id or idx == index_or_id):
                        raise QueueError("Cannot reorder a currently running task.")
            move_down(q, index_or_id)
            save_queue(self.paths["state_dir"], q)
        self._emit_queue_update(q)
        return q

    def clear_task_queue(self, *, completed_only: bool = False) -> tuple[TaskQueue, int]:
        with self._queue_lock:
            if self.running and not completed_only:
                raise QueueError("Stop the active run before clearing all tasks.")
            q = load_queue(self.paths["state_dir"])
            removed = clear_queue(q, completed_only=completed_only)
            if not q.items:
                self._pause_after_current = False
            save_queue(self.paths["state_dir"], q)
        self._emit_queue_update(q)
        return q, removed

    def set_queue_auto_advance(self, enabled: bool) -> TaskQueue:
        with self._queue_lock:
            q = load_queue(self.paths["state_dir"])
            q.auto_advance = bool(enabled)
            save_queue(self.paths["state_dir"], q)
        self._emit_queue_update(q)
        return q

    def set_queue_pause_after_current(self, enabled: bool) -> TaskQueue:
        with self._queue_lock:
            q = load_queue(self.paths["state_dir"])
            q.pause_after_current = bool(enabled)
            self._pause_after_current = bool(enabled)
            save_queue(self.paths["state_dir"], q)
        self._emit_queue_update(q)
        return q

    def _resolve_queue_shared_settings(
        self,
        q: TaskQueue,
        *,
        workspace_path: str | Path | None = None,
        workflow: str | None = None,
        mode: str | None = None,
        skill_name: str | None = None,
        model_id: str | None = None,
        use_memory: bool | None = None,
    ) -> tuple[dict[str, Any], Path | None, str, str, Skill | None, str | None, bool | None]:
        existing = dict(q.shared_settings)

        raw_ws: str | Path | None
        if workspace_path is not None:
            raw_ws = str(workspace_path).strip() or None
        else:
            raw_ws = existing.get("workspace")

        ws_override: Path | None = None
        if raw_ws is not None and str(raw_ws).strip():
            ws_override = validate_workspace_path(raw_ws, self.repo_root, must_exist=True)

        raw_wf = (
            workflow
            if workflow is not None
            else (existing.get("workflow") or self.settings.get("workflow", "do"))
        )
        eff_wf = normalize_workflow(str(raw_wf))

        raw_mode = (
            mode
            if mode is not None
            else (
                existing.get("mode")
                or (self.settings.get("permissions", {}) or {}).get("preset", "guarded")
            )
        )
        eff_mode = str(raw_mode).strip().lower()
        if eff_mode not in VALID_PRESETS:
            raise ValueError(
                f"Invalid permission preset {raw_mode!r}. Expected one of: {', '.join(VALID_PRESETS)}."
            )

        if skill_name is not None:
            raw_skill = str(skill_name).strip() or None
        else:
            raw_skill = existing.get("skill")
        selected_skill: Skill | None = None
        if raw_skill:
            selected_skill = load_skill(str(raw_skill), skills_dir=self.skills_dir)

        if use_memory is not None:
            eff_use_mem: bool | None = bool(use_memory)
        elif "use_memory" in existing:
            eff_use_mem = existing["use_memory"]
        else:
            eff_use_mem = None

        raw_model = (
            model_id
            if model_id is not None
            else (existing.get("model") or self.active_model_id)
        )
        eff_model: str | None = (
            normalize_profile_name(str(raw_model))
            if isinstance(raw_model, str) and raw_model.strip()
            else None
        )

        shared = {
            "workspace": str(ws_override) if ws_override is not None else None,
            "workflow": eff_wf,
            "mode": eff_mode,
            "skill": selected_skill.name if selected_skill is not None else None,
            "model": eff_model,
            "use_memory": eff_use_mem,
        }
        return shared, ws_override, eff_wf, eff_mode, selected_skill, eff_model, eff_use_mem

    def start_queue(
        self,
        *,
        workspace_path: str | Path | None = None,
        workflow: str | None = None,
        mode: str | None = None,
        skill_name: str | None = None,
        model_id: str | None = None,
        use_memory: bool | None = None,
        auto_advance: bool | None = None,
        auto_trigger: bool = True,
    ) -> TaskQueue:
        """Run pending queued tasks sequentially with a fresh session per task."""
        if self.running:
            raise RuntimeError("An agent run is already in progress.")

        with self._queue_lock:
            q = load_queue(self.paths["state_dir"])
            if not q.items:
                raise QueueError("Task queue is empty.")
            if auto_advance is not None:
                q.auto_advance = bool(auto_advance)
            shared, ws_override, eff_wf, eff_mode, selected_skill, eff_model, eff_use_mem = (
                self._resolve_queue_shared_settings(
                    q,
                    workspace_path=workspace_path,
                    workflow=workflow,
                    mode=mode,
                    skill_name=skill_name,
                    model_id=model_id,
                    use_memory=use_memory,
                )
            )
            if next_pending(q) is None:
                raise QueueError("No pending tasks in queue.")
            q.shared_settings = shared
            self._pause_after_current = bool(q.pause_after_current)
            save_queue(self.paths["state_dir"], q)

        self.stop_event.clear()
        self._stop_reason = "Stopped by user."
        self._queue_active = True

        def _queue_worker() -> None:
            error_msg = ""
            paused_reason = ""
            queue_done = False
            tasks_executed = 0
            try:
                while True:
                    with self._queue_lock:
                        cur_q = load_queue(self.paths["state_dir"])
                        nxt = next_pending(cur_q)
                        if nxt is None:
                            has_unresolved = any(
                                it.status in ("failed", "paused") for it in cur_q.items
                            )
                            cur_q.pause_after_current = False
                            self._pause_after_current = False
                            if not has_unresolved:
                                cur_q.active_index = None
                                save_queue(self.paths["state_dir"], cur_q)
                                queue_done = True
                                done_cnt = sum(1 for it in cur_q.items if it.status == "done")
                                skip_cnt = sum(1 for it in cur_q.items if it.status == "skipped")
                                self._emit_queue_update(cur_q, paused_reason="")
                                self.event_queue.put(
                                    {
                                        "type": "queue_complete",
                                        "total": len(cur_q.items),
                                        "done": done_cnt,
                                        "skipped": skip_cnt,
                                    }
                                )
                                self._write_terminal_status(
                                    command="notify",
                                    message=(
                                        f"EXIT: Queue complete ({done_cnt} done, {skip_cnt} skipped)."
                                    ),
                                )
                            else:
                                save_queue(self.paths["state_dir"], cur_q)
                                self._emit_queue_update(cur_q, paused_reason="unresolved")
                            break

                        idx, item = nxt
                        item_id = item.id
                        item_text = item.text
                        auto_adv = bool(cur_q.auto_advance)
                        notice = (
                            STANDALONE_TASK_NOTE
                            if auto_adv and (idx > 0 or tasks_executed > 0)
                            else None
                        )
                        mark_running(cur_q, item_id)
                        save_queue(self.paths["state_dir"], cur_q)
                        progress_lbl = format_queue_progress(cur_q, current_index=idx)

                    self.write_task(item_text)
                    self._delete_session_file_silent()
                    self._emit_queue_update(cur_q, current_index=idx)
                    self.event_queue.put(
                        {
                            "type": "log",
                            "level": "INFO",
                            "message": f"Queue starting {progress_lbl}: {item_text[:100]}",
                        }
                    )

                    machine = self._machine_factory(
                        self.settings,
                        workspace_override=ws_override,
                        mode_override=eff_mode,
                        workflow_override=eff_wf,
                        skill=selected_skill,
                        skills_dir=self.skills_dir,
                        model_override=eff_model,
                        on_status_change=self.on_status_change,
                        on_approval_request=self.on_approval_request,
                        on_log=self.on_log,
                        on_finish=self.on_finish,
                        stop_event=self.stop_event,
                        use_memory_override=eff_use_mem,
                        quit_ahk_on_exit=False,
                        standalone_task_notice=notice,
                        fail_on_blocked=True,
                    )
                    self.machine = machine

                    if auto_trigger:
                        ev_path = getattr(machine, "ahk_event_path", None)
                        if self.send_trigger_event(event_path=ev_path):
                            self.event_queue.put(
                                {
                                    "type": "log",
                                    "level": "INFO",
                                    "message": f"Auto-sent trigger event for {progress_lbl}.",
                                }
                            )

                    crashed_err = ""
                    try:
                        machine.run()
                    except Exception as exc:
                        crashed_err = str(exc)
                        self.event_queue.put(
                            {
                                "type": "log",
                                "level": "ERROR",
                                "message": f"Queue task {progress_lbl} crashed: {exc}",
                            }
                        )
                    finally:
                        self.machine = None

                    tasks_executed += 1
                    summary_dict = getattr(machine, "last_run_summary", None) or {}
                    run_id = summary_dict.get("run_id") or getattr(
                        getattr(machine, "run_history", None), "run_id", None
                    )
                    run_status = str(
                        summary_dict.get("status")
                        or getattr(machine, "_run_status", "completed")
                    ).strip().lower()
                    finish_summary = str(
                        getattr(machine, "_finish_summary", "")
                        or summary_dict.get("finish_summary", "")
                    ).strip()
                    self._delete_session_file_silent()

                    with self._queue_lock:
                        after_q = load_queue(self.paths["state_dir"])
                        if crashed_err:
                            mark_failed(after_q, item_id, error=crashed_err, run_id=run_id)
                            after_q.pause_after_current = False
                            self._pause_after_current = False
                            save_queue(self.paths["state_dir"], after_q)
                            paused_reason = "failed"
                            self._emit_queue_update(
                                after_q, current_index=idx, paused_reason=paused_reason
                            )
                            self.event_queue.put(
                                {
                                    "type": "queue_paused",
                                    "reason": paused_reason,
                                    "item_id": item_id,
                                    "index": idx,
                                    "error": crashed_err,
                                }
                            )
                            break

                        if self.stop_event.is_set() or run_status in ("aborted", "quit_hotkey"):
                            stop_msg = finish_summary or self._stop_reason or "Stopped by user."
                            mark_paused(after_q, item_id, error=stop_msg, run_id=run_id)
                            after_q.pause_after_current = False
                            self._pause_after_current = False
                            save_queue(self.paths["state_dir"], after_q)
                            paused_reason = "stopped"
                            self._emit_queue_update(
                                after_q, current_index=idx, paused_reason=paused_reason
                            )
                            self.event_queue.put(
                                {
                                    "type": "queue_paused",
                                    "reason": paused_reason,
                                    "item_id": item_id,
                                    "index": idx,
                                    "error": stop_msg,
                                }
                            )
                            self._write_terminal_status(
                                command="notify",
                                message=f"EXIT: {stop_msg}",
                            )
                            break

                        if run_status == "failed":
                            fail_msg = finish_summary or "Task failed."
                            mark_failed(after_q, item_id, error=fail_msg, run_id=run_id)
                            after_q.pause_after_current = False
                            self._pause_after_current = False
                            save_queue(self.paths["state_dir"], after_q)
                            paused_reason = "failed"
                            self._emit_queue_update(
                                after_q, current_index=idx, paused_reason=paused_reason
                            )
                            self.event_queue.put(
                                {
                                    "type": "queue_paused",
                                    "reason": paused_reason,
                                    "item_id": item_id,
                                    "index": idx,
                                    "error": fail_msg,
                                }
                            )
                            break

                        mark_done(
                            after_q,
                            item_id,
                            run_id=run_id,
                            summary=finish_summary or "Completed.",
                        )
                        pending_left = remaining_pending_count(after_q)
                        should_pause_after = bool(
                            self._pause_after_current or after_q.pause_after_current
                        )
                        auto_adv_now = bool(after_q.auto_advance)
                        if pending_left == 0:
                            has_unresolved = any(
                                it.status in ("failed", "paused") for it in after_q.items
                            )
                            after_q.pause_after_current = False
                            self._pause_after_current = False
                            if not has_unresolved:
                                after_q.active_index = None
                                save_queue(self.paths["state_dir"], after_q)
                                queue_done = True
                                done_cnt = sum(1 for it in after_q.items if it.status == "done")
                                skip_cnt = sum(1 for it in after_q.items if it.status == "skipped")
                                self._emit_queue_update(after_q, paused_reason="")
                                self.event_queue.put(
                                    {
                                        "type": "queue_complete",
                                        "total": len(after_q.items),
                                        "done": done_cnt,
                                        "skipped": skip_cnt,
                                    }
                                )
                                self._write_terminal_status(
                                    command="notify",
                                    message=(
                                        f"EXIT: Queue complete ({done_cnt} done, {skip_cnt} skipped)."
                                    ),
                                )
                            else:
                                save_queue(self.paths["state_dir"], after_q)
                                paused_reason = "unresolved"
                                self._emit_queue_update(
                                    after_q, current_index=idx, paused_reason=paused_reason
                                )
                            break

                        if should_pause_after or not auto_adv_now:
                            paused_reason = (
                                "pause_after_current" if should_pause_after else "manual_advance"
                            )
                            after_q.pause_after_current = False
                            self._pause_after_current = False
                            save_queue(self.paths["state_dir"], after_q)
                            self._emit_queue_update(
                                after_q, current_index=idx, paused_reason=paused_reason
                            )
                            self.event_queue.put(
                                {
                                    "type": "queue_paused",
                                    "reason": paused_reason,
                                    "item_id": item_id,
                                    "index": idx,
                                    "error": "",
                                }
                            )
                            break

                        save_queue(self.paths["state_dir"], after_q)
                        self._emit_queue_update(after_q, current_index=idx, paused_reason="")
            except Exception as exc:
                error_msg = str(exc)
                self.event_queue.put(
                    {"type": "log", "level": "ERROR", "message": f"Queue worker crashed: {exc}"}
                )
            finally:
                self._queue_active = False
                self.machine = None
                self.event_queue.put(
                    {
                        "type": "worker_exit",
                        "error": error_msg,
                        "queue_mode": True,
                        "paused_reason": paused_reason,
                        "queue_complete": queue_done,
                    }
                )

        thread = threading.Thread(target=_queue_worker, name="NoKeyAgentQueueWorker", daemon=True)
        with self._worker_lock:
            self._worker_thread = thread
        thread.start()
        return q

    def _find_recoverable_item_id(self, q: TaskQueue, item_id: str | None = None) -> str:
        if item_id is not None and item_id.strip():
            target = item_id.strip()
            for it in q.items:
                if it.id == target:
                    if it.status not in ("failed", "paused"):
                        raise QueueError(
                            f"Task {target!r} has status {it.status!r}; only failed or paused tasks can be retried/skipped."
                        )
                    return it.id
            raise QueueError(f"Queue item id {target!r} not found.")
        for it in q.items:
            if it.status in ("failed", "paused"):
                return it.id
        raise QueueError("No failed or paused task found in queue.")

    def retry_failed_task(
        self,
        item_id: str | None = None,
        *,
        auto_trigger: bool = True,
    ) -> TaskQueue:
        if self.running:
            raise RuntimeError("Stop the active run before retrying a queued task.")
        with self._queue_lock:
            q = load_queue(self.paths["state_dir"])
            target_id = self._find_recoverable_item_id(q, item_id)
            reset_item_for_retry(q, target_id)
            q.pause_after_current = False
            self._pause_after_current = False
            save_queue(self.paths["state_dir"], q)
        self._delete_session_file_silent()
        return self.start_queue(auto_trigger=auto_trigger)

    def skip_failed_task(
        self,
        item_id: str | None = None,
        *,
        auto_trigger: bool = True,
        resume_if_auto: bool = True,
    ) -> TaskQueue:
        if self.running:
            raise RuntimeError("Stop the active run before skipping a queued task.")
        with self._queue_lock:
            q = load_queue(self.paths["state_dir"])
            target_id = self._find_recoverable_item_id(q, item_id)
            mark_skipped(q, target_id, reason="Skipped by user.")
            q.pause_after_current = False
            self._pause_after_current = False
            pending_left = remaining_pending_count(q)
            has_unresolved = any(it.status in ("failed", "paused") for it in q.items)
            if pending_left == 0 and not has_unresolved:
                q.active_index = None
            save_queue(self.paths["state_dir"], q)
        self._delete_session_file_silent()
        self._emit_queue_update(q)
        if pending_left == 0 and not has_unresolved:
            done_cnt = sum(1 for it in q.items if it.status == "done")
            skip_cnt = sum(1 for it in q.items if it.status == "skipped")
            self.event_queue.put(
                {
                    "type": "queue_complete",
                    "total": len(q.items),
                    "done": done_cnt,
                    "skipped": skip_cnt,
                }
            )
            self._write_terminal_status(
                command="notify",
                message=f"EXIT: Queue complete ({done_cnt} done, {skip_cnt} skipped).",
            )
            return q
        if resume_if_auto and q.auto_advance and pending_left > 0:
            return self.start_queue(auto_trigger=auto_trigger)
        return q

    def stop_queue(self, reason: str = "Queue stopped by user.") -> None:
        cleaned = reason.strip() or "Queue stopped by user."
        if self.running:
            self.request_stop(cleaned)
            return
        with self._queue_lock:
            try:
                q = load_queue(self.paths["state_dir"])
                q.pause_after_current = False
                self._pause_after_current = False
                save_queue(self.paths["state_dir"], q)
            except QueueError:
                q = TaskQueue()
        self._write_terminal_status(command="notify", message=f"EXIT: {cleaned}")
        self._emit_queue_update(q, paused_reason="stopped")


class _Tooltip:
    """Lightweight delayed hover tooltip for tkinter/ttk widgets."""

    def __init__(self, tk_mod: Any, widget: Any, text: str, delay_ms: int = 450) -> None:
        self._tk = tk_mod
        self._widget = widget
        self._text = text
        self._delay_ms = delay_ms
        self._after_id: str | None = None
        self._tip: Any | None = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")
        widget.bind("<Destroy>", self._hide, add="+")

    def _schedule(self, _event: Any = None) -> None:
        self._cancel()
        try:
            self._after_id = self._widget.after(self._delay_ms, self._show)
        except Exception:
            self._after_id = None

    def _cancel(self) -> None:
        if self._after_id is not None:
            try:
                self._widget.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

    def _show(self) -> None:
        self._after_id = None
        if self._tip is not None:
            return
        try:
            x = self._widget.winfo_rootx() + 14
            y = self._widget.winfo_rooty() + self._widget.winfo_height() + 4
            tip = self._tk.Toplevel(self._widget)
            tip.wm_overrideredirect(True)
            tip.wm_geometry(f"+{x}+{y}")
            lbl = self._tk.Label(
                tip,
                text=self._text,
                justify=self._tk.LEFT,
                background="#ffffe0",
                foreground="#1f2328",
                relief=self._tk.SOLID,
                borderwidth=1,
                padx=6,
                pady=3,
                wraplength=320,
                font=("Segoe UI", 8),
            )
            lbl.pack()
            self._tip = tip
        except Exception:
            self._tip = None

    def _hide(self, _event: Any = None) -> None:
        self._cancel()
        if self._tip is not None:
            try:
                self._tip.destroy()
            except Exception:
                pass
            self._tip = None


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
        initial_use_memory: bool | None = None,
        initial_model: str | None = None,
    ) -> None:
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk

        self.tk = tk
        self.ttk = ttk
        self.filedialog = filedialog
        self.messagebox = messagebox
        self.controller = controller
        if initial_model is not None and str(initial_model).strip():
            self.active_model_id: str | None = normalize_profile_name(initial_model)
            self.controller.active_model_id = self.active_model_id
        else:
            self.active_model_id = self.controller.active_model_id

        self.root = tk.Tk()
        self.root.title("NoKeyAgent Control Window")
        self.root.geometry("1060x760")
        self.root.minsize(880, 620)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._poll_job: str | None = None
        self._health_job: str | None = None
        self._active_modal: _ApprovalModal | None = None
        self._settings_win: Any | None = None
        self._settings_notebook: Any | None = None
        self._popout_windows: dict[str, dict[str, Any]] = {}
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
        try:
            default_use_mem, default_mem_cap = self.controller.get_memory_config()
        except ValueError:
            default_use_mem, default_mem_cap = False, 2000
        start_use_mem = default_use_mem if initial_use_memory is None else bool(initial_use_memory)
        self._memory_max_chars = default_mem_cap
        self.use_memory_var = tk.BooleanVar(value=start_use_mem)
        self.memory_path_var = tk.StringVar(value="")
        self.memory_stats_var = tk.StringVar(value="")
        self.routine_detail_var = tk.StringVar(value="Select a saved routine to view its details.")
        self._routines_by_name: dict[str, Routine] = {}
        self.queue_progress_var = tk.StringVar(value="Queue: empty")
        self.queue_auto_advance_var = tk.BooleanVar(value=True)
        self.queue_pause_after_var = tk.BooleanVar(value=False)
        self.queue_banner_var = tk.StringVar(value="")
        self._queue_items_by_id: dict[str, QueueItem] = {}
        self._queue_paused_reason: str = ""

        self._models_by_id: dict[str, dict[str, Any]] = {}
        self._model_label_to_id: dict[str, str] = {}
        self._model_id_to_label: dict[str, str] = {}
        self._editing_copy_steps: list[dict[str, Any]] = []
        self._settings_loading: bool = False
        self._settings_dirty: bool = False
        self._settings_click_points_changed: bool = False
        self._selected_settings_model_id: str = self.active_model_id or ""
        self._last_notice_id: int = 0
        self._last_outgoing_sig: tuple[bool, int, int] | None = None
        self.outgoing_meta_var = tk.StringVar(value="ipc/outgoing.txt: (empty)")
        self.settings_model_var = tk.StringVar(value="")
        self.settings_display_name_var = tk.StringVar(value="")
        self.settings_title_hint_var = tk.StringVar(value="")
        self.settings_stop_mode_var = tk.StringVar(value=STOP_DETECT_MODE_KEY_TO_LABEL["match_idle"])
        self.settings_fixed_delay_sec_var = tk.StringVar(value="5")
        self.settings_send_method_var = tk.StringVar(value=SEND_METHOD_KEY_TO_LABEL["enter"])
        self.settings_focus_input_var = tk.BooleanVar(value=True)
        self.settings_meta_var = tk.StringVar(value="")
        self.settings_dirty_var = tk.StringVar(value="")
        self.settings_cal_status_var = tk.StringVar(value="")
        self.settings_test_copy_var = tk.StringVar(value="Test Copy: not run yet.")
        self._pending_test_copy_cmd_id: int | None = None
        self._last_health_state: str = "unknown"

        # Phase 12: config/settings.json editor variables
        self.app_perm_preset_var = tk.StringVar(value="auto")
        self.app_perm_override_vars: dict[str, Any] = {
            tool: tk.StringVar(value="Inherit") for tool in SETTINGS_ACTION_TOOLS
        }
        self.app_limit_vars: dict[str, Any] = {
            key: tk.StringVar(value=str(val))
            for key, val in DEFAULT_EDITABLE_SETTINGS["limits"].items()
            if key != "ignore_max_turns"
        }
        self.app_ignore_max_turns_var = tk.BooleanVar(value=False)
        self.app_use_memory_var = tk.BooleanVar(value=False)
        self.app_memory_max_chars_var = tk.StringVar(value="2000")
        self.app_history_max_runs_var = tk.StringVar(value="20")
        self.app_orch_vars: dict[str, Any] = {
            "poll_interval_ms": tk.StringVar(value="250"),
            "capture_timeout_sec": tk.StringVar(value="240"),
            "needs_attention_failures": tk.StringVar(value="2"),
        }
        self.app_orch_auto_exit_var = tk.BooleanVar(value=True)
        self.app_orch_semi_manual_var = tk.BooleanVar(value=False)
        self.app_orch_semi_manual_action_var = tk.StringVar(value="paste_only")
        self.app_ahk_vars: dict[str, Any] = {
            key: tk.StringVar(value=str(val))
            for key, val in DEFAULT_EDITABLE_SETTINGS["ahk"].items()
            if key != "quit_ahk_on_finish"
        }
        self.app_ahk_quit_on_finish_var = tk.BooleanVar(value=True)
        self.app_enter_regex_var = tk.StringVar(value="")
        self.app_enter_capture_sel_var = tk.BooleanVar(value=False)
        self.app_paths_vars: dict[str, Any] = {
            key: tk.StringVar(value="")
            for key in ("base_dir", "workspace_root", "ipc_dir", "state_dir", "log_file")
        }
        self.app_show_advanced_var = tk.BooleanVar(value=False)
        self.app_settings_status_var = tk.StringVar(
            value="Changes to config/settings.json apply on the next run."
        )

        self.status_msg_var = tk.StringVar(value="Ready. Enter a task and click Start.")

        self._build_ui(skill_choices)
        self._update_skill_info()
        self._update_mode_display()
        self._refresh_health_badge()
        self._refresh_memory_tab()
        routine_warn = self._refresh_routines_tab()
        queue_warn = self._refresh_queue_panel(recover_running=True)
        self._load_app_settings_into_ui()

        initial_task = self.controller.read_initial_task()
        if initial_task.strip():
            self.task_text.insert("1.0", initial_task.strip())

        if skill_warn:
            self._append_log("WARN", skill_warn)
        if routine_warn:
            self._append_log("WARN", routine_warn)
        if queue_warn:
            self._append_log("WARN", queue_warn)

        self._poll_job = self.root.after(100, self._poll_queue)
        self._health_job = self.root.after(2000, self._poll_health_idle)

    def _build_ui(self, skill_choices: list[str]) -> None:
        tk = self.tk
        ttk = self.ttk

        menubar = tk.Menu(self.root)
        file_menu = tk.Menu(menubar, tearoff=0)
        file_menu.add_command(label="Open Outgoing File", command=self._on_open_outgoing_file)
        file_menu.add_command(label="Open Logs", command=self._on_open_logs)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self._on_close)
        menubar.add_cascade(label="File", menu=file_menu)

        settings_menu = tk.Menu(menubar, tearoff=0)
        settings_menu.add_command(label="Open Settings...", command=self._on_open_settings)
        settings_menu.add_command(label="Calibrate Target Window...", command=self._on_open_calibration)
        menubar.add_cascade(label="Settings", menu=settings_menu)

        tools_menu = tk.Menu(menubar, tearoff=0)
        tools_menu.add_command(label="Undo Last Run", command=self._on_undo_last)
        tools_menu.add_command(label="History", command=self._on_open_history)
        tools_menu.add_command(label="Run Doctor", command=self._on_run_doctor)
        menubar.add_cascade(label="Tools", menu=tools_menu)
        self.root.configure(menu=menubar)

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
        _Tooltip(tk, self.browse_btn, "Pick a target workspace folder for the agent to operate in.")
        self.default_ws_btn = ttk.Button(setup, text="Default", command=self._reset_workspace)
        self.default_ws_btn.grid(row=0, column=5, padx=(0, 10))
        _Tooltip(tk, self.default_ws_btn, "Reset the workspace path back to the default from settings.json.")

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
        _Tooltip(tk, self.workflow_cb, "ask = answer only, plan = propose a plan first, do = execute tools directly.")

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
        _Tooltip(tk, self.mode_cb, "auto = allow safe tools automatically, guarded = ask before writes/commands, read_only = block modifications.")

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
        _Tooltip(tk, self.skill_cb, "Optional prompt/behavior preset injected into the initial prompt.")

        ttk.Label(
            setup,
            textvariable=self.health_detail_var,
            foreground="#444444",
            wraplength=920,
            justify=tk.LEFT,
        ).grid(row=2, column=0, columnspan=7, sticky="w", pady=(6, 0))

        ttk.Label(
            setup,
            textvariable=self.skill_info_var,
            foreground="#333333",
            font=("Segoe UI", 8),
        ).grid(row=3, column=0, columnspan=7, sticky="w", pady=(4, 0))

        # --- Row 1: Task Box + Start / Stop / Fresh ---
        task_frame = ttk.LabelFrame(main, text="Task (written to ipc/task.txt on Start)", padding=6)
        task_frame.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        task_frame.columnconfigure(0, weight=1)
        task_frame.rowconfigure(1, weight=1)

        task_hdr = ttk.Frame(task_frame)
        task_hdr.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 2))

        self.task_text = tk.Text(task_frame, height=3, wrap=tk.WORD, font=("Segoe UI", 9))
        self._make_popout_button(
            task_hdr,
            key="task",
            title="Task (ipc/task.txt)",
            source_widget=self.task_text,
            editable=True,
            font=("Segoe UI", 10),
            width=9,
        ).pack(side=tk.RIGHT, padx=(0, 8))
        task_scroll = ttk.Scrollbar(task_frame, orient=tk.VERTICAL, command=self.task_text.yview)
        self.task_text.configure(yscrollcommand=task_scroll.set)
        self.task_text.grid(row=1, column=0, sticky="nsew")
        task_scroll.grid(row=1, column=1, sticky="ns", padx=(0, 8))

        run_btns = ttk.Frame(task_frame)
        run_btns.grid(row=1, column=2, sticky="ns")
        self.start_btn = ttk.Button(run_btns, text="Start", width=14, command=self._on_start)
        self.start_btn.pack(pady=(0, 4))
        _Tooltip(tk, self.start_btn, "Save the task to ipc/task.txt and start the agent run.")
        self.stop_btn = ttk.Button(
            run_btns, text="Stop", width=14, command=self._on_stop, state=tk.DISABLED
        )
        self.stop_btn.pack(pady=(0, 4))
        _Tooltip(tk, self.stop_btn, "Politely stop the active run after the current step.")
        self.manual_capture_btn = ttk.Button(
            run_btns, text="Manual Capture", width=14, command=self._on_manual_capture
        )
        self.manual_capture_btn.pack()
        _Tooltip(tk, self.manual_capture_btn, "Send the AI reply currently in your clipboard to the agent (same as Ctrl+Alt+M).")

        task_bottom = ttk.Frame(task_frame)
        task_bottom.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(6, 0))
        self.manual_mode_var = tk.BooleanVar(value=False)
        self.manual_mode_chk = ttk.Checkbutton(
            task_bottom,
            text="Manual Mode",
            variable=self.manual_mode_var,
            command=self._on_manual_mode_toggled,
        )
        self.manual_mode_chk.pack(side=tk.RIGHT)
        _Tooltip(tk, self.manual_mode_chk, "Disable auto-send/auto-copy. Auto-copies outgoing.txt to your clipboard so you can paste it and use Manual Capture.")
        self.copy_outgoing_top_btn = ttk.Button(
            task_bottom, text="Copy Outgoing", width=14, command=self._on_copy_outgoing
        )
        self.copy_outgoing_top_btn.pack(side=tk.RIGHT, padx=(0, 6))
        _Tooltip(tk, self.copy_outgoing_top_btn, "Copy the current ipc/outgoing.txt prompt or tool results to your clipboard.")
        self.fresh_btn = ttk.Button(task_bottom, text="Reset Turns", width=12, command=self._on_fresh)
        self.fresh_btn.pack(side=tk.RIGHT, padx=(0, 6))
        _Tooltip(tk, self.fresh_btn, "Reset the turn counter back to 0 (works live during an active run or on saved session.json).")
        self.clear_task_btn = ttk.Button(
            task_bottom, text="Clear Task.txt", width=13, command=self._on_clear_task
        )
        self.clear_task_btn.pack(side=tk.RIGHT, padx=(0, 6))
        _Tooltip(tk, self.clear_task_btn, "Clear the task editor box and ipc/task.txt (asks for confirmation first).")

        # --- Row 2: Tabbed Live Run / Project Memory / Saved Routines / Settings ---
        self.notebook = ttk.Notebook(main)
        self.notebook.grid(row=2, column=0, sticky="nsew", pady=(0, 8))

        live = ttk.Frame(self.notebook, padding=8)
        live.columnconfigure(0, weight=1)
        live.rowconfigure(2, weight=1)
        self.notebook.add(live, text="Live Run View")

        meta = ttk.Frame(live)
        meta.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        ttk.Label(meta, text="State:", font=("Segoe UI", 9, "bold")).pack(side=tk.LEFT)
        ttk.Label(meta, textvariable=self.state_var, width=18).pack(side=tk.LEFT, padx=(4, 12))
        ttk.Label(meta, text="Turn:", font=("Segoe UI", 9, "bold")).pack(side=tk.LEFT)
        ttk.Label(meta, textvariable=self.turn_var, width=6).pack(side=tk.LEFT, padx=(4, 12))
        ttk.Label(meta, text="Mode:", font=("Segoe UI", 9, "bold")).pack(side=tk.LEFT)
        ttk.Label(meta, textvariable=self.active_mode_var).pack(side=tk.LEFT, padx=(4, 12))
        ttk.Label(meta, text="Queue:", font=("Segoe UI", 9, "bold")).pack(side=tk.LEFT)
        ttk.Label(meta, textvariable=self.queue_progress_var).pack(side=tk.LEFT, padx=(4, 12))
        self.live_cal_badge = tk.Label(
            meta,
            text="Needs Calibration",
            bg="#5f6368",
            fg="#ffffff",
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=2,
        )
        self.live_cal_badge.pack(side=tk.RIGHT)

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

        queue_box = ttk.LabelFrame(
            paned, text="Task Queue (sequential, fresh session per task)", padding=4
        )
        queue_box.columnconfigure(0, weight=1)
        queue_box.rowconfigure(0, weight=1)

        q_cols = ("num", "status", "task", "run_id")
        self.queue_tree = ttk.Treeview(
            queue_box, columns=q_cols, show="headings", height=4, selectmode="browse"
        )
        q_headings = {
            "num": ("#", 36),
            "status": ("Status", 82),
            "task": ("Task", 500),
            "run_id": ("Run ID", 140),
        }
        for cid, (label, width) in q_headings.items():
            self.queue_tree.heading(cid, text=label)
            anchor = "center" if cid in ("num", "status") else "w"
            self.queue_tree.column(cid, width=width, anchor=anchor)
        self.queue_tree.tag_configure("pending", foreground="#1f2328")
        self.queue_tree.tag_configure("running", foreground="#1167b1")
        self.queue_tree.tag_configure("done", foreground="#1e7e34")
        self.queue_tree.tag_configure("paused", foreground="#9a6700")
        self.queue_tree.tag_configure("failed", foreground="#cf222e")
        self.queue_tree.tag_configure("skipped", foreground="#5f6368")
        q_scroll = ttk.Scrollbar(
            queue_box, orient=tk.VERTICAL, command=self.queue_tree.yview
        )
        self.queue_tree.configure(yscrollcommand=q_scroll.set)
        self.queue_tree.grid(row=0, column=0, sticky="nsew")
        q_scroll.grid(row=0, column=1, sticky="ns")
        self.queue_tree.bind("<Double-1>", lambda _e: self._on_queue_edit())
        self.queue_tree.bind("<<TreeviewSelect>>", lambda _e: self._update_queue_action_buttons())

        q_ctrl = ttk.Frame(queue_box)
        q_ctrl.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        self.queue_add_btn = ttk.Button(q_ctrl, text="Add", width=7, command=self._on_queue_add)
        self.queue_add_btn.pack(side=tk.LEFT, padx=(0, 4))
        self.queue_edit_btn = ttk.Button(q_ctrl, text="Edit", width=7, command=self._on_queue_edit)
        self.queue_edit_btn.pack(side=tk.LEFT, padx=(0, 4))
        self.queue_remove_btn = ttk.Button(
            q_ctrl, text="Remove", width=8, command=self._on_queue_remove
        )
        self.queue_remove_btn.pack(side=tk.LEFT, padx=(0, 4))
        self.queue_up_btn = ttk.Button(q_ctrl, text="Up", width=5, command=self._on_queue_move_up)
        self.queue_up_btn.pack(side=tk.LEFT, padx=(0, 4))
        self.queue_down_btn = ttk.Button(
            q_ctrl, text="Down", width=6, command=self._on_queue_move_down
        )
        self.queue_down_btn.pack(side=tk.LEFT, padx=(0, 4))
        self.queue_clear_done_btn = ttk.Button(
            q_ctrl, text="Clear Done", width=10, command=self._on_queue_clear_done
        )
        self.queue_clear_done_btn.pack(side=tk.LEFT, padx=(0, 4))
        _Tooltip(tk, self.queue_clear_done_btn, "Remove completed items from the queue list.")
        self.queue_clear_btn = ttk.Button(
            q_ctrl, text="Clear", width=7, command=self._on_queue_clear_all
        )
        self.queue_clear_btn.pack(side=tk.LEFT, padx=(0, 10))
        _Tooltip(tk, self.queue_clear_btn, "Remove all tasks from the queue.")
        self.queue_auto_advance_chk = ttk.Checkbutton(
            q_ctrl,
            text="Auto-advance",
            variable=self.queue_auto_advance_var,
            command=self._on_queue_toggle_auto_advance,
        )
        self.queue_auto_advance_chk.pack(side=tk.LEFT, padx=(0, 8))
        _Tooltip(tk, self.queue_auto_advance_chk, "Automatically start the next queued task when the current one finishes.")
        self.queue_pause_after_chk = ttk.Checkbutton(
            q_ctrl,
            text="Pause after current",
            variable=self.queue_pause_after_var,
            command=self._on_queue_toggle_pause_after,
        )
        self.queue_pause_after_chk.pack(side=tk.LEFT, padx=(0, 8))
        _Tooltip(tk, self.queue_pause_after_chk, "Stop advancing the queue after the currently running task completes.")
        self.queue_run_btn = ttk.Button(
            q_ctrl, text="Run Queue", width=11, command=self._on_run_queue
        )
        self.queue_run_btn.pack(side=tk.RIGHT)
        _Tooltip(tk, self.queue_run_btn, "Run all pending tasks in the queue sequentially.")

        self.queue_banner_frame = ttk.Frame(queue_box)
        self.queue_banner_frame.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        self.queue_banner_lbl = ttk.Label(
            self.queue_banner_frame,
            textvariable=self.queue_banner_var,
            foreground="#9a6700",
            wraplength=640,
            justify=tk.LEFT,
        )
        self.queue_banner_lbl.pack(side=tk.LEFT, padx=(0, 8))
        self.queue_stop_btn = ttk.Button(
            self.queue_banner_frame, text="Stop Queue", width=11, command=self._on_queue_stop
        )
        self.queue_stop_btn.pack(side=tk.RIGHT)
        self.queue_skip_btn = ttk.Button(
            self.queue_banner_frame, text="Skip", width=7, command=self._on_queue_skip
        )
        self.queue_skip_btn.pack(side=tk.RIGHT, padx=(0, 4))
        self.queue_retry_btn = ttk.Button(
            self.queue_banner_frame, text="Retry", width=7, command=self._on_queue_retry
        )
        self.queue_retry_btn.pack(side=tk.RIGHT, padx=(0, 4))
        self.queue_banner_frame.grid_remove()

        paned.add(queue_box, weight=2)

        plan_box = ttk.LabelFrame(paned, text="Current Plan / Step", padding=4)
        plan_box.columnconfigure(0, weight=1)
        plan_box.rowconfigure(1, weight=1)
        plan_hdr = ttk.Frame(plan_box)
        plan_hdr.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 2))
        self.plan_text = tk.Text(
            plan_box, height=6, wrap=tk.WORD, font=("Consolas", 9), state=tk.DISABLED
        )
        self._make_popout_button(
            plan_hdr,
            key="plan",
            title="Current Plan / Step",
            source_widget=self.plan_text,
            editable=False,
            font=("Consolas", 10),
            width=9,
        ).pack(side=tk.RIGHT)
        plan_scroll = ttk.Scrollbar(plan_box, orient=tk.VERTICAL, command=self.plan_text.yview)
        self.plan_text.configure(yscrollcommand=plan_scroll.set)
        self.plan_text.grid(row=1, column=0, sticky="nsew")
        plan_scroll.grid(row=1, column=1, sticky="ns")
        paned.add(plan_box, weight=1)

        log_box = ttk.LabelFrame(paned, text="Log Output", padding=4)
        log_box.columnconfigure(0, weight=1)
        log_box.rowconfigure(1, weight=1)
        log_hdr = ttk.Frame(log_box)
        log_hdr.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 2))
        self.log_text = tk.Text(
            log_box, height=12, wrap=tk.WORD, font=("Consolas", 9), state=tk.DISABLED
        )
        self._make_popout_button(
            log_hdr,
            key="log",
            title="Log Output",
            source_widget=self.log_text,
            editable=False,
            font=("Consolas", 10),
            width=9,
        ).pack(side=tk.RIGHT)
        self.log_text.tag_configure("INFO", foreground="#1f2328")
        self.log_text.tag_configure("WARN", foreground="#9a6700")
        self.log_text.tag_configure("ERROR", foreground="#cf222e")
        log_scroll = ttk.Scrollbar(log_box, orient=tk.VERTICAL, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_scroll.set)
        self.log_text.grid(row=1, column=0, sticky="nsew")
        log_scroll.grid(row=1, column=1, sticky="ns")
        paned.add(log_box, weight=3)

        # --- Tab: Outgoing ---
        out_tab = ttk.Frame(self.notebook, padding=8)
        out_tab.columnconfigure(0, weight=1)
        out_tab.rowconfigure(1, weight=1)
        self.notebook.add(out_tab, text="Outgoing")
        self.notebook.bind("<<NotebookTabChanged>>", self._on_notebook_tab_changed)

        ttk.Label(
            out_tab,
            textvariable=self.outgoing_meta_var,
            foreground="#444444",
            font=("Segoe UI", 8),
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))

        self.outgoing_text = tk.Text(out_tab, wrap=tk.WORD, font=("Consolas", 9), state=tk.DISABLED)
        out_scroll = ttk.Scrollbar(out_tab, orient=tk.VERTICAL, command=self.outgoing_text.yview)
        self.outgoing_text.configure(yscrollcommand=out_scroll.set)
        self.outgoing_text.grid(row=1, column=0, sticky="nsew")
        out_scroll.grid(row=1, column=1, sticky="ns")

        out_btns = ttk.Frame(out_tab)
        out_btns.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Button(out_btns, text="Copy Outgoing", command=self._on_copy_outgoing).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(out_btns, text="Open File", command=self._on_open_outgoing_file).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(out_btns, text="Refresh", command=self._refresh_outgoing_tab).pack(side=tk.LEFT, padx=(0, 6))
        self._make_popout_button(
            out_btns,
            key="outgoing",
            title="Outgoing (ipc/outgoing.txt)",
            source_widget=self.outgoing_text,
            editable=False,
            font=("Consolas", 10),
        ).pack(side=tk.LEFT)

        # --- Tab 2: Project Memory ---
        mem_tab = ttk.Frame(self.notebook, padding=8)
        mem_tab.columnconfigure(0, weight=1)
        mem_tab.rowconfigure(2, weight=1)
        self.notebook.add(mem_tab, text="Project Memory")

        mem_top = ttk.Frame(mem_tab)
        mem_top.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        self.use_memory_chk = ttk.Checkbutton(
            mem_top,
            text="Include project memory in initial prompt (opt-in)",
            variable=self.use_memory_var,
        )
        self.use_memory_chk.pack(side=tk.LEFT)
        ttk.Label(
            mem_top, textvariable=self.memory_stats_var, foreground="#444444"
        ).pack(side=tk.RIGHT)

        mem_path_row = ttk.Frame(mem_tab)
        mem_path_row.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        ttk.Label(mem_path_row, text="File:", font=("Segoe UI", 8, "bold")).pack(side=tk.LEFT)
        ttk.Label(mem_path_row, textvariable=self.memory_path_var, font=("Consolas", 8)).pack(
            side=tk.LEFT, padx=(6, 0)
        )

        mem_editor_frame = ttk.Frame(mem_tab)
        mem_editor_frame.grid(row=2, column=0, sticky="nsew")
        mem_editor_frame.columnconfigure(0, weight=1)
        mem_editor_frame.rowconfigure(0, weight=1)
        self.memory_text = tk.Text(mem_editor_frame, wrap=tk.WORD, font=("Consolas", 9))
        mem_scroll = ttk.Scrollbar(mem_editor_frame, orient=tk.VERTICAL, command=self.memory_text.yview)
        self.memory_text.configure(yscrollcommand=mem_scroll.set)
        self.memory_text.grid(row=0, column=0, sticky="nsew")
        mem_scroll.grid(row=0, column=1, sticky="ns")
        self.memory_text.bind("<<Modified>>", self._on_memory_modified)

        mem_btns = ttk.Frame(mem_tab)
        mem_btns.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        ttk.Button(mem_btns, text="Save Memory", command=self._on_save_memory).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(mem_btns, text="Reload", command=self._refresh_memory_tab).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(mem_btns, text="Clear Memory", command=self._on_clear_memory).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        self._make_popout_button(
            mem_btns,
            key="memory",
            title="Project Memory",
            source_widget=self.memory_text,
            editable=True,
            font=("Consolas", 10),
        ).pack(side=tk.LEFT)

        # --- Tab 3: Saved Routines ---
        rt_tab = ttk.Frame(self.notebook, padding=8)
        rt_tab.columnconfigure(0, weight=1)
        rt_tab.rowconfigure(0, weight=1)
        self.notebook.add(rt_tab, text="Saved Routines")

        rt_tree_frame = ttk.Frame(rt_tab)
        rt_tree_frame.grid(row=0, column=0, sticky="nsew")
        rt_tree_frame.columnconfigure(0, weight=1)
        rt_tree_frame.rowconfigure(0, weight=1)

        rt_cols = ("name", "workflow", "preset", "skill", "model", "memory", "workspace")
        self.routines_tree = ttk.Treeview(
            rt_tree_frame, columns=rt_cols, show="headings", selectmode="browse"
        )
        rt_headings = {
            "name": ("Name", 150),
            "workflow": ("Workflow", 75),
            "preset": ("Preset", 85),
            "skill": ("Skill", 120),
            "model": ("Model", 110),
            "memory": ("Memory", 65),
            "workspace": ("Workspace", 240),
        }
        for cid, (label, width) in rt_headings.items():
            self.routines_tree.heading(cid, text=label)
            self.routines_tree.column(cid, width=width, anchor="w")
        rt_scroll = ttk.Scrollbar(
            rt_tree_frame, orient=tk.VERTICAL, command=self.routines_tree.yview
        )
        self.routines_tree.configure(yscrollcommand=rt_scroll.set)
        self.routines_tree.grid(row=0, column=0, sticky="nsew")
        rt_scroll.grid(row=0, column=1, sticky="ns")
        self.routines_tree.bind("<<TreeviewSelect>>", self._on_routine_selected)
        self.routines_tree.bind("<Double-1>", lambda _e: self._on_run_routine())

        ttk.Label(
            rt_tab,
            textvariable=self.routine_detail_var,
            wraplength=920,
            justify=tk.LEFT,
        ).grid(row=1, column=0, sticky="ew", pady=(6, 6))

        rt_btns = ttk.Frame(rt_tab)
        rt_btns.grid(row=2, column=0, sticky="ew")
        self.run_routine_btn = ttk.Button(
            rt_btns, text="Run Selected Routine", command=self._on_run_routine
        )
        self.run_routine_btn.pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(
            rt_btns, text="Load Into Setup", command=self._on_load_routine_into_setup
        ).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(
            rt_btns, text="Save Current As Routine...", command=self._on_save_routine_dialog
        ).pack(side=tk.LEFT, padx=(0, 6))
        self.delete_routine_btn = ttk.Button(
            rt_btns, text="Delete Selected", command=self._on_delete_routine
        )
        self.delete_routine_btn.pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(rt_btns, text="Refresh", command=self._refresh_routines_tab).pack(side=tk.LEFT)

        # --- Row 3: Quick Actions ---
        actions = ttk.Frame(main)
        actions.grid(row=3, column=0, sticky="ew")
        undo_btn = ttk.Button(actions, text="Undo Last Run", command=self._on_undo_last)
        undo_btn.pack(side=tk.LEFT, padx=(0, 6))
        _Tooltip(tk, undo_btn, "Restore file backups from the most recent completed run.")
        hist_btn = ttk.Button(actions, text="History", command=self._on_open_history)
        hist_btn.pack(side=tk.LEFT, padx=(0, 6))
        _Tooltip(tk, hist_btn, "View past runs and undo any specific run's file edits.")
        logs_btn = ttk.Button(actions, text="Open Logs", command=self._on_open_logs)
        logs_btn.pack(side=tk.LEFT, padx=(0, 6))
        _Tooltip(tk, logs_btn, "Open the agent log file for troubleshooting.")
        doctor_btn = ttk.Button(actions, text="Run Doctor", command=self._on_run_doctor)
        doctor_btn.pack(side=tk.LEFT, padx=(0, 6))
        _Tooltip(tk, doctor_btn, "Run health checks on config, paths, profiles, and dependencies.")
        cal_btn = ttk.Button(actions, text="Calibrate...", command=self._on_open_calibration)
        cal_btn.pack(side=tk.LEFT, padx=(0, 6))
        _Tooltip(tk, cal_btn, "Open the calibration dialog to map chat window coordinates or reset calibration.")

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
        self._last_health_state = str(info.get("health", "unknown") or "unknown")
        self._set_health_badge(info["health"], info["detail"])
        self._refresh_calibration_badges()

    def _browse_workspace(self) -> None:
        chosen = self.filedialog.askdirectory(
            title="Select Workspace Folder",
            initialdir=self.workspace_var.get() or str(self.controller.paths["workspace_root"]),
        )
        if chosen:
            self.workspace_var.set(chosen)
            self.ws_boundary_var.set(chosen)
            self._refresh_memory_tab()

    def _reset_workspace(self) -> None:
        default_ws = str(self.controller.paths["workspace_root"])
        self.workspace_var.set(default_ws)
        self.ws_boundary_var.set(default_ws)
        self._refresh_memory_tab()

    def _set_running_ui(self, is_running: bool) -> None:
        tk = self.tk
        run_state = tk.DISABLED if is_running else tk.NORMAL
        combo_state = tk.DISABLED if is_running else "readonly"
        self.start_btn.configure(state=run_state)
        self.ws_entry.configure(state=run_state)
        self.browse_btn.configure(state=run_state)
        self.default_ws_btn.configure(state=run_state)
        self.workflow_cb.configure(state=combo_state)
        self.mode_cb.configure(state=combo_state)
        self.skill_cb.configure(state=combo_state)
        self.use_memory_chk.configure(state=run_state)
        if hasattr(self, "manual_mode_chk"):
            self.manual_mode_chk.configure(state=run_state)
        self.run_routine_btn.configure(state=run_state)
        self.delete_routine_btn.configure(state=run_state)
        if hasattr(self, "settings_model_cb") and self.settings_model_cb.winfo_exists():
            self.settings_model_cb.configure(state=combo_state)
            self.settings_save_btn.configure(state=run_state)
            self.settings_reset_btn.configure(state=run_state)
            self.settings_apply_btn.configure(state=run_state)
            self.settings_test_copy_btn.configure(state=run_state)
        if hasattr(self, "app_settings_save_btn") and self.app_settings_save_btn.winfo_exists():
            self.app_settings_save_btn.configure(state=run_state)
            self.app_settings_reload_btn.configure(state=run_state)
            self.app_settings_reset_btn.configure(state=run_state)
        self.queue_run_btn.configure(state=run_state)
        self.queue_clear_btn.configure(state=run_state)
        if is_running:
            self.queue_retry_btn.configure(state=tk.DISABLED)
            self.queue_skip_btn.configure(state=tk.DISABLED)
            self.queue_stop_btn.configure(state=tk.NORMAL)
        else:
            self._update_queue_action_buttons()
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
        use_mem = bool(self.use_memory_var.get())
        manual_mode = bool(self.manual_mode_var.get())
        try:
            machine = self.controller.start_run(
                task_text,
                workspace_path=ws_raw or None,
                workflow=wf,
                mode=preset,
                skill_name=skill_name,
                model_id=self.active_model_id,
                use_memory=use_mem,
                manual_mode=manual_mode,
            )
        except Exception as exc:
            self.messagebox.showerror("Cannot Start Run", str(exc))
            return
        self.ws_boundary_var.set(str(machine.sandbox.root))
        self.active_mode_var.set(effective_mode_label(wf, preset, skill))
        self.state_var.set(State.ENTER.value)
        self.turn_var.set(str(machine.session.get("turn", 0)))
        if manual_mode:
            self.status_msg_var.set("Running in Manual Mode (no auto-send or auto-copy; copy outgoing.txt, then copy reply + Ctrl+Alt+M / Manual Capture).")
            self._set_plan_text("Manual Mode enabled: automatic sending and copying are disabled. Copy ipc\\outgoing.txt to your chat, then copy the reply and press Ctrl+Alt+M or click Manual Capture to continue...")
        else:
            self.status_msg_var.set("Running... auto-triggering chat window (Ctrl+Alt+S to manually trigger/resume).")
            self._set_plan_text("Auto-triggering run in calibrated chat window (Ctrl+Alt+S for manual trigger/resume, Ctrl+Alt+M for manual clipboard rescue)...")
        self._set_running_ui(True)
        self._append_log("INFO", f"Saved task to {self.controller.paths['task_path']} and started run.")

    def _on_stop(self) -> None:
        self.controller.request_stop("Stop button clicked in GUI.")
        self.status_msg_var.set("Stopping...")
        self._append_log("INFO", "Stop requested from GUI.")

    def _on_fresh(self) -> None:
        try:
            reset = self.controller.reset_turns()
        except Exception as exc:
            self.messagebox.showerror("Reset Turns Failed", str(exc))
            return
        self.turn_var.set("0")
        msg = "Turn counter reset to 0." if reset else "Turn counter reset to 0 (no active session yet)."
        self.status_msg_var.set(msg)
        self._append_log("INFO", msg)

    def _on_clear_task(self) -> None:
        if not self.messagebox.askyesno(
            "Clear Task.txt",
            "Are you sure you want to clear Task.txt?",
        ):
            return
        self.task_text.delete("1.0", self.tk.END)
        self.task_text.edit_modified(False)
        task_path = self.controller.paths["task_path"]
        try:
            if task_path.exists():
                task_path.write_text("", encoding="utf-8")
        except Exception as exc:
            self.messagebox.showerror("Clear Task.txt Failed", str(exc))
            return
        self._refresh_text_popout("task")
        msg = "Cleared Task.txt."
        self.status_msg_var.set(msg)
        self._append_log("INFO", msg)

    def _outgoing_file_sig(self, out_path: Path) -> tuple[bool, int, int]:
        try:
            if not out_path.exists():
                return (False, 0, 0)
            st = out_path.stat()
            return (True, int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000))), int(st.st_size))
        except OSError:
            return (False, 0, 0)

    def _maybe_refresh_outgoing_tab(self) -> bool:
        out_path = self.controller.paths["ipc_dir"] / "outgoing.txt"
        sig = self._outgoing_file_sig(out_path)
        if sig == self._last_outgoing_sig:
            return False
        self._refresh_outgoing_tab()
        return True

    def _on_notebook_tab_changed(self, _event: Any = None) -> None:
        try:
            sel = self.notebook.select()
            tab_text = self.notebook.tab(sel, "text") if sel else ""
        except Exception:
            return
        if tab_text == "Outgoing":
            self._maybe_refresh_outgoing_tab()

    def _on_manual_mode_toggled(self) -> None:
        enabled = bool(self.manual_mode_var.get())
        try:
            self.controller.export_runtime_config_for(self.active_model_id or None)
        except Exception as exc:
            self._append_log("WARN", f"Could not export runtime config after Manual Mode toggle: {exc}")
            return
        state_txt = "enabled" if enabled else "disabled"
        self._append_log("INFO", f"Manual Mode {state_txt} (runtime config updated; GUI tooltips remain suppressed).")

    def _refresh_outgoing_tab(self) -> None:
        out_path = self.controller.paths["ipc_dir"] / "outgoing.txt"
        sig = self._outgoing_file_sig(out_path)
        self._last_outgoing_sig = sig
        meta = "ipc/outgoing.txt: (empty)"
        try:
            if out_path.exists():
                text = safe_read_text(out_path)
                mtime = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(out_path.stat().st_mtime))
                turn_val = self.turn_var.get() if hasattr(self, "turn_var") else "0"
                meta = f"Turn {turn_val} | {len(text)} chars | Updated {mtime}"
            else:
                text = ""
        except Exception as exc:
            text = f"(Could not read outgoing.txt: {exc})"
            meta = "ipc/outgoing.txt: (read error)"
        if hasattr(self, "outgoing_meta_var"):
            self.outgoing_meta_var.set(meta)
        if hasattr(self, "outgoing_text"):
            try:
                prev_y = self.outgoing_text.yview()[0]
            except Exception:
                prev_y = 0.0
            self.outgoing_text.configure(state=self.tk.NORMAL)
            self.outgoing_text.delete("1.0", self.tk.END)
            if text:
                self.outgoing_text.insert("1.0", text)
            self.outgoing_text.configure(state=self.tk.DISABLED)
            try:
                self.outgoing_text.yview_moveto(prev_y if text else 0.0)
            except Exception:
                pass

    def _on_open_outgoing_file(self) -> None:
        import os
        out_path = self.controller.paths["ipc_dir"] / "outgoing.txt"
        if not out_path.exists():
            self.messagebox.showinfo("Open File", "ipc/outgoing.txt does not exist yet.")
            return
        try:
            os.startfile(str(out_path))
        except Exception as exc:
            self.messagebox.showerror("Open File", f"Could not open outgoing.txt: {exc}")

    def _copy_outgoing_to_clipboard(self, *, silent: bool = False) -> bool:
        out_path = self.controller.paths["ipc_dir"] / "outgoing.txt"
        try:
            text = safe_read_text(out_path) if out_path.exists() else ""
        except Exception as exc:
            if silent:
                self._append_log("WARN", f"Could not auto-copy outgoing.txt: {exc}")
            else:
                self.messagebox.showerror("Copy Outgoing", f"Could not read outgoing.txt: {exc}")
            return False
        if not text.strip():
            if not silent:
                self.messagebox.showinfo("Copy Outgoing", "ipc/outgoing.txt is empty.")
            return False
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update_idletasks()
        except Exception as exc:
            if silent:
                self._append_log("WARN", f"Could not auto-copy outgoing.txt to clipboard: {exc}")
            else:
                self.messagebox.showerror("Copy Outgoing", f"Could not copy to clipboard: {exc}")
            return False
        prefix = "Auto-copied" if silent else "Copied"
        msg = f"{prefix} ipc/outgoing.txt to clipboard ({len(text)} chars)."
        if not silent:
            self.status_msg_var.set(msg)
        self._append_log("INFO", msg)
        return True

    def _on_copy_outgoing(self) -> None:
        self._copy_outgoing_to_clipboard(silent=False)

    def _on_manual_capture(self) -> None:
        try:
            clip_text = self.root.clipboard_get()
        except self.tk.TclError:
            clip_text = ""
        if not strip_bom_and_invisible(clip_text).strip():
            err = "Clipboard is empty. Copy the AI reply first, then click Manual Capture."
            self.status_msg_var.set(err)
            self._append_log("WARN", err)
            self.messagebox.showwarning("Manual Capture", err)
            return
        running = bool(getattr(self.controller, "running", False))
        cold_started = False
        if not running:
            task_text = self.task_text.get("1.0", self.tk.END).strip()
            ws_raw = self.workspace_var.get().strip()
            wf = WORKFLOW_LABEL_TO_KEY.get(self.workflow_var.get(), "do")
            preset = self.mode_var.get().strip().lower()
            skill = self._selected_skill()
            skill_name = skill.name if skill is not None else None
            use_mem = bool(self.use_memory_var.get())
            manual_mode = bool(self.manual_mode_var.get())
            try:
                machine = self.controller.start_run(
                    task_text,
                    workspace_path=ws_raw or None,
                    workflow=wf,
                    mode=preset,
                    skill_name=skill_name,
                    model_id=self.active_model_id,
                    use_memory=use_mem,
                    auto_trigger=False,
                    manual_mode=manual_mode,
                )
            except Exception as exc:
                err = f"Could not cold-start run for Manual Capture: {exc}"
                self.status_msg_var.set(err)
                self._append_log("ERROR", err)
                self.messagebox.showerror("Cannot Start Run", str(exc))
                return
            self.ws_boundary_var.set(str(machine.sandbox.root))
            self.active_mode_var.set(effective_mode_label(wf, preset, skill))
            self.state_var.set(State.ENTER.value)
            self.turn_var.set(str(machine.session.get("turn", 0)))
            self._set_running_ui(True)
            cold_started = True
        res = self.controller.send_manual_capture_event(clip_text)
        if not res.get("ok"):
            err = str(res.get("error") or "Clipboard is empty.")
            self.status_msg_var.set(err)
            self._append_log("WARN", err)
            self.messagebox.showwarning("Manual Capture", err)
            return
        msg = f"Manual capture sent ({res['chars']} chars)."
        if cold_started:
            msg += " Started run directly into process."
        if res.get("warn_no_brace"):
            msg += " Warning: no '{' found in copied text."
            self._append_log("WARN", msg)
        else:
            self._append_log("INFO", msg)
        self.status_msg_var.set(msg)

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
                if state in ("blocked_waiting", "blocked_suspended", "send_wait") or "outgoing.txt" in message.lower():
                    self._refresh_outgoing_tab()
                if (
                    bool(self.manual_mode_var.get())
                    and "manual mode — outgoing.txt ready" in message.lower()
                ):
                    self._copy_outgoing_to_clipboard(silent=True)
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
                self._refresh_outgoing_tab()
                self._append_log("INFO", f"Run finished with status={summary.get('status', 'done')}.")
            elif etype == "queue_update":
                self._render_queue_state(
                    evt.get("queue", {}),
                    progress=evt.get("progress"),
                    paused_reason=str(evt.get("paused_reason", "")),
                )
            elif etype == "queue_paused":
                reason = str(evt.get("reason", ""))
                err_detail = str(evt.get("error", "")).strip()
                self._queue_paused_reason = reason
                if reason == "failed":
                    msg = f"Queue paused on failed task: {err_detail or 'see log'}. Retry, Skip, or Stop."
                    self.queue_banner_lbl.configure(foreground="#cf222e")
                    self.queue_banner_var.set(msg)
                    self.queue_banner_frame.grid()
                    self.status_msg_var.set("Queue paused (task failed).")
                    self._append_log("ERROR", msg)
                elif reason == "stopped":
                    msg = f"Queue stopped/paused: {err_detail or 'Stopped by user.'}"
                    self.queue_banner_lbl.configure(foreground="#9a6700")
                    self.queue_banner_var.set(msg)
                    self.queue_banner_frame.grid()
                    self.status_msg_var.set("Queue paused (stopped).")
                    self._append_log("WARN", msg)
                elif reason == "pause_after_current":
                    msg = "Queue paused after current task. Click Run Queue to continue."
                    self.queue_banner_lbl.configure(foreground="#9a6700")
                    self.queue_banner_var.set(msg)
                    self.queue_banner_frame.grid()
                    self.status_msg_var.set(msg)
                    self._append_log("INFO", msg)
                elif reason == "manual_advance":
                    msg = "Task finished (Auto-advance is off). Click Run Queue for the next task."
                    self.queue_banner_lbl.configure(foreground="#9a6700")
                    self.queue_banner_var.set(msg)
                    self.queue_banner_frame.grid()
                    self.status_msg_var.set(msg)
                    self._append_log("INFO", msg)
                self._update_queue_action_buttons()
            elif etype == "queue_complete":
                done_cnt = int(evt.get("done", 0))
                skip_cnt = int(evt.get("skipped", 0))
                msg = f"Queue complete ({done_cnt} done, {skip_cnt} skipped)."
                self._queue_paused_reason = ""
                self.queue_banner_var.set("")
                self.queue_banner_frame.grid_remove()
                self.status_msg_var.set(msg)
                self._set_plan_text(msg)
                self._append_log("INFO", msg)
                self._update_queue_action_buttons()
            elif etype == "worker_exit":
                if self._active_modal is not None:
                    self._active_modal.close_silently()
                    self._active_modal = None
                self._set_running_ui(False)
                err = evt.get("error", "")
                if err:
                    self.status_msg_var.set(f"Worker error: {err}")
                elif evt.get("queue_mode"):
                    reason = str(evt.get("paused_reason", ""))
                    if evt.get("queue_complete"):
                        self.status_msg_var.set("Queue completed.")
                    elif reason == "failed":
                        self.status_msg_var.set("Queue paused (task failed).")
                    elif reason == "pause_after_current":
                        self.status_msg_var.set("Queue paused after current task.")
                    elif reason == "manual_advance":
                        self.status_msg_var.set("Task finished; waiting for next Run Queue.")
                    elif reason == "stopped":
                        self.status_msg_var.set("Queue stopped.")
                else:
                    self.status_msg_var.set("Run exited.")
                self._refresh_health_badge()
        self._maybe_refresh_outgoing_tab()
        self._poll_job = self.root.after(100, self._poll_queue)

    def _poll_bridge_notice(self) -> None:
        status_path = self.controller.paths["status_path"]
        data = safe_read_json(status_path, default=None)
        if not isinstance(data, dict):
            return
        notice = data.get("last_notice")
        if not isinstance(notice, dict):
            return
        try:
            nid = int(notice.get("id", 0))
        except (TypeError, ValueError):
            return
        if nid <= self._last_notice_id:
            return
        self._last_notice_id = nid
        msg = str(notice.get("message", "")).strip()
        if msg:
            self.status_msg_var.set(msg)
            self._append_log("INFO", f"[AHK] {msg}")

    def _poll_health_idle(self) -> None:
        if self._closing:
            return
        self._poll_bridge_notice()
        if not self.controller.running:
            self._refresh_health_badge()
            if self._pending_test_copy_cmd_id is not None:
                res = self.controller.read_test_copy_result(self._pending_test_copy_cmd_id)
                if res is not None:
                    self._pending_test_copy_cmd_id = None
                    ok, msg = format_test_copy_result(res)
                    self.settings_test_copy_var.set(msg)
                    self._append_log("INFO" if ok else "WARN", msg)
        self._health_job = self.root.after(2000, self._poll_health_idle)

    # ---------- Task Queue panel ----------

    def _refresh_queue_panel(self, *, recover_running: bool = False) -> str:
        q, warn = self.controller.load_task_queue(recover_running=recover_running)
        self._render_queue_state(q.to_dict())
        return warn

    def _render_queue_state(
        self,
        raw_queue: dict[str, Any],
        *,
        progress: str | None = None,
        paused_reason: str = "",
    ) -> None:
        tk = self.tk
        try:
            q = TaskQueue.from_dict(raw_queue) if raw_queue else TaskQueue()
        except QueueError:
            q = TaskQueue()

        selected = self.queue_tree.selection()
        selected_id = selected[0] if selected else None
        for iid in self.queue_tree.get_children():
            self.queue_tree.delete(iid)
        self._queue_items_by_id = {}

        for idx, item in enumerate(q.items):
            self._queue_items_by_id[item.id] = item
            preview = item.text.replace("\n", " ").strip()
            if len(preview) > 120:
                preview = preview[:117] + "..."
            status_label = STATUS_LABELS.get(item.status, item.status.title())
            run_label = item.run_id or "-"
            self.queue_tree.insert(
                "",
                tk.END,
                iid=item.id,
                values=(idx + 1, status_label, preview, run_label),
                tags=(item.status,),
            )
        if selected_id and selected_id in self._queue_items_by_id:
            self.queue_tree.selection_set(selected_id)

        self.queue_auto_advance_var.set(bool(q.auto_advance))
        self.queue_pause_after_var.set(bool(q.pause_after_current))
        self.queue_progress_var.set(progress if progress is not None else format_queue_progress(q))

        if paused_reason:
            self._queue_paused_reason = paused_reason
        unresolved = [it for it in q.items if it.status in ("failed", "paused")]
        if unresolved and not self.controller.running:
            first = unresolved[0]
            err_txt = first.error or first.status
            color = "#cf222e" if first.status == "failed" else "#9a6700"
            self.queue_banner_lbl.configure(foreground=color)
            self.queue_banner_var.set(
                f"{STATUS_LABELS.get(first.status, first.status)}: {err_txt} (Retry, Skip, or Stop)"
            )
            self.queue_banner_frame.grid()
        elif not unresolved and self._queue_paused_reason not in (
            "pause_after_current",
            "manual_advance",
        ):
            self.queue_banner_var.set("")
            self.queue_banner_frame.grid_remove()
        self._update_queue_action_buttons()

    def _selected_queue_item_id(self) -> str | None:
        sel = self.queue_tree.selection()
        return sel[0] if sel else None

    def _has_recoverable_queue_item(self) -> bool:
        return any(
            it.status in ("failed", "paused") for it in self._queue_items_by_id.values()
        )

    def _update_queue_action_buttons(self) -> None:
        tk = self.tk
        is_running = self.controller.running
        has_pending = any(it.status == "pending" for it in self._queue_items_by_id.values())
        has_recoverable = self._has_recoverable_queue_item()
        sel_id = self._selected_queue_item_id()
        sel_item = self._queue_items_by_id.get(sel_id) if sel_id else None
        sel_recoverable = sel_item is not None and sel_item.status in ("failed", "paused")

        self.queue_run_btn.configure(
            state=(tk.NORMAL if (has_pending and not is_running) else tk.DISABLED)
        )
        self.queue_clear_btn.configure(
            state=(tk.NORMAL if (self._queue_items_by_id and not is_running) else tk.DISABLED)
        )
        can_recover = (has_recoverable or sel_recoverable) and not is_running
        self.queue_retry_btn.configure(state=tk.NORMAL if can_recover else tk.DISABLED)
        self.queue_skip_btn.configure(state=tk.NORMAL if can_recover else tk.DISABLED)
        self.queue_stop_btn.configure(
            state=tk.NORMAL if (is_running or has_recoverable) else tk.DISABLED
        )

    def _open_queue_task_dialog(self, title: str, initial_text: str = "") -> str | None:
        tk = self.tk
        ttk = self.ttk
        result: dict[str, str | None] = {"text": None}
        win = tk.Toplevel(self.root)
        win.title(title)
        win.geometry("520x260")
        win.transient(self.root)
        win.grab_set()
        frame = ttk.Frame(win, padding=10)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)
        ttk.Label(frame, text="Task prompt:").grid(row=0, column=0, sticky="w", pady=(0, 4))
        txt = tk.Text(frame, height=8, wrap=tk.WORD, font=("Segoe UI", 9))
        txt.grid(row=1, column=0, sticky="nsew", pady=(0, 8))
        if initial_text:
            txt.insert("1.0", initial_text)
        btns = ttk.Frame(frame)
        btns.grid(row=2, column=0, sticky="e")

        def _ok() -> None:
            val = txt.get("1.0", tk.END).strip()
            if not val:
                self.messagebox.showwarning("Empty Task", "Task text cannot be empty.", parent=win)
                return
            result["text"] = val
            win.destroy()

        ttk.Button(btns, text="OK", width=10, command=_ok).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btns, text="Cancel", width=10, command=win.destroy).pack(side=tk.LEFT)
        txt.focus_set()
        self.root.wait_window(win)
        return result["text"]

    def _on_queue_add(self) -> None:
        task_text = self.task_text.get("1.0", self.tk.END).strip()
        if not task_text:
            entered = self._open_queue_task_dialog("Add Queue Task")
            if not entered:
                return
            task_text = entered
        try:
            q, _item = self.controller.add_queue_task(task_text)
        except Exception as exc:
            self.messagebox.showerror("Add Queue Task Failed", str(exc))
            return
        self._render_queue_state(q.to_dict())
        self.status_msg_var.set(f"Added task to queue ({len(q.items)} total).")

    def _on_queue_edit(self) -> None:
        item_id = self._selected_queue_item_id()
        if not item_id or item_id not in self._queue_items_by_id:
            self.messagebox.showinfo("Task Queue", "Select a queued task to edit.")
            return
        current = self._queue_items_by_id[item_id]
        updated = self._open_queue_task_dialog("Edit Queue Task", current.text)
        if not updated:
            return
        try:
            q = self.controller.edit_queue_task(item_id, updated)
        except Exception as exc:
            self.messagebox.showerror("Edit Queue Task Failed", str(exc))
            return
        self._render_queue_state(q.to_dict())

    def _on_queue_remove(self) -> None:
        item_id = self._selected_queue_item_id()
        if not item_id:
            self.messagebox.showinfo("Task Queue", "Select a queued task to remove.")
            return
        try:
            q = self.controller.remove_queue_task(item_id)
        except Exception as exc:
            self.messagebox.showerror("Remove Queue Task Failed", str(exc))
            return
        self._render_queue_state(q.to_dict())

    def _on_queue_move_up(self) -> None:
        item_id = self._selected_queue_item_id()
        if not item_id:
            return
        try:
            q = self.controller.move_queue_task_up(item_id)
        except Exception as exc:
            self.messagebox.showerror("Reorder Failed", str(exc))
            return
        self._render_queue_state(q.to_dict())
        self.queue_tree.selection_set(item_id)

    def _on_queue_move_down(self) -> None:
        item_id = self._selected_queue_item_id()
        if not item_id:
            return
        try:
            q = self.controller.move_queue_task_down(item_id)
        except Exception as exc:
            self.messagebox.showerror("Reorder Failed", str(exc))
            return
        self._render_queue_state(q.to_dict())
        self.queue_tree.selection_set(item_id)

    def _on_queue_clear_done(self) -> None:
        try:
            q, removed = self.controller.clear_task_queue(completed_only=True)
        except Exception as exc:
            self.messagebox.showerror("Clear Done Failed", str(exc))
            return
        self._render_queue_state(q.to_dict())
        self.status_msg_var.set(f"Cleared {removed} completed/skipped task(s).")

    def _on_queue_clear_all(self) -> None:
        if not self._queue_items_by_id:
            return
        if not self.messagebox.askyesno("Clear Task Queue", "Remove all tasks from the queue?"):
            return
        try:
            q, removed = self.controller.clear_task_queue(completed_only=False)
        except Exception as exc:
            self.messagebox.showerror("Clear Queue Failed", str(exc))
            return
        self._queue_paused_reason = ""
        self.queue_banner_var.set("")
        self.queue_banner_frame.grid_remove()
        self._render_queue_state(q.to_dict())
        self.status_msg_var.set(f"Cleared {removed} queued task(s).")

    def _on_queue_toggle_auto_advance(self) -> None:
        try:
            self.controller.set_queue_auto_advance(bool(self.queue_auto_advance_var.get()))
        except Exception as exc:
            self.messagebox.showerror("Task Queue Error", str(exc))

    def _on_queue_toggle_pause_after(self) -> None:
        try:
            self.controller.set_queue_pause_after_current(bool(self.queue_pause_after_var.get()))
        except Exception as exc:
            self.messagebox.showerror("Task Queue Error", str(exc))

    def _on_run_queue(self) -> None:
        ws_raw = self.workspace_var.get().strip()
        wf = WORKFLOW_LABEL_TO_KEY.get(self.workflow_var.get(), "do")
        preset = self.mode_var.get().strip().lower()
        skill = self._selected_skill()
        skill_name = skill.name if skill is not None else None
        use_mem = bool(self.use_memory_var.get())
        auto_adv = bool(self.queue_auto_advance_var.get())
        try:
            q = self.controller.start_queue(
                workspace_path=ws_raw or None,
                workflow=wf,
                mode=preset,
                skill_name=skill_name,
                model_id=self.active_model_id,
                use_memory=use_mem,
                auto_advance=auto_adv,
            )
        except Exception as exc:
            self.messagebox.showerror("Cannot Start Queue", str(exc))
            return
        self._queue_paused_reason = ""
        self.queue_banner_var.set("")
        self.queue_banner_frame.grid_remove()
        self._render_queue_state(q.to_dict())
        self.active_mode_var.set(effective_mode_label(wf, preset, skill))
        self.state_var.set(State.ENTER.value)
        self.turn_var.set("0")
        self._set_running_ui(True)
        self.status_msg_var.set("Running sequential task queue...")
        self._append_log("INFO", f"Started sequential task queue ({len(q.items)} item(s), auto_advance={auto_adv}).")

    def _on_queue_retry(self) -> None:
        sel_id = self._selected_queue_item_id()
        sel_item = self._queue_items_by_id.get(sel_id) if sel_id else None
        target_id = sel_id if (sel_item is not None and sel_item.status in ("failed", "paused")) else None
        try:
            q = self.controller.retry_failed_task(item_id=target_id)
        except Exception as exc:
            self.messagebox.showerror("Retry Failed", str(exc))
            return
        self._queue_paused_reason = ""
        self.queue_banner_var.set("")
        self.queue_banner_frame.grid_remove()
        self._render_queue_state(q.to_dict())
        self._set_running_ui(True)
        self.status_msg_var.set("Retrying queued task...")

    def _on_queue_skip(self) -> None:
        sel_id = self._selected_queue_item_id()
        sel_item = self._queue_items_by_id.get(sel_id) if sel_id else None
        target_id = sel_id if (sel_item is not None and sel_item.status in ("failed", "paused")) else None
        try:
            q = self.controller.skip_failed_task(item_id=target_id)
        except Exception as exc:
            self.messagebox.showerror("Skip Failed", str(exc))
            return
        self._queue_paused_reason = ""
        self._render_queue_state(q.to_dict())
        if self.controller.running:
            self._set_running_ui(True)
            self.status_msg_var.set("Skipped failed task; continuing queue...")
        else:
            self.status_msg_var.set("Skipped task.")

    def _on_queue_stop(self) -> None:
        self.controller.stop_queue("Queue stopped by user.")
        self.status_msg_var.set("Queue stopped.")
        self._append_log("INFO", "Queue stop requested from GUI.")

    # ---------- Project Memory & Saved Routines tabs ----------

    def _update_memory_stats(self, text: str) -> None:
        length = len(text.strip())
        cap = self._memory_max_chars
        if length > cap:
            self.memory_stats_var.set(f"{length} / {cap} chars (will be truncated)")
        else:
            self.memory_stats_var.set(f"{length} / {cap} chars")

    def _on_memory_modified(self, _e: Any = None) -> None:
        if self.memory_text.edit_modified():
            self._update_memory_stats(self.memory_text.get("1.0", self.tk.END))
            self.memory_text.edit_modified(False)

    def _refresh_memory_tab(self) -> None:
        ws_raw = self.workspace_var.get().strip()
        try:
            mem_path, content, max_chars = self.controller.read_project_memory(ws_raw or None)
        except Exception as exc:
            self.memory_path_var.set(f"(invalid workspace: {exc})")
            self.memory_stats_var.set("")
            return
        self._memory_max_chars = max_chars
        self.memory_path_var.set(str(mem_path))
        self.memory_text.delete("1.0", self.tk.END)
        if content:
            self.memory_text.insert("1.0", content)
        self.memory_text.edit_modified(False)
        self._update_memory_stats(content)

    def _on_save_memory(self) -> None:
        ws_raw = self.workspace_var.get().strip()
        content = self.memory_text.get("1.0", self.tk.END).rstrip("\n")
        try:
            mem_path = self.controller.save_project_memory(content, ws_raw or None)
        except Exception as exc:
            self.messagebox.showerror("Save Memory Failed", str(exc))
            return
        self._update_memory_stats(content)
        self.memory_path_var.set(str(mem_path))
        self.status_msg_var.set(f"Saved project memory to {mem_path.name}.")
        self._append_log("INFO", f"Saved project memory: {mem_path}")

    def _on_clear_memory(self) -> None:
        ws_raw = self.workspace_var.get().strip()
        try:
            mem_path = self.controller.get_memory_path_for(ws_raw or None)
        except Exception as exc:
            self.messagebox.showerror("Clear Memory Failed", str(exc))
            return
        if not self.messagebox.askyesno(
            "Clear Project Memory",
            f"Delete saved project memory file?\n{mem_path}",
        ):
            return
        try:
            _, removed = self.controller.clear_project_memory(ws_raw or None)
        except Exception as exc:
            self.messagebox.showerror("Clear Memory Failed", str(exc))
            return
        self.memory_text.delete("1.0", self.tk.END)
        self.memory_text.edit_modified(False)
        self._update_memory_stats("")
        msg = f"Cleared project memory: {mem_path}" if removed else "No saved project memory file to clear."
        self.status_msg_var.set(msg)
        self._append_log("INFO", msg)

    def _refresh_routines_tab(self) -> str:
        for item in self.routines_tree.get_children():
            self.routines_tree.delete(item)
        routines, warn = self.controller.load_saved_routines()
        self._routines_by_name = {r.name: r for r in routines}
        for r in routines:
            ws_label = r.workspace or "(default)"
            skill_label = r.skill or "-"
            model_label = r.model or "(default)"
            mem_label = "yes" if r.use_memory else "no"
            self.routines_tree.insert(
                "",
                self.tk.END,
                iid=r.name,
                values=(r.name, r.workflow, r.preset, skill_label, model_label, mem_label, ws_label),
            )
        if not routines:
            self.routine_detail_var.set(
                warn or "No saved routines yet. Click 'Save Current As Routine...' to create one."
            )
        else:
            self.routine_detail_var.set("Select a saved routine to view its description and task template.")
        return warn

    def _selected_routine(self) -> Routine | None:
        sel = self.routines_tree.selection()
        if not sel:
            return None
        return self._routines_by_name.get(sel[0])

    def _on_routine_selected(self, _e: Any = None) -> None:
        rt = self._selected_routine()
        if rt is None:
            return
        model_label = rt.model or "(active default)"
        parts = [
            f"Routine '{rt.name}' ({rt.workflow}/{rt.preset}, model={model_label}, memory={'on' if rt.use_memory else 'off'})"
        ]
        if rt.description:
            parts.append(f"Description: {rt.description}")
        preview = rt.task_template.replace("\n", " ")
        if len(preview) > 220:
            preview = preview[:217] + "..."
        parts.append(f"Task: {preview}")
        self.routine_detail_var.set(" | ".join(parts))

    def _on_load_routine_into_setup(self) -> None:
        rt = self._selected_routine()
        if rt is None:
            self.messagebox.showinfo("Saved Routines", "Select a routine first.")
            return
        ws_val = rt.workspace or str(self.controller.paths["workspace_root"])
        self.workspace_var.set(ws_val)
        self.ws_boundary_var.set(ws_val)
        self.workflow_var.set(WORKFLOW_KEY_TO_LABEL[rt.workflow])
        self.mode_var.set(rt.preset)
        self.skill_var.set(rt.skill if rt.skill in self._skills_by_name else "(None)")
        self.use_memory_var.set(rt.use_memory)
        if rt.model:
            self.active_model_id = rt.model
            self.controller.active_model_id = rt.model
        self.task_text.delete("1.0", self.tk.END)
        self.task_text.insert("1.0", rt.task_template)
        self._update_skill_info()
        self._update_mode_display()
        self._refresh_memory_tab()
        self._refresh_health_badge()
        model_note = f" (model={rt.model})" if rt.model else ""
        self.status_msg_var.set(f"Loaded routine '{rt.name}' into setup{model_note}.")

    def _on_run_routine(self) -> None:
        if self.controller.running:
            self.messagebox.showwarning("Run Active", "Stop the active run before starting a routine.")
            return
        rt = self._selected_routine()
        if rt is None:
            self.messagebox.showinfo("Saved Routines", "Select a routine first.")
            return
        try:
            machine, loaded, mode_note = self.controller.start_routine(rt.name)
        except Exception as exc:
            self.messagebox.showerror("Cannot Run Routine", str(exc))
            return
        ws_display = str(machine.sandbox.root)
        eff_model = loaded.model or getattr(machine, "active_profile", None) or self.active_model_id or "(default)"
        if loaded.model:
            self.active_model_id = loaded.model
            self.controller.active_model_id = loaded.model
        self.workspace_var.set(ws_display)
        self.ws_boundary_var.set(ws_display)
        self.workflow_var.set(WORKFLOW_KEY_TO_LABEL[loaded.workflow])
        self.mode_var.set(loaded.preset)
        self.skill_var.set(loaded.skill if loaded.skill in self._skills_by_name else "(None)")
        self.use_memory_var.set(bool(machine.use_memory))
        self.task_text.delete("1.0", self.tk.END)
        self.task_text.insert("1.0", loaded.task_template)
        self._update_skill_info()
        self._update_mode_display()
        self.active_mode_var.set(
            effective_mode_label(loaded.workflow, loaded.preset, machine.skill)
        )
        self.state_var.set(State.ENTER.value)
        self.turn_var.set(str(machine.session.get("turn", 0)))
        self.status_msg_var.set(f"Running routine '{loaded.name}' ({loaded.preset}, model={eff_model})...")
        self._set_plan_text(f"Routine '{loaded.name}' started. Auto-triggering when calibrated (Ctrl+Alt+S for manual trigger/resume, Ctrl+Alt+M for manual clipboard rescue)...")
        self._set_running_ui(True)
        self.notebook.select(0)
        self._append_log(
            "INFO",
            f"Started routine '{loaded.name}' (preset={loaded.preset}, workflow={loaded.workflow}, model={eff_model}).",
        )
        if mode_note:
            self._append_log("WARN" if mode_note.startswith("WARNING:") else "INFO", mode_note)

    def _on_save_routine_dialog(self) -> None:
        tk = self.tk
        ttk = self.ttk
        win = tk.Toplevel(self.root)
        win.title("Save Routine")
        win.geometry("540x390")
        win.transient(self.root)
        win.grab_set()

        frame = ttk.Frame(win, padding=10)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(4, weight=1)

        name_var = tk.StringVar(value="")
        desc_var = tk.StringVar(value="")
        ws_raw = self.workspace_var.get().strip()
        wf = WORKFLOW_LABEL_TO_KEY.get(self.workflow_var.get(), "do")
        preset = self.mode_var.get().strip().lower() or "guarded"
        skill = self._selected_skill()
        skill_name = skill.name if skill is not None else None
        mem_var = tk.BooleanVar(value=bool(self.use_memory_var.get()))

        try:
            available_models = self.controller.list_available_models()
        except Exception:
            available_models = []
        label_to_id: dict[str, str] = {ROUTINE_ACTIVE_MODEL_LABEL: ""}
        model_choices = [ROUTINE_ACTIVE_MODEL_LABEL]
        for m in sorted(available_models, key=lambda x: str(x.get("model_id", ""))):
            lbl = format_model_choice_label(m)
            label_to_id[lbl] = str(m["model_id"])
            model_choices.append(lbl)
        model_var = tk.StringVar(value=ROUTINE_ACTIVE_MODEL_LABEL)

        ttk.Label(frame, text="Name (a-z, 0-9, _ -):").grid(row=0, column=0, sticky="w", pady=(0, 6))
        ttk.Entry(frame, textvariable=name_var).grid(row=0, column=1, sticky="ew", padx=(8, 0), pady=(0, 6))

        ttk.Label(frame, text="Description:").grid(row=1, column=0, sticky="w", pady=(0, 6))
        ttk.Entry(frame, textvariable=desc_var).grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=(0, 6))

        ttk.Label(frame, text="Model:").grid(row=2, column=0, sticky="w", pady=(0, 6))
        ttk.Combobox(
            frame,
            textvariable=model_var,
            values=model_choices,
            state="readonly",
        ).grid(row=2, column=1, sticky="ew", padx=(8, 0), pady=(0, 6))

        meta_line = (
            f"Workflow: {wf} | Preset: {preset} | Skill: {skill_name or '(none)'} "
            f"| Workspace: {ws_raw or '(default)'}"
        )
        ttk.Label(frame, text=meta_line, wraplength=500, foreground="#444444").grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(0, 6)
        )

        task_box = tk.Text(frame, height=8, wrap=tk.WORD, font=("Segoe UI", 9))
        task_box.grid(row=4, column=0, columnspan=2, sticky="nsew", pady=(0, 6))
        current_task = self.task_text.get("1.0", tk.END).strip()
        if current_task:
            task_box.insert("1.0", current_task)

        ttk.Checkbutton(frame, text="Include project memory when run", variable=mem_var).grid(
            row=5, column=0, columnspan=2, sticky="w", pady=(0, 8)
        )

        def _do_save() -> None:
            chosen_model = label_to_id.get(model_var.get().strip(), "")
            routine_obj = Routine(
                name=name_var.get().strip(),
                workspace=ws_raw,
                workflow=wf,
                preset=preset,
                skill=skill_name,
                task_template=task_box.get("1.0", tk.END).strip(),
                description=desc_var.get().strip(),
                use_memory=bool(mem_var.get()),
                model=chosen_model,
            )
            try:
                path = self.controller.save_saved_routine(routine_obj)
            except Exception as exc:
                self.messagebox.showerror("Invalid Routine", str(exc), parent=win)
                return
            self._append_log("INFO", f"Saved routine '{routine_obj.name}' -> {path}")
            self._refresh_routines_tab()
            win.destroy()

        btns = ttk.Frame(frame)
        btns.grid(row=6, column=0, columnspan=2, sticky="e")
        ttk.Button(btns, text="Save", command=_do_save).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side=tk.LEFT)

    def _on_delete_routine(self) -> None:
        rt = self._selected_routine()
        if rt is None:
            self.messagebox.showinfo("Saved Routines", "Select a routine first.")
            return
        if not self.messagebox.askyesno("Delete Routine", f"Delete saved routine '{rt.name}'?"):
            return
        try:
            self.controller.delete_saved_routine(rt.name)
        except Exception as exc:
            self.messagebox.showerror("Delete Failed", str(exc))
            return
        self._append_log("INFO", f"Deleted routine '{rt.name}'.")
        self._refresh_routines_tab()

    # ---------- Settings tab ----------

    def _selected_settings_model_id_resolved(self) -> str:
        label = self.settings_model_var.get().strip()
        if label in self._model_label_to_id:
            return self._model_label_to_id[label]
        if label in self._models_by_id:
            return label
        return self._selected_settings_model_id or self.active_model_id or ""

    def _mark_settings_dirty(self, *, click_points_changed: bool = False) -> None:
        if self._settings_loading:
            return
        self._settings_dirty = True
        if click_points_changed:
            self._settings_click_points_changed = True
        self.settings_dirty_var.set("Unsaved changes")

    def _clear_settings_dirty(self) -> None:
        self._settings_dirty = False
        self._settings_click_points_changed = False
        self.settings_dirty_var.set("")

    def _refresh_calibration_badges(self) -> None:
        model_id = self.active_model_id or self._selected_settings_model_id_resolved()
        if not model_id:
            return
        try:
            cal = self.controller.read_calibration_info(model_id)
        except Exception:
            return
        badge_txt, bg, fg = format_calibration_badge(cal, health=self._last_health_state)
        if hasattr(self, "live_cal_badge") and self.live_cal_badge.winfo_exists():
            try:
                self.live_cal_badge.configure(text=badge_txt, bg=bg, fg=fg)
            except self.tk.TclError:
                pass
        sel_id = self._selected_settings_model_id_resolved()
        if hasattr(self, "settings_cal_badge") and self.settings_cal_badge.winfo_exists():
            sel_cal = cal if sel_id == model_id else self.controller.read_calibration_info(sel_id)
            sel_txt, sel_bg, sel_fg = format_calibration_badge(
                sel_cal, health=self._last_health_state if sel_id == model_id else ""
            )
            try:
                self.settings_cal_badge.configure(text=sel_txt, bg=sel_bg, fg=sel_fg)
            except self.tk.TclError:
                pass

    def _sync_steps_ui(self) -> None:
        import json

        self.settings_steps_listbox.delete(0, self.tk.END)
        for idx, step in enumerate(self._editing_copy_steps, start=1):
            self.settings_steps_listbox.insert(self.tk.END, format_copy_step_label(step, index=idx))
        self.settings_copy_steps_text.delete("1.0", self.tk.END)
        self.settings_copy_steps_text.insert(
            "1.0", json.dumps(self._editing_copy_steps, indent=2)
        )

    def _on_toggle_advanced_json(self) -> None:
        if self._show_advanced_json_var.get():
            self.settings_json_container.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        else:
            self.settings_json_container.grid_forget()

    def _on_apply_json_to_steps(self) -> None:
        import json

        raw = self.settings_copy_steps_text.get("1.0", self.tk.END).strip()
        try:
            parsed = json.loads(raw)
            norm = normalize_copy_steps(parsed)
        except Exception as exc:
            self.messagebox.showerror("Invalid copy_steps JSON", str(exc))
            return
        old_cp = [c.get("id") for c in extract_click_points(self._editing_copy_steps)]
        new_cp = [c.get("id") for c in extract_click_points(norm)]
        self._editing_copy_steps = norm
        self._sync_steps_ui()
        self._mark_settings_dirty(click_points_changed=(old_cp != new_cp))

    def _open_step_editor_dialog(
        self, existing_step: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        tk = self.tk
        ttk = self.ttk
        result: dict[str, Any] = {}

        dlg = tk.Toplevel(self.root)
        dlg.title("Edit Copy Step" if existing_step is not None else "Add Copy Step")
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.resizable(False, False)

        frame = ttk.Frame(dlg, padding=12)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(1, weight=1)

        init_type = str((existing_step or {}).get("type", "click_point")).strip().lower()
        if init_type not in ("click_point", "wait", "key_repeat", "hotkey"):
            init_type = "click_point"
        type_var = tk.StringVar(value=init_type)

        ttk.Label(frame, text="Step Type:").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=(0, 6))
        type_cb = ttk.Combobox(
            frame,
            textvariable=type_var,
            values=["click_point", "wait", "key_repeat", "hotkey"],
            state="readonly",
            width=20,
        )
        type_cb.grid(row=0, column=1, sticky="w", pady=(0, 6))

        body = ttk.Frame(frame)
        body.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        body.columnconfigure(1, weight=1)

        label_var = tk.StringVar(value=str((existing_step or {}).get("label", "")))
        wait_var = tk.StringVar(value=str((existing_step or {}).get("duration_ms", 1000)))
        existing_mods = {str(m).strip().lower() for m in ((existing_step or {}).get("modifiers") or [])}
        mod_ctrl = tk.BooleanVar(value=("ctrl" in existing_mods))
        mod_shift = tk.BooleanVar(value=("shift" in existing_mods))
        mod_alt = tk.BooleanVar(value=("alt" in existing_mods))
        kr_key_var = tk.StringVar(value=str((existing_step or {}).get("key", "Tab")))
        hk_key_var = tk.StringVar(value=str((existing_step or {}).get("key", "c")).lower())
        kr_count_var = tk.StringVar(value=str((existing_step or {}).get("count", 1)))
        kr_delay_var = tk.StringVar(value=str((existing_step or {}).get("step_delay_ms", 120)))

        def render_fields(*_args: Any) -> None:
            for child in body.winfo_children():
                child.destroy()
            st = type_var.get()
            if st == "click_point":
                ttk.Label(body, text="Point Label:").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=4)
                ttk.Entry(body, textvariable=label_var, width=28).grid(row=0, column=1, sticky="ew", pady=4)
                ttk.Label(
                    body,
                    text="Example: 'Scroll to bottom button' or 'Copy button'.",
                    foreground="#555555",
                ).grid(row=1, column=0, columnspan=2, sticky="w")
            elif st == "wait":
                ttk.Label(body, text="Duration (ms):").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=4)
                ttk.Entry(body, textvariable=wait_var, width=16).grid(row=0, column=1, sticky="w", pady=4)
            elif st in ("key_repeat", "hotkey"):
                ttk.Label(body, text="Modifiers:").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=4)
                mods_row = ttk.Frame(body)
                mods_row.grid(row=0, column=1, sticky="w", pady=4)
                ttk.Checkbutton(mods_row, text="Ctrl", variable=mod_ctrl).pack(side=tk.LEFT, padx=(0, 8))
                ttk.Checkbutton(mods_row, text="Shift", variable=mod_shift).pack(side=tk.LEFT, padx=(0, 8))
                ttk.Checkbutton(mods_row, text="Alt", variable=mod_alt).pack(side=tk.LEFT)
                ttk.Label(body, text="Key:").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=4)
                if st == "key_repeat":
                    ttk.Combobox(
                        body,
                        textvariable=kr_key_var,
                        values=list(VALID_KEY_REPEAT_KEYS),
                        state="readonly",
                        width=16,
                    ).grid(row=1, column=1, sticky="w", pady=4)
                    ttk.Label(body, text="Repeat Count:").grid(row=2, column=0, sticky="w", padx=(0, 8), pady=4)
                    ttk.Entry(body, textvariable=kr_count_var, width=10).grid(row=2, column=1, sticky="w", pady=4)
                    ttk.Label(body, text="Step Delay (ms):").grid(row=3, column=0, sticky="w", padx=(0, 8), pady=4)
                    ttk.Entry(body, textvariable=kr_delay_var, width=10).grid(row=3, column=1, sticky="w", pady=4)
                else:
                    ttk.Combobox(
                        body,
                        textvariable=hk_key_var,
                        values=list(HOTKEY_KEY_CHOICES),
                        state="readonly",
                        width=16,
                    ).grid(row=1, column=1, sticky="w", pady=4)

        type_cb.bind("<<ComboboxSelected>>", render_fields)
        render_fields()

        def on_ok() -> None:
            st = type_var.get()
            if st == "click_point":
                lbl = label_var.get().strip()
                if not lbl:
                    self.messagebox.showwarning("Step Editor", "Enter a label for the click point.", parent=dlg)
                    return
                existing_ids = {
                    str(c.get("id", ""))
                    for c in extract_click_points(self._editing_copy_steps)
                }
                if existing_step and existing_step.get("type") == "click_point" and existing_step.get("id"):
                    step_id = str(existing_step["id"])
                else:
                    step_id = slugify_step_id(lbl, existing_ids=existing_ids)
                cand: dict[str, Any] = {"type": "click_point", "id": step_id, "label": lbl}
            elif st == "wait":
                try:
                    dur = int(wait_var.get().strip())
                except ValueError:
                    self.messagebox.showwarning("Step Editor", "Duration must be a whole number (ms).", parent=dlg)
                    return
                cand = {"type": "wait", "duration_ms": dur}
            else:
                mods = [m for m, v in (("ctrl", mod_ctrl.get()), ("shift", mod_shift.get()), ("alt", mod_alt.get())) if v]
                if st == "key_repeat":
                    try:
                        cnt = int(kr_count_var.get().strip())
                        dly = int(kr_delay_var.get().strip())
                    except ValueError:
                        self.messagebox.showwarning("Step Editor", "Count and delay must be whole numbers.", parent=dlg)
                        return
                    cand = {
                        "type": "key_repeat",
                        "modifiers": mods,
                        "key": kr_key_var.get().strip(),
                        "count": cnt,
                        "step_delay_ms": dly,
                    }
                else:
                    cand = {
                        "type": "hotkey",
                        "modifiers": mods,
                        "key": hk_key_var.get().strip().lower(),
                    }
            try:
                norm = normalize_copy_steps([cand])
            except Exception as exc:
                self.messagebox.showerror("Invalid Step", str(exc), parent=dlg)
                return
            result["step"] = norm[0]
            dlg.destroy()

        btn_row = ttk.Frame(frame)
        btn_row.grid(row=2, column=0, columnspan=2, sticky="e")
        ttk.Button(btn_row, text="OK", command=on_ok).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btn_row, text="Cancel", command=dlg.destroy).pack(side=tk.LEFT)
        self.root.wait_window(dlg)
        return result.get("step")

    def _on_step_add(self) -> None:
        step = self._open_step_editor_dialog(None)
        if step is None:
            return
        self._editing_copy_steps.append(step)
        self._sync_steps_ui()
        self._mark_settings_dirty(click_points_changed=(step.get("type") == "click_point"))

    def _on_step_edit(self) -> None:
        sel = self.settings_steps_listbox.curselection()
        if not sel:
            return
        idx = int(sel[0])
        if idx < 0 or idx >= len(self._editing_copy_steps):
            return
        old_step = self._editing_copy_steps[idx]
        new_step = self._open_step_editor_dialog(old_step)
        if new_step is None:
            return
        cp_changed = (old_step.get("type") == "click_point") != (new_step.get("type") == "click_point") or (
            old_step.get("id") != new_step.get("id")
        )
        self._editing_copy_steps[idx] = new_step
        self._sync_steps_ui()
        self.settings_steps_listbox.selection_set(idx)
        self._mark_settings_dirty(click_points_changed=cp_changed)

    def _on_step_remove(self) -> None:
        sel = self.settings_steps_listbox.curselection()
        if not sel:
            return
        idx = int(sel[0])
        if idx < 0 or idx >= len(self._editing_copy_steps):
            return
        removed = self._editing_copy_steps.pop(idx)
        self._sync_steps_ui()
        self._mark_settings_dirty(click_points_changed=(removed.get("type") == "click_point"))

    def _on_step_move(self, delta: int) -> None:
        sel = self.settings_steps_listbox.curselection()
        if not sel:
            return
        idx = int(sel[0])
        new_idx = idx + delta
        if new_idx < 0 or new_idx >= len(self._editing_copy_steps):
            return
        self._editing_copy_steps[idx], self._editing_copy_steps[new_idx] = (
            self._editing_copy_steps[new_idx],
            self._editing_copy_steps[idx],
        )
        self._sync_steps_ui()
        self.settings_steps_listbox.selection_set(new_idx)
        self._mark_settings_dirty()

    def _on_open_navigation_guide(self) -> None:
        self.messagebox.showinfo(
            "How to Find Copy Steps",
            build_ui_navigation_guide_text(),
        )

    def _on_settings_new_model(self) -> None:
        tk = self.tk
        ttk = self.ttk
        dlg = tk.Toplevel(self.root)
        dlg.title("New Model Template")
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.resizable(False, False)

        frame = ttk.Frame(dlg, padding=12)
        frame.grid(row=0, column=0, sticky="nsew")
        frame.columnconfigure(1, weight=1)

        id_var = tk.StringVar(value="")
        name_var = tk.StringVar(value="")
        hint_var = tk.StringVar(value="")

        ttk.Label(frame, text="Model ID (lowercase slug):").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=4)
        ttk.Entry(frame, textvariable=id_var, width=28).grid(row=0, column=1, sticky="ew", pady=4)
        ttk.Label(frame, text="Display Name:").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=4)
        ttk.Entry(frame, textvariable=name_var, width=28).grid(row=1, column=1, sticky="ew", pady=4)
        ttk.Label(frame, text="Window Title Hint:").grid(row=2, column=0, sticky="w", padx=(0, 8), pady=4)
        ttk.Entry(frame, textvariable=hint_var, width=28).grid(row=2, column=1, sticky="ew", pady=4)

        def on_create() -> None:
            raw_id = id_var.get().strip()
            disp = name_var.get().strip() or raw_id
            hint = hint_var.get().strip()
            try:
                clean_id = normalize_profile_name(raw_id)
                tpl = default_new_model_template(clean_id, disp, hint)
                self.controller.save_model_template(
                    clean_id, tpl, export_runtime=True, notify_bridge=True
                )
            except Exception as exc:
                self.messagebox.showerror("Create Model Failed", str(exc), parent=dlg)
                return
            self.active_model_id = clean_id
            self.controller.active_model_id = clean_id
            dlg.destroy()
            self._refresh_settings_tab()
            self._refresh_health_badge()
            self.status_msg_var.set(f"Created new model '{clean_id}' with default 3-step click flow.")

        btn_row = ttk.Frame(frame)
        btn_row.grid(row=3, column=0, columnspan=2, sticky="e", pady=(8, 0))
        ttk.Button(btn_row, text="Create", command=on_create).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btn_row, text="Cancel", command=dlg.destroy).pack(side=tk.LEFT)
        self.root.wait_window(dlg)

    def _on_open_settings(self) -> None:
        tk = self.tk
        ttk = self.ttk

        if self._settings_win is not None:
            try:
                if self._settings_win.winfo_exists():
                    self._settings_win.deiconify()
                    self._settings_win.lift()
                    self._settings_win.focus_force()
                    return
            except Exception:
                pass
            self._settings_win = None
            self._settings_notebook = None

        win = tk.Toplevel(self.root)
        win.title("NoKeyAgent Settings")
        win.geometry("980x700")
        win.minsize(780, 520)
        win.transient(self.root)
        self._settings_win = win

        def _make_scrollable_tab(parent_nb: Any, title: str) -> Any:
            outer = ttk.Frame(parent_nb)
            outer.columnconfigure(0, weight=1)
            outer.rowconfigure(0, weight=1)
            parent_nb.add(outer, text=title)

            canvas = tk.Canvas(outer, highlightthickness=0, borderwidth=0)
            vscroll = ttk.Scrollbar(outer, orient=tk.VERTICAL, command=canvas.yview)
            canvas.configure(yscrollcommand=vscroll.set)
            canvas.grid(row=0, column=0, sticky="nsew")
            vscroll.grid(row=0, column=1, sticky="ns")

            inner = ttk.Frame(canvas, padding=8)
            inner.columnconfigure(0, weight=1)
            canvas_win = canvas.create_window((0, 0), window=inner, anchor="nw")
            inner.bind(
                "<Configure>",
                lambda _e: canvas.configure(scrollregion=canvas.bbox("all")),
            )
            canvas.bind(
                "<Configure>",
                lambda e: canvas.itemconfigure(canvas_win, width=e.width),
            )

            def _on_mousewheel(event: Any) -> None:
                if hasattr(event, "delta") and event.delta:
                    canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

            canvas.bind("<Enter>", lambda _e: canvas.bind_all("<MouseWheel>", _on_mousewheel))
            canvas.bind("<Leave>", lambda _e: canvas.unbind_all("<MouseWheel>"))
            return inner

        def _close_settings() -> None:
            try:
                win.unbind_all("<MouseWheel>")
            except Exception:
                pass
            self._settings_win = None
            self._settings_notebook = None
            try:
                win.destroy()
            except Exception:
                pass

        win.protocol("WM_DELETE_WINDOW", _close_settings)

        nb = ttk.Notebook(win)
        nb.pack(fill=tk.BOTH, expand=True, padx=8, pady=(8, 6))
        self._settings_notebook = nb

        basic_tab = _make_scrollable_tab(nb, "Basic")
        adv_tab = _make_scrollable_tab(nb, "Advanced")

        # --- Basic Tab: Model & Navigation, Copy Steps, Permissions, Limits & Memory ---
        model_frame = ttk.LabelFrame(basic_tab, text="Model & Navigation", padding=8)
        model_frame.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        model_frame.columnconfigure(1, weight=1)

        ttk.Label(model_frame, text="Model:").grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.settings_model_cb = ttk.Combobox(
            model_frame,
            textvariable=self.settings_model_var,
            values=[],
            state="readonly",
            width=34,
        )
        self.settings_model_cb.grid(row=0, column=1, sticky="ew", padx=(0, 8))
        self.settings_model_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_settings_model_changed())

        self.settings_apply_btn = ttk.Button(
            model_frame, text="Apply & Reload Bridge", command=self._on_settings_apply_reload
        )
        self.settings_apply_btn.grid(row=0, column=2, padx=(0, 6))
        _Tooltip(tk, self.settings_apply_btn, "Set the selected model as active and tell the AHK bridge to reload its config.")
        self.settings_new_model_btn = ttk.Button(
            model_frame, text="New Model...", command=self._on_settings_new_model
        )
        self.settings_new_model_btn.grid(row=0, column=3, padx=(0, 6))
        _Tooltip(tk, self.settings_new_model_btn, "Create a new model profile entry from scratch or by cloning.")
        self.settings_test_copy_btn = ttk.Button(
            model_frame, text="Test Copy", command=self._on_settings_test_copy
        )
        self.settings_test_copy_btn.grid(row=0, column=4, padx=(0, 6))
        _Tooltip(tk, self.settings_test_copy_btn, "Run the configured copy steps once via AHK to verify what gets copied.")
        s_ref_btn = ttk.Button(model_frame, text="Refresh", command=self._refresh_settings_tab)
        s_ref_btn.grid(row=0, column=5)
        _Tooltip(tk, s_ref_btn, "Reload model profiles and override status from disk.")

        status_strip = ttk.Frame(model_frame)
        status_strip.grid(row=1, column=0, columnspan=6, sticky="ew", pady=(6, 0))
        self.settings_cal_badge = tk.Label(
            status_strip,
            text="Needs Calibration",
            bg="#5f6368",
            fg="#ffffff",
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=2,
        )
        self.settings_cal_badge.pack(side=tk.LEFT, padx=(0, 8))
        ttk.Label(
            status_strip,
            textvariable=self.settings_dirty_var,
            foreground="#b45309",
            font=("Segoe UI", 8, "bold"),
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Label(
            model_frame,
            textvariable=self.settings_meta_var,
            foreground="#444444",
            wraplength=920,
            justify=tk.LEFT,
        ).grid(row=2, column=0, columnspan=6, sticky="w", pady=(4, 0))

        tpl_frame = ttk.LabelFrame(basic_tab, text="Model Template Fields", padding=8)
        tpl_frame.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        tpl_frame.columnconfigure(1, weight=1)
        tpl_frame.columnconfigure(3, weight=1)

        ttk.Label(tpl_frame, text="Display Name:").grid(row=0, column=0, sticky="w", padx=(0, 6), pady=(0, 4))
        disp_entry = ttk.Entry(tpl_frame, textvariable=self.settings_display_name_var)
        disp_entry.grid(row=0, column=1, sticky="ew", padx=(0, 12), pady=(0, 4))
        disp_entry.bind("<KeyRelease>", lambda _e: self._mark_settings_dirty())
        ttk.Label(tpl_frame, text="Window Title Hint:").grid(row=0, column=2, sticky="w", padx=(0, 6), pady=(0, 4))
        hint_entry = ttk.Entry(tpl_frame, textvariable=self.settings_title_hint_var)
        hint_entry.grid(row=0, column=3, sticky="ew", pady=(0, 4))
        hint_entry.bind("<KeyRelease>", lambda _e: self._mark_settings_dirty())

        ttk.Label(tpl_frame, text="Stop Detect Mode:").grid(row=1, column=0, sticky="w", padx=(0, 6))
        stop_cb = ttk.Combobox(
            tpl_frame,
            textvariable=self.settings_stop_mode_var,
            values=[STOP_DETECT_MODE_KEY_TO_LABEL[k] for k in sorted(VALID_STOP_DETECT_MODES)],
            state="readonly",
            width=42,
        )
        stop_cb.grid(row=1, column=1, sticky="w", padx=(0, 12))
        stop_cb.bind("<<ComboboxSelected>>", lambda _e: self._on_settings_stop_mode_changed())
        ttk.Label(tpl_frame, text="Send Method:").grid(row=1, column=2, sticky="w", padx=(0, 6))
        send_cb = ttk.Combobox(
            tpl_frame,
            textvariable=self.settings_send_method_var,
            values=[SEND_METHOD_KEY_TO_LABEL[k] for k in sorted(VALID_SEND_METHODS)],
            state="readonly",
            width=16,
        )
        send_cb.grid(row=1, column=3, sticky="w")
        send_cb.bind("<<ComboboxSelected>>", lambda _e: self._mark_settings_dirty())

        self._settings_fixed_delay_frame = ttk.Frame(tpl_frame)
        self._settings_fixed_delay_frame.grid(row=2, column=0, columnspan=4, sticky="w", pady=(6, 0))
        ttk.Label(self._settings_fixed_delay_frame, text="Fixed Delay (s):").pack(side=tk.LEFT, padx=(0, 6))
        delay_entry = ttk.Entry(
            self._settings_fixed_delay_frame,
            textvariable=self.settings_fixed_delay_sec_var,
            width=10,
        )
        delay_entry.pack(side=tk.LEFT, padx=(0, 6))
        delay_entry.bind("<KeyRelease>", lambda _e: self._mark_settings_dirty())
        ttk.Label(
            self._settings_fixed_delay_frame,
            text="(saved to ahk.fixed_delay_ms)",
            foreground="#666666",
        ).pack(side=tk.LEFT)
        self._update_fixed_delay_visibility()

        ttk.Checkbutton(
            tpl_frame,
            text="Focus chat input box before executing copy steps",
            variable=self.settings_focus_input_var,
            command=self._mark_settings_dirty,
        ).grid(row=3, column=0, columnspan=4, sticky="w", pady=(6, 0))

        steps_frame = ttk.LabelFrame(
            basic_tab,
            text="Copy Steps Pipeline (visual builder)",
            padding=8,
        )
        steps_frame.grid(row=2, column=0, sticky="nsew", pady=(0, 8))
        steps_frame.columnconfigure(0, weight=1)

        list_row = ttk.Frame(steps_frame)
        list_row.grid(row=0, column=0, sticky="ew")
        list_row.columnconfigure(0, weight=1)
        self.settings_steps_listbox = tk.Listbox(list_row, height=7, font=("Segoe UI", 9), activestyle="none")
        lb_scroll = ttk.Scrollbar(list_row, orient=tk.VERTICAL, command=self.settings_steps_listbox.yview)
        self.settings_steps_listbox.configure(yscrollcommand=lb_scroll.set)
        self.settings_steps_listbox.grid(row=0, column=0, sticky="ew")
        lb_scroll.grid(row=0, column=1, sticky="ns")
        self.settings_steps_listbox.bind("<Double-Button-1>", lambda _e: self._on_step_edit())

        step_btns = ttk.Frame(steps_frame)
        step_btns.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        ttk.Button(step_btns, text="Add Step...", command=self._on_step_add).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(step_btns, text="Edit Step...", command=self._on_step_edit).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(step_btns, text="Remove", command=self._on_step_remove).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(step_btns, text="Move Up", command=lambda: self._on_step_move(-1)).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(step_btns, text="Move Down", command=lambda: self._on_step_move(1)).pack(side=tk.LEFT, padx=(0, 12))
        ttk.Button(
            step_btns, text="How to Find Copy Steps...", command=self._on_open_navigation_guide
        ).pack(side=tk.LEFT, padx=(0, 6))

        self._show_advanced_json_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            step_btns,
            text="Advanced JSON",
            variable=self._show_advanced_json_var,
            command=self._on_toggle_advanced_json,
        ).pack(side=tk.RIGHT)

        self.settings_json_container = ttk.Frame(steps_frame)
        self.settings_json_container.columnconfigure(0, weight=1)
        self.settings_copy_steps_text = tk.Text(
            self.settings_json_container, height=8, wrap=tk.NONE, font=("Consolas", 9)
        )
        steps_scroll = ttk.Scrollbar(
            self.settings_json_container, orient=tk.VERTICAL, command=self.settings_copy_steps_text.yview
        )
        self.settings_copy_steps_text.configure(yscrollcommand=steps_scroll.set)
        self.settings_copy_steps_text.grid(row=0, column=0, sticky="ew")
        steps_scroll.grid(row=0, column=1, sticky="ns")
        json_btns = ttk.Frame(self.settings_json_container)
        json_btns.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        ttk.Button(
            json_btns,
            text="Apply JSON to Visual Steps",
            command=self._on_apply_json_to_steps,
        ).pack(side=tk.LEFT)
        self._make_popout_button(
            json_btns,
            key="settings_advanced_json",
            title="Advanced JSON (Copy Steps)",
            source_widget=self.settings_copy_steps_text,
            editable=True,
            font=("Consolas", 10),
            width=9,
        ).pack(side=tk.RIGHT)

        settings_btns = ttk.Frame(basic_tab)
        settings_btns.grid(row=3, column=0, sticky="ew", pady=(0, 6))
        self.settings_save_btn = ttk.Button(
            settings_btns, text="Save Changes", command=self._on_settings_save_override
        )
        self.settings_save_btn.pack(side=tk.LEFT, padx=(0, 6))
        _Tooltip(tk, self.settings_save_btn, "Save your edits for this model as a local override file.")
        self.settings_reset_btn = ttk.Button(
            settings_btns, text="Reset / Delete Override", command=self._on_settings_reset_override
        )
        self.settings_reset_btn.pack(side=tk.LEFT, padx=(0, 6))
        _Tooltip(tk, self.settings_reset_btn, "Delete the local override and revert this model back to built-in defaults.")

        ttk.Label(
            basic_tab,
            textvariable=self.settings_cal_status_var,
            foreground="#333333",
            wraplength=920,
            justify=tk.LEFT,
        ).grid(row=4, column=0, sticky="w", pady=(0, 2))
        ttk.Label(
            basic_tab,
            textvariable=self.settings_test_copy_var,
            foreground="#1167b1",
            wraplength=920,
            justify=tk.LEFT,
        ).grid(row=5, column=0, sticky="w", pady=(0, 10))

        perm_frame = ttk.LabelFrame(basic_tab, text="Permissions & Safety", padding=8)
        perm_frame.grid(row=6, column=0, sticky="ew", pady=(0, 8))
        perm_frame.columnconfigure(1, weight=1)

        ttk.Label(perm_frame, text="Default Permission Preset:").grid(
            row=0, column=0, sticky="w", padx=(0, 8), pady=(0, 4)
        )
        self.app_perm_preset_cb = ttk.Combobox(
            perm_frame,
            textvariable=self.app_perm_preset_var,
            values=["auto", "guarded", "read_only"],
            state="readonly",
            width=18,
        )
        self.app_perm_preset_cb.grid(row=0, column=1, sticky="w", pady=(0, 4))
        ttk.Label(
            perm_frame,
            text=(
                "Recommended: 'guarded' for everyday runs (auto-allows reads, prompts before writes/commands). "
                "'auto' is kept as the default only for backward compatibility."
            ),
            foreground="#555555",
            wraplength=880,
            justify=tk.LEFT,
        ).grid(row=1, column=0, columnspan=4, sticky="w", pady=(0, 6))

        ov_frame = ttk.Frame(perm_frame)
        ov_frame.grid(row=2, column=0, columnspan=4, sticky="ew")
        for idx, tool_name in enumerate(SETTINGS_ACTION_TOOLS):
            r, c = divmod(idx, 3)
            ttk.Label(ov_frame, text=f"{tool_name}:").grid(
                row=r, column=c * 2, sticky="w", padx=(0 if c == 0 else 14, 4), pady=2
            )
            cb = ttk.Combobox(
                ov_frame,
                textvariable=self.app_perm_override_vars[tool_name],
                values=list(PERMISSION_OVERRIDE_CHOICES),
                state="readonly",
                width=10,
            )
            cb.grid(row=r, column=c * 2 + 1, sticky="w", pady=2)
        ttk.Label(
            perm_frame,
            text="Saving 'Inherit' omits that tool from permissions.overrides.",
            foreground="#666666",
        ).grid(row=3, column=0, columnspan=4, sticky="w", pady=(4, 0))

        lim_frame = ttk.LabelFrame(basic_tab, text="Limits & Memory", padding=8)
        lim_frame.grid(row=7, column=0, sticky="ew", pady=(0, 8))
        for col_i in (1, 3, 5):
            lim_frame.columnconfigure(col_i, weight=1)

        lim_fields = [
            ("max_turns", "Max Turns:"),
            ("max_consecutive_errors", "Max Consecutive Errors:"),
            ("max_tool_calls_per_turn", "Max Tool Calls / Turn:"),
            ("default_command_timeout_sec", "Default Cmd Timeout (s):"),
            ("max_command_timeout_sec", "Max Cmd Timeout (s):"),
            ("max_file_read_lines", "Max File Read Lines:"),
            ("max_list_dir_entries", "Max List Dir Entries:"),
            ("max_list_dir_depth", "Max List Dir Depth:"),
            ("max_output_chars", "Max Output Chars:"),
            ("output_head_chars", "Output Head Chars:"),
            ("output_tail_chars", "Output Tail Chars:"),
        ]
        self.app_max_turns_label = None
        self.app_max_turns_entry = None
        for idx, (key, label) in enumerate(lim_fields):
            r, c = divmod(idx, 3)
            lbl = ttk.Label(lim_frame, text=label)
            lbl.grid(
                row=r, column=c * 2, sticky="w", padx=(0 if c == 0 else 12, 4), pady=2
            )
            ent = ttk.Entry(lim_frame, textvariable=self.app_limit_vars[key], width=10)
            ent.grid(row=r, column=c * 2 + 1, sticky="w", pady=2)
            if key == "max_turns":
                self.app_max_turns_label = lbl
                self.app_max_turns_entry = ent

        self.app_ignore_max_turns_chk = ttk.Checkbutton(
            lim_frame,
            text="Ignore Max Turns",
            variable=self.app_ignore_max_turns_var,
            command=self._update_max_turns_enabled,
        )
        self.app_ignore_max_turns_chk.grid(row=3, column=4, columnspan=2, sticky="w", padx=(12, 0), pady=2)
        _Tooltip(tk, self.app_ignore_max_turns_chk, "Bypass the Max Turns limit so runs keep going until finished or stopped manually.")

        mem_hist_row = ttk.Frame(lim_frame)
        mem_hist_row.grid(row=4, column=0, columnspan=6, sticky="ew", pady=(6, 0))
        app_mem_chk = ttk.Checkbutton(
            mem_hist_row,
            text="Enable Project Memory by default",
            variable=self.app_use_memory_var,
        )
        app_mem_chk.pack(side=tk.LEFT, padx=(0, 14))
        _Tooltip(tk, app_mem_chk, "Automatically include project memory in the initial prompt for new runs.")
        ttk.Label(mem_hist_row, text="Memory Max Chars:").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Entry(mem_hist_row, textvariable=self.app_memory_max_chars_var, width=8).pack(
            side=tk.LEFT, padx=(0, 14)
        )
        ttk.Label(mem_hist_row, text="History Max Runs Kept:").pack(side=tk.LEFT, padx=(0, 4))
        ttk.Entry(mem_hist_row, textvariable=self.app_history_max_runs_var, width=8).pack(side=tk.LEFT)

        # --- Advanced Tab: Orchestrator, AHK Timing, Enter Trigger, Read-Only Paths ---
        orch_frame = ttk.LabelFrame(adv_tab, text="Orchestrator", padding=8)
        orch_frame.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        orch_fields = [
            ("poll_interval_ms", "Poll Interval (ms):"),
            ("capture_timeout_sec", "Capture Timeout (s):"),
            ("needs_attention_failures", "Needs Attention Failures:"),
        ]
        for idx, (key, label) in enumerate(orch_fields):
            ttk.Label(orch_frame, text=label).grid(
                row=0, column=idx * 2, sticky="w", padx=(0 if idx == 0 else 12, 4), pady=2
            )
            ttk.Entry(orch_frame, textvariable=self.app_orch_vars[key], width=9).grid(
                row=0, column=idx * 2 + 1, sticky="w", pady=2
            )
        orch_exit_chk = ttk.Checkbutton(
            orch_frame,
            text="Auto-exit on finish",
            variable=self.app_orch_auto_exit_var,
        )
        orch_exit_chk.grid(row=1, column=0, columnspan=4, sticky="w", pady=(4, 0))
        _Tooltip(tk, orch_exit_chk, "Exit the CLI orchestrator automatically when the model calls finish (CLI mode).")

        semi_chk = ttk.Checkbutton(
            orch_frame,
            text="Semi-manual mode (when calibrated)",
            variable=self.app_orch_semi_manual_var,
            command=self._update_semi_manual_enabled,
        )
        semi_chk.grid(row=2, column=0, columnspan=4, sticky="w", pady=(4, 0))
        _Tooltip(
            tk,
            semi_chk,
            "When Manual Mode is enabled and calibrated, let AHK automate part of the cycle. Falls back to full manual if uncalibrated.",
        )

        self.app_semi_action_label = ttk.Label(orch_frame, text="Action:")
        self.app_semi_action_label.grid(row=3, column=0, sticky="w", padx=(20, 4), pady=(2, 0))
        self.app_semi_action_combo = ttk.Combobox(
            orch_frame,
            textvariable=self.app_orch_semi_manual_action_var,
            values=("paste_only", "paste_and_send", "full_cycle"),
            state="readonly",
            width=18,
        )
        self.app_semi_action_combo.grid(row=3, column=1, columnspan=2, sticky="w", pady=(2, 0))

        ahk_frame = ttk.LabelFrame(adv_tab, text="AHK Timing", padding=8)
        ahk_frame.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        ahk_fields = [
            ("poll_interval_ms", "Poll Interval (ms):"),
            ("color_tolerance", "Color Tolerance (0-255):"),
            ("start_appear_timeout_ms", "Start Appear Timeout (ms):"),
            ("response_timeout_ms", "Response Timeout (ms):"),
            ("fixed_delay_ms", "Fixed Delay (ms):"),
            ("post_stop_delay_ms", "Post-Stop Delay (ms):"),
            ("copy_retries", "Copy Retries:"),
            ("clip_wait_sec", "Clipboard Wait (s):"),
            ("paste_settle_ms", "Paste Settle (ms):"),
            ("click_settle_ms", "Click Settle (ms):"),
            ("calibration_tip_ms", "Calibration Tip (ms):"),
        ]
        for idx, (key, label) in enumerate(ahk_fields):
            r, c = divmod(idx, 3)
            ttk.Label(ahk_frame, text=label).grid(
                row=r, column=c * 2, sticky="w", padx=(0 if c == 0 else 12, 4), pady=2
            )
            ttk.Entry(ahk_frame, textvariable=self.app_ahk_vars[key], width=10).grid(
                row=r, column=c * 2 + 1, sticky="w", pady=2
            )
        ahk_quit_chk = ttk.Checkbutton(
            ahk_frame,
            text="Quit AHK on finish",
            variable=self.app_ahk_quit_on_finish_var,
        )
        ahk_quit_chk.grid(row=4, column=0, columnspan=4, sticky="w", pady=(4, 0))
        _Tooltip(tk, ahk_quit_chk, "Close the AutoHotkey bridge script when a CLI run finishes.")

        enter_frame = ttk.LabelFrame(adv_tab, text="Enter Trigger", padding=8)
        enter_frame.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        enter_frame.columnconfigure(1, weight=1)
        ttk.Label(enter_frame, text="Keyword Regex:").grid(row=0, column=0, sticky="w", padx=(0, 6))
        ttk.Entry(enter_frame, textvariable=self.app_enter_regex_var).grid(
            row=0, column=1, sticky="ew"
        )
        enter_sel_chk = ttk.Checkbutton(
            enter_frame,
            text="Capture selection on Enter",
            variable=self.app_enter_capture_sel_var,
        )
        enter_sel_chk.grid(row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))
        _Tooltip(tk, enter_sel_chk, "Include any currently highlighted text as context when entering a run.")

        paths_frame = ttk.LabelFrame(adv_tab, text="Paths (Read-Only)", padding=8)
        paths_frame.grid(row=3, column=0, sticky="ew")
        paths_frame.columnconfigure(1, weight=1)
        for idx, (key, label) in enumerate(
            [
                ("base_dir", "base_dir:"),
                ("workspace_root", "workspace_root:"),
                ("ipc_dir", "ipc_dir:"),
                ("state_dir", "state_dir:"),
                ("log_file", "log_file:"),
            ]
        ):
            ttk.Label(paths_frame, text=label).grid(row=idx, column=0, sticky="w", padx=(0, 6), pady=1)
            ttk.Entry(paths_frame, textvariable=self.app_paths_vars[key], state="readonly").grid(
                row=idx, column=1, sticky="ew", pady=1
            )
        ttk.Label(
            paths_frame,
            text=(
                "Paths stay repo-relative for portability (advanced users can edit config/settings.json manually if needed)."
            ),
            foreground="#666666",
            wraplength=860,
            justify=tk.LEFT,
        ).grid(row=5, column=0, columnspan=2, sticky="w", pady=(4, 0))

        # --- Footer Controls for config/settings.json ---
        footer = ttk.Frame(win, padding=(8, 0, 8, 8))
        footer.pack(fill=tk.X)
        self.app_settings_save_btn = ttk.Button(
            footer, text="Save Settings", command=self._on_app_settings_save
        )
        self.app_settings_save_btn.pack(side=tk.LEFT, padx=(0, 6))
        _Tooltip(tk, self.app_settings_save_btn, "Validate and save all Limits, Permissions, and Advanced fields to config/settings.json.")
        self.app_settings_reload_btn = ttk.Button(
            footer, text="Reload from Disk", command=self._on_app_settings_reload
        )
        self.app_settings_reload_btn.pack(side=tk.LEFT, padx=(0, 6))
        _Tooltip(tk, self.app_settings_reload_btn, "Discard unsaved edits and reload config/settings.json from disk.")
        self.app_settings_reset_btn = ttk.Button(
            footer, text="Reset Settings to Defaults", command=self._on_app_settings_reset
        )
        self.app_settings_reset_btn.pack(side=tk.LEFT)
        _Tooltip(tk, self.app_settings_reset_btn, "Restore config/settings.json fields back to their default values.")
        ttk.Button(footer, text="Close", command=_close_settings).pack(side=tk.RIGHT)

        ttk.Label(
            win,
            textvariable=self.app_settings_status_var,
            foreground="#333333",
            wraplength=920,
            justify=tk.LEFT,
            padding=(8, 0, 8, 6),
        ).pack(fill=tk.X)

        self._refresh_settings_tab()
        self._load_app_settings_into_ui()
        self._refresh_calibration_badges()
        self._set_running_ui(self.controller.running)

    def _refresh_settings_tab(self) -> None:
        try:
            models = self.controller.list_available_models()
        except Exception as exc:
            self.settings_meta_var.set(f"Failed to load models: {exc}")
            return
        self._models_by_id = {str(m["model_id"]): m for m in models}
        ids = sorted(self._models_by_id.keys())
        self._model_label_to_id = {}
        self._model_id_to_label = {}
        labels: list[str] = []
        for mid in ids:
            lbl = format_model_choice_label(self._models_by_id[mid])
            self._model_label_to_id[lbl] = mid
            self._model_id_to_label[mid] = lbl
            labels.append(lbl)
        self.settings_model_cb.configure(values=labels)
        if not ids:
            self.settings_meta_var.set("No model templates found.")
            return
        selected = self.active_model_id if self.active_model_id in self._models_by_id else ids[0]
        self.active_model_id = selected
        self.controller.active_model_id = selected
        self._selected_settings_model_id = selected
        self._settings_loading = True
        try:
            self.settings_model_var.set(self._model_id_to_label[selected])
            model = self._models_by_id[selected]
            origin = "built-in (user override)" if (model.get("is_builtin") and model.get("has_user_override")) else (
                "built-in" if model.get("is_builtin") else "custom user model"
            )
            self.settings_meta_var.set(
                f"Source: {origin} | Path: {model.get('source_path', '')} | "
                f"Summary: {format_copy_steps_summary(model.get('copy_steps'))}"
            )
            self.settings_display_name_var.set(str(model.get("display_name", selected)))
            self.settings_title_hint_var.set(str(model.get("chat_window_title_hint", "")))
            stop_key = str(model.get("stop_detect_mode", "match_idle"))
            self.settings_stop_mode_var.set(
                STOP_DETECT_MODE_KEY_TO_LABEL.get(stop_key, STOP_DETECT_MODE_KEY_TO_LABEL["match_idle"])
            )
            ahk_cfg = self.controller.settings.get("ahk") if isinstance(self.controller.settings.get("ahk"), dict) else {}
            try:
                delay_ms = int(ahk_cfg.get("fixed_delay_ms", DEFAULT_EDITABLE_SETTINGS["ahk"]["fixed_delay_ms"]))
            except (TypeError, ValueError):
                delay_ms = int(DEFAULT_EDITABLE_SETTINGS["ahk"]["fixed_delay_ms"])
            delay_sec = delay_ms / 1000.0
            self.settings_fixed_delay_sec_var.set(f"{delay_sec:g}")
            self._update_fixed_delay_visibility()
            send_key = str(model.get("send_method", "enter"))
            self.settings_send_method_var.set(
                SEND_METHOD_KEY_TO_LABEL.get(send_key, SEND_METHOD_KEY_TO_LABEL["enter"])
            )
            self.settings_focus_input_var.set(bool(model.get("focus_input_before_copy", True)))
            self._editing_copy_steps = list(model.get("copy_steps", []))
            self._sync_steps_ui()
            self._clear_settings_dirty()
        finally:
            self._settings_loading = False
        cal = self.controller.read_calibration_info(selected)
        comp = cal.get("completeness") or {"completed_steps": 0, "total_steps": 2, "missing_labels": []}
        status_txt = "CALIBRATED" if cal.get("calibrated") else "UNCALIBRATED"
        missing_txt = (", missing: " + ", ".join(comp["missing_labels"])) if comp.get("missing_labels") else ""
        self.settings_cal_status_var.set(
            f"Calibration: {status_txt} ({comp.get('completed_steps', 0)}/{comp.get('total_steps', 2)} steps){missing_txt} | {cal.get('path', '')}"
        )
        self._refresh_calibration_badges()

    def _update_fixed_delay_visibility(self) -> None:
        if not hasattr(self, "_settings_fixed_delay_frame"):
            return
        try:
            if not self._settings_fixed_delay_frame.winfo_exists():
                return
        except self.tk.TclError:
            return
        stop_label = self.settings_stop_mode_var.get().strip()
        stop_key = STOP_DETECT_MODE_LABEL_TO_KEY.get(stop_label, "match_idle")
        if stop_key == "fixed_delay":
            self._settings_fixed_delay_frame.grid()
        else:
            self._settings_fixed_delay_frame.grid_remove()

    def _on_settings_stop_mode_changed(self) -> None:
        self._update_fixed_delay_visibility()
        self._mark_settings_dirty()

    def _on_settings_model_changed(self) -> None:
        chosen = self._selected_settings_model_id_resolved()
        if not chosen:
            return
        try:
            self.controller.set_active_model(
                chosen, export_runtime=True, notify_bridge=True, persist_settings=True
            )
        except Exception as exc:
            self.messagebox.showerror("Switch Model Failed", str(exc))
            return
        self.active_model_id = chosen
        self._selected_settings_model_id = chosen
        self._refresh_settings_tab()
        self._refresh_health_badge()
        self.status_msg_var.set(f"Active model switched to '{chosen}'.")
        self._append_log("INFO", f"Active model switched to '{chosen}'.")

    def _on_settings_save_override(self) -> None:
        model_id = self._selected_settings_model_id_resolved()
        if not model_id:
            self.messagebox.showwarning("Settings", "Select a model first.")
            return
        try:
            norm_steps = normalize_copy_steps(self._editing_copy_steps)
        except Exception as exc:
            self.messagebox.showerror("Invalid copy_steps", str(exc))
            return
        cp_changed = self._settings_click_points_changed
        base_model = dict(self._models_by_id.get(model_id, {}))
        base_model["display_name"] = self.settings_display_name_var.get().strip() or model_id
        base_model["chat_window_title_hint"] = self.settings_title_hint_var.get().strip()
        stop_label = self.settings_stop_mode_var.get().strip()
        stop_key = STOP_DETECT_MODE_LABEL_TO_KEY.get(stop_label, "match_idle")
        base_model["stop_detect_mode"] = stop_key
        if stop_key == "fixed_delay":
            raw_delay = self.settings_fixed_delay_sec_var.get().strip()
            try:
                delay_sec = float(raw_delay)
                if delay_sec < 0:
                    raise ValueError("Delay must be >= 0 seconds.")
                delay_ms = int(round(delay_sec * 1000))
            except Exception as exc:
                self.messagebox.showerror("Invalid Fixed Delay", f"Fixed Delay (s) must be a non-negative number: {exc}")
                return
            try:
                updated_settings = dict(self.controller.settings)
                ahk_section = dict(updated_settings.get("ahk") or {})
                ahk_section["fixed_delay_ms"] = delay_ms
                updated_settings["ahk"] = ahk_section
                settings_path = self.controller.repo_root / "config" / "settings.json"
                save_settings_atomic(settings_path, updated_settings)
                self.controller.settings = updated_settings
                if "fixed_delay_ms" in self.app_ahk_vars:
                    self.app_ahk_vars["fixed_delay_ms"].set(str(delay_ms))
            except Exception as exc:
                self.messagebox.showerror("Save Fixed Delay Failed", str(exc))
                return
        send_label = self.settings_send_method_var.get().strip()
        base_model["send_method"] = SEND_METHOD_LABEL_TO_KEY.get(send_label, "enter")
        base_model["focus_input_before_copy"] = bool(self.settings_focus_input_var.get())
        base_model["copy_steps"] = norm_steps
        try:
            saved_path = self.controller.save_model_template(
                model_id, base_model, export_runtime=True, notify_bridge=True
            )
        except Exception as exc:
            self.messagebox.showerror("Save Changes Failed", str(exc))
            return
        self._refresh_settings_tab()
        self._refresh_health_badge()
        msg = f"Saved changes for '{model_id}' -> {saved_path}"
        self.status_msg_var.set(msg)
        self._append_log("INFO", msg)
        if cp_changed:
            self.messagebox.showinfo(
                "Recalibration Recommended",
                "You modified click-point steps. Run Ctrl+Alt+C (or click 'Calibrate...') to record the updated screen coordinates.",
            )

    def _on_settings_reset_override(self) -> None:
        model_id = self._selected_settings_model_id_resolved()
        if not model_id:
            return
        if not self.messagebox.askyesno(
            "Reset / Delete Override",
            f"Reset/delete user override for model '{model_id}'?",
        ):
            return
        try:
            res = self.controller.reset_or_delete_model(
                model_id, export_runtime=True, notify_bridge=True
            )
        except Exception as exc:
            self.messagebox.showerror("Reset Failed", str(exc))
            return
        self._refresh_settings_tab()
        self._refresh_health_badge()
        msg = f"Model '{model_id}' action={res.get('action', 'done')}."
        self.status_msg_var.set(msg)
        self._append_log("INFO", msg)

    def _on_settings_apply_reload(self) -> None:
        model_id = self._selected_settings_model_id_resolved() or self.active_model_id
        try:
            out_path, cmd_id = self.controller.reload_bridge_config(model_id=model_id)
        except Exception as exc:
            self.messagebox.showerror("Reload Failed", str(exc))
            return
        msg = f"Exported {out_path.name} and sent reload_config (cmd #{cmd_id})."
        self.status_msg_var.set(msg)
        self._append_log("INFO", msg)

    def _on_settings_test_copy(self) -> None:
        model_id = self._selected_settings_model_id_resolved() or self.active_model_id
        if self._settings_dirty:
            proceed = self.messagebox.askyesno(
                "Unsaved Changes",
                "You have unsaved changes. Save and apply them to the bridge before running Test Copy?",
            )
            if proceed:
                self._on_settings_save_override()
        try:
            cmd_id = self.controller.request_test_copy(model_id=model_id)
        except Exception as exc:
            self.messagebox.showerror("Test Copy Failed", str(exc))
            return
        self._pending_test_copy_cmd_id = cmd_id
        msg = f"Sent test_copy (cmd #{cmd_id}); waiting for bridge result..."
        self.settings_test_copy_var.set(msg)
        self._append_log("INFO", msg)

    # ---------- Phase 12: config/settings.json Editor ----------

    def _on_toggle_advanced_settings(self) -> None:
        if not hasattr(self, "app_advanced_container"):
            return
        if self.app_show_advanced_var.get():
            self.app_advanced_container.grid(row=1, column=0, sticky="ew")
        else:
            self.app_advanced_container.grid_forget()

    def _load_app_settings_into_ui(self, data: dict[str, Any] | None = None) -> None:
        src = data if isinstance(data, dict) else self.controller.settings
        perm = src.get("permissions") if isinstance(src.get("permissions"), dict) else {}
        preset = str(perm.get("preset", "auto")).strip().lower()
        if preset not in VALID_PRESETS:
            preset = "auto"
        self.app_perm_preset_var.set(preset)
        overrides = perm.get("overrides") if isinstance(perm.get("overrides"), dict) else {}
        for tool_name in SETTINGS_ACTION_TOOLS:
            raw_ov = str(overrides.get(tool_name, "")).strip().lower()
            label = raw_ov.capitalize() if raw_ov in ("allow", "ask", "deny") else "Inherit"
            self.app_perm_override_vars[tool_name].set(label)

        lim = src.get("limits") if isinstance(src.get("limits"), dict) else {}
        for key, default_val in DEFAULT_EDITABLE_SETTINGS["limits"].items():
            if key == "ignore_max_turns":
                continue
            self.app_limit_vars[key].set(str(lim.get(key, default_val)))
        self.app_ignore_max_turns_var.set(bool(lim.get("ignore_max_turns", False)))
        self._update_max_turns_enabled()

        mem = src.get("memory") if isinstance(src.get("memory"), dict) else {}
        self.app_use_memory_var.set(bool(mem.get("use_memory", False)))
        self.app_memory_max_chars_var.set(str(mem.get("max_chars", 2000)))

        hist = src.get("history") if isinstance(src.get("history"), dict) else {}
        self.app_history_max_runs_var.set(str(hist.get("max_runs_kept", 20)))

        orch = src.get("orchestrator") if isinstance(src.get("orchestrator"), dict) else {}
        for key in ("poll_interval_ms", "capture_timeout_sec", "needs_attention_failures"):
            self.app_orch_vars[key].set(
                str(orch.get(key, DEFAULT_EDITABLE_SETTINGS["orchestrator"][key]))
            )
        self.app_orch_auto_exit_var.set(bool(orch.get("auto_exit_on_finish", True)))
        self.app_orch_semi_manual_var.set(bool(orch.get("semi_manual", False)))
        self.app_orch_semi_manual_action_var.set(
            str(orch.get("semi_manual_action", "paste_only"))
        )
        self._update_semi_manual_enabled()

        ahk = src.get("ahk") if isinstance(src.get("ahk"), dict) else {}
        for key, default_val in DEFAULT_EDITABLE_SETTINGS["ahk"].items():
            if key == "quit_ahk_on_finish":
                self.app_ahk_quit_on_finish_var.set(bool(ahk.get(key, default_val)))
            else:
                self.app_ahk_vars[key].set(str(ahk.get(key, default_val)))

        enter = src.get("enter") if isinstance(src.get("enter"), dict) else {}
        self.app_enter_regex_var.set(
            str(enter.get("keyword_regex", DEFAULT_EDITABLE_SETTINGS["enter"]["keyword_regex"]))
        )
        self.app_enter_capture_sel_var.set(bool(enter.get("capture_selection", False)))

        paths = src.get("paths") if isinstance(src.get("paths"), dict) else {}
        for key, var in self.app_paths_vars.items():
            var.set(str(paths.get(key, "")))

    def _update_semi_manual_enabled(self) -> None:
        enabled = bool(self.app_orch_semi_manual_var.get())
        if getattr(self, "app_semi_action_combo", None) is not None:
            self.app_semi_action_combo.configure(state="readonly" if enabled else self.tk.DISABLED)
        if getattr(self, "app_semi_action_label", None) is not None:
            self.app_semi_action_label.configure(state=self.tk.NORMAL if enabled else self.tk.DISABLED)

    def _update_max_turns_enabled(self) -> None:
        disabled = bool(self.app_ignore_max_turns_var.get())
        state = self.tk.DISABLED if disabled else self.tk.NORMAL
        if getattr(self, "app_max_turns_entry", None) is not None:
            self.app_max_turns_entry.configure(state=state)
        if getattr(self, "app_max_turns_label", None) is not None:
            self.app_max_turns_label.configure(state=state)

    def _collect_app_settings_form(self) -> dict[str, Any]:
        return {
            "permissions": {
                "preset": self.app_perm_preset_var.get().strip().lower(),
                "overrides": {
                    tool: var.get().strip() for tool, var in self.app_perm_override_vars.items()
                },
            },
            "limits": {
                **{k: v.get() for k, v in self.app_limit_vars.items()},
                "ignore_max_turns": bool(self.app_ignore_max_turns_var.get()),
            },
            "memory": {
                "use_memory": bool(self.app_use_memory_var.get()),
                "max_chars": self.app_memory_max_chars_var.get(),
            },
            "history": {"max_runs_kept": self.app_history_max_runs_var.get()},
            "orchestrator": {
                **{k: v.get() for k, v in self.app_orch_vars.items()},
                "auto_exit_on_finish": bool(self.app_orch_auto_exit_var.get()),
                "semi_manual": bool(self.app_orch_semi_manual_var.get()),
                "semi_manual_action": self.app_orch_semi_manual_action_var.get().strip().lower(),
            },
            "ahk": {
                **{k: v.get() for k, v in self.app_ahk_vars.items()},
                "quit_ahk_on_finish": bool(self.app_ahk_quit_on_finish_var.get()),
            },
            "enter": {
                "keyword_regex": self.app_enter_regex_var.get(),
                "capture_selection": bool(self.app_enter_capture_sel_var.get()),
            },
        }

    def _on_app_settings_save(self) -> None:
        try:
            updated = build_settings_update(self.controller.settings, self._collect_app_settings_form())
            settings_path = self.controller.repo_root / "config" / "settings.json"
            save_settings_atomic(settings_path, updated)
        except Exception as exc:
            self.app_settings_status_var.set(f"Validation error: {exc}")
            self.messagebox.showerror("Invalid Settings", str(exc))
            return
        self.controller.settings = updated
        msg = "Settings saved atomically to config/settings.json. Changes apply on the next run."
        self.app_settings_status_var.set(msg)
        self.status_msg_var.set(msg)
        self._append_log("INFO", msg)

    def _on_app_settings_reload(self) -> None:
        settings_path = self.controller.repo_root / "config" / "settings.json"
        try:
            loaded = load_settings_from_disk(settings_path)
        except Exception as exc:
            self.app_settings_status_var.set(f"Reload failed: {exc}")
            self.messagebox.showerror("Reload Failed", str(exc))
            return
        self.controller.settings = loaded
        self._load_app_settings_into_ui(loaded)
        msg = "Reloaded config/settings.json from disk. Changes apply on the next run."
        self.app_settings_status_var.set(msg)
        self.status_msg_var.set(msg)
        self._append_log("INFO", msg)

    def _on_app_settings_reset(self) -> None:
        if not self.messagebox.askyesno(
            "Reset Settings to Defaults",
            "Reset editable settings in config/settings.json to defaults?\n\n"
            "Your active model selection, saved models, and calibrations will NOT be deleted.",
        ):
            return
        try:
            updated = reset_settings_to_defaults(
                self.controller.settings,
                active_model_id=self.active_model_id or self.controller.settings.get("profile"),
            )
            settings_path = self.controller.repo_root / "config" / "settings.json"
            save_settings_atomic(settings_path, updated)
        except Exception as exc:
            self.app_settings_status_var.set(f"Reset failed: {exc}")
            self.messagebox.showerror("Reset Failed", str(exc))
            return
        self.controller.settings = updated
        self._load_app_settings_into_ui(updated)
        msg = "Settings reset to defaults (active model & calibrations preserved). Changes apply on the next run."
        self.app_settings_status_var.set(msg)
        self.status_msg_var.set(msg)
        self._append_log("INFO", msg)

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
        msg, has_warnings = format_undo_result_text(result)
        log_msg = " | ".join(line.strip() for line in msg.splitlines() if line.strip())
        if result.get("ok"):
            if has_warnings:
                self._append_log("WARN", log_msg)
                self.messagebox.showwarning("Undo Completed With Warnings", msg)
            else:
                self._append_log("INFO", log_msg)
                self.messagebox.showinfo("Undo Complete", msg)
        else:
            self._append_log("ERROR", f"Undo failed for {run_id}: {log_msg}")
            self.messagebox.showerror("Undo Failed", msg)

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

    def _on_open_calibration(self) -> None:
        tk = self.tk
        ttk = self.ttk
        win = tk.Toplevel(self.root)
        win.title("Calibration & Bridge Guide")
        win.geometry("720x520")
        win.minsize(580, 440)

        frame = ttk.Frame(win, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.columnconfigure(0, weight=1)

        status_var = tk.StringVar(value="")
        details_var = tk.StringVar(value="")
        guide_var = tk.StringVar(value="")

        status_frame = ttk.LabelFrame(frame, text="Current Calibration State", padding=8)
        status_frame.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        status_frame.columnconfigure(0, weight=1)

        ttk.Label(status_frame, textvariable=status_var, font=("Segoe UI", 10, "bold")).grid(
            row=0, column=0, sticky="w", pady=(0, 6)
        )
        ttk.Label(
            status_frame,
            textvariable=details_var,
            font=("Consolas", 9),
            justify=tk.LEFT,
            wraplength=660,
        ).grid(row=1, column=0, sticky="w")

        guide_frame = ttk.LabelFrame(frame, text="How to Calibrate (AHK Bridge)", padding=8)
        guide_frame.grid(row=1, column=0, sticky="nsew", pady=(0, 10))
        frame.rowconfigure(1, weight=1)
        ttk.Label(guide_frame, textvariable=guide_var, justify=tk.LEFT, wraplength=660).grid(
            row=0, column=0, sticky="w"
        )

        def _refresh_view() -> None:
            info = self.controller.read_calibration_info()
            comp = info.get("completeness") or {
                "complete": False,
                "missing_labels": [],
                "completed_steps": 0,
                "total_steps": 2,
            }
            if info["calibrated"]:
                status_var.set("Status: CALIBRATED")
            elif info["warnings"]:
                status_var.set("Status: NEEDS ATTENTION")
            else:
                status_var.set("Status: UNCALIBRATED")
            model_label = info.get("model_id") or "(default)"
            title_hint = info["chat_window_title_hint"] or "(none)"
            cx, cy = info["chat_input"]
            sx, sy = info["stop_btn"]
            px, py = info["copy_btn"]
            stop_col = info["stop_btn_idle_color"] or "(none)"
            summary = info.get("copy_steps_summary") or "(none)"
            click_points = info.get("click_points") or []
            step_coords = info.get("step_coords") or {}
            lines = [
                f"Model: {model_label} | Steps: {comp['completed_steps']}/{comp['total_steps']}",
                f"File: {info['path']} ({'present' if info['exists'] else 'missing'})",
                f"Window: {title_hint}",
                f"HWND: {info['chat_hwnd']} | Copy mode: {info['copy_mode']}",
                f"Copy steps: {summary}",
                f"Chat input: ({cx}, {cy})",
                f"Stop/Send pixel: ({sx}, {sy}) color={stop_col}",
            ]
            for cp in click_points:
                sid = cp["id"]
                lbl = cp["label"]
                pt = step_coords.get(sid)
                if isinstance(pt, dict):
                    pt_x = int(pt.get("x", 0) or 0)
                    pt_y = int(pt.get("y", 0) or 0)
                    lines.append(f"  - {lbl} ({sid}): ({pt_x}, {pt_y})")
                else:
                    lines.append(f"  - {lbl} ({sid}): (uncalibrated)")
            if not click_points and (px != 0 or py != 0):
                lines.append(f"Copy button (legacy): ({px}, {py})")
            if comp.get("missing_labels"):
                lines.append("Missing: " + ", ".join(comp["missing_labels"]))
            if info["warnings"]:
                lines.append("Warnings: " + "; ".join(info["warnings"]))
            details_var.set("\n".join(lines))

            guide_var.set(build_calibration_guide_text(info))
            self._refresh_health_badge()

        def _reset_calibration() -> None:
            if self.controller.running:
                self.messagebox.showwarning(
                    "Run Active", "Stop the active run before resetting calibration.", parent=win
                )
                return
            cal_path = self.controller.get_calibration_path()
            if not self.messagebox.askyesno(
                "Reset Calibration",
                f"Delete {cal_path} so you can recalibrate from scratch with Ctrl+Alt+C?",
                parent=win,
            ):
                return
            try:
                removed = self.controller.clear_calibration()
            except Exception as exc:
                self.messagebox.showerror("Reset Failed", str(exc), parent=win)
                return
            msg = (
                f"Cleared {cal_path}. Press Ctrl+Alt+C in your chat window to recalibrate."
                if removed
                else f"No calibration file found at {cal_path}."
            )
            self._append_log("INFO", msg)
            self.status_msg_var.set(msg)
            _refresh_view()

        _refresh_view()

        btns = ttk.Frame(frame)
        btns.grid(row=2, column=0, sticky="ew")
        ttk.Button(btns, text="Refresh", command=_refresh_view).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btns, text="Reset Calibration", command=_reset_calibration).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Button(btns, text="Close", command=win.destroy).pack(side=tk.RIGHT)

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
        if self._settings_win is not None:
            try:
                self._settings_win.destroy()
            except Exception:
                pass
            self._settings_win = None
            self._settings_notebook = None
        for entry in list(self._popout_windows.values()):
            win = entry.get("win")
            if win is not None:
                try:
                    win.destroy()
                except Exception:
                    pass
        self._popout_windows.clear()
        if self._active_modal is not None:
            self._active_modal.close_silently()
            self._active_modal = None
        self.controller.shutdown(timeout=3.0)
        try:
            self.root.destroy()
        except Exception:
            pass

    def _make_popout_button(
        self,
        parent: Any,
        *,
        key: str,
        title: str,
        source_widget: Any,
        editable: bool = False,
        font: tuple[str, int] = ("Consolas", 10),
        text: str = "Pop Out",
        width: int | None = None,
    ) -> Any:
        kwargs: dict[str, Any] = {
            "text": text,
            "command": lambda: self._open_text_popout(
                key=key,
                title=title,
                source_widget=source_widget,
                editable=editable,
                font=font,
            ),
        }
        if width is not None:
            kwargs["width"] = width
        return self.ttk.Button(parent, **kwargs)

    def _open_text_popout(
        self,
        *,
        key: str,
        title: str,
        source_widget: Any,
        editable: bool = False,
        font: tuple[str, int] = ("Consolas", 10),
    ) -> None:
        tk = self.tk
        ttk = self.ttk
        existing = self._popout_windows.get(key)
        if existing is not None:
            win = existing.get("win")
            if win is not None:
                try:
                    if win.winfo_exists():
                        if not editable:
                            self._refresh_text_popout(key)
                        win.deiconify()
                        win.lift()
                        win.focus_force()
                        return
                except tk.TclError:
                    pass
            self._popout_windows.pop(key, None)

        win = tk.Toplevel(self.root)
        win.title(f"{title} — NoKeyAgent")
        win.geometry("820x560")
        win.minsize(480, 300)
        win.columnconfigure(0, weight=1)
        win.rowconfigure(0, weight=1)

        body = ttk.Frame(win, padding=8)
        body.grid(row=0, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)

        pop_text = tk.Text(body, wrap=tk.WORD, font=font)
        pop_scroll = ttk.Scrollbar(body, orient=tk.VERTICAL, command=pop_text.yview)
        pop_text.configure(yscrollcommand=pop_scroll.set)
        pop_text.grid(row=0, column=0, sticky="nsew")
        pop_scroll.grid(row=0, column=1, sticky="ns")

        def _sync_from_source() -> None:
            try:
                if not pop_text.winfo_exists() or not source_widget.winfo_exists():
                    return
            except tk.TclError:
                return
            content = source_widget.get("1.0", "end-1c")
            yview = pop_text.yview()
            at_bottom = yview[1] >= 0.99
            pop_text.configure(state=tk.NORMAL)
            pop_text.delete("1.0", tk.END)
            pop_text.insert("1.0", content)
            if not editable:
                pop_text.configure(state=tk.DISABLED)
                if at_bottom:
                    pop_text.see(tk.END)

        def _sync_to_source(_event: Any = None) -> None:
            if not editable:
                return
            try:
                if not pop_text.winfo_exists() or not source_widget.winfo_exists():
                    return
            except tk.TclError:
                return
            content = pop_text.get("1.0", "end-1c")
            source_widget.delete("1.0", tk.END)
            source_widget.insert("1.0", content)
            if source_widget is getattr(self, "memory_text", None):
                source_widget.edit_modified(True)
                self._on_memory_modified()

        def _copy_all() -> None:
            try:
                data = pop_text.get("1.0", "end-1c")
                win.clipboard_clear()
                win.clipboard_append(data)
                self.status_msg_var.set(f"Copied {title} to clipboard.")
            except Exception:
                pass

        _sync_from_source()
        if editable:
            pop_text.bind("<KeyRelease>", _sync_to_source)

        btns = ttk.Frame(body)
        btns.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Button(btns, text="Copy All", command=_copy_all).pack(side=tk.LEFT, padx=(0, 6))
        if editable:
            ttk.Button(btns, text="Pull from Main", command=_sync_from_source).pack(side=tk.LEFT, padx=(0, 6))
            ttk.Button(btns, text="Apply to Main", command=_sync_to_source).pack(side=tk.LEFT, padx=(0, 6))
        else:
            ttk.Button(btns, text="Refresh", command=_sync_from_source).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btns, text="Close", command=lambda: _on_pop_close()).pack(side=tk.RIGHT)

        def _on_pop_close() -> None:
            if editable:
                _sync_to_source()
            self._popout_windows.pop(key, None)
            try:
                win.destroy()
            except Exception:
                pass

        win.protocol("WM_DELETE_WINDOW", _on_pop_close)
        self._popout_windows[key] = {"win": win, "sync": _sync_from_source, "editable": editable}

    def _refresh_text_popout(self, key: str) -> None:
        entry = self._popout_windows.get(key)
        if entry is None:
            return
        sync_fn = entry.get("sync")
        if callable(sync_fn):
            sync_fn()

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
    use_memory_override: bool | None = None,
    model_override: str | None = None,
) -> int:
    """Create and run the tkinter desktop control window."""
    controller = GuiController(settings, repo_root=repo_root, model_id=model_override)
    app = NoKeyAgentGUI(
        controller,
        initial_workspace=workspace_override,
        initial_workflow=workflow_override,
        initial_mode=mode_override,
        initial_skill=skill_name,
        initial_use_memory=use_memory_override,
        initial_model=model_override,
    )
    app.mainloop()
    return 0
