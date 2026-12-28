#!/usr/bin/env python3
"""Muse Hook protocol. Never open a chat while holding poll.lock."""
import argparse
import copy
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from dispatch import (STATE, ROOT, config, transaction, lock, ui_lock, save, load,
                      observe, ready, recover, log, rank)
import listener
import proactive
import turns
from dispatch import deadline

_CHILD = None
_ACK_CHILD = None


def sample(names):
    status, snap, _ = listener.conversations(allowlist=names)
    if status != "ok" or snap is None:
        raise RuntimeError("desktop_unavailable")
    return {c:vars(s) for c,s in snap.chats.items() if c in names and s.preview is not None}


def due_recovery(st, now):
    job = st.get("recovery") if isinstance(st,dict) else None
    return (isinstance(job,dict) and isinstance(job.get("retry",0),(float,int))
            and isinstance(job.get("ts"),(float,int)) and "id" in job and "expand" in job
            and job.get("retry",0) <= now and now-job["ts"] < 25)


def recover_one():
    try:
        with lock(STATE/"recovery.lock", 0):
            with transaction() as (states, cfg, roles):
                tasks = [(s["recovery"],c) for c,s in states.items()
                         if roles.get(c)=="group" and due_recovery(s,time.time())]
                if not tasks:
                    return
                task, chat = min(tasks, key=lambda t:t[0]["ts"])
            # No state lock held while reading. One short page per UI lock.
            ok = False
            try:
                with ui_lock(.2):
                    ok, msgs = listener.read_messages(chat, 20 if task["expand"] else 6)
            except Exception:
                ok = False
            with transaction() as (states, cfg, roles):
                st = states.get(chat, {})
                job = st.get("recovery", {})
                if roles.get(chat)!="group" or job.get("id") != task["id"]:
                    return
                if ok:
                    recover(st, chat, task, msgs, time.time())
                else:
                    job["tries"] += 1
                    job["retry"] = time.time() + .5
                    if job["tries"] >= 3:
                        st.pop("recovery")
                        log("delivery.jsonl", chat=chat, action="recovery_skipped")
    except TimeoutError:
        return


def launch():
    global _CHILD
    if _CHILD is not None and _CHILD.poll() is None:
        return
    _CHILD = subprocess.Popen(["timeout","20",sys.executable,"-B",str(Path(__file__).resolve()),
                               "--recover"], start_new_session=True, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def launch_ack(fp):
    """Detached from the SSH stdout and the polling process's desktop locks."""
    global _ACK_CHILD
    _ACK_CHILD = subprocess.Popen(
        ["timeout","-k","2","12",sys.executable,"-B",str(Path(__file__).resolve()),
         "--ack-ping",fp],start_new_session=True, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)


def ack_ping(fp):
    from delivery import deliver
    with transaction() as (states,cfg,roles):
        for chat,st in states.items():
            if roles.get(chat)!="group" or not isinstance(st,dict):
                continue
            p = st.get("pending") or {}
            if p.get("event_id")==fp and p.get("ack_scheduled"):
                break
        else:
            return
    deliver(chat,"在呢",fp,quick=True)


def tick(*, live=False):
    cfg, roles = config()
    start = time.time()
    try:
        rows = sample(roles)
    except Exception:
        h = load("health.json", {})
        h["fail_streak"] = h.get("fail_streak",0)+1
        notify = h["fail_streak"] >= 60 and not h.get("alerted")
        if notify:
            h["alerted"] = True
        save("health.json", h)
        if notify:
            return "WAKE login_abnormal " + json.dumps(h)
        return "SILENT unavailable"
    if load("health.json", {}).get("fail_streak"):
        save("health.json", dict(fail_streak=0, alerted=False))
    now = time.time()
    events = []
    ack = None
    available = live and (_ACK_CHILD is None or _ACK_CHILD.poll() is not None)
    with transaction(.15) as (states, cfg, roles):
        for chat in (states.keys() | rows.keys()) & roles.keys():
            # Commit only a complete observation + decision for this chat.
            try:
                st = copy.deepcopy(states.get(chat, {}))
                if chat in rows and st.get("scanned_at",0) <= start:
                    observe(st, chat, roles[chat], rows[chat], now, cfg.get("account","Muse"),
                            cfg.get("participation_groups"))
                batch = ready({chat:st}, roles, now, rows)
                if (roles[chat]=="owner" and chat==cfg.get("owner")
                        and cfg.get("owner_proactive") is True):
                    for item in batch:
                        plan = proactive.instruction(item["trigger"]["text"], cfg.get("groups", {}))
                        if plan:
                            item["group_request"] = dict(plan, proactive=True,
                                fp=item["trigger"]["fp"], expires_at=item["expires_at"])
                            item["delivery"] = ("核实主人明确要求发群消息后，先把 group_request 原样作为 JSON "
                                "标准输入交给 python3 -B ~/hooks/scripts/reply.py --send。"
                                "按实际回执回复主人。未确认不重发，不改群名或正文。")
                p = st.get("pending") or {}
                if live and batch and p.get("ping") and p.get("issued")==now:
                    p["live_ping"] = True
                if (available and ack is None and chat in rows and not batch and not st.get("sending")
                        and p.get("live_ping") and not p.get("ack_scheduled")
                        and turns.can_ack(st,p,cfg,chat,now)):
                    p["ack_scheduled"] = now
                    ack = p["event_id"]
            except Exception as exc:
                log("delivery.jsonl",chat=chat,action="chat_error",reason=type(exc).__name__)
                continue
            states[chat] = st
            events.extend(batch)
        needed = any(due_recovery(s, now) for s in states.values())
    events.sort(key=rank)
    if ack:
        try:
            launch_ack(ack)
        except OSError as exc:
            log("delivery.jsonl",event_id=ack,action="ack_skipped",reason=type(exc).__name__)
    if needed:
        try:
            launch()
        except OSError as exc:
            log("delivery.jsonl",action="recovery_error",reason=type(exc).__name__)
    return "WAKE new_messages " + json.dumps(events,ensure_ascii=False) if events else "SILENT no_change"


def queue_status(chat):
    """Read one allowlisted queue without consuming events or touching WeChat."""
    from collections import deque
    now = time.time()
    _, roles = config()
    if chat not in roles:
        return {"ok":False,"reason":"not_allowed"}
    st = load("engine_state.json",{}).get(chat,{})
    pending = []
    for p in turns.all_pending(st):
        state = ("expired" if deadline(p)<=now else
                 "sending" if st.get("sending",{}).get("id")==p.get("event_id") else
                 "issued" if p.get("issued") else "waiting")
        pending.append(dict(sender=p.get("sender"),event_id=p.get("event_id"),
                            thread_id=p.get("thread_id"),status=state,
                            mode=p.get("reply_mode","normal"),
                            waited=round(max(0,now-p.get("issued",now)),2),
                            slow=state=="issued" and bool(p.get("slow_logged")),
                            expires_at=deadline(p)))
    path = STATE/"delivery.jsonl"
    outcomes = {}
    if path.exists():
        with path.open("rb") as f:
            f.seek(max(0,os.fstat(f.fileno()).st_size-131072))
            for line in deque(f, maxlen=512):
                try:
                    r = json.loads(line)
                except (ValueError,UnicodeError):
                    continue
                if r.get("chat")!=chat or not r.get("event_id"):
                    continue
                if r.get("action") not in ("confirmed","cancelled","revised","superseded",
                                           "unconfirmed","refused","orphaned_claim","blocked_before_click"):
                    continue
                key = r["event_id"]
                if r["action"]=="refused" and key in outcomes:
                    continue
                outcomes[key] = {k:r[k] for k in ("ts","event_id","thread_id","sender","action",
                                  "replacement","cause","reason","source","parts_confirmed") if k in r}
    return dict(ok=True,chat=chat,pending=pending,
                continuous={k:v for k,v in st.get("sessions",{}).items() if v>now},
                recent=list(outcomes.values())[-20:])


def main():
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True)
    if sys.argv[1:2] == ["--queue"]:
        parser = argparse.ArgumentParser()
        parser.add_argument("--queue",required=True)
        print(json.dumps(queue_status(parser.parse_args().queue),ensure_ascii=False))
        return
    if sys.argv[1:2] == ["--verify-test"]:
        from verify_group import main as verify_test
        return verify_test(sys.argv[2:])
    if sys.argv[1:2] == ["--recover"]:
        return recover_one()
    if sys.argv[1:2] == ["--ack-ping"] and len(sys.argv)==3:
        return ack_ping(sys.argv[2])
    if sys.argv[1:2] == ["--complete"]:
        from delivery import acknowledge
        ap = argparse.ArgumentParser()
        ap.add_argument("--complete", required=True)
        ap.add_argument("sent_text")
        ap.add_argument("--fp")
        args = ap.parse_args()
        print(json.dumps(acknowledge(args.complete,args.sent_text,args.fp),ensure_ascii=False))
        return
    try:
        print(tick(),flush=True)
    except TimeoutError:
        print("SILENT locked")


if __name__ == "__main__":
    main()
