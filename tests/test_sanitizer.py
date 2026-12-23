from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core.sanitizer import (
    atomic_write_text,
    extract_json_text,
    parse_model_json,
    safe_read_json,
    strip_bom_and_invisible,
    truncate_text,
)


class TestSanitizer(unittest.TestCase):
    def test_strip_bom_invisible_and_crlf(self) -> None:
        raw = "\ufeffa\u200bb\u202ec\u00add\u00a0e\x01\r\nf\rg\th"
        self.assertEqual(strip_bom_and_invisible(raw), "abcd e\nf\ng\th")

    def test_extract_json_with_inner_triple_backticks(self) -> None:
        raw = (
            "Here is the result:\n"
            "```json\n"
            "{\n"
            '  "protocol_version": 1,\n'
            '  "calls": [{"id": "c1", "tool": "write_file", "args": {"path": "README.md", "content": "```python\\nprint(1)\\n```"}}]\n'
            "}\n"
            "```\n"
            "Done."
        )
        parsed = parse_model_json(raw)
        self.assertEqual(parsed["protocol_version"], 1)
        self.assertIn("```python", parsed["calls"][0]["args"]["content"])

    def test_extract_json_prefers_json_fence_over_untagged(self) -> None:
        raw = (
            "```\n{\"wrong\": true}\n```\n"
            "```json\n{\"right\": true}\n```\n"
        )
        self.assertEqual(parse_model_json(raw), {"right": True})

    def test_extract_json_balanced_braces_in_prose(self) -> None:
        raw = 'Note: {"note": "brace } inside string", "ok": true} trailing prose.'
        extracted = extract_json_text(raw)
        self.assertEqual(parse_model_json(extracted), {"note": "brace } inside string", "ok": True})

    def test_parse_model_json_errors_and_control_char_fallback(self) -> None:
        with self.assertRaises(ValueError):
            parse_model_json("   ")
        with self.assertRaises(ValueError):
            parse_model_json("```json\n{bad}\n```")
        parsed = parse_model_json('{"a": "line1\nline2"}')
        self.assertEqual(parsed["a"], "line1\nline2")

    def test_truncate_text_head_and_tail(self) -> None:
        text = "H" * 20 + "M" * 60 + "T" * 30
        out, truncated = truncate_text(text, max_chars=50, head_chars=15, tail_chars=20)
        self.assertTrue(truncated)
        self.assertTrue(out.startswith("H" * 15))
        self.assertTrue(out.endswith("T" * 20))
        self.assertIn("chars truncated", out)

    def test_atomic_write_line_endings_and_no_bom(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for name in ("run.bat", "helper.cmd"):
                target = base / name
                atomic_write_text(target, "@echo off\necho hi\n")
                raw = target.read_bytes()
                self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
                no_crlf = raw.replace(b"\r\n", b"")
                self.assertNotIn(b"\n", no_crlf)
                self.assertNotIn(b"\r", no_crlf)

            for name in ("script.py", "notes.txt"):
                target = base / name
                atomic_write_text(target, "line1\r\nline2\r\n")
                raw = target.read_bytes()
                self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
                self.assertNotIn(b"\r", raw)
                self.assertEqual(raw, b"line1\nline2\n")

    def test_safe_read_json_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "data.json"
            self.assertEqual(safe_read_json(p, default={"d": 1}), {"d": 1})
            p.write_text("   ", encoding="utf-8")
            self.assertEqual(safe_read_json(p, default=None), None)
            p.write_text('{"k": 2}', encoding="utf-8-sig")
            self.assertEqual(safe_read_json(p), {"k": 2})
