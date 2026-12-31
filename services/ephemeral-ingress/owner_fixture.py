"""Synthetic owner for test_containment: leaves the worst kind of descendant."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import memory
import supervisor

ESCAPE = """
import os, sys, time
if os.fork(): os._exit(0)
os.setsid()
if os.fork(): os._exit(0)
os.closerange(0, 4096)
while True:
    with open(sys.argv[1], 'w') as out: out.write(str(os.getpid()))
    time.sleep(0.02)
"""

directory, mode = Path(sys.argv[1]), sys.argv[2]
lock, fence = supervisor.adopt("fixture")
memory.protect()
subprocess.run([sys.executable, "-c", ESCAPE, str(directory / "escaped")], check=True)
action = lock.spawn([sys.executable, "-c", "import time; time.sleep(0.6)"])


def drain(_number, _frame):
    result = action.wait()  # a stop must not have signalled the action itself
    (directory / "drained").write_text(str(result))
    raise SystemExit(0)


signal.signal(signal.SIGTERM, drain)
while not (directory / "escaped").exists():
    time.sleep(0.01)
(directory / "ready.tmp").write_text(json.dumps({"owner": os.getpid(), "supervisor": os.getppid(), "swapless": fence.swapless()}))
(directory / "ready.tmp").rename(directory / "ready")
if mode == "exit":
    raise SystemExit(7)
while True:
    signal.pause()
