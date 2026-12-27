#!/usr/bin/env python3
"""Optional AI-host CLI. Save the contact sheet locally without printing base64."""
import argparse
import base64
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import time


def command(args):
    search = args.action == "search"
    argv = ["python3", "-B", "adapter/listener.py", args.action+"-sticker",
            args.chat, args.value]
    if args.fp:
        argv += ["--fp", args.fp]
    if search:
        argv += ["--inline", "--limit", str(args.limit)]
    remote = ('cd "$HOME/wuyu-desktop" && export DISPLAY=:0 '
              'XDG_RUNTIME_DIR="/run/user/$(id -u)" '
              'DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$(id -u)/bus" && exec '
              'timeout 25 ' + shlex.join(argv))
    helper = Path.home() / "workspace/wuyu-service/vm_ssh.sh"
    if helper.is_file() and os.access(helper, os.X_OK):
        return [str(helper), remote]
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "wuyu-vm", remote]


def local_preview(reply):
    encoded = reply.pop("preview_data_url")
    prefix = "data:image/png;base64,"
    if not encoded.startswith(prefix) or len(encoded) > 2_000_000:
        raise ValueError("invalid thumbnail")
    data = base64.b64decode(encoded[len(prefix):], validate=True)
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("expected PNG")
    folder = Path.home() / ".cache/wuyu-stickers"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink() or folder.stat().st_uid != os.getuid() or folder.stat().st_mode & 0o077:
        raise ValueError("unsafe preview directory")
    for file in folder.glob("sheet-*.png"):
        try:
            if time.time()-file.lstat().st_mtime > 90:
                file.unlink()
        except FileNotFoundError:
            pass
    with tempfile.NamedTemporaryFile(dir=folder, prefix="sheet-", suffix=".png",
                                     delete=False) as out:
        out.write(data)
        reply["preview_path"] = out.name


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="action", required=True)
    for name in ("search","send"):
        op = modes.add_parser(name)
        op.add_argument("chat")
        op.add_argument("value", metavar="keyword" if name=="search" else "choice_id")
        op.add_argument("--fp", required=name=="send")
        if name=="search":
            op.add_argument("--limit", type=int, default=10)
    args = parser.parse_args(argv)
    if args.action=="send" and not args.fp:
        parser.error("send requires the current trigger.fp")
    try:
        proc = subprocess.run(command(args), stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=35, text=True, check=False)
        reply = json.loads(proc.stdout)
        if not isinstance(reply,dict) or type(reply.get("ok")) is not bool:
            raise ValueError("unexpected VM response")
        if reply["ok"]:
            if proc.returncode or (args.action=="send" and reply.get("completed") is not True):
                raise ValueError("inconsistent result")
            if args.action=="search":
                local_preview(reply)
    except (subprocess.SubprocessError, OSError, ValueError, TypeError, KeyError, AttributeError):
        reason = "search_unavailable" if args.action=="search" else "unconfirmed; verify before retry"
        reply = dict(ok=False, completed=False, result=reason)
    print(json.dumps(reply, ensure_ascii=False))
    return 0 if reply["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
