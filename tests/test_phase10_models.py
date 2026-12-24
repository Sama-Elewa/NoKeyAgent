from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from core.main import build_arg_parser
from core.profiles import (
    ProfileError,
    calibration_completeness,
    default_new_model_template,
    delete_or_reset_model,
    export_runtime_config,
    extract_click_points,
    format_ahk_send_string,
    format_copy_steps_summary,
    list_models,
    load_model,
    normalize_copy_steps,
    resolve_calibration_path,
    save_user_model,
    synthesize_legacy_copy_steps,
    validate_copy_steps,
)
from core.routines import Routine, load_routine, save_routine

REPO_ROOT = Path(__file__).resolve().parent.parent
PROFILES_DIR = REPO_ROOT / "ahk" / "profiles"


class TestPhase10Models(unittest.TestCase):
    def test_builtin_templates_and_legacy_alias_load(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty_state = Path(tmp) / "state"
            empty_state.mkdir(parents=True)
            expected = ("gemini", "gemini_click", "chatgpt", "copilot", "duck_ai", "gemini_firefox")
            for mid in expected:
                model = load_model(mid, repo_root=REPO_ROOT, state_dir=empty_state)
                self.assertTrue(model["is_builtin"], f"{mid} should be builtin")
                self.assertFalse(model["has_user_override"])
                self.assertIsInstance(model["copy_steps"], list)
                self.assertGreaterEqual(len(model["copy_steps"]), 1)
                self.assertTrue(format_copy_steps_summary(model["copy_steps"]))

            gemini = load_model("gemini", repo_root=REPO_ROOT, state_dir=empty_state)
            legacy = load_model("gemini_firefox", repo_root=REPO_ROOT, state_dir=empty_state)
            self.assertEqual(legacy["copy_steps"], gemini["copy_steps"])

            gemini_click = load_model("gemini_click", repo_root=REPO_ROOT, state_dir=empty_state)
            self.assertEqual(len(extract_click_points(gemini_click["copy_steps"])), 2)

            duck = load_model("duck_ai", repo_root=REPO_ROOT, state_dir=empty_state)
            self.assertTrue(duck["focus_input_before_copy"])
            self.assertEqual(format_ahk_send_string(duck["copy_steps"][0]), "^+c")

    def test_default_new_model_template_uses_three_step_click_flow(self) -> None:
        tpl = default_new_model_template("my_custom", "My Custom", "Custom Chat")
        self.assertEqual(validate_copy_steps(tpl["copy_steps"]), [])
        cps = extract_click_points(tpl["copy_steps"])
        self.assertEqual([c["id"] for c in cps], ["scroll_bottom", "copy_button"])
        self.assertEqual(tpl["copy_steps"][1], {"type": "wait", "duration_ms": 2000})

    def test_copy_steps_validation_and_normalization(self) -> None:
        # Uppercase hotkey key is rejected so AHK Send never adds implicit Shift
        upper_errors = validate_copy_steps([{"type": "hotkey", "modifiers": ["ctrl", "shift"], "key": "C"}])
        self.assertTrue(any("uppercase" in e.lower() for e in upper_errors))

        steps = [
            {"type": "click_point", "id": "scroll_bottom", "label": "Scroll to bottom button"},
            {"type": "wait", "duration_ms": 500},
            {"type": "key_repeat", "modifiers": ["shift"], "key": "Tab", "count": 3, "step_delay_ms": 120},
            {"type": "hotkey", "modifiers": ["ctrl", "shift"], "key": "c"},
        ]
        errors = validate_copy_steps(steps)
        self.assertEqual(errors, [])
        normalized = normalize_copy_steps(steps)
        self.assertEqual(normalized[3]["key"], "c")
        self.assertEqual(format_ahk_send_string(normalized[2]), "+{Tab}")
        self.assertEqual(format_ahk_send_string(normalized[3]), "^+c")

        # Duplicate click_point id
        dup_errors = validate_copy_steps([
            {"type": "click_point", "id": "copy_btn", "label": "Copy 1"},
            {"type": "click_point", "id": "copy_btn", "label": "Copy 2"},
        ])
        self.assertTrue(any("duplicate" in e.lower() for e in dup_errors))

        # Invalid modifier and key
        bad_mod = validate_copy_steps([{"type": "hotkey", "modifiers": ["win"], "key": "c"}])
        self.assertTrue(bad_mod)
        bad_type = validate_copy_steps([{"type": "shell", "cmd": "whoami"}])
        self.assertTrue(bad_type)

    def test_synthesize_legacy_copy_steps(self) -> None:
        kb = synthesize_legacy_copy_steps({
            "copy_mode": "keyboard",
            "copy_focus_key": "+{Tab}",
            "copy_focus_steps": 3,
            "copy_activate_key": "{Enter}",
        })
        self.assertEqual(len(kb), 2)
        self.assertEqual(kb[0]["type"], "key_repeat")
        self.assertEqual(kb[1]["type"], "hotkey")

        clk = synthesize_legacy_copy_steps({"copy_mode": "click", "copy_btn_x": 100, "copy_btn_y": 200})
        self.assertEqual(clk[0]["type"], "click_point")
        self.assertEqual(clk[0]["id"], "copy_button")

    def test_user_model_override_save_and_reset_vs_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir(parents=True)

            # Override a built-in model
            override = load_model("gemini", repo_root=REPO_ROOT, state_dir=state_dir)
            override["display_name"] = "Gemini Override"
            save_user_model("gemini", override, state_dir=state_dir)

            loaded = load_model("gemini", repo_root=REPO_ROOT, state_dir=state_dir)
            self.assertTrue(loaded["is_builtin"])
            self.assertTrue(loaded["has_user_override"])
            self.assertEqual(loaded["display_name"], "Gemini Override")

            res = delete_or_reset_model("gemini", state_dir=state_dir, profiles_dir=PROFILES_DIR)
            self.assertEqual(res["action"], "reset")
            self.assertTrue(res["removed"])

            reverted = load_model("gemini", repo_root=REPO_ROOT, state_dir=state_dir)
            self.assertFalse(reverted["has_user_override"])

            # Create and delete custom model
            custom = default_new_model_template("my_local_ai", "My Local AI", "Local")
            save_user_model("my_local_ai", custom, state_dir=state_dir)
            ids = [m["model_id"] for m in list_models(repo_root=REPO_ROOT, state_dir=state_dir)]
            self.assertIn("my_local_ai", ids)

            del_res = delete_or_reset_model("my_local_ai", state_dir=state_dir, profiles_dir=PROFILES_DIR)
            self.assertEqual(del_res["action"], "deleted")
            self.assertTrue(del_res["removed"])
            with self.assertRaises(ProfileError):
                load_model("my_local_ai", repo_root=REPO_ROOT, state_dir=state_dir)

    def test_per_model_calibration_resolution_and_completeness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir(parents=True)

            legacy_cal = state_dir / "ahk_calibration.json"
            legacy_cal.write_text(
                json.dumps({
                    "chat_input_x": 100,
                    "chat_input_y": 200,
                    "stop_btn_x": 300,
                    "stop_btn_y": 400,
                }),
                encoding="utf-8",
            )
            self.assertEqual(resolve_calibration_path(state_dir, "gemini"), legacy_cal)
            self.assertEqual(resolve_calibration_path(state_dir, "gemini_firefox"), legacy_cal)
            self.assertEqual(
                resolve_calibration_path(state_dir, "gemini", for_write=True).resolve(),
                (state_dir / "calibrations" / "gemini.json").resolve(),
            )
            self.assertEqual(
                resolve_calibration_path(state_dir, "chatgpt").resolve(),
                (state_dir / "calibrations" / "chatgpt.json").resolve(),
            )

            chatgpt = load_model("chatgpt", repo_root=REPO_ROOT, state_dir=state_dir)
            incomplete = calibration_completeness(chatgpt, {
                "chat_input_x": 10,
                "chat_input_y": 20,
                "stop_btn_x": 30,
                "stop_btn_y": 40,
                "step_coords": {"scroll_bottom": {"x": 50, "y": 60}},
            })
            self.assertFalse(incomplete["complete"])
            self.assertEqual(incomplete["missing_step_ids"], ["copy_button"])

            complete = calibration_completeness(chatgpt, {
                "chat_input_x": 10,
                "chat_input_y": 20,
                "stop_btn_x": 30,
                "stop_btn_y": 40,
                "step_coords": {
                    "scroll_bottom": {"x": 50, "y": 60},
                    "copy_button": {"x": 70, "y": 80},
                },
            })
            self.assertTrue(complete["complete"])
            self.assertEqual(complete["total_steps"], 4)

    def test_routine_model_field_and_cli_arg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            rt = Routine(
                name="daily_check",
                workspace=str(Path(tmp) / "ws"),
                workflow="ask",
                preset="read_only",
                skill=None,
                task_template="Summarize status.",
                model="chatgpt",
            )
            save_routine(state_dir, rt)
            loaded = load_routine(state_dir, "daily_check")
            self.assertEqual(loaded.model, "chatgpt")

        parser = build_arg_parser()
        args = parser.parse_args(["--model", "duck_ai", "--run-routine", "daily_check"])
        self.assertEqual(args.model, "duck_ai")

    def test_export_runtime_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir(parents=True)
            out = export_runtime_config(
                {"profile": "gemini"},
                REPO_ROOT,
                state_dir=state_dir,
                model_id="duck_ai",
            )
            self.assertTrue(out.is_file())
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(data["model_id"], "duck_ai")
            self.assertTrue(data["focus_input_before_copy"])
            self.assertEqual(data["copy_steps"][0]["type"], "hotkey")
            self.assertTrue(data["calibration_write_path"].endswith("duck_ai.json"))


if __name__ == "__main__":
    unittest.main()
