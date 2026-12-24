from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from core.sanitizer import atomic_write_json, safe_read_json, strip_bom_and_invisible

SCHEMA_VERSION = 1
QUEUE_FILENAME = "task_queue.json"
STANDALONE_TASK_NOTE = "Previous task is finished; treat this as a new standalone task."

VALID_STATUSES: tuple[str, ...] = (
    "pending",
    "running",
    "done",
    "paused",
    "failed",
    "skipped",
)
STATUS_LABELS: dict[str, str] = {
    "pending": "Pending",
    "running": "Running",
    "done": "Done",
    "paused": "Paused",
    "failed": "Failed",
    "skipped": "Skipped",
}
MAX_ERROR_CHARS = 500
MAX_SUMMARY_CHARS = 1000


class QueueError(ValueError):
    """Raised when task queue state or operations are invalid."""


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _generate_item_id(existing_ids: set[str]) -> str:
    for _ in range(32):
        candidate = f"q_{uuid.uuid4().hex[:8]}"
        if candidate not in existing_ids:
            return candidate
    return f"q_{uuid.uuid4().hex[:12]}"


def _clean_text(value: Any, *, field_name: str = "task text", allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise QueueError(f"{field_name} must be a string.")
    cleaned = strip_bom_and_invisible(value).strip()
    if not cleaned and not allow_empty:
        raise QueueError(f"{field_name} cannot be empty.")
    return cleaned


def _clean_optional_str(value: Any, *, max_len: int | None = None) -> str | None:
    if value is None:
        return None
    text = strip_bom_and_invisible(str(value)).strip()
    if not text:
        return None
    if max_len is not None and len(text) > max_len:
        return text[:max_len].rstrip()
    return text


def _normalize_shared_settings(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise QueueError("shared_settings must be an object/dict.")
    normalized: dict[str, Any] = {}
    for key in ("workspace", "workflow", "mode", "skill", "use_memory"):
        if key not in raw:
            continue
        val = raw[key]
        if key == "use_memory":
            normalized[key] = None if val is None else bool(val)
        else:
            normalized[key] = _clean_optional_str(val)
    return normalized


@dataclass
class QueueItem:
    id: str
    text: str
    status: str = "pending"
    run_id: str | None = None
    summary: str | None = None
    error: str | None = None
    completed_at: str | None = None

    def __post_init__(self) -> None:
        self.id = _clean_text(self.id, field_name="item id")
        self.text = _clean_text(self.text, field_name="task text")
        status = str(self.status).strip().lower()
        if status not in VALID_STATUSES:
            raise QueueError(
                f"Invalid task status {self.status!r}. Expected one of: {', '.join(VALID_STATUSES)}."
            )
        self.status = status
        self.run_id = _clean_optional_str(self.run_id)
        self.summary = _clean_optional_str(self.summary, max_len=MAX_SUMMARY_CHARS)
        self.error = _clean_optional_str(self.error, max_len=MAX_ERROR_CHARS)
        self.completed_at = _clean_optional_str(self.completed_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "status": self.status,
            "run_id": self.run_id,
            "summary": self.summary,
            "error": self.error,
            "completed_at": self.completed_at,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> QueueItem:
        if not isinstance(raw, dict):
            raise QueueError("Each queue item must be an object/dict.")
        if "id" not in raw or "text" not in raw:
            raise QueueError("Queue item must contain 'id' and 'text'.")
        return cls(
            id=raw["id"],
            text=raw["text"],
            status=raw.get("status", "pending"),
            run_id=raw.get("run_id"),
            summary=raw.get("summary"),
            error=raw.get("error"),
            completed_at=raw.get("completed_at"),
        )


@dataclass
class TaskQueue:
    schema_version: int = SCHEMA_VERSION
    auto_advance: bool = True
    pause_after_current: bool = False
    shared_settings: dict[str, Any] = field(default_factory=dict)
    active_index: int | None = None
    items: list[QueueItem] = field(default_factory=list)

    def __post_init__(self) -> None:
        if int(self.schema_version) != SCHEMA_VERSION:
            raise QueueError(
                f"Unsupported task_queue schema_version: {self.schema_version!r} "
                f"(expected {SCHEMA_VERSION})."
            )
        self.schema_version = SCHEMA_VERSION
        if not isinstance(self.auto_advance, bool):
            raise QueueError("auto_advance must be a boolean.")
        if not isinstance(self.pause_after_current, bool):
            raise QueueError("pause_after_current must be a boolean.")
        self.shared_settings = _normalize_shared_settings(self.shared_settings)
        if not isinstance(self.items, list):
            raise QueueError("items must be a list.")

        seen_ids: set[str] = set()
        validated_items: list[QueueItem] = []
        for item in self.items:
            q_item = item if isinstance(item, QueueItem) else QueueItem.from_dict(item)
            if q_item.id in seen_ids:
                raise QueueError(f"Duplicate queue item id: {q_item.id!r}.")
            seen_ids.add(q_item.id)
            validated_items.append(q_item)
        self.items = validated_items

        if self.active_index is not None:
            if isinstance(self.active_index, bool) or not isinstance(self.active_index, int):
                raise QueueError("active_index must be an int or null.")
            if self.active_index < 0 or self.active_index >= len(self.items):
                raise QueueError(
                    f"active_index {self.active_index} is out of range for {len(self.items)} item(s)."
                )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "auto_advance": self.auto_advance,
            "pause_after_current": self.pause_after_current,
            "shared_settings": dict(self.shared_settings),
            "active_index": self.active_index,
            "items": [item.to_dict() for item in self.items],
        }

    @classmethod
    def from_dict(cls, raw: Any) -> TaskQueue:
        if not isinstance(raw, dict):
            raise QueueError("task_queue.json root must be an object/dict.")
        version = raw.get("schema_version")
        if version is None:
            raise QueueError("Missing 'schema_version' in task_queue.json.")
        return cls(
            schema_version=version,
            auto_advance=raw.get("auto_advance", True),
            pause_after_current=raw.get("pause_after_current", False),
            shared_settings=raw.get("shared_settings", {}),
            active_index=raw.get("active_index"),
            items=raw.get("items", []),
        )


def queue_path(state_dir: Path | str) -> Path:
    return Path(state_dir) / QUEUE_FILENAME


def create_queue(
    items: list[str | QueueItem | dict[str, Any]] | None = None,
    *,
    auto_advance: bool = True,
    pause_after_current: bool = False,
    shared_settings: dict[str, Any] | None = None,
) -> TaskQueue:
    q = TaskQueue(
        schema_version=SCHEMA_VERSION,
        auto_advance=bool(auto_advance),
        pause_after_current=bool(pause_after_current),
        shared_settings=dict(shared_settings or {}),
        active_index=None,
        items=[],
    )
    if items:
        for entry in items:
            if isinstance(entry, str):
                add_item(q, entry)
            elif isinstance(entry, QueueItem):
                if any(it.id == entry.id for it in q.items):
                    raise QueueError(f"Duplicate queue item id: {entry.id!r}.")
                q.items.append(entry)
            elif isinstance(entry, dict):
                item_obj = QueueItem.from_dict(entry)
                if any(it.id == item_obj.id for it in q.items):
                    raise QueueError(f"Duplicate queue item id: {item_obj.id!r}.")
                q.items.append(item_obj)
            else:
                raise QueueError(f"Unsupported queue item entry type: {type(entry).__name__}.")
    return q


def load_queue(state_dir: Path | str, *, path: Path | None = None) -> TaskQueue:
    target = path if path is not None else queue_path(state_dir)
    if not target.exists():
        return create_queue()
    try:
        raw = safe_read_json(target, default=None)
    except Exception as exc:
        raise QueueError(f"Could not read valid JSON from {target}: {exc}") from exc
    if raw is None:
        return create_queue()
    return TaskQueue.from_dict(raw)


def save_queue(state_dir: Path | str, queue: TaskQueue, *, path: Path | None = None) -> Path:
    target = path if path is not None else queue_path(state_dir)
    # Re-validate invariants before persisting atomically.
    validated = TaskQueue.from_dict(queue.to_dict())
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(target, validated.to_dict())
    return target


def clear_queue(
    queue: TaskQueue,
    *,
    completed_only: bool = False,
) -> int:
    if completed_only:
        kept: list[QueueItem] = []
        removed = 0
        new_active: int | None = None
        for idx, item in enumerate(queue.items):
            if item.status in ("done", "skipped"):
                removed += 1
                continue
            if queue.active_index == idx:
                new_active = len(kept)
            kept.append(item)
        queue.items = kept
        queue.active_index = new_active
        if not kept:
            queue.pause_after_current = False
        return removed
    removed = len(queue.items)
    queue.items = []
    queue.active_index = None
    queue.pause_after_current = False
    return removed


def delete_queue_file(state_dir: Path | str, *, path: Path | None = None) -> bool:
    target = path if path is not None else queue_path(state_dir)
    if not target.exists():
        return False
    target.unlink()
    return True


def _resolve_index(queue: TaskQueue, index_or_id: int | str) -> int:
    if isinstance(index_or_id, int) and not isinstance(index_or_id, bool):
        if 0 <= index_or_id < len(queue.items):
            return index_or_id
        raise QueueError(
            f"Queue index {index_or_id} is out of range for {len(queue.items)} item(s)."
        )
    if isinstance(index_or_id, str):
        target_id = index_or_id.strip()
        for idx, item in enumerate(queue.items):
            if item.id == target_id:
                return idx
        raise QueueError(f"Queue item id {index_or_id!r} not found.")
    raise QueueError(f"Invalid item reference: {index_or_id!r}.")


def add_item(
    queue: TaskQueue,
    text: str,
    *,
    item_id: str | None = None,
) -> QueueItem:
    cleaned_text = _clean_text(text, field_name="task text")
    existing_ids = {item.id for item in queue.items}
    if item_id is not None:
        cid = _clean_text(item_id, field_name="item id")
        if cid in existing_ids:
            raise QueueError(f"Duplicate queue item id: {cid!r}.")
    else:
        cid = _generate_item_id(existing_ids)
    item = QueueItem(id=cid, text=cleaned_text, status="pending")
    queue.items.append(item)
    return item


def edit_item(queue: TaskQueue, index_or_id: int | str, new_text: str) -> QueueItem:
    idx = _resolve_index(queue, index_or_id)
    item = queue.items[idx]
    item.text = _clean_text(new_text, field_name="task text")
    return item


def remove_item(queue: TaskQueue, index_or_id: int | str) -> QueueItem:
    idx = _resolve_index(queue, index_or_id)
    removed = queue.items.pop(idx)
    if queue.active_index is not None:
        if queue.active_index == idx:
            queue.active_index = None
        elif queue.active_index > idx:
            queue.active_index -= 1
    return removed


def move_up(queue: TaskQueue, index_or_id: int | str) -> int:
    idx = _resolve_index(queue, index_or_id)
    if idx == 0:
        return 0
    swap = idx - 1
    queue.items[swap], queue.items[idx] = queue.items[idx], queue.items[swap]
    if queue.active_index == idx:
        queue.active_index = swap
    elif queue.active_index == swap:
        queue.active_index = idx
    return swap


def move_down(queue: TaskQueue, index_or_id: int | str) -> int:
    idx = _resolve_index(queue, index_or_id)
    if idx >= len(queue.items) - 1:
        return idx
    swap = idx + 1
    queue.items[swap], queue.items[idx] = queue.items[idx], queue.items[swap]
    if queue.active_index == idx:
        queue.active_index = swap
    elif queue.active_index == swap:
        queue.active_index = idx
    return swap


def next_pending(queue: TaskQueue) -> tuple[int, QueueItem] | None:
    for idx, item in enumerate(queue.items):
        if item.status == "pending":
            return idx, item
    return None


def mark_running(
    queue: TaskQueue,
    index_or_id: int | str,
    *,
    run_id: str | None = None,
) -> QueueItem:
    idx = _resolve_index(queue, index_or_id)
    item = queue.items[idx]
    item.status = "running"
    if run_id is not None:
        item.run_id = _clean_optional_str(run_id)
    item.error = None
    item.completed_at = None
    queue.active_index = idx
    return item


def mark_done(
    queue: TaskQueue,
    index_or_id: int | str,
    *,
    run_id: str | None = None,
    summary: str | None = None,
    completed_at: str | None = None,
) -> QueueItem:
    idx = _resolve_index(queue, index_or_id)
    item = queue.items[idx]
    item.status = "done"
    if run_id is not None:
        item.run_id = _clean_optional_str(run_id)
    item.summary = _clean_optional_str(summary, max_len=MAX_SUMMARY_CHARS)
    item.error = None
    item.completed_at = _clean_optional_str(completed_at) or _now_iso()
    queue.active_index = idx
    return item


def mark_failed(
    queue: TaskQueue,
    index_or_id: int | str,
    *,
    error: str = "",
    run_id: str | None = None,
    completed_at: str | None = None,
) -> QueueItem:
    idx = _resolve_index(queue, index_or_id)
    item = queue.items[idx]
    item.status = "failed"
    if run_id is not None:
        item.run_id = _clean_optional_str(run_id)
    item.error = _clean_optional_str(error, max_len=MAX_ERROR_CHARS) or "Task failed."
    item.completed_at = _clean_optional_str(completed_at) or _now_iso()
    queue.active_index = idx
    return item


def mark_paused(
    queue: TaskQueue,
    index_or_id: int | str,
    *,
    error: str | None = None,
    run_id: str | None = None,
) -> QueueItem:
    idx = _resolve_index(queue, index_or_id)
    item = queue.items[idx]
    item.status = "paused"
    if run_id is not None:
        item.run_id = _clean_optional_str(run_id)
    if error is not None:
        item.error = _clean_optional_str(error, max_len=MAX_ERROR_CHARS)
    queue.active_index = idx
    return item


def mark_skipped(
    queue: TaskQueue,
    index_or_id: int | str,
    *,
    reason: str | None = None,
    completed_at: str | None = None,
) -> QueueItem:
    idx = _resolve_index(queue, index_or_id)
    item = queue.items[idx]
    item.status = "skipped"
    item.error = _clean_optional_str(reason, max_len=MAX_ERROR_CHARS)
    item.completed_at = _clean_optional_str(completed_at) or _now_iso()
    queue.active_index = idx
    return item


def reset_item_for_retry(queue: TaskQueue, index_or_id: int | str) -> QueueItem:
    idx = _resolve_index(queue, index_or_id)
    item = queue.items[idx]
    item.status = "pending"
    item.run_id = None
    item.summary = None
    item.error = None
    item.completed_at = None
    return item


def remaining_pending_count(queue: TaskQueue) -> int:
    return sum(1 for item in queue.items if item.status == "pending")


def format_queue_progress(queue: TaskQueue, current_index: int | None = None) -> str:
    total = len(queue.items)
    if total == 0:
        return "Queue: empty"
    idx = current_index if current_index is not None else queue.active_index
    if idx is None:
        pending = remaining_pending_count(queue)
        return f"Queue: {pending} pending / {total}"
    return f"Task {idx + 1} / {total}"
