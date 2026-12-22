import json
import subprocess
from pathlib import Path

agent_root = Path('G:/Agent')

def read_utf8(p):
    return p.read_text(encoding='utf-8-sig', errors='replace') if p.is_file() else ''

ps_cmd = 'Get-CimInstance Win32_Process | Select-Object ProcessId, Name, ExecutablePath, CommandLine | ConvertTo-Json -Compress'
res = subprocess.run(['powershell.exe', '-NoProfile', '-Command', ps_cmd], capture_output=True, text=True, timeout=15)
all_procs = json.loads(res.stdout) if (res.returncode == 0 and res.stdout.strip()) else []
if isinstance(all_procs, dict):
    all_procs = [all_procs]

interesting = []
ff_count = 0
for pr in all_procs:
    nm = str(pr.get('Name') or '').lower()
    if nm == 'firefox.exe':
        ff_count += 1
    elif 'autohotkey' in nm or 'python' in nm or nm == 'py.exe':
        interesting.append({
            'pid': pr.get('ProcessId'),
            'name': pr.get('Name'),
            'exe': pr.get('ExecutablePath'),
            'cmd': str(pr.get('CommandLine') or '')[:160],
        })

bridge = read_utf8(agent_root / 'ahk' / 'bridge.ahk')
nl = chr(10)
wait_def_idx = bridge.find(nl + 'WaitForGenerationDone(')
wait_def = bridge[wait_def_idx + 1:wait_def_idx + 1800] if wait_def_idx != -1 else 'NOT_FOUND'

scroll_def_idx = bridge.find(nl + 'ScrollChatToBottom(')
scroll_def = bridge[scroll_def_idx + 1:scroll_def_idx + 700] if scroll_def_idx != -1 else 'NOT_FOUND'

settings_raw = read_utf8(agent_root / 'config' / 'settings.json')
settings_obj = json.loads(settings_raw) if settings_raw.strip() else {}

log_lines = read_utf8(agent_root / 'logs' / 'agent.log').splitlines()[-12:]

out = {
    'firefox_proc_count': ff_count,
    'interesting_procs': interesting,
    'settings_ahk': settings_obj.get('ahk', {}),
    'calibration_raw': read_utf8(agent_root / 'state' / 'ahk_calibration.json').strip(),
    'session_raw': read_utf8(agent_root / 'state' / 'session.json').strip(),
    'log_tail': log_lines,
    'scroll_def': scroll_def,
    'wait_def': wait_def,
}
print(json.dumps(out, indent=2, ensure_ascii=False))
