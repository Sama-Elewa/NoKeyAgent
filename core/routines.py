from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.permissions import VALID_PRESETS
from core.profiles import ProfileError, normalize_profile_name
from core.sanitizer import atomic_write_json, safe_read_text
from core.skills import PRESET_RANK, SkillError, validate_skill_name

ROUTINES_SUBDIR = "routines"
VALID_ROUTINE_WORKFLOWS = ("ask", "plan", "do")
MAX_ROUTINE_DESCRIPTION_CHARS = 300
MAX_TASK_TEMPLATE_CHARS = 20000

REQUIRED_ROUTINE_FIELDS = frozenset(
    {
        "name",
        "workspace",
        "workflow",
        "preset",
        "skill",
        "task_template",
    }
)
OPTIONAL_ROUTINE_FIELDS = frozenset({"description", "use_memory", "model"})
ALL_ROUTINE_FIELDS = REQUIRED_ROUTINE_FIELDS | OPTIONAL_ROUTINE_FIELDS

_ROUTINE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


class RoutineError(ValueError):
    """Raised when a saved routine name, path, or JSON payload is invalid."""


@dataclass(frozen=True)
class Routine:
    """Reusable manual task recipe stored under state/routines/<name>.json."""

    name: str
    workspace: str
    workflow: str
    preset: str
    skill: str | None
    task_template: str
    description: str = ""
    use_memory: bool = False
    model: str = ""
    path: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "workspace": self.workspace,
            "workflow": self.workflow,
            "preset": self.preset,
            "skill": self.skill,
            "task_template": self.task_template,
            "description": self.description,
            "use_memory": self.use_memory,
            "model": self.model,
        }


def validate_routine_name(raw: Any) -> str:
    """Validate a routine name and reject path traversal or unsafe names."""
    if not isinstance(raw, str):
        raise RoutineError("Routine name must be a string.")
    if not raw or "\x00" in raw:
        raise RoutineError(f"Invalid routine name {raw!r}.")
    if "/" in raw or "\\" in raw or ".." in raw:
        raise RoutineError(
            f"Invalid routine name {raw!r}: path separators and traversal are not allowed."
        )
    if not _ROUTINE_NAME_RE.match(raw):
        raise RoutineError(
            f"Invalid routine name {raw!r}. Expected 1-64 chars matching [a-z0-9][a-z0-9_-]*."
        )
    if raw.upper() in _WINDOWS_RESERVED_NAMES:
        raise RoutineError(f"Invalid routine name {raw!r}: reserved Windows device name.")
    return raw


def get_routines_dir(state_dir: Path | str) -> Path:
    """Return <state_dir>/routines."""
    return Path(state_dir).resolve(strict=False) / ROUTINES_SUBDIR


def get_routine_path(state_dir: Path | str, name: str) -> Path:
    """Resolve <state_dir>/routines/<name>.json safely inside routines_dir."""
    safe_name = validate_routine_name(name)
    rdir = get_routines_dir(state_dir)
    candidate = (rdir / f"{safe_name}.json").resolve(strict=False)
    norm_dir = os.path.normcase(str(rdir))
    norm_cand = os.path.normcase(str(candidate))
    try:
        common = os.path.commonpath([norm_dir, norm_cand])
    except ValueError as exc:
        raise RoutineError(f"Routine path escapes routines directory: {safe_name!r}.") from exc
    if common != norm_dir or norm_cand == norm_dir:
        raise RoutineError(f"Routine path escapes routines directory: {safe_name!r}.")
    return candidate


def validate_routine_data(
    raw: Any,
    *,
    expected_name: str | None = None,
) -> dict[str, Any]:
    """Strictly validate a parsed routine JSON object."""
    if not isinstance(raw, dict):
        raise RoutineError("Routine file must contain a JSON object.")

    keys = set(raw.keys())
    missing = sorted(REQUIRED_ROUTINE_FIELDS - keys)
    extra = sorted(keys - ALL_ROUTINE_FIELDS)
    if missing:
        raise RoutineError(f"Routine missing required field(s): {', '.join(missing)}.")
    if extra:
        raise RoutineError(f"Routine contains unknown field(s): {', '.join(extra)}.")

    name = validate_routine_name(raw["name"])
    if expected_name is not None and name != expected_name:
        raise RoutineError(
            f"Routine 'name' ({name!r}) must match filename stem ({expected_name!r})."
        )

    workspace_raw = raw["workspace"]
    if not isinstance(workspace_raw, str):
        raise RoutineError("Routine field 'workspace' must be a string.")
    if "\x00" in workspace_raw:
        raise RoutineError("Routine field 'workspace' contains a null byte.")
    workspace = workspace_raw.strip()

    workflow = raw["workflow"]
    if not isinstance(workflow, str) or workflow not in VALID_ROUTINE_WORKFLOWS:
        raise RoutineError(
            f"Invalid routine 'workflow' {workflow!r}. "
            f"Expected one of: {', '.join(VALID_ROUTINE_WORKFLOWS)}."
        )

    preset = raw["preset"]
    if not isinstance(preset, str) or preset not in VALID_PRESETS:
        raise RoutineError(
            f"Invalid routine 'preset' {preset!r}. "
            f"Expected one of: {', '.join(VALID_PRESETS)}."
        )

    skill_raw = raw["skill"]
    if skill_raw is None:
        skill: str | None = None
    elif isinstance(skill_raw, str):
        cleaned_skill = skill_raw.strip()
        if not cleaned_skill:
            skill = None
        else:
            try:
                skill = validate_skill_name(cleaned_skill)
            except SkillError as exc:
                raise RoutineError(f"Invalid routine 'skill': {exc}") from exc
    else:
        raise RoutineError("Routine field 'skill' must be a string or null.")

    task_raw = raw["task_template"]
    if not isinstance(task_raw, str) or not task_raw.strip():
        raise RoutineError("Routine field 'task_template' must be a non-empty string.")
    task_template = task_raw.strip()
    if len(task_template) > MAX_TASK_TEMPLATE_CHARS:
        raise RoutineError(
            f"Routine field 'task_template' exceeds {MAX_TASK_TEMPLATE_CHARS} characters "
            f"({len(task_template)})."
        )

    desc_raw = raw.get("description", "")
    if not isinstance(desc_raw, str):
        raise RoutineError("Routine field 'description' must be a string.")
    description = desc_raw.strip()
    if len(description) > MAX_ROUTINE_DESCRIPTION_CHARS:
        raise RoutineError(
            f"Routine field 'description' exceeds {MAX_ROUTINE_DESCRIPTION_CHARS} characters "
            f"({len(description)})."
        )

    use_memory = raw.get("use_memory", False)
    if not isinstance(use_memory, bool):
        raise RoutineError("Routine field 'use_memory' must be a boolean.")

    model_raw = raw.get("model", "")
    if model_raw is None:
        model = ""
    elif isinstance(model_raw, str):
        cleaned_model = model_raw.strip()
        if not cleaned_model:
            model = ""
        else:
            try:
                model = normalize_profile_name(cleaned_model)
            except ProfileError as exc:
                raise RoutineError(f"Invalid routine 'model': {exc}") from exc
    else:
        raise RoutineError("Routine field 'model' must be a string or null.")

    return {
        "name": name,
        "workspace": workspace,
        "workflow": workflow,
        "preset": preset,
        "skill": skill,
        "task_template": task_template,
        "description": description,
        "use_memory": use_memory,
        "model": model,
    }


def save_routine(state_dir: Path | str, routine: Routine | dict[str, Any]) -> Path:
    """Validate and atomically save a routine to state/routines/<name>.json."""
    raw = routine.to_dict() if isinstance(routine, Routine) else dict(routine)
    validated = validate_routine_data(raw)
    path = get_routine_path(state_dir, validated["name"])
    atomic_write_json(path, validated)
    return path


def load_routine(state_dir: Path | str, name: str) -> Routine:
    """Load and strictly validate a routine from state/routines/<name>.json."""
    safe_name = validate_routine_name(name)
    path = get_routine_path(state_dir, safe_name)
    if not path.is_file():
        raise RoutineError(f"Routine '{safe_name}' not found at {path}.")
    try:
        text = safe_read_text(path)
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RoutineError(f"Routine '{safe_name}' has invalid JSON: {exc}") from exc
    except OSError as exc:
        raise RoutineError(f"Could not read routine '{safe_name}': {exc}") from exc

    validated = validate_routine_data(raw, expected_name=safe_name)
    return Routine(
        name=validated["name"],
        workspace=validated["workspace"],
        workflow=validated["workflow"],
        preset=validated["preset"],
        skill=validated["skill"],
        task_template=validated["task_template"],
        description=validated["description"],
        use_memory=validated["use_memory"],
        model=validated["model"],
        path=path,
    )


def list_routines(state_dir: Path | str) -> list[Routine]:
    """Load and return all saved routines under state/routines/*.json sorted by name."""
    rdir = get_routines_dir(state_dir)
    if not rdir.exists():
        return []
    if not rdir.is_dir():
        raise RoutineError(f"Routines path is not a directory: {rdir}")

    routines: list[Routine] = []
    for entry in sorted(rdir.glob("*.json"), key=lambda p: p.name.lower()):
        if entry.name.startswith(".") or not entry.is_file():
            continue
        routines.append(load_routine(state_dir, entry.stem))
    routines.sort(key=lambda r: r.name)
    return routines


def delete_routine(state_dir: Path | str, name: str) -> bool:
    """Delete state/routines/<name>.json if present."""
    path = get_routine_path(state_dir, name)
    if not path.exists():
        return False
    path.unlink()
    return True


def resolve_routine_preset(
    routine_preset: str,
    *,
    mode_override: str | None = None,
) -> tuple[str, str]:
    """Enforce the routine's permission preset without silently widening permissions."""
    if routine_preset not in PRESET_RANK:
        raise RoutineError(f"Invalid routine preset {routine_preset!r}.")
    if mode_override is None:
        return routine_preset, ""
    if mode_override not in PRESET_RANK:
        raise RoutineError(f"Invalid permission preset {mode_override!r}.")

    r_rank = PRESET_RANK[routine_preset]
    o_rank = PRESET_RANK[mode_override]
    if o_rank == r_rank:
        return routine_preset, ""
    if o_rank < r_rank:
        return (
            mode_override,
            f"Applied more restrictive --mode '{mode_override}' "
            f"(routine preset is '{routine_preset}').",
        )
    return (
        routine_preset,
        f"WARNING: Keeping routine preset '{routine_preset}' instead of more permissive "
        f"'--mode {mode_override}' (routines never silently widen permissions).",
    )


def format_routines_table(routines: list[Routine]) -> str:
    """Format saved routines as a compact CLI table."""
    if not routines:
        return "No saved routines found."
    name_w = max(len("NAME"), *(len(r.name) for r in routines))
    wf_w = max(len("WORKFLOW"), *(len(r.workflow) for r in routines))
    preset_w = max(len("PRESET"), *(len(r.preset) for r in routines))
    skill_w = max(len("SKILL"), *(len(r.skill or "-") for r in routines))
    lines = [
        f"{'NAME':<{name_w}}  {'WORKFLOW':<{wf_w}}  {'PRESET':<{preset_w}}  {'SKILL':<{skill_w}}  WORKSPACE",
    ]
    for r in routines:
        ws_label = r.workspace or "(default)"
        skill_label = r.skill or "-"
        lines.append(
            f"{r.name:<{name_w}}  {r.workflow:<{wf_w}}  {r.preset:<{preset_w}}  "
            f"{skill_label:<{skill_w}}  {ws_label}"
        )
    return "\n".join(lines)


def format_routine_summary(
    routine: Routine,
    *,
    effective_preset: str,
    effective_workflow: str,
    note: str = "",
) -> str:
    """Format a pre-run disclosure summary for a manually launched routine."""
    lines = [
        f"Routine: {routine.name}",
        f"  Workspace:   {routine.workspace or '(default)'}",
        f"  Workflow:    {effective_workflow} (routine: {routine.workflow})",
        f"  Permissions: {effective_preset} (routine: {routine.preset})",
        f"  Skill:       {routine.skill or '(none)'}",
        f"  Memory:      {'enabled' if routine.use_memory else 'disabled'}",
        f"  Model:       {routine.model or '(active default)'}",
    ]
    if routine.description:
        lines.append(f"  Description: {routine.description}")
    if note:
        lines.append(f"  Note:        {note}")
    return "\n".join(lines)
