#!/usr/bin/env python3
"""Send one versioned text reply from the AI host. Read JSON from stdin."""
import json
import re
import shlex
import subprocess
import sys


def command(request):
    chat, reply, fp = (request[k] for k in ("chat", "reply", "fp"))
    more = request.get("then", [])
    if not isinstance(more,list) or len(more)>3:
        raise ValueError("then must be a list of up to three additional group messages")
    if not all(isinstance(v, str) and v.strip() and "\0" not in v for v in (chat, reply, fp,*more)):
        raise ValueError("chat, reply and fp are required")
    if not re.fullmatch("[0-9a-f]{32}", fp):
        raise ValueError("expected trigger.fp from the current WAKE")
    args = ["python3", "-B", "adapter/ui_lock.py", "timeout", "60", "python3", "-B",
            "adapter/listener.py", "send", chat, reply, "--fp", fp]
    args.extend("--then="+part for part in more)
    remote = ('cd "$HOME/wuyu-desktop" && export DISPLAY=:0 '
              'XDG_RUNTIME_DIR="/run/user/$(id -u)" '
              'DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$(id -u)/bus" && exec ')
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "wuyu-vm",
            remote + shlex.join(args)]


if __name__ == "__main__":
    request = json.load(sys.stdin)
    cmd = command(request)
    if sys.argv[1:] != ["--send"]:
        print('Validated only. Use --send to deliver one current event.')
        raise SystemExit(0)
    result = subprocess.run(cmd, stdin=subprocess.DEVNULL, timeout=75)
    raise SystemExit(result.returncode)
