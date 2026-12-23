from __future__ import annotations

import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from core import main as core_main
from core.doctor import run_doctor
from core.profiles import (
    ProfileError,
    REQUIRED_PROFILE_KEYS,
    get_profiles_dir,
    load_effective_ahk_config,
    load_profile,
    merge_ahk_config,
    normalize_profile_name,
    validate_profile_data,
)
from core.sanitizer import atomic_write_json, atomic_write_text, safe_read_json
from core.state_machine import AgentStateMachine, State

REPO_ROOT = Path(__file__).resolve().parent.parent


def _valid_profile(overrides: dict | None = None) -> dict:
    data = {
        "name": "gemini_firefox",
        "description": "Test profile",
        "browser": "Mozilla Firefox",
        "site": "Google Gemini",
        "chat_window_title_hint": "Gemini",
        "stop_detect_mode": "match_idle",
        "scroll_end_key": "End",
        "scroll_settle_ms": 1000,
        "copy_mode": "keyboard",
        "copy_focus_key": "Tab",
        "copy_focus_steps": 3,
        "send_method": "enter",
    }
    if overrides:
        data.update(overrides)
    return data


def _build_temp_repo(root: Path, *, settings: dict | None = None, profile: dict | None = None) -> Path:
    for d in ("ahk/profiles", "config", "ipc", "state", "workspace", "logs"):
        (root / d).mkdir(parents=True, exist_ok=True)
    prof_data = _valid_profile() if profile is None else profile
    (root / "ahk" / "profiles" / "gemini_firefox.json").write_text(
        json.dumps(prof_data, indent=2), encoding="utf-8"
    )
    cfg = settings if settings is not None else {
        "paths": {
            "base_dir": ".",
            "workspace_root": "workspace",
            "ipc_dir": "ipc",
            "state_dir": "state",
            "log_file": "logs/agent.log",
        },
        "limits": {
            "max_turns": 10,
            "max_consecutive_errors": 3,
            "max_tool_calls_per_turn": 15,
        },
        "orchestrator": {
            "poll_interval_ms": 50,
            "capture_timeout_sec": 5,
            "needs_attention_failures": 2,
            "auto_exit_on_finish": True,
        },
        "profile": "gemini_firefox",
        "ahk": {
            "poll_interval_ms": 50,
            "quit_ahk_on_finish": False,
        },
    }
    (root / "config" / "settings.json").write_text(
        json.dumps(cfg, indent=2), encoding="utf-8"
    )
    (root / "ipc" / "prompt_init.txt").write_text(
        "Respond with ONLY one valid JSON object inside a ```json fence.", encoding="utf-8"
    )
    return root


def _write_calibration(repo: Path, overrides: dict | None = None, *, age_days: float = 0.0) -> Path:
    cal = {
        "chat_hwnd": 123456,
        "chat_window_title_hint": "My Chat - Google Gemini — Mozilla Firefox",
        "chat_input_x": 900,
        "chat_input_y": 800,
        "stop_btn_x": 1200,
        "stop_btn_y": 800,
        "stop_btn_idle_color": "0x2F2F2F",
        "scroll_click_x": 500,
        "scroll_click_y": 400,
        "copy_btn_x": 0,
        "copy_btn_y": 0,
    }
    if overrides:
        cal.update(overrides)
    cal_path = repo / "state" / "ahk_calibration.json"
    cal_path.write_text(json.dumps(cal), encoding="utf-8")
    if age_days > 0:
        past = time.time() - (age_days * 86400.0)
        os.utime(cal_path, (past, past))
    return cal_path


def _checks_by_name(report) -> dict:
    return {c.name: c for c in report.checks}


class TestBrowserProfiles(unittest.TestCase):
    def test_shipped_gemini_firefox_profile_is_valid(self) -> None:
        prof = load_profile("gemini_firefox", get_profiles_dir(REPO_ROOT))
        for key in REQUIRED_PROFILE_KEYS:
            self.assertIn(key, prof)
        self.assertEqual(prof["copy_mode"], "keyboard")
        self.assertEqual(prof["send_method"], "enter")
        self.assertEqual(prof["stop_detect_mode"], "match_idle")

    def test_override_precedence_defaults_profile_settings_calibration(self) -> None:
        profile_data = _valid_profile({
            "chat_window_title_hint": "Profile Hint",
            "copy_focus_steps": 4,
            "scroll_settle_ms": 1500,
            "send_method": "ctrl_enter",
            "scroll_click_x": 222,
            "scroll_click_y": 333,
        })
        ahk_overrides = {
            "copy_focus_steps": 5,
            "scroll_click_x": 444,
            "scroll_click_y": 555,
        }
        calibration = {
            "chat_window_title_hint": "Calibrated Window Title",
            "chat_input_x": 100,
            "chat_input_y": 200,
            "scroll_click_x": 0,  # should NOT wipe non-zero override
            "scroll_click_y": 666,
        }

        merged = merge_ahk_config(
            profile_data=profile_data,
            ahk_overrides=ahk_overrides,
            calibration=calibration,
        )
        # Metadata keys stripped
        self.assertNotIn("description", merged)
        self.assertNotIn("browser", merged)
        self.assertNotIn("site", merged)
        # Profile overrides default
        self.assertEqual(merged["scroll_settle_ms"], 1500)
        self.assertEqual(merged["send_method"], "ctrl_enter")
        # settings.ahk overrides profile
        self.assertEqual(merged["copy_focus_steps"], 5)
        # calibration overrides profile & settings.ahk
        self.assertEqual(merged["chat_window_title_hint"], "Calibrated Window Title")
        self.assertEqual(merged["chat_input_x"], 100)
        # calibrated 0 preserves non-zero scroll_click_x while non-zero overrides scroll_click_y
        self.assertEqual(merged["scroll_click_x"], 444)
        self.assertEqual(merged["scroll_click_y"], 666)

    def test_load_effective_ahk_config_from_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _build_temp_repo(Path(td))
            _write_calibration(root, {"chat_window_title_hint": "Cal Title", "scroll_click_x": 0})
            settings = json.loads((root / "config" / "settings.json").read_text(encoding="utf-8"))
            settings["ahk"]["copy_focus_steps"] = 6
            settings["ahk"]["scroll_click_x"] = 321
            effective, warnings = load_effective_ahk_config(
                settings,
                root,
                calibration_path=root / "state" / "ahk_calibration.json",
                profiles_dir=root / "ahk" / "profiles",
            )
            self.assertEqual(warnings, [])
            self.assertEqual(effective["send_method"], "enter")  # from profile
            self.assertEqual(effective["copy_focus_steps"], 6)   # from settings.ahk
            self.assertEqual(effective["chat_window_title_hint"], "Cal Title")  # from calibration
            self.assertEqual(effective["scroll_click_x"], 321)   # non-zero preserved over calibrated 0

    def test_profile_validation_and_traversal_guards(self) -> None:
        with self.assertRaises(ProfileError):
            normalize_profile_name("../evil")
        with self.assertRaises(ProfileError):
            normalize_profile_name("sub/profile")
        with self.assertRaises(ProfileError):
            normalize_profile_name("")

        bad_errors = validate_profile_data({
            "chat_window_title_hint": "",
            "stop_detect_mode": "magic",
            "scroll_end_key": "End",
            "scroll_settle_ms": -1,
            "copy_mode": "telepathy",
            "copy_focus_key": "Tab",
            "copy_focus_steps": True,
        })
        self.assertGreaterEqual(len(bad_errors), 5)

        with tempfile.TemporaryDirectory() as td:
            profiles_dir = Path(td)
            (profiles_dir / "broken.json").write_text("{not json", encoding="utf-8")
            with self.assertRaises(ProfileError):
                load_profile("broken", profiles_dir)
            with self.assertRaises(ProfileError):
                load_profile("missing", profiles_dir)


class TestConnectionHealthStates(unittest.TestCase):
    def _make_settings(self, tmp_root: Path, **overrides) -> dict:
        cfg = {
            "paths": {
                "base_dir": str(tmp_root),
                "workspace_root": "workspace",
                "ipc_dir": "ipc",
                "state_dir": "state",
                "log_file": "logs/agent.log",
            },
            "limits": {
                "max_turns": 10,
                "max_consecutive_errors": 3,
                "max_tool_calls_per_turn": 15,
            },
            "orchestrator": {
                "poll_interval_ms": 20,
                "capture_timeout_sec": 1,
                "needs_attention_failures": 2,
                "auto_exit_on_finish": True,
            },
            "profile": "gemini_firefox",
            "ahk": {
                "quit_ahk_on_finish": False,
            },
        }
        cfg.update(overrides)
        return cfg

    def test_uncalibrated_when_missing_or_zero_coords(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            sm = AgentStateMachine(self._make_settings(root))
            self.assertEqual(sm.health, "uncalibrated")
            sm._write_status("notify", "hello", bump_id=True)
            st = safe_read_json(sm.status_path)
            self.assertEqual(st["health"], "uncalibrated")
            self.assertIn("ahk_calibration.json", st["health_detail"])

    def test_ready_busy_window_missing_needs_attention_and_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / "state").mkdir(parents=True, exist_ok=True)
            cal_path = root / "state" / "ahk_calibration.json"
            cal_path.write_text(json.dumps({
                "chat_hwnd": 42,
                "chat_window_title_hint": "Calibrated Gemini",
                "chat_input_x": 500,
                "chat_input_y": 600,
                "stop_btn_x": 700,
                "stop_btn_y": 600,
                "stop_btn_idle_color": "0x222222",
                "scroll_click_x": 300,
                "scroll_click_y": 300,
                "copy_btn_x": 0,
                "copy_btn_y": 0,
            }), encoding="utf-8")
            sm = AgentStateMachine(self._make_settings(root))
            self.assertEqual(sm.health, "ready")
            self.assertEqual(sm.ahk_cfg["chat_window_title_hint"], "Calibrated Gemini")
            self.assertEqual(sm.ahk_cfg["copy_mode"], "keyboard")

            # busy written during _send_and_capture
            seen_busy = []
            def fake_write_busy(orig_write):
                def wrapper(command, message="", bump_id=False, health=None, health_detail=None):
                    cmd_id = orig_write(command, message, bump_id, health, health_detail)
                    if command == "send_and_capture":
                        seen_busy.append(safe_read_json(sm.status_path)["health"])
                        atomic_write_json(sm.status_path, {
                            "state": sm.state.value,
                            "turn": 1,
                            "command": "capture_failed",
                            "command_id": cmd_id,
                            "message": "Chat window not found.",
                            "health": "window_missing",
                            "health_detail": "Target window closed.",
                            "source": "ahk",
                        })
                    return cmd_id
                return wrapper

            sm.session["turn"] = 1
            with patch.object(sm, "_write_status", side_effect=fake_write_busy(sm._write_status)):
                ok, err, override = sm._send_and_capture()
            self.assertFalse(ok)
            self.assertIsNone(override)
            self.assertEqual(seen_busy, ["busy"])
            self.assertEqual(sm.health, "window_missing")
            self.assertEqual(sm._consecutive_capture_failures, 0)

            # Two consecutive copy misses -> needs_attention
            def fail_with_copy_miss(orig_write, msg):
                def wrapper(command, message="", bump_id=False, health=None, health_detail=None):
                    cmd_id = orig_write(command, message, bump_id, health, health_detail)
                    if command == "send_and_capture":
                        atomic_write_json(sm.status_path, {
                            "state": sm.state.value,
                            "turn": 1,
                            "command": "capture_failed",
                            "command_id": cmd_id,
                            "message": msg,
                            "health": "ready",
                            "health_detail": "capture miss",
                            "source": "ahk",
                        })
                    return cmd_id
                return wrapper

            with patch.object(sm, "_write_status", side_effect=fail_with_copy_miss(sm._write_status, "copy miss 1")):
                ok, _, _ = sm._send_and_capture()
            self.assertFalse(ok)
            self.assertEqual(sm._consecutive_capture_failures, 1)
            self.assertEqual(sm.health, "ready")

            with patch.object(sm, "_write_status", side_effect=fail_with_copy_miss(sm._write_status, "copy miss 2")):
                ok, _, _ = sm._send_and_capture()
            self.assertFalse(ok)
            self.assertEqual(sm._consecutive_capture_failures, 2)
            self.assertEqual(sm.health, "needs_attention")

            # Manual capture in enter recovers back to ready and resets failure count
            atomic_write_text(sm.incoming_path, '{"protocol_version": 1, "calls": []}')
            atomic_write_json(sm.ahk_event_path, {"event": "manual_capture"})
            sm.state = State.ENTER
            with patch.object(sm, "_wait_for_trigger", return_value=({"event": "manual_capture"}, None)):
                self.assertEqual(sm._do_enter(), State.PROCESS)
            self.assertEqual(sm.health, "ready")
            self.assertEqual(sm._consecutive_capture_failures, 0)

            # Restart event resets failure counter too
            sm._consecutive_capture_failures = 2
            sm.health = "needs_attention"
            self.assertEqual(sm._handle_global_event({"event": "restart"}), State.ENTER)
            self.assertEqual(sm._consecutive_capture_failures, 0)
            self.assertEqual(sm.health, "ready")


class TestDoctorDiagnostics(unittest.TestCase):
    def test_healthy_temp_repo_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _build_temp_repo(Path(td))
            _write_calibration(root, age_days=2.0)
            report = run_doctor(
                root,
                python_version=(3, 12, 1),
                dep_checker=lambda _: True,
            )
            checks = _checks_by_name(report)
            self.assertEqual(report.exit_code, 0, report.format_report())
            self.assertEqual(report.error_count, 0)
            self.assertEqual(report.warning_count, 0)
            self.assertEqual(checks["active_profile"].status, "ok")
            self.assertEqual(checks["calibration"].status, "ok")

    def test_missing_calibration_warns_with_fix_and_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _build_temp_repo(Path(td))
            report = run_doctor(
                root,
                python_version=(3, 12, 1),
                dep_checker=lambda name: name == "docx",
            )
            checks = _checks_by_name(report)
            self.assertEqual(report.exit_code, 0)
            self.assertEqual(checks["calibration"].status, "warn")
            self.assertIn("Ctrl+Alt+C", checks["calibration"].fix)
            self.assertEqual(checks["optional_deps"].status, "warn")
            self.assertIn("pypdf", checks["optional_deps"].summary)
            self.assertIn("pip install pypdf", checks["optional_deps"].fix)

    def test_stale_and_zero_coords_calibration_warns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _build_temp_repo(Path(td))
            _write_calibration(
                root,
                {"chat_input_x": 0, "chat_input_y": 0, "copy_btn_x": 0, "copy_btn_y": 0},
                age_days=45.0,
            )
            report = run_doctor(root, python_version=(3, 12, 1), dep_checker=lambda _: True)
            checks = _checks_by_name(report)
            self.assertEqual(report.exit_code, 0)
            self.assertEqual(checks["calibration"].status, "warn")
            self.assertIn("chat_input_x/y", checks["calibration"].summary)
            self.assertIn("45.0 days old", checks["calibration"].summary)

    def test_click_mode_zero_copy_coords_warns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _build_temp_repo(
                Path(td),
                profile=_valid_profile({"copy_mode": "click"}),
            )
            _write_calibration(root, {"copy_btn_x": 0, "copy_btn_y": 0})
            report = run_doctor(root, python_version=(3, 12, 1), dep_checker=lambda _: True)
            checks = _checks_by_name(report)
            self.assertEqual(report.exit_code, 0)
            self.assertEqual(checks["calibration"].status, "warn")
            self.assertIn("copy_btn_x/y", checks["calibration"].summary)

    def test_bad_settings_json_fails_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _build_temp_repo(Path(td))
            (root / "config" / "settings.json").write_text("{bad json", encoding="utf-8")
            report = run_doctor(root, python_version=(3, 12, 1), dep_checker=lambda _: True)
            checks = _checks_by_name(report)
            self.assertEqual(report.exit_code, 1)
            self.assertEqual(checks["settings_schema"].status, "error")
            self.assertIn("Fix:", report.format_report())

    def test_bad_calibration_json_and_missing_profile_fail_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _build_temp_repo(Path(td))
            cfg = json.loads((root / "config" / "settings.json").read_text(encoding="utf-8"))
            cfg["profile"] = "nonexistent_browser"
            (root / "config" / "settings.json").write_text(json.dumps(cfg), encoding="utf-8")
            (root / "state" / "ahk_calibration.json").write_text("[not an object", encoding="utf-8")
            report = run_doctor(root, python_version=(3, 12, 1), dep_checker=lambda _: True)
            checks = _checks_by_name(report)
            self.assertEqual(report.exit_code, 1)
            self.assertEqual(checks["active_profile"].status, "error")
            self.assertEqual(checks["calibration"].status, "error")

    def test_empty_prompt_init_and_old_python_fail_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _build_temp_repo(Path(td))
            _write_calibration(root)
            (root / "ipc" / "prompt_init.txt").write_text("   \n", encoding="utf-8")
            report = run_doctor(root, python_version=(3, 9, 18), dep_checker=lambda _: True)
            checks = _checks_by_name(report)
            self.assertEqual(report.exit_code, 1)
            self.assertEqual(checks["python_version"].status, "error")
            self.assertEqual(checks["prompt_init"].status, "error")

    def test_status_health_warning_and_cli_doctor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = _build_temp_repo(Path(td))
            _write_calibration(root)
            (root / "ipc" / "status.json").write_text(
                json.dumps({"health": "needs_attention", "health_detail": "2 copy misses"}),
                encoding="utf-8",
            )
            report = run_doctor(root, python_version=(3, 12, 1), dep_checker=lambda _: True)
            checks = _checks_by_name(report)
            self.assertEqual(report.exit_code, 0)
            self.assertEqual(checks["connection_health"].status, "warn")
            self.assertIn("needs_attention", checks["connection_health"].summary)

        # Test CLI invocation via core.main.main
        out_buf = io.StringIO()
        with redirect_stdout(out_buf):
            rc = core_main.main(["--doctor"])
        self.assertEqual(rc, 0, out_buf.getvalue())
        self.assertIn("NoKeyAgent Doctor Report", out_buf.getvalue())

        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            rc_conflict = core_main.main(["--doctor", "--skill", "folder_brief"])
        self.assertEqual(rc_conflict, 1)
        self.assertIn("cannot be combined", err_buf.getvalue())
