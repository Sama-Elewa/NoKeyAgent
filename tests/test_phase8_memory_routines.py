from __future__ import annotations

import inspect
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core import main as cli_main
from core.gui import GuiController, launch_gui
from core.memory import (
    DEFAULT_MAX_MEMORY_CHARS,
    DEFAULT_USE_MEMORY,
    cap_memory_text,
    clear_memory,
    edit_memory_interactive,
    format_memory_prompt_block,
    get_memory_path,
    list_memory_entries,
    parse_memory_config,
    read_memory,
    workspace_memory_hash,
    write_memory,
)
from core.routines import (
    Routine,
    RoutineError,
    delete_routine,
    format_routine_summary,
    format_routines_table,
    list_routines,
    load_routine,
    resolve_routine_preset,
    save_routine,
    validate_routine_data,
    validate_routine_name,
)
from core.state_machine import AgentStateMachine


def _make_settings(base: Path, *, use_memory: bool | None = None, max_chars: int = 2000) -> dict:
    cfg: dict = {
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
            "max_command_timeout_sec": 15,
            "max_output_chars": 4000,
            "output_head_chars": 1000,
            "output_tail_chars": 2000,
            "max_file_read_lines": 200,
            "max_list_dir_entries": 100,
            "max_list_dir_depth": 4,
            "max_tool_calls_per_turn": 15,
        },
        "permissions": {"preset": "guarded", "overrides": {}},
        "history": {"max_runs_kept": 10},
        "orchestrator": {
            "poll_interval_ms": 20,
            "capture_timeout_sec": 2,
            "auto_exit_on_finish": True,
        },
        "ahk": {"quit_ahk_on_finish": False},
    }
    if use_memory is not None:
        cfg["memory"] = {"use_memory": use_memory, "max_chars": max_chars}
    return cfg


class TestProjectMemory(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.state_dir = self.base / "state"
        self.ws_a = self.base / "proj_a"
        self.ws_b = self.base / "proj_b"
        self.ws_a.mkdir()
        self.ws_b.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_parse_memory_config_defaults_and_validation(self) -> None:
        self.assertFalse(DEFAULT_USE_MEMORY)
        self.assertEqual(DEFAULT_MAX_MEMORY_CHARS, 2000)
        self.assertEqual(parse_memory_config(None), (False, 2000))
        self.assertEqual(parse_memory_config({}), (False, 2000))
        self.assertEqual(parse_memory_config({"use_memory": True, "max_chars": 500}), (True, 500))
        self.assertEqual(
            parse_memory_config({"use_memory": False, "max_chars": 500}, use_memory_override=True),
            (True, 500),
        )
        self.assertEqual(
            parse_memory_config({"use_memory": True, "max_chars": 500}, use_memory_override=False),
            (False, 500),
        )
        for bad in (
            "nope",
            {"use_memory": "yes"},
            {"max_chars": 0},
            {"max_chars": -10},
            {"max_chars": True},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_memory_config(bad)

    def test_workspace_hash_scoping_and_clean_workspaces(self) -> None:
        hash_a = workspace_memory_hash(self.ws_a)
        hash_b = workspace_memory_hash(self.ws_b)
        self.assertNotEqual(hash_a, hash_b)
        self.assertEqual(hash_a, workspace_memory_hash(str(self.ws_a) + os.sep))

        path_a = write_memory(self.state_dir, self.ws_a, "# Notes A\nUse pytest.")
        self.assertEqual(path_a.parent, (self.state_dir / "memory").resolve())
        self.assertEqual(list(self.ws_a.iterdir()), [])
        self.assertEqual(list(self.ws_b.iterdir()), [])

        self.assertIn("Use pytest.", read_memory(self.state_dir, self.ws_a))
        self.assertEqual(read_memory(self.state_dir, self.ws_b), "")

        entries = list_memory_entries(self.state_dir)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["hash"], hash_a)

        self.assertTrue(clear_memory(self.state_dir, self.ws_a))
        self.assertFalse(clear_memory(self.state_dir, self.ws_a))
        self.assertEqual(read_memory(self.state_dir, self.ws_a), "")

    def test_cap_memory_text_and_prompt_block(self) -> None:
        short_text, truncated = cap_memory_text("Keep edits minimal.", max_chars=50)
        self.assertEqual(short_text, "Keep edits minimal.")
        self.assertFalse(truncated)

        long_text = "A" * 120
        capped, truncated = cap_memory_text(long_text, max_chars=60)
        self.assertTrue(truncated)
        self.assertLessEqual(len(capped), 60)
        self.assertIn("memory truncated", capped)

        tiny, truncated = cap_memory_text("abcdefghij", max_chars=5)
        self.assertTrue(truncated)
        self.assertEqual(tiny, "abcde")

        self.assertEqual(format_memory_prompt_block("   \n  ", max_chars=100), "")
        block = format_memory_prompt_block(long_text, max_chars=60)
        self.assertIn("PROJECT MEMORY", block)
        self.assertIn("[capped at 60 chars]", block)
        self.assertIn("memory truncated", block)

    def test_edit_memory_interactive_stdin_and_editor(self) -> None:
        lines = iter(["# My Project", "- Keep strict typing", ".end"])
        saved = edit_memory_interactive(
            self.state_dir,
            self.ws_a,
            editor_cmd="",
            input_fn=lambda _p: next(lines),
            output_fn=lambda _m: None,
        )
        self.assertEqual(saved, get_memory_path(self.state_dir, self.ws_a))
        self.assertEqual(read_memory(self.state_dir, self.ws_a), "# My Project\n- Keep strict typing\n")

        called_cmds: list[list[str]] = []

        class _Res:
            returncode = 0

        def fake_run(cmd, check=False):
            called_cmds.append(list(cmd))
            return _Res()

        edit_memory_interactive(
            self.state_dir,
            self.ws_b,
            editor_cmd="fake-editor --wait",
            run_cmd=fake_run,
            output_fn=lambda _m: None,
        )
        self.assertEqual(len(called_cmds), 1)
        self.assertEqual(called_cmds[0][0], "fake-editor")
        self.assertEqual(called_cmds[0][-1], str(get_memory_path(self.state_dir, self.ws_b)))


class TestSavedRoutines(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.state_dir = self.base / "state"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_validate_routine_name_and_data(self) -> None:
        self.assertEqual(validate_routine_name("daily_brief-1"), "daily_brief-1")
        for bad_name in ("", "../escape", "a/b", "a\\b", "UPPER", "CON", "has space", "bad!"):
            with self.subTest(bad_name=bad_name):
                with self.assertRaises(RoutineError):
                    validate_routine_name(bad_name)

        base_data = {
            "name": "review",
            "workspace": "",
            "workflow": "ask",
            "preset": "read_only",
            "skill": None,
            "task_template": "Summarize the repo.",
        }
        parsed = validate_routine_data(base_data, expected_name="review")
        self.assertFalse(parsed["use_memory"])
        self.assertEqual(parsed["description"], "")

        with self.assertRaises(RoutineError):
            validate_routine_data(base_data, expected_name="other")
        with self.assertRaises(RoutineError):
            validate_routine_data({**base_data, "extra": 1})
        with self.assertRaises(RoutineError):
            validate_routine_data({**base_data, "preset": "yolo"})
        with self.assertRaises(RoutineError):
            validate_routine_data({**base_data, "workflow": "hack"})
        with self.assertRaises(RoutineError):
            validate_routine_data({**base_data, "task_template": "   "})
        with self.assertRaises(RoutineError):
            validate_routine_data({**base_data, "skill": "../bad"})
        with self.assertRaises(RoutineError):
            validate_routine_data({**base_data, "use_memory": "true"})

    def test_save_load_list_delete_and_formatting(self) -> None:
        rt = Routine(
            name="repo_audit",
            workspace=str(self.base),
            workflow="plan",
            preset="guarded",
            skill="folder_brief",
            task_template="Inspect layout and report risks.",
            description="Weekly manual check",
            use_memory=True,
        )
        path = save_routine(self.state_dir, rt)
        self.assertTrue(path.is_file())

        loaded = load_routine(self.state_dir, "repo_audit")
        self.assertEqual(loaded.name, "repo_audit")
        self.assertEqual(loaded.workflow, "plan")
        self.assertEqual(loaded.preset, "guarded")
        self.assertEqual(loaded.skill, "folder_brief")
        self.assertTrue(loaded.use_memory)

        listed = list_routines(self.state_dir)
        self.assertEqual([r.name for r in listed], ["repo_audit"])
        table = format_routines_table(listed)
        self.assertIn("repo_audit", table)
        summary = format_routine_summary(
            loaded,
            effective_preset="guarded",
            effective_workflow="plan",
            note="note",
        )
        self.assertIn("Routine: repo_audit", summary)
        self.assertIn("Memory:      enabled", summary)

        self.assertTrue(delete_routine(self.state_dir, "repo_audit"))
        self.assertFalse(delete_routine(self.state_dir, "repo_audit"))
        self.assertEqual(list_routines(self.state_dir), [])

    def test_resolve_routine_preset_never_widens(self) -> None:
        preset, note = resolve_routine_preset("read_only", mode_override="auto")
        self.assertEqual(preset, "read_only")
        self.assertIn("WARNING:", note)

        preset, note = resolve_routine_preset("guarded", mode_override="read_only")
        self.assertEqual(preset, "read_only")
        self.assertIn("more restrictive", note)

        preset, note = resolve_routine_preset("guarded", mode_override="auto")
        self.assertEqual(preset, "guarded")
        self.assertIn("WARNING:", note)

        preset, note = resolve_routine_preset("read_only", mode_override=None)
        self.assertEqual(preset, "read_only")
        self.assertEqual(note, "")


class TestStateMachineMemoryInjection(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.ws_a = self.base / "ws_a"
        self.ws_b = self.base / "ws_b"
        self.ws_a.mkdir()
        self.ws_b.mkdir()
        (self.base / "ipc").mkdir()
        (self.base / "ipc" / "prompt_init.txt").write_text(
            "SYS\n{{WORKFLOW_ADDENDUM}}\n--- INITIAL CONTEXT ---\nEND",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_memory_opt_in_scoping_and_cap_in_initial_prompt(self) -> None:
        settings_off = _make_settings(self.base, use_memory=False, max_chars=80)
        write_memory(self.base / "state", self.ws_a, "SECRET_PROJECT_A_RULE " + "X" * 200)

        sm_off = AgentStateMachine(settings_off, workspace_override=self.ws_a)
        self.assertFalse(sm_off.use_memory)
        out_off = sm_off._build_initial_outgoing("Do task")
        self.assertNotIn("SECRET_PROJECT_A_RULE", out_off)
        self.assertNotIn("memory_injected", out_off)

        sm_on_a = AgentStateMachine(
            settings_off, workspace_override=self.ws_a, use_memory_override=True
        )
        self.assertTrue(sm_on_a.use_memory)
        out_on_a = sm_on_a._build_initial_outgoing("Do task")
        self.assertIn("PROJECT MEMORY", out_on_a)
        self.assertIn("SECRET_PROJECT_A_RULE", out_on_a)
        self.assertIn("memory truncated", out_on_a)
        self.assertIn('"memory_injected": true', out_on_a)

        # Workspace B must not see Workspace A's notes.
        sm_on_b = AgentStateMachine(
            settings_off, workspace_override=self.ws_b, use_memory_override=True
        )
        out_on_b = sm_on_b._build_initial_outgoing("Do task")
        self.assertNotIn("SECRET_PROJECT_A_RULE", out_on_b)
        self.assertNotIn("memory_injected", out_on_b)

        # Explicit --no-memory override disables even when settings enable it.
        settings_on = _make_settings(self.base, use_memory=True, max_chars=80)
        sm_force_off = AgentStateMachine(
            settings_on, workspace_override=self.ws_a, use_memory_override=False
        )
        self.assertNotIn("SECRET_PROJECT_A_RULE", sm_force_off._build_initial_outgoing("Do task"))


class TestPhase8CliAndGuiController(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.ws = self.base / "workspace"
        self.ws.mkdir()
        self.settings = _make_settings(self.base, use_memory=False, max_chars=120)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cli_memory_flags_roundtrip(self) -> None:
        with mock.patch.object(cli_main, "safe_read_json", return_value=self.settings):
            out_show = io.StringIO()
            with redirect_stdout(out_show):
                rc = cli_main.main(["--show-memory", "--workspace", str(self.ws)])
            self.assertEqual(rc, 0)
            self.assertIn("No project memory saved", out_show.getvalue())

            fake_lines = iter(["Remember Python 3.12", ".end"])
            out_edit = io.StringIO()
            with (
                mock.patch("builtins.input", side_effect=lambda _p="": next(fake_lines)),
                mock.patch.dict(os.environ, {"VISUAL": "", "EDITOR": ""}, clear=False),
                redirect_stdout(out_edit),
            ):
                rc = cli_main.main(["--edit-memory", "--workspace", str(self.ws)])
            self.assertEqual(rc, 0)
            self.assertIn("Saved project memory:", out_edit.getvalue())

            out_show2 = io.StringIO()
            with redirect_stdout(out_show2):
                rc = cli_main.main(["--show-memory", "--workspace", str(self.ws)])
            self.assertEqual(rc, 0)
            self.assertIn("Remember Python 3.12", out_show2.getvalue())

            out_clear = io.StringIO()
            with redirect_stdout(out_clear):
                rc = cli_main.main(["--clear-memory", "--workspace", str(self.ws)])
            self.assertEqual(rc, 0)
            self.assertIn("Cleared project memory:", out_clear.getvalue())

            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc = cli_main.main(["--show-memory", "--use-memory"])
            self.assertEqual(rc, 1)
            self.assertIn("apply only to agent runs", err_buf.getvalue())

    def test_cli_list_and_run_routine_enforces_preset(self) -> None:
        save_routine(
            self.base / "state",
            Routine(
                name="safe_audit",
                workspace=str(self.ws),
                workflow="ask",
                preset="read_only",
                skill=None,
                task_template="Audit project layout.",
                use_memory=True,
            ),
        )
        created: list[dict] = []

        class _FakeMachine:
            def __init__(self, *args, **kwargs):
                created.append(kwargs)
                self.task_path = self.base_dir / "ipc" / "task.txt" if hasattr(self, "base_dir") else None
                self.permission_gate = type("G", (), {"preset": kwargs["mode_override"]})()
                self.workflow = kwargs["workflow_override"]
                self.skill = None

            def run(self):
                return None

        def _factory(*args, **kwargs):
            m = _FakeMachine(*args, **kwargs)
            m.task_path = self_task_path
            return m

        self_task_path = self.base / "ipc" / "task.txt"
        with (
            mock.patch.object(cli_main, "safe_read_json", return_value=self.settings),
            mock.patch.object(cli_main, "AgentStateMachine", side_effect=_factory),
        ):
            out_list = io.StringIO()
            with redirect_stdout(out_list):
                rc_list = cli_main.main(["--list-routines"])
            self.assertEqual(rc_list, 0)
            self.assertIn("safe_audit", out_list.getvalue())

            out_run = io.StringIO()
            err_run = io.StringIO()
            with redirect_stdout(out_run), redirect_stderr(err_run):
                rc_run = cli_main.main(["--run-routine", "safe_audit", "--mode", "auto"])
            self.assertEqual(rc_run, 0)
            self.assertIn("WARNING:", err_run.getvalue())
            self.assertEqual(created[0]["mode_override"], "read_only")
            self.assertEqual(created[0]["workflow_override"], "ask")
            self.assertTrue(created[0]["use_memory_override"])
            self.assertEqual(self_task_path.read_text(encoding="utf-8").strip(), "Audit project layout.")

    def test_gui_controller_memory_routines_and_launch_signature(self) -> None:
        sig = inspect.signature(launch_gui)
        self.assertIn("use_memory_override", sig.parameters)

        captured_kwargs: list[dict] = []

        class _FakeMachine:
            def __init__(self, *args, **kwargs):
                captured_kwargs.append(kwargs)
                self.sandbox = type("S", (), {"root": self_ws})()
                self.session = {"turn": 0}
                self.use_memory = bool(kwargs.get("use_memory_override"))

            def request_stop(self, _r: str) -> None:
                pass

            def run(self) -> None:
                pass

        self_ws = self.ws
        ctrl = GuiController(self.settings, repo_root=self.base, machine_factory=_FakeMachine)

        mem_path, content, cap = ctrl.read_project_memory(self.ws)
        self.assertEqual(content, "")
        self.assertEqual(cap, 120)
        saved_path = ctrl.save_project_memory("GUI note", self.ws)
        self.assertEqual(saved_path, mem_path)
        self.assertIn("GUI note", ctrl.read_project_memory(self.ws)[1])
        _, removed = ctrl.clear_project_memory(self.ws)
        self.assertTrue(removed)

        ctrl.save_saved_routine(
            Routine(
                name="gui_check",
                workspace=str(self.ws),
                workflow="ask",
                preset="read_only",
                skill=None,
                task_template="Check README.",
                use_memory=True,
            )
        )
        routines, warn = ctrl.load_saved_routines()
        self.assertEqual(warn, "")
        self.assertEqual([r.name for r in routines], ["gui_check"])

        _, loaded, note = ctrl.start_routine("gui_check", mode_override="auto")
        ctrl.shutdown(timeout=2.0)
        self.assertEqual(loaded.preset, "read_only")
        self.assertIn("WARNING:", note)
        self.assertEqual(captured_kwargs[0]["mode_override"], "read_only")
        self.assertEqual(captured_kwargs[0]["workflow_override"], "ask")
        self.assertTrue(captured_kwargs[0]["use_memory_override"])
        self.assertTrue(ctrl.delete_saved_routine("gui_check"))

    def test_repo_config_gitignore_and_roadmap(self) -> None:
        gi = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("state/memory/", gi)
        self.assertIn("state/routines/", gi)

        cfg = json.loads((REPO_ROOT / "config" / "settings.json").read_text(encoding="utf-8"))
        self.assertIn("memory", cfg)
        self.assertFalse(cfg["memory"]["use_memory"])
        self.assertIsInstance(cfg["memory"]["max_chars"], int)
        self.assertGreater(cfg["memory"]["max_chars"], 0)

        roadmap = (REPO_ROOT / "docs" / "roadmap.md").read_text(encoding="utf-8")
        self.assertIn("Deferred: Scheduled Background Tasks", roadmap)
        self.assertIn("Global Stop / Pause", roadmap)
        self.assertIn("Failure Notifications", roadmap)


if __name__ == "__main__":
    unittest.main()
