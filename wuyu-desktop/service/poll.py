#!/usr/bin/env python3
"""Muse Hook protocol. Never open a chat while holding poll.lock."""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from dispatch import (STATE, ROOT, config, transaction, lock, ui_lock, save, load,
                      observe, ready, recover, log)
import listener

_CHILD = None


def sample(names):
    status, snap, _ = listener.conversations(allowlist=names)
    if status != "ok" or snap is None:
        raise RuntimeError("desktop_unavailable")
    return {c:vars(s) for c,s in snap.chats.items() if c in names and s.preview is not None}


def recover_one():
    try:
        with lock(STATE/"recovery.lock", 0):
            with transaction() as (states, cfg, roles):
                tasks = [(s["recovery"],c) for c,s in states.items() if s.get("recovery")
                         and s["recovery"].get("retry",0)<=time.time()
                         and roles.get(c)=="group" and time.time()-s["recovery"]["ts"]<25]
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
    with transaction(.15) as (states, cfg, roles):
        for chat, row in rows.items():
            if chat not in roles:
                continue
            st = states.setdefault(chat,{})
            if st.get("scanned_at",0) > start:
                continue  # A fresher pre-send sample committed while we were reading.
            observe(st, chat, roles[chat], row, now, cfg.get("account","Muse"))
        events = ready(states, roles, now, rows)
        needed = any(s.get("recovery") and s["recovery"].get("retry",0)<=now for s in states.values())
    if needed:
        launch()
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
