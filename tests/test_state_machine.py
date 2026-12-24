from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core import main as core_main
from core.sanitizer import atomic_write_json, atomic_write_text, safe_read_json
from core.state_machine import AgentStateMachine, State, validate_workspace_path


def _make_settings(tmp_root: Path) -> dict:
    return {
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
            "default_command_timeout_sec": 5,
            "max_command_timeout_sec": 15,
            "max_output_chars": 4000,
            "output_head_chars": 1000,
            "output_tail_chars": 2000,
            "max_file_read_lines": 200,
            "max_list_dir_entries": 100,
            "max_list_dir_depth": 4,
            "max_tool_calls_per_turn": 15,
        },
        "orchestrator": {
            "poll_interval_ms": 50,
            "capture_timeout_sec": 5,
            "auto_exit_on_finish": True,
        },
        "ahk": {
            "quit_ahk_on_finish": False,
        },
    }


class TestStateMachineAndWorkspaceGuard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name).resolve()
        self.sm = AgentStateMachine(_make_settings(self.tmp_root))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_relative_paths_resolve_from_repo_root_regardless_of_cwd(self) -> None:
        expected_repo = Path(core_main.__file__).resolve().parent.parent
        fake_settings = _make_settings(self.tmp_root)
        fake_settings["paths"] = {
            "base_dir": ".",
            "workspace_root": "workspace",
            "ipc_dir": "ipc",
            "state_dir": "state",
            "log_file": "logs/agent.log",
        }
        prev_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as other_cwd:
            os.chdir(other_cwd)
            try:
                with patch("pathlib.Path.mkdir"), patch.object(AgentStateMachine, "_load_session", return_value={
                    "first_run": True, "state": "enter", "turn": 0, "last_command_id": 0,
                    "consecutive_errors": 0, "last_error_signature": "", "enter_context": {},
                }), patch.object(AgentStateMachine, "_init_command_id", return_value=0), patch.object(
                    AgentStateMachine, "_clear_stale_ahk_event"
                ):
                    sm = AgentStateMachine(fake_settings)
            finally:
                os.chdir(prev_cwd)

        self.assertEqual(sm.base_dir, expected_repo)
        self.assertEqual(sm.ipc_dir, expected_repo / "ipc")
        self.assertEqual(sm.state_dir, expected_repo / "state")
        self.assertEqual(sm.log_file, expected_repo / "logs" / "agent.log")
        self.assertEqual(sm.sandbox.root, expected_repo / "workspace")

    def test_validate_workspace_path_protection(self) -> None:
        fake_repo = self.tmp_root / "NoKeyAgent"
        for d in ("core", "ahk", "config", "state", "ipc", ".git", "workspace", "core_sibling"):
            (fake_repo / d).mkdir(parents=True, exist_ok=True)
        (fake_repo / "core" / "nested").mkdir(parents=True, exist_ok=True)
        external = self.tmp_root / "external_project"
        external.mkdir(parents=True, exist_ok=True)
        a_file = self.tmp_root / "not_a_dir.txt"
        a_file.write_text("hi", encoding="utf-8")

        rejected = [
            fake_repo,
            self.tmp_root,
            fake_repo / "core",
            fake_repo / "CORE",
            fake_repo / "core" / "nested",
            fake_repo / "ahk",
            fake_repo / "config",
            fake_repo / "state",
            fake_repo / "ipc",
            fake_repo / ".git",
            self.tmp_root / "does_not_exist",
            a_file,
            "",
            "   ",
            "bad\x00path",
        ]
        for candidate in rejected:
            with self.subTest(candidate=candidate):
                with self.assertRaises(ValueError):
                    validate_workspace_path(candidate, fake_repo, must_exist=True)

        for allowed in (external, fake_repo / "workspace", fake_repo / "core_sibling"):
            with self.subTest(allowed=allowed):
                self.assertEqual(
                    validate_workspace_path(allowed, fake_repo, must_exist=True),
                    allowed.resolve(),
                )

    def test_workspace_override_applied_and_guard_prevents_dir_creation(self) -> None:
        ext = self.tmp_root / "ext_ws"
        ext.mkdir(parents=True, exist_ok=True)
        sm = AgentStateMachine(_make_settings(self.tmp_root / "run1"), workspace_override=ext)
        self.assertEqual(sm.sandbox.root, ext.resolve())

        run2 = self.tmp_root / "run2"
        repo_root = Path(core_main.__file__).resolve().parent.parent
        with self.assertRaises(ValueError):
            AgentStateMachine(_make_settings(run2), workspace_override=repo_root / "core")
        self.assertFalse((run2 / "ipc").exists())
        self.assertFalse((run2 / "state").exists())

    def test_manual_capture_from_enter(self) -> None:
        self.sm.state = State.ENTER
        atomic_write_text(self.sm.incoming_path, '{"protocol_version": 1, "calls": []}')
        atomic_write_json(self.sm.ahk_event_path, {"event": "manual_capture"})
        next_state = self.sm._do_enter()
        self.assertEqual(next_state, State.PROCESS)
        self.assertFalse(self.sm.session["first_run"])
        self.assertEqual(self.sm.session["turn"], 1)

        # Ignored when incoming.json is empty
        self.sm.incoming_path.write_text("   ", encoding="utf-8")
        atomic_write_json(self.sm.ahk_event_path, {"event": "manual_capture"})
        self.assertEqual(self.sm._do_enter(), State.ENTER)

    def test_manual_capture_from_blocked_waiting(self) -> None:
        self.sm.state = State.BLOCKED_WAITING
        self.sm.session["turn"] = 2
        self.sm._pending_question = "Continue?"
        atomic_write_text(self.sm.incoming_path, '{"protocol_version": 1, "calls": []}')
        atomic_write_json(self.sm.ahk_event_path, {"event": "manual_capture"})
        next_state = self.sm._do_blocked_waiting()
        self.assertEqual(next_state, State.PROCESS)
        self.assertFalse(self.sm.session["first_run"])
        self.assertEqual(self.sm.session["turn"], 3)

    def test_manual_capture_from_blocked_suspended(self) -> None:
        self.sm.state = State.BLOCKED_SUSPENDED
        self.sm.session["turn"] = 1
        self.sm._last_block_reason = "capture timeout"
        atomic_write_text(self.sm.incoming_path, '{"protocol_version": 1, "calls": []}')
        atomic_write_json(self.sm.ahk_event_path, {"event": "manual_capture"})
        next_state = self.sm._do_blocked_suspended()
        self.assertEqual(next_state, State.PROCESS)
        self.assertFalse(self.sm.session["first_run"])
        self.assertEqual(self.sm.session["turn"], 1)
        self.assertEqual(self.sm._last_block_reason, "")

    def test_first_run_persists_false_after_ready_and_resume(self) -> None:
        atomic_write_text(self.sm.prompt_init_path, "SYSTEM")
        atomic_write_text(self.sm.task_path, "Do thing")
        self.assertTrue(self.sm.session["first_run"])

        with patch.object(self.sm, "_send_and_capture", return_value=(False, "timeout", None)):
            self.assertEqual(self.sm._do_ready(), State.BLOCKED_SUSPENDED)
        self.assertTrue(self.sm.session["first_run"])

        atomic_write_json(self.sm.ahk_event_path, {"event": "trigger"})
        with patch.object(self.sm, "_send_and_capture", return_value=(True, "", None)):
            self.assertEqual(self.sm._do_blocked_suspended(), State.PROCESS)

        reloaded = safe_read_json(self.sm.session_path)
        self.assertFalse(reloaded["first_run"])

    def test_main_cli_parser_and_guard_exit_code(self) -> None:
        parsed = core_main.build_arg_parser().parse_args(["--workspace", str(self.tmp_root)])
        self.assertEqual(parsed.workspace, str(self.tmp_root))

        repo_root = Path(core_main.__file__).resolve().parent.parent
        code = core_main.main(["--workspace", str(repo_root)])
        self.assertEqual(code, 1)

        # Sanity check session persistence round-trip uses valid JSON
        raw = json.loads(self.sm.session_path.read_text(encoding="utf-8"))
        self.assertIn("first_run", raw)

    def test_trim_log_file_if_needed_threshold_and_do_enter(self) -> None:
        exact_2000 = "".join(f"line-{i:04d}\n" for i in range(1, 2001))
        self.sm.log_file.write_text(exact_2000, encoding="utf-8")
        self.sm._trim_log_file_if_needed()
        lines_2000 = self.sm.log_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines_2000), 2000)
        self.assertEqual(lines_2000[0], "line-0001")

        over_2000 = "".join(f"line-{i:04d}\n" for i in range(1, 2106))
        self.sm.log_file.write_text(over_2000, encoding="utf-8")
        self.sm._trim_log_file_if_needed()
        kept_lines = self.sm.log_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(kept_lines[0], "line-1106")
        self.assertEqual(kept_lines[999], "line-2105")
        self.assertIn("Trimmed 1105 oldest lines", kept_lines[1000])
        self.assertEqual(len(kept_lines), 1001)

        # _do_enter invokes trimming automatically
        over_enter = "".join(f"enter-{i:04d}\n" for i in range(1, 2051))
        self.sm.log_file.write_text(over_enter, encoding="utf-8")
        self.sm.state = State.ENTER
        atomic_write_text(self.sm.incoming_path, '{"protocol_version": 1, "calls": []}')
        atomic_write_json(self.sm.ahk_event_path, {"event": "manual_capture"})
        self.assertEqual(self.sm._do_enter(), State.PROCESS)
        enter_lines = self.sm.log_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(enter_lines[0], "enter-1051")
        self.assertEqual(enter_lines[999], "enter-2050")

    def test_default_quit_ahk_on_finish_and_session_deletion(self) -> None:
        repo_root = Path(core_main.__file__).resolve().parent.parent
        repo_settings = safe_read_json(repo_root / "config" / "settings.json")
        self.assertTrue(repo_settings["ahk"]["quit_ahk_on_finish"])

        settings = _make_settings(self.tmp_root / "quit_default")
        settings["ahk"] = {}
        sm = AgentStateMachine(settings)
        self.assertTrue(sm.session_path.exists())
        with redirect_stdout(io.StringIO()):
            sm._do_exit()
        status = safe_read_json(sm.status_path)
        self.assertEqual(status["command"], "quit_ahk")
        self.assertFalse(sm.session_path.exists())

    def test_heartbeat_thread_writes_epoch_and_cleans_up(self) -> None:
        hb_path = self.tmp_root / "hb_unit" / "orchestrator.heartbeat"
        stop_event = threading.Event()
        before = time.time()
        thread = core_main._start_heartbeat_thread(hb_path, stop_event, interval_sec=0.1)
        try:
            self.assertTrue(hb_path.exists())
            val = float(hb_path.read_text(encoding="utf-8").strip())
            self.assertGreaterEqual(val, before - 1.0)
            self.assertLessEqual(val, time.time() + 1.0)
        finally:
            core_main._stop_heartbeat_thread(hb_path, stop_event, thread)
        self.assertFalse(thread.is_alive())
        self.assertFalse(hb_path.exists())

    def test_main_wires_heartbeat_across_run_gui_and_routine(self) -> None:
        settings = _make_settings(self.tmp_root / "hb_main")
        hb_path = self.tmp_root / "hb_main" / "state" / "orchestrator.heartbeat"
        seen: list[tuple[str, bool]] = []

        def fake_run(_self: AgentStateMachine) -> None:
            seen.append(("run", hb_path.exists()))

        def fake_gui(*_args, **_kwargs) -> int:
            seen.append(("gui", hb_path.exists()))
            return 0

        fake_routine = SimpleNamespace(
            name="demo",
            workspace="",
            workflow="do",
            preset="auto",
            skill=None,
            model="",
            use_memory=False,
            task_template="Do demo task",
        )

        with patch.object(core_main, "safe_read_json", return_value=settings), patch.object(
            AgentStateMachine, "run", fake_run
        ), patch("core.gui.launch_gui", fake_gui), patch.object(
            core_main, "load_routine", return_value=fake_routine
        ), patch.object(
            core_main, "format_routine_summary", return_value="Routine: demo"
        ), redirect_stdout(io.StringIO()):
            self.assertEqual(core_main.main([]), 0)
            self.assertFalse(hb_path.exists())
            self.assertEqual(core_main.main(["--gui"]), 0)
            self.assertFalse(hb_path.exists())
            self.assertEqual(core_main.main(["--run-routine", "demo"]), 0)
            self.assertFalse(hb_path.exists())

        self.assertEqual(seen, [("run", True), ("gui", True), ("run", True)])
