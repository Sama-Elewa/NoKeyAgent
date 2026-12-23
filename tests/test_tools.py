from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core.sandbox import WorkspaceSandbox
from core.tools import ToolDispatcher, validate_response_payload


LIMITS = {
    "default_command_timeout_sec": 5,
    "max_command_timeout_sec": 15,
    "max_output_chars": 2000,
    "output_head_chars": 500,
    "output_tail_chars": 1000,
    "max_file_read_lines": 50,
    "max_list_dir_entries": 100,
    "max_list_dir_depth": 4,
    "max_tool_calls_per_turn": 3,
}


class TestToolsAndValidation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.sandbox = WorkspaceSandbox(Path(self._tmp.name) / "ws")
        self.dispatcher = ToolDispatcher(self.sandbox, LIMITS)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_validate_payload_normalizes_and_truncates_thought(self) -> None:
        payload = {
            "protocol_version": 1,
            "thought": "x" * 450,
            "calls": [{"tool": "list_dir"}],
        }
        calls, thought = validate_response_payload(payload, max_calls=5)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["id"], "c1")
        self.assertEqual(calls[0]["args"], {})
        self.assertEqual(len(thought), 300)

    def test_validate_payload_rejects_invalid_shapes(self) -> None:
        bad_payloads = [
            [],
            {"protocol_version": 2, "calls": [{"tool": "list_dir"}]},
            {"protocol_version": 1, "thought": 123, "calls": [{"tool": "list_dir"}]},
            {"protocol_version": 1, "calls": []},
            {"protocol_version": 1, "calls": ["not_a_dict"]},
            {"protocol_version": 1, "calls": [{"tool": "unknown_tool"}]},
            {"protocol_version": 1, "calls": [{"tool": "list_dir", "args": []}]},
        ]
        for p in bad_payloads:
            with self.subTest(payload=p):
                with self.assertRaises(ValueError):
                    validate_response_payload(p, max_calls=5)

    def test_validate_payload_enforces_max_tool_calls_per_turn(self) -> None:
        payload = {
            "protocol_version": 1,
            "calls": [{"tool": "list_dir"} for _ in range(4)],
        }
        with self.assertRaisesRegex(ValueError, "Too many tool calls"):
            validate_response_payload(payload, max_calls=3)

    def test_write_read_replace_list_and_line_endings(self) -> None:
        outcome = self.dispatcher.execute_batch([
            {"id": "c1", "tool": "write_file", "args": {"path": "dir/a.py", "content": "x = 1\ny = 2\n"}},
            {"id": "c2", "tool": "write_file", "args": {"path": "dir/b.bat", "content": "@echo off\necho ok\n"}},
            {"id": "c3", "tool": "replace_in_file", "args": {"path": "dir/a.py", "search": "y = 2", "replace": "y = 3"}},
            {"id": "c4", "tool": "read_file", "args": {"path": "dir/a.py", "start_line": 1, "end_line": 10}},
            {"id": "c5", "tool": "list_dir", "args": {"path": ".", "max_depth": 2}},
        ])
        self.assertTrue(all(r["ok"] for r in outcome.results))
        self.assertIn("y = 3", outcome.results[3]["data"]["content"])
        self.assertNotIn(b"\r", (self.sandbox.root / "dir/a.py").read_bytes())
        self.assertNotIn(b"\n", (self.sandbox.root / "dir/b.bat").read_bytes().replace(b"\r\n", b""))

    def test_replace_in_file_requires_unique_match(self) -> None:
        (self.sandbox.root / "dup.txt").write_text("aa\naa\n", encoding="utf-8")
        out = self.dispatcher.execute_batch([
            {"id": "c1", "tool": "replace_in_file", "args": {"path": "dup.txt", "search": "aa", "replace": "bb"}},
            {"id": "c2", "tool": "replace_in_file", "args": {"path": "dup.txt", "search": "zz", "replace": "bb"}},
        ])
        self.assertFalse(out.results[0]["ok"])
        self.assertFalse(out.results[1]["ok"])

    def test_sandbox_error_flag_and_control_stops(self) -> None:
        out_sb = self.dispatcher.execute_batch([
            {"id": "c1", "tool": "read_file", "args": {"path": "../nope.txt"}},
        ])
        self.assertTrue(out_sb.had_sandbox_error)
        self.assertFalse(out_sb.results[0]["ok"])

        out_ask = self.dispatcher.execute_batch([
            {"id": "c1", "tool": "ask_user", "args": {"question": "Pick?", "options": ["A", "B"]}},
            {"id": "c2", "tool": "list_dir", "args": {}},
        ])
        self.assertEqual(out_ask.control, "ask_user")
        self.assertEqual(len(out_ask.results), 1)

        out_fin = self.dispatcher.execute_batch([
            {"id": "c1", "tool": "finish", "args": {"summary": "All done"}},
            {"id": "c2", "tool": "list_dir", "args": {}},
        ])
        self.assertEqual(out_fin.control, "finish")
        self.assertEqual(len(out_fin.results), 1)

    def test_run_command_success_and_timeout(self) -> None:
        ok_out = self.dispatcher.execute_batch([
            {"id": "c1", "tool": "run_command", "args": {"cmd": "echo hello", "shell": "cmd", "timeout": 5}},
        ])
        self.assertTrue(ok_out.results[0]["ok"])
        self.assertIn("hello", ok_out.results[0]["data"]["stdout"])

        to_out = self.dispatcher.execute_batch([
            {"id": "c1", "tool": "run_command", "args": {"cmd": "ping -n 6 127.0.0.1 >nul", "shell": "cmd", "timeout": 1}},
        ])
        self.assertFalse(to_out.results[0]["ok"])
        self.assertTrue(to_out.results[0]["data"]["timed_out"])
