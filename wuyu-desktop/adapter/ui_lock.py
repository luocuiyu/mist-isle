"""Bound waits for the single desktop. Pass the lock through timeout/exec."""
import fcntl
import json
import os
import sys
import time

if len(sys.argv)<2:
    sys.exit(2)
with open(os.environ.get("WUYU_UI_LOCK","/tmp/wuyu-ui.lock"), "a") as f:
    end = time.monotonic()+5
    while True:
        try:
            fcntl.flock(f,fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic()>=end:
                print(json.dumps(dict(ok=False,result="desktop_busy_before_action")))
                sys.exit(75)
            time.sleep(.04)
    os.set_inheritable(f.fileno(),True)
    os.environ["WUYU_UI_LOCK_FD"]=str(f.fileno())
    os.execvp(sys.argv[1], sys.argv[1:])
