from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from core import main as core_main
from core.sanitizer import atomic_write_json, atomic_write_text, safe_read_json
from core.skills import (
    DEFAULT_SKILLS_DIR,
    MAX_PROMPT_CHARS,
    SkillError,
    format_skill_summary,
    format_skills_table,
    list_skills,
    load_skill,
    resolve_skill_preset,
    validate_skill_name,
)
from core.state_machine import AgentStateMachine, State

REPO_ROOT = Path(__file__).resolve().parent.parent

LIMITS = {
    "max_turns": 10,
    "max_consecutive_errors": 3,
    "default_command_timeout_sec": 5,
    "max_command_timeout_sec": 15,
    "max_output_chars": 400,
    "output_head_chars": 150,
    "output_tail_chars": 150,
    "max_file_read_lines": 20,
    "max_list_dir_entries": 100,
    "max_list_dir_depth": 4,
    "max_tool_calls_per_turn": 8,
}


def _make_settings(tmp_root: Path, *, preset: str = "auto") -> dict:
    return {
        "paths": {
            "base_dir": str(tmp_root),
            "workspace_root": "workspace",
            "ipc_dir": "ipc",
            "state_dir": "state",
            "log_file": "logs/agent.log",
        },
        "limits": dict(LIMITS),
        "permissions": {
            "preset": preset,
            "overrides": {},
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


def _write_skill(
    skills_root: Path,
    folder_name: str,
    manifest: dict | str | None,
    prompt: str | None = "Concise skill instructions.",
) -> Path:
    d = skills_root / folder_name
    d.mkdir(parents=True, exist_ok=True)
    if manifest is not None:
        if isinstance(manifest, str):
            (d / "skill.json").write_text(manifest, encoding="utf-8")
        else:
            (d / "skill.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    if prompt is not None:
        (d / "prompt.md").write_text(prompt, encoding="utf-8")
    return d


def _valid_manifest(name: str = "sample_skill", **overrides) -> dict:
    base: dict = {
        "name": name,
        "description": "Sample declarative skill.",
        "default_workflow": "plan",
        "recommended_preset": "guarded",
        "declares_read": ["Text files (read_file)"],
        "declares_write": ["Edited text files"],
        "needs_commands": False,
    }
    base.update(overrides)
    return base


class _MockIO:
    def __init__(self, answers: list[str]) -> None:
        self.answers = list(answers)
        self.outputs: list[str] = []

    def input_fn(self, prompt: str) -> str:
        if not self.answers:
            raise AssertionError(f"Unexpected prompt: {prompt}")
        return self.answers.pop(0)

    def output_fn(self, msg: str = "") -> None:
        self.outputs.append(str(msg))


class TestSkillsShelf(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name).resolve()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_builtin_skills_load_and_match_spec(self) -> None:
        skills = list_skills(DEFAULT_SKILLS_DIR)
        by_name = {s.name: s for s in skills}
        self.assertEqual(
            set(by_name.keys()),
            {"folder_brief", "draft_from_notes", "tidy_folder_plan", "debug_project"},
        )

        self.assertEqual(by_name["folder_brief"].default_workflow, "ask")
        self.assertEqual(by_name["folder_brief"].recommended_preset, "read_only")
        self.assertEqual(by_name["folder_brief"].declares_write, ())
        self.assertFalse(by_name["folder_brief"].needs_commands)

        self.assertEqual(by_name["draft_from_notes"].default_workflow, "plan")
        self.assertEqual(by_name["draft_from_notes"].recommended_preset, "guarded")
        self.assertTrue(by_name["draft_from_notes"].declares_write)
        self.assertFalse(by_name["draft_from_notes"].needs_commands)

        self.assertEqual(by_name["tidy_folder_plan"].default_workflow, "plan")
        self.assertEqual(by_name["tidy_folder_plan"].recommended_preset, "guarded")
        self.assertTrue(by_name["tidy_folder_plan"].needs_commands)

        self.assertEqual(by_name["debug_project"].default_workflow, "plan")
        self.assertEqual(by_name["debug_project"].recommended_preset, "guarded")
        self.assertTrue(by_name["debug_project"].needs_commands)

        # Ensure prompts stay concise and no Python code lives inside skills/
        for s in skills:
            self.assertLessEqual(len(s.prompt), MAX_PROMPT_CHARS)
            self.assertTrue(s.declares_read)
        py_files = list(DEFAULT_SKILLS_DIR.rglob("*.py"))
        self.assertEqual(py_files, [])

        table = format_skills_table(skills)
        for name in by_name:
            self.assertIn(name, table)

    def test_validate_skill_name_rejects_traversal_and_unsafe_names(self) -> None:
        for ok_name in ("a", "folder_brief", "my-skill-2", "a_b_c"):
            with self.subTest(ok=ok_name):
                self.assertEqual(validate_skill_name(ok_name), ok_name)

        bad_names = [
            "",
            "..",
            "../folder_brief",
            "..\\folder_brief",
            "sub/skill",
            "sub\\skill",
            "skill..name",
            "UpperCase",
            "_leading",
            "has space",
            "bad\x00name",
            "CON",
            "nul",
            "com1",
            "a" * 65,
            123,
            None,
        ]
        for bad in bad_names:
            with self.subTest(bad=bad):
                with self.assertRaises(SkillError):
                    validate_skill_name(bad)

    def test_manifest_and_prompt_validation_errors(self) -> None:
        skills_root = self.tmp_root / "skills"
        skills_root.mkdir()

        # Missing skill.json and missing prompt.md
        _write_skill(skills_root, "no_manifest", manifest=None, prompt="hello")
        with self.assertRaises(SkillError):
            load_skill("no_manifest", skills_root)

        _write_skill(skills_root, "no_prompt", manifest=_valid_manifest("no_prompt"), prompt=None)
        with self.assertRaises(SkillError):
            load_skill("no_prompt", skills_root)

        # Empty prompt and overlong prompt
        _write_skill(skills_root, "empty_prompt", manifest=_valid_manifest("empty_prompt"), prompt="   \n")
        with self.assertRaises(SkillError):
            load_skill("empty_prompt", skills_root)

        _write_skill(
            skills_root,
            "long_prompt",
            manifest=_valid_manifest("long_prompt"),
            prompt="x" * (MAX_PROMPT_CHARS + 1),
        )
        with self.assertRaises(SkillError):
            load_skill("long_prompt", skills_root)

        # Invalid JSON and non-object JSON
        _write_skill(skills_root, "bad_json", manifest="{not json")
        with self.assertRaises(SkillError):
            load_skill("bad_json", skills_root)

        _write_skill(skills_root, "list_json", manifest="[]")
        with self.assertRaises(SkillError):
            load_skill("list_json", skills_root)

        # Missing field, unknown field, mismatched name, invalid enum/types
        bad_manifests = [
            ("missing_field", {k: v for k, v in _valid_manifest("missing_field").items() if k != "needs_commands"}),
            ("extra_field", _valid_manifest("extra_field", entry_point="run.py")),
            ("name_mismatch", _valid_manifest("other_name")),
            ("bad_wf", _valid_manifest("bad_wf", default_workflow="execute")),
            ("bad_preset", _valid_manifest("bad_preset", recommended_preset="yolo")),
            ("int_bool", _valid_manifest("int_bool", needs_commands=1)),
            ("str_bool", _valid_manifest("str_bool", needs_commands="true")),
            ("bad_read_list", _valid_manifest("bad_read_list", declares_read="files")),
            ("empty_write_item", _valid_manifest("empty_write_item", declares_write=["ok", "  "])),
            ("empty_desc", _valid_manifest("empty_desc", description="   ")),
            ("long_desc", _valid_manifest("long_desc", description="d" * 301)),
        ]
        for folder, manifest in bad_manifests:
            with self.subTest(case=folder):
                _write_skill(skills_root, folder, manifest=manifest)
                with self.assertRaises(SkillError):
                    load_skill(folder, skills_root)

    def test_declarative_only_and_symlink_escape_rejected(self) -> None:
        skills_root = self.tmp_root / "skills"
        skills_root.mkdir()
        marker = self.tmp_root / "executed.txt"
        d = _write_skill(skills_root, "safe_decl", _valid_manifest("safe_decl"))
        (d / "plugin.py").write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).write_text('boom')\nraise RuntimeError('should not run')\n",
            encoding="utf-8",
        )
        loaded = load_skill("safe_decl", skills_root)
        self.assertEqual(loaded.name, "safe_decl")
        self.assertFalse(marker.exists())

        # Symlink escape check (skip if OS disallows creating symlinks without privilege)
        outside = self.tmp_root / "outside_skill"
        _write_skill(self.tmp_root, "outside_skill", _valid_manifest("escape_link"))
        link_path = skills_root / "escape_link"
        try:
            os.symlink(outside, link_path, target_is_directory=True)
        except (OSError, NotImplementedError):
            return
        with self.assertRaises(SkillError):
            load_skill("escape_link", skills_root)

    def test_resolve_skill_preset_never_silently_upgrades_read_only(self) -> None:
        folder_brief = load_skill("folder_brief", DEFAULT_SKILLS_DIR)
        debug_project = load_skill("debug_project", DEFAULT_SKILLS_DIR)
        auto_skill = _write_skill(
            self.tmp_root / "skills",
            "auto_demo",
            _valid_manifest("auto_demo", default_workflow="do", recommended_preset="auto"),
        )
        auto_loaded = load_skill(auto_skill.name, self.tmp_root / "skills")

        # Implicit mode tightens overly permissive presets
        eff, note = resolve_skill_preset("auto", folder_brief, explicit_mode=False)
        self.assertEqual(eff, "read_only")
        self.assertIn("tightened from 'auto'", note)

        eff, note = resolve_skill_preset("auto", debug_project, explicit_mode=False)
        self.assertEqual(eff, "guarded")
        self.assertIn("tightened from 'auto'", note)

        # Implicit mode NEVER silently upgrades read_only or guarded
        for base, skill in (
            ("read_only", debug_project),
            ("read_only", auto_loaded),
            ("guarded", auto_loaded),
        ):
            with self.subTest(base=base, skill=skill.name):
                eff, note = resolve_skill_preset(base, skill, explicit_mode=False)
                self.assertEqual(eff, base)
                self.assertIn("more restrictive", note)

        # Explicit permissive --mode emits a warning
        eff, note = resolve_skill_preset("auto", debug_project, explicit_mode=True)
        self.assertEqual(eff, "auto")
        self.assertTrue(note.startswith("WARNING:"))

        # Explicit restrictive --mode stays restrictive
        eff, note = resolve_skill_preset("read_only", debug_project, explicit_mode=True)
        self.assertEqual(eff, "read_only")
        self.assertIn("more restrictive", note)

    def test_state_machine_skill_permissions_plan_transition_and_prompt_injection(self) -> None:
        template = (REPO_ROOT / "ipc" / "prompt_init.txt").read_text(encoding="utf-8")

        # 1) folder_brief with default settings=auto tightens to read_only and sets workflow=ask
        sm_brief = AgentStateMachine(
            _make_settings(self.tmp_root / "run_brief", preset="auto"),
            skill="folder_brief",
            skills_dir=DEFAULT_SKILLS_DIR,
        )
        self.assertEqual(sm_brief.workflow, "ask")
        self.assertEqual(sm_brief.permission_gate.preset, "read_only")
        self.assertEqual(sm_brief.permission_gate.policy_for("write_file"), "deny")
        atomic_write_text(sm_brief.prompt_init_path, template)
        outgoing = sm_brief._build_initial_outgoing("Summarize project")
        self.assertNotIn("{{WORKFLOW_ADDENDUM}}", outgoing)
        self.assertIn("# Skill: folder_brief", outgoing)
        self.assertLess(outgoing.index("# Skill: folder_brief"), outgoing.index("--- INITIAL CONTEXT ---"))
        ctx = json.loads(outgoing.split("--- INITIAL CONTEXT ---", 1)[1].strip())
        self.assertEqual(ctx["skill"], "folder_brief")
        self.assertEqual(ctx["workflow"], "ask")
        self.assertEqual(ctx["permission_mode"], "read_only")
        followup = json.loads(sm_brief._build_followup_task("Check tests too"))
        self.assertEqual(followup["skill"], "folder_brief")

        summary_brief = sm_brief.format_active_skill_summary()
        self.assertIn("Can read:", summary_brief)
        self.assertIn("Can change:  Nothing (read-only)", summary_brief)
        self.assertIn("Commands:    No", summary_brief)

        # 2) debug_project with settings=read_only stays read_only EVEN AFTER plan approval
        io_ro = _MockIO(["y"])
        sm_ro = AgentStateMachine(
            _make_settings(self.tmp_root / "run_ro", preset="read_only"),
            skill="debug_project",
            skills_dir=DEFAULT_SKILLS_DIR,
            input_fn=io_ro.input_fn,
            output_fn=io_ro.output_fn,
        )
        self.assertEqual(sm_ro.workflow, "plan")
        self.assertEqual(sm_ro.permission_gate.preset, "read_only")
        sm_ro.state = State.PROCESS
        sm_ro.session["first_run"] = False
        sm_ro.session["turn"] = 1
        atomic_write_json(
            sm_ro.incoming_path,
            {"protocol_version": 1, "calls": [{"id": "c1", "tool": "ask_user", "args": {"question": "Plan?"}}]},
        )
        with patch.object(sm_ro, "_send_and_capture", return_value=(True, "", None)):
            nxt = sm_ro._do_process()
        self.assertEqual(nxt, State.PROCESS)
        self.assertEqual(sm_ro.workflow, "do")
        self.assertEqual(sm_ro.permission_gate.preset, "read_only")
        self.assertEqual(sm_ro.permission_gate.policy_for("write_file"), "deny")
        reply_ro = safe_read_json(sm_ro.outgoing_path)
        self.assertEqual(reply_ro["permission_mode"], "read_only")

        # 3) debug_project with settings=auto tightens target mode to guarded
        io_gd = _MockIO(["y"])
        sm_gd = AgentStateMachine(
            _make_settings(self.tmp_root / "run_gd", preset="auto"),
            skill="debug_project",
            skills_dir=DEFAULT_SKILLS_DIR,
            input_fn=io_gd.input_fn,
            output_fn=io_gd.output_fn,
        )
        self.assertEqual(sm_gd.workflow, "plan")
        self.assertEqual(sm_gd.permission_gate.preset, "read_only")
        summary_gd = sm_gd.format_active_skill_summary()
        self.assertIn("read_only now -> guarded after plan approval", summary_gd)
        self.assertIn("Commands:    Yes (uses run_command)", summary_gd)
        sm_gd.state = State.PROCESS
        sm_gd.session["first_run"] = False
        sm_gd.session["turn"] = 1
        atomic_write_json(
            sm_gd.incoming_path,
            {"protocol_version": 1, "calls": [{"id": "c1", "tool": "ask_user", "args": {"question": "Plan?"}}]},
        )
        with patch.object(sm_gd, "_send_and_capture", return_value=(True, "", None)):
            sm_gd._do_process()
        self.assertEqual(sm_gd.workflow, "do")
        self.assertEqual(sm_gd.permission_gate.preset, "guarded")

        # 4) Explicit --mode auto on draft_from_notes emits warning in summary
        sm_auto = AgentStateMachine(
            _make_settings(self.tmp_root / "run_auto", preset="read_only"),
            mode_override="auto",
            skill="draft_from_notes",
            skills_dir=DEFAULT_SKILLS_DIR,
        )
        summary_auto = format_skill_summary(
            sm_auto.skill,
            effective_workflow=sm_auto.workflow,
            active_preset=sm_auto.permission_gate.preset,
            target_preset=sm_auto._target_preset,
            permission_note=sm_auto._skill_permission_note,
        )
        self.assertIn("WARNING:", summary_auto)

    def test_cli_list_skills_errors_and_pre_run_summary(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            rc = core_main.main(["--list-skills"])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        for name in ("folder_brief", "draft_from_notes", "tidy_folder_plan", "debug_project"):
            self.assertIn(name, text)

        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(core_main.main(["--list-skills", "--skill", "folder_brief"]), 1)
        self.assertIn("cannot be combined", err.getvalue())

        err_trav = io.StringIO()
        with redirect_stderr(err_trav):
            self.assertEqual(core_main.main(["--skill", "../escape"]), 1)
        self.assertIn("traversal", err_trav.getvalue())

        err_missing = io.StringIO()
        with redirect_stderr(err_missing):
            self.assertEqual(core_main.main(["--skill", "does_not_exist"]), 1)
        self.assertIn("not found", err_missing.getvalue())

        # Pre-run disclosure prints before machine.run() executes
        events: list[str] = []
        captured_init: dict = {}
        fake_settings = _make_settings(self.tmp_root / "cli_run", preset="auto")

        def fake_run(self_sm) -> None:
            events.append("run_called")
            captured_init["workflow"] = self_sm.workflow
            captured_init["preset"] = self_sm.permission_gate.preset

        cli_out = io.StringIO()
        with patch.object(core_main, "safe_read_json", return_value=fake_settings), patch.object(
            AgentStateMachine, "run", new=fake_run
        ), redirect_stdout(cli_out):
            rc2 = core_main.main(["--skill", "folder_brief"])
        self.assertEqual(rc2, 0)
        printed = cli_out.getvalue()
        self.assertIn("Skill: folder_brief", printed)
        self.assertIn("Can read:", printed)
        self.assertIn("Can change:", printed)
        self.assertIn("Commands:", printed)
        self.assertEqual(events, ["run_called"])
        self.assertEqual(captured_init["workflow"], "ask")
        self.assertEqual(captured_init["preset"], "read_only")

        # Explicit --workflow overrides skill default
        cli_out2 = io.StringIO()
        with patch.object(core_main, "safe_read_json", return_value=fake_settings), patch.object(
            AgentStateMachine, "run", new=fake_run
        ), redirect_stdout(cli_out2):
            rc3 = core_main.main(["--skill", "folder_brief", "--workflow", "do"])
        self.assertEqual(rc3, 0)
        self.assertEqual(captured_init["workflow"], "do")
        self.assertEqual(captured_init["preset"], "read_only")
