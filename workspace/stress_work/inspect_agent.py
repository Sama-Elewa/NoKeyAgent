import json
import os
import subprocess
from pathlib import Path

agent_root = Path('G:/Agent')

def read_utf8(p):
    if not p.is_file():
        return None
    return p.read_text(encoding='utf-8-sig', errors='replace')

ps_cmd = 'Get-CimInstance Win32_Process | Select-Object ProcessId, Name, ExecutablePath | ConvertTo-Json -Compress'
procs = []
try:
    res = subprocess.run(['powershell.exe', '-NoProfile', '-Command', ps_cmd], capture_output=True, text=True, timeout=15)
    if res.returncode == 0 and res.stdout.strip():
        all_procs = json.loads(res.stdout)
        if isinstance(all_procs, dict):
            all_procs = [all_procs]
        for pr in all_procs:
            nm = str(pr.get('Name') or '').lower()
            if 'autohotkey' in nm or 'python' in nm or 'firefox' in nm:
                procs.append(pr)
except Exception as exc:
    procs = [{'error': str(exc)}]

files_present = sorted(str(p.relative_to(agent_root)).replace(chr(92), '/') for p in agent_root.rglob('*') if 'workspace' not in p.parts)

log_path = agent_root / 'logs' / 'agent.log'
log_tail = read_utf8(log_path).splitlines()[-30:] if log_path.is_file() else []

bridge_src = read_utf8(agent_root / 'ahk' / 'bridge.ahk') or ''
wait_idx = bridge_src.find('WaitForGenerationDone(')
wait_snippet = bridge_src[wait_idx:wait_idx + 2200] if wait_idx != -1 else ''
handle_idx = bridge_src.find('HandleSendAndCapture(')
handle_snippet = bridge_src[handle_idx:handle_idx + 2800] if handle_idx != -1 else ''
scroll_idx = bridge_src.find('ScrollChatToBottom(')
scroll_snippet = bridge_src[scroll_idx:scroll_idx + 800] if scroll_idx != -1 else ''

settings_raw = read_utf8(agent_root / 'config' / 'settings.json')
settings_ahk = {}
try:
    settings_ahk = json.loads(settings_raw).get('ahk', {}) if settings_raw else {}
except Exception as exc:
    settings_ahk = {'parse_error': str(exc)}

summary = {
    'files_present': files_present,
    'matching_procs': procs,
    'log_tail': log_tail,
    'settings_ahk': settings_ahk,
    'calibration': read_utf8(agent_root / 'state' / 'ahk_calibration.json'),
    'session': read_utf8(agent_root / 'state' / 'session.json'),
    'launch_bat_exists': (agent_root / 'launch_agent.bat').exists(),
    'desktop_path': str(Path(os.environ.get('USERPROFILE', '')) / 'Desktop'),
    'desktop_exists': (Path(os.environ.get('USERPROFILE', '')) / 'Desktop').exists(),
    'scroll_snippet': scroll_snippet,
    'handle_snippet': handle_snippet,
    'wait_snippet': wait_snippet,
}
print(json.dumps(summary, indent=2, ensure_ascii=False))
