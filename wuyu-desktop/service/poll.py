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

_CHILD = None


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


def tick():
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
    with transaction(.15) as (states, cfg, roles):
        for chat in (states.keys() | rows.keys()) & roles.keys():
            # Commit only a complete observation + decision for this chat.
            try:
                st = copy.deepcopy(states.get(chat, {}))
                if chat in rows and st.get("scanned_at",0) <= start:
                    observe(st, chat, roles[chat], rows[chat], now, cfg.get("account","Muse"),
                            cfg.get("participation_groups"))
                batch = ready({chat:st}, roles, now, rows)
            except Exception as exc:
                log("delivery.jsonl",chat=chat,action="chat_error",reason=type(exc).__name__)
                continue
            states[chat] = st
            events.extend(batch)
        needed = any(due_recovery(s, now) for s in states.values())
    events.sort(key=rank)
    if needed:
        try:
            launch()
        except OSError as exc:
            log("delivery.jsonl",action="recovery_error",reason=type(exc).__name__)
    return "WAKE new_messages " + json.dumps(events,ensure_ascii=False) if events else "SILENT no_change"


def main():
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True)
    if sys.argv[1:2] == ["--verify-test"]:
        from verify_group import main as verify_test
        return verify_test(sys.argv[2:])
    if sys.argv[1:2] == ["--recover"]:
        return recover_one()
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
