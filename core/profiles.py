from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from core.sanitizer import safe_read_json

PROFILE_METADATA_KEYS = frozenset({"name", "description", "browser", "site", "notes"})

REQUIRED_PROFILE_KEYS: tuple[str, ...] = (
    "chat_window_title_hint",
    "stop_detect_mode",
    "scroll_end_key",
    "scroll_settle_ms",
    "copy_mode",
    "copy_focus_key",
    "copy_focus_steps",
    "send_method",
)

VALID_STOP_DETECT_MODES = frozenset({"match_idle", "not_active", "fixed_delay"})
VALID_COPY_MODES = frozenset({"keyboard", "click"})
VALID_SEND_METHODS = frozenset({"enter", "ctrl_enter"})

_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

DEFAULT_AHK_CONFIG: dict[str, Any] = {
    "poll_interval_ms": 250,
    "keyword_regex": "",
    "capture_selection": False,
    "chat_hwnd": 0,
    "chat_window_title_hint": "Gemini",
    "chat_input_x": 0,
    "chat_input_y": 0,
    "stop_btn_x": 0,
    "stop_btn_y": 0,
    "stop_btn_idle_color": "",
    "stop_btn_active_color": "",
    "stop_detect_mode": "match_idle",
    "color_tolerance": 18,
    "start_appear_timeout_ms": 10000,
    "response_timeout_ms": 180000,
    "post_stop_delay_ms": 250,
    "copy_btn_x": 0,
    "copy_btn_y": 0,
    "copy_mode": "keyboard",
    "copy_anchor": "chat_input",
    "copy_focus_key": "Tab",
    "copy_focus_steps": 3,
    "copy_focus_step_delay_ms": 120,
    "copy_activate_key": "Enter",
    "copy_activate_delay_ms": 120,
    "scroll_click_x": 0,
    "scroll_click_y": 0,
    "scroll_end_key": "End",
    "scroll_settle_ms": 1000,
    "copy_retries": 3,
    "clip_wait_sec": 3.0,
    "send_method": "enter",
    "paste_settle_ms": 150,
    "click_settle_ms": 120,
    "needs_attention_failures": 2,
    "quit_ahk_on_finish": False,
}


class ProfileError(ValueError):
    """Raised when a browser profile name, path, or JSON schema is invalid."""


def _is_plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def normalize_profile_name(raw: Any) -> str:
    """Validate and normalize a profile name (accepting optional trailing .json)."""
    if not isinstance(raw, str):
        raise ProfileError("Profile name must be a non-empty string.")
    name = raw.strip()
    if not name:
        raise ProfileError("Profile name cannot be empty.")
    if name.lower().endswith(".json"):
        name = name[:-5]
    if not name or "/" in name or "\\" in name or ".." in name or ":" in name:
        raise ProfileError(
            f"Invalid profile name {raw!r}: must be a simple filename inside ahk/profiles/."
        )
    if not _PROFILE_NAME_RE.match(name):
        raise ProfileError(
            f"Invalid profile name {raw!r}: use only letters, digits, '.', '_', or '-'."
        )
    return name


def get_profiles_dir(repo_root: Path) -> Path:
    return repo_root / "ahk" / "profiles"


def list_profiles(profiles_dir: Path) -> list[str]:
    if not profiles_dir.is_dir():
        return []
    return sorted(p.stem for p in profiles_dir.glob("*.json") if p.is_file())


def resolve_profile_path(profile_name: str, profiles_dir: Path) -> Path:
    clean = normalize_profile_name(profile_name)
    resolved_dir = profiles_dir.resolve(strict=False)
    candidate = (resolved_dir / f"{clean}.json").resolve(strict=False)
    if candidate.parent != resolved_dir:
        raise ProfileError(f"Profile path escapes profiles directory: {profile_name!r}")
    return candidate


def validate_profile_data(data: Any, *, source_name: str = "profile") -> list[str]:
    """Return a list of schema validation errors for a decoded profile dict."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return [f"{source_name} must be a JSON object."]

    for key in REQUIRED_PROFILE_KEYS:
        if key not in data:
            errors.append(f"Missing required key '{key}'.")

    for str_key in ("chat_window_title_hint", "scroll_end_key", "copy_focus_key"):
        if str_key in data:
            val = data[str_key]
            if not isinstance(val, str) or not val.strip():
                errors.append(f"'{str_key}' must be a non-empty string.")

    if "stop_detect_mode" in data:
        val = data["stop_detect_mode"]
        if not isinstance(val, str) or val.strip().lower() not in VALID_STOP_DETECT_MODES:
            errors.append(
                f"'stop_detect_mode' must be one of {sorted(VALID_STOP_DETECT_MODES)}, got {val!r}."
            )

    if "copy_mode" in data:
        val = data["copy_mode"]
        if not isinstance(val, str) or val.strip().lower() not in VALID_COPY_MODES:
            errors.append(
                f"'copy_mode' must be one of {sorted(VALID_COPY_MODES)}, got {val!r}."
            )

    if "send_method" in data:
        val = data["send_method"]
        if not isinstance(val, str) or val.strip().lower() not in VALID_SEND_METHODS:
            errors.append(
                f"'send_method' must be one of {sorted(VALID_SEND_METHODS)}, got {val!r}."
            )

    if "scroll_settle_ms" in data:
        val = data["scroll_settle_ms"]
        if not _is_plain_int(val) or val < 0:
            errors.append(f"'scroll_settle_ms' must be an integer >= 0, got {val!r}.")

    if "copy_focus_steps" in data:
        val = data["copy_focus_steps"]
        if not _is_plain_int(val) or val < 1:
            errors.append(f"'copy_focus_steps' must be an integer >= 1, got {val!r}.")

    return errors


def load_profile(profile_name: str, profiles_dir: Path) -> dict[str, Any]:
    """Load and validate ahk/profiles/<profile_name>.json."""
    path = resolve_profile_path(profile_name, profiles_dir)
    if not path.exists():
        available = list_profiles(profiles_dir)
        hint = f" Available profiles: {', '.join(available)}." if available else ""
        raise ProfileError(f"Profile file not found: {path}.{hint}")
    try:
        data = safe_read_json(path, default=None)
    except (ValueError, OSError) as exc:
        raise ProfileError(f"Failed to parse profile JSON '{path}': {exc}") from exc
    errors = validate_profile_data(data, source_name=path.name)
    if errors:
        raise ProfileError(f"Invalid profile '{path.name}': " + "; ".join(errors))
    assert isinstance(data, dict)
    return data


def extract_profile_selectors(profile_data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in profile_data.items() if k not in PROFILE_METADATA_KEYS}


def merge_ahk_config(
    *,
    profile_data: dict[str, Any] | None = None,
    ahk_overrides: dict[str, Any] | None = None,
    calibration: dict[str, Any] | None = None,
    defaults: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge AHK config with strict precedence:
    defaults < profile_data < ahk_overrides < calibration.

    Matches bridge.ahk behavior for zero scroll_click_x/scroll_click_y in calibration:
    a calibrated 0 does not wipe a non-zero value from lower layers.
    """
    merged = dict(DEFAULT_AHK_CONFIG if defaults is None else defaults)

    if isinstance(profile_data, dict):
        for k, v in extract_profile_selectors(profile_data).items():
            merged[k] = v

    if isinstance(ahk_overrides, dict):
        for k, v in ahk_overrides.items():
            merged[k] = v

    if isinstance(calibration, dict):
        for k, v in calibration.items():
            if (
                k in ("scroll_click_x", "scroll_click_y")
                and _is_plain_int(v)
                and v == 0
                and _is_plain_int(merged.get(k, 0))
                and merged.get(k, 0) != 0
            ):
                continue
            merged[k] = v

    return merged


def load_effective_ahk_config(
    settings: dict[str, Any],
    repo_root: Path,
    *,
    calibration_path: Path | None = None,
    profiles_dir: Path | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Load profile + settings.ahk + calibration into an effective config dict.

    Returns (effective_config, warnings). Raises ProfileError only if an explicit
    profile is configured and fails to load or validate.
    """
    warnings: list[str] = []
    resolved_profiles_dir = profiles_dir if profiles_dir is not None else get_profiles_dir(repo_root)

    profile_data: dict[str, Any] | None = None
    if "profile" in settings and settings.get("profile") is not None:
        raw_profile = settings.get("profile")
        if isinstance(raw_profile, str) and not raw_profile.strip():
            warnings.append("config/settings.json 'profile' is empty; using built-in defaults.")
        else:
            profile_data = load_profile(raw_profile, resolved_profiles_dir)

    raw_ahk = settings.get("ahk")
    ahk_overrides = raw_ahk if isinstance(raw_ahk, dict) else {}

    cal_data: dict[str, Any] | None = None
    if calibration_path is not None and calibration_path.exists():
        try:
            loaded_cal = safe_read_json(calibration_path, default=None)
            if isinstance(loaded_cal, dict):
                cal_data = loaded_cal
            else:
                warnings.append(f"Calibration file is not a JSON object: {calibration_path}")
        except (ValueError, OSError) as exc:
            warnings.append(f"Could not read calibration file '{calibration_path}': {exc}")

    merged = merge_ahk_config(
        profile_data=profile_data,
        ahk_overrides=ahk_overrides,
        calibration=cal_data,
    )
    return merged, warnings
