from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from core import history as core_history
from core import main as core_main
from core.history import (
    RunHistory,
    find_last_modifying_run,
    list_runs,
    undo_run,
    validate_run_id,
)
from core.permissions import PermissionGate
from core.sandbox import WorkspaceSandbox
from core.sanitizer import atomic_write_json, safe_read_json
from core.state_machine import AgentStateMachine, State
from core.tools import ToolDispatcher

LIMITS = {
    "max_turns": 10,
    "max_consecutive_errors": 3,
    "default_command_timeout_sec": 5,
    "max_command_timeout_sec": 15,
    "max_output_chars": 2000,
    "output_head_chars": 500,
    "output_tail_chars": 1000,
    "max_file_read_lines": 50,
    "max_list_dir_entries": 100,
    "max_list_dir_depth": 4,
    "max_tool_calls_per_turn": 8,
}


def _make_settings(tmp_root: Path, max_runs_kept: int = 20) -> dict:
    return {
        "paths": {
            "base_dir": str(tmp_root),
            "workspace_root": "workspace",
            "ipc_dir": "ipc",
            "state_dir": "state",
            "log_file": "logs/agent.log",
        },
        "limits": dict(LIMITS),
        "history": {"max_runs_kept": max_runs_kept},
        "orchestrator": {
            "poll_interval_ms": 50,
            "capture_timeout_sec": 5,
            "auto_exit_on_finish": True,
        },
        "ahk": {
            "quit_ahk_on_finish": False,
        },
    }


class TestHistoryBackupsAndUndo(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name).resolve()
        self.state_dir = self.tmp_root / "state"
        self.ws_dir = self.tmp_root / "ws"
        self.sandbox = WorkspaceSandbox(self.ws_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_validate_run_id_blocks_traversal(self) -> None:
        self.assertEqual(validate_run_id("20261223_150000_000_abcdef"), "20261223_150000_000_abcdef")
        for bad in ("", "../oops", "a/b", "a\\b", "..", "bad id!"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_run_id(bad)

    def test_backup_on_overwrite_and_replace_preserves_original_bytes(self) -> None:
        target_crlf = self.ws_dir / "note.txt"
        orig_bytes = b"first\r\nsecond\r\n"
        target_crlf.write_bytes(orig_bytes)

        target_rep = self.ws_dir / "app.py"
        target_rep.write_text("a = 1\nb = 2\n", encoding="utf-8")

        hist = RunHistory(self.state_dir, run_id="20261223_100000_000_aaa111")
        hist.start_run(self.ws_dir, mode="auto", task_preview="test backups")
        disp = ToolDispatcher(self.sandbox, LIMITS, run_history=hist)

        out1 = disp.execute_batch(
            [
                {"id": "c1", "tool": "write_file", "args": {"path": "note.txt", "content": "overwritten\n"}},
                {"id": "c2", "tool": "replace_in_file", "args": {"path": "app.py", "search": "a = 1", "replace": "a = 10"}},
            ],
            turn=1,
        )
        self.assertTrue(all(r["ok"] for r in out1.results))
        self.assertEqual(out1.results[0]["data"]["backup_rel"], "turn_1/note.txt")
        self.assertEqual(out1.results[1]["data"]["backup_rel"], "turn_1/app.py")

        # Second edit in same run must record an extra snapshot while keeping the original pre-run backup_rel
        out2 = disp.execute_batch(
            [
                {"id": "c3", "tool": "replace_in_file", "args": {"path": "app.py", "search": "b = 2", "replace": "b = 20"}},
            ],
            turn=2,
        )
        self.assertTrue(out2.results[0]["ok"])
        self.assertEqual(out2.results[0]["data"]["backup_rel"], "turn_2/app.py")

        # Third edit in same turn must not collide with turn_2/app.py
        out3 = disp.execute_batch(
            [
                {"id": "c4", "tool": "replace_in_file", "args": {"path": "app.py", "search": "a = 10", "replace": "a = 99"}},
            ],
            turn=2,
        )
        self.assertTrue(out3.results[0]["ok"])
        self.assertEqual(out3.results[0]["data"]["backup_rel"], "turn_2/app.edit2.py")

        # Backups live under state/backups/<run_id>/turn_<N>/, never in workspace
        backup_note = self.state_dir / "backups" / hist.run_id / "turn_1" / "note.txt"
        self.assertEqual(backup_note.read_bytes(), orig_bytes)
        self.assertFalse((self.ws_dir / "backups").exists())
        self.assertFalse((self.ws_dir / "manifest.json").exists())

        manifest = safe_read_json(hist.manifest_path)
        self.assertEqual(manifest["files"]["app.py"]["action"], "modified")
        self.assertEqual(manifest["files"]["app.py"]["backup_rel"], "turn_1/app.py")
        self.assertEqual(len(manifest["files"]["app.py"]["snapshots"]), 3)
        self.assertEqual(manifest["files"]["app.py"]["last_turn"], 2)

        # Dry run leaves workspace untouched
        dry = undo_run(self.state_dir, hist.run_id, dry_run=True)
        self.assertTrue(dry["ok"])
        self.assertEqual(sorted(dry["would_restore"]), ["app.py", "note.txt"])
        self.assertEqual(target_crlf.read_text(encoding="utf-8"), "overwritten\n")
        self.assertIn("a = 99", target_rep.read_text(encoding="utf-8"))

        # Actual restore brings back exact original bytes (including CRLF)
        res = undo_run(self.state_dir, hist.run_id, dry_run=False)
        self.assertTrue(res["ok"])
        self.assertEqual(sorted(res["restored"]), ["app.py", "note.txt"])
        self.assertEqual(target_crlf.read_bytes(), orig_bytes)
        self.assertEqual(target_rep.read_text(encoding="utf-8"), "a = 1\nb = 2\n")

        # Re-undoing is rejected cleanly
        again = undo_run(self.state_dir, hist.run_id)
        self.assertFalse(again["ok"])
        self.assertIn("already been undone", again["error"])

    def test_newly_created_file_tracking_and_safe_undo(self) -> None:
        hist = RunHistory(self.state_dir, run_id="20261223_100500_000_bbb222")
        disp = ToolDispatcher(self.sandbox, LIMITS, run_history=hist)

        disp.execute_batch(
            [
                {"id": "c1", "tool": "write_file", "args": {"path": "sub/clean.txt", "content": "hello\n"}},
                {"id": "c2", "tool": "write_file", "args": {"path": "sub/edited_later.txt", "content": "v1\n"}},
            ],
            turn=1,
        )
        # Editing a file created earlier in the same run must keep action="created"
        disp.execute_batch(
            [
                {"id": "c3", "tool": "replace_in_file", "args": {"path": "sub/clean.txt", "search": "hello", "replace": "hello world"}},
            ],
            turn=2,
        )
        manifest = safe_read_json(hist.manifest_path)
        self.assertEqual(manifest["files"]["sub/clean.txt"]["action"], "created")
        self.assertEqual(manifest["files"]["sub/edited_later.txt"]["action"], "created")

        # Simulate user modifying one created file after the run finished
        edited = self.ws_dir / "sub/edited_later.txt"
        edited.write_text("user edit\n", encoding="utf-8")

        dry = undo_run(self.state_dir, hist.run_id, dry_run=True)
        self.assertEqual(dry["would_delete"], ["sub/clean.txt"])
        self.assertEqual(dry["skipped_modified"], ["sub/edited_later.txt"])
        self.assertTrue(dry["warnings"])
        self.assertTrue((self.ws_dir / "sub/clean.txt").exists())

        res = undo_run(self.state_dir, hist.run_id, dry_run=False, force=False)
        self.assertTrue(res["ok"])
        self.assertFalse((self.ws_dir / "sub/clean.txt").exists())
        self.assertTrue(edited.exists())
        self.assertEqual(edited.read_text(encoding="utf-8"), "user edit\n")
        self.assertEqual(safe_read_json(hist.manifest_path)["status"], "partially_undone")

        # Force undo deletes the remaining modified file
        res_force = undo_run(self.state_dir, hist.run_id, dry_run=False, force=True)
        self.assertTrue(res_force["ok"])
        self.assertFalse(edited.exists())
        self.assertEqual(safe_read_json(hist.manifest_path)["status"], "undone")

    def test_backup_failure_refuses_destructive_overwrite(self) -> None:
        target = self.ws_dir / "important.txt"
        target.write_text("ORIGINAL", encoding="utf-8")
        hist = RunHistory(self.state_dir, run_id="20261223_101000_000_ccc333")
        disp = ToolDispatcher(self.sandbox, LIMITS, run_history=hist)

        with patch.object(core_history, "_atomic_write_bytes", side_effect=OSError("disk full")):
            out = disp.execute_batch(
                [
                    {"id": "c1", "tool": "write_file", "args": {"path": "important.txt", "content": "WIPED"}},
                    {"id": "c2", "tool": "replace_in_file", "args": {"path": "important.txt", "search": "ORIG", "replace": "NEW"}},
                ],
                turn=1,
            )

        self.assertFalse(out.results[0]["ok"])
        self.assertTrue(out.results[0]["backup_failed"])
        self.assertFalse(out.results[1]["ok"])
        self.assertTrue(out.results[1]["backup_failed"])
        self.assertEqual(target.read_text(encoding="utf-8"), "ORIGINAL")

    def test_jsonl_ledger_truncation_and_retention_pruning(self) -> None:
        for idx, rid in enumerate(
            ["20261223_090000_000_r00001", "20261223_090100_000_r00002", "20261223_090200_000_r00003"],
            start=1,
        ):
            h = RunHistory(self.state_dir, max_runs_kept=2, run_id=rid)
            h.start_run(self.ws_dir, mode="auto", task_preview="t" * 600)
            h.manifest["started_at"] = f"2026-12-23T09:0{idx}:00"
            h._save_manifest()
            h.record_tool_call(
                turn=1,
                call_id="c1",
                tool="run_command",
                args={"cmd": "echo " + "x" * 500, "shell": "cmd", "timeout": 5},
                permission_decision="allow",
                ok=True,
                data={"exit_code": 0, "timed_out": False, "stdout": "y" * 500, "stderr": ""},
            )
            h.end_run(status="completed", turns_used=1, mode="auto", finish_summary="done")

        # Only 2 newest backup dirs remain; oldest ledger still shows up as pruned in list_runs
        backup_dirs = sorted(p.name for p in (self.state_dir / "backups").iterdir() if p.is_dir())
        self.assertEqual(backup_dirs, ["20261223_090100_000_r00002", "20261223_090200_000_r00003"])

        runs = list_runs(self.state_dir)
        self.assertEqual(len(runs), 3)
        oldest = next(r for r in runs if r["run_id"] == "20261223_090000_000_r00001")
        self.assertFalse(oldest["has_backup"])

        # Verify JSONL entry fields and output truncation
        ledger_lines = [
            json.loads(ln)
            for ln in (self.state_dir / "history" / "20261223_090200_000_r00003.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual([ev["event"] for ev in ledger_lines], ["run_start", "tool_call", "run_end"])
        self.assertIn("... (+", ledger_lines[0]["task_preview"])
        self.assertIn("... (+", ledger_lines[1]["args"]["cmd"])
        self.assertIn("... (+", ledger_lines[1]["output"]["stdout"])

    def test_state_machine_exit_summary_and_counts(self) -> None:
        settings = _make_settings(self.tmp_root / "sm_run")
        io_answers = ["n", "nope"]

        def fake_input(_: str) -> str:
            return io_answers.pop(0)

        # Allow write_file/run_command, ask on replace_in_file so we can test denial count
        gate = PermissionGate(
            "guarded",
            overrides={"write_file": "allow", "run_command": "allow", "replace_in_file": "ask"},
            input_fn=fake_input,
            output_fn=lambda _: None,
        )
        sm = AgentStateMachine(settings, permission_gate=gate)
        (sm.sandbox.root / "existing.txt").write_text("old\n", encoding="utf-8")
        sm.state = State.PROCESS
        sm.session["first_run"] = False
        sm.session["turn"] = 1

        atomic_write_json(
            sm.incoming_path,
            {
                "protocol_version": 1,
                "calls": [
                    {"id": "c1", "tool": "write_file", "args": {"path": "created.txt", "content": "new\n"}},
                    {"id": "c2", "tool": "write_file", "args": {"path": "existing.txt", "content": "updated\n"}},
                    {"id": "c3", "tool": "replace_in_file", "args": {"path": "existing.txt", "search": "updated", "replace": "x"}},
                    {"id": "c4", "tool": "run_command", "args": {"cmd": "echo hi", "shell": "cmd", "timeout": 5}},
                    {"id": "c5", "tool": "read_file", "args": {"path": "missing_file.txt"}},
                    {"id": "c6", "tool": "finish", "args": {"summary": "all set"}},
                ],
            },
        )

        nxt = sm._do_process()
        self.assertEqual(nxt, State.EXIT)
        buf = io.StringIO()
        with redirect_stdout(buf):
            sm._do_exit()
        out_text = buf.getvalue()
        self.assertIn(sm.run_history.run_id, out_text)
        self.assertIn("Mode:           guarded", out_text)
        self.assertIn("Turns used:     1", out_text)
        self.assertIn("Files created:  1", out_text)
        self.assertIn("Files modified: 1", out_text)
        self.assertIn("Commands run:   1", out_text)
        self.assertIn("Denials:        1 (user: 1, policy: 0)", out_text)
        self.assertIn("Errors:         1", out_text)
        self.assertIn(f"--undo-run {sm.run_history.run_id}", out_text)

        # _do_exit() removes state/session.json automatically
        self.assertFalse(sm.session_path.exists())

        # find_last_modifying_run picks this run
        self.assertEqual(find_last_modifying_run(sm.state_dir), sm.run_history.run_id)

    def test_cli_list_runs_undo_last_and_dry_run(self) -> None:
        base = self.tmp_root / "cli_test"
        ws = base / "ws"
        ws.mkdir(parents=True, exist_ok=True)
        (ws / "demo.txt").write_text("before", encoding="utf-8")
        settings = _make_settings(base)

        h1 = RunHistory(base / "state", run_id="20261223_110000_000_run001")
        disp = ToolDispatcher(WorkspaceSandbox(ws), LIMITS, run_history=h1)
        disp.execute_batch(
            [{"id": "c1", "tool": "write_file", "args": {"path": "demo.txt", "content": "after"}}],
            turn=1,
        )
        h1.end_run(status="completed", turns_used=1, mode="auto")

        # A newer read-only run must be skipped by --undo-last
        h2 = RunHistory(base / "state", run_id="20261223_110500_000_run002")
        h2.start_run(ws, mode="read_only", task_preview="inspect only")
        h2.end_run(status="completed", turns_used=1, mode="read_only")

        with patch.object(core_main, "safe_read_json", return_value=settings):
            out_list = io.StringIO()
            with redirect_stdout(out_list):
                rc_list = core_main.main(["--list-runs"])
            self.assertEqual(rc_list, 0)
            self.assertIn("20261223_110000_000_run001", out_list.getvalue())
            self.assertIn("20261223_110500_000_run002", out_list.getvalue())

            out_dry = io.StringIO()
            with redirect_stdout(out_dry):
                rc_dry = core_main.main(["--undo-last", "--dry-run"])
            self.assertEqual(rc_dry, 0)
            self.assertIn("20261223_110000_000_run001", out_dry.getvalue())
            self.assertIn("Would restore", out_dry.getvalue())
            self.assertEqual((ws / "demo.txt").read_text(encoding="utf-8"), "after")

            out_undo = io.StringIO()
            with redirect_stdout(out_undo):
                rc_undo = core_main.main(["--undo-last"])
            self.assertEqual(rc_undo, 0)
            self.assertEqual((ws / "demo.txt").read_text(encoding="utf-8"), "before")

            err_bad = io.StringIO()
            with redirect_stderr(err_bad):
                rc_bad = core_main.main(["--undo-run", "../escape"])
            self.assertEqual(rc_bad, 1)
            self.assertIn("Invalid run_id", err_bad.getvalue())

    def test_gitignore_excludes_backups_and_history(self) -> None:
        gi = (Path(__file__).resolve().parent.parent / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("state/backups/", gi)
        self.assertIn("state/history/", gi)
