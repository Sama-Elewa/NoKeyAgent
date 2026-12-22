from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

# Invisible formatting chars (BOM, zero-width, soft hyphen, bidi controls)
_INVISIBLE_RE = re.compile(
    "["
    "\ufeff"
    "\u200b-\u200f"
    "\u202a-\u202e"
    "\u2060-\u2069"
    "\u00ad"
    "]"
)

# Stray ASCII control characters except \t (0x09) and \n (0x0A)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Markdown code fence openers (json-tagged preferred, then untagged)
_FENCE_OPEN_JSON_RE = re.compile(r"```json[ \t]*\r?\n?", re.IGNORECASE)
_FENCE_OPEN_ANY_RE = re.compile(r"```[ \t]*\r?\n?")

# Windows batch extensions that require CRLF line endings
_CRLF_EXTENSIONS = frozenset({".bat", ".cmd"})


def strip_bom_and_invisible(text: str) -> str:
    """Normalize line endings and strip BOM / invisible / stray control chars."""
    if not isinstance(text, str):
        text = str(text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\u00a0", " ")  # non-breaking space -> space
    text = _INVISIBLE_RE.sub("", text)
    text = _CTRL_RE.sub("", text)
    return text


def _extract_balanced_object(text: str) -> str | None:
    """Return the first balanced top-level {...} substring, ignoring strings."""
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    in_str = False
    escape = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : idx + 1]
    return None


def extract_json_text(raw: str) -> str:
    """Sanitize raw copied text and extract JSON from fences or surrounding prose."""
    cleaned = strip_bom_and_invisible(raw).strip()
    if not cleaned:
        return ""

    # Anchor on the fence opener and extract a balanced {...} object so inner ``` inside
    # JSON string literals never truncate the payload.
    for pattern in (_FENCE_OPEN_JSON_RE, _FENCE_OPEN_ANY_RE):
        for match in pattern.finditer(cleaned):
            after = cleaned[match.end():].lstrip()
            if after.startswith("{"):
                balanced = _extract_balanced_object(after)
                if balanced is not None:
                    return balanced.strip()
                return after.split("\n```", 1)[0].strip()

    if cleaned.startswith("{") and cleaned.endswith("}"):
        return cleaned
    balanced = _extract_balanced_object(cleaned)
    return balanced.strip() if balanced else cleaned


def parse_model_json(raw: str) -> Any:
    """Parse model output into Python data, tolerating raw control chars in strings if needed."""
    candidate = extract_json_text(raw)
    if not candidate:
        raise ValueError("Empty response; no JSON found.")
    try:
        return json.loads(candidate, strict=True)
    except json.JSONDecodeError as first_err:
        if "Invalid control character" in first_err.msg:
            return json.loads(candidate, strict=False)
        raise ValueError(f"JSON parse error: {first_err.msg} (line {first_err.lineno}, col {first_err.colno})") from first_err


def truncate_text(text: str, max_chars: int, head_chars: int, tail_chars: int) -> tuple[str, bool]:
    """Keep head and tail of overly large text payloads."""
    if len(text) <= max_chars:
        return text, False
    omitted = len(text) - head_chars - tail_chars
    if omitted <= 0:
        return text[:max_chars], True
    marker = f"\n\n[... {omitted} chars truncated ...]\n\n"
    return text[:head_chars] + marker + text[-tail_chars:], True


def safe_read_text(path: Path, retries: int = 10, delay_sec: float = 0.03) -> str:
    """Read UTF-8 file (stripping BOM/invisible chars), retrying transient Windows locks."""
    last_err: Exception | None = None
    for _ in range(retries):
        try:
            with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as f:
                return strip_bom_and_invisible(f.read())
        except FileNotFoundError:
            raise
        except PermissionError as err:
            last_err = err
            time.sleep(delay_sec)
    if last_err:
        raise last_err
    return ""


def safe_read_json(path: Path, default: Any = None) -> Any:
    """Safely read and decode a JSON file, returning default if missing or empty."""
    if not path.exists():
        return default
    raw = safe_read_text(path).strip()
    if not raw:
        return default
    return json.loads(raw)


def atomic_write_text(
    path: Path,
    text: str,
    retries: int = 12,
    delay_sec: float = 0.03,
    newline: str | None = None,
) -> None:
    """Atomically write clean UTF-8 (no BOM) via .tmp + os.replace.

    Uses CRLF line endings for .bat/.cmd files and LF for everything else
    unless an explicit newline override is supplied.
    """
    clean = strip_bom_and_invisible(text)
    if newline is None:
        newline = "\r\n" if path.suffix.lower() in _CRLF_EXTENSIONS else "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    with tmp_path.open("w", encoding="utf-8", newline=newline) as f:
        f.write(clean)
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
    if last_err:
        raise last_err


def atomic_write_json(path: Path, data: Any) -> None:
    """Atomically write pretty-printed UTF-8 JSON without BOM."""
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    atomic_write_text(path, payload)