from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import main as cli_main
from core.gui import (
    GuiController,
    classify_step_update,
    effective_mode_label,
    format_skill_permissions,
    format_undo_preview_text,
)
from core.permissions import PermissionGate, PermissionPreview, normalize_approval_response
from core.skills import Skill
from core.state_machine import AgentStateMachine, State


def _make_settings(base: Path, *, poll_ms: int = 20) -> dict:
    return {
        "paths": {
            "base_dir": str(base),
            "workspace_root": "workspace",
            "ipc_dir": "ipc",
            "state_dir": "state",
            "log_file": "logs/agent.log",
        },
        "limits": {
            "max_turns": 10,
            "max_consecutive_errors": 3,
            "default_command_timeout_sec": 5,
            "max_command_timeout_sec": 10,
            "max_output_chars": 4000,
            "output_head_chars": 1500,
            "output_tail_chars": 1500,
            "max_file_read_lines": 200,
            "max_list_dir_entries": 100,
            "max_list_dir_depth": 4,
            "max_tool_calls_per_turn": 10,
        },
        "permissions": {"preset": "guarded", "overrides": {}},
        "history": {"max_runs_kept": 10},
        "orchestrator": {
            "poll_interval_ms": poll_ms,
            "capture_timeout_sec": 2,
            "needs_attention_failures": 2,
            "auto_exit_on_finish": True,
        },
        "ahk": {"quit_ahk_on_finish": False},
    }


class TestPermissionCallbacks(unittest.TestCase):
    def test_normalize_approval_response_formats(self) -> None:
        self.assertEqual(normalize_approval_response("approve_once"), ("approve_once", ""))
        self.assertEqual(normalize_approval_response(("deny", "  too risky ")), ("deny", "too risky"))
        self.assertEqual(
            normalize_approval_response({"decision": "ALLOW_SESSION", "reason": ""}),
            ("allow_session", ""),
        )
        action, reason = normalize_approval_response(("bogus", "x"))
        self.assertEqual(action, "abort")
        self.assertIn("Unrecognized", reason)
        action2, _ = normalize_approval_response(123)
        self.assertEqual(action2, "abort")

    def test_callback_approve_allow_session_deny_abort(self) -> None:
        seen: list[PermissionPreview] = []
        responses = iter(
            [
                "approve_once",
                "allow_session",
                ("deny", "No shell command"),
                ("abort", "User stopped"),
            ]
        )

        def cb(preview: PermissionPreview):
            seen.append(preview)
            return next(responses)

        gate = PermissionGate(preset="guarded", on_approval_request=cb)
        preview_write = PermissionPreview("write_file", "write a.txt", "full diff")
        preview_cmd = PermissionPreview("run_command", "echo hi", "echo hi")

        d1 = gate.check_and_prompt("write_file", {"path": "a.txt"}, preview=preview_write)
        self.assertTrue(d1.allowed)
        self.assertNotIn("write_file", gate.session_allow)

        d2 = gate.check_and_prompt("write_file", {"path": "b.txt"}, preview=preview_write)
        self.assertTrue(d2.allowed)
        self.assertIn("write_file", gate.session_allow)

        # Third write_file skips callback because of session_allow
        d3 = gate.check_and_prompt("write_file", {"path": "c.txt"}, preview=preview_write)
        self.assertTrue(d3.allowed)
        self.assertEqual(len(seen), 2)

        d4 = gate.check_and_prompt("run_command", {"cmd": "echo hi"}, preview=preview_cmd)
        self.assertEqual(d4.decision, "deny_user")
        self.assertEqual(d4.reason, "No shell command")

        d5 = gate.check_and_prompt("run_command", {"cmd": "echo bye"}, preview=preview_cmd)
        self.assertEqual(d5.decision, "abort")
        self.assertEqual(d5.reason, "User stopped")

    def test_callback_exception_aborts_cleanly(self) -> None:
        def boom(_preview: PermissionPreview):
            raise RuntimeError("UI crashed")

        gate = PermissionGate(preset="guarded", on_approval_request=boom)
        dec = gate.check_and_prompt("write_file", {"path": "x.txt"})
        self.assertEqual(dec.decision, "abort")
        self.assertIn("UI crashed", dec.reason)

    def test_cli_fallback_unchanged_without_callback(self) -> None:
        answers = iter(["n", "skip it"])
        printed: list[str] = []
        gate = PermissionGate(
            preset="guarded",
            input_fn=lambda _p: next(answers),
            output_fn=printed.append,
        )
        dec = gate.check_and_prompt("write_file", {"path": "x.txt"})
        self.assertEqual(dec.decision, "deny_user")
        self.assertEqual(dec.reason, "skip it")
        self.assertTrue(any("PERMISSION REQUIRED" in line for line in printed))


class TestStateMachineCallbacksAndStop(unittest.TestCase):
    def test_callbacks_and_stop_event_exit_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            (base / "workspace").mkdir()
            (base / "ipc").mkdir()
            (base / "ipc" / "prompt_init.txt").write_text("SYS {{WORKFLOW_ADDENDUM}}", encoding="utf-8")
            settings = _make_settings(base, poll_ms=10)

            statuses: list[tuple[str, str, str, int]] = []
            logs: list[tuple[str, str]] = []
            finished: list[dict] = []
            stop_ev = threading.Event()

            machine = AgentStateMachine(
                settings,
                on_status_change=lambda s, h, m, t: statuses.append((s, h, m, t)),
                on_log=lambda lvl, msg: logs.append((lvl, msg)),
                on_finish=lambda summary: finished.append(summary),
                stop_event=stop_ev,
            )

            t = threading.Thread(target=machine.run, daemon=True)
            t.start()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not statuses:
                time.sleep(0.01)
            machine.request_stop("Unit test stop.")
            t.join(timeout=2.0)
            self.assertFalse(t.is_alive())
            self.assertEqual(machine.state, State.EXIT)
            self.assertTrue(statuses)
            self.assertTrue(any(s == "enter" for s, *_ in statuses))
            self.assertTrue(any(s == "exit" for s, *_ in statuses))
            self.assertTrue(any("Unit test stop." in msg for _, msg in logs))
            self.assertEqual(len(finished), 1)
            self.assertEqual(finished[0]["status"], "aborted")

    def test_plan_approval_callback_transitions_and_preserves_hook(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            (base / "workspace").mkdir()
            (base / "ipc").mkdir()
            settings = _make_settings(base, poll_ms=10)

            seen_previews: list[PermissionPreview] = []
            responses = iter([("deny", "Add tests"), ("approve_once", "")])

            def approve_cb(preview: PermissionPreview):
                seen_previews.append(preview)
                return next(responses)

            machine = AgentStateMachine(
                settings,
                workflow_override="plan",
                mode_override="guarded",
                on_approval_request=approve_cb,
            )
            self.assertIs(machine.permission_gate._on_approval_request, approve_cb)

            with mock.patch.object(machine, "_send_and_capture", return_value=(True, "", None)):
                s1 = machine._handle_plan_approval([], "Step 1", ["Approve plan", "Revise plan"], 10)
                self.assertEqual(s1, State.PROCESS)
                self.assertEqual(machine.workflow, "plan")
                self.assertEqual(machine.permission_gate.preset, "read_only")
                payload1 = json.loads(machine.outgoing_path.read_text(encoding="utf-8"))
                self.assertFalse(payload1["plan_approved"])
                self.assertEqual(payload1["answer"], "Add tests")

                s2 = machine._handle_plan_approval([], "Step 1 + tests", ["Approve plan"], 10)
                self.assertEqual(s2, State.PROCESS)
                self.assertEqual(machine.workflow, "do")
                self.assertEqual(machine.permission_gate.preset, "guarded")
                self.assertIs(machine.permission_gate._on_approval_request, approve_cb)
                payload2 = json.loads(machine.outgoing_path.read_text(encoding="utf-8"))
                self.assertTrue(payload2["plan_approved"])

            self.assertEqual(len(seen_previews), 2)
            self.assertEqual(seen_previews[0].tool, "approve_plan")

    def test_plan_approval_callback_abort_exits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            (base / "workspace").mkdir()
            (base / "ipc").mkdir()
            settings = _make_settings(base, poll_ms=10)

            machine = AgentStateMachine(
                settings,
                workflow_override="plan",
                on_approval_request=lambda _p: ("abort", "Nope"),
            )
            next_state = machine._handle_plan_approval([], "Plan?", [], 10)
            self.assertEqual(next_state, State.EXIT)
            self.assertEqual(machine._run_status, "aborted")
            self.assertEqual(machine._finish_summary, "Nope")


class TestGuiControllerHeadless(unittest.TestCase):
    def test_queue_routing_and_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            (base / "workspace").mkdir()
            settings = _make_settings(base)
            ctrl = GuiController(settings, repo_root=base)

            ctrl.on_status_change("ready", "ready", "Waiting", 2)
            ctrl.on_log("INFO", "Executing 1 tool call(s)...")
            ctrl.on_finish({"status": "completed", "turns_used": 2})

            events = ctrl.drain_events()
            self.assertEqual([e["type"] for e in events], ["status", "log", "finish"])
            self.assertEqual(events[0]["turn"], 2)
            self.assertEqual(events[1]["level"], "INFO")
            self.assertEqual(events[2]["summary"]["status"], "completed")
            self.assertEqual(ctrl.drain_events(), [])

            self.assertEqual(
                classify_step_update("INFO", "Executing 2 tool call(s)..."),
                "Executing 2 tool call(s)...",
            )
            self.assertIsNone(classify_step_update("INFO", "ordinary message"))
            self.assertIn("read_only", effective_mode_label("ask", "auto"))
            self.assertIn("read_only -> guarded", effective_mode_label("plan", "guarded"))

            fake_skill = Skill(
                name="demo",
                description="desc",
                default_workflow="ask",
                recommended_preset="read_only",
                declares_read=("*.py",),
                declares_write=(),
                needs_commands=False,
                prompt="prompt",
                directory=base,
            )
            perm_line = format_skill_permissions(fake_skill)
            self.assertIn("Reads: *.py", perm_line)
            self.assertIn("Writes: none (read-only)", perm_line)
            self.assertIn("Commands: no", perm_line)

            undo_txt = format_undo_preview_text(
                {"run_id": "r1", "workspace_root": str(base), "would_restore": ["a.py"], "would_delete": []}
            )
            self.assertIn("Will restore (1):", undo_txt)
            self.assertIn("a.py", undo_txt)

    def test_approval_handshake_roundtrip_and_request_id_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            (base / "workspace").mkdir()
            ctrl = GuiController(_make_settings(base), repo_root=base)
            preview = PermissionPreview("write_file", "write a.txt", "diff body")
            result_box: list[tuple[str, str]] = []

            t = threading.Thread(target=lambda: result_box.append(ctrl.on_approval_request(preview)))
            t.start()

            deadline = time.monotonic() + 2.0
            req_evt = None
            while time.monotonic() < deadline:
                for ev in ctrl.drain_events():
                    if ev["type"] == "approval_request":
                        req_evt = ev
                        break
                if req_evt is not None:
                    break
                time.sleep(0.01)

            self.assertIsNotNone(req_evt)
            assert req_evt is not None
            # Mismatched request_id must be ignored
            self.assertFalse(ctrl.submit_approval("approve_once", request_id=req_evt["request_id"] + 99))
            self.assertTrue(ctrl.submit_approval("deny", "needs review", request_id=req_evt["request_id"]))
            t.join(timeout=2.0)
            self.assertFalse(t.is_alive())
            self.assertEqual(result_box, [("deny", "needs review")])

    def test_shutdown_unblocks_pending_approval_and_joins_worker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            (base / "workspace").mkdir()
            (base / "ipc").mkdir()
            (base / "ipc" / "prompt_init.txt").write_text("INIT", encoding="utf-8")
            settings = _make_settings(base, poll_ms=10)
            ctrl = GuiController(settings, repo_root=base)
            approval_result: list[tuple[str, str]] = []

            class _ApprovalFakeMachine:
                def __init__(self, *args, on_approval_request, on_finish, stop_event, **kwargs):
                    self._approve = on_approval_request
                    self._finish = on_finish
                    self._stop = stop_event

                def request_stop(self, _reason: str) -> None:
                    self._stop.set()

                def run(self) -> None:
                    res = self._approve(PermissionPreview("run_command", "dir", "dir"))
                    approval_result.append(res)
                    self._finish({"status": "aborted", "reason": res[1]})

            ctrl._machine_factory = _ApprovalFakeMachine
            ctrl.start_run("Check files", workflow="do", mode="guarded")
            self.assertEqual(ctrl.paths["task_path"].read_text(encoding="utf-8").strip(), "Check files")

            with self.assertRaises(RuntimeError):
                ctrl.start_run("Second concurrent task")

            # Wait until approval_request is queued
            deadline = time.monotonic() + 2.0
            saw_req = False
            while time.monotonic() < deadline and not saw_req:
                saw_req = any(ev["type"] == "approval_request" for ev in ctrl.drain_events())
                if not saw_req:
                    time.sleep(0.01)
            self.assertTrue(saw_req)

            joined = ctrl.shutdown(timeout=2.0)
            self.assertTrue(joined)
            self.assertFalse(ctrl.running)
            self.assertEqual(approval_result[0][0], "abort")
            drained = ctrl.drain_events()
            self.assertTrue(any(ev["type"] == "finish" for ev in drained))
            self.assertTrue(any(ev["type"] == "worker_exit" for ev in drained))

    def test_write_task_reset_session_and_health_badge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            (base / "workspace").mkdir()
            ctrl = GuiController(_make_settings(base), repo_root=base)
            with self.assertRaises(ValueError):
                ctrl.write_task("   ")

            ctrl.write_task("hello task")
            self.assertEqual(ctrl.read_initial_task().strip(), "hello task")

            self.assertFalse(ctrl.reset_session())
            ctrl.paths["session_path"].parent.mkdir(parents=True, exist_ok=True)
            ctrl.paths["session_path"].write_text("{}", encoding="utf-8")
            self.assertTrue(ctrl.reset_session())
            self.assertFalse(ctrl.paths["session_path"].exists())

            # Health badge from status.json
            ctrl.paths["status_path"].parent.mkdir(parents=True, exist_ok=True)
            ctrl.paths["status_path"].write_text(
                json.dumps({"health": "busy", "health_detail": "Working", "state": "ready", "turn": 3}),
                encoding="utf-8",
            )
            badge = ctrl.read_health_badge()
            self.assertEqual(badge["health"], "busy")
            self.assertEqual(badge["detail"], "Working")
            self.assertEqual(badge["turn"], "3")

            # Stale exit+busy status when idle falls back to calibration check
            ctrl.paths["status_path"].write_text(
                json.dumps({"health": "busy", "health_detail": "Sending", "state": "exit", "turn": 1}),
                encoding="utf-8",
            )
            stale_badge = ctrl.read_health_badge()
            self.assertEqual(stale_badge["health"], "uncalibrated")
            self.assertEqual(stale_badge["source"], "local")

            # Calibration info + clear_calibration
            info_missing = ctrl.read_calibration_info()
            self.assertFalse(info_missing["exists"])
            self.assertFalse(info_missing["calibrated"])

            cal_path = ctrl.paths["calibration_path"]
            cal_path.parent.mkdir(parents=True, exist_ok=True)
            cal_path.write_text(
                json.dumps({
                    "chat_hwnd": 1234,
                    "chat_window_title_hint": "Gemini",
                    "chat_input_x": 100,
                    "chat_input_y": 200,
                    "stop_btn_x": 300,
                    "stop_btn_y": 400,
                    "stop_btn_idle_color": "0x112233",
                }),
                encoding="utf-8",
            )
            info_ok = ctrl.read_calibration_info()
            self.assertTrue(info_ok["exists"])
            self.assertTrue(info_ok["calibrated"])
            self.assertEqual(info_ok["chat_input"], (100, 200))
            self.assertEqual(info_ok["stop_btn"], (300, 400))
            self.assertEqual(info_ok["stop_btn_idle_color"], "0x112233")
            self.assertTrue(ctrl.clear_calibration())
            self.assertFalse(ctrl.clear_calibration())
            # Without calibration, send_trigger_event returns False
            self.assertFalse(ctrl.send_trigger_event())
            # With calibration, send_trigger_event writes ahk_event.json trigger payload
            cal_path.write_text(
                json.dumps({
                    "chat_hwnd": 5678,
                    "chat_window_title_hint": "Gemini Chat",
                    "chat_input_x": 100,
                    "chat_input_y": 200,
                    "stop_btn_x": 300,
                    "stop_btn_y": 400,
                    "stop_btn_idle_color": "0x112233",
                }),
                encoding="utf-8",
            )
            ev_path = ctrl.paths["ipc_dir"] / "ahk_event.json"
            self.assertTrue(ctrl.send_trigger_event(event_path=ev_path))
            payload = json.loads(ev_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["event"], "trigger")
            self.assertEqual(payload["hwnd"], 5678)
            self.assertEqual(payload["process"], "gui")

            # Manual capture button helper (Ctrl+Alt+M equivalent)
            empty_res = ctrl.send_manual_capture_event("   \ufeff  ", event_path=ev_path)
            self.assertFalse(empty_res["ok"])
            no_brace_res = ctrl.send_manual_capture_event("plain text", event_path=ev_path)
            self.assertTrue(no_brace_res["ok"])
            self.assertTrue(no_brace_res["warn_no_brace"])
            inc_path = ctrl.paths["ipc_dir"] / "incoming.json"
            self.assertEqual(inc_path.read_text(encoding="utf-8"), "plain text")
            ev_payload = json.loads(ev_path.read_text(encoding="utf-8"))
            self.assertEqual(ev_payload["event"], "manual_capture")
            json_res = ctrl.send_manual_capture_event("\ufeff{\"protocol_version\": 1}", event_path=ev_path)
            self.assertTrue(json_res["ok"])
            self.assertFalse(json_res["warn_no_brace"])
            self.assertEqual(inc_path.read_text(encoding="utf-8"), "{\"protocol_version\": 1}")

    def test_cli_parser_supports_gui_and_rejects_conflicts(self) -> None:
        parser = cli_main.build_arg_parser()
        args = parser.parse_args(["--gui", "--mode", "guarded", "--workflow", "plan", "--skill", "folder_brief"])
        self.assertTrue(args.gui)
        self.assertEqual(args.mode, "guarded")
        self.assertEqual(args.workflow, "plan")
        self.assertEqual(args.skill, "folder_brief")

        with self.assertRaises(SystemExit):
            parser.parse_args(["--gui", "--list-runs"])
        with self.assertRaises(SystemExit):
            parser.parse_args(["--gui", "--doctor"])

        with mock.patch("core.gui.launch_gui", return_value=0) as mocked_launch:
            rc = cli_main.main(["--gui", "--mode", "read_only", "--workflow", "ask"])
        self.assertEqual(rc, 0)
        mocked_launch.assert_called_once()
        self.assertEqual(mocked_launch.call_args.kwargs["mode_override"], "read_only")
        self.assertEqual(mocked_launch.call_args.kwargs["workflow_override"], "ask")

    def test_launcher_bat_accepts_gui_and_rejects_list_skills_conflict(self) -> None:
        bat_path = REPO_ROOT / "launch_agent.bat"
        text = bat_path.read_text(encoding="ascii")
        start = text.index('set "FRESH=0"')
        end = text.index('set "AHK_EXE="')
        section = text[start:end].replace("    pause\r\n", "").replace("    pause\n", "")
        section = section.replace("pause\r\n", "").replace("pause\n", "")
        harness = (
            "@echo off\r\n"
            "setlocal EnableExtensions\r\n"
            'set "AGENT_DIR=%~dp0"\r\n'
            + section.replace("\r\n", "\n").replace("\n", "\r\n")
            + "echo RESULT GUI=%GUI% FRESH=%FRESH% MODE=%MODE% WF=%WORKFLOW%\r\n"
            + "exit /b 0\r\n"
        )
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "parse_gui.bat"
            script.write_bytes(harness.encode("ascii"))
            ok = subprocess.run(
                ["cmd", "/c", str(script), "--gui", "--fresh", "--mode", "guarded", "--workflow", "plan"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            self.assertIn("RESULT GUI=1 FRESH=1 MODE=guarded WF=plan", ok.stdout)

            bad = subprocess.run(
                ["cmd", "/c", str(script), "--gui", "--list-skills"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(bad.returncode, 1, bad.stdout + bad.stderr)
            self.assertIn("--gui cannot be combined with --list-skills", bad.stdout)


if __name__ == "__main__":
    unittest.main()
