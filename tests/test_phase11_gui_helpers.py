from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from core.gui import (
    GuiController,
    build_calibration_guide_text,
    build_ui_navigation_guide_text,
    format_calibration_badge,
    format_copy_step_label,
    format_model_choice_label,
    format_test_copy_result,
    slugify_step_id,
)


class TestPhase11GuiHelpers(unittest.TestCase):
    def test_slugify_step_id_handles_collisions(self) -> None:
        self.assertEqual(slugify_step_id("Scroll to bottom button"), "scroll_to_bottom_button")
        self.assertEqual(slugify_step_id("Copy!", {"copy"}), "copy_2")
        self.assertEqual(slugify_step_id("   "), "click_point")

    def test_format_copy_step_label(self) -> None:
        self.assertEqual(
            format_copy_step_label({"type": "click_point", "label": "Copy button"}, index=1),
            '1. Click point: "Copy button"',
        )
        self.assertEqual(
            format_copy_step_label({"type": "wait", "duration_ms": 1500}, index=2),
            "2. Wait 1500 ms",
        )
        self.assertEqual(
            format_copy_step_label(
                {"type": "key_repeat", "modifiers": ["shift"], "key": "Tab", "count": 3, "step_delay_ms": 120},
                index=3,
            ),
            "3. Key repeat: Shift+Tab x3 (120ms)",
        )
        self.assertEqual(
            format_copy_step_label({"type": "hotkey", "modifiers": ["ctrl", "shift"], "key": "c"}, index=4),
            "4. Hotkey: Ctrl+Shift+C",
        )

    def test_format_model_choice_label(self) -> None:
        self.assertEqual(
            format_model_choice_label({"model_id": "gemini", "display_name": "Gemini", "is_builtin": True}),
            "Gemini [gemini] (built-in)",
        )
        self.assertEqual(
            format_model_choice_label(
                {"model_id": "gemini", "display_name": "Gemini", "is_builtin": True, "has_user_override": True}
            ),
            "Gemini [gemini] (built-in, modified)",
        )
        self.assertEqual(
            format_model_choice_label({"model_id": "my_bot", "display_name": "My Bot", "is_builtin": False}),
            "My Bot [my_bot] (custom)",
        )

    def test_format_calibration_badge(self) -> None:
        txt, bg, _fg = format_calibration_badge(
            {"calibrated": True, "completeness": {"completed_steps": 4, "total_steps": 4, "missing_labels": []}}
        )
        self.assertEqual((txt, bg), ("Ready (4/4)", "#1e7e34"))

        txt2, bg2, _ = format_calibration_badge(
            {"calibrated": False, "completeness": {"completed_steps": 2, "total_steps": 3, "missing_labels": ["Copy"]}}
        )
        self.assertIn("missing: Copy", txt2)
        self.assertEqual(bg2, "#c77700")

        txt3, bg3, _ = format_calibration_badge({"calibrated": True}, health="window_missing")
        self.assertEqual((txt3, bg3), ("Window Missing", "#c82333"))

    def test_guides_and_test_copy_formatters(self) -> None:
        guide = build_calibration_guide_text(
            {"completeness": {"total_steps": 3}, "click_points": [{"id": "copy_btn", "label": "Copy button"}]}
        )
        self.assertIn("Step 3/3 (Copy button)", guide)
        self.assertIn("automatically triggers the run", guide)
        self.assertIn("Shift+Tab", build_ui_navigation_guide_text())

        ok, ok_msg = format_test_copy_result({"ok": True, "char_count": 12, "preview": "hello world"})
        self.assertTrue(ok)
        self.assertIn("12 chars", ok_msg)

        fail, fail_msg = format_test_copy_result({"ok": False, "error": "timeout"})
        self.assertFalse(fail)
        self.assertIn("timeout", fail_msg)
        self.assertIn("Hint:", fail_msg)

    def test_persist_active_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            settings = {
                "paths": {
                    "base_dir": str(repo),
                    "workspace_root": str(repo / "workspace"),
                    "ipc_dir": str(repo / "ipc"),
                    "state_dir": str(repo / "state"),
                    "log_file": str(repo / "state" / "agent.log"),
                },
                "limits": {},
                "orchestrator": {},
                "ahk": {},
                "profile": "gemini",
            }
            ctrl = GuiController(settings, repo_root=repo)
            out_path = ctrl.persist_active_model("duck_ai")
            self.assertEqual(out_path.resolve(), (repo / "config" / "settings.json").resolve())
            saved = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["profile"], "duck_ai")
