from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from core.sandbox import SandboxError, WorkspaceSandbox


class TestWorkspaceSandbox(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.root = self.base / "ws"
        self.sibling = self.base / "ws_evil"
        self.sibling.mkdir(parents=True, exist_ok=True)
        (self.sibling / "secret.txt").write_text("nope", encoding="utf-8")
        self.sandbox = WorkspaceSandbox(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_allows_nested_relative_paths(self) -> None:
        p = self.sandbox.resolve_path("sub/dir/file.txt", must_exist=False)
        self.assertEqual(self.sandbox.relative_posix(p), "sub/dir/file.txt")
        self.assertEqual(self.sandbox.relative_posix(self.sandbox.root), ".")

    def test_blocks_parent_traversal(self) -> None:
        for bad in ("../outside.txt", "sub/../../outside.txt", "..\\ws_evil\\secret.txt"):
            with self.subTest(path=bad):
                with self.assertRaises(SandboxError):
                    self.sandbox.resolve_path(bad)

    def test_blocks_absolute_escape(self) -> None:
        outside = self.base / "outside.txt"
        with self.assertRaises(SandboxError):
            self.sandbox.resolve_path(str(outside))

    def test_blocks_sibling_prefix_collision(self) -> None:
        evil_file = self.sibling / "secret.txt"
        with self.assertRaises(SandboxError):
            self.sandbox.resolve_path(str(evil_file))
        with self.assertRaises(SandboxError):
            self.sandbox.resolve_path("../ws_evil/secret.txt")

    def test_blocks_windows_reserved_device_names(self) -> None:
        for name in ("CON", "PRN", "AUX", "NUL", "COM1", "LPT9", "con.txt", "sub/NUL.log"):
            with self.subTest(name=name):
                with self.assertRaises(SandboxError):
                    self.sandbox.resolve_path(name)

    def test_blocks_invalid_inputs_and_null_byte(self) -> None:
        for bad in ("", "   ", "ok\x00bad.txt"):
            with self.subTest(path=bad):
                with self.assertRaises(SandboxError):
                    self.sandbox.resolve_path(bad)
        with self.assertRaises(SandboxError):
            self.sandbox.resolve_path(None)  # type: ignore[arg-type]

    def test_must_exist_raises_sandbox_error(self) -> None:
        with self.assertRaises(SandboxError):
            self.sandbox.resolve_path("missing.txt", must_exist=True)

    def test_blocks_symlink_escape(self) -> None:
        link_path = self.root / "escape_link"
        try:
            os.symlink(self.sibling, link_path, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"Symlinks unavailable in this environment: {exc}")
        with self.assertRaises(SandboxError):
            self.sandbox.resolve_path("escape_link/secret.txt", must_exist=True)
