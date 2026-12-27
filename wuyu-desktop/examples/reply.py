#!/usr/bin/env python3
"""Send versioned replies and record local timing on the AI host."""
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import time


def valid_fp(fp):
    return isinstance(fp, str) and re.fullmatch("[0-9a-f]{32}", fp) is not None


def timing(fp, stage, **fields):
    """Best effort only. No names, messages, commands or exception strings."""
    if not valid_fp(fp):
        return
    try:
        record = json.dumps(dict(ts=time.time(), fp=fp, stage=stage, **fields)) + "\n"
        folder = Path.home() / ".wuyu"
        folder.mkdir(mode=0o700, exist_ok=True)
        directory = os.open(folder, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(directory)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                return
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NONBLOCK | os.O_NOFOLLOW
            fd = os.open("host_timing.jsonl", flags, 0o600, dir_fd=directory)
            try:
                info = os.fstat(fd)
                if (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                        and info.st_uid == os.getuid() and not info.st_mode & 0o077):
                    os.write(fd, record.encode("ascii"))
            finally:
                os.close(fd)
        finally:
            os.close(directory)
    except (OSError, RuntimeError, AttributeError):
        pass


def command(request):
    chat, reply, fp = (request[k] for k in ("chat", "reply", "fp"))
    more = request.get("then", [])
    if not isinstance(more,list) or len(more)>3:
        raise ValueError("then must be a list of up to three additional group messages")
    if not all(isinstance(v, str) and v.strip() and "\0" not in v for v in (chat, reply, fp,*more)):
        raise ValueError("chat, reply and fp are required")
    if not valid_fp(fp):
        raise ValueError("expected trigger.fp from the current WAKE")
    args = ["python3", "-B", "adapter/ui_lock.py", "timeout", "60", "python3", "-B",
            "adapter/listener.py", "send", chat, reply, "--fp", fp]
    args.extend("--then="+part for part in more)
    remote = ('cd "$HOME/wuyu-desktop" && export DISPLAY=:0 '
              'XDG_RUNTIME_DIR="/run/user/$(id -u)" '
              'DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$(id -u)/bus" && exec ')
    remote += shlex.join(args)
    helper = Path.home() / "workspace/wuyu-service/vm_ssh.sh"
    if helper.is_file() and os.access(helper, os.X_OK):
        return [str(helper), remote]
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "wuyu-vm", remote]


def main(args):
    request = json.load(sys.stdin)
    if args == ["--record-wake"]:
        if not isinstance(request, list):
            return 2
        for event in request:
            trigger = event.get("trigger") if isinstance(event, dict) else None
            if isinstance(trigger, dict):
                timing(trigger.get("fp"), "wake")
        return 0
    if args == ["--started"]:
        if not isinstance(request, dict) or set(request) != {"fp"} or not valid_fp(request["fp"]):
            return 2
        timing(request["fp"], "worker_started")
        return 0
    cmd = command(request)
    if args != ["--send"]:
        print('Validated only. Use --send to deliver one current event.')
        return 0
    fp = request["fp"]
    timing(fp, "send_start")
    start = time.monotonic()
    status, code = "returned", None
    try:
        code = subprocess.run(cmd, stdin=subprocess.DEVNULL, timeout=75).returncode
    except subprocess.TimeoutExpired:
        status = "timeout"
    except OSError:
        status = "error"
    timing(fp, "ssh_return", elapsed=round(time.monotonic()-start, 3),
           status=status, returncode=code)
    if code is None:
        print(json.dumps(dict(ok=False, completed=False, result="unconfirmed; verify before retry")))
        return 1
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
