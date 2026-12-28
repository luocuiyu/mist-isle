"""Bound WeChat file save RPC. Only stdout carries the verified VM path to the caller."""
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import sys
import time
import zipfile

import dispatch as d
import delivery
import file_jobs as jobs
import file_receive as ui

MAX_SIZE=512*1024**2
WAIT=6.
BLOCK=ui.Blocked
ID=re.compile("[0-9a-f]{32}")
SIZE=re.compile(r"(\d{1,12}(?:\.\d{1,3})?)\s*([KMGT]?)(?:i?B)?",re.I)


def valid(req):
    return (isinstance(req,dict) and set(req)=={"job_id","fp","index"}
            and all(isinstance(req.get(k),str) and ID.fullmatch(req[k]) for k in ("job_id","fp"))
            and type(req["index"]) is int and 0<=req["index"]<50)


def safe_name(name):
    if (not name or name in (".","..") or len(name.encode())>255 or
            re.search(r"[/\\\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]",name)
            or name.endswith(("…","..."))):
        raise BLOCK("unsafe_filename")
    suffix=Path(name).suffix.lower()
    return suffix if re.fullmatch(r"\.(?:pdf|txt|md|csv|docx?|xlsx?|pptx?|zip|png|jpe?g|webp|json|rtf|odt)",suffix) else ".bin"


def bounds(label):
    """Account for rounded decimal and binary sizes printed by WeChat."""
    for line in label.splitlines()[2:]:
        match=SIZE.fullmatch(line.strip())
        if match:
            text,unit=match.groups()
            if not unit and not line.strip().upper().endswith("B"):
                continue
            n=float(text)
            order=" KMGT".index(unit.upper() or " ")
            precision=len(text.partition(".")[2])
            err=10**(-precision) if order else 0
            low=max(1,int((n-err)*1000**order))
            high=int((n+err)*1024**order)
            if low>MAX_SIZE:
                raise BLOCK("too_large")
            return low,min(MAX_SIZE,high)
    return 1,MAX_SIZE


@contextlib.contextmanager
def directory(job_id):
    """No paths from the host or the contact. Serialize retries per task only."""
    root=d.ROOT/"inbox"
    folder=root/job_id
    for p in (root,folder):
        p.mkdir(mode=0o700,exist_ok=True)
        st=p.lstat()
        if (not stat.S_ISDIR(st.st_mode) or st.st_uid!=os.getuid()
                or (p==folder and st.st_mode & 0o077) or st.st_mode & 0o022):
            raise BLOCK("unsafe_directory")
    fd=os.open(folder,os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield folder
    finally:
        os.close(fd)


@contextlib.contextmanager
def current(req):
    """Check all authorizations again on each transition, including cached reads."""
    with d.transaction() as (states,cfg,roles):
        fp=req["fp"]
        found=[(c,s,s["file_jobs"][fp]) for c,s in states.items()
               if isinstance(s,dict) and fp in s.get("file_jobs",{})]
        if len(found)!=1:
            raise BLOCK("no_current_job")
        chat,st,p=found[0]
        job=p["job"]
        if (roles.get(chat) not in jobs.PRIVATE or roles.get(chat)!=p["role"]
                or chat!=p["sender"] or chat!=p["chat"] or not p.get("issued")
                or p["event_id"]!=fp or req["job_id"]!=job["id"] or st.get("muted")
                or fp in st.get("receipts",[]) or st.get("sending",{}).get("id")==fp):
            raise BLOCK("invalid_job")
        if time.time()>=d.deadline(p):
            raise BLOCK("expired")
        names=jobs.attachments(p)
        if req["index"]>=len(names):
            raise BLOCK("index_not_found")
        name=names[req["index"]]
        if (names.count(name)!=1 or any(name in jobs.attachments(other)
                for other in st["file_jobs"].values() if other is not p and d.deadline(other)>time.time())):
            raise BLOCK("ambiguous_attachment")
        safe_name(name)
        if job["stage"]=="queued":
            raise BLOCK("not_started")
        yield chat,p,name


def entry(p,req):
    return p["job"].get("downloads",{}).get(str(req["index"]),{})


def record(p,req,state,**values):
    job=p["job"]
    r=job.setdefault("downloads",{}).setdefault(str(req["index"]),{})
    r.update(status=state,**values)
    now=time.time()
    if state!="blocked":
        job.update(updated=now,until=min(now+jobs.LEASE,job["limit"]))
        job.pop("reported_stall",None)
    jobs.audit(p,"download_"+state,index=req["index"],bytes=r.get("bytes",0))


def identity(st):
    if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or st.st_uid!=os.getuid():
        raise BLOCK("unsafe_file")
    if st.st_size>MAX_SIZE:
        raise BLOCK("too_large")
    return st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns


def verify(dest,limits,*,wait=WAIT):
    """Wait outside UI and state locks. A filename or a non-empty prefix is not a receipt."""
    low,high=limits
    until=time.monotonic()+wait
    last=stable=None
    size=0
    while True:
        try:
            ident=identity(dest.lstat())
        except FileNotFoundError:
            ident=None
        now=time.monotonic()
        if ident:
            size=ident[2]
            if size>high:
                raise BLOCK("size_mismatch")
            if last!=ident:
                last,stable=ident,now
            elif size>=low and now-stable>=1.0:
                break
        if now>=until:
            return size,None
        time.sleep(.25)
    fd=os.open(dest,os.O_NOFOLLOW|os.O_RDONLY|os.O_NONBLOCK)
    with os.fdopen(fd,"rb") as f:
        if identity(os.fstat(fd))!=ident:
            raise BLOCK("file_changed")
        if dest.suffix==".pdf":
            if b"%PDF-" not in f.read(1024):
                raise BLOCK("invalid_pdf")
            f.seek(max(0,size-4096))
            if b"%%EOF" not in f.read():
                return size,None
        if dest.suffix in (".zip",".docx",".xlsx",".pptx",".odt") and not zipfile.is_zipfile(f):
            return size,None
        os.fchmod(fd,0o600)
        f.seek(0)
        digest=hashlib.sha256()
        for part in iter(lambda:f.read(1024**2),b""):
            digest.update(part)
        if identity(os.fstat(fd))!=ident or identity(dest.lstat())!=ident:
            raise BLOCK("file_changed")
    return size,digest.hexdigest()


def transfer(req):
    with current(req) as (chat,p,name):
        pass
    with directory(req["job_id"]) as folder:
        with current(req) as (chat,p,name):
            job=p["job"]
            info=entry(p,req)
            if info.get("status")=="blocked":
                raise BLOCK(info["code"])
            if not info:
                if job["stage"] not in ("start","download"):
                    raise BLOCK("out_of_order")
                job["stage"]="download"
                record(p,req,"requested",token=secrets.token_hex(12))
                info=entry(p,req)
            token=info["token"]
            if not re.fullmatch("[0-9a-f]{24}",token):
                raise BLOCK("invalid_destination")
            dest=folder/(token+safe_name(name))
        if info["status"] in ("requested","wechat_downloading"):
            def check_size(label):
                _,high=bounds(label)
                if shutil.disk_usage(folder).free<high+16*1024**2:
                    raise BLOCK("insufficient_space")
            def guard():
                delivery.check_row(chat,req["fp"])
                with current(req) as (selected,task,filename):
                    if selected!=chat or name!=filename or entry(task,req)["token"]!=token:
                        raise BLOCK("attachment_changed")
            def reserve(action,label):
                # Persist before the native action. Losing the SSH connection
                # after Save must never cause a second click on retry.
                with current(req) as (selected,task,filename):
                    if selected!=chat or filename!=name or entry(task,req)["token"]!=token:
                        raise BLOCK("attachment_changed")
                    record(task,req,action,limits=list(bounds(label)))
            with d.ui_lock(2):
                guard()
                if dest.exists() or dest.is_symlink():
                    raise BLOCK("destination_changed")
                state,label=ui.request(chat,name,dest,guard,check_size,reserve=reserve,
                    already_requested=info["status"]=="wechat_downloading")
            limits=bounds(label)
            with current(req) as (_,p,_):
                if entry(p,req).get("status")!=state:
                    record(p,req,state,limits=list(limits))
                info=entry(p,req)
            if state=="wechat_downloading":
                return dict(ready=False,result=state,bytes=0)
        size,digest=verify(dest,info["limits"])
        with current(req) as (_,p,_):
            if info.get("sha256") and digest!=info["sha256"]:
                raise BLOCK("file_changed")
            if not digest:
                if size>info.get("bytes",0):
                    record(p,req,"saving",bytes=size)
                return dict(ready=False,result="saving",bytes=size)
            if not info.get("sha256"):
                record(p,req,"ready",bytes=size,sha256=digest)
            return dict(ready=True,result="ready",bytes=size,sha256=digest,
                        vm_path=str(dest),expires_at=d.deadline(p))


def download(req):
    result=dict(ok=False,ready=False,result="invalid_download")
    if not valid(req):
        return result
    result.update(event_id=req["fp"],job_id=req["job_id"],index=req["index"])
    try:
        data=transfer(req)
        return dict(result,ok=True,**data)
    except BLOCK as exc:
        code=str(exc)
        if code=="wechat_downloading":
            return dict(result,ok=True,result=code)
    except (BlockingIOError,TimeoutError):
        code="busy"
    except delivery.Rejected:
        code="authorization_changed"
    except Exception:
        code="download_unconfirmed"
    result["result"]=code
    try:
        with current(req) as (_,p,_):
            status=entry(p,req).get("status")
            if code=="download_unconfirmed" and status in ("saving","wechat_downloading"):
                # The desktop may have accepted the action before losing the
                # control connection. Leave the reservation intact. The next
                # call can check the original file, never repeat that action.
                jobs.audit(p,"download_unconfirmed",index=req["index"])
            elif code in ("busy","not_started","out_of_order","authorization_changed"):
                jobs.audit(p,"download_deferred",code=code,index=req["index"])
            elif status!="blocked":
                record(p,req,"blocked",code=code)
    except Exception:
        pass
    return result


if __name__=="__main__":
    os.umask(0o077)
    try:
        result=download(json.loads(sys.stdin.buffer.read(2049)))
    except (ValueError,OSError):
        result=dict(ok=False,ready=False,result="invalid_download")
    print(json.dumps(result,ensure_ascii=False))
    sys.exit(0 if result["ok"] else 1)
