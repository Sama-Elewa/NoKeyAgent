from __future__ import annotations

import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BAT_PATH = REPO_ROOT / "launch_agent.bat"
DRIVE_G_RE = re.compile(r"(?<![A-Za-z0-9_])G:", re.IGNORECASE)


class TestLaunchAgentBat(unittest.TestCase):
    def _extract_arg_parser(self) -> str:
        text = BAT_PATH.read_text(encoding="ascii")
        start = text.index("set \"FRESH=0\"")
        end = text.index("set \"AHK_EXE=\"")
        section = text[start:end]
        section = section.replace("    pause\r\n", "").replace("    pause\n", "")
        section = section.replace("pause\r\n", "").replace("pause\n", "")
        return (
            "@echo off\r\n"
            "setlocal EnableExtensions\r\n"
            "set \"AGENT_DIR=%~dp0\"\r\n"
            + section.replace("\r\n", "\n").replace("\n", "\r\n")
            + "echo RESULT FRESH=%FRESH% WS=\"%WORKSPACE_DIR%\" MODE=%MODE% WF=%WORKFLOW% SKILL=%SKILL% LIST=%LIST_SKILLS%\r\n"
            + "exit /b 0\r\n"
        )

    def test_encoding_ascii_no_bom_crlf_only(self) -> None:
        raw = BAT_PATH.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertTrue(all(b < 128 for b in raw))
        no_crlf = raw.replace(b"\r\n", b"")
        self.assertNotIn(b"\n", no_crlf)
        self.assertNotIn(b"\r", no_crlf)

    def test_no_hardcoded_g_drive(self) -> None:
        text = BAT_PATH.read_text(encoding="ascii")
        self.assertIsNone(DRIVE_G_RE.search(text))

    def test_flags_parsed_in_either_order_and_errors_caught(self) -> None:
        harness = self._extract_arg_parser()
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            script = base / "parse_harness.bat"
            script.write_bytes(harness.encode("ascii"))
            target = base / "my proj"
            target.mkdir(parents=True, exist_ok=True)

            def run_args(args: list[str], cwd: Path = base) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    ["cmd", "/c", str(script), *args],
                    cwd=str(cwd),
                    capture_output=True,
                    text=True,
                    timeout=10,
                )

            cases = [
                ([], 0, 'RESULT FRESH=0 WS="" MODE= WF= SKILL= LIST=0'),
                (["--fresh"], 0, 'RESULT FRESH=1 WS="" MODE= WF= SKILL= LIST=0'),
                (["--list-skills"], 0, 'RESULT FRESH=0 WS="" MODE= WF= SKILL= LIST=1'),
                (["--skill", "folder_brief"], 0, 'RESULT FRESH=0 WS="" MODE= WF= SKILL=folder_brief LIST=0'),
                (["--workspace", str(target)], 0, f'RESULT FRESH=0 WS="{target}" MODE= WF= SKILL= LIST=0'),
                (["--fresh", "--workspace", str(target)], 0, f'RESULT FRESH=1 WS="{target}" MODE= WF= SKILL= LIST=0'),
                (["--workspace", str(target), "--fresh"], 0, f'RESULT FRESH=1 WS="{target}" MODE= WF= SKILL= LIST=0'),
                (["--workspace", "my proj"], 0, f'RESULT FRESH=0 WS="{target}" MODE= WF= SKILL= LIST=0'),
                (["--workspace", f"{target}\\"], 0, f'RESULT FRESH=0 WS="{target}" MODE= WF= SKILL= LIST=0'),
                (["--mode", "guarded"], 0, 'RESULT FRESH=0 WS="" MODE=guarded WF= SKILL= LIST=0'),
                (["--mode", "READ_ONLY"], 0, 'RESULT FRESH=0 WS="" MODE=read_only WF= SKILL= LIST=0'),
                (["--workflow", "ASK"], 0, 'RESULT FRESH=0 WS="" MODE= WF=ask SKILL= LIST=0'),
                (["--workflow", "plan", "--mode", "guarded"], 0, 'RESULT FRESH=0 WS="" MODE=guarded WF=plan SKILL= LIST=0'),
                (
                    ["--mode", "AUTO", "--workspace", str(target), "--fresh"],
                    0,
                    f'RESULT FRESH=1 WS="{target}" MODE=auto WF= SKILL= LIST=0',
                ),
                (
                    ["--fresh", "--mode", "guarded", "--workspace", str(target), "--workflow", "DO", "--skill", "debug_project"],
                    0,
                    f'RESULT FRESH=1 WS="{target}" MODE=guarded WF=do SKILL=debug_project LIST=0',
                ),
                (["--workspace"], 1, "Missing path after --workspace"),
                (["--mode"], 1, "Missing value after --mode"),
                (["--mode", "yolo"], 1, "Invalid --mode value"),
                (["--workflow"], 1, "Missing value after --workflow"),
                (["--workflow", "brainstorm"], 1, "Invalid --workflow value"),
                (["--skill"], 1, "Missing value after --skill"),
                (["--list-skills", "--skill", "folder_brief"], 1, "cannot be combined with --skill"),
                (["--workspace", str(base / "missing_dir")], 1, "Workspace folder does not exist"),
                (["--bogus"], 1, "Unknown argument"),
            ]
            for args, expected_rc, expected_substr in cases:
                with self.subTest(args=args):
                    proc = run_args(args)
                    self.assertEqual(proc.returncode, expected_rc, msg=proc.stdout + proc.stderr)
                    self.assertIn(expected_substr, proc.stdout)
                    self.assertNotIn("unexpected", proc.stderr.lower())
