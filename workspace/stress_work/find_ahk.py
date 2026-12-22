import json
import os
import shutil
import winreg
from pathlib import Path

candidates = []
for env_name in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA'):
    base = os.environ.get(env_name)
    if not base:
        continue
    for sub in ('AutoHotkey', 'Programs/AutoHotkey'):
        ahk_dir = Path(base) / sub
        if not ahk_dir.exists():
            continue
        for exe_name in ('AutoHotkey64.exe', 'AutoHotkey32.exe', 'AutoHotkey.exe'):
            for p in sorted(ahk_dir.rglob(exe_name)):
                s = str(p)
                if s not in candidates:
                    candidates.append(s)

path_hits = {
    name: shutil.which(name)
    for name in ('AutoHotkey64.exe', 'AutoHotkey32.exe', 'AutoHotkey.exe', 'python.exe', 'py.exe')
}

assoc = None
try:
    with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, '.ahk') as k:
        prog_id, unused_a = winreg.QueryValueEx(k, '')
    with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, prog_id + '/shell/open/command') as k:
        cmd, unused_b = winreg.QueryValueEx(k, '')
    assoc = {'prog_id': prog_id, 'command': cmd}
except OSError as exc:
    assoc = {'error': str(exc)}

print(json.dumps({'candidates': candidates, 'path_hits': path_hits, 'ahk_assoc': assoc}, indent=2))
