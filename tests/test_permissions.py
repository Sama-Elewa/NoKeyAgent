from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import main as core_main
from core.permissions import PermissionGate, parse_permissions_config
from core.sandbox import WorkspaceSandbox
from core.sanitizer import atomic_write_json, atomic_write_text
from core.state_machine import AgentStateMachine, State
from core.tools import ToolDispatcher

LIMITS = {
    "max_turns": 10,
    "max_consecutive_errors": 2,
    "default_command_timeout_sec": 5,
    "max_command_timeout_sec": 15,
    "max_output_chars": 2000,
    "output_head_chars": 500,
    "output_tail_chars": 1000,
    "max_file_read_lines": 50,
    "max_list_dir_entries": 100,
    "max_list_dir_depth": 4,
    "max_tool_calls_per_turn": 5,
}


def _make_settings(tmp_root: Path, permissions: dict | None = None) -> dict:
    settings = {
        "paths": {
            "base_dir": str(tmp_root),
            "workspace_root": "workspace",
            "ipc_dir": "ipc",
            "state_dir": "state",
            "log_file": "logs/agent.log",
        },
        "limits": dict(LIMITS),
        "orchestrator": {
            "poll_interval_ms": 50,
            "capture_timeout_sec": 5,
            "auto_exit_on_finish": True,
        },
        "ahk": {
            "quit_ahk_on_finish": False,
        },
    }
    if permissions is not None:
        settings["permissions"] = permissions
    return settings


class _MockIO:
    def __init__(self, answers: list[str]) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []
        self.outputs: list[str] = []

    def input_fn(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self.answers:
            raise AssertionError(f"Unexpected prompt with no queued answer: {prompt}")
        return self.answers.pop(0)

    def output_fn(self, msg: str = "") -> None:
        self.outputs.append(str(msg))

    @property
    def text(self) -> str:
        return "\n".join(self.outputs)


class TestPermissionsAndGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name).resolve()
        self.sandbox = WorkspaceSandbox(self.tmp_root / "ws")
        (self.sandbox.root / "hello.txt").write_text("line1\nline2\nline3\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_parse_permissions_config_defaults_and_validation(self) -> None:
        self.assertEqual(parse_permissions_config(None), ("auto", {}))
        self.assertEqual(
            parse_permissions_config({"preset": " GUARDED ", "overrides": {"run_command": "DENY"}}),
            ("guarded", {"run_command": "deny"}),
        )
        self.assertEqual(
            parse_permissions_config({"preset": "auto", "overrides": {}}, mode_override="read_only"),
            ("read_only", {}),
        )
        bad_configs = [
            "not_a_dict",
            {"preset": "yolo"},
            {"preset": 123},
            {"overrides": []},
            {"overrides": {"unknown_tool": "allow"}},
            {"overrides": {"ask_user": "deny"}},
            {"overrides": {"write_file": "maybe"}},
            {"overrides": {"write_file": 1}},
        ]
        for cfg in bad_configs:
            with self.subTest(cfg=cfg):
                with self.assertRaises(ValueError):
                    parse_permissions_config(cfg)

    def test_preset_policies(self) -> None:
        auto_g = PermissionGate("auto")
        self.assertTrue(auto_g.is_passthrough)
        for t in ("list_dir", "read_file", "write_file", "replace_in_file", "run_command", "ask_user", "finish"):
            self.assertEqual(auto_g.policy_for(t), "allow")

        guarded_g = PermissionGate("guarded")
        self.assertFalse(guarded_g.is_passthrough)
        self.assertEqual(guarded_g.policy_for("list_dir"), "allow")
        self.assertEqual(guarded_g.policy_for("read_file"), "allow")
        self.assertEqual(guarded_g.policy_for("write_file"), "ask")
        self.assertEqual(guarded_g.policy_for("replace_in_file"), "ask")
        self.assertEqual(guarded_g.policy_for("run_command"), "ask")
        self.assertEqual(guarded_g.policy_for("ask_user"), "allow")
        self.assertEqual(guarded_g.policy_for("finish"), "allow")

        ro_g = PermissionGate("read_only")
        self.assertEqual(ro_g.policy_for("list_dir"), "allow")
        self.assertEqual(ro_g.policy_for("read_file"), "allow")
        self.assertEqual(ro_g.policy_for("write_file"), "deny")
        self.assertEqual(ro_g.policy_for("replace_in_file"), "deny")
        self.assertEqual(ro_g.policy_for("run_command"), "deny")

    def test_overrides_take_precedence_over_preset(self) -> None:
        gate = PermissionGate("guarded", overrides={"write_file": "allow", "read_file": "ask", "run_command": "deny"})
        self.assertEqual(gate.policy_for("write_file"), "allow")
        self.assertEqual(gate.policy_for("read_file"), "ask")
        self.assertEqual(gate.policy_for("run_command"), "deny")

        auto_ov = PermissionGate("auto", overrides={"run_command": "ask"})
        self.assertFalse(auto_ov.is_passthrough)
        self.assertEqual(auto_ov.policy_for("run_command"), "ask")
        self.assertEqual(auto_ov.policy_for("write_file"), "allow")

    def test_auto_mode_skips_prompts_and_previews(self) -> None:
        io = _MockIO([])
        gate = PermissionGate("auto", input_fn=io.input_fn, output_fn=io.output_fn)
        dispatcher = ToolDispatcher(self.sandbox, LIMITS, permission_gate=gate)
        with patch.object(dispatcher, "_build_permission_preview", side_effect=AssertionError("must not build preview")):
            out = dispatcher.execute_batch([
                {"id": "c1", "tool": "write_file", "args": {"path": "auto.txt", "content": "ok\n"}},
                {"id": "c2", "tool": "replace_in_file", "args": {"path": "auto.txt", "search": "ok", "replace": "great"}},
                {"id": "c3", "tool": "run_command", "args": {"cmd": "echo auto", "shell": "cmd", "timeout": 5}},
            ])
        self.assertTrue(all(r["ok"] for r in out.results))
        self.assertEqual(io.prompts, [])
        self.assertEqual(io.outputs, [])

    def test_guarded_approve_once_view_full_and_previews(self) -> None:
        io = _MockIO(["v", "y", "v", "y", "v", "y"])
        gate = PermissionGate("guarded", input_fn=io.input_fn, output_fn=io.output_fn)
        dispatcher = ToolDispatcher(self.sandbox, LIMITS, permission_gate=gate)
        out = dispatcher.execute_batch([
            {"id": "c1", "tool": "write_file", "args": {"path": "new.txt", "content": "alpha\nbeta"}},
            {"id": "c2", "tool": "replace_in_file", "args": {"path": "hello.txt", "search": "line2", "replace": "LINE_TWO"}},
            {"id": "c3", "tool": "run_command", "args": {"cmd": "echo guarded_ok", "shell": "cmd", "timeout": 5}},
        ])
        self.assertTrue(all(r["ok"] for r in out.results))
        self.assertIn("CREATE new file", io.text)
        self.assertIn("new.txt", io.text)
        self.assertIn("alpha\nbeta", io.text)
        self.assertIn("--- a/hello.txt", io.text)
        self.assertIn("-line2", io.text)
        self.assertIn("+LINE_TWO", io.text)
        self.assertIn("echo guarded_ok", io.text)
        self.assertIn("Shell:   cmd", io.text)
        self.assertIn(str(self.sandbox.root), io.text)
        self.assertIn("Timeout: 5s", io.text)

        # Approve once must prompt again on subsequent write_file
        io2 = _MockIO(["y"])
        gate._input_fn = io2.input_fn
        gate._output_fn = io2.output_fn
        dispatcher.execute_batch([
            {"id": "c4", "tool": "write_file", "args": {"path": "new.txt", "content": "gamma"}},
        ])
        self.assertIn("OVERWRITE existing file", io2.text)
        self.assertEqual(len(io2.prompts), 1)

    def test_guarded_session_allowlist_and_invalid_input_retry(self) -> None:
        io = _MockIO(["wat", "a", "y"])
        gate = PermissionGate("guarded", input_fn=io.input_fn, output_fn=io.output_fn)
        dispatcher = ToolDispatcher(self.sandbox, LIMITS, permission_gate=gate)
        out = dispatcher.execute_batch([
            {"id": "c1", "tool": "write_file", "args": {"path": "a.txt", "content": "1"}},
            {"id": "c2", "tool": "write_file", "args": {"path": "b.txt", "content": "2"}},
            {"id": "c3", "tool": "run_command", "args": {"cmd": "echo hi", "shell": "cmd", "timeout": 5}},
        ])
        self.assertTrue(all(r["ok"] for r in out.results))
        self.assertIn("Invalid choice", io.text)
        self.assertEqual(len(io.prompts), 3)  # wat, a (for write_file), y (for run_command); b.txt auto-allowed
        self.assertEqual(gate.policy_for("write_file"), "allow")
        self.assertEqual(gate.policy_for("run_command"), "ask")

    def test_guarded_deny_with_reason_and_abort(self) -> None:
        io = _MockIO(["n", "skip overwriting", "n", ""])
        gate = PermissionGate("guarded", input_fn=io.input_fn, output_fn=io.output_fn)
        dispatcher = ToolDispatcher(self.sandbox, LIMITS, permission_gate=gate)
        out = dispatcher.execute_batch([
            {"id": "c1", "tool": "write_file", "args": {"path": "blocked.txt", "content": "nope"}},
            {"id": "c2", "tool": "run_command", "args": {"cmd": "echo should_not_run", "shell": "cmd", "timeout": 5}},
        ])
        self.assertFalse((self.sandbox.root / "blocked.txt").exists())
        self.assertTrue(out.had_denial)
        self.assertIsNone(out.error_signature)
        self.assertFalse(out.results[0]["ok"])
        self.assertTrue(out.results[0]["denied_by_user"])
        self.assertIn("skip overwriting", out.results[0]["error"])
        self.assertEqual(out.results[0]["data"]["reason"], "skip overwriting")
        self.assertFalse(out.results[1]["ok"])
        self.assertTrue(out.results[1]["denied_by_user"])
        self.assertEqual(out.results[1]["error"], "Denied by user.")

        # Abort stops remaining calls
        io_abort = _MockIO(["q"])
        gate._input_fn = io_abort.input_fn
        gate._output_fn = io_abort.output_fn
        out_abort = dispatcher.execute_batch([
            {"id": "c1", "tool": "write_file", "args": {"path": "a.txt", "content": "x"}},
            {"id": "c2", "tool": "list_dir", "args": {}},
        ])
        self.assertEqual(out_abort.control, "abort")
        self.assertEqual(len(out_abort.results), 1)
        self.assertTrue(out_abort.results[0]["aborted_by_user"])
        self.assertFalse((self.sandbox.root / "a.txt").exists())

    def test_guarded_eof_aborts_cleanly(self) -> None:
        def raise_eof(_: str) -> str:
            raise EOFError()

        gate = PermissionGate("guarded", input_fn=raise_eof, output_fn=lambda _: None)
        dispatcher = ToolDispatcher(self.sandbox, LIMITS, permission_gate=gate)
        out = dispatcher.execute_batch([
            {"id": "c1", "tool": "write_file", "args": {"path": "x.txt", "content": "1"}},
        ])
        self.assertEqual(out.control, "abort")

    def test_sandbox_error_and_bad_replace_do_not_prompt(self) -> None:
        io = _MockIO([])
        gate = PermissionGate("guarded", input_fn=io.input_fn, output_fn=io.output_fn)
        dispatcher = ToolDispatcher(self.sandbox, LIMITS, permission_gate=gate)
        out = dispatcher.execute_batch([
            {"id": "c1", "tool": "write_file", "args": {"path": "../escape.txt", "content": "x"}},
            {"id": "c2", "tool": "replace_in_file", "args": {"path": "hello.txt", "search": "NOPE", "replace": "y"}},
        ])
        self.assertTrue(out.had_sandbox_error)
        self.assertFalse(out.results[0]["ok"])
        self.assertFalse(out.results[1]["ok"])
        self.assertEqual(io.prompts, [])

    def test_read_only_blocks_writes_and_commands_without_crashing(self) -> None:
        gate = PermissionGate("read_only")
        dispatcher = ToolDispatcher(self.sandbox, LIMITS, permission_gate=gate)
        out = dispatcher.execute_batch([
            {"id": "c1", "tool": "list_dir", "args": {}},
            {"id": "c2", "tool": "read_file", "args": {"path": "hello.txt"}},
            {"id": "c3", "tool": "write_file", "args": {"path": "nope.txt", "content": "x"}},
            {"id": "c4", "tool": "replace_in_file", "args": {"path": "hello.txt", "search": "line1", "replace": "X"}},
            {"id": "c5", "tool": "run_command", "args": {"cmd": "echo nope"}},
        ])
        self.assertTrue(out.results[0]["ok"])
        self.assertTrue(out.results[1]["ok"])
        self.assertFalse((self.sandbox.root / "nope.txt").exists())
        self.assertIsNone(out.error_signature)
        self.assertTrue(out.had_denial)
        for idx in (2, 3, 4):
            self.assertFalse(out.results[idx]["ok"])
            self.assertTrue(out.results[idx]["denied_by_policy"])
            self.assertIn("read_only", out.results[idx]["error"])

    def test_state_machine_denials_do_not_trip_circuit_breaker(self) -> None:
        io = _MockIO(["n", "nope1", "n", "nope2", "n", "nope3", "n", "nope4"])
        gate = PermissionGate("guarded", input_fn=io.input_fn, output_fn=io.output_fn)
        sm = AgentStateMachine(_make_settings(self.tmp_root / "sm_guard"), permission_gate=gate)
        sm.state = State.PROCESS
        sm.session["first_run"] = False
        sm.session["turn"] = 1
        atomic_write_json(
            sm.incoming_path,
            {
                "protocol_version": 1,
                "calls": [{"id": "c1", "tool": "write_file", "args": {"path": "blocked.txt", "content": "x"}}],
            },
        )
        with patch.object(sm, "_send_and_capture", return_value=(True, "", None)):
            for _ in range(4):
                nxt = sm._do_process()
                self.assertEqual(nxt, State.PROCESS)
                self.assertEqual(sm.session["consecutive_errors"], 0)

        # read_only mode denials also never trip circuit breaker
        sm_ro = AgentStateMachine(_make_settings(self.tmp_root / "sm_ro"), mode_override="read_only")
        sm_ro.state = State.PROCESS
        sm_ro.session["first_run"] = False
        sm_ro.session["turn"] = 1
        atomic_write_json(
            sm_ro.incoming_path,
            {
                "protocol_version": 1,
                "calls": [{"id": "c1", "tool": "write_file", "args": {"path": "blocked.txt", "content": "x"}}],
            },
        )
        with patch.object(sm_ro, "_send_and_capture", return_value=(True, "", None)):
            for _ in range(4):
                nxt = sm_ro._do_process()
                self.assertEqual(nxt, State.PROCESS)
                self.assertEqual(sm_ro.session["consecutive_errors"], 0)

    def test_state_machine_abort_transitions_to_exit(self) -> None:
        io = _MockIO(["q"])
        gate = PermissionGate("guarded", input_fn=io.input_fn, output_fn=io.output_fn)
        sm = AgentStateMachine(_make_settings(self.tmp_root / "sm_abort"), permission_gate=gate)
        sm.state = State.PROCESS
        sm.session["first_run"] = False
        sm.session["turn"] = 1
        atomic_write_json(
            sm.incoming_path,
            {
                "protocol_version": 1,
                "calls": [{"id": "c1", "tool": "run_command", "args": {"cmd": "echo hi"}}],
            },
        )
        nxt = sm._do_process()
        self.assertEqual(nxt, State.EXIT)
        self.assertIn("Aborted", getattr(sm, "_finish_summary", ""))

    def test_main_cli_mode_flag_and_invalid_settings_guard(self) -> None:
        parsed = core_main.build_arg_parser().parse_args(["--mode", "guarded"])
        self.assertEqual(parsed.mode, "guarded")
        with self.assertRaises(SystemExit):
            core_main.build_arg_parser().parse_args(["--mode", "invalid"])

        bad_dir = self.tmp_root / "bad_cfg"
        with self.assertRaises(ValueError):
            AgentStateMachine(_make_settings(bad_dir), mode_override="invalid")
        self.assertFalse((bad_dir / "ipc").exists())
        self.assertFalse((bad_dir / "state").exists())
