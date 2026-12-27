#!/usr/bin/env python3
"""One bounded SSH upload for an issued voice event. Nothing to execute in the packet."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import dispatch
import delivery
import send_voice
import turns

MAX_BYTES = 4 * 1024 * 1024


def response(fp, result, retry=False):
    ok = result == "confirmed"
    return dict(event_id=fp, ok=ok, completed=ok, result=result, retry_allowed=retry)


def parse(stream):
    line = stream.readline(4097)
    if len(line) > 4096 or not line.endswith(b"\n"):
        raise ValueError
    req = json.loads(line)
    if (not isinstance(req, dict) or set(req) != {"chat", "fp", "expires_at", "size", "sha256"}
            or not isinstance(req["chat"], str) or not req["chat"].strip() or "\0" in req["chat"]
            or len(req["chat"]) > 256 or not isinstance(req["fp"], str)
            or not re.fullmatch("[a-f0-9]{32}", req["fp"])
            or not isinstance(req["sha256"], str) or not re.fullmatch("[a-f0-9]{64}", req["sha256"])
            or type(req["size"]) is not int or not 512 <= req["size"] <= MAX_BYTES
            or type(req["expires_at"]) not in (float, int) or not math.isfinite(req["expires_at"])):
        raise ValueError
    return req


def authorize(req):
    chat, fp = req["chat"], req["fp"]
    with dispatch.transaction() as (states, _, roles):
        if chat not in roles:
            raise delivery.Rejected("not_allowed")
        state = states.get(chat, {})
        delivery.validate(state, roles[chat], fp, time.time(), before_lock=True)
        p = turns.find(state, fp)
        if not dispatch.voice_requested(p):
            raise delivery.Rejected("voice_not_requested")
        expires = dispatch.deadline(p)
        if abs(req["expires_at"] - expires) > .001:
            raise delivery.Rejected("deadline_mismatch")
        return expires


def receive(stream, *, alarm=False):
    fp = None
    started = time.monotonic()
    try:
        req = parse(stream)
        fp = req["fp"]
        data = stream.read(req["size"] + 1)
        if (len(data) != req["size"] or hashlib.sha256(data).hexdigest() != req["sha256"]
                or not (data.startswith(b"ID3") or data[0] == 255 and data[1] & 224 == 224)):
            return response(fp, "invalid_audio")
        if alarm:
            signal.alarm(0)
        expires = authorize(req)
        remaining = expires - time.time()
        dispatch.log("delivery.jsonl", action="voice_received", event_id=fp,
                     remaining=round(remaining, 3), elapsed=round(time.monotonic()-started, 3))
        if remaining <= 6:
            return response(fp, "insufficient_time")
        # Parallel preparation is independent of the UI, the poll lock and
        # other voice requests. delivery revalidates everything before clicking.
        with tempfile.TemporaryDirectory(prefix="wuyu-voice-") as tmp:
            mp3 = Path(tmp) / "input.mp3"
            mp3.write_bytes(data)
            start = time.monotonic()
            wav, seconds = send_voice.prepare_wav(str(mp3), tmp, timeout=min(10, remaining-5),
                                                  mp3_only=True)
            dispatch.log("delivery.jsonl", action="voice_prepared", event_id=fp,
                         duration=round(seconds, 3), elapsed=round(time.monotonic()-start, 3))
            if not 0 < seconds <= 55:
                return response(fp, "invalid_duration")
            if expires - time.time() <= seconds + 5:
                return response(fp, "insufficient_time")

            def transport(guard):
                return send_voice.send_prepared(req["chat"], wav, seconds, guard, expires)

            outcome = delivery.deliver(req["chat"], str(mp3), fp, "voice",
                                       transport=transport, voice_seconds=seconds)
            if (outcome.get("ok") is True and outcome.get("completed") is True
                    and outcome.get("event_id") == fp):
                return response(fp, "confirmed")
            code = outcome.get("result", "")
            if code == "desktop_busy_before_action" and expires-time.time() > seconds+8:
                authorize(req)
                return response(fp, code, True)
            return response(fp, code if re.fullmatch("[a-z_]{1,64}", code) else "unconfirmed")
    except delivery.Rejected as exc:
        return response(fp, str(exc))
    except (ValueError, OverflowError, UnicodeError):
        return response(fp, "invalid_request")
    except (TimeoutError, subprocess.TimeoutExpired):
        return response(fp, "timeout")
    except Exception:
        return response(fp, "voice_error")
    finally:
        if alarm:
            signal.alarm(0)


def timed_out(*_):
    raise TimeoutError


def probe(stream):
    """Transport and dependency check only. Never open a chat or change audio settings."""
    payload = stream.read(1025)
    missing = [cmd for cmd in ("pactl", "paplay", "xdotool", "wuyu-wxcal") if not shutil.which(cmd)]
    if not (shutil.which("ffmpeg") or shutil.which("gst-launch-1.0")):
        missing.append("decoder")
    data = dict(probe=hashlib.sha256(payload).hexdigest(), missing=missing, sent=False)
    print(json.dumps(data))
    return 0


def main():
    os.umask(0o077)
    signal.signal(signal.SIGALRM, timed_out)
    signal.alarm(15)
    if sys.argv[1:] == ["--probe"]:
        return probe(sys.stdin.buffer)
    if sys.argv[1:]:
        return 2
    result = receive(sys.stdin.buffer, alarm=True)
    if result["event_id"]:
        try:
            dispatch.log("delivery.jsonl", action="voice_result", event_id=result["event_id"],
                         reason=result["result"], retry_allowed=result["retry_allowed"])
        except OSError:
            pass
    print(json.dumps(result), flush=True)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
