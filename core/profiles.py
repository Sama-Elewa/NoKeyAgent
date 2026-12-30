from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any

from core.sanitizer import atomic_write_json, safe_read_json

PROFILE_METADATA_KEYS = frozenset(
    {
        "name",
        "description",
        "browser",
        "site",
        "notes",
        "display_name",
        "model_id",
        "is_builtin",
        "has_user_override",
        "alias_of",
        "source_path",
    }
)

UNTRUSTED_MODEL_META_KEYS = frozenset(
    {"is_builtin", "has_user_override", "alias_of", "source_path"}
)

REQUIRED_PROFILE_KEYS: tuple[str, ...] = (
    "chat_window_title_hint",
    "stop_detect_mode",
    "copy_mode",
    "copy_focus_key",
    "copy_focus_steps",
    "send_method",
)

VALID_STOP_DETECT_MODES = frozenset({"match_idle", "not_active", "fixed_delay"})
VALID_COPY_MODES = frozenset({"keyboard", "click"})
VALID_SEND_METHODS = frozenset({"enter", "ctrl_enter"})

VALID_COPY_STEP_TYPES = frozenset({"click_point", "wait", "key_repeat", "hotkey"})
VALID_MODIFIERS: tuple[str, ...] = ("ctrl", "shift", "alt")
_MODIFIER_TO_AHK: dict[str, str] = {"ctrl": "^", "shift": "+", "alt": "!"}
_MODIFIER_TO_LABEL: dict[str, str] = {"ctrl": "Ctrl", "shift": "Shift", "alt": "Alt"}

VALID_KEY_REPEAT_KEYS: tuple[str, ...] = ("Tab", "Up", "Down", "Left", "Right")
_KEY_REPEAT_MAP: dict[str, str] = {k.lower(): k for k in VALID_KEY_REPEAT_KEYS}

VALID_HOTKEY_SPECIAL_KEYS: tuple[str, ...] = ("Enter", "Space", "Escape", "Tab")
_HOTKEY_SPECIAL_MAP: dict[str, str] = {k.lower(): k for k in VALID_HOTKEY_SPECIAL_KEYS}

MAX_WAIT_MS = 30000
MAX_KEY_REPEAT_COUNT = 50
MAX_STEP_DELAY_MS = 2000

LEGACY_CAL_FILENAME = "ahk_calibration.json"
RUNTIME_CONFIG_FILENAME = "ahk_runtime.json"
MODELS_SUBDIR = "models"
CALIBRATIONS_SUBDIR = "calibrations"
DEFAULT_MODEL_ID = "gemini"
LEGACY_ALIAS_MAP: dict[str, str] = {"gemini_firefox": "gemini"}

_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_STEP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_SINGLE_LOWER_ALPHA_RE = re.compile(r"^[a-z]$")
_SINGLE_UPPER_ALPHA_RE = re.compile(r"^[A-Z]$")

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
    "fixed_delay_ms": 5000,
    "calibration_tip_ms": 20,
    "post_stop_delay_ms": 250,
    "copy_btn_x": 0,
    "copy_btn_y": 0,
    "copy_mode": "keyboard",
    "copy_focus_key": "Tab",
    "copy_focus_steps": 3,
    "copy_focus_step_delay_ms": 120,
    "copy_activate_key": "Enter",
    "copy_activate_delay_ms": 120,
    "copy_retries": 3,
    "clip_wait_sec": 3.0,
    "send_method": "enter",
    "focus_input_before_copy": True,
    "paste_settle_ms": 150,
    "click_settle_ms": 120,
    "needs_attention_failures": 2,
    "quit_ahk_on_finish": True,
}


class ProfileError(ValueError):
    """Raised when a browser/model profile name, path, or JSON schema is invalid."""


def _is_plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def normalize_profile_name(raw: Any) -> str:
    """Validate and normalize a profile/model id (accepting optional trailing .json)."""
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


def get_user_models_dir(state_dir: Path) -> Path:
    return Path(state_dir) / MODELS_SUBDIR


def get_calibrations_dir(state_dir: Path) -> Path:
    return Path(state_dir) / CALIBRATIONS_SUBDIR


def get_runtime_config_path(state_dir: Path) -> Path:
    return Path(state_dir) / RUNTIME_CONFIG_FILENAME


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


def default_new_model_template(
    model_id: str = "",
    display_name: str = "New Model",
    chat_window_title_hint: str = "",
) -> dict[str, Any]:
    """Return a fresh model template defaulting to the universal 3-step click flow."""
    return {
        "model_id": model_id,
        "name": model_id or "new_model",
        "display_name": display_name,
        "description": "Custom model template using scroll-to-bottom and copy button clicks.",
        "site": "",
        "chat_window_title_hint": chat_window_title_hint,
        "stop_detect_mode": "match_idle",
        "send_method": "enter",
        "focus_input_before_copy": True,
        "copy_mode": "click",
        "copy_steps": [
            {"type": "click_point", "id": "scroll_bottom", "label": "Scroll to bottom button"},
            {"type": "wait", "duration_ms": 2000},
            {"type": "click_point", "id": "copy_button", "label": "Copy button"},
        ],
    }


def _validate_modifiers(raw: Any, *, prefix: str) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    if not isinstance(raw, list):
        return [], [f"{prefix}.modifiers must be a list of modifiers ({', '.join(VALID_MODIFIERS)})."]
    seen: set[str] = set()
    normalized: list[str] = []
    for mod in raw:
        if not isinstance(mod, str):
            errors.append(f"{prefix}.modifiers entries must be strings, got {mod!r}.")
            continue
        clean = mod.strip().lower()
        if clean not in _MODIFIER_TO_AHK:
            errors.append(
                f"{prefix}.modifiers contains unsupported modifier {mod!r}; "
                f"expected subset of {list(VALID_MODIFIERS)}."
            )
            continue
        if clean in seen:
            errors.append(f"{prefix}.modifiers contains duplicate modifier {clean!r}.")
            continue
        seen.add(clean)
        normalized.append(clean)
    ordered = [m for m in VALID_MODIFIERS if m in seen]
    return ordered, errors


def _validate_single_copy_step(
    step: Any,
    *,
    index: int,
    seen_click_ids: set[str],
) -> tuple[dict[str, Any] | None, list[str]]:
    prefix = f"copy_steps[{index}]"
    if not isinstance(step, dict):
        return None, [f"{prefix} must be a JSON object."]

    step_type = step.get("type")
    if not isinstance(step_type, str) or step_type not in VALID_COPY_STEP_TYPES:
        return None, [
            f"{prefix}.type must be one of {sorted(VALID_COPY_STEP_TYPES)}, got {step_type!r}."
        ]

    errors: list[str] = []
    if step_type == "click_point":
        extra = sorted(set(step.keys()) - {"type", "id", "label"})
        if extra:
            errors.append(f"{prefix} contains unknown field(s): {', '.join(extra)}.")
        raw_id = step.get("id")
        raw_label = step.get("label")
        clean_id = ""
        if not isinstance(raw_id, str) or not _STEP_ID_RE.match(raw_id):
            errors.append(
                f"{prefix}.id must match ^[a-z0-9][a-z0-9_-]*$, got {raw_id!r}."
            )
        elif raw_id in seen_click_ids:
            errors.append(f"{prefix}.id duplicates earlier click_point id {raw_id!r}.")
        else:
            seen_click_ids.add(raw_id)
            clean_id = raw_id
        clean_label = ""
        if not isinstance(raw_label, str) or not raw_label.strip():
            errors.append(f"{prefix}.label must be a non-empty string.")
        else:
            clean_label = raw_label.strip()
        if errors:
            return None, errors
        return {"type": "click_point", "id": clean_id, "label": clean_label}, []

    if step_type == "wait":
        extra = sorted(set(step.keys()) - {"type", "duration_ms"})
        if extra:
            errors.append(f"{prefix} contains unknown field(s): {', '.join(extra)}.")
        dur = step.get("duration_ms")
        if not _is_plain_int(dur) or dur < 0 or dur > MAX_WAIT_MS:
            errors.append(
                f"{prefix}.duration_ms must be an integer between 0 and {MAX_WAIT_MS}, got {dur!r}."
            )
            return None, errors
        return {"type": "wait", "duration_ms": dur}, []

    if step_type == "key_repeat":
        extra = sorted(
            set(step.keys()) - {"type", "modifiers", "key", "count", "step_delay_ms"}
        )
        if extra:
            errors.append(f"{prefix} contains unknown field(s): {', '.join(extra)}.")
        mods, mod_errs = _validate_modifiers(step.get("modifiers", []), prefix=prefix)
        errors.extend(mod_errs)
        raw_key = step.get("key")
        canon_key = ""
        if not isinstance(raw_key, str) or raw_key.strip().lower() not in _KEY_REPEAT_MAP:
            errors.append(
                f"{prefix}.key must be one of {list(VALID_KEY_REPEAT_KEYS)}, got {raw_key!r}."
            )
        else:
            canon_key = _KEY_REPEAT_MAP[raw_key.strip().lower()]
        count = step.get("count")
        if not _is_plain_int(count) or count < 1 or count > MAX_KEY_REPEAT_COUNT:
            errors.append(
                f"{prefix}.count must be an integer between 1 and {MAX_KEY_REPEAT_COUNT}, got {count!r}."
            )
        step_delay = step.get("step_delay_ms")
        if (
            not _is_plain_int(step_delay)
            or step_delay < 0
            or step_delay > MAX_STEP_DELAY_MS
        ):
            errors.append(
                f"{prefix}.step_delay_ms must be an integer between 0 and {MAX_STEP_DELAY_MS}, got {step_delay!r}."
            )
        if errors:
            return None, errors
        return {
            "type": "key_repeat",
            "modifiers": mods,
            "key": canon_key,
            "count": count,
            "step_delay_ms": step_delay,
        }, []

    # step_type == "hotkey"
    extra = sorted(set(step.keys()) - {"type", "modifiers", "key"})
    if extra:
        errors.append(f"{prefix} contains unknown field(s): {', '.join(extra)}.")
    mods, mod_errs = _validate_modifiers(step.get("modifiers", []), prefix=prefix)
    errors.extend(mod_errs)
    raw_key = step.get("key")
    canon_key = ""
    if not isinstance(raw_key, str) or not raw_key:
        errors.append(f"{prefix}.key must be a lowercase letter a-z or one of {list(VALID_HOTKEY_SPECIAL_KEYS)}.")
    elif _SINGLE_UPPER_ALPHA_RE.match(raw_key):
        errors.append(
            f"{prefix}.key {raw_key!r} is uppercase; use lowercase {raw_key.lower()!r} "
            "with explicit 'shift' modifier so AHK Send never adds an implicit Shift."
        )
    elif _SINGLE_LOWER_ALPHA_RE.match(raw_key):
        canon_key = raw_key
    elif raw_key.strip().lower() in _HOTKEY_SPECIAL_MAP:
        canon_key = _HOTKEY_SPECIAL_MAP[raw_key.strip().lower()]
    else:
        errors.append(
            f"{prefix}.key must be a single lowercase letter a-z or one of "
            f"{list(VALID_HOTKEY_SPECIAL_KEYS)}, got {raw_key!r}."
        )
    if errors:
        return None, errors
    return {"type": "hotkey", "modifiers": mods, "key": canon_key}, []


def validate_copy_steps(steps: Any) -> list[str]:
    """Validate a copy_steps list and return all schema error messages."""
    if not isinstance(steps, list):
        return ["'copy_steps' must be a non-empty list of step objects."]
    if not steps:
        return ["'copy_steps' cannot be empty."]
    errors: list[str] = []
    seen_click_ids: set[str] = set()
    for idx, step in enumerate(steps):
        _, step_errors = _validate_single_copy_step(
            step, index=idx, seen_click_ids=seen_click_ids
        )
        errors.extend(step_errors)
    return errors


def normalize_copy_steps(steps: Any) -> list[dict[str, Any]]:
    """Validate and return normalized deep copies of copy_steps."""
    if not isinstance(steps, list) or not steps:
        raise ProfileError("'copy_steps' must be a non-empty list of step objects.")
    normalized: list[dict[str, Any]] = []
    errors: list[str] = []
    seen_click_ids: set[str] = set()
    for idx, step in enumerate(steps):
        clean, step_errors = _validate_single_copy_step(
            step, index=idx, seen_click_ids=seen_click_ids
        )
        if step_errors:
            errors.extend(step_errors)
        elif clean is not None:
            normalized.append(clean)
    if errors:
        raise ProfileError("Invalid copy_steps: " + "; ".join(errors))
    return normalized


def synthesize_legacy_copy_steps(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Synthesize equivalent copy_steps in memory for legacy profiles without copy_steps."""
    copy_mode = str(cfg.get("copy_mode", "keyboard") or "keyboard").strip().lower()
    if copy_mode == "click":
        return [
            {
                "type": "click_point",
                "id": "copy_button",
                "label": "Copy button",
            }
        ]
    raw_focus = str(cfg.get("copy_focus_key", "Tab") or "Tab").strip().strip("{}")
    focus_key = _KEY_REPEAT_MAP.get(raw_focus.lower(), "Tab")
    raw_steps = cfg.get("copy_focus_steps", 3)
    steps_count = int(raw_steps) if _is_plain_int(raw_steps) else 3
    steps_count = max(1, min(MAX_KEY_REPEAT_COUNT, steps_count))
    raw_delay = cfg.get("copy_focus_step_delay_ms", 120)
    step_delay = int(raw_delay) if _is_plain_int(raw_delay) else 120
    step_delay = max(0, min(MAX_STEP_DELAY_MS, step_delay))
    raw_act = str(cfg.get("copy_activate_key", "Enter") or "Enter").strip().strip("{}")
    if _SINGLE_LOWER_ALPHA_RE.match(raw_act):
        act_key = raw_act
    else:
        act_key = _HOTKEY_SPECIAL_MAP.get(raw_act.lower(), "Enter")
    return [
        {
            "type": "key_repeat",
            "modifiers": ["shift"],
            "key": focus_key,
            "count": steps_count,
            "step_delay_ms": step_delay,
        },
        {
            "type": "hotkey",
            "modifiers": [],
            "key": act_key,
        },
    ]


def extract_click_points(copy_steps: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    """Return ordered click_point steps as [{'id': ..., 'label': ...}]."""
    out: list[dict[str, str]] = []
    if not isinstance(copy_steps, list):
        return out
    for step in copy_steps:
        if isinstance(step, dict) and step.get("type") == "click_point":
            sid = str(step.get("id", "")).strip()
            lbl = str(step.get("label", sid)).strip() or sid
            if sid:
                out.append({"id": sid, "label": lbl})
    return out


def format_ahk_send_string(step: dict[str, Any]) -> str:
    """Compile a validated key_repeat or hotkey step into an AHK v2 Send string."""
    step_type = step.get("type")
    if step_type not in ("key_repeat", "hotkey"):
        raise ProfileError(f"Step type {step_type!r} does not compile to a Send string.")
    seen: set[str] = set()
    mods = step.get("modifiers", [])
    _, mod_errs = _validate_modifiers(mods, prefix=str(step_type))
    if mod_errs:
        raise ProfileError("; ".join(mod_errs))
    for m in mods:
        seen.add(m.strip().lower())
    prefix = "".join(_MODIFIER_TO_AHK[m] for m in VALID_MODIFIERS if m in seen)
    key = step.get("key", "")
    if step_type == "key_repeat":
        if not isinstance(key, str) or key.strip().lower() not in _KEY_REPEAT_MAP:
            raise ProfileError(f"Invalid key_repeat key: {key!r}.")
        return f"{prefix}{{{_KEY_REPEAT_MAP[key.strip().lower()]}}}"
    if isinstance(key, str) and _SINGLE_UPPER_ALPHA_RE.match(key):
        raise ProfileError(
            f"Uppercase hotkey key {key!r} is rejected; use lowercase {key.lower()!r} with 'shift'."
        )
    if isinstance(key, str) and _SINGLE_LOWER_ALPHA_RE.match(key):
        return f"{prefix}{key}"
    if isinstance(key, str) and key.strip().lower() in _HOTKEY_SPECIAL_MAP:
        return f"{prefix}{{{_HOTKEY_SPECIAL_MAP[key.strip().lower()]}}}"
    raise ProfileError(f"Invalid hotkey key: {key!r}.")


def format_copy_steps_summary(copy_steps: list[dict[str, Any]] | None) -> str:
    """Format a copy_steps pipeline as a concise human-readable sequence."""
    if not isinstance(copy_steps, list) or not copy_steps:
        return "(none)"
    parts: list[str] = []
    for step in copy_steps:
        if not isinstance(step, dict):
            continue
        stype = step.get("type")
        if stype == "click_point":
            lbl = str(step.get("label") or step.get("id") or "point")
            parts.append(f"Click '{lbl}'")
        elif stype == "wait":
            parts.append(f"Wait {step.get('duration_ms', 0)}ms")
        elif stype in ("key_repeat", "hotkey"):
            mods = [
                _MODIFIER_TO_LABEL[m]
                for m in VALID_MODIFIERS
                if m in {str(x).strip().lower() for x in (step.get("modifiers") or [])}
            ]
            raw_key = str(step.get("key", ""))
            disp_key = raw_key.upper() if _SINGLE_LOWER_ALPHA_RE.match(raw_key) else raw_key
            combo = "+".join([*mods, disp_key])
            if stype == "key_repeat":
                parts.append(f"{combo} x{step.get('count', 1)}")
            else:
                parts.append(combo)
    return " -> ".join(parts) if parts else "(none)"


def validate_profile_data(data: Any, *, source_name: str = "profile") -> list[str]:
    """Return a list of schema validation errors for a decoded profile/model dict."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return [f"{source_name} must be a JSON object."]

    has_copy_steps = "copy_steps" in data
    if has_copy_steps:
        for req_key in ("chat_window_title_hint", "stop_detect_mode", "send_method"):
            if req_key not in data:
                errors.append(f"Missing required key '{req_key}'.")
        errors.extend(validate_copy_steps(data["copy_steps"]))
    else:
        for key in REQUIRED_PROFILE_KEYS:
            if key not in data:
                errors.append(f"Missing required key '{key}'.")

    if "chat_window_title_hint" in data:
        val = data["chat_window_title_hint"]
        if not isinstance(val, str) or not val.strip():
            errors.append("'chat_window_title_hint' must be a non-empty string.")

    if "copy_focus_key" in data:
        val = data["copy_focus_key"]
        if not isinstance(val, str) or not val.strip():
            errors.append("'copy_focus_key' must be a non-empty string.")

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

    if "copy_focus_steps" in data:
        val = data["copy_focus_steps"]
        if not _is_plain_int(val) or val < 1:
            errors.append(f"'copy_focus_steps' must be an integer >= 1, got {val!r}.")

    if "focus_input_before_copy" in data and not isinstance(data["focus_input_before_copy"], bool):
        errors.append(
            f"'focus_input_before_copy' must be a boolean, got {data['focus_input_before_copy']!r}."
        )

    if "display_name" in data and not isinstance(data["display_name"], str):
        errors.append(f"'display_name' must be a string, got {data['display_name']!r}.")

    if "model_id" in data:
        val = data["model_id"]
        if not isinstance(val, str):
            errors.append(f"'model_id' must be a string, got {val!r}.")
        elif val.strip():
            try:
                normalize_profile_name(val)
            except ProfileError as exc:
                errors.append(str(exc))

    return errors


def _finalize_loaded_model(
    raw_data: dict[str, Any],
    *,
    model_id: str,
    is_builtin: bool,
    has_user_override: bool,
    source_path: Path,
) -> dict[str, Any]:
    data = copy.deepcopy(raw_data)
    for meta_key in UNTRUSTED_MODEL_META_KEYS:
        data.pop(meta_key, None)
    if "copy_steps" in data:
        data["copy_steps"] = normalize_copy_steps(data["copy_steps"])
    else:
        data["copy_steps"] = synthesize_legacy_copy_steps(data)
    data.setdefault("focus_input_before_copy", True)
    data["model_id"] = model_id
    if not str(data.get("display_name", "")).strip():
        data["display_name"] = str(data.get("name") or model_id)
    data["is_builtin"] = bool(is_builtin)
    data["has_user_override"] = bool(has_user_override)
    data["source_path"] = str(source_path)
    if is_builtin and not has_user_override and model_id in LEGACY_ALIAS_MAP:
        data["alias_of"] = LEGACY_ALIAS_MAP[model_id]
    return data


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
    return _finalize_loaded_model(
        data,
        model_id=normalize_profile_name(profile_name),
        is_builtin=True,
        has_user_override=False,
        source_path=path,
    )


def _resolve_dirs(
    repo_root: Path | None = None,
    *,
    state_dir: Path | None = None,
    profiles_dir: Path | None = None,
) -> tuple[Path | None, Path | None]:
    resolved_profiles = (
        Path(profiles_dir)
        if profiles_dir is not None
        else (get_profiles_dir(Path(repo_root)) if repo_root is not None else None)
    )
    resolved_state = (
        Path(state_dir)
        if state_dir is not None
        else ((Path(repo_root) / "state") if repo_root is not None else None)
    )
    return resolved_profiles, resolved_state


def list_models(
    repo_root: Path | None = None,
    *,
    state_dir: Path | None = None,
    profiles_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """List all available built-in and user-defined models with override metadata."""
    resolved_profiles, resolved_state = _resolve_dirs(
        repo_root, state_dir=state_dir, profiles_dir=profiles_dir
    )
    model_ids: set[str] = set()
    if resolved_profiles is not None and resolved_profiles.is_dir():
        model_ids.update(p.stem for p in resolved_profiles.glob("*.json") if p.is_file())
    if resolved_state is not None:
        user_dir = get_user_models_dir(resolved_state)
        if user_dir.is_dir():
            model_ids.update(p.stem for p in user_dir.glob("*.json") if p.is_file())

    models: list[dict[str, Any]] = []
    for mid in sorted(model_ids):
        models.append(
            load_model(
                mid,
                profiles_dir=resolved_profiles,
                state_dir=resolved_state,
            )
        )
    return models


def load_model(
    model_id: str,
    *,
    repo_root: Path | None = None,
    state_dir: Path | None = None,
    profiles_dir: Path | None = None,
) -> dict[str, Any]:
    """Load a model checking state/models/<id>.json before ahk/profiles/<id>.json."""
    clean_id = normalize_profile_name(model_id)
    resolved_profiles, resolved_state = _resolve_dirs(
        repo_root, state_dir=state_dir, profiles_dir=profiles_dir
    )
    builtin_path = (
        resolve_profile_path(clean_id, resolved_profiles)
        if resolved_profiles is not None
        else None
    )
    builtin_exists = bool(builtin_path is not None and builtin_path.is_file())

    user_path = (
        resolve_profile_path(clean_id, get_user_models_dir(resolved_state))
        if resolved_state is not None
        else None
    )
    user_exists = bool(user_path is not None and user_path.is_file())

    if user_exists and user_path is not None:
        target = user_path
        has_override = True
    elif builtin_exists and builtin_path is not None:
        target = builtin_path
        has_override = False
    else:
        available: list[str] = []
        if resolved_profiles is not None:
            available.extend(list_profiles(resolved_profiles))
        if resolved_state is not None:
            available.extend(list_profiles(get_user_models_dir(resolved_state)))
        uniq = sorted(set(available))
        hint = f" Available models: {', '.join(uniq)}." if uniq else ""
        raise ProfileError(f"Model template not found: '{clean_id}'.{hint}")

    try:
        data = safe_read_json(target, default=None)
    except (ValueError, OSError) as exc:
        raise ProfileError(f"Failed to parse model JSON '{target}': {exc}") from exc
    errors = validate_profile_data(data, source_name=target.name)
    if errors:
        raise ProfileError(f"Invalid model '{target.name}': " + "; ".join(errors))
    assert isinstance(data, dict)
    return _finalize_loaded_model(
        data,
        model_id=clean_id,
        is_builtin=builtin_exists,
        has_user_override=has_override,
        source_path=target,
    )


def save_user_model(
    model_id: str,
    data: dict[str, Any],
    *,
    state_dir: Path,
    profiles_dir: Path | None = None,
) -> Path:
    """Validate and save a user model or built-in override to state/models/<model_id>.json."""
    clean_id = normalize_profile_name(model_id)
    if not isinstance(data, dict):
        raise ProfileError("Model data must be a JSON object.")
    payload = copy.deepcopy(data)
    for meta_key in UNTRUSTED_MODEL_META_KEYS:
        payload.pop(meta_key, None)
    payload["model_id"] = clean_id
    errors = validate_profile_data(payload, source_name=f"{clean_id}.json")
    if errors:
        raise ProfileError(f"Invalid model '{clean_id}.json': " + "; ".join(errors))
    if "copy_steps" in payload:
        payload["copy_steps"] = normalize_copy_steps(payload["copy_steps"])
    else:
        payload["copy_steps"] = synthesize_legacy_copy_steps(payload)
    payload.setdefault("focus_input_before_copy", True)
    if not str(payload.get("display_name", "")).strip():
        payload["display_name"] = str(payload.get("name") or clean_id)

    user_dir = get_user_models_dir(Path(state_dir))
    user_path = resolve_profile_path(clean_id, user_dir)
    atomic_write_json(user_path, payload)
    return user_path


def delete_or_reset_model(
    model_id: str,
    *,
    state_dir: Path,
    profiles_dir: Path | None = None,
) -> dict[str, Any]:
    """Delete a custom model or reset a built-in override in state/models/<model_id>.json."""
    clean_id = normalize_profile_name(model_id)
    user_dir = get_user_models_dir(Path(state_dir))
    user_path = resolve_profile_path(clean_id, user_dir)
    builtin_exists = False
    if profiles_dir is not None:
        builtin_path = resolve_profile_path(clean_id, Path(profiles_dir))
        builtin_exists = builtin_path.is_file()

    if user_path.is_file():
        user_path.unlink()
        return {
            "model_id": clean_id,
            "action": "reset" if builtin_exists else "deleted",
            "removed": True,
            "is_builtin": builtin_exists,
        }
    if builtin_exists:
        return {
            "model_id": clean_id,
            "action": "noop",
            "removed": False,
            "is_builtin": True,
        }
    raise ProfileError(f"User model or override not found: '{clean_id}'.")


def resolve_calibration_path(
    state_dir: Path,
    model_id: str | None = None,
    *,
    for_write: bool = False,
) -> Path:
    """Resolve state/calibrations/<model_id>.json with legacy fallback for gemini/gemini_firefox."""
    clean_id = normalize_profile_name(model_id) if (isinstance(model_id, str) and model_id.strip()) else DEFAULT_MODEL_ID
    per_model = resolve_profile_path(clean_id, get_calibrations_dir(Path(state_dir)))
    if for_write:
        return per_model
    if per_model.exists():
        return per_model
    if clean_id in ("gemini", "gemini_firefox"):
        legacy = Path(state_dir) / LEGACY_CAL_FILENAME
        if legacy.exists():
            return legacy
    return per_model


def _is_nonzero_coord_pair(x: Any, y: Any) -> bool:
    return _is_plain_int(x) and _is_plain_int(y) and not (x == 0 and y == 0)


def calibration_completeness(
    model: dict[str, Any] | None,
    cal_data: dict[str, Any] | None,
) -> dict[str, Any]:
    """Check whether chat input, stop pixel, and all click_point steps are calibrated."""
    cal = cal_data if isinstance(cal_data, dict) else {}
    if isinstance(model, dict) and isinstance(model.get("copy_steps"), list):
        copy_steps = model["copy_steps"]
    elif isinstance(model, dict):
        copy_steps = synthesize_legacy_copy_steps(model)
    else:
        copy_steps = []
    click_points = extract_click_points(copy_steps)
    total_steps = 2 + len(click_points)
    missing_labels: list[str] = []
    missing_step_ids: list[str] = []

    if not _is_nonzero_coord_pair(cal.get("chat_input_x", 0), cal.get("chat_input_y", 0)):
        missing_labels.append("Chat input box")
        missing_step_ids.append("chat_input")
    if not _is_nonzero_coord_pair(cal.get("stop_btn_x", 0), cal.get("stop_btn_y", 0)):
        missing_labels.append("Stop/Send pixel")
        missing_step_ids.append("stop_btn")

    raw_step_coords = cal.get("step_coords")
    step_coords = raw_step_coords if isinstance(raw_step_coords, dict) else {}
    for cp in click_points:
        sid = cp["id"]
        lbl = cp["label"]
        pt = step_coords.get(sid)
        if not isinstance(pt, dict) or not _is_nonzero_coord_pair(pt.get("x", 0), pt.get("y", 0)):
            missing_labels.append(lbl)
            missing_step_ids.append(sid)

    return {
        "complete": len(missing_labels) == 0,
        "missing_labels": missing_labels,
        "missing_step_ids": missing_step_ids,
        "total_steps": total_steps,
        "completed_steps": total_steps - len(missing_labels),
    }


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
    """
    merged = copy.deepcopy(DEFAULT_AHK_CONFIG if defaults is None else defaults)
    profile_has_copy_steps = False

    if isinstance(profile_data, dict):
        profile_has_copy_steps = "copy_steps" in profile_data
        for k, v in extract_profile_selectors(profile_data).items():
            merged[k] = copy.deepcopy(v)

    if isinstance(ahk_overrides, dict):
        for k, v in ahk_overrides.items():
            merged[k] = copy.deepcopy(v)

    if isinstance(calibration, dict):
        for k, v in calibration.items():
            merged[k] = copy.deepcopy(v)

    if not profile_has_copy_steps and "copy_steps" not in merged:
        merged["copy_steps"] = synthesize_legacy_copy_steps(merged)
    elif "copy_steps" not in merged:
        merged["copy_steps"] = synthesize_legacy_copy_steps(merged)
    merged.setdefault("focus_input_before_copy", True)
    return merged


def load_effective_ahk_config(
    settings: dict[str, Any],
    repo_root: Path,
    *,
    state_dir: Path | None = None,
    model_id: str | None = None,
    calibration_path: Path | None = None,
    profiles_dir: Path | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Load model/profile + settings.ahk + calibration into an effective config dict.

    Returns (effective_config, warnings). Raises ProfileError only if an explicit
    profile/model is configured and fails to load or validate.
    """
    warnings: list[str] = []
    resolved_profiles_dir = (
        profiles_dir if profiles_dir is not None else get_profiles_dir(repo_root)
    )
    raw_profile: Any = model_id if model_id is not None else settings.get("profile")
    profile_data: dict[str, Any] | None = None
    active_model_id: str | None = None

    if raw_profile is not None:
        if isinstance(raw_profile, str) and not raw_profile.strip():
            warnings.append("config/settings.json 'profile' is empty; using built-in defaults.")
        else:
            active_model_id = normalize_profile_name(raw_profile)
            profile_data = load_model(
                active_model_id,
                profiles_dir=resolved_profiles_dir,
                state_dir=state_dir,
            )

    resolved_cal_path = calibration_path
    if resolved_cal_path is None and state_dir is not None:
        resolved_cal_path = resolve_calibration_path(state_dir, active_model_id)

    raw_ahk = settings.get("ahk")
    ahk_overrides = raw_ahk if isinstance(raw_ahk, dict) else {}

    cal_data: dict[str, Any] | None = None
    if resolved_cal_path is not None and resolved_cal_path.exists():
        try:
            loaded_cal = safe_read_json(resolved_cal_path, default=None)
            if isinstance(loaded_cal, dict):
                cal_data = loaded_cal
            else:
                warnings.append(f"Calibration file is not a JSON object: {resolved_cal_path}")
        except (ValueError, OSError) as exc:
            warnings.append(f"Could not read calibration file '{resolved_cal_path}': {exc}")

    merged = merge_ahk_config(
        profile_data=profile_data,
        ahk_overrides=ahk_overrides,
        calibration=cal_data,
    )
    if active_model_id is not None:
        merged["model_id"] = active_model_id
    if profile_data is not None:
        merged["display_name"] = str(profile_data.get("display_name") or active_model_id or "")
        merged["is_builtin"] = bool(profile_data.get("is_builtin", False))
        merged["has_user_override"] = bool(profile_data.get("has_user_override", False))
    return merged, warnings


def export_runtime_config(
    settings: dict[str, Any],
    repo_root: Path,
    *,
    state_dir: Path,
    model_id: str | None = None,
    profiles_dir: Path | None = None,
    gui_mode: bool = False,
    suppress_tooltips: bool = False,
) -> Path:
    """Export validated effective config to state/ahk_runtime.json for ahk/bridge.ahk."""
    resolved_state = Path(state_dir)
    raw_model = model_id if model_id is not None else settings.get("profile")
    clean_model = (
        normalize_profile_name(raw_model)
        if isinstance(raw_model, str) and raw_model.strip()
        else DEFAULT_MODEL_ID
    )
    cal_read_path = resolve_calibration_path(resolved_state, clean_model, for_write=False)
    cal_write_path = resolve_calibration_path(resolved_state, clean_model, for_write=True)
    effective, warnings = load_effective_ahk_config(
        settings,
        repo_root,
        state_dir=resolved_state,
        model_id=clean_model,
        calibration_path=cal_read_path,
        profiles_dir=profiles_dir,
    )
    runtime_payload: dict[str, Any] = {
        "schema_version": 1,
        "model_id": clean_model,
        "display_name": effective.get("display_name", clean_model),
        "focus_input_before_copy": bool(effective.get("focus_input_before_copy", True)),
        "copy_steps": effective.get("copy_steps", synthesize_legacy_copy_steps(effective)),
        "copy_steps_summary": format_copy_steps_summary(effective.get("copy_steps")),
        "calibration_read_path": str(cal_read_path),
        "calibration_write_path": str(cal_write_path),
        "legacy_calibration_fallback": str(resolved_state / LEGACY_CAL_FILENAME),
        "gui_mode": bool(gui_mode),
        "suppress_tooltips": bool(suppress_tooltips),
        "warnings": warnings,
        "ahk": {
            k: v
            for k, v in effective.items()
            if k
            not in {
                "model_id",
                "display_name",
                "is_builtin",
                "has_user_override",
                "copy_steps",
                "focus_input_before_copy",
            }
        },
    }
    out_path = get_runtime_config_path(resolved_state)
    atomic_write_json(out_path, runtime_payload)
    return out_path
