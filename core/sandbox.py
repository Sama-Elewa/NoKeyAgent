from __future__ import annotations

import os
from pathlib import Path

_WINDOWS_RESERVED = frozenset(
    {
        "CON", "PRN", "AUX", "NUL",
        "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
        "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
    }
)


class SandboxError(ValueError):
    """Raised when a path escapes the allowed workspace root or is invalid."""


class WorkspaceSandbox:
    """Hard path lock restricting file tools strictly inside root_path."""

    def __init__(self, root_path: Path) -> None:
        self.root = root_path.resolve(strict=False)
        self.root.mkdir(parents=True, exist_ok=True)
        self._root_norm = os.path.normcase(str(self.root))

    def _is_within_root(self, resolved: Path) -> bool:
        cand_norm = os.path.normcase(str(resolved))
        try:
            return os.path.commonpath([self._root_norm, cand_norm]) == self._root_norm
        except ValueError:
            # Different drive letters (e.g., C:\ vs G:\)
            return False

    def resolve_path(self, user_path: str, must_exist: bool = False) -> Path:
        if not isinstance(user_path, str):
            raise SandboxError("Path must be a string.")
        cleaned = user_path.strip()
        if not cleaned:
            raise SandboxError("Path cannot be empty.")
        if "\x00" in cleaned:
            raise SandboxError("Path contains null byte.")

        candidate = Path(cleaned)
        if not candidate.is_absolute():
            candidate = self.root / candidate

        try:
            resolved = candidate.resolve(strict=must_exist)
        except FileNotFoundError as exc:
            raise SandboxError(f"Path does not exist: {user_path}") from exc
        except OSError as exc:
            raise SandboxError(f"Invalid path '{user_path}': {exc}") from exc

        if not self._is_within_root(resolved):
            raise SandboxError(f"Access denied: '{user_path}' resolves outside workspace root.")

        # Block Windows reserved device names on the final component
        leaf = resolved.name
        if leaf:
            stem_upper = leaf.split(".", 1)[0].upper()
            if stem_upper in _WINDOWS_RESERVED:
                raise SandboxError(f"Reserved Windows device name is not allowed: {leaf}")

        return resolved

    def relative_posix(self, resolved: Path) -> str:
        rel = resolved.relative_to(self.root)
        posix = rel.as_posix()
        return posix if posix else "."