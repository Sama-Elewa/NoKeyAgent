from __future__ import annotations

import difflib
import fnmatch
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.doc_reader import DocumentReadError, extract_document_text, is_supported_document
from core.history import BackupError, RunHistory
from core.permissions import PermissionGate, PermissionPreview
from core.sandbox import SandboxError, WorkspaceSandbox
from core.sanitizer import (
    atomic_write_text,
    safe_read_text,
    strip_bom_and_invisible,
    truncate_text,
)

ALLOWED_TOOLS = frozenset(
    {
        "list_dir",
        "search_files",
        "read_file",
        "write_file",
        "replace_in_file",
        "run_command",
        "ask_user",
        "finish",
    }
)

SEARCH_IGNORED_DIRS = frozenset(
    {
        ".git",
        "__pycache__",
        "node_modules",
        ".venv",
        "venv",
        ".mypy_cache",
        ".pytest_cache",
        ".tox",
        "dist",
        "build",
    }
)
DEFAULT_SEARCH_MAX_RESULTS = 50
MAX_SEARCH_RESULTS_LIMIT = 200
MAX_SEARCH_FILE_BYTES = 5 * 1024 * 1024
MAX_SEARCH_SNIPPET_CHARS = 240
_BINARY_SNIFF_BYTES = 8192


def _compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX-style glob pattern supporting *, ?, and **."""
    out: list[str] = ["^"]
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                    continue
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = pattern.find("]", i + 1)
            if j == -1:
                out.append(re.escape(ch))
                i += 1
            else:
                body = pattern[i + 1 : j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append("[" + body + "]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def _match_search_glob(rel_from_target: str, filename: str, pattern: str) -> bool:
    norm_pat = pattern.replace("\\", "/").strip()
    if not norm_pat:
        return True
    if "/" not in norm_pat:
        return fnmatch.fnmatchcase(filename.lower(), norm_pat.lower())
    norm_rel = rel_from_target.replace("\\", "/").lower()
    return bool(_compile_glob(norm_pat.lower()).match(norm_rel))


def _truncate_snippet(line: str, match_start: int, max_chars: int = MAX_SEARCH_SNIPPET_CHARS) -> str:
    clean = line.strip()
    if len(line) <= max_chars:
        return clean if clean else line
    half = max(20, (max_chars - 6) // 2)
    start = max(0, match_start - half)
    end = start + max_chars - 6
    if end > len(line):
        end = len(line)
        start = max(0, end - (max_chars - 6))
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(line) else ""
    return f"{prefix}{line[start:end].strip()}{suffix}"


def _kill_process_tree(pid: int) -> None:
    """Terminate a process and all descendants on Windows."""
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
    except Exception:
        pass


@dataclass
class BatchOutcome:
    results: list[dict[str, Any]]
    control: str | None = None  # "ask_user" | "finish" | "abort" | None
    control_payload: dict[str, Any] | None = None
    had_sandbox_error: bool = False
    had_denial: bool = False
    error_signature: str | None = None


def validate_response_payload(payload: Any, max_calls: int) -> tuple[list[dict[str, Any]], str]:
    """Validate and normalize the model's JSON response payload."""
    if not isinstance(payload, dict):
        raise ValueError("Top-level response must be a JSON object.")

    version = payload.get("protocol_version", 1)
    if version != 1:
        raise ValueError(f"Unsupported protocol_version: {version!r}. Expected 1.")

    thought = payload.get("thought", "")
    if thought is None:
        thought = ""
    if not isinstance(thought, str):
        raise ValueError("'thought' must be a string if provided.")

    calls = payload.get("calls")
    if not isinstance(calls, list) or not calls:
        raise ValueError("'calls' must be a non-empty JSON array.")
    if len(calls) > max_calls:
        raise ValueError(f"Too many tool calls ({len(calls)}). Max allowed per turn is {max_calls}.")

    normalized: list[dict[str, Any]] = []
    for idx, call in enumerate(calls, start=1):
        if not isinstance(call, dict):
            raise ValueError(f"calls[{idx - 1}] must be an object.")
        tool_name = call.get("tool")
        if not isinstance(tool_name, str) or tool_name not in ALLOWED_TOOLS:
            raise ValueError(
                f"calls[{idx - 1}].tool {tool_name!r} is invalid. Allowed: {sorted(ALLOWED_TOOLS)}."
            )
        args = call.get("args", {})
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise ValueError(f"calls[{idx - 1}].args must be an object.")
        call_id = call.get("id")
        if not isinstance(call_id, str) or not call_id.strip():
            call_id = f"c{idx}"
        normalized.append({"id": call_id.strip(), "tool": tool_name, "args": args})

    return normalized, strip_bom_and_invisible(thought)[:300]


class ToolDispatcher:
    def __init__(
        self,
        sandbox: WorkspaceSandbox,
        limits: dict[str, Any],
        permission_gate: PermissionGate | None = None,
        run_history: RunHistory | None = None,
    ) -> None:
        self.sandbox = sandbox
        self.limits = limits
        self.permission_gate = permission_gate
        self.run_history = run_history
        self._current_turn = 0
        self._last_change: tuple[str, str] | None = None

    def _log_history_call(
        self,
        *,
        turn: int,
        call_id: str,
        tool: str,
        args: dict[str, Any],
        permission_decision: str,
        ok: bool,
        changed_path: str | None = None,
        change_kind: str | None = None,
        data: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        if self.run_history is None:
            return
        active_mode = self.permission_gate.preset if self.permission_gate is not None else "auto"
        try:
            self.run_history.record_tool_call(
                turn=turn,
                call_id=call_id,
                tool=tool,
                args=args,
                permission_decision=permission_decision,
                ok=ok,
                changed_path=changed_path,
                change_kind=change_kind,
                data=data,
                error=error,
                workspace_root=self.sandbox.root,
                mode=active_mode,
            )
        except OSError:
            pass

    def _build_permission_preview(
        self, tool: str, args: dict[str, Any]
    ) -> tuple[PermissionPreview | None, dict[str, Any] | None]:
        """Validate tool args and build preview before prompting. Returns (preview, immediate_error)."""
        if tool == "write_file":
            rel_path = args.get("path")
            content = args.get("content")
            if not isinstance(rel_path, str):
                raise ValueError("'path' must be a string.")
            if not isinstance(content, str):
                raise ValueError("'content' must be a string.")
            target = self.sandbox.resolve_path(rel_path, must_exist=False)
            if target == self.sandbox.root:
                raise SandboxError("Cannot overwrite workspace root directory.")
            if target.exists() and target.is_dir():
                return None, {"error": f"Path is a directory: {rel_path}"}

            clean = strip_bom_and_invisible(content)
            rel_posix = self.sandbox.relative_posix(target)
            new_lines = len(clean.split("\n"))
            new_bytes = len(clean.encode("utf-8"))
            if target.exists():
                try:
                    old_lines = len(safe_read_text(target).split("\n"))
                    action_label = f"OVERWRITE existing file (was {old_lines} lines)"
                except OSError:
                    action_label = "OVERWRITE existing file"
            else:
                action_label = "CREATE new file"

            summary = (
                f"Action:  {action_label}\n"
                f"Path:    {rel_posix}\n"
                f"Lines:   {new_lines} ({new_bytes} bytes)\n"
                "Hint:    Enter [v] to view full content."
            )
            full_detail = (
                f"Action: {action_label} | Path: {rel_posix} | Lines: {new_lines}\n"
                + "-" * 40
                + "\n"
                + clean
            )
            return PermissionPreview(tool=tool, summary=summary, full_detail=full_detail), None

        if tool == "replace_in_file":
            rel_path = args.get("path")
            search = args.get("search")
            replace = args.get("replace")
            if not isinstance(rel_path, str):
                raise ValueError("'path' must be a string.")
            if not isinstance(search, str) or not search:
                raise ValueError("'search' must be a non-empty string.")
            if not isinstance(replace, str):
                raise ValueError("'replace' must be a string.")
            target = self.sandbox.resolve_path(rel_path, must_exist=True)
            if target.is_dir():
                return None, {"error": f"Path is a directory: {rel_path}"}

            original = safe_read_text(target)
            search_clean = strip_bom_and_invisible(search)
            replace_clean = strip_bom_and_invisible(replace)
            matches = original.count(search_clean)
            if matches == 0:
                return None, {
                    "error": "Search snippet not found (0 matches). Use read_file to verify exact text."
                }
            if matches > 1:
                return None, {
                    "error": f"Search snippet matched {matches} times (must match exactly once). Add more context."
                }

            updated = original.replace(search_clean, replace_clean, 1)
            rel_posix = self.sandbox.relative_posix(target)
            diff_lines = list(
                difflib.unified_diff(
                    original.splitlines(keepends=True),
                    updated.splitlines(keepends=True),
                    fromfile=f"a/{rel_posix}",
                    tofile=f"b/{rel_posix}",
                    n=3,
                )
            )
            diff_text = "".join(diff_lines) if diff_lines else "(no line differences)"
            diff_text = diff_text.rstrip("\n")
            all_diff_lines = diff_text.split("\n")
            max_preview_lines = 40
            if len(all_diff_lines) > max_preview_lines:
                extra = len(all_diff_lines) - max_preview_lines
                shown_diff = (
                    "\n".join(all_diff_lines[:max_preview_lines])
                    + f"\n... (+{extra} more diff line(s); enter [v] to view full diff)"
                )
            else:
                shown_diff = diff_text

            lines_before = len(original.split("\n"))
            lines_after = len(updated.split("\n"))
            summary = (
                f"Path:  {rel_posix} ({lines_before} -> {lines_after} lines)\n"
                f"{shown_diff}"
            )
            full_detail = (
                f"Path: {rel_posix} ({lines_before} -> {lines_after} lines)\n"
                + diff_text
            )
            return PermissionPreview(tool=tool, summary=summary, full_detail=full_detail), None

        if tool == "run_command":
            cmd = args.get("cmd")
            if not isinstance(cmd, str) or not cmd.strip():
                raise ValueError("'cmd' must be a non-empty string.")
            cmd_clean = strip_bom_and_invisible(cmd).strip()
            shell = args.get("shell", "cmd")
            if shell not in ("cmd", "powershell"):
                raise ValueError("'shell' must be 'cmd' or 'powershell'.")
            default_t = int(self.limits.get("default_command_timeout_sec", 30))
            max_t = int(self.limits.get("max_command_timeout_sec", 120))
            timeout = args.get("timeout", default_t)
            if not isinstance(timeout, int) or isinstance(timeout, bool):
                raise ValueError("'timeout' must be an integer.")
            timeout = max(1, min(timeout, max_t))

            cmd_lines = cmd_clean.split("\n")
            if len(cmd_lines) > 10 or len(cmd_clean) > 500:
                cmd_preview = cmd_clean[:500] + "\n... (truncated; enter [v] to view full command)"
            else:
                cmd_preview = cmd_clean
            summary = (
                f"Shell:   {shell}\n"
                f"CWD:     {self.sandbox.root}\n"
                f"Timeout: {timeout}s\n"
                f"Command: {cmd_preview}"
            )
            full_detail = (
                f"Shell:   {shell}\n"
                f"CWD:     {self.sandbox.root}\n"
                f"Timeout: {timeout}s\n"
                f"Command:\n{cmd_clean}"
            )
            return PermissionPreview(tool=tool, summary=summary, full_detail=full_detail), None

        return None, None

    def execute_batch(self, calls: list[dict[str, Any]], turn: int = 0) -> BatchOutcome:
        results: list[dict[str, Any]] = []
        error_parts: list[str] = []
        had_sandbox_error = False
        had_denial = False
        gate = self.permission_gate
        check_permissions = gate is not None and not gate.is_passthrough
        turn_num = max(0, int(turn))
        self._current_turn = turn_num

        try:
            for call in calls:
                call_id = call["id"]
                tool = call["tool"]
                args = call["args"]
                perm_decision = "allow"
                self._last_change = None

                try:
                    if tool == "ask_user":
                        question = args.get("question")
                        if not isinstance(question, str) or not question.strip():
                            raise ValueError("'question' must be a non-empty string.")
                        options_raw = args.get("options", [])
                        if options_raw is None:
                            options_raw = []
                        if not isinstance(options_raw, list) or not all(isinstance(o, str) for o in options_raw):
                            raise ValueError("'options' must be an array of strings.")
                        clean_q = strip_bom_and_invisible(question).strip()
                        clean_opts = [strip_bom_and_invisible(o).strip() for o in options_raw]
                        res_data = {"paused_for_user": True}
                        results.append(
                            {"id": call_id, "tool": tool, "ok": True, "data": res_data}
                        )
                        self._log_history_call(
                            turn=turn_num,
                            call_id=call_id,
                            tool=tool,
                            args=args,
                            permission_decision="allow",
                            ok=True,
                            data=res_data,
                        )
                        return BatchOutcome(
                            results=results,
                            control="ask_user",
                            control_payload={"question": clean_q, "options": clean_opts},
                            had_sandbox_error=had_sandbox_error,
                            had_denial=had_denial,
                        )

                    if tool == "finish":
                        summary = args.get("summary")
                        if not isinstance(summary, str) or not summary.strip():
                            raise ValueError("'summary' must be a non-empty string.")
                        clean_summary = strip_bom_and_invisible(summary).strip()
                        res_data = {"summary": clean_summary}
                        results.append(
                            {"id": call_id, "tool": tool, "ok": True, "data": res_data}
                        )
                        self._log_history_call(
                            turn=turn_num,
                            call_id=call_id,
                            tool=tool,
                            args=args,
                            permission_decision="allow",
                            ok=True,
                            data=res_data,
                        )
                        return BatchOutcome(
                            results=results,
                            control="finish",
                            control_payload={"summary": clean_summary},
                            had_sandbox_error=had_sandbox_error,
                            had_denial=had_denial,
                        )

                    if check_permissions:
                        assert gate is not None
                        policy = gate.policy_for(tool)
                        if policy == "deny":
                            decision = gate.check_and_prompt(tool, args)
                            perm_decision = "deny_policy"
                            had_denial = True
                            res_data = {
                                "denied_by_policy": True,
                                "mode": gate.preset,
                                "reason": decision.reason,
                            }
                            results.append(
                                {
                                    "id": call_id,
                                    "tool": tool,
                                    "ok": False,
                                    "denied_by_policy": True,
                                    "error": decision.reason,
                                    "data": res_data,
                                }
                            )
                            self._log_history_call(
                                turn=turn_num,
                                call_id=call_id,
                                tool=tool,
                                args=args,
                                permission_decision=perm_decision,
                                ok=False,
                                data=res_data,
                                error=decision.reason,
                            )
                            continue
                        if policy == "ask":
                            preview, imm_err = self._build_permission_preview(tool, args)
                            if imm_err is not None:
                                err_msg = str(imm_err.get("error", "failed"))
                                error_parts.append(f"{tool}:{err_msg[:160]}")
                                results.append(
                                    {
                                        "id": call_id,
                                        "tool": tool,
                                        "ok": False,
                                        "data": imm_err,
                                        "error": err_msg,
                                    }
                                )
                                self._log_history_call(
                                    turn=turn_num,
                                    call_id=call_id,
                                    tool=tool,
                                    args=args,
                                    permission_decision="allow",
                                    ok=False,
                                    data=imm_err,
                                    error=err_msg,
                                )
                                continue
                            decision = gate.check_and_prompt(tool, args, preview=preview)
                            if decision.decision == "abort":
                                perm_decision = "abort"
                                reason = decision.reason or "Aborted by user at permission prompt."
                                results.append(
                                    {
                                        "id": call_id,
                                        "tool": tool,
                                        "ok": False,
                                        "denied_by_user": True,
                                        "aborted_by_user": True,
                                        "error": reason,
                                    }
                                )
                                self._log_history_call(
                                    turn=turn_num,
                                    call_id=call_id,
                                    tool=tool,
                                    args=args,
                                    permission_decision=perm_decision,
                                    ok=False,
                                    data={"reason": reason},
                                    error=reason,
                                )
                                return BatchOutcome(
                                    results=results,
                                    control="abort",
                                    control_payload={"reason": reason},
                                    had_sandbox_error=had_sandbox_error,
                                    had_denial=True,
                                )
                            if decision.decision == "deny_user":
                                perm_decision = "deny_user"
                                had_denial = True
                                err_msg = (
                                    f"Denied by user: {decision.reason}"
                                    if decision.reason
                                    else "Denied by user."
                                )
                                res_data = {
                                    "denied_by_user": True,
                                    "reason": decision.reason,
                                }
                                results.append(
                                    {
                                        "id": call_id,
                                        "tool": tool,
                                        "ok": False,
                                        "denied_by_user": True,
                                        "error": err_msg,
                                        "data": res_data,
                                    }
                                )
                                self._log_history_call(
                                    turn=turn_num,
                                    call_id=call_id,
                                    tool=tool,
                                    args=args,
                                    permission_decision=perm_decision,
                                    ok=False,
                                    data=res_data,
                                    error=err_msg,
                                )
                                continue

                    handler = getattr(self, f"_tool_{tool}")
                    data, ok = handler(args)
                    changed_path: str | None = None
                    change_kind: str | None = None
                    if self._last_change is not None:
                        changed_path, change_kind = self._last_change
                    result_item: dict[str, Any] = {
                        "id": call_id,
                        "tool": tool,
                        "ok": ok,
                        "data": data,
                    }
                    err_msg_opt: str | None = None
                    if not ok:
                        if tool == "run_command":
                            stderr_tail = str(data.get("stderr", ""))[-200:]
                            err_msg_opt = f"exit_code={data.get('exit_code')}"
                            error_parts.append(f"cmd:{args.get('cmd')}:{data.get('exit_code')}:{stderr_tail}")
                        else:
                            err_msg_opt = str(data.get("error", "failed"))
                            result_item["error"] = err_msg_opt
                            error_parts.append(f"{tool}:{err_msg_opt[:160]}")
                    results.append(result_item)
                    self._log_history_call(
                        turn=turn_num,
                        call_id=call_id,
                        tool=tool,
                        args=args,
                        permission_decision=perm_decision,
                        ok=ok,
                        changed_path=changed_path,
                        change_kind=change_kind,
                        data=data,
                        error=err_msg_opt,
                    )

                except BackupError as exc:
                    err_msg = f"BackupError: {exc}"
                    error_parts.append(f"backup:{str(exc)[:160]}")
                    results.append(
                        {
                            "id": call_id,
                            "tool": tool,
                            "ok": False,
                            "backup_failed": True,
                            "error": err_msg,
                        }
                    )
                    self._log_history_call(
                        turn=turn_num,
                        call_id=call_id,
                        tool=tool,
                        args=args,
                        permission_decision=perm_decision,
                        ok=False,
                        data={"backup_failed": True, "reason": err_msg},
                        error=err_msg,
                    )

                except SandboxError as exc:
                    had_sandbox_error = True
                    err_msg = str(exc)
                    error_parts.append(f"sandbox:{err_msg[:120]}")
                    results.append({"id": call_id, "tool": tool, "ok": False, "error": err_msg})
                    self._log_history_call(
                        turn=turn_num,
                        call_id=call_id,
                        tool=tool,
                        args=args,
                        permission_decision=perm_decision,
                        ok=False,
                        error=err_msg,
                    )

                except Exception as exc:
                    err_msg = f"{type(exc).__name__}: {exc}"
                    error_parts.append(f"{tool}:{err_msg[:160]}")
                    results.append({"id": call_id, "tool": tool, "ok": False, "error": err_msg})
                    self._log_history_call(
                        turn=turn_num,
                        call_id=call_id,
                        tool=tool,
                        args=args,
                        permission_decision=perm_decision,
                        ok=False,
                        error=err_msg,
                    )
        finally:
            self._current_turn = 0
            self._last_change = None

        sig = "|".join(error_parts) if error_parts else None
        return BatchOutcome(
            results=results,
            control=None,
            control_payload=None,
            had_sandbox_error=had_sandbox_error,
            had_denial=had_denial,
            error_signature=sig,
        )

    def _tool_list_dir(self, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        rel_path = args.get("path", ".")
        max_depth = args.get("max_depth", 2)
        if not isinstance(max_depth, int) or isinstance(max_depth, bool):
            raise ValueError("'max_depth' must be an integer.")
        max_depth = max(1, min(max_depth, int(self.limits.get("max_list_dir_depth", 4))))
        max_entries = int(self.limits.get("max_list_dir_entries", 200))

        target = self.sandbox.resolve_path(rel_path, must_exist=True)
        if not target.is_dir():
            return {"error": f"Not a directory: {rel_path}"}, False

        entries: list[dict[str, Any]] = []
        truncated = False

        def walk(current: Path, depth: int) -> None:
            nonlocal truncated
            if depth > max_depth or truncated:
                return
            try:
                children = sorted(current.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
            except OSError:
                return
            for child in children:
                if len(entries) >= max_entries:
                    truncated = True
                    return
                try:
                    resolved = child.resolve(strict=True)
                    if not self.sandbox._is_within_root(resolved):
                        continue
                except OSError:
                    continue
                is_dir = resolved.is_dir()
                item: dict[str, Any] = {
                    "path": self.sandbox.relative_posix(resolved),
                    "type": "dir" if is_dir else "file",
                }
                if not is_dir:
                    try:
                        item["size"] = resolved.stat().st_size
                    except OSError:
                        item["size"] = -1
                entries.append(item)
                if is_dir and depth < max_depth:
                    walk(resolved, depth + 1)

        walk(target, 1)
        return {
            "path": self.sandbox.relative_posix(target),
            "max_depth": max_depth,
            "count": len(entries),
            "truncated": truncated,
            "entries": entries,
        }, True

    def _tool_search_files(self, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        query = args.get("query")
        if not isinstance(query, str) or not query:
            raise ValueError("'query' must be a non-empty string.")

        use_regex = args.get("regex", False)
        if not isinstance(use_regex, bool):
            raise ValueError("'regex' must be a boolean.")

        case_sensitive = args.get("case_sensitive", False)
        if not isinstance(case_sensitive, bool):
            raise ValueError("'case_sensitive' must be a boolean.")

        rel_path = args.get("path", ".")
        if not isinstance(rel_path, str):
            raise ValueError("'path' must be a string.")

        glob_raw = args.get("glob")
        if glob_raw is not None and not isinstance(glob_raw, str):
            raise ValueError("'glob' must be a string if provided.")
        glob_pattern = glob_raw.strip() if isinstance(glob_raw, str) and glob_raw.strip() else None

        max_limit = int(self.limits.get("max_search_results", MAX_SEARCH_RESULTS_LIMIT))
        max_results = args.get("max_results", DEFAULT_SEARCH_MAX_RESULTS)
        if not isinstance(max_results, int) or isinstance(max_results, bool) or max_results < 1:
            raise ValueError("'max_results' must be an integer >= 1.")
        max_results = max(1, min(max_results, max(1, max_limit)))

        if use_regex:
            flags = 0 if case_sensitive else re.IGNORECASE
            try:
                compiled = re.compile(query, flags)
            except re.error as exc:
                return {"error": f"Invalid regex pattern {query!r}: {exc}"}, False
            needle_cmp = ""
        else:
            compiled = None
            needle_cmp = query if case_sensitive else query.lower()

        target = self.sandbox.resolve_path(rel_path, must_exist=True)
        matches: list[dict[str, Any]] = []
        files_scanned = 0
        skipped_binary = 0
        skipped_large = 0
        truncated = False
        visited_dirs: set[str] = set()

        def scan_file(resolved: Path, rel_from_target: str) -> None:
            nonlocal files_scanned, skipped_binary, skipped_large, truncated
            if truncated:
                return
            if glob_pattern and not _match_search_glob(rel_from_target, resolved.name, glob_pattern):
                return
            try:
                size = resolved.stat().st_size
            except OSError:
                return
            if size > MAX_SEARCH_FILE_BYTES:
                skipped_large += 1
                return
            try:
                raw = resolved.read_bytes()
            except OSError:
                return
            if b"\x00" in raw[:_BINARY_SNIFF_BYTES]:
                skipped_binary += 1
                return
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                skipped_binary += 1
                return
            if text.startswith("\ufeff"):
                text = text[1:]
            text = text.replace("\r\n", "\n").replace("\r", "\n")
            files_scanned += 1
            ws_rel = self.sandbox.relative_posix(resolved)
            for line_no, line in enumerate(text.split("\n"), start=1):
                match_pos = -1
                if compiled is not None:
                    m = compiled.search(line)
                    if m is not None:
                        match_pos = m.start()
                else:
                    hay = line if case_sensitive else line.lower()
                    match_pos = hay.find(needle_cmp)
                if match_pos == -1:
                    continue
                if len(matches) >= max_results:
                    truncated = True
                    return
                matches.append(
                    {
                        "path": ws_rel,
                        "line": line_no,
                        "snippet": _truncate_snippet(line, match_pos),
                    }
                )

        def walk_dir(current: Path, rel_prefix: str) -> None:
            if truncated:
                return
            dir_key = os.path.normcase(str(current))
            if dir_key in visited_dirs:
                return
            visited_dirs.add(dir_key)
            try:
                children = sorted(current.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
            except OSError:
                return
            for child in children:
                if truncated:
                    return
                if child.is_dir() and child.name.lower() in SEARCH_IGNORED_DIRS:
                    continue
                try:
                    resolved = child.resolve(strict=True)
                    if not self.sandbox._is_within_root(resolved):
                        continue
                except OSError:
                    continue
                child_rel = f"{rel_prefix}/{child.name}" if rel_prefix else child.name
                if resolved.is_dir():
                    if resolved.name.lower() in SEARCH_IGNORED_DIRS:
                        continue
                    walk_dir(resolved, child_rel)
                elif resolved.is_file():
                    scan_file(resolved, child_rel)

        if target.is_file():
            scan_file(target, target.name)
        else:
            walk_dir(target, "")

        result: dict[str, Any] = {
            "query": query,
            "regex": use_regex,
            "case_sensitive": case_sensitive,
            "path": self.sandbox.relative_posix(target),
            "glob": glob_pattern,
            "count": len(matches),
            "max_results": max_results,
            "truncated": truncated,
            "files_scanned": files_scanned,
            "skipped_binary": skipped_binary,
            "matches": matches,
        }
        if skipped_large:
            result["skipped_large"] = skipped_large
        return result, True

    def _tool_read_file(self, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        rel_path = args.get("path")
        if not isinstance(rel_path, str):
            raise ValueError("'path' must be a string.")
        target = self.sandbox.resolve_path(rel_path, must_exist=True)
        if target.is_dir():
            return {"error": f"Cannot read directory as file: {rel_path}"}, False

        max_lines = int(self.limits.get("max_file_read_lines", 400))
        start_line = args.get("start_line", 1)
        end_line = args.get("end_line")
        if not isinstance(start_line, int) or isinstance(start_line, bool) or start_line < 1:
            raise ValueError("'start_line' must be an integer >= 1.")
        if end_line is None:
            end_line = start_line + max_lines - 1
        elif not isinstance(end_line, int) or isinstance(end_line, bool) or end_line < start_line:
            raise ValueError("'end_line' must be an integer >= start_line.")

        truncated = False
        if (end_line - start_line + 1) > max_lines:
            end_line = start_line + max_lines - 1
            truncated = True

        rel_posix = self.sandbox.relative_posix(target)
        doc_format: str | None = None
        if is_supported_document(target):
            doc_format = target.suffix.lower().lstrip(".")
            try:
                content = extract_document_text(target)
            except DocumentReadError as exc:
                err_payload: dict[str, Any] = {
                    "error": str(exc),
                    "path": rel_posix,
                    "format": doc_format,
                }
                if exc.missing_package:
                    err_payload["missing_package"] = exc.missing_package
                return err_payload, False
        else:
            content = safe_read_text(target)

        lines = content.split("\n")
        total_lines = len(lines)
        actual_end = min(end_line, total_lines)
        if actual_end < total_lines:
            truncated = True

        selected = lines[start_line - 1 : actual_end] if start_line <= total_lines else []
        selected_text = "\n".join(selected)

        max_chars = int(self.limits.get("max_output_chars", 12000))
        head_chars = int(self.limits.get("output_head_chars", 4000))
        tail_chars = int(self.limits.get("output_tail_chars", 8000))
        if len(selected_text) > max_chars:
            selected_text, char_trunc = truncate_text(
                selected_text, max_chars, head_chars, tail_chars
            )
            if char_trunc:
                truncated = True

        result: dict[str, Any] = {
            "path": rel_posix,
            "total_lines": total_lines,
            "start_line": start_line,
            "end_line": actual_end,
            "truncated": truncated,
            "content": selected_text,
        }
        if doc_format is not None:
            result["format"] = doc_format
        return result, True

    def _tool_write_file(self, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        rel_path = args.get("path")
        content = args.get("content")
        if not isinstance(rel_path, str):
            raise ValueError("'path' must be a string.")
        if not isinstance(content, str):
            raise ValueError("'content' must be a string.")

        target = self.sandbox.resolve_path(rel_path, must_exist=False)
        if target == self.sandbox.root:
            raise SandboxError("Cannot overwrite workspace root directory.")
        if target.exists() and target.is_dir():
            return {"error": f"Path is a directory: {rel_path}"}, False

        existed_before = target.exists()
        rel_posix = self.sandbox.relative_posix(target)
        active_mode = self.permission_gate.preset if self.permission_gate is not None else "auto"
        backup_rel: str | None = None
        if self.run_history is not None and existed_before:
            backup_rel = self.run_history.backup_before_edit(
                target,
                rel_posix,
                turn=self._current_turn,
                workspace_root=self.sandbox.root,
                mode=active_mode,
            )

        clean = strip_bom_and_invisible(content)
        atomic_write_text(target, clean)
        change_kind = "modified" if existed_before else "created"
        if self.run_history is not None:
            change_kind = self.run_history.record_file_written(
                target,
                rel_posix,
                turn=self._current_turn,
                existed_before=existed_before,
                workspace_root=self.sandbox.root,
                mode=active_mode,
            )
        self._last_change = (rel_posix, change_kind)
        res_data: dict[str, Any] = {
            "path": rel_posix,
            "bytes_written": len(clean.encode("utf-8")),
            "lines": len(clean.split("\n")),
        }
        if backup_rel is not None:
            res_data["backup_rel"] = backup_rel
        return res_data, True

    def _tool_replace_in_file(self, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        rel_path = args.get("path")
        search = args.get("search")
        replace = args.get("replace")
        if not isinstance(rel_path, str):
            raise ValueError("'path' must be a string.")
        if not isinstance(search, str) or not search:
            raise ValueError("'search' must be a non-empty string.")
        if not isinstance(replace, str):
            raise ValueError("'replace' must be a string.")

        target = self.sandbox.resolve_path(rel_path, must_exist=True)
        if target.is_dir():
            return {"error": f"Path is a directory: {rel_path}"}, False

        original = safe_read_text(target)
        search_clean = strip_bom_and_invisible(search)
        replace_clean = strip_bom_and_invisible(replace)

        matches = original.count(search_clean)
        if matches == 0:
            return {
                "error": "Search snippet not found (0 matches). Use read_file to verify exact text."
            }, False
        if matches > 1:
            return {
                "error": f"Search snippet matched {matches} times (must match exactly once). Add more context."
            }, False

        rel_posix = self.sandbox.relative_posix(target)
        active_mode = self.permission_gate.preset if self.permission_gate is not None else "auto"
        backup_rel: str | None = None
        if self.run_history is not None:
            backup_rel = self.run_history.backup_before_edit(
                target,
                rel_posix,
                turn=self._current_turn,
                workspace_root=self.sandbox.root,
                mode=active_mode,
            )

        updated = original.replace(search_clean, replace_clean, 1)
        atomic_write_text(target, updated)
        change_kind = "modified"
        if self.run_history is not None:
            change_kind = self.run_history.record_file_written(
                target,
                rel_posix,
                turn=self._current_turn,
                existed_before=True,
                workspace_root=self.sandbox.root,
                mode=active_mode,
            )
        self._last_change = (rel_posix, change_kind)
        res_data: dict[str, Any] = {
            "path": rel_posix,
            "replaced": 1,
            "lines_before": len(original.split("\n")),
            "lines_after": len(updated.split("\n")),
        }
        if backup_rel is not None:
            res_data["backup_rel"] = backup_rel
        return res_data, True

    def _tool_run_command(self, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        cmd = args.get("cmd")
        if not isinstance(cmd, str) or not cmd.strip():
            raise ValueError("'cmd' must be a non-empty string.")
        cmd_clean = strip_bom_and_invisible(cmd).strip()

        shell = args.get("shell", "cmd")
        if shell not in ("cmd", "powershell"):
            raise ValueError("'shell' must be 'cmd' or 'powershell'.")

        default_t = int(self.limits.get("default_command_timeout_sec", 30))
        max_t = int(self.limits.get("max_command_timeout_sec", 120))
        timeout = args.get("timeout", default_t)
        if not isinstance(timeout, int) or isinstance(timeout, bool):
            raise ValueError("'timeout' must be an integer.")
        timeout = max(1, min(timeout, max_t))

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        if shell == "cmd":
            popen_args: str | list[str] = cmd_clean
            use_shell = True
        else:
            popen_args = [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                cmd_clean,
            ]
            use_shell = False

        timed_out = False
        proc = subprocess.Popen(
            popen_args,
            shell=use_shell,
            cwd=str(self.sandbox.root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        try:
            stdout_raw, stderr_raw = proc.communicate(timeout=timeout)
            exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_process_tree(proc.pid)
            try:
                stdout_raw, stderr_raw = proc.communicate(timeout=3)
            except Exception:
                stdout_raw, stderr_raw = "", ""
            exit_code = -1

        max_chars = int(self.limits.get("max_output_chars", 12000))
        head_chars = int(self.limits.get("output_head_chars", 4000))
        tail_chars = int(self.limits.get("output_tail_chars", 8000))

        stdout_clean, stdout_trunc = truncate_text(
            strip_bom_and_invisible(stdout_raw), max_chars, head_chars, tail_chars
        )
        stderr_clean, stderr_trunc = truncate_text(
            strip_bom_and_invisible(stderr_raw), max_chars, head_chars, tail_chars
        )

        ok = (exit_code == 0) and (not timed_out)
        return {
            "shell": shell,
            "cwd": str(self.sandbox.root),
            "exit_code": exit_code,
            "timed_out": timed_out,
            "stdout_truncated": stdout_trunc,
            "stderr_truncated": stderr_trunc,
            "stdout": stdout_clean,
            "stderr": stderr_clean,
        }, ok