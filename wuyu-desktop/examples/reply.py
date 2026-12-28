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


def superseded(fp):
    """Cheap early exit for revised work. The VM still validates every actual send."""
    if not valid_fp(fp):
        return False
    try:
        path = Path.home()/".wuyu/host_timing.jsonl"
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                return False
            stream.seek(max(0, info.st_size-131072))
            for row in stream.read(131072).splitlines():
                if b'"superseded"' in row and fp.encode() in row:
                    try:
                        record = json.loads(row)
                        if (isinstance(record, dict) and record.get("fp")==fp
                                and record.get("stage")=="superseded"):
                            return True
                    except (ValueError, UnicodeError):
                        continue
    except (OSError, RuntimeError, AttributeError):
        pass
    return False


def command(request):
    chat, reply, fp = (request[k] for k in ("chat", "reply", "fp"))
    more = request.get("then", [])
    if not isinstance(more,list) or len(more)>3:
        raise ValueError("then must be a list of up to three additional group messages")
    if not all(isinstance(v, str) and v.strip() and "\0" not in v for v in (chat, reply, fp,*more)):
        raise ValueError("chat, reply and fp are required")
    if not valid_fp(fp):
        raise ValueError("expected trigger.fp from the current WAKE")
    if "proactive" in request and type(request["proactive"]) is not bool:
        raise ValueError("proactive must be a boolean")
    if request.get("proactive") and "expires_at" not in request:
        raise ValueError("owner event expiry required")
    # delivery.deliver owns the desktop lock and the original event deadline.
    # An extra outer five-second lock could discard a valid waiting text.
    # proactive=true: fp is the live owner-private event authorizing a
    # proactive text to a whitelist group or listed private chat.
    flag = "--owner-auth-fp" if request.get("proactive") is True else "--fp"
    args = ["timeout", "-k", "2", "155", "python3", "-B",
            "adapter/listener.py", "send", chat, reply, flag, fp]
    if "job_id" in request:
        if (not valid_fp(request["job_id"]) or request.get("proactive") or more or
                "expires_at" not in request):
            raise ValueError("task replies require job_id, fp and deadline")
        args.extend(["--job-id",request["job_id"]])
    args.extend("--then="+part for part in more)
    return vm_command(args)


def vm_command(args):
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
        limits = {} if kind == "voice" else {"timeout": 175}
        proc = subprocess.run([sys.executable, "-B", str(script), mode],
                              input=json.dumps(item).encode(), capture_output=True, **limits)
        data = json.loads(proc.stdout)
        if item.get("proactive") is True:
            if (not isinstance(data,dict) or data.get("proactive") is not True
                    or data.get("auth_fp") != fp or not valid_fp(data.get("event_id"))):
                raise ValueError
            fp = data["event_id"]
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


JOB_STAGES=("start","download","parse","analyze","compose","heartbeat","failed","status")
ERRORS=("unavailable","download_failed","too_large","unsupported","parse_failed",
        "model_error","permission_denied","timeout","cancelled","other")


def checkpoint(item):
    """Record the actual tool call and its result, separately from the platform wake."""
    if (not isinstance(item,dict) or not valid_fp(item.get("fp"))
            or not valid_fp(item.get("job_id")) or item.get("stage") not in JOB_STAGES
            or item.keys()-{"fp","job_id","stage","done","total","ack","error"}
            or ("ack" in item and (type(item["ack"]) is not bool or item["stage"]!="start"))
            or ("error" in item and (item["error"] not in ERRORS or item["stage"]!="failed"))
            or (item["stage"]=="failed" and "error" not in item)
            or (("done" in item or "total" in item) and
                (type(item.get("done")) is not int or type(item.get("total")) is not int
                 or not 0<=item["done"]<=item["total"]<=10**12 or not item["total"]
                 or item["stage"] in ("start","failed","status")))):
        print(json.dumps(dict(ok=False,result="invalid_checkpoint")))
        return 2
    fp,stage=item["fp"],item["stage"]
    if stage!="status" and superseded(fp):
        timing(fp,"job_skipped",status="superseded")
        print(json.dumps(dict(ok=False,result="superseded")))
        return 1
    fields={k:item[k] for k in ("job_id","done","total","error") if k in item}
    if stage!="status":
        timing(fp,"job_"+stage,**fields)
    start=time.monotonic()
    result=dict(ok=False,result="checkpoint_unconfirmed",event_id=fp)
    try:
        cmd=vm_command(["timeout","-k","2","95","python3","-B","service/file_jobs.py"])
        proc=subprocess.run(cmd,input=json.dumps(item).encode(),capture_output=True,timeout=105)
        data=json.loads(proc.stdout)
        if (isinstance(data,dict) and data.get("event_id")==fp and
                (data.get("ok") is False or (proc.returncode==0 and data.get("ok") is True
                                            and data.get("job_id")==item["job_id"]))):
            result=data
    except (OSError,ValueError,subprocess.SubprocessError):
        pass
    if stage!="status":
        timing(fp,"job_return",operation=stage,elapsed=round(time.monotonic()-start,3),
               accepted=result["ok"],ack=result.get("ack") in ("confirmed",))
    print(json.dumps(result,ensure_ascii=False))
    return 0 if result["ok"] else 1


def download(item):
    """Ask the VM to save an indexed attachment. Keep names and file data off argv."""
    if (not isinstance(item,dict) or set(item)!={"fp","job_id","index"}
            or not valid_fp(item["fp"]) or not valid_fp(item["job_id"])
            or type(item["index"]) is not int or not 0<=item["index"]<50):
        print(json.dumps(dict(ok=False,ready=False,result="invalid_download")))
        return 2
    fp=item["fp"]
    if superseded(fp):
        timing(fp,"download_skipped",status="superseded")
        print(json.dumps(dict(ok=False,ready=False,result="superseded")))
        return 1
    start=time.monotonic()
    timing(fp,"download_request",job_id=item["job_id"],index=item["index"])
    result=dict(event_id=fp,ok=False,ready=False,result="download_unconfirmed")
    try:
        cmd=vm_command(["timeout","-k","2","60","python3","-B","service/file_download.py"])
        proc=subprocess.run(cmd,input=json.dumps(item).encode(),capture_output=True,timeout=72)
        data=json.loads(proc.stdout)
        if (isinstance(data,dict) and data.get("event_id")==fp and data.get("job_id")==item["job_id"]
                and data.get("index")==item["index"] and isinstance(data.get("result"),str)
                and re.fullmatch("[a-z_]{1,48}",data["result"])):
            if proc.returncode and data.get("ok") is False:
                result["result"]=data["result"]
            elif proc.returncode==0 and data.get("ok") is True:
                if data.get("ready") is False and data["result"] in ("wechat_downloading","saving"):
                    result=dict(result,ok=True,result=data["result"],bytes=data.get("bytes",0))
                elif (data.get("ready") is True and data["result"]=="ready"
                      and type(data.get("bytes")) is int and data["bytes"]>0
                      and isinstance(data.get("sha256"),str) and re.fullmatch("[0-9a-f]{64}",data["sha256"])
                      and isinstance(data.get("vm_path"),str)
                      and re.fullmatch(r"/[^\\\r\n\x00]+/inbox/"+item["job_id"]+
                                       r"/[0-9a-f]{24}\.[a-z0-9]{2,5}",data["vm_path"])
                      and ".." not in Path(data["vm_path"]).parts):
                    result={k:data[k] for k in ("ok","event_id","job_id","index","ready","result",
                                                "bytes","sha256","vm_path","expires_at") if k in data}
    except (ValueError,OSError,subprocess.SubprocessError):
        pass
    if superseded(fp):
        result=dict(event_id=fp,ok=False,ready=False,result="superseded")
    timing(fp,"download_return",job_id=item["job_id"],index=item["index"],
           elapsed=round(time.monotonic()-start,3),status=result["result"],
           bytes=result.get("bytes",0) if type(result.get("bytes",0)) is int else 0)
    print(json.dumps(result,ensure_ascii=False))
    return 0 if result["ok"] else 1


def trace(fp):
    """Read bounded local timing without SSH, message bodies or cross-event history."""
    if not valid_fp(fp):
        return 2
    rows=[]
    try:
        folder=Path.home()/".wuyu"
        if folder.is_symlink():
            return 1
        fd=os.open(folder/"host_timing.jsonl",os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,"rb") as s:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode & 0o077:
                return 1
            s.seek(max(0,info.st_size-1048576))
            for line in s.read(1048576).splitlines():
                try:
                    record=json.loads(line)
                except (ValueError,UnicodeError):
                    continue
                if not isinstance(record,dict) or record.get("fp")!=fp:
                    continue
                rows.append({k:v for k,v in record.items() if k in (
                    "ts","stage","elapsed","status","returncode","operation","done","total",
                    "accepted","ack","error","replacement","job_id","index","bytes")})
    except FileNotFoundError:
        pass
    except OSError:
        return 1
    print(json.dumps(dict(fp=fp,events=rows[-128:]),ensure_ascii=False))
    return 0


def main(args):
    if len(args)==2 and args[0]=="--trace":
        return trace(args[1])
    request = json.load(sys.stdin)
    if args==["--download"]:
        return download(request)
    if args==["--job"]:
        return checkpoint(request)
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
                fp = trigger.get("fp")
                old = event.get("supersedes")
                if valid_fp(fp) and valid_fp(old) and old != fp:
                    timing(old, "superseded", replacement=fp)
                timing(fp, "wake")
        return 0
    if args == ["--started"]:
        if not isinstance(request, dict) or set(request) != {"fp"} or not valid_fp(request["fp"]):
            return 2
        timing(request["fp"], "worker_started")
        return 0
    relay = args == ["--relay"]
    if relay:
        if (not isinstance(request,dict) or set(request)!={"fp","expires_at"}
                or not valid_fp(request.get("fp"))):
            print(json.dumps(dict(ok=False,completed=False,result="invalid_relay")))
            return 2
        cmd = vm_command(["timeout","-k","2","155","python3","-B","service/relay.py",request["fp"]])
    else:
        cmd = command(request)
    if not relay and args != ["--send"]:
        print('Validated only. Use --send to deliver one current event.')
        return 0
    fp = request["fp"]
    if superseded(fp):
        timing(fp, "send_skipped", status="superseded")
        print(json.dumps(dict(ok=False, completed=False, event_id=fp, result="superseded")))
        return 1
    max_age=7205 if not relay and "job_id" in request else 185
    if "expires_at" in request and (type(request["expires_at"]) not in (int, float)
                                    or not time.time() < request["expires_at"] <= time.time()+max_age):
        timing(fp, "send_skipped", status="invalid_or_expired")
        print(json.dumps(dict(ok=False, completed=False, event_id=fp, result="invalid_or_expired")))
        return 1
    timing(fp, "send_start")
    start = time.monotonic()
    status, code = "returned", None
    try:
        code = subprocess.run(cmd, stdin=subprocess.DEVNULL, timeout=165).returncode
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
