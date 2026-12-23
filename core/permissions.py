from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable

VALID_PRESETS = ("auto", "guarded", "read_only")
VALID_ACTIONS = frozenset({"allow", "ask", "deny"})
CONTROL_TOOLS = frozenset({"ask_user", "finish"})
ACTION_TOOLS = frozenset(
    {"list_dir", "search_files", "read_file", "write_file", "replace_in_file", "run_command"}
)

PRESET_POLICIES: dict[str, dict[str, str]] = {
    "auto": {
        "list_dir": "allow",
        "search_files": "allow",
        "read_file": "allow",
        "write_file": "allow",
        "replace_in_file": "allow",
        "run_command": "allow",
    },
    "guarded": {
        "list_dir": "allow",
        "search_files": "allow",
        "read_file": "allow",
        "write_file": "ask",
        "replace_in_file": "ask",
        "run_command": "ask",
    },
    "read_only": {
        "list_dir": "allow",
        "search_files": "allow",
        "read_file": "allow",
        "write_file": "deny",
        "replace_in_file": "deny",
        "run_command": "deny",
    },
}


@dataclass(frozen=True)
class PermissionPreview:
    """Human-readable summary and full detail text shown at an approval prompt."""

    tool: str
    summary: str
    full_detail: str


@dataclass(frozen=True)
class PermissionDecision:
    """Outcome returned by PermissionGate.check_and_prompt()."""

    decision: str  # "allow" | "deny_policy" | "deny_user" | "abort"
    reason: str = ""

    @property
    def allowed(self) -> bool:
        return self.decision == "allow"


def parse_permissions_config(
    raw_cfg: Any,
    mode_override: str | None = None,
) -> tuple[str, dict[str, str]]:
    """Validate permissions config from settings.json plus optional --mode override."""
    if raw_cfg is None:
        cfg: dict[str, Any] = {}
    elif isinstance(raw_cfg, dict):
        cfg = raw_cfg
    else:
        raise ValueError("'permissions' in settings.json must be a JSON object.")

    preset_raw = mode_override if mode_override is not None else cfg.get("preset", "auto")
    if not isinstance(preset_raw, str):
        raise ValueError("'permissions.preset' must be a string.")
    preset = preset_raw.strip().lower()
    if preset not in VALID_PRESETS:
        raise ValueError(
            f"Invalid permission preset {preset_raw!r}. Expected one of: {', '.join(VALID_PRESETS)}."
        )

    raw_overrides = cfg.get("overrides", {})
    if raw_overrides is None:
        raw_overrides = {}
    if not isinstance(raw_overrides, dict):
        raise ValueError("'permissions.overrides' must be a JSON object.")

    overrides: dict[str, str] = {}
    for tool_name, action_raw in raw_overrides.items():
        if not isinstance(tool_name, str) or tool_name not in ACTION_TOOLS:
            raise ValueError(
                f"Invalid tool {tool_name!r} in 'permissions.overrides'. "
                f"Allowed: {sorted(ACTION_TOOLS)}."
            )
        if not isinstance(action_raw, str):
            raise ValueError(f"Override for '{tool_name}' must be a string ('allow', 'ask', or 'deny').")
        action = action_raw.strip().lower()
        if action not in VALID_ACTIONS:
            raise ValueError(
                f"Invalid override action {action_raw!r} for '{tool_name}'. "
                "Expected 'allow', 'ask', or 'deny'."
            )
        overrides[tool_name] = action

    return preset, overrides


def _format_default_preview(tool: str, args: dict[str, Any]) -> PermissionPreview:
    rendered = json.dumps(args, indent=2, ensure_ascii=False)
    summary = f"Tool: {tool}\nArgs: {rendered}"
    return PermissionPreview(tool=tool, summary=summary, full_detail=summary)


def normalize_approval_response(raw_response: Any) -> tuple[str, str]:
    """Normalize callback return value into (action, reason).

    Supported actions: 'approve_once', 'allow_session', 'deny', 'abort'.
    Accepts a string, (action, reason) tuple/list, or {'decision': ..., 'reason': ...} dict.
    """
    reason = ""
    if isinstance(raw_response, str):
        action = raw_response.strip().lower()
    elif isinstance(raw_response, (tuple, list)):
        if not raw_response:
            return "abort", "Empty approval response; aborting cleanly."
        action = str(raw_response[0]).strip().lower()
        if len(raw_response) > 1 and raw_response[1] is not None:
            reason = str(raw_response[1]).strip()
    elif isinstance(raw_response, dict):
        action = str(raw_response.get("decision", "")).strip().lower()
        raw_reason = raw_response.get("reason", "")
        reason = "" if raw_reason is None else str(raw_reason).strip()
    else:
        return "abort", f"Invalid approval response {raw_response!r}; aborting cleanly."

    if action not in ("approve_once", "allow_session", "deny", "abort"):
        return "abort", f"Unrecognized approval decision {action!r}; aborting cleanly."
    return action, reason


class PermissionGate:
    """Evaluates tool permission policies and handles inline console or callback approvals."""

    def __init__(
        self,
        preset: str = "auto",
        overrides: dict[str, str] | None = None,
        *,
        input_fn: Callable[[str], str] = input,
        output_fn: Callable[[str], Any] = print,
        on_approval_request: Callable[[PermissionPreview], Any] | None = None,
    ) -> None:
        norm_preset, norm_overrides = parse_permissions_config(
            {"preset": preset, "overrides": overrides or {}}
        )
        self.preset: str = norm_preset
        self.overrides: dict[str, str] = norm_overrides
        self.session_allow: set[str] = set()
        self._input_fn = input_fn
        self._output_fn = output_fn
        self._on_approval_request = on_approval_request

    @classmethod
    def from_settings(
        cls,
        settings: dict[str, Any],
        mode_override: str | None = None,
        *,
        input_fn: Callable[[str], str] = input,
        output_fn: Callable[[str], Any] = print,
        on_approval_request: Callable[[PermissionPreview], Any] | None = None,
    ) -> PermissionGate:
        preset, overrides = parse_permissions_config(
            settings.get("permissions"), mode_override=mode_override
        )
        return cls(
            preset=preset,
            overrides=overrides,
            input_fn=input_fn,
            output_fn=output_fn,
            on_approval_request=on_approval_request,
        )

    @property
    def is_passthrough(self) -> bool:
        """True when running pure 'auto' mode with zero per-tool overrides."""
        return self.preset == "auto" and not self.overrides

    def policy_for(self, tool: str) -> str:
        """Return effective policy ('allow' | 'ask' | 'deny') for the given tool."""
        if tool in CONTROL_TOOLS:
            return "allow"
        if tool in self.overrides:
            base = self.overrides[tool]
        else:
            base = PRESET_POLICIES[self.preset].get(tool, "ask")
        if base == "ask" and tool in self.session_allow:
            return "allow"
        return base

    def check_and_prompt(
        self,
        tool: str,
        args: dict[str, Any],
        preview: PermissionPreview | None = None,
    ) -> PermissionDecision:
        policy = self.policy_for(tool)
        if policy == "allow":
            return PermissionDecision("allow")
        if policy == "deny":
            if tool in self.overrides:
                msg = (
                    f"Blocked by permission override: tool '{tool}' is set to 'deny' "
                    f"(active mode: {self.preset})."
                )
            else:
                msg = (
                    f"Blocked by permission policy: tool '{tool}' is not allowed "
                    f"in '{self.preset}' mode."
                )
            return PermissionDecision("deny_policy", reason=msg)

        shown = preview if preview is not None else _format_default_preview(tool, args)
        return self._prompt_user(shown)

    def _prompt_user(self, preview: PermissionPreview) -> PermissionDecision:
        if self._on_approval_request is not None:
            try:
                raw_response = self._on_approval_request(preview)
            except (EOFError, KeyboardInterrupt):
                return PermissionDecision("abort", reason="Permission prompt interrupted by user.")
            except Exception as exc:
                return PermissionDecision("abort", reason=f"Approval callback error: {exc}")
            if isinstance(raw_response, PermissionDecision):
                return raw_response
            action, reason = normalize_approval_response(raw_response)
            if action == "approve_once":
                return PermissionDecision("allow")
            if action == "allow_session":
                self.session_allow.add(preview.tool)
                return PermissionDecision("allow")
            if action == "deny":
                return PermissionDecision("deny_user", reason=reason)
            return PermissionDecision(
                "abort", reason=reason or "Aborted by user at permission prompt."
            )

        out = self._output_fn
        out("")
        out(f"=== PERMISSION REQUIRED ({self.preset} mode): {preview.tool} ===")
        out(preview.summary)
        out("-" * 60)

        while True:
            try:
                choice_raw = self._input_fn(
                    "[y] Approve once  [a] Allow tool for session  [n] Deny  "
                    "[v] View full  [q] Abort > "
                )
            except (EOFError, KeyboardInterrupt):
                out("\n[PERMISSION] Input aborted; exiting cleanly.")
                return PermissionDecision("abort", reason="Permission prompt interrupted by user.")

            choice = choice_raw.strip().lower()
            if choice in ("y", "yes"):
                return PermissionDecision("allow")
            if choice in ("a", "always"):
                self.session_allow.add(preview.tool)
                out(f"[PERMISSION] Allowed '{preview.tool}' for the rest of this session.")
                return PermissionDecision("allow")
            if choice in ("v", "view"):
                out("")
                out(f"--- FULL PREVIEW: {preview.tool} ---")
                out(preview.full_detail)
                out("--- END PREVIEW ---")
                continue
            if choice in ("n", "no"):
                try:
                    reason_raw = self._input_fn("Reason for denying (optional, Enter to skip): ")
                except (EOFError, KeyboardInterrupt):
                    out("\n[PERMISSION] Input aborted; exiting cleanly.")
                    return PermissionDecision("abort", reason="Permission prompt interrupted by user.")
                reason = reason_raw.strip()
                return PermissionDecision("deny_user", reason=reason)
            if choice in ("q", "quit", "abort"):
                out("[PERMISSION] Aborting run cleanly.")
                return PermissionDecision("abort", reason="Aborted by user at permission prompt.")
            out("Invalid choice. Enter y, a, n, v, or q.")
