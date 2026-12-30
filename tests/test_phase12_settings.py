from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from core.doctor import _check_active_profile, _check_calibration, run_doctor
from core.gui import (
    DEFAULT_EDITABLE_SETTINGS,
    SETTINGS_ACTION_TOOLS,
    build_settings_update,
    load_settings_from_disk,
    reset_settings_to_defaults,
    save_settings_atomic,
)
from core.profiles import DEFAULT_AHK_CONFIG, merge_ahk_config


REPO_ROOT = Path(__file__).resolve().parent.parent


def _valid_form_values() -> dict:
    return {
        "permissions": {
            "preset": "guarded",
            "overrides": {t: "Inherit" for t in SETTINGS_ACTION_TOOLS},
        },
        "limits": {k: str(v) for k, v in DEFAULT_EDITABLE_SETTINGS["limits"].items()},
        "memory": {
            "use_memory": False,
            "max_chars": "2000",
        },
        "history": {"max_runs_kept": "20"},
        "orchestrator": {
            "poll_interval_ms": "250",
            "capture_timeout_sec": "240",
            "needs_attention_failures": "2",
            "auto_exit_on_finish": True,
        },
        "ahk": {
            k: (v if k == "quit_ahk_on_finish" else str(v))
            for k, v in DEFAULT_EDITABLE_SETTINGS["ahk"].items()
        },
        "enter": {
            "keyword_regex": DEFAULT_EDITABLE_SETTINGS["enter"]["keyword_regex"],
            "capture_selection": False,
        },
    }


class TestPhase12SettingsEditor(unittest.TestCase):
    def test_load_save_preserves_unknown_keys(self) -> None:
        base = {
            "paths": {
                "base_dir": ".",
                "workspace_root": "workspace",
                "ipc_dir": "ipc",
                "state_dir": "state",
                "log_file": "logs/agent.log",
            },
            "profile": "gemini",
            "custom_top_level": {"keep": True, "count": 7},
            "limits": {"custom_limit": 99},
        }
        form = _valid_form_values()
        form["limits"]["max_turns"] = "40"
        updated = build_settings_update(base, form)
        self.assertEqual(updated["custom_top_level"], {"keep": True, "count": 7})
        self.assertEqual(updated["limits"]["custom_limit"], 99)
        self.assertEqual(updated["limits"]["max_turns"], 40)
        self.assertEqual(updated["profile"], "gemini")

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "config" / "settings.json"
            save_settings_atomic(p, updated)
            reloaded = load_settings_from_disk(p)
            self.assertEqual(reloaded["custom_top_level"], {"keep": True, "count": 7})
            self.assertEqual(reloaded["limits"]["max_turns"], 40)

    def test_validation_rejects_invalid_regex(self) -> None:
        form = _valid_form_values()
        form["enter"]["keyword_regex"] = "[unclosed"
        with self.assertRaises(ValueError) as ctx:
            build_settings_update({}, form)
        self.assertIn("regex", str(ctx.exception).lower())

    def test_validation_rejects_negative_counts(self) -> None:
        form = _valid_form_values()
        form["limits"]["max_turns"] = "-1"
        with self.assertRaises(ValueError):
            build_settings_update({}, form)

        form2 = _valid_form_values()
        form2["history"]["max_runs_kept"] = "0"
        with self.assertRaises(ValueError):
            build_settings_update({}, form2)

    def test_validation_rejects_default_timeout_gt_max(self) -> None:
        form = _valid_form_values()
        form["limits"]["default_command_timeout_sec"] = "150"
        form["limits"]["max_command_timeout_sec"] = "120"
        with self.assertRaises(ValueError) as ctx:
            build_settings_update({}, form)
        self.assertIn("less than or equal", str(ctx.exception).lower())

    def test_permission_override_round_trip_and_inherit_removes_key(self) -> None:
        base = {"permissions": {"preset": "auto", "overrides": {"run_command": "deny"}}}
        form = _valid_form_values()
        form["permissions"]["overrides"]["write_file"] = "Ask"
        form["permissions"]["overrides"]["run_command"] = "Inherit"
        updated = build_settings_update(base, form)
        self.assertEqual(updated["permissions"]["preset"], "guarded")
        self.assertEqual(updated["permissions"]["overrides"], {"write_file": "ask"})
        self.assertNotIn("run_command", updated["permissions"]["overrides"])

    def test_reset_to_defaults_preserves_profile_paths_and_unknown(self) -> None:
        existing = {
            "paths": {"base_dir": ".", "workspace_root": "workspace"},
            "profile": "chatgpt",
            "custom_flag": "keep_me",
            "permissions": {"preset": "read_only", "overrides": {"read_file": "deny"}},
            "limits": {"max_turns": 99},
            "ahk": {"chat_hwnd": 12345, "copy_retries": 9},
        }
        reset = reset_settings_to_defaults(existing, active_model_id="chatgpt")
        self.assertEqual(reset["profile"], "chatgpt")
        self.assertEqual(reset["paths"], existing["paths"])
        self.assertEqual(reset["custom_flag"], "keep_me")
        self.assertEqual(reset["permissions"]["preset"], "auto")
        self.assertEqual(reset["permissions"]["overrides"], {})
        self.assertEqual(reset["limits"]["max_turns"], 25)
        self.assertEqual(reset["ahk"]["chat_hwnd"], 12345)
        self.assertEqual(reset["ahk"]["copy_retries"], 3)


class TestPhase12DoctorAndLauncher(unittest.TestCase):
    def test_doctor_active_profile_invalid_copy_steps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            model_dir = root / "state" / "models"
            model_dir.mkdir(parents=True)
            (root / "ahk" / "profiles").mkdir(parents=True)
            bad_model = {
                "model_id": "bad_model",
                "display_name": "Bad Model",
                "stop_detect_mode": "match_idle",
                "send_method": "enter",
                "copy_steps": [{"type": "bogus_step"}],
            }
            (model_dir / "bad_model.json").write_text(json.dumps(bad_model), encoding="utf-8")
            check, _ = _check_active_profile(
                root,
                {"profile": "bad_model"},
                state_dir=root / "state",
            )
            self.assertEqual(check.status, "error")

    def test_doctor_calibration_reports_missing_click_point_label(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            cal_dir = state_dir / "calibrations"
            cal_dir.mkdir(parents=True)
            cal_path = cal_dir / "chatgpt.json"
            cal_path.write_text(
                json.dumps(
                    {
                        "chat_hwnd": 111,
                        "chat_input_x": 100,
                        "chat_input_y": 200,
                        "stop_btn_x": 300,
                        "stop_btn_y": 400,
                        "step_coords": {},
                    }
                ),
                encoding="utf-8",
            )
            model_data = {
                "copy_mode": "click",
                "copy_steps": [
                    {"type": "click_point", "id": "scroll_btn", "label": "Scroll to bottom"},
                    {"type": "click_point", "id": "copy_btn", "label": "Copy button"},
                ],
            }
            eff = merge_ahk_config(profile_data=model_data, defaults=DEFAULT_AHK_CONFIG)
            check = _check_calibration(
                state_dir,
                eff,
                model_data=model_data,
                model_id="chatgpt",
                now_ts=time.time(),
                max_age_days=30.0,
            )
            self.assertEqual(check.status, "warn")
            self.assertIn("Scroll to bottom", check.summary)
            self.assertIn("Copy button", check.summary)

    def test_doctor_passes_on_repo_snapshot(self) -> None:
        report = run_doctor(REPO_ROOT)
        self.assertEqual(report.exit_code, 0)

    def test_launch_agent_bat_usage_lines_consistent(self) -> None:
        bat_path = REPO_ROOT / "launch_agent.bat"
        text = bat_path.read_text(encoding="utf-8")
        usage_lines = [line.strip() for line in text.splitlines() if "echo Usage:" in line]
        self.assertGreaterEqual(len(usage_lines), 8)
        expected = (
            'echo Usage: launch_agent.bat [--fresh] [--gui] [--workspace "C:\\path\\to\\folder"] '
            '[--mode auto^|guarded^|read_only] [--workflow ask^|plan^|do] [--skill ^<name^>] '
            '[--model ^<id^>] [--use-memory^|--no-memory] [--run-routine ^<name^>] [--list-skills]'
        )
        for line in usage_lines:
            self.assertEqual(line, expected)


class TestPhase12RuntimeExportAndFixedDelay(unittest.TestCase):
    def test_fixed_delay_ms_round_trips_in_build_settings_update(self) -> None:
        form = _valid_form_values()
        form["ahk"]["fixed_delay_ms"] = "7500"
        updated = build_settings_update({}, form)
        self.assertEqual(updated["ahk"]["fixed_delay_ms"], 7500)

    def test_calibration_tip_ms_defaults_and_round_trips(self) -> None:
        from core.profiles import export_runtime_config

        self.assertEqual(DEFAULT_AHK_CONFIG["calibration_tip_ms"], 20)
        self.assertEqual(DEFAULT_EDITABLE_SETTINGS["ahk"]["calibration_tip_ms"], 20)
        form = _valid_form_values()
        form["ahk"]["calibration_tip_ms"] = "250"
        updated = build_settings_update({}, form)
        self.assertEqual(updated["ahk"]["calibration_tip_ms"], 250)
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir(parents=True)
            out_path = export_runtime_config(
                {"profile": "gemini", "ahk": {"calibration_tip_ms": 20}},
                REPO_ROOT,
                state_dir=state_dir,
                gui_mode=True,
                suppress_tooltips=True,
            )
            data = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(data["ahk"]["calibration_tip_ms"], 20)

    def test_export_runtime_config_includes_gui_mode_and_suppress_tooltips(self) -> None:
        from core.profiles import export_runtime_config

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            state_dir.mkdir(parents=True)
            out_path = export_runtime_config(
                {"profile": "gemini", "ahk": {"fixed_delay_ms": 5000}},
                REPO_ROOT,
                state_dir=state_dir,
                gui_mode=True,
                suppress_tooltips=True,
            )
            data = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertTrue(data["gui_mode"])
            self.assertTrue(data["suppress_tooltips"])
            self.assertEqual(data["ahk"]["fixed_delay_ms"], 5000)

    def test_reset_settings_preserves_read_only_paths(self) -> None:
        existing = {
            "paths": {
                "base_dir": ".",
                "workspace_root": "workspace",
                "ipc_dir": "ipc",
                "state_dir": "state",
                "log_file": "logs/agent.log",
            },
            "profile": "gemini",
        }
        reset = reset_settings_to_defaults(existing, active_model_id="gemini")
        self.assertEqual(reset["paths"], existing["paths"])


if __name__ == "__main__":
    unittest.main()
