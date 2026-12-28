#!/usr/bin/env python3
"""One short-lived process per Hook invocation. Reuse the desktop list handle."""
import json
import math
import os
from pathlib import Path
import sys
import time

HANDOFF = "poll_handoff.json"


def record_wake(outcome, log, *, action="wake_emitted", **timing):
    prefix = "WAKE new_messages "
    if not outcome.startswith(prefix):
        return
    try:
        for event in json.loads(outcome[len(prefix):]):
            log("delivery.jsonl", action=action, event_id=event["trigger"]["fp"],
                mode=event.get("reply_mode", "normal"), context=event.get("context_source"),
                remaining=round(event["expires_at"] - time.time(), 3), **timing)
    except (OSError, KeyError, TypeError, ValueError):
        pass


def sync_memory(known):
    """Share imports with the poller. A busy or broken profile must not block scanning."""
    from persona import read_profile, status, synchronize, STATE, lock
    try:
        with lock(STATE / "persona.lock", .15):
            version, text = read_profile()
            synchronize(version, text, status(version), known)
    except (OSError, TypeError, ValueError):
        print("memory sync unavailable", file=sys.stderr)


def previous_round(state):
    """Consume under loop.lock. A killed poller cannot leave its predecessor's times."""
    boot = None
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        path = state / HANDOFF
        raw = path.read_bytes()
        path.unlink()
        item = json.loads(raw)
        if item["boot"] == boot:
            return boot, (item["last_scan"], item["finished"])
    except (OSError, KeyError, TypeError, ValueError):
        pass
    return boot, None


def gaps(previous, first):
    if previous:
        last, finished = previous
        if (all(type(v) in (float, int) for v in previous)
                and 0 <= last <= finished <= first and math.isfinite(first)):
            return round(first - finished, 3), round(first - last, 3)
    return None, None


def run(state, tick, log):
    from dispatch import save
    from persona import emit
    from context_read import enrich
    from poll import still_current
    boot, previous = previous_round(state)
    first = time.monotonic()
    end = first + 49
    scans, max_gap, last = 0, 0, first
    try:
        while time.monotonic() < end:
            t = time.monotonic()
            max_gap, last = max(max_gap, t - last), t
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
                decided = time.monotonic()
                raw = outcome
                outcome = enrich(raw, end - decided, log)
                if outcome is None:
                    still_current(raw, obsolete=True)
                    record_wake(raw, log, action="wake_skipped")
                    continue  # Superseded during the desktop read. Scan for the new version.
                if end-time.monotonic()>.55 and not still_current(outcome):
                    record_wake(outcome, log, action="wake_skipped")
                    continue
                enriched = time.monotonic()
                emit(outcome)
                emitted = time.monotonic()
                record_wake(outcome, log, tick_elapsed=round(decided - t, 3),
                            context_elapsed=round(enriched - decided, 3),
                            emit_elapsed=round(emitted - enriched, 3),
                            scan_to_wake=round(emitted - t, 3))
                return
            # No extra sleep before SSH hands control to the next poller.
            if t + .25 >= end:
                break
            time.sleep(max(0, t + .25 - time.monotonic()))
        print("SILENT no_change")
    finally:
        finished = time.monotonic()
        handoff, between_scans = gaps(previous, first)
        if boot:
            try:
                save(HANDOFF, dict(boot=boot, last_scan=last, finished=finished))
            except OSError:
                pass
        try:
            log("timing.jsonl", scans=scans, seconds=round(finished - first, 3),
                max_gap=round(max_gap, 3), handoff_gap=handoff, scan_gap=between_scans)
        except OSError:
            pass  # Do not turn a successfully emitted event into an SSH failure.


def main(known=None):
    os.umask(0o077)
    uid = os.getuid()
    os.environ.setdefault("DISPLAY", ":0")
    os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    os.environ.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    from poll import tick, STATE, lock, log
    STATE.mkdir(exist_ok=True, parents=True)
    if known is not None:
        sync_memory(known)
    try:
        with lock(STATE / "loop.lock", 0):
            run(STATE, tick, log)
    except TimeoutError:
        print("SILENT already_running")


if __name__ == "__main__":
    main(sys.argv[2] if len(sys.argv) == 3 and sys.argv[1] == "--sync-known" else None)
