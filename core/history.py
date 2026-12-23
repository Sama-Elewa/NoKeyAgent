from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from core.sandbox import SandboxError, WorkspaceSandbox
from core.sanitizer import atomic_write_json, safe_read_json, strip_bom_and_invisible

SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
DEFAULT_MAX_RUNS_KEPT = 20
MAX_LEDGER_TEXT_CHARS = 300


class BackupError(RuntimeError):
    """Raised when a pre-edit backup snapshot cannot be safely created."""


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def generate_run_id() -> str:
    """Generate a chronologically sortable, collision-resistant run identifier."""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    return f"{stamp}_{uuid.uuid4().hex[:6]}"


def validate_run_id(run_id: str) -> str:
    """Validate run_id so it cannot traverse outside state/backups/ or state/history/."""
    if not isinstance(run_id, str):
        raise ValueError("run_id must be a string.")
    cleaned = run_id.strip()
    if not cleaned or ".." in cleaned or not SAFE_RUN_ID_RE.match(cleaned):
        raise ValueError(f"Invalid run_id: {run_id!r}")
    return cleaned


def _truncate_str(value: Any, max_len: int = MAX_LEDGER_TEXT_CHARS) -> str:
    text = strip_bom_and_invisible(str(value))
    if len(text) <= max_len:
        return text
    omitted = len(text) - max_len
    return f"{text[:max_len]}... (+{omitted} chars)"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_bytes(
    path: Path,
    data: bytes,
    retries: int = 12,
    delay_sec: float = 0.03,
) -> None:
    """Atomically write exact raw bytes via .tmp + os.replace, preserving line endings and BOM."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    try:
        with tmp_path.open("wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        last_err: Exception | None = None
        for _ in range(retries):
            try:
                os.replace(tmp_path, path)
                return
            except PermissionError as err:
                last_err = err
                time.sleep(delay_sec)
        if last_err is not None:
            raise last_err
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _is_within_dir(candidate: Path, root: Path) -> bool:
    try:
        c_norm = os.path.normcase(str(candidate.resolve(strict=False)))
        r_norm = os.path.normcase(str(root.resolve(strict=False)))
        return os.path.commonpath([c_norm, r_norm]) == r_norm
    except ValueError:
        return False


def _append_jsonl(path: Path, entry: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    with path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(line)
        f.flush()


def _read_jsonl_summary(ledger_path: Path) -> dict[str, Any] | None:
    """Extract lightweight run metadata from a JSONL ledger (fallback when backup dir is pruned)."""
    if not ledger_path.exists():
        return None
    info: dict[str, Any] = {
        "run_id": ledger_path.stem,
        "started_at": "",
        "ended_at": "",
        "workspace_root": "",
        "mode": "",
        "status": "unknown",
        "files_created": set(),
        "files_modified": set(),
        "task_preview": "",
    }
    try:
        with ledger_path.open("r", encoding="utf-8", errors="replace") as f:
            for raw_line in f:
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    ev = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue
                ev_type = ev.get("event")
                if ev_type == "run_start":
                    info["started_at"] = str(ev.get("ts", ""))
                    info["workspace_root"] = str(ev.get("workspace_root", ""))
                    info["mode"] = str(ev.get("mode", ""))
                    info["status"] = "running"
                    info["task_preview"] = str(ev.get("task_preview", ""))
                elif ev_type == "tool_call":
                    cp = ev.get("changed_path")
                    ck = ev.get("change_kind")
                    if cp and ck == "created":
                        info["files_created"].add(str(cp))
                    elif cp and ck == "modified" and str(cp) not in info["files_created"]:
                        info["files_modified"].add(str(cp))
                elif ev_type == "run_end":
                    info["ended_at"] = str(ev.get("ts", ""))
                    info["status"] = str(ev.get("status", "completed"))
                elif ev_type == "run_undone":
                    info["status"] = str(ev.get("status", "undone"))
    except OSError:
        return None

    created_count = len(info["files_created"])
    modified_count = len(info["files_modified"])
    return {
        "run_id": info["run_id"],
        "started_at": info["started_at"],
        "ended_at": info["ended_at"],
        "workspace_root": info["workspace_root"],
        "mode": info["mode"],
        "status": info["status"],
        "files_created_count": created_count,
        "files_modified_count": modified_count,
        "files_touched_count": created_count + modified_count,
        "has_backup": False,
        "task_preview": info["task_preview"],
    }


def summarize_tool_args(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """Build a compact, bounded representation of tool arguments for the JSONL ledger."""
    if tool == "write_file":
        content = args.get("content", "")
        content_str = content if isinstance(content, str) else str(content)
        return {
            "path": _truncate_str(args.get("path", ""), 200),
            "lines": len(content_str.split("\n")),
            "bytes": len(content_str.encode("utf-8", errors="replace")),
        }
    if tool == "replace_in_file":
        search = args.get("search", "")
        replace = args.get("replace", "")
        return {
            "path": _truncate_str(args.get("path", ""), 200),
            "search_len": len(search) if isinstance(search, str) else 0,
            "replace_len": len(replace) if isinstance(replace, str) else 0,
        }
    if tool == "run_command":
        return {
            "cmd": _truncate_str(args.get("cmd", ""), MAX_LEDGER_TEXT_CHARS),
            "shell": args.get("shell", "cmd"),
            "timeout": args.get("timeout"),
        }
    if tool == "read_file":
        return {
            "path": _truncate_str(args.get("path", ""), 200),
            "start_line": args.get("start_line"),
            "end_line": args.get("end_line"),
        }
    if tool == "list_dir":
        return {
            "path": _truncate_str(args.get("path", "."), 200),
            "max_depth": args.get("max_depth"),
        }
    if tool == "search_files":
        return {
            "query": _truncate_str(args.get("query", ""), 200),
            "regex": bool(args.get("regex", False)),
            "case_sensitive": bool(args.get("case_sensitive", False)),
            "path": _truncate_str(args.get("path", "."), 200),
            "glob": _truncate_str(args.get("glob", ""), 120) if args.get("glob") else None,
            "max_results": args.get("max_results"),
        }
    if tool == "ask_user":
        return {"question": _truncate_str(args.get("question", ""), MAX_LEDGER_TEXT_CHARS)}
    if tool == "finish":
        return {"summary": _truncate_str(args.get("summary", ""), MAX_LEDGER_TEXT_CHARS)}
    return {"raw": _truncate_str(json.dumps(args, ensure_ascii=False, default=str), MAX_LEDGER_TEXT_CHARS)}


def summarize_tool_output(
    tool: str,
    ok: bool,
    data: dict[str, Any] | None,
    error: str | None,
) -> dict[str, Any]:
    """Build a compact, truncated summary of a tool result for the JSONL ledger."""
    out: dict[str, Any] = {"ok": ok}
    if isinstance(data, dict):
        if tool == "run_command" and "exit_code" in data:
            out["exit_code"] = data.get("exit_code")
            out["timed_out"] = data.get("timed_out")
            if data.get("stdout"):
                out["stdout"] = _truncate_str(data.get("stdout", ""), 200)
            if data.get("stderr"):
                out["stderr"] = _truncate_str(data.get("stderr", ""), 200)
        elif tool == "write_file" and "bytes_written" in data:
            out["path"] = data.get("path")
            out["bytes_written"] = data.get("bytes_written")
            out["lines"] = data.get("lines")
        elif tool == "replace_in_file" and "replaced" in data:
            out["path"] = data.get("path")
            out["lines_before"] = data.get("lines_before")
            out["lines_after"] = data.get("lines_after")
        elif tool == "read_file" and "total_lines" in data:
            out["path"] = data.get("path")
            out["start_line"] = data.get("start_line")
            out["end_line"] = data.get("end_line")
            out["truncated"] = data.get("truncated")
        elif tool == "list_dir" and "count" in data:
            out["path"] = data.get("path")
            out["count"] = data.get("count")
            out["truncated"] = data.get("truncated")
        elif tool == "search_files" and "count" in data:
            out["path"] = data.get("path")
            out["count"] = data.get("count")
            out["truncated"] = data.get("truncated")
            out["files_scanned"] = data.get("files_scanned")
            out["skipped_binary"] = data.get("skipped_binary")
        elif data.get("reason"):
            out["reason"] = _truncate_str(data.get("reason", ""), 200)
    if error:
        out["error"] = _truncate_str(error, 200)
    return out


class RunHistory:
    """Manages per-run pre-edit backups, created-file manifests, JSONL run ledgers, and pruning."""

    def __init__(
        self,
        state_dir: Path,
        max_runs_kept: int = DEFAULT_MAX_RUNS_KEPT,
        run_id: str | None = None,
    ) -> None:
        self.state_dir = Path(state_dir).resolve()
        self.backups_dir = self.state_dir / "backups"
        self.history_dir = self.state_dir / "history"
        self.max_runs_kept = max(0, int(max_runs_kept))
        self.run_id = validate_run_id(run_id) if run_id is not None else generate_run_id()
        self.run_backup_dir = self.backups_dir / self.run_id
        self.manifest_path = self.run_backup_dir / "manifest.json"
        self.ledger_path = self.history_dir / f"{self.run_id}.jsonl"

        self._started = False
        self._ended = False
        self._turn_edit_seq: dict[tuple[int, str], int] = {}
        self.stats: dict[str, int] = {
            "turns_used": 0,
            "commands_run": 0,
            "denials_user": 0,
            "denials_policy": 0,
            "aborts": 0,
            "errors": 0,
        }
        self.manifest: dict[str, Any] = {
            "run_id": self.run_id,
            "started_at": "",
            "ended_at": "",
            "workspace_root": "",
            "mode": "auto",
            "overrides": {},
            "task_preview": "",
            "status": "pending",
            "files": {},
            "stats": dict(self.stats),
        }

    @property
    def is_started(self) -> bool:
        return self._started

    def _save_manifest(self) -> None:
        self.manifest["stats"] = dict(self.stats)
        atomic_write_json(self.manifest_path, self.manifest)

    def start_run(
        self,
        workspace_root: Path | str,
        mode: str,
        overrides: dict[str, str] | None = None,
        task_preview: str = "",
    ) -> None:
        """Initialize backup manifest, JSONL ledger, and prune expired backup directories."""
        if self._started:
            if task_preview and not self.manifest.get("task_preview"):
                self.manifest["task_preview"] = _truncate_str(task_preview, MAX_LEDGER_TEXT_CHARS)
                self._save_manifest()
            return

        now = _now_iso()
        self.manifest.update(
            {
                "started_at": now,
                "workspace_root": str(workspace_root),
                "mode": mode,
                "overrides": dict(overrides or {}),
                "task_preview": _truncate_str(task_preview, MAX_LEDGER_TEXT_CHARS),
                "status": "running",
            }
        )
        self.run_backup_dir.mkdir(parents=True, exist_ok=True)
        self.history_dir.mkdir(parents=True, exist_ok=True)
        self._save_manifest()
        _append_jsonl(
            self.ledger_path,
            {
                "ts": now,
                "event": "run_start",
                "run_id": self.run_id,
                "workspace_root": str(workspace_root),
                "mode": mode,
                "overrides": dict(overrides or {}),
                "task_preview": self.manifest["task_preview"],
            },
        )
        self._started = True
        self.prune_old_backups()

    def ensure_started(
        self,
        workspace_root: Path | str,
        mode: str,
        overrides: dict[str, str] | None = None,
    ) -> None:
        if not self._started:
            self.start_run(workspace_root=workspace_root, mode=mode, overrides=overrides)

    def backup_before_edit(
        self,
        target_path: Path,
        rel_posix: str,
        turn: int,
        workspace_root: Path | str = "",
        mode: str = "auto",
    ) -> str:
        """Save exact pre-edit bytes under state/backups/<run_id>/turn_<N>/. Raises BackupError on failure."""
        try:
            self.ensure_started(workspace_root=workspace_root or str(target_path.parent), mode=mode)
        except OSError as exc:
            raise BackupError(f"Failed to initialize backup directory for '{rel_posix}': {exc}") from exc

        if not target_path.exists() or not target_path.is_file():
            raise BackupError(f"Cannot back up missing or non-file path '{rel_posix}'.")

        turn_num = max(0, int(turn))
        seq_key = (turn_num, rel_posix)
        seq = self._turn_edit_seq.get(seq_key, 0) + 1
        self._turn_edit_seq[seq_key] = seq

        rel_parts = [p for p in rel_posix.replace("\\", "/").split("/") if p and p != "."]
        if not rel_parts or any(p == ".." for p in rel_parts):
            raise BackupError(f"Invalid relative path for backup: {rel_posix!r}")

        if seq == 1:
            backup_rel_parts = [f"turn_{turn_num}", *rel_parts]
        else:
            leaf = Path(rel_parts[-1])
            alt_name = f"{leaf.stem}.edit{seq}{leaf.suffix}"
            backup_rel_parts = [f"turn_{turn_num}", *rel_parts[:-1], alt_name]

        backup_rel_posix = "/".join(backup_rel_parts)
        backup_path = self.run_backup_dir.joinpath(*backup_rel_parts)
        if not _is_within_dir(backup_path, self.run_backup_dir):
            raise BackupError(f"Computed backup path escapes run backup directory: {backup_rel_posix}")

        try:
            raw_bytes = target_path.read_bytes()
            sha_before = _sha256_bytes(raw_bytes)
            _atomic_write_bytes(backup_path, raw_bytes)
        except OSError as exc:
            raise BackupError(f"Failed to back up '{rel_posix}' before edit: {exc}") from exc

        files = self.manifest["files"]
        if rel_posix not in files:
            files[rel_posix] = {
                "action": "modified",
                "first_turn": turn_num,
                "last_turn": turn_num,
                "backup_rel": backup_rel_posix,
                "sha256_before": sha_before,
                "size_before": len(raw_bytes),
                "sha256_after": None,
                "size_after": None,
                "snapshots": [
                    {"turn": turn_num, "backup_rel": backup_rel_posix, "sha256": sha_before}
                ],
            }
        else:
            entry = files[rel_posix]
            entry["last_turn"] = turn_num
            entry.setdefault("snapshots", []).append(
                {"turn": turn_num, "backup_rel": backup_rel_posix, "sha256": sha_before}
            )

        try:
            self._save_manifest()
        except OSError as exc:
            raise BackupError(f"Failed to update backup manifest for '{rel_posix}': {exc}") from exc

        return backup_rel_posix

    def record_file_written(
        self,
        target_path: Path,
        rel_posix: str,
        turn: int,
        existed_before: bool,
        workspace_root: Path | str = "",
        mode: str = "auto",
    ) -> str:
        """Record the post-write hash of a created or modified file in manifest.json."""
        self.ensure_started(workspace_root=workspace_root or str(target_path.parent), mode=mode)
        turn_num = max(0, int(turn))
        raw_bytes = target_path.read_bytes()
        sha_after = _sha256_bytes(raw_bytes)

        files = self.manifest["files"]
        if rel_posix not in files:
            files[rel_posix] = {
                "action": "created" if not existed_before else "modified",
                "first_turn": turn_num,
                "last_turn": turn_num,
                "backup_rel": None,
                "sha256_before": None,
                "size_before": None,
                "sha256_after": sha_after,
                "size_after": len(raw_bytes),
                "snapshots": [],
            }
        else:
            entry = files[rel_posix]
            entry["last_turn"] = turn_num
            entry["sha256_after"] = sha_after
            entry["size_after"] = len(raw_bytes)

        self._save_manifest()
        return str(files[rel_posix]["action"])

    def record_tool_call(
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
        workspace_root: Path | str = "",
        mode: str = "auto",
    ) -> None:
        """Append a bounded tool_call record to the run JSONL ledger and update counters."""
        self.ensure_started(workspace_root=workspace_root, mode=mode)
        turn_num = max(0, int(turn))
        self.stats["turns_used"] = max(self.stats["turns_used"], turn_num)

        if permission_decision == "deny_user":
            self.stats["denials_user"] += 1
        elif permission_decision == "deny_policy":
            self.stats["denials_policy"] += 1
        elif permission_decision == "abort":
            self.stats["aborts"] += 1
        else:
            if tool == "run_command":
                self.stats["commands_run"] += 1
            if not ok:
                self.stats["errors"] += 1

        entry = {
            "ts": _now_iso(),
            "event": "tool_call",
            "run_id": self.run_id,
            "turn": turn_num,
            "call_id": call_id,
            "tool": tool,
            "args": summarize_tool_args(tool, args),
            "permission_decision": permission_decision,
            "ok": ok,
            "changed_path": changed_path,
            "change_kind": change_kind,
            "output": summarize_tool_output(tool, ok, data, error),
        }
        try:
            _append_jsonl(self.ledger_path, entry)
        except OSError:
            pass

    def record_error_event(self, turn: int, error_type: str, message: str) -> None:
        """Record a non-tool error (such as a protocol error) in counters and ledger."""
        turn_num = max(0, int(turn))
        self.stats["turns_used"] = max(self.stats["turns_used"], turn_num)
        self.stats["errors"] += 1
        if not self._started:
            return
        try:
            _append_jsonl(
                self.ledger_path,
                {
                    "ts": _now_iso(),
                    "event": "error",
                    "run_id": self.run_id,
                    "turn": turn_num,
                    "error_type": error_type,
                    "message": _truncate_str(message, MAX_LEDGER_TEXT_CHARS),
                },
            )
        except OSError:
            pass

    def get_summary(
        self,
        *,
        turns_used: int | None = None,
        status: str | None = None,
        mode: str | None = None,
    ) -> dict[str, Any]:
        files = self.manifest.get("files", {})
        files_created = sorted(p for p, info in files.items() if info.get("action") == "created")
        files_modified = sorted(p for p, info in files.items() if info.get("action") == "modified")
        changed_any = bool(files_created or files_modified)
        turns = turns_used if turns_used is not None else self.stats["turns_used"]
        active_mode = mode if mode is not None else str(self.manifest.get("mode", "auto"))
        active_status = status if status is not None else str(self.manifest.get("status", "completed"))
        denials_user = int(self.stats["denials_user"])
        denials_policy = int(self.stats["denials_policy"])
        return {
            "run_id": self.run_id,
            "mode": active_mode,
            "status": active_status,
            "workspace_root": str(self.manifest.get("workspace_root", "")),
            "turns_used": max(0, int(turns)),
            "files_created": files_created,
            "files_modified": files_modified,
            "files_created_count": len(files_created),
            "files_modified_count": len(files_modified),
            "commands_run": int(self.stats["commands_run"]),
            "denials": denials_user + denials_policy,
            "denials_user": denials_user,
            "denials_policy": denials_policy,
            "aborts": int(self.stats["aborts"]),
            "errors": int(self.stats["errors"]),
            "undo_command": f"python core\\main.py --undo-run {self.run_id}" if changed_any else "",
        }

    def end_run(
        self,
        *,
        status: str = "completed",
        turns_used: int | None = None,
        mode: str | None = None,
        finish_summary: str = "",
    ) -> dict[str, Any]:
        """Finalize run manifest and ledger with summary counts."""
        summary = self.get_summary(turns_used=turns_used, status=status, mode=mode)
        if not self._started:
            return summary

        now = _now_iso()
        self.manifest["ended_at"] = now
        self.manifest["status"] = status
        self.manifest["summary"] = summary
        if finish_summary:
            self.manifest["finish_summary"] = _truncate_str(finish_summary, MAX_LEDGER_TEXT_CHARS)
        try:
            self._save_manifest()
        except OSError:
            pass
        if not self._ended:
            try:
                _append_jsonl(
                    self.ledger_path,
                    {
                        "ts": now,
                        "event": "run_end",
                        "run_id": self.run_id,
                        "status": status,
                        "summary": summary,
                        "finish_summary": _truncate_str(finish_summary, MAX_LEDGER_TEXT_CHARS),
                    },
                )
            except OSError:
                pass
            self._ended = True
        return summary

    def prune_old_backups(self, max_runs_kept: int | None = None) -> list[str]:
        """Remove oldest backup folders under state/backups/ beyond max_runs_kept."""
        limit = self.max_runs_kept if max_runs_kept is None else max(0, int(max_runs_kept))
        if not self.backups_dir.exists():
            return []

        candidates: list[tuple[str, float, str, Path]] = []
        for child in self.backups_dir.iterdir():
            if not child.is_dir():
                continue
            started_at = ""
            manifest_file = child / "manifest.json"
            try:
                loaded = safe_read_json(manifest_file, default=None)
                if isinstance(loaded, dict):
                    started_at = str(loaded.get("started_at", ""))
            except Exception:
                started_at = ""
            try:
                mtime = child.stat().st_mtime
            except OSError:
                mtime = 0.0
            candidates.append((started_at, mtime, child.name, child))

        if len(candidates) <= limit:
            return []

        candidates.sort(key=lambda item: (item[0], item[1], item[2]))
        to_remove = len(candidates) - limit
        removed: list[str] = []

        for _, _, name, folder in candidates:
            if to_remove <= 0:
                break
            if folder.resolve() == self.run_backup_dir.resolve() and self._started and not self._ended:
                continue
            try:
                shutil.rmtree(folder)
                removed.append(name)
                to_remove -= 1
            except OSError:
                continue
        return removed


def list_runs(state_dir: Path, limit: int = 50) -> list[dict[str, Any]]:
    """Return recent runs from state/backups/ and state/history/, newest first."""
    root = Path(state_dir).resolve()
    backups_dir = root / "backups"
    history_dir = root / "history"
    runs_by_id: dict[str, dict[str, Any]] = {}

    if backups_dir.exists():
        for child in backups_dir.iterdir():
            if not child.is_dir():
                continue
            manifest_file = child / "manifest.json"
            try:
                data = safe_read_json(manifest_file, default=None)
            except Exception:
                data = None
            if not isinstance(data, dict):
                continue
            files = data.get("files", {})
            if not isinstance(files, dict):
                files = {}
            created_count = sum(1 for v in files.values() if isinstance(v, dict) and v.get("action") == "created")
            modified_count = sum(1 for v in files.values() if isinstance(v, dict) and v.get("action") == "modified")
            rid = str(data.get("run_id") or child.name)
            runs_by_id[rid] = {
                "run_id": rid,
                "started_at": str(data.get("started_at", "")),
                "ended_at": str(data.get("ended_at", "")),
                "workspace_root": str(data.get("workspace_root", "")),
                "mode": str(data.get("mode", "")),
                "status": str(data.get("status", "unknown")),
                "files_created_count": created_count,
                "files_modified_count": modified_count,
                "files_touched_count": created_count + modified_count,
                "has_backup": True,
                "task_preview": str(data.get("task_preview", "")),
            }

    if history_dir.exists():
        for ledger in history_dir.glob("*.jsonl"):
            if ledger.stem in runs_by_id:
                continue
            fallback = _read_jsonl_summary(ledger)
            if fallback is not None:
                runs_by_id[fallback["run_id"]] = fallback

    ordered = sorted(
        runs_by_id.values(),
        key=lambda r: (r.get("started_at", ""), r.get("run_id", "")),
        reverse=True,
    )
    return ordered[: max(0, int(limit))]


def find_last_modifying_run(state_dir: Path) -> str | None:
    """Return the most recent run_id with backup data that touched files and is not yet undone."""
    for run in list_runs(state_dir, limit=1000):
        if (
            run.get("has_backup")
            and int(run.get("files_touched_count", 0)) > 0
            and run.get("status") != "undone"
        ):
            return str(run["run_id"])
    return None


def undo_run(
    state_dir: Path,
    run_id: str,
    *,
    dry_run: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Restore modified files from backup and safely delete unmodified newly created files."""
    valid_id = validate_run_id(run_id)
    root = Path(state_dir).resolve()
    run_backup_dir = root / "backups" / valid_id
    if not _is_within_dir(run_backup_dir, root / "backups"):
        raise ValueError(f"Invalid run backup path for run_id: {run_id!r}")
    manifest_path = run_backup_dir / "manifest.json"
    if not manifest_path.exists():
        return {
            "ok": False,
            "run_id": valid_id,
            "dry_run": dry_run,
            "error": f"No backup manifest found for run '{valid_id}' (missing or pruned).",
            "restored": [],
            "deleted": [],
            "would_restore": [],
            "would_delete": [],
            "skipped_modified": [],
            "already_missing": [],
            "warnings": [],
            "errors": [],
        }

    try:
        manifest = safe_read_json(manifest_path, default=None)
    except Exception as exc:
        return {
            "ok": False,
            "run_id": valid_id,
            "dry_run": dry_run,
            "error": f"Failed to read manifest for run '{valid_id}': {exc}",
            "restored": [],
            "deleted": [],
            "would_restore": [],
            "would_delete": [],
            "skipped_modified": [],
            "already_missing": [],
            "warnings": [],
            "errors": [],
        }
    if not isinstance(manifest, dict):
        return {
            "ok": False,
            "run_id": valid_id,
            "dry_run": dry_run,
            "error": f"Manifest for run '{valid_id}' is not a valid JSON object.",
            "restored": [],
            "deleted": [],
            "would_restore": [],
            "would_delete": [],
            "skipped_modified": [],
            "already_missing": [],
            "warnings": [],
            "errors": [],
        }

    if manifest.get("status") == "undone":
        return {
            "ok": False,
            "run_id": valid_id,
            "dry_run": dry_run,
            "error": f"Run '{valid_id}' has already been undone.",
            "restored": [],
            "deleted": [],
            "would_restore": [],
            "would_delete": [],
            "skipped_modified": [],
            "already_missing": [],
            "warnings": [],
            "errors": [],
        }

    workspace_str = str(manifest.get("workspace_root", "")).strip()
    if not workspace_str:
        return {
            "ok": False,
            "run_id": valid_id,
            "dry_run": dry_run,
            "error": f"Manifest for run '{valid_id}' is missing workspace_root.",
            "restored": [],
            "deleted": [],
            "would_restore": [],
            "would_delete": [],
            "skipped_modified": [],
            "already_missing": [],
            "warnings": [],
            "errors": [],
        }

    sandbox = WorkspaceSandbox(Path(workspace_str))
    files = manifest.get("files", {})
    if not isinstance(files, dict):
        files = {}

    restored: list[str] = []
    deleted: list[str] = []
    would_restore: list[str] = []
    would_delete: list[str] = []
    skipped_modified: list[str] = []
    already_missing: list[str] = []
    warnings: list[str] = []
    errors: list[str] = []

    for rel_posix in sorted(files.keys()):
        entry = files[rel_posix]
        if not isinstance(entry, dict):
            continue
        action = entry.get("action")
        try:
            target = sandbox.resolve_path(rel_posix, must_exist=False)
        except SandboxError as exc:
            errors.append(f"Unsafe target path '{rel_posix}': {exc}")
            continue

        if target == sandbox.root:
            errors.append(f"Refusing to touch workspace root for '{rel_posix}'.")
            continue

        if action == "created":
            if not target.exists():
                already_missing.append(rel_posix)
                continue
            if target.is_dir():
                errors.append(f"Expected file but found directory: '{rel_posix}'.")
                continue
            expected_hash = entry.get("sha256_after")
            try:
                current_hash = _sha256_file(target)
            except OSError as exc:
                errors.append(f"Failed to hash '{rel_posix}': {exc}")
                continue
            if expected_hash and current_hash != expected_hash and not force:
                skipped_modified.append(rel_posix)
                warnings.append(
                    f"Skipped deleting '{rel_posix}': modified after creation (re-run with --force to delete)."
                )
                continue
            if dry_run:
                would_delete.append(rel_posix)
            else:
                try:
                    target.unlink()
                    deleted.append(rel_posix)
                except OSError as exc:
                    errors.append(f"Failed to delete '{rel_posix}': {exc}")

        elif action == "modified":
            backup_rel = entry.get("backup_rel")
            if not isinstance(backup_rel, str) or not backup_rel:
                errors.append(f"Missing backup reference for '{rel_posix}'.")
                continue
            backup_path = run_backup_dir.joinpath(*backup_rel.split("/"))
            if not _is_within_dir(backup_path, run_backup_dir) or not backup_path.is_file():
                errors.append(f"Backup file missing for '{rel_posix}': {backup_rel}")
                continue
            if target.exists() and target.is_file():
                expected_hash = entry.get("sha256_after")
                try:
                    if expected_hash and _sha256_file(target) != expected_hash:
                        warnings.append(
                            f"Warning: '{rel_posix}' was modified after this run; restoring pre-run backup overwrites those changes."
                        )
                except OSError:
                    pass
            if dry_run:
                would_restore.append(rel_posix)
            else:
                try:
                    raw_bytes = backup_path.read_bytes()
                    _atomic_write_bytes(target, raw_bytes)
                    restored.append(rel_posix)
                except OSError as exc:
                    errors.append(f"Failed to restore '{rel_posix}': {exc}")
        else:
            warnings.append(f"Unknown manifest action {action!r} for '{rel_posix}'; skipped.")

    if not dry_run:
        new_status = "undone" if (not errors and not skipped_modified) else "partially_undone"
        if restored or deleted or (not errors and not skipped_modified):
            manifest["status"] = new_status
            manifest["undone_at"] = _now_iso()
            try:
                atomic_write_json(manifest_path, manifest)
            except OSError as exc:
                errors.append(f"Failed to update manifest status: {exc}")
            ledger_path = root / "history" / f"{valid_id}.jsonl"
            try:
                _append_jsonl(
                    ledger_path,
                    {
                        "ts": _now_iso(),
                        "event": "run_undone",
                        "run_id": valid_id,
                        "status": new_status,
                        "restored": restored,
                        "deleted": deleted,
                        "skipped_modified": skipped_modified,
                        "warnings": warnings,
                        "errors": errors,
                    },
                )
            except OSError:
                pass

    return {
        "ok": len(errors) == 0,
        "run_id": valid_id,
        "workspace_root": workspace_str,
        "dry_run": dry_run,
        "restored": restored,
        "deleted": deleted,
        "would_restore": would_restore,
        "would_delete": would_delete,
        "skipped_modified": skipped_modified,
        "already_missing": already_missing,
        "warnings": warnings,
        "errors": errors,
    }


def format_run_summary(summary: dict[str, Any]) -> str:
    """Format a concise end-of-run summary block for terminal output and logs."""
    lines = [
        "=== RUN SUMMARY ===",
        f"Run ID:         {summary.get('run_id', '')}",
        f"Mode:           {summary.get('mode', '')}",
        f"Status:         {summary.get('status', '')}",
        f"Turns used:     {summary.get('turns_used', 0)}",
        f"Files created:  {summary.get('files_created_count', 0)}",
        f"Files modified: {summary.get('files_modified_count', 0)}",
        f"Commands run:   {summary.get('commands_run', 0)}",
        f"Denials:        {summary.get('denials', 0)} (user: {summary.get('denials_user', 0)}, policy: {summary.get('denials_policy', 0)})",
        f"Errors:         {summary.get('errors', 0)}",
    ]
    undo_cmd = str(summary.get("undo_command", "")).strip()
    if undo_cmd:
        lines.append(f"Undo command:   {undo_cmd}")
    lines.append("===================")
    return "\n".join(lines)


def format_runs_table(runs: list[dict[str, Any]]) -> str:
    """Format recent runs for --list-runs CLI output."""
    if not runs:
        return "No runs recorded yet."
    lines = [
        f"{'RUN ID':<28} {'DATE':<19} {'MODE':<10} {'FILES':<12} {'STATUS':<18} WORKSPACE",
        "-" * 112,
    ]
    for run in runs:
        rid = str(run.get("run_id", ""))
        started = str(run.get("started_at", "")).replace("T", " ")[:19] or "-"
        mode = str(run.get("mode", "")) or "-"
        touched = int(run.get("files_touched_count", 0))
        created = int(run.get("files_created_count", 0))
        modified = int(run.get("files_modified_count", 0))
        files_str = f"{touched} (+{created}/~{modified})"
        status = str(run.get("status", "unknown"))
        if not run.get("has_backup") and status not in ("undone",):
            status = f"{status} (pruned)"
        ws = str(run.get("workspace_root", ""))
        lines.append(f"{rid:<28} {started:<19} {mode:<10} {files_str:<12} {status:<18} {ws}")
    return "\n".join(lines)
