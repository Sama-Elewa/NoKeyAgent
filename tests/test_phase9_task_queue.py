from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.gui import GuiController
from core.state_machine import AgentStateMachine, State
from core.task_queue import (
    SCHEMA_VERSION,
    STANDALONE_TASK_NOTE,
    QueueError,
    QueueItem,
    TaskQueue,
    add_item,
    clear_queue,
    create_queue,
    delete_queue_file,
    edit_item,
    format_queue_progress,
    load_queue,
    mark_done,
    mark_failed,
    mark_paused,
    mark_running,
    mark_skipped,
    move_down,
    move_up,
    next_pending,
    queue_path,
    remaining_pending_count,
    remove_item,
    reset_item_for_retry,
    save_queue,
)


def _make_settings(base: Path, *, quit_ahk: bool = True, poll_ms: int = 20) -> dict:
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
        "ahk": {"quit_ahk_on_finish": quit_ahk},
    }


def _init_workspace(base: Path) -> Path:
    ws = base / "workspace"
    ipc = base / "ipc"
    state = base / "state"
    logs = base / "logs"
    for d in (ws, ipc, state, logs):
        d.mkdir(parents=True, exist_ok=True)
    (ipc / "prompt_init.txt").write_text(
        "System prompt.\n\n--- INITIAL CONTEXT ---\n",
        encoding="utf-8",
    )
    return ws


class _FakeMachine:
    def __init__(
        self,
        script: dict,
        record: list[dict],
        *args,
        stop_event: threading.Event | None = None,
        on_status_change=None,
        on_log=None,
        on_finish=None,
        quit_ahk_on_exit: bool | None = None,
        standalone_task_notice: str | None = None,
        fail_on_blocked: bool = False,
        **kwargs,
    ) -> None:
        self.script = script
        self.record = record
        self.stop_event = stop_event or threading.Event()
        self._on_status_change = on_status_change
        self._on_log = on_log
        self._on_finish = on_finish
        self.quit_ahk_on_exit = quit_ahk_on_exit
        self.standalone_task_notice = standalone_task_notice
        self.fail_on_blocked = fail_on_blocked
        self.settings = args[0]
        base = Path(self.settings["paths"]["base_dir"])
        self.session_path = base / "state" / "session.json"
        self.task_path = base / "ipc" / "task.txt"
        self.status_path = base / "ipc" / "status.json"
        self.ahk_event_path = base / "ipc" / "ahk_event.json"
        self.session = {"turn": 0}
        self._run_status = "completed"
        self._finish_summary = ""
        self.last_run_summary: dict | None = None

    def request_stop(self, reason: str = "Stopped by user.") -> None:
        self._finish_summary = reason
        self.stop_event.set()

    def run(self) -> None:
        task_text = self.task_path.read_text(encoding="utf-8").strip()
        session_existed_at_start = self.session_path.exists()
        call_num = len(self.record) + 1
        entry = {
            "call": call_num,
            "task": task_text,
            "session_existed_at_start": session_existed_at_start,
            "quit_ahk_on_exit": self.quit_ahk_on_exit,
            "standalone_task_notice": self.standalone_task_notice,
            "fail_on_blocked": self.fail_on_blocked,
        }
        self.record.append(entry)
        self.session_path.write_text(json.dumps({"turn": 2}), encoding="utf-8")

        outcome = self.script.get("outcomes", []).pop(0) if self.script.get("outcomes") else "ok"
        if callable(outcome):
            outcome = outcome(self, entry)

        run_id = f"run_{call_num:03d}"
        if outcome == "fail":
            self._run_status = "failed"
            self._finish_summary = f"Task failed: {task_text}"
        elif outcome == "abort" or self.stop_event.is_set():
            self._run_status = "aborted"
            self._finish_summary = self._finish_summary or "Stopped by user."
        elif outcome == "crash":
            raise RuntimeError(f"Boom on {task_text}")
        else:
            self._run_status = "completed"
            self._finish_summary = f"Finished {task_text}"

        cmd = "quit_ahk" if self.quit_ahk_on_exit else "notify"
        self.status_path.write_text(
            json.dumps({"command": cmd, "command_id": call_num, "state": "exit"}),
            encoding="utf-8",
        )
        self.last_run_summary = {
            "run_id": run_id,
            "status": self._run_status,
            "finish_summary": self._finish_summary,
        }
        if self._on_finish:
            self._on_finish(dict(self.last_run_summary))


def _wait_until_idle(ctrl: GuiController, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while ctrl.running and time.monotonic() < deadline:
        time.sleep(0.02)
    if ctrl.running:
        raise AssertionError("GuiController worker did not finish in time.")


class TestTaskQueueModel(unittest.TestCase):
    def test_persistence_crud_reorder_and_progress(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td) / "state"
            q = create_queue(["First task", "Second task", "Third task"])
            self.assertEqual(format_queue_progress(q), "Queue: 3 pending / 3")
            self.assertEqual(remaining_pending_count(q), 3)

            ids = [it.id for it in q.items]
            mark_running(q, ids[1])
            self.assertEqual(q.active_index, 1)
            self.assertEqual(format_queue_progress(q), "Task 2 / 3")

            self.assertEqual(move_up(q, ids[1]), 0)
            self.assertEqual(q.active_index, 0)
            self.assertEqual(move_down(q, ids[1]), 1)
            self.assertEqual(q.active_index, 1)

            edit_item(q, ids[2], "  Third task edited  ")
            self.assertEqual(q.items[2].text, "Third task edited")

            mark_done(q, ids[0], run_id="r1", summary="ok")
            mark_failed(q, ids[1], error="bad json", run_id="r2")
            self.assertEqual(q.items[1].status, "failed")
            reset_item_for_retry(q, ids[1])
            self.assertEqual(q.items[1].status, "pending")
            self.assertIsNone(q.items[1].error)

            mark_skipped(q, ids[2], reason="skip")
            saved = save_queue(state_dir, q)
            self.assertEqual(saved, queue_path(state_dir))

            reloaded = load_queue(state_dir)
            self.assertEqual(reloaded.schema_version, SCHEMA_VERSION)
            self.assertEqual(reloaded.to_dict(), q.to_dict())

            removed_done = clear_queue(reloaded, completed_only=True)
            self.assertEqual(removed_done, 2)
            self.assertEqual(len(reloaded.items), 1)
            self.assertEqual(reloaded.items[0].id, ids[1])

            mark_paused(reloaded, ids[1], error="interrupted")
            self.assertEqual(reloaded.items[0].status, "paused")
            remove_item(reloaded, ids[1])
            self.assertIsNone(reloaded.active_index)
            self.assertIsNone(next_pending(reloaded))
            self.assertEqual(format_queue_progress(reloaded), "Queue: empty")
            self.assertTrue(delete_queue_file(state_dir))
            self.assertFalse(delete_queue_file(state_dir))

    def test_validation_rejects_invalid_schema_and_items(self) -> None:
        with self.assertRaises(QueueError):
            TaskQueue.from_dict({"schema_version": 99, "items": []})
        with self.assertRaises(QueueError):
            TaskQueue.from_dict({"items": []})
        with self.assertRaises(QueueError):
            QueueItem(id="q1", text="   ")
        with self.assertRaises(QueueError):
            QueueItem(id="q1", text="ok", status="bogus")
        with self.assertRaises(QueueError):
            TaskQueue(
                items=[
                    QueueItem(id="dup", text="a"),
                    QueueItem(id="dup", text="b"),
                ]
            )
        with self.assertRaises(QueueError):
            TaskQueue(items=[QueueItem(id="a", text="x")], active_index=3)


class TestStateMachineQueueHooks(unittest.TestCase):
    def test_standalone_notice_injected_only_when_set(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            _init_workspace(base)
            settings = _make_settings(base)
            m1 = AgentStateMachine(settings)
            p1 = m1._build_initial_outgoing("Task A")
            ctx1 = json.loads(p1.split("--- INITIAL CONTEXT ---", 1)[1])
            self.assertNotIn("note", ctx1)

            m2 = AgentStateMachine(settings, standalone_task_notice=STANDALONE_TASK_NOTE)
            p2 = m2._build_initial_outgoing("Task B")
            ctx2 = json.loads(p2.split("--- INITIAL CONTEXT ---", 1)[1])
            self.assertEqual(ctx2["note"], STANDALONE_TASK_NOTE)

    def test_fail_on_blocked_and_quit_ahk_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            _init_workspace(base)
            settings = _make_settings(base, quit_ahk=True)

            m = AgentStateMachine(
                settings,
                quit_ahk_on_exit=False,
                fail_on_blocked=True,
            )
            m._last_block_reason = "capture timed out"
            self.assertEqual(m._do_blocked_suspended(), State.EXIT)
            self.assertEqual(m._run_status, "failed")
            m._do_exit()
            status = json.loads((base / "ipc" / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["command"], "notify")
            self.assertIsNotNone(m.last_run_summary)
            self.assertEqual(m.last_run_summary["status"], "failed")

            m2 = AgentStateMachine(settings, quit_ahk_on_exit=True)
            m2._finish_summary = "all done"
            m2._do_exit()
            status2 = json.loads((base / "ipc" / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status2["command"], "quit_ahk")


class TestGuiControllerQueueExecution(unittest.TestCase):
    def _make_controller(self, base: Path, script: dict, record: list[dict]) -> GuiController:
        _init_workspace(base)
        settings = _make_settings(base, quit_ahk=True)

        def factory(*args, **kwargs):
            return _FakeMachine(script, record, *args, **kwargs)

        return GuiController(settings, repo_root=REPO_ROOT, machine_factory=factory)

    def test_auto_advance_resets_session_adds_note_and_gates_quit_ahk(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            record: list[dict] = []
            script = {"outcomes": ["ok", "ok", "ok"]}
            ctrl = self._make_controller(base, script, record)
            (base / "state" / "session.json").write_text(json.dumps({"turn": 9}), encoding="utf-8")

            ctrl.add_queue_task("Task 1")
            ctrl.add_queue_task("Task 2")
            ctrl.add_queue_task("Task 3")
            ctrl.start_queue(auto_advance=True, auto_trigger=False)
            _wait_until_idle(ctrl)

            self.assertEqual([r["task"] for r in record], ["Task 1", "Task 2", "Task 3"])
            self.assertTrue(all(not r["session_existed_at_start"] for r in record))
            self.assertTrue(all(r["quit_ahk_on_exit"] is False for r in record))
            self.assertTrue(all(r["fail_on_blocked"] is True for r in record))
            self.assertIsNone(record[0]["standalone_task_notice"])
            self.assertEqual(record[1]["standalone_task_notice"], STANDALONE_TASK_NOTE)
            self.assertEqual(record[2]["standalone_task_notice"], STANDALONE_TASK_NOTE)
            self.assertFalse((base / "state" / "session.json").exists())

            status = json.loads((base / "ipc" / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["command"], "quit_ahk")
            q, _ = ctrl.load_task_queue()
            self.assertEqual([it.status for it in q.items], ["done", "done", "done"])
            self.assertIsNone(q.active_index)
            evts = ctrl.drain_events()
            self.assertTrue(any(e.get("type") == "queue_complete" for e in evts))

    def test_pause_after_current_and_manual_advance_do_not_quit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            record: list[dict] = []
            script = {"outcomes": ["ok", "ok"]}
            ctrl = self._make_controller(base, script, record)
            ctrl.add_queue_task("Task A")
            ctrl.add_queue_task("Task B")
            ctrl.set_queue_pause_after_current(True)

            ctrl.start_queue(auto_advance=True, auto_trigger=False)
            _wait_until_idle(ctrl)

            self.assertEqual(len(record), 1)
            q, _ = ctrl.load_task_queue()
            self.assertEqual([it.status for it in q.items], ["done", "pending"])
            self.assertFalse(q.pause_after_current)
            status = json.loads((base / "ipc" / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["command"], "notify")

            ctrl.set_queue_auto_advance(False)
            ctrl.start_queue(auto_trigger=False)
            _wait_until_idle(ctrl)
            self.assertEqual(len(record), 2)
            self.assertIsNone(record[1]["standalone_task_notice"])
            status2 = json.loads((base / "ipc" / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status2["command"], "quit_ahk")

    def test_manual_advance_false_pauses_between_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            record: list[dict] = []
            script = {"outcomes": ["ok", "ok"]}
            ctrl = self._make_controller(base, script, record)
            ctrl.add_queue_task("One")
            ctrl.add_queue_task("Two")
            ctrl.start_queue(auto_advance=False, auto_trigger=False)
            _wait_until_idle(ctrl)

            self.assertEqual(len(record), 1)
            status = json.loads((base / "ipc" / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["command"], "notify")
            evts = ctrl.drain_events()
            self.assertTrue(
                any(e.get("type") == "queue_paused" and e.get("reason") == "manual_advance" for e in evts)
            )

    def test_failure_retry_and_skip_flows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            record: list[dict] = []
            script = {"outcomes": ["ok", "fail", "ok", "ok"]}
            ctrl = self._make_controller(base, script, record)
            ctrl.add_queue_task("T1")
            ctrl.add_queue_task("T2")
            ctrl.add_queue_task("T3")
            ctrl.start_queue(auto_advance=True, auto_trigger=False)
            _wait_until_idle(ctrl)

            q, _ = ctrl.load_task_queue()
            self.assertEqual([it.status for it in q.items], ["done", "failed", "pending"])
            status = json.loads((base / "ipc" / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["command"], "notify")

            ctrl.retry_failed_task(auto_trigger=False)
            _wait_until_idle(ctrl)
            q2, _ = ctrl.load_task_queue()
            self.assertEqual([it.status for it in q2.items], ["done", "done", "done"])
            status2 = json.loads((base / "ipc" / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status2["command"], "quit_ahk")

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            record2: list[dict] = []
            script2 = {"outcomes": ["fail", "ok"]}
            ctrl2 = self._make_controller(base, script2, record2)
            ctrl2.add_queue_task("FailMe")
            ctrl2.add_queue_task("RunMe")
            ctrl2.start_queue(auto_advance=True, auto_trigger=False)
            _wait_until_idle(ctrl2)
            q3, _ = ctrl2.load_task_queue()
            self.assertEqual([it.status for it in q3.items], ["failed", "pending"])

            ctrl2.skip_failed_task(auto_trigger=False)
            _wait_until_idle(ctrl2)
            q4, _ = ctrl2.load_task_queue()
            self.assertEqual([it.status for it in q4.items], ["skipped", "done"])
            status3 = json.loads((base / "ipc" / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status3["command"], "quit_ahk")

    def test_recover_running_on_reload_and_explicit_stop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            record: list[dict] = []
            script = {"outcomes": ["abort"]}
            ctrl = self._make_controller(base, script, record)
            ctrl.add_queue_task("StopMe")
            ctrl.add_queue_task("After")
            ctrl.start_queue(auto_advance=True, auto_trigger=False)
            _wait_until_idle(ctrl)
            q, _ = ctrl.load_task_queue()
            self.assertEqual([it.status for it in q.items], ["paused", "pending"])
            status = json.loads((base / "ipc" / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["command"], "quit_ahk")

            q_stale = create_queue(["Stale"])
            mark_running(q_stale, q_stale.items[0].id)
            save_queue(base / "state", q_stale)
            recovered, warn = ctrl.load_task_queue(recover_running=True)
            self.assertEqual(warn, "")
            self.assertEqual(recovered.items[0].status, "paused")


if __name__ == "__main__":
    unittest.main()
