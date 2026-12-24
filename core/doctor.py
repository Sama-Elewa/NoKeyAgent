from __future__ import annotations

import importlib.util
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from core.permissions import VALID_PRESETS
from core.profiles import (
    DEFAULT_AHK_CONFIG,
    ProfileError,
    VALID_COPY_MODES,
    VALID_SEND_METHODS,
    VALID_STOP_DETECT_MODES,
    calibration_completeness,
    extract_click_points,
    extract_profile_selectors,
    format_copy_steps_summary,
    get_profiles_dir,
    list_profiles,
    load_model,
    merge_ahk_config,
    normalize_copy_steps,
    resolve_calibration_path,
)
from core.sanitizer import safe_read_json, safe_read_text
from core.state_machine import PROTECTED_REPO_DIRS, validate_workspace_path

DEFAULT_MAX_CAL_AGE_DAYS = 30.0
REQUIRED_SETTINGS_SECTIONS = ("paths", "limits", "orchestrator", "ahk")
REQUIRED_PATH_KEYS = ("base_dir", "workspace_root", "ipc_dir", "state_dir", "log_file")
OPTIONAL_DEPS = ("python-docx", "pypdf")
_DEP_TO_IMPORT = {
    "python-docx": "docx",
    "pypdf": "pypdf",
}


@dataclass(frozen=True)
class DoctorCheck:
    name: str
    status: str  # "ok" | "warn" | "error"
    summary: str
    fix: str = ""


@dataclass
class DoctorReport:
    checks: list[DoctorCheck] = field(default_factory=list)

    @property
    def error_count(self) -> int:
        return sum(1 for c in self.checks if c.status == "error")

    @property
    def warning_count(self) -> int:
        return sum(1 for c in self.checks if c.status == "warn")

    @property
    def ok_count(self) -> int:
        return sum(1 for c in self.checks if c.status == "ok")

    @property
    def has_errors(self) -> bool:
        return self.error_count > 0

    @property
    def exit_code(self) -> int:
        return 1 if self.has_errors else 0

    def format_report(self) -> str:
        labels = {"ok": "[OK]", "warn": "[WARN]", "error": "[FAIL]"}
        lines = ["NoKeyAgent Doctor Report", "========================"]
        for chk in self.checks:
            tag = labels.get(chk.status, f"[{chk.status.upper()}]")
            lines.append(f"{tag:<6} {chk.name}: {chk.summary}")
            if chk.status in ("warn", "error") and chk.fix:
                lines.append(f"       Fix: {chk.fix}")
        lines.append(
            f"Summary: {self.ok_count} ok, {self.warning_count} warning(s), {self.error_count} error(s)"
        )
        return "\n".join(lines)


def _is_plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _default_dep_checker(import_name: str) -> bool:
    return importlib.util.find_spec(import_name) is not None


def _check_python_version(version_info: tuple[int, int, int]) -> DoctorCheck:
    major, minor, micro = version_info
    ver_str = f"{major}.{minor}.{micro}"
    if (major, minor) < (3, 10):
        return DoctorCheck(
            name="python_version",
            status="error",
            summary=f"Python {ver_str} is below required 3.10+.",
            fix="Install Python 3.10+ (python.org or MSYS2 MinGW64) and update PATH or local_paths.bat.",
        )
    return DoctorCheck(
        name="python_version",
        status="ok",
        summary=f"Python {ver_str} (3.10+ required).",
    )


def _check_settings_file(
    settings_path: Path,
) -> tuple[DoctorCheck, dict[str, Any] | None]:
    if not settings_path.exists():
        return (
            DoctorCheck(
                name="settings_schema",
                status="error",
                summary=f"Missing config file: {settings_path}",
                fix="Restore config/settings.json from git (git checkout -- config/settings.json) or recreate it.",
            ),
            None,
        )
    try:
        data = safe_read_json(settings_path, default=None)
    except (ValueError, OSError) as exc:
        return (
            DoctorCheck(
                name="settings_schema",
                status="error",
                summary=f"Invalid JSON in {settings_path.name}: {exc}",
                fix="Fix the JSON syntax error in config/settings.json (no trailing commas or comments) or restore it from git.",
            ),
            None,
        )
    if not isinstance(data, dict):
        return (
            DoctorCheck(
                name="settings_schema",
                status="error",
                summary=f"{settings_path.name} is empty or not a JSON object.",
                fix="Ensure config/settings.json contains a single top-level JSON object with paths, limits, orchestrator, profile, and ahk sections.",
            ),
            None,
        )

    errors: list[str] = []
    warnings: list[str] = []

    for section in REQUIRED_SETTINGS_SECTIONS:
        if section not in data or not isinstance(data.get(section), dict):
            errors.append(f"missing or non-object section '{section}'")

    if "profile" not in data:
        warnings.append("missing top-level 'profile' key")
    else:
        prof = data.get("profile")
        if not isinstance(prof, str) or not prof.strip():
            errors.append("'profile' must be a non-empty string")

    paths = data.get("paths")
    if isinstance(paths, dict):
        for key in REQUIRED_PATH_KEYS:
            val = paths.get(key)
            if not isinstance(val, str) or not val.strip():
                errors.append(f"paths.{key} must be a non-empty string")

    limits = data.get("limits")
    if isinstance(limits, dict):
        for int_key in ("max_turns", "max_consecutive_errors", "max_tool_calls_per_turn"):
            if int_key in limits and (not _is_plain_int(limits[int_key]) or limits[int_key] < 1):
                errors.append(f"limits.{int_key} must be an integer >= 1")

    orch = data.get("orchestrator")
    if isinstance(orch, dict):
        if "poll_interval_ms" in orch and (
            not _is_number(orch["poll_interval_ms"]) or orch["poll_interval_ms"] <= 0
        ):
            errors.append("orchestrator.poll_interval_ms must be > 0")
        if "capture_timeout_sec" in orch and (
            not _is_number(orch["capture_timeout_sec"]) or orch["capture_timeout_sec"] <= 0
        ):
            errors.append("orchestrator.capture_timeout_sec must be > 0")
        if "needs_attention_failures" in orch and (
            not _is_plain_int(orch["needs_attention_failures"])
            or orch["needs_attention_failures"] < 1
        ):
            errors.append("orchestrator.needs_attention_failures must be an integer >= 1")

    perms = data.get("permissions")
    if perms is not None:
        if not isinstance(perms, dict):
            errors.append("permissions must be an object")
        else:
            preset = perms.get("preset", "auto")
            if preset not in VALID_PRESETS:
                errors.append(
                    f"permissions.preset must be one of {sorted(VALID_PRESETS)}, got {preset!r}"
                )
            overrides = perms.get("overrides", {})
            if not isinstance(overrides, dict):
                errors.append("permissions.overrides must be an object")

    ahk = data.get("ahk")
    if isinstance(ahk, dict):
        if "stop_detect_mode" in ahk:
            val = ahk["stop_detect_mode"]
            if not isinstance(val, str) or val.strip().lower() not in VALID_STOP_DETECT_MODES:
                errors.append(f"ahk.stop_detect_mode invalid: {val!r}")
        if "copy_mode" in ahk:
            val = ahk["copy_mode"]
            if not isinstance(val, str) or val.strip().lower() not in VALID_COPY_MODES:
                errors.append(f"ahk.copy_mode invalid: {val!r}")
        if "send_method" in ahk:
            val = ahk["send_method"]
            if not isinstance(val, str) or val.strip().lower() not in VALID_SEND_METHODS:
                errors.append(f"ahk.send_method invalid: {val!r}")

    if errors:
        return (
            DoctorCheck(
                name="settings_schema",
                status="error",
                summary="Schema errors: " + "; ".join(errors),
                fix="Update config/settings.json to fix the reported field(s) or compare against README.md.",
            ),
            data,
        )
    if warnings:
        return (
            DoctorCheck(
                name="settings_schema",
                status="warn",
                summary="Valid JSON with warning(s): " + "; ".join(warnings),
                fix="Add \"profile\": \"gemini\" (or \"gemini_firefox\") at the top level of config/settings.json.",
            ),
            data,
        )
    return (
        DoctorCheck(
            name="settings_schema",
            status="ok",
            summary=f"Valid schema ({settings_path.name}, profile='{data['profile']}').",
        ),
        data,
    )


def _check_repo_paths(
    repo_root: Path,
    settings: dict[str, Any],
    workspace_override: Path | str | None = None,
) -> tuple[DoctorCheck, dict[str, Path]]:
    paths = settings.get("paths")
    if not isinstance(paths, dict):
        return (
            DoctorCheck(
                name="repo_paths",
                status="error",
                summary="Cannot resolve paths because 'paths' section is missing or invalid.",
                fix="Add a valid 'paths' object to config/settings.json.",
            ),
            {},
        )

    for key in REQUIRED_PATH_KEYS:
        val = paths.get(key)
        if not isinstance(val, str) or not val.strip() or "\x00" in val:
            return (
                DoctorCheck(
                    name="repo_paths",
                    status="error",
                    summary=f"paths.{key} is missing, empty, or contains a null byte.",
                    fix=f"Set paths.{key} in config/settings.json to a valid relative path.",
                ),
                {},
            )

    raw_base = Path(paths["base_dir"])
    base_dir = raw_base if raw_base.is_absolute() else (repo_root / raw_base).resolve()

    def resolve_entry(raw: str) -> Path:
        p = Path(raw)
        return p if p.is_absolute() else (base_dir / p).resolve()

    resolved = {
        "base_dir": base_dir,
        "workspace_root": resolve_entry(paths["workspace_root"]),
        "ipc_dir": resolve_entry(paths["ipc_dir"]),
        "state_dir": resolve_entry(paths["state_dir"]),
        "log_file": resolve_entry(paths["log_file"]),
    }

    errors: list[str] = []
    warnings: list[str] = []

    if not base_dir.exists() or not base_dir.is_dir():
        errors.append(f"base_dir does not exist or is not a directory ({base_dir})")

    for dir_key in ("ipc_dir", "state_dir", "workspace_root"):
        target = resolved[dir_key]
        if target.exists() and not target.is_dir():
            errors.append(f"{dir_key} exists as a file, not a directory ({target})")
        elif not target.exists():
            warnings.append(f"{dir_key} does not exist yet ({target})")

    log_file = resolved["log_file"]
    if log_file.exists() and log_file.is_dir():
        errors.append(f"log_file points to a directory ({log_file})")

    # Ensure default workspace_root does not overlap protected repo dirs
    ws_target = resolved["workspace_root"]
    if workspace_override is not None:
        try:
            resolved["workspace_root"] = validate_workspace_path(
                workspace_override, repo_root, must_exist=True
            )
        except ValueError as exc:
            errors.append(str(exc))
    else:
        repo_norm = os.path.normcase(str(repo_root.resolve(strict=False)))
        ws_norm = os.path.normcase(str(ws_target.resolve(strict=False)))
        if ws_norm == repo_norm:
            errors.append("workspace_root cannot be the repository root")
        for dirname in PROTECTED_REPO_DIRS:
            prot = (repo_root / dirname).resolve(strict=False)
            prot_norm = os.path.normcase(str(prot))
            try:
                common = os.path.commonpath([ws_norm, prot_norm])
                if common == ws_norm or common == prot_norm:
                    errors.append(f"workspace_root overlaps protected dir '{dirname}/'")
            except ValueError:
                pass

    if errors:
        return (
            DoctorCheck(
                name="repo_paths",
                status="error",
                summary="Invalid path configuration: " + "; ".join(errors),
                fix="Update paths in config/settings.json so runtime dirs are valid folders and workspace_root stays outside protected repo directories.",
            ),
            resolved,
        )
    if warnings:
        return (
            DoctorCheck(
                name="repo_paths",
                status="warn",
                summary="Paths valid; missing runtime folder(s): " + "; ".join(warnings),
                fix="Create the missing folder(s) or run python core/main.py once so they are initialized automatically.",
            ),
            resolved,
        )
    return (
        DoctorCheck(
            name="repo_paths",
            status="ok",
            summary=f"base_dir={base_dir}, workspace={resolved['workspace_root'].name}/, ipc={resolved['ipc_dir'].name}/, state={resolved['state_dir'].name}/",
        ),
        resolved,
    )


def _check_active_profile(
    repo_root: Path,
    settings: dict[str, Any],
    *,
    state_dir: Path | None = None,
) -> tuple[DoctorCheck, dict[str, Any] | None]:
    profiles_dir = get_profiles_dir(repo_root)
    if "profile" not in settings or settings.get("profile") is None:
        available = list_profiles(profiles_dir)
        avail_msg = f" Available: {', '.join(available)}." if available else ""
        return (
            DoctorCheck(
                name="active_profile",
                status="warn",
                summary=f"No 'profile' selected in config/settings.json (falling back to built-in defaults).{avail_msg}",
                fix="Add \"profile\": \"gemini\" (or \"gemini_firefox\") to config/settings.json.",
            ),
            None,
        )
    raw_profile = settings.get("profile")
    if not isinstance(raw_profile, str) or not raw_profile.strip():
        return (
            DoctorCheck(
                name="active_profile",
                status="error",
                summary=f"Invalid 'profile' value in config/settings.json: {raw_profile!r}",
                fix="Set \"profile\" to a valid model/profile name in ahk/profiles/ (e.g., \"gemini\").",
            ),
            None,
        )
    try:
        profile_data = load_model(
            raw_profile, profiles_dir=profiles_dir, state_dir=state_dir
        )
    except ProfileError as exc:
        available = list_profiles(profiles_dir)
        fix_hint = (
            f"Create ahk/profiles/{raw_profile}.json or switch 'profile' to one of: {', '.join(available)}."
            if available
            else "Restore ahk/profiles/gemini.json from git."
        )
        return (
            DoctorCheck(
                name="active_profile",
                status="error",
                summary=str(exc),
                fix=fix_hint,
            ),
            None,
        )

    selectors = extract_profile_selectors(profile_data)
    ahk_cfg = settings.get("ahk") if isinstance(settings.get("ahk"), dict) else {}
    overridden = sorted(k for k in selectors if k in ahk_cfg)
    override_note = (
        f" (settings.ahk overrides: {', '.join(overridden)})" if overridden else ""
    )
    clean_name = raw_profile.strip().removesuffix(".json")
    origin = (
        f"state/models/{clean_name}.json"
        if profile_data.get("has_user_override")
        else f"ahk/profiles/{clean_name}.json"
    )
    raw_steps = profile_data.get("copy_steps")
    if raw_steps is not None:
        try:
            normalize_copy_steps(raw_steps)
        except Exception as exc:
            return (
                DoctorCheck(
                    name="active_profile",
                    status="error",
                    summary=f"Invalid copy_steps in {origin}: {exc}",
                    fix="Open the Settings tab in the GUI to fix copy_steps or reset the model override.",
                ),
                profile_data,
            )
    alias_note = (
        f" (legacy alias -> {profile_data.get('model_id')})"
        if clean_name == "gemini_firefox" and profile_data.get("model_id") and profile_data.get("model_id") != "gemini_firefox"
        else ""
    )
    steps_txt = format_copy_steps_summary(raw_steps)
    return (
        DoctorCheck(
            name="active_profile",
            status="ok",
            summary=(
                f"Loaded {origin}{alias_note} "
                f"(copy_mode={profile_data.get('copy_mode', 'keyboard')}, "
                f"stop_detect_mode={profile_data['stop_detect_mode']}, "
                f"send_method={profile_data['send_method']}, "
                f"steps={steps_txt}){override_note}."
            ),
        ),
        profile_data,
    )


def _check_optional_deps(dep_checker: Callable[[str], bool]) -> DoctorCheck:
    missing: list[str] = []
    present: list[str] = []
    for pkg in OPTIONAL_DEPS:
        if dep_checker(_DEP_TO_IMPORT[pkg]):
            present.append(pkg)
        else:
            missing.append(pkg)
    if missing:
        return DoctorCheck(
            name="optional_deps",
            status="warn",
            summary=(
                f"Optional document reader(s) not installed: {', '.join(missing)}"
                + (f" (installed: {', '.join(present)})" if present else "")
                + "."
            ),
            fix=f"Only needed for read_file on .docx/.pdf files. Install with: pip install {' '.join(missing)}",
        )
    return DoctorCheck(
        name="optional_deps",
        status="ok",
        summary=f"Installed: {', '.join(present)}.",
    )


def _check_calibration(
    state_dir: Path,
    effective_cfg: dict[str, Any],
    *,
    model_data: dict[str, Any] | None = None,
    model_id: str | None = None,
    now_ts: float,
    max_age_days: float,
) -> DoctorCheck:
    legacy_path = state_dir / "ahk_calibration.json"
    try:
        cal_path = resolve_calibration_path(state_dir, model_id)
    except ProfileError:
        cal_path = legacy_path
    if not cal_path.exists() and model_data is None and legacy_path.exists():
        cal_path = legacy_path
    if not cal_path.exists():
        return DoctorCheck(
            name="calibration",
            status="warn",
            summary=f"Calibration file not found: {cal_path}",
            fix="Start ahk\\bridge.ahk, keep the target chat tab active, and run Ctrl+Alt+C to calibrate.",
        )
    try:
        cal = safe_read_json(cal_path, default=None)
    except (ValueError, OSError) as exc:
        return DoctorCheck(
            name="calibration",
            status="error",
            summary=f"Invalid JSON in {cal_path.name}: {exc}",
            fix=f"Delete {cal_path} and recalibrate with Ctrl+Alt+C.",
        )
    if not isinstance(cal, dict):
        return DoctorCheck(
            name="calibration",
            status="error",
            summary=f"{cal_path.name} is empty or not a JSON object.",
            fix=f"Delete {cal_path} and recalibrate with Ctrl+Alt+C.",
        )

    age_days = max(0.0, (now_ts - cal_path.stat().st_mtime) / 86400.0)
    merged = merge_ahk_config(
        defaults=effective_cfg,
        calibration=cal,
    )
    copy_mode = str(merged.get("copy_mode", "keyboard")).strip().lower()

    issues: list[str] = []
    fixes: list[str] = []

    def is_zero_pair(x_key: str, y_key: str) -> bool:
        x = cal.get(x_key, 0)
        y = cal.get(y_key, 0)
        return not _is_plain_int(x) or not _is_plain_int(y) or (x == 0 and y == 0)

    if is_zero_pair("chat_input_x", "chat_input_y"):
        issues.append("chat_input_x/y are (0, 0) or missing")
        fixes.append("run Ctrl+Alt+C Step 1 over the prompt input box")
    if is_zero_pair("stop_btn_x", "stop_btn_y"):
        issues.append("stop_btn_x/y are (0, 0) or missing")
        fixes.append("run Ctrl+Alt+C Step 2 over the idle Stop/Send pixel")

    click_points = extract_click_points(merged.get("copy_steps"))
    comp = calibration_completeness(merged, cal)
    has_non_legacy_clicks = any(cp["id"] != "copy_button" for cp in click_points)
    if has_non_legacy_clicks or isinstance(cal.get("step_coords"), dict):
        step_coords = cal.get("step_coords") if isinstance(cal.get("step_coords"), dict) else {}
        for cp in click_points:
            pt = step_coords.get(cp["id"])
            if (
                not isinstance(pt, dict)
                or not _is_plain_int(pt.get("x", 0))
                or not _is_plain_int(pt.get("y", 0))
                or (pt.get("x", 0) == 0 and pt.get("y", 0) == 0)
            ):
                issues.append(f"missing click_point '{cp['label']}' ({cp['id']})")
                fixes.append("press Ctrl+Alt+C to complete all calibration steps for the active model")
    elif copy_mode == "click" and is_zero_pair("copy_btn_x", "copy_btn_y"):
        issues.append("copy_btn_x/y are (0, 0) or missing for click copy mode")
        fixes.append("press Ctrl+Alt+C to calibrate the copy button or switch copy_mode to 'keyboard'")

    if not _is_plain_int(cal.get("chat_hwnd", 0)) or int(cal.get("chat_hwnd", 0)) == 0:
        issues.append("chat_hwnd is 0 or missing")
        fixes.append("recalibrate over the target browser window with Ctrl+Alt+C")
    if age_days > max_age_days:
        issues.append(f"calibration is {age_days:.1f} days old (> {max_age_days:.0f} days)")
        fixes.append("press Ctrl+Alt+C if the browser window moved, resized, or reopened")

    steps_note = f", steps={comp['completed_steps']}/{comp['total_steps']}" if click_points else ""
    if issues:
        return DoctorCheck(
            name="calibration",
            status="warn",
            summary=f"{cal_path.name} ({age_days:.1f}d old, copy_mode={copy_mode}{steps_note}): " + "; ".join(issues),
            fix="; ".join(dict.fromkeys(fixes)) + ".",
        )
    return DoctorCheck(
        name="calibration",
        status="ok",
        summary=(
            f"{cal_path.name} present ({age_days:.1f}d old, copy_mode={copy_mode}{steps_note}, "
            f"hwnd={cal['chat_hwnd']}, input=({cal['chat_input_x']},{cal['chat_input_y']}))."
        ),
    )


def _check_prompt_init(ipc_dir: Path) -> DoctorCheck:
    prompt_path = ipc_dir / "prompt_init.txt"
    if not prompt_path.exists():
        return DoctorCheck(
            name="prompt_init",
            status="error",
            summary=f"Missing {prompt_path}",
            fix="Restore ipc\\prompt_init.txt from git (it must instruct the model to return a single JSON object in a ```json fence).",
        )
    try:
        text = safe_read_text(prompt_path).strip()
    except OSError as exc:
        return DoctorCheck(
            name="prompt_init",
            status="error",
            summary=f"Cannot read {prompt_path}: {exc}",
            fix="Check file permissions on ipc\\prompt_init.txt and retry.",
        )
    if not text:
        return DoctorCheck(
            name="prompt_init",
            status="error",
            summary=f"{prompt_path.name} is empty.",
            fix="Populate ipc\\prompt_init.txt with the initial system prompt template requiring a single ```json code fence.",
        )
    if "json" not in text.lower():
        return DoctorCheck(
            name="prompt_init",
            status="warn",
            summary=f"{prompt_path.name} is non-empty ({len(text)} chars) but does not mention 'json'.",
            fix="Verify ipc\\prompt_init.txt instructs the model to reply with a single ```json fenced object.",
        )
    return DoctorCheck(
        name="prompt_init",
        status="ok",
        summary=f"{prompt_path.name} present ({len(text)} chars).",
    )


def _check_status_health(ipc_dir: Path) -> DoctorCheck:
    status_path = ipc_dir / "status.json"
    if not status_path.exists():
        return DoctorCheck(
            name="connection_health",
            status="ok",
            summary="No ipc/status.json yet (will be created on first launch).",
        )
    try:
        st = safe_read_json(status_path, default=None)
    except (ValueError, OSError) as exc:
        return DoctorCheck(
            name="connection_health",
            status="warn",
            summary=f"ipc/status.json is unreadable: {exc}",
            fix="Delete ipc\\status.json to reset the IPC handshake before launching.",
        )
    if not isinstance(st, dict):
        return DoctorCheck(
            name="connection_health",
            status="warn",
            summary="ipc/status.json is empty or not a JSON object.",
            fix="Delete ipc\\status.json to reset the IPC handshake before launching.",
        )
    health = str(st.get("health", "")).strip()
    detail = str(st.get("health_detail", "")).strip()
    if not health:
        return DoctorCheck(
            name="connection_health",
            status="ok",
            summary="status.json has no health state yet (bridge has not reported since upgrade).",
        )
    if health in ("uncalibrated", "window_missing", "needs_attention"):
        return DoctorCheck(
            name="connection_health",
            status="warn",
            summary=f"Last reported health='{health}'" + (f": {detail}" if detail else "."),
            fix="Resolve the issue above (open the browser chat tab, press Ctrl+Alt+C to recalibrate, or use Ctrl+Alt+M for manual rescue).",
        )
    return DoctorCheck(
        name="connection_health",
        status="ok",
        summary=f"Last reported health='{health}'" + (f": {detail}" if detail else "."),
    )


def run_doctor(
    repo_root: Path,
    *,
    settings_path: Path | None = None,
    workspace_override: Path | str | None = None,
    python_version: tuple[int, int, int] | None = None,
    dep_checker: Callable[[str], bool] | None = None,
    now_ts: float | None = None,
    max_cal_age_days: float = DEFAULT_MAX_CAL_AGE_DAYS,
) -> DoctorReport:
    """Run diagnostic checks without modifying repository files."""
    resolved_repo = repo_root.resolve()
    resolved_settings_path = (
        settings_path if settings_path is not None else (resolved_repo / "config" / "settings.json")
    )
    ver = python_version if python_version is not None else sys.version_info[:3]
    checker = dep_checker if dep_checker is not None else _default_dep_checker
    now = time.time() if now_ts is None else now_ts

    report = DoctorReport()
    report.checks.append(_check_python_version((int(ver[0]), int(ver[1]), int(ver[2]))))

    settings_check, settings = _check_settings_file(resolved_settings_path)
    report.checks.append(settings_check)

    resolved_paths: dict[str, Path] = {
        "base_dir": resolved_repo,
        "workspace_root": resolved_repo / "workspace",
        "ipc_dir": resolved_repo / "ipc",
        "state_dir": resolved_repo / "state",
        "log_file": resolved_repo / "logs" / "agent.log",
    }
    profile_data: dict[str, Any] | None = None

    if settings is not None:
        paths_check, checked_paths = _check_repo_paths(
            resolved_repo, settings, workspace_override=workspace_override
        )
        report.checks.append(paths_check)
        if checked_paths:
            resolved_paths = checked_paths
        profile_check, profile_data = _check_active_profile(
            resolved_repo, settings, state_dir=resolved_paths["state_dir"]
        )
        report.checks.append(profile_check)
    else:
        report.checks.append(
            DoctorCheck(
                name="repo_paths",
                status="error",
                summary="Skipped path check because config/settings.json could not be loaded.",
                fix="Fix config/settings.json first, then re-run python core/main.py --doctor.",
            )
        )
        report.checks.append(
            DoctorCheck(
                name="active_profile",
                status="error",
                summary="Skipped profile check because config/settings.json could not be loaded.",
                fix="Fix config/settings.json first, then re-run python core/main.py --doctor.",
            )
        )

    report.checks.append(_check_optional_deps(checker))

    effective_cfg = merge_ahk_config(
        profile_data=profile_data,
        ahk_overrides=(settings.get("ahk") if isinstance(settings, dict) and isinstance(settings.get("ahk"), dict) else None),
        defaults=DEFAULT_AHK_CONFIG,
    )
    raw_model = settings.get("profile") if isinstance(settings, dict) else None
    active_model_id = (
        raw_model.strip()
        if isinstance(raw_model, str) and raw_model.strip()
        else None
    )
    report.checks.append(
        _check_calibration(
            resolved_paths["state_dir"],
            effective_cfg,
            model_data=profile_data,
            model_id=active_model_id,
            now_ts=now,
            max_age_days=max_cal_age_days,
        )
    )
    report.checks.append(_check_prompt_init(resolved_paths["ipc_dir"]))
    report.checks.append(_check_status_health(resolved_paths["ipc_dir"]))
    return report
