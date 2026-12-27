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
    # delivery.deliver owns the desktop lock and the original event deadline.
    # An extra outer five-second lock could discard a valid waiting text.
    args = ["timeout", "-k", "2", "95", "python3", "-B",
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


def batch_item(item, submit=False):
    """Run each helper in its own process. Only the VM serializes UI actions."""
    fp = item["fp"]
    kind = "voice" if "text" in item else "reply"
    try:
        if kind == "voice" and "reply" in item:
            raise ValueError
        script = Path(__file__).resolve().with_name(kind + ".py")
        mode = "--submit" if submit and kind == "voice" else "--send"
        limits = {} if kind == "voice" else {"timeout": 115}
        proc = subprocess.run([sys.executable, "-B", str(script), mode],
                              input=json.dumps(item).encode(), capture_output=True, **limits)
        data = json.loads(proc.stdout)
        if isinstance(data, dict) and data.get("event_id") == fp:
            if (mode == "--submit" and proc.returncode == 0 and data.get("accepted") is True
                    and data.get("completed") is False and data.get("result") == "submitted"):
                return dict(event_id=fp, accepted=True, completed=False, result="submitted")
            if proc.returncode == 0 and data.get("ok") is True and data.get("completed") is True:
                return dict(event_id=fp, ok=True, completed=True, result="confirmed")
            if proc.returncode and data.get("completed") is False:
                code = data.get("result")
                if isinstance(code, str) and re.fullmatch("[a-z_]{1,64}", code):
                    return dict(event_id=fp, ok=False, completed=False, result=code,
                                retry_allowed=kind=="voice" and code=="desktop_busy_before_action"
                                and data.get("retry_allowed") is True)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return dict(event_id=fp, ok=False, completed=False, result="unconfirmed", retry_allowed=False)


def batch(items, *, submit=False):
    from concurrent.futures import ThreadPoolExecutor
    if not isinstance(items, list) or not 1 <= len(items) <= 16:
        raise ValueError("expected 1 to 16 replies")
    fps = [item.get("fp") for item in items if isinstance(item, dict)]
    if len(fps) != len(items) or not all(map(valid_fp, fps)) or len(set(fps)) != len(items):
        raise ValueError("one distinct current fp per reply is required")
    # Separate worker pools prevent a batch of slow syntheses from occupying
    # all text slots. Each result remains associated with the original fp.
    with ThreadPoolExecutor(max_workers=3) as texts, ThreadPoolExecutor(max_workers=2) as voices:
        jobs = [(voices if "text" in item else texts).submit(batch_item, item, submit) for item in items]
        return [job.result() for job in jobs]


def main(args):
    request = json.load(sys.stdin)
    if args in (["--batch-send"], ["--batch-submit"]):
        try:
            results = batch(request, submit=args == ["--batch-submit"])
        except ValueError:
            print(json.dumps(dict(ok=False, result="invalid_batch", sent=False)))
            return 2
        print(json.dumps(results))
        return 0 if all(r["completed"] or r.get("accepted") for r in results) else 1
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
    if "expires_at" in request and (type(request["expires_at"]) not in (int, float)
                                    or not time.time() < request["expires_at"] <= time.time()+125):
        timing(fp, "send_skipped", status="invalid_or_expired")
        print(json.dumps(dict(ok=False, completed=False, event_id=fp, result="invalid_or_expired")))
        return 1
    timing(fp, "send_start")
    start = time.monotonic()
    status, code = "returned", None
    try:
        code = subprocess.run(cmd, stdin=subprocess.DEVNULL, timeout=105).returncode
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
