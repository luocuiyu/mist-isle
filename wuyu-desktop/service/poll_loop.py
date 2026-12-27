#!/usr/bin/env python3
"""One short-lived process per Hook invocation. Reuse the desktop list handle."""
import json
import os
import sys
import time


def record_wake(outcome, log):
    prefix = "WAKE new_messages "
    if not outcome.startswith(prefix):
        return
    try:
        for event in json.loads(outcome[len(prefix):]):
            log("delivery.jsonl",action="wake_emitted",event_id=event["trigger"]["fp"],
                mode=event.get("reply_mode","normal"),context=event.get("context_source"),
                remaining=round(event["expires_at"]-time.time(),3))
    except (OSError,KeyError,TypeError,ValueError):
        pass

def main():
    os.umask(0o077)
    uid = os.getuid()
    os.environ.setdefault("DISPLAY", ":0")
    os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    os.environ.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    from poll import tick, STATE, lock, log
    from persona import emit
    from context_read import enrich
    STATE.mkdir(exist_ok=True, parents=True)
    end = time.monotonic()+49
    scans = 0
    gaps = []
    last = None
    try:
        with lock(STATE/"loop.lock",0):
            while time.monotonic() < end:
                t = time.monotonic()
                if last:
                    gaps.append(t-last)
                last = t
                try:
                    outcome = tick(live=True)
                except TimeoutError:
                    outcome = "SILENT busy"
                except Exception as exc:
                    log("delivery.jsonl", action="poll_error", reason=type(exc).__name__)
                    outcome = "SILENT error"
                    time.sleep(.5)
                scans += 1
                if outcome.startswith("WAKE "):
                    outcome = enrich(outcome, end-time.monotonic(), log)
                    if outcome is None:
                        continue  # Superseded during the desktop read. Scan for the new version.
                    emit(outcome)
                    record_wake(outcome,log)
                    return
                time.sleep(max(0,t+.25-time.monotonic()))
    except TimeoutError:
        print("SILENT already_running")
        return
    finally:
        if scans:
            log("timing.jsonl",scans=scans,seconds=round(49-end+time.monotonic(),3),
                max_gap=round(max(gaps or [0]),3))
    print("SILENT no_change")


if __name__ == "__main__":
    main()
