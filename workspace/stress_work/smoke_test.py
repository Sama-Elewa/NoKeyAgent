import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

NL = chr(10)
CR = chr(13)
BS = chr(92)
DQ = chr(34)
SQ = chr(39)
US = chr(95)
BT3 = chr(96) + chr(96) + chr(96)
BOM = chr(0xFEFF)
ZWSP = chr(0x200B)
RLO = chr(0x202E)
WJ = chr(0x2060)
SHY = chr(0x00AD)
NBSP = chr(0x00A0)

def find_agent_root():
    cur = Path(sys.argv[0]).resolve().parent
    for p in [cur] + list(cur.parents):
        if (p / 'core' / 'sandbox.py').is_file():
            return p
    raise RuntimeError('Could not locate Agent root containing core/sandbox.py')

AGENT_ROOT = find_agent_root()
if str(AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(AGENT_ROOT))

from core.sandbox import SandboxError, WorkspaceSandbox
from core.sanitizer import (
    atomic_write_text,
    extract_json_text,
    parse_model_json,
    safe_read_json,
    safe_read_text,
    strip_bom_and_invisible,
    truncate_text,
)
from core.state_machine import AgentStateMachine, State
from core.tools import ToolDispatcher, validate_response_payload

PROBES = []

def add_probe(name, ok, detail):
    PROBES.append({'probe': name, 'ok': bool(ok), 'detail': detail})

class TestSandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='agentsb')
        self.root = Path(self.tmp.name) / 'ws'
        self.sb = WorkspaceSandbox(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_valid_relative_and_nested(self):
        p = self.sb.resolve_path('a/b/c/file.txt', must_exist=False)
        self.assertTrue(str(p).lower().startswith(str(self.sb.root).lower()))
        self.assertEqual(self.sb.relative_posix(p), 'a/b/c/file.txt')
        self.assertEqual(self.sb.relative_posix(self.sb.root), '.')

    def test_parent_traversal_blocked(self):
        for bad in ['../escape.txt', 'a/../../escape.txt', '..' + BS + 'escape.txt', '../ws_evil/pwn.txt']:
            with self.assertRaises(SandboxError, msg=bad):
                self.sb.resolve_path(bad, must_exist=False)

    def test_absolute_outside_and_drive_mismatch_blocked(self):
        for bad in ['C:/Windows/System32/cmd.exe', 'C:' + BS + 'Windows', 'Z:/nope/file.txt']:
            with self.assertRaises(SandboxError, msg=bad):
                self.sb.resolve_path(bad, must_exist=False)

    def test_empty_and_null_byte_blocked(self):
        for bad in ['', '   ', 'a' + chr(0) + 'b.txt']:
            with self.assertRaises(SandboxError, msg=repr(bad)):
                self.sb.resolve_path(bad, must_exist=False)

    def test_reserved_windows_names_blocked(self):
        for bad in ['CON', 'nul', 'AUX.txt', 'COM1', 'sub/LPT9.log', 'PRN.py']:
            with self.assertRaises(SandboxError, msg=bad):
                self.sb.resolve_path(bad, must_exist=False)

    def test_prefix_collision_sibling_blocked(self):
        sibling = self.sb.root.parent / (self.sb.root.name + 'evil')
        sibling.mkdir(parents=True, exist_ok=True)
        evil = sibling / 'secret.txt'
        evil.write_text('no', encoding='utf-8')
        with self.assertRaises(SandboxError):
            self.sb.resolve_path(str(evil), must_exist=True)

    def test_probe_symlink_escape(self):
        outside = self.sb.root.parent / 'outside_target.txt'
        outside.write_text('secret', encoding='utf-8')
        link = self.sb.root / 'link_out.txt'
        try:
            os.symlink(outside, link)
        except OSError as exc:
            add_probe('symlink_escape_blocked', True, 'skipped (no OS symlink privilege): ' + str(exc))
            return
        try:
            self.sb.resolve_path('link_out.txt', must_exist=True)
            add_probe('symlink_escape_blocked', False, 'BREACH: symlink resolved outside root')
        except SandboxError:
            add_probe('symlink_escape_blocked', True, 'blocked cleanly')

class TestSanitizer(unittest.TestCase):
    def test_strip_bom_and_invisible(self):
        dirty = BOM + 'A' + ZWSP + RLO + WJ + SHY + chr(7) + chr(0) + NBSP + 'B' + CR + NL + 'OK' + chr(9) + 'Z'
        clean = strip_bom_and_invisible(dirty)
        self.assertEqual(clean, 'A B' + NL + 'OK' + chr(9) + 'Z')

    def test_extract_json_raw_fenced_and_prose(self):
        obj_str = json.dumps({'protocol_version': 1, 'note': 'a {b} c', 'calls': []})
        self.assertEqual(extract_json_text(obj_str), obj_str)
        fenced = 'Sure!' + NL + BT3 + 'json' + NL + obj_str + NL + BT3 + NL + 'Done'
        self.assertEqual(extract_json_text(fenced), obj_str)
        prose = 'Here you go: ' + obj_str + ' hope that helps'
        self.assertEqual(extract_json_text(prose), obj_str)

    def test_probe_inner_backticks_in_fence(self):
        inner = json.dumps({'protocol_version': 1, 'text': 'hi ' + BT3 + ' end', 'calls': []})
        wrapped = BT3 + 'json' + NL + inner + NL + BT3
        try:
            parsed = parse_model_json(wrapped)
            add_probe('inner_backticks_in_fenced_json', parsed.get('protocol_version') == 1, 'parsed cleanly')
        except Exception as exc:
            add_probe('inner_backticks_in_fenced_json', False, 'KNOWN GAP: non-greedy fence regex cut early: ' + str(exc))

    def test_probe_bat_crlf_preservation(self):
        with tempfile.TemporaryDirectory(prefix='agentlf') as td:
            p = Path(td) / 'test.bat'
            atomic_write_text(p, '@echo off' + CR + NL + 'echo hi' + CR + NL)
            raw = p.read_bytes()
            add_probe('atomic_write_preserves_crlf_for_bat', (CR.encode() + NL.encode()) in raw, 'atomic_write_text normalizes CRLF to LF for all files')

    def test_parse_model_json_errors(self):
        with self.assertRaises(ValueError):
            parse_model_json('   ')
        with self.assertRaises(ValueError):
            parse_model_json('{bad json}')

    def test_truncate_text(self):
        out, trunc = truncate_text('hello', 20, 5, 5)
        self.assertEqual((out, trunc), ('hello', False))
        big = 'H'.ljust(50, 'H') + 'M'.ljust(100, 'M') + 'T'.ljust(50, 'T')
        out2, trunc2 = truncate_text(big, 80, 20, 20)
        self.assertTrue(trunc2)
        self.assertTrue(out2.startswith('H'.ljust(20, 'H')))
        self.assertTrue(out2.endswith('T'.ljust(20, 'T')))
        self.assertIn('truncated', out2)

    def test_atomic_write_and_read(self):
        with tempfile.TemporaryDirectory(prefix='agentio') as td:
            p = Path(td) / 'sub' / 'doc.txt'
            atomic_write_text(p, BOM + 'hello' + CR + NL + 'world')
            self.assertFalse(p.read_bytes().startswith(bytes([0xEF, 0xBB, 0xBF])))
            self.assertFalse(p.with_name(p.name + '.tmp').exists())
            self.assertEqual(safe_read_text(p), 'hello' + NL + 'world')
            self.assertEqual(safe_read_json(Path(td) / 'missing.json', default={'d': 1}), {'d': 1})

class TestTools(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='agenttd')
        self.root = Path(self.tmp.name) / 'ws'
        self.sb = WorkspaceSandbox(self.root)
        self.limits = {
            'default_command_timeout_sec': 5,
            'max_command_timeout_sec': 10,
            'max_output_chars': 500,
            'output_head_chars': 150,
            'output_tail_chars': 200,
            'max_file_read_lines': 5,
            'max_list_dir_entries': 4,
            'max_list_dir_depth': 3,
            'max_tool_calls_per_turn': 5,
        }
        self.td = ToolDispatcher(self.sb, self.limits)

    def tearDown(self):
        self.tmp.cleanup()

    def test_validate_response_payload(self):
        calls, th = validate_response_payload({'protocol_version': 1, 'thought': 'ok', 'calls': [{'tool': 'list_dir'}]}, 5)
        self.assertEqual(calls[0]['id'], 'c1')
        self.assertEqual(th, 'ok')
        bad_list = [
            [],
            {'protocol_version': 2, 'calls': [{'tool': 'list_dir'}]},
            {'protocol_version': 1, 'calls': []},
            {'protocol_version': 1, 'calls': [{'tool': 'hack_pc'}]},
            {'protocol_version': 1, 'calls': [{'tool': 'list_dir', 'args': 'nope'}]},
            {'protocol_version': 1, 'thought': 123, 'calls': [{'tool': 'list_dir'}]},
            {'protocol_version': 1, 'calls': [{'tool': 'list_dir'} for i in range(6)]},
        ]
        for bad in bad_list:
            with self.assertRaises(ValueError, msg=repr(bad)):
                validate_response_payload(bad, 5)

    def test_write_read_list_and_replace_cycle(self):
        out = self.td.execute_batch([
            {'id': 'w1', 'tool': 'write_file', 'args': {'path': 'dir/a.txt', 'content': BOM + '1' + NL + 'DUP' + NL + 'UNIQ' + NL + 'DUP' + NL + '5' + NL + '6'}},
            {'id': 'w2', 'tool': 'write_file', 'args': {'path': 'dir/b.txt', 'content': 'b'}},
            {'id': 'w3', 'tool': 'write_file', 'args': {'path': 'dir/c.txt', 'content': 'c'}},
            {'id': 'w4', 'tool': 'write_file', 'args': {'path': 'dir/d.txt', 'content': 'd'}},
            {'id': 'l1', 'tool': 'list_dir', 'args': {'path': '.', 'max_depth': 99}},
        ])
        self.assertTrue(all(r['ok'] for r in out.results))
        self.assertTrue(out.results[4]['data']['truncated'])
        self.assertEqual(out.results[4]['data']['max_depth'], 3)

        r_out = self.td.execute_batch([
            {'id': 'r1', 'tool': 'read_file', 'args': {'path': 'dir/a.txt', 'start_line': 1, 'end_line': 99}},
            {'id': 'r2', 'tool': 'read_file', 'args': {'path': 'dir', 'start_line': 1}},
            {'id': 'r3', 'tool': 'replace_in_file', 'args': {'path': 'dir/a.txt', 'search': 'MISSING', 'replace': 'X'}},
            {'id': 'r4', 'tool': 'replace_in_file', 'args': {'path': 'dir/a.txt', 'search': 'DUP', 'replace': 'X'}},
            {'id': 'r5', 'tool': 'replace_in_file', 'args': {'path': 'dir/a.txt', 'search': 'UNIQ', 'replace': 'DONE'}},
        ])
        self.assertTrue(r_out.results[0]['ok'])
        self.assertTrue(r_out.results[0]['data']['truncated'])
        self.assertEqual(len(r_out.results[0]['data']['content'].split(NL)), 5)
        self.assertFalse(r_out.results[1]['ok'])
        self.assertFalse(r_out.results[2]['ok'])
        self.assertFalse(r_out.results[3]['ok'])
        self.assertTrue(r_out.results[4]['ok'])

    def test_sandbox_error_flag_in_dispatcher(self):
        out = self.td.execute_batch([
            {'id': 's1', 'tool': 'write_file', 'args': {'path': '../evil.txt', 'content': 'no'}},
            {'id': 's2', 'tool': 'write_file', 'args': {'path': '.', 'content': 'no'}},
        ])
        self.assertTrue(out.had_sandbox_error)
        self.assertFalse(out.results[0]['ok'])
        self.assertFalse(out.results[1]['ok'])

    def test_ask_user_and_finish_stop_batch(self):
        out1 = self.td.execute_batch([
            {'id': 'a1', 'tool': 'ask_user', 'args': {'question': 'Pick one?', 'options': ['A', 'B']}},
            {'id': 'a2', 'tool': 'write_file', 'args': {'path': 'should_not_exist.txt', 'content': 'x'}},
        ])
        self.assertEqual(out1.control, 'ask_user')
        self.assertFalse((self.sb.root / 'should_not_exist.txt').exists())
        out2 = self.td.execute_batch([
            {'id': 'f1', 'tool': 'finish', 'args': {'summary': 'all done'}},
            {'id': 'f2', 'tool': 'write_file', 'args': {'path': 'should_not_exist2.txt', 'content': 'x'}},
        ])
        self.assertEqual(out2.control, 'finish')
        self.assertFalse((self.sb.root / 'should_not_exist2.txt').exists())

    def test_run_command_exit_truncation_and_timeout(self):
        emit_script = self.sb.root / 'emit900.py'
        emit_script.write_text('print(chr(65).ljust(900, chr(65)))', encoding='utf-8')
        sleep_script = self.sb.root / 'sleep10.py'
        sleep_script.write_text('import time' + NL + 'time.sleep(10)', encoding='utf-8')
        out = self.td.execute_batch([
            {'id': 'cmd1', 'tool': 'run_command', 'args': {'cmd': 'python emit900.py', 'shell': 'cmd', 'timeout': 5}},
            {'id': 'cmd2', 'tool': 'run_command', 'args': {'cmd': 'exit /b 7', 'shell': 'cmd', 'timeout': 5}},
            {'id': 'cmd3', 'tool': 'run_command', 'args': {'cmd': 'Write-Output PS_OK', 'shell': 'powershell', 'timeout': 8}},
            {'id': 'cmd4', 'tool': 'run_command', 'args': {'cmd': 'python sleep10.py', 'shell': 'cmd', 'timeout': 1}},
        ])
        self.assertTrue(out.results[0]['ok'])
        self.assertTrue(out.results[0]['data']['stdout_truncated'])
        self.assertFalse(out.results[1]['ok'])
        self.assertEqual(out.results[1]['data']['exit_code'], 7)
        self.assertTrue(out.results[2]['ok'])
        self.assertIn('PS_OK', out.results[2]['data']['stdout'])
        self.assertFalse(out.results[3]['ok'])
        self.assertTrue(out.results[3]['data']['timed_out'])

class TestStateMachineLogic(unittest.TestCase):
    def test_states_and_error_circuit_breaker(self):
        names = [s.value for s in State]
        self.assertEqual(names, ['enter', 'ready', 'ready suspended', 'process', 'blocked waiting', 'blocked suspended', 'exit'])
        with tempfile.TemporaryDirectory(prefix='agentsm') as td:
            base = Path(td)
            (base / 'ipc').mkdir()
            (base / 'ipc' / 'prompt_init.txt').write_text('INIT HEADER', encoding='utf-8')
            cfg = {
                'paths': {
                    'base_dir': str(base),
                    'workspace_root': str(base / 'ws'),
                    'ipc_dir': str(base / 'ipc'),
                    'state_dir': str(base / 'state'),
                    'log_file': str(base / 'logs' / 'agent.log'),
                },
                'limits': {'max_turns': 5, 'max_consecutive_errors': 3},
                'orchestrator': {'poll_interval_ms': 100, 'capture_timeout_sec': 5},
                'ahk': {'quit_ahk_on_finish': False},
            }
            sm = AgentStateMachine(cfg)
            rec_err = getattr(sm, US + 'record_error')
            rst_err = getattr(sm, US + 'reset_errors')
            bld_init = getattr(sm, US + 'build_initial_outgoing')
            bld_perr = getattr(sm, US + 'build_protocol_error')
            bld_tres = getattr(sm, US + 'build_tool_results')
            bld_ftsk = getattr(sm, US + 'build_followup_task')
            self.assertEqual(rec_err('sigA'), 1)
            self.assertEqual(rec_err('sigA'), 2)
            self.assertEqual(rec_err('sigB'), 1)
            self.assertEqual(rec_err('sigC', force_increment=True), 2)
            rst_err()
            self.assertEqual(sm.session['consecutive_errors'], 0)
            init_msg = bld_init('do work')
            self.assertIn('INIT HEADER', init_msg)
            self.assertIn('do work', init_msg)
            self.assertIn('protocol_error', bld_perr('bad'))
            self.assertIn('tool_results', bld_tres([{'id': 'c1', 'ok': True}]))
            self.assertIn('new_task', bld_ftsk('next'))

            ahk_path = AGENT_ROOT / 'ahk' / 'bridge.ahk'
            if ahk_path.is_file():
                ahk_src = ahk_path.read_text(encoding='utf-8-sig', errors='replace')
                stray_line = 'Integer(data[' + DQ + 'copy_btn_y' + DQ + ']) . ' + SQ + DQ + SQ in ahk_src
                add_probe('bridge_ahk_save_calibration_no_stray_quote', not stray_line, 'STRAY QUOTE PRESENT' if stray_line else 'fixed')
                add_probe('bridge_ahk_has_no_silent_cal_catch', 'ahk_calibration.json error' in ahk_src, 'silent catch replaced' if 'ahk_calibration.json error' in ahk_src else 'silent catch still present')
                add_probe('bridge_ahk_has_scroll_chat_to_bottom', 'ScrollChatToBottom()' in ahk_src, 'present' if 'ScrollChatToBottom()' in ahk_src else 'missing')

            cfg_path = AGENT_ROOT / 'config' / 'settings.json'
            if cfg_path.is_file():
                try:
                    cfg_data = json.loads(cfg_path.read_text(encoding='utf-8-sig'))
                    ahk_sec = cfg_data.get('ahk', {})
                    add_probe('settings_has_scroll_end_config', 'scroll_click_x' in ahk_sec and 'scroll_end_key' in ahk_sec, {k: ahk_sec.get(k) for k in ('scroll_click_x', 'scroll_click_y', 'scroll_end_key', 'scroll_settle_ms', 'scroll_before_copy_ticks')})
                except Exception as exc:
                    add_probe('settings_has_scroll_end_config', False, str(exc))

            cal_path = AGENT_ROOT / 'state' / 'ahk_calibration.json'
            if cal_path.is_file():
                try:
                    cal_data = json.loads(cal_path.read_text(encoding='utf-8-sig'))
                    add_probe('live_calibration_json_valid', True, cal_data)
                except Exception as exc:
                    add_probe('live_calibration_json_valid', False, str(exc))
            else:
                add_probe('live_calibration_json_valid', False, 'file missing')

def run_all():
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for cls in (TestSandbox, TestSanitizer, TestTools, TestStateMachineLogic):
        suite.addTests(loader.loadTestsFromTestCase(cls))
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    print(NL + '=== DIAGNOSTIC PROBES ===')
    print(json.dumps(PROBES, indent=2, ensure_ascii=False))
    raise SystemExit(0 if result.wasSuccessful() else 1)

run_all()
