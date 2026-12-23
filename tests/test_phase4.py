from __future__ import annotations

import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from core import doc_reader
from core import main as core_main
from core import tools as core_tools
from core.history import summarize_tool_args, summarize_tool_output
from core.permissions import PermissionGate
from core.sandbox import WorkspaceSandbox
from core.sanitizer import atomic_write_json, atomic_write_text, safe_read_json, safe_read_text
from core.state_machine import AgentStateMachine, State, normalize_workflow
from core.tools import ToolDispatcher, validate_response_payload

REPO_ROOT = Path(__file__).resolve().parent.parent

LIMITS = {
    'max_turns': 10,
    'max_consecutive_errors': 3,
    'default_command_timeout_sec': 5,
    'max_command_timeout_sec': 15,
    'max_output_chars': 200,
    'output_head_chars': 80,
    'output_tail_chars': 80,
    'max_file_read_lines': 4,
    'max_list_dir_entries': 100,
    'max_list_dir_depth': 4,
    'max_tool_calls_per_turn': 8,
}


def _make_settings(
    tmp_root: Path,
    *,
    permissions: dict | None = None,
    limits: dict | None = None,
) -> dict:
    cfg: dict = {
        'paths': {
            'base_dir': str(tmp_root),
            'workspace_root': 'workspace',
            'ipc_dir': 'ipc',
            'state_dir': 'state',
            'log_file': 'logs/agent.log',
        },
        'limits': dict(limits if limits is not None else LIMITS),
        'orchestrator': {
            'poll_interval_ms': 50,
            'capture_timeout_sec': 5,
            'auto_exit_on_finish': True,
        },
        'ahk': {
            'quit_ahk_on_finish': False,
        },
    }
    if permissions is not None:
        cfg['permissions'] = permissions
    return cfg


class _MockIO:
    def __init__(self, answers: list[str]) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []
        self.outputs: list[str] = []

    def input_fn(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self.answers:
            raise AssertionError(f'Unexpected prompt with no queued answer: {prompt}')
        return self.answers.pop(0)

    def output_fn(self, msg: str = '') -> None:
        self.outputs.append(str(msg))

    @property
    def text(self) -> str:
        return '\n'.join(self.outputs)


class TestPhase4WorkflowSearchDocs(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name).resolve()
        self.ws = self.tmp_root / 'ws'
        self.sandbox = WorkspaceSandbox(self.ws)
        self.dispatcher = ToolDispatcher(self.sandbox, LIMITS)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_workflow_normalization_cli_and_prompt_template(self) -> None:
        self.assertEqual(normalize_workflow(None), 'do')
        self.assertEqual(normalize_workflow(' ASK '), 'ask')
        self.assertEqual(normalize_workflow('Plan'), 'plan')
        self.assertEqual(normalize_workflow('do'), 'do')
        for bad in ('invalid', '', 123):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    normalize_workflow(bad)

        parsed_default = core_main.build_arg_parser().parse_args([])
        self.assertEqual(parsed_default.workflow, 'do')
        parsed_plan = core_main.build_arg_parser().parse_args(['--workflow', 'plan', '--mode', 'guarded'])
        self.assertEqual(parsed_plan.workflow, 'plan')
        self.assertEqual(parsed_plan.mode, 'guarded')
        with self.assertRaises(SystemExit):
            core_main.build_arg_parser().parse_args(['--workflow', 'yolo'])

        prompt_text = (REPO_ROOT / 'ipc' / 'prompt_init.txt').read_text(encoding='utf-8')
        self.assertIn('search_files', prompt_text)
        self.assertIn('{{WORKFLOW_ADDENDUM}}', prompt_text)

        req_text = (REPO_ROOT / 'requirements.txt').read_text(encoding='utf-8')
        self.assertIn('# python-docx', req_text)
        self.assertIn('# pypdf', req_text)

        bad_dir = self.tmp_root / 'bad_wf'
        with self.assertRaises(ValueError):
            AgentStateMachine(_make_settings(bad_dir), workflow_override='bogus')
        self.assertFalse((bad_dir / 'ipc').exists())

    def test_ask_workflow_forces_read_only_and_injects_addendum(self) -> None:
        settings = _make_settings(
            self.tmp_root / 'ask_run',
            permissions={'preset': 'auto', 'overrides': {'write_file': 'allow', 'run_command': 'allow'}},
        )
        sm = AgentStateMachine(settings, mode_override='auto', workflow_override='ask')
        self.assertEqual(sm.workflow, 'ask')
        self.assertEqual(sm.permission_gate.preset, 'read_only')
        self.assertEqual(sm.permission_gate.policy_for('search_files'), 'allow')
        self.assertEqual(sm.permission_gate.policy_for('read_file'), 'allow')
        self.assertEqual(sm.permission_gate.policy_for('list_dir'), 'allow')
        self.assertEqual(sm.permission_gate.policy_for('write_file'), 'deny')
        self.assertEqual(sm.permission_gate.policy_for('replace_in_file'), 'deny')
        self.assertEqual(sm.permission_gate.policy_for('run_command'), 'deny')

        template = (REPO_ROOT / 'ipc' / 'prompt_init.txt').read_text(encoding='utf-8')
        atomic_write_text(sm.prompt_init_path, template)
        outgoing = sm._build_initial_outgoing('Explain hello.py')
        self.assertNotIn('{{WORKFLOW_ADDENDUM}}', outgoing)
        self.assertIn('WORKFLOW: ask (read-only)', outgoing)
        self.assertIn('cite exact relative filenames and line numbers', outgoing.lower())
        ctx = json.loads(outgoing.split('--- INITIAL CONTEXT ---', 1)[1].strip())
        self.assertEqual(ctx['workflow'], 'ask')
        self.assertEqual(ctx['permission_mode'], 'read_only')

        # do workflow strips placeholder cleanly
        sm_do = AgentStateMachine(
            _make_settings(self.tmp_root / 'do_run'),
            mode_override='guarded',
            workflow_override='do',
        )
        atomic_write_text(sm_do.prompt_init_path, template)
        outgoing_do = sm_do._build_initial_outgoing('Make edit')
        self.assertNotIn('{{WORKFLOW_ADDENDUM}}', outgoing_do)
        self.assertNotIn('WORKFLOW: ask', outgoing_do)
        self.assertNotIn('WORKFLOW: plan', outgoing_do)

    def test_plan_workflow_feedback_then_transition_to_do_guarded(self) -> None:
        io = _MockIO(['e', 'Add unit test step before finishing', 'y'])
        settings = _make_settings(
            self.tmp_root / 'plan_guarded',
            permissions={'preset': 'guarded', 'overrides': {'write_file': 'ask'}},
        )
        sm = AgentStateMachine(
            settings,
            mode_override='guarded',
            workflow_override='plan',
            input_fn=io.input_fn,
            output_fn=io.output_fn,
        )
        self.assertEqual(sm.workflow, 'plan')
        self.assertEqual(sm.permission_gate.preset, 'read_only')

        template = (REPO_ROOT / 'ipc' / 'prompt_init.txt').read_text(encoding='utf-8')
        atomic_write_text(sm.prompt_init_path, template)
        init_out = sm._build_initial_outgoing('Refactor parser')
        self.assertNotIn('{{WORKFLOW_ADDENDUM}}', init_out)
        self.assertIn('WORKFLOW: plan', init_out)

        # Mutating call is denied during plan phase
        denied_out = sm.dispatcher.execute_batch(
            [{'id': 'c1', 'tool': 'write_file', 'args': {'path': 'x.txt', 'content': 'nope'}}],
            turn=1,
        )
        self.assertFalse(denied_out.results[0]['ok'])
        self.assertTrue(denied_out.results[0]['denied_by_policy'])

        sm.state = State.PROCESS
        sm.session['first_run'] = False
        sm.session['turn'] = 1
        atomic_write_json(
            sm.incoming_path,
            {
                'protocol_version': 1,
                'calls': [
                    {
                        'id': 'c1',
                        'tool': 'ask_user',
                        'args': {
                            'question': '1. Read parser\n2. Update parser',
                            'options': ['Approve plan', 'Revise plan'],
                        },
                    }
                ],
            },
        )
        with patch.object(sm, '_send_and_capture', return_value=(True, '', None)):
            nxt1 = sm._do_process()
        self.assertEqual(nxt1, State.PROCESS)
        self.assertEqual(sm.workflow, 'plan')
        self.assertEqual(sm.permission_gate.preset, 'read_only')
        reply1 = safe_read_json(sm.outgoing_path)
        self.assertFalse(reply1['plan_approved'])
        self.assertEqual(reply1['workflow'], 'plan')
        self.assertEqual(reply1['answer'], 'Add unit test step before finishing')

        # Second submission: approve plan -> auto-transitions to do / guarded
        with patch.object(sm, '_send_and_capture', return_value=(True, '', None)):
            nxt2 = sm._do_process()
        self.assertEqual(nxt2, State.PROCESS)
        self.assertEqual(sm.workflow, 'do')
        self.assertEqual(sm.permission_gate.preset, 'guarded')
        self.assertEqual(sm.dispatcher.permission_gate.preset, 'guarded')
        self.assertEqual(sm.permission_gate.policy_for('write_file'), 'ask')
        reply2 = safe_read_json(sm.outgoing_path)
        self.assertTrue(reply2['plan_approved'])
        self.assertEqual(reply2['workflow'], 'do')
        self.assertEqual(reply2['permission_mode'], 'guarded')

        log_text = safe_read_text(sm.log_file)
        self.assertIn(
            'Workflow transition: plan -> do (permission mode: read_only -> guarded)',
            log_text,
        )

    def test_plan_transition_to_auto_preserves_overrides_and_abort(self) -> None:
        io = _MockIO(['y'])
        settings = _make_settings(
            self.tmp_root / 'plan_auto',
            permissions={'preset': 'auto', 'overrides': {'run_command': 'deny'}},
        )
        sm = AgentStateMachine(
            settings,
            workflow_override='plan',
            input_fn=io.input_fn,
            output_fn=io.output_fn,
        )
        self.assertEqual(sm.permission_gate.policy_for('write_file'), 'deny')
        sm.state = State.PROCESS
        sm.session['first_run'] = False
        sm.session['turn'] = 1
        atomic_write_json(
            sm.incoming_path,
            {'protocol_version': 1, 'calls': [{'id': 'c1', 'tool': 'ask_user', 'args': {'question': 'Plan?'}}]},
        )
        with patch.object(sm, '_send_and_capture', return_value=(True, '', None)):
            nxt = sm._do_process()
        self.assertEqual(nxt, State.PROCESS)
        self.assertEqual(sm.workflow, 'do')
        self.assertEqual(sm.permission_gate.preset, 'auto')
        self.assertEqual(sm.permission_gate.policy_for('write_file'), 'allow')
        self.assertEqual(sm.permission_gate.policy_for('run_command'), 'deny')

        # Abort case
        io_q = _MockIO(['q'])
        sm_q = AgentStateMachine(
            _make_settings(self.tmp_root / 'plan_abort'),
            mode_override='guarded',
            workflow_override='plan',
            input_fn=io_q.input_fn,
            output_fn=io_q.output_fn,
        )
        sm_q.state = State.PROCESS
        sm_q.session['first_run'] = False
        sm_q.session['turn'] = 1
        atomic_write_json(
            sm_q.incoming_path,
            {'protocol_version': 1, 'calls': [{'id': 'c1', 'tool': 'ask_user', 'args': {'question': 'Plan?'}}]},
        )
        self.assertEqual(sm_q._do_process(), State.EXIT)
        self.assertEqual(sm_q._run_status, 'aborted')

    def test_search_files_permissions_ignores_binary_glob_regex_and_bounds(self) -> None:
        for preset in ('auto', 'guarded', 'read_only'):
            gate = PermissionGate(preset)
            self.assertEqual(gate.policy_for('search_files'), 'allow')

        calls, _ = validate_response_payload(
            {'protocol_version': 1, 'calls': [{'tool': 'search_files', 'args': {'query': 'needle'}}]},
            max_calls=5,
        )
        self.assertEqual(calls[0]['tool'], 'search_files')

        # Ignored dirs
        for ignored in ('.git', '__pycache__', 'node_modules'):
            d = self.ws / ignored
            d.mkdir(parents=True, exist_ok=True)
            (d / 'skip.py').write_text('needle here\n', encoding='utf-8')

        # Binary & invalid UTF-8
        (self.ws / 'bin_null.dat').write_bytes(b'abc\x00needle\x00def')
        (self.ws / 'bin_badutf8.dat').write_bytes(b'\xff\xfe\xfdneedle')

        # Valid files
        sub = self.ws / 'src' / 'nested'
        sub.mkdir(parents=True, exist_ok=True)
        (self.ws / 'src' / 'app.py').write_text('first\nneedle_one\nNEEDLE_TWO\n', encoding='utf-8')
        (sub / 'notes.md').write_text('needle in markdown\n', encoding='utf-8')
        (sub / 'many.txt').write_text('hit1\nhit2\nhit3\nhit4\n', encoding='utf-8')

        out = self.dispatcher.execute_batch([
            {'id': 'c1', 'tool': 'search_files', 'args': {'query': 'needle'}},
            {'id': 'c2', 'tool': 'search_files', 'args': {'query': 'needle', 'case_sensitive': True}},
            {'id': 'c3', 'tool': 'search_files', 'args': {'query': 'needle', 'glob': '*.py'}},
            {'id': 'c4', 'tool': 'search_files', 'args': {'query': 'hit\\d+', 'regex': True, 'max_results': 2}},
            {'id': 'c5', 'tool': 'search_files', 'args': {'query': '[unclosed', 'regex': True}},
            {'id': 'c6', 'tool': 'search_files', 'args': {'query': 'needle', 'path': '../escape'}},
        ])
        r1 = out.results[0]
        self.assertTrue(r1['ok'])
        self.assertEqual(r1['data']['count'], 3)
        self.assertEqual(r1['data']['skipped_binary'], 2)
        self.assertTrue(all(set(m.keys()) == {'path', 'line', 'snippet'} for m in r1['data']['matches']))
        self.assertEqual({m['path'] for m in r1['data']['matches']}, {'src/app.py', 'src/nested/notes.md'})

        r2 = out.results[1]
        self.assertEqual(r2['data']['count'], 2)

        r3 = out.results[2]
        self.assertEqual(r3['data']['count'], 2)
        self.assertTrue(all(m['path'] == 'src/app.py' for m in r3['data']['matches']))

        r4 = out.results[3]
        self.assertTrue(r4['ok'])
        self.assertEqual(r4['data']['count'], 2)
        self.assertTrue(r4['data']['truncated'])

        r5 = out.results[4]
        self.assertFalse(r5['ok'])
        self.assertIn('Invalid regex', r5['error'])

        self.assertTrue(out.had_sandbox_error)
        self.assertFalse(out.results[5]['ok'])

        # Oversized file skip
        with patch.object(core_tools, 'MAX_SEARCH_FILE_BYTES', 10):
            (self.ws / 'huge.txt').write_text('needle ' * 10, encoding='utf-8')
            big_out = self.dispatcher.execute_batch([
                {'id': 'c1', 'tool': 'search_files', 'args': {'query': 'needle', 'glob': 'huge.txt'}},
            ])
        self.assertTrue(big_out.results[0]['ok'])
        self.assertEqual(big_out.results[0]['data']['count'], 0)
        self.assertEqual(big_out.results[0]['data']['skipped_large'], 1)

        # Ledger summary helper
        arg_sum = summarize_tool_args('search_files', {'query': 'needle', 'glob': '*.py', 'max_results': 10})
        self.assertEqual(arg_sum['query'], 'needle')
        out_sum = summarize_tool_output('search_files', True, r1['data'], None)
        self.assertEqual(out_sum['count'], 3)

    def test_doc_reader_missing_dependencies_return_actionable_error(self) -> None:
        (self.ws / 'spec.docx').write_bytes(b'PK\x03\x04fake')
        (self.ws / 'report.pdf').write_bytes(b'%PDF-1.4 fake')

        def fail_import(name: str):
            raise ImportError(f'No module named {name}')

        with patch.object(doc_reader.importlib, 'import_module', side_effect=fail_import):
            out = self.dispatcher.execute_batch([
                {'id': 'c1', 'tool': 'read_file', 'args': {'path': 'spec.docx'}},
                {'id': 'c2', 'tool': 'read_file', 'args': {'path': 'report.pdf'}},
            ])

        r_docx, r_pdf = out.results
        self.assertFalse(r_docx['ok'])
        self.assertIn('pip install python-docx', r_docx['error'])
        self.assertEqual(r_docx['data']['missing_package'], 'python-docx')
        self.assertEqual(r_docx['data']['format'], 'docx')

        self.assertFalse(r_pdf['ok'])
        self.assertIn('pip install pypdf', r_pdf['error'])
        self.assertEqual(r_pdf['data']['missing_package'], 'pypdf')
        self.assertEqual(r_pdf['data']['format'], 'pdf')

    def test_doc_reader_extraction_and_truncation(self) -> None:
        (self.ws / 'spec.docx').write_bytes(b'PK\x03\x04fake')
        (self.ws / 'report.pdf').write_bytes(b'%PDF-1.4 fake')
        (self.ws / 'locked.pdf').write_bytes(b'%PDF-1.4 locked')

        class _FakeCell:
            def __init__(self, text: str) -> None:
                self.text = text

        class _FakeRow:
            def __init__(self, vals: list[str]) -> None:
                self.cells = [_FakeCell(v) for v in vals]

        class _FakeTable:
            rows = [_FakeRow(['ColA', 'ColB']), _FakeRow(['1', '2'])]

        class _FakePara:
            def __init__(self, text: str) -> None:
                self.text = text

        class _FakeDoc:
            def __init__(self, _path: str) -> None:
                self.paragraphs = [_FakePara(f'para {i} ' + ('x' * 60)) for i in range(1, 7)]
                self.tables = [_FakeTable()]

        class _FakePage:
            def __init__(self, text: str) -> None:
                self._text = text

            def extract_text(self) -> str:
                return self._text

        class _FakePdfReader:
            def __init__(self, path: str) -> None:
                self.is_encrypted = path.endswith('locked.pdf')
                self.pages = [_FakePage('alpha\nbeta\ngamma'), _FakePage('delta\nepsilon')]

            def decrypt(self, _pw: str) -> int:
                return 0

        def fake_import(name: str):
            if name == 'docx':
                return types.SimpleNamespace(Document=_FakeDoc)
            if name == 'pypdf':
                return types.SimpleNamespace(PdfReader=_FakePdfReader)
            raise ImportError(name)

        with patch.object(doc_reader.importlib, 'import_module', side_effect=fake_import):
            out = self.dispatcher.execute_batch([
                {'id': 'c1', 'tool': 'read_file', 'args': {'path': 'spec.docx', 'start_line': 1, 'end_line': 20}},
                {'id': 'c2', 'tool': 'read_file', 'args': {'path': 'report.pdf', 'start_line': 1, 'end_line': 4}},
                {'id': 'c3', 'tool': 'read_file', 'args': {'path': 'locked.pdf'}},
            ])

        r_docx, r_pdf, r_locked = out.results
        self.assertTrue(r_docx['ok'])
        self.assertEqual(r_docx['data']['format'], 'docx')
        self.assertTrue(r_docx['data']['truncated'])
        self.assertEqual(r_docx['data']['end_line'], 4)
        self.assertIn('truncated', r_docx['data']['content'])

        self.assertTrue(r_pdf['ok'])
        self.assertEqual(r_pdf['data']['format'], 'pdf')
        self.assertTrue(r_pdf['data']['truncated'])
        self.assertIn('--- Page 1 ---', r_pdf['data']['content'])

        self.assertFalse(r_locked['ok'])
        self.assertIn('encrypted', r_locked['error'].lower())
