from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.permissions import VALID_PRESETS
from core.sanitizer import safe_read_text

VALID_SKILL_WORKFLOWS = ("ask", "plan", "do")
PRESET_RANK: dict[str, int] = {"read_only": 0, "guarded": 1, "auto": 2}
SKILL_MANIFEST_FILENAME = "skill.json"
SKILL_PROMPT_FILENAME = "prompt.md"
MAX_DESCRIPTION_CHARS = 300
MAX_PROMPT_CHARS = 2000
DEFAULT_SKILLS_DIR = Path(__file__).resolve().parent.parent / "skills"

REQUIRED_MANIFEST_FIELDS = frozenset(
    {
        "name",
        "description",
        "default_workflow",
        "recommended_preset",
        "declares_read",
        "declares_write",
        "needs_commands",
    }
)

_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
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


class SkillError(ValueError):
    """Raised when a skill name, folder, manifest, or prompt is invalid."""


@dataclass(frozen=True)
class Skill:
    """Declarative skill loaded from skills/<name>/{skill.json,prompt.md}."""

    name: str
    description: str
    default_workflow: str
    recommended_preset: str
    declares_read: tuple[str, ...]
    declares_write: tuple[str, ...]
    needs_commands: bool
    prompt: str
    directory: Path


def validate_skill_name(raw: Any) -> str:
    """Validate a skill identifier and reject path traversal or unsafe names."""
    if not isinstance(raw, str):
        raise SkillError("Skill name must be a string.")
    if not raw or "\x00" in raw:
        raise SkillError(f"Invalid skill name {raw!r}.")
    if "/" in raw or "\\" in raw or ".." in raw:
        raise SkillError(f"Invalid skill name {raw!r}: path separators and traversal are not allowed.")
    if not _SKILL_NAME_RE.match(raw):
        raise SkillError(
            f"Invalid skill name {raw!r}. Expected 1-64 chars matching [a-z0-9][a-z0-9_-]*."
        )
    if raw.upper() in _WINDOWS_RESERVED_NAMES:
        raise SkillError(f"Invalid skill name {raw!r}: reserved Windows device name.")
    return raw


def _validate_string_list(raw: Any, field_name: str) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise SkillError(f"Skill manifest field '{field_name}' must be a list of strings.")
    cleaned: list[str] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            raise SkillError(
                f"Skill manifest field '{field_name}[{idx}]' must be a non-empty string."
            )
        cleaned.append(item.strip())
    return tuple(cleaned)


def validate_skill_manifest(
    raw: Any,
    *,
    expected_name: str | None = None,
) -> dict[str, Any]:
    """Strictly validate a parsed skill.json object."""
    if not isinstance(raw, dict):
        raise SkillError("Skill manifest (skill.json) must be a JSON object.")

    keys = set(raw.keys())
    missing = sorted(REQUIRED_MANIFEST_FIELDS - keys)
    extra = sorted(keys - REQUIRED_MANIFEST_FIELDS)
    if missing:
        raise SkillError(f"Skill manifest missing required field(s): {', '.join(missing)}.")
    if extra:
        raise SkillError(f"Skill manifest contains unknown field(s): {', '.join(extra)}.")

    name = validate_skill_name(raw["name"])
    if expected_name is not None and name != expected_name:
        raise SkillError(
            f"Skill manifest 'name' ({name!r}) must match folder name ({expected_name!r})."
        )

    description_raw = raw["description"]
    if not isinstance(description_raw, str) or not description_raw.strip():
        raise SkillError("Skill manifest field 'description' must be a non-empty string.")
    description = description_raw.strip()
    if len(description) > MAX_DESCRIPTION_CHARS:
        raise SkillError(
            f"Skill manifest field 'description' exceeds {MAX_DESCRIPTION_CHARS} characters "
            f"({len(description)})."
        )

    default_workflow = raw["default_workflow"]
    if not isinstance(default_workflow, str) or default_workflow not in VALID_SKILL_WORKFLOWS:
        raise SkillError(
            f"Invalid 'default_workflow' {default_workflow!r}. "
            f"Expected one of: {', '.join(VALID_SKILL_WORKFLOWS)}."
        )

    recommended_preset = raw["recommended_preset"]
    if not isinstance(recommended_preset, str) or recommended_preset not in VALID_PRESETS:
        raise SkillError(
            f"Invalid 'recommended_preset' {recommended_preset!r}. "
            f"Expected one of: {', '.join(VALID_PRESETS)}."
        )

    declares_read = _validate_string_list(raw["declares_read"], "declares_read")
    declares_write = _validate_string_list(raw["declares_write"], "declares_write")

    needs_commands = raw["needs_commands"]
    if not isinstance(needs_commands, bool):
        raise SkillError("Skill manifest field 'needs_commands' must be a boolean.")

    return {
        "name": name,
        "description": description,
        "default_workflow": default_workflow,
        "recommended_preset": recommended_preset,
        "declares_read": declares_read,
        "declares_write": declares_write,
        "needs_commands": needs_commands,
    }


def _resolve_child_dir(root_resolved: Path, child_name: str) -> Path:
    candidate = (root_resolved / child_name).resolve(strict=False)
    norm_root = os.path.normcase(str(root_resolved))
    norm_cand = os.path.normcase(str(candidate))
    try:
        common = os.path.commonpath([norm_root, norm_cand])
    except ValueError as exc:
        raise SkillError(f"Skill path escapes skills directory: {child_name!r}.") from exc
    if common != norm_root or norm_cand == norm_root:
        raise SkillError(f"Skill path escapes skills directory: {child_name!r}.")
    return candidate


def _resolve_child_file(skill_dir_resolved: Path, filename: str) -> Path:
    candidate = (skill_dir_resolved / filename).resolve(strict=False)
    norm_dir = os.path.normcase(str(skill_dir_resolved))
    norm_cand = os.path.normcase(str(candidate))
    try:
        common = os.path.commonpath([norm_dir, norm_cand])
    except ValueError as exc:
        raise SkillError(f"Skill file escapes skill directory: {filename!r}.") from exc
    if common != norm_dir or norm_cand == norm_dir:
        raise SkillError(f"Skill file escapes skill directory: {filename!r}.")
    return candidate


def load_skill(name: str, skills_dir: Path | str = DEFAULT_SKILLS_DIR) -> Skill:
    """Load and strictly validate a declarative skill from skills/<name>/."""
    safe_name = validate_skill_name(name)
    root = Path(skills_dir).resolve(strict=False)
    if not root.exists():
        raise SkillError(f"Skills directory does not exist: {root}")
    if not root.is_dir():
        raise SkillError(f"Skills path is not a directory: {root}")

    skill_dir = _resolve_child_dir(root, safe_name)
    if not skill_dir.exists() or not skill_dir.is_dir():
        raise SkillError(f"Skill '{safe_name}' not found under {root}.")

    manifest_path = _resolve_child_file(skill_dir, SKILL_MANIFEST_FILENAME)
    if not manifest_path.is_file():
        raise SkillError(f"Skill '{safe_name}' is missing required file '{SKILL_MANIFEST_FILENAME}'.")

    prompt_path = _resolve_child_file(skill_dir, SKILL_PROMPT_FILENAME)
    if not prompt_path.is_file():
        raise SkillError(f"Skill '{safe_name}' is missing required file '{SKILL_PROMPT_FILENAME}'.")

    try:
        manifest_text = safe_read_text(manifest_path)
        raw_manifest = json.loads(manifest_text)
    except json.JSONDecodeError as exc:
        raise SkillError(f"Skill '{safe_name}' has invalid JSON in {SKILL_MANIFEST_FILENAME}: {exc}") from exc
    except OSError as exc:
        raise SkillError(f"Could not read {manifest_path}: {exc}") from exc

    validated = validate_skill_manifest(raw_manifest, expected_name=safe_name)

    try:
        prompt_text = safe_read_text(prompt_path).strip()
    except OSError as exc:
        raise SkillError(f"Could not read {prompt_path}: {exc}") from exc
    if not prompt_text:
        raise SkillError(f"Skill '{safe_name}' has an empty {SKILL_PROMPT_FILENAME}.")
    if len(prompt_text) > MAX_PROMPT_CHARS:
        raise SkillError(
            f"Skill '{safe_name}' {SKILL_PROMPT_FILENAME} exceeds {MAX_PROMPT_CHARS} characters "
            f"({len(prompt_text)}). Keep skill prompts concise for web UI pasting."
        )

    return Skill(
        name=validated["name"],
        description=validated["description"],
        default_workflow=validated["default_workflow"],
        recommended_preset=validated["recommended_preset"],
        declares_read=validated["declares_read"],
        declares_write=validated["declares_write"],
        needs_commands=validated["needs_commands"],
        prompt=prompt_text,
        directory=skill_dir,
    )


def list_skills(skills_dir: Path | str = DEFAULT_SKILLS_DIR) -> list[Skill]:
    """Load and return all skills under skills_dir sorted by name."""
    root = Path(skills_dir).resolve(strict=False)
    if not root.exists():
        return []
    if not root.is_dir():
        raise SkillError(f"Skills path is not a directory: {root}")

    skills: list[Skill] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if entry.name.startswith(".") or entry.name == "__pycache__":
            continue
        if not entry.is_dir():
            continue
        skills.append(load_skill(entry.name, skills_dir=root))
    skills.sort(key=lambda s: s.name)
    return skills


def resolve_skill_preset(
    base_preset: str,
    skill: Skill | None,
    *,
    explicit_mode: bool = False,
) -> tuple[str, str]:
    """Compute effective permission preset without silently upgrading restrictive presets."""
    if skill is None:
        return base_preset, ""
    if base_preset not in PRESET_RANK:
        raise SkillError(f"Invalid permission preset {base_preset!r}.")

    rec = skill.recommended_preset
    base_rank = PRESET_RANK[base_preset]
    rec_rank = PRESET_RANK[rec]

    if base_rank == rec_rank:
        return base_preset, ""

    if not explicit_mode:
        if rec_rank < base_rank:
            return (
                rec,
                f"Applied skill '{skill.name}' recommended preset '{rec}' "
                f"(tightened from '{base_preset}').",
            )
        return (
            base_preset,
            f"Keeping more restrictive preset '{base_preset}' instead of skill "
            f"'{skill.name}' recommended '{rec}'.",
        )

    if base_rank > rec_rank:
        return (
            base_preset,
            f"WARNING: Explicit --mode '{base_preset}' is more permissive than skill "
            f"'{skill.name}' recommended preset '{rec}'.",
        )
    return (
        base_preset,
        f"Using explicit --mode '{base_preset}' (more restrictive than skill "
        f"'{skill.name}' recommended '{rec}').",
    )


def format_skills_table(skills: list[Skill]) -> str:
    """Format loaded skills as a compact CLI table."""
    if not skills:
        return "No skills found."
    name_w = max(len("NAME"), *(len(s.name) for s in skills))
    wf_w = max(len("WORKFLOW"), *(len(s.default_workflow) for s in skills))
    preset_w = max(len("PRESET"), *(len(s.recommended_preset) for s in skills))
    cmd_w = len("COMMANDS")
    lines = [
        f"{'NAME':<{name_w}}  {'WORKFLOW':<{wf_w}}  {'PRESET':<{preset_w}}  {'COMMANDS':<{cmd_w}}  DESCRIPTION",
    ]
    for s in skills:
        cmd_str = "yes" if s.needs_commands else "no"
        lines.append(
            f"{s.name:<{name_w}}  {s.default_workflow:<{wf_w}}  {s.recommended_preset:<{preset_w}}  "
            f"{cmd_str:<{cmd_w}}  {s.description}"
        )
    return "\n".join(lines)


def format_skill_summary(
    skill: Skill,
    *,
    effective_workflow: str,
    active_preset: str,
    target_preset: str,
    permission_note: str = "",
) -> str:
    """Format pre-run disclosure of what a skill can read, change, and run."""
    read_text = "; ".join(skill.declares_read) if skill.declares_read else "None"
    write_text = "; ".join(skill.declares_write) if skill.declares_write else "Nothing (read-only)"
    cmd_text = "Yes (uses run_command)" if skill.needs_commands else "No"

    if effective_workflow == "plan":
        perm_line = (
            f"{active_preset} now -> {target_preset} after plan approval "
            f"(recommended: {skill.recommended_preset})"
        )
    elif effective_workflow == "ask" and target_preset != active_preset:
        perm_line = (
            f"{active_preset} (forced by 'ask' workflow; recommended: {skill.recommended_preset})"
        )
    else:
        perm_line = f"{active_preset} (recommended: {skill.recommended_preset})"

    lines = [
        f"Skill: {skill.name}",
        f"  Description: {skill.description}",
        f"  Workflow:    {effective_workflow} (default: {skill.default_workflow})",
        f"  Permissions: {perm_line}",
        f"  Can read:    {read_text}",
        f"  Can change:  {write_text}",
        f"  Commands:    {cmd_text}",
    ]
    if permission_note:
        lines.append(f"  Note:        {permission_note}")
    return "\n".join(lines)
