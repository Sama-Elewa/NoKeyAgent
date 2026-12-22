import subprocess
import sys
import time

print('PARENT_START', flush=True)
child = subprocess.Popen([sys.executable, '-c', 'import time; print(999, flush=True); time.sleep(20)'])
time.sleep(15)
child.wait()
print('PARENT_SHOULD_NOT_REACH', flush=True)
