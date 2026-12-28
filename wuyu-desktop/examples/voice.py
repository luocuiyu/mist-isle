#!/usr/bin/env python3
"""Muse host: --send waits for a receipt, --submit hands off a single voice job."""
from contextlib import contextmanager, ExitStack
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time

from reply import superseded, timing, valid_fp

MAX_BYTES = 4 * 1024 * 1024
CACHE_TTL = 120
RECEIPT_TTL = 185  # A 180-second event must not become eligible after clip expiry.
SEND_RESERVE = 8
REMOTE = ('cd "$HOME/wuyu-desktop" && export DISPLAY=:0 '
          'XDG_RUNTIME_DIR="/run/user/$(id -u)" '
          'DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$(id -u)/bus" '
          '&& exec python3 -B service/voice_rpc.py')


class Failure(Exception):
    """A fixed code, never a child process error or the private request."""


def route():
    wrapper = Path.home() / "workspace/wuyu-service/vm_ssh.sh"
    if wrapper.is_file() and os.access(wrapper, os.X_OK):
        return [str(wrapper), REMOTE]
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "wuyu-vm", REMOTE]


def validate(req):
    if (not isinstance(req, dict) or set(req) != {"chat", "text", "fp", "expires_at"}
            or not valid_fp(req["fp"])
            or not all(isinstance(v, str) and v.strip() and "\x00" not in v
                       for v in (req["chat"], req["text"]))
            or len(req["text"]) > 300 or len(req["chat"]) > 256
            or type(req["expires_at"]) not in (float, int)
            or not 0 < req["expires_at"] <= time.time() + 185):
        raise Failure("invalid_request")
    if req["expires_at"] - time.time() <= SEND_RESERVE:
        raise Failure("insufficient_time")


def directory(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Failure("unsafe_cache")
    return path


@contextmanager
def locked(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Failure("in_progress") from None
        if not os.path.samestat(os.fstat(fd), path.lstat()):
            raise Failure("cache_changed")
        yield
    finally:
        os.close(fd)


def cache_root():
    root = directory(directory(Path.home() / ".wuyu") / "voice")
    # Never remove an active event. Only sweep directories owned by this tool.
    for path in root.iterdir():
        try:
            if valid_fp(path.name) and time.time() - path.lstat().st_mtime > RECEIPT_TTL:
                with locked(path):
                    if time.time() - path.lstat().st_mtime > RECEIPT_TTL:
                        shutil.rmtree(path)
        except (Failure, OSError):
            continue
    return root


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def duration(path, deadline):
    left = deadline - time.monotonic() - SEND_RESERVE
    if left <= 0:
        raise Failure("insufficient_time")
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-f", "mp3", "-select_streams", "a:0", "-show_entries",
             "stream=codec_name:format=duration", "-of", "json", str(path)],
            check=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=min(3, left))
        data = json.loads(out.stdout)
        seconds = float(data["format"]["duration"])
        if data["streams"][0]["codec_name"] == "mp3" and 0 < seconds <= 55:
            return seconds
    except (OSError, subprocess.SubprocessError, KeyError, IndexError, TypeError, ValueError):
        pass
    raise Failure("invalid_audio")


@contextmanager
def synthesis_slot(root, deadline):
    """Bound concurrent Fish processes across batches, never kill one already running."""
    with ExitStack() as stack:
        while time.monotonic() + SEND_RESERVE < deadline:
            for index in range(2):
                try:
                    stack.enter_context(locked(directory(root / f".slot-{index}")))
                except Failure as exc:
                    if str(exc) != "in_progress":
                        raise
                    continue
                yield
                return
            time.sleep(.1)
        raise Failure("expired_in_voice_queue")


def synthesize(req, path):
    script = Path(os.environ.get("WUYU_FISH_SCRIPT", "~/workspace/fish-tts/say.py")).expanduser()
    if not script.is_absolute() or not script.is_file():
        raise Failure("fish_not_configured")
    timing(req["fp"], "tts_start")
    # Do not abort Fish based on elapsed time. Only the right to *send* expires.
    # say.py owns provider-side retries. Never start another synthesis implicitly.
    start = time.monotonic()
    try:
        subprocess.run([sys.executable, "-B", str(script), req["text"], str(path)],
                       check=True, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError):
        raise Failure("tts_failed") from None
    timing(req["fp"], "tts_finished", elapsed=round(time.monotonic()-start, 3))


def audio(req, folder, previous, deadline):
    if not shutil.which("ffprobe"):
        raise Failure("ffprobe_unavailable")
    start = time.monotonic()
    cached = folder / "clip.mp3"
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        reuse = bool(previous)
        if reuse and (not cached.is_file() or not 0 <= time.time() - cached.stat().st_mtime < CACHE_TTL):
            raise Failure("cache_unavailable")
        path = cached if reuse else Path(tmp) / "output.mp3"
        if not reuse:
            with synthesis_slot(folder.parent, deadline):
                if superseded(req["fp"]):
                    raise Failure("superseded")
                synthesize(req, path)
            if time.monotonic() >= deadline or req["expires_at"] <= time.time():
                raise Failure("expired_after_synthesis")
        if not path.exists():
            raise Failure("invalid_audio")
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or not 512 <= info.st_size <= MAX_BYTES:
            raise Failure("invalid_audio")
        content = path.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        if reuse and previous.get("sha256") != digest:
            raise Failure("cache_changed")
        if not (content.startswith(b"ID3") or content[0] == 255 and content[1] & 224 == 224):
            raise Failure("invalid_audio")
        seconds = duration(path, deadline)
    timing(req["fp"], "tts_cache_hit" if reuse else "tts_ready", duration=round(seconds, 3),
           elapsed=round(time.monotonic() - start, 3))
    return content, digest, seconds


def transfer(req, packet, timeout):
    """Dispatch once. Anything except an exact VM acknowledgement is uncertain."""
    fp = req["fp"]
    start = time.monotonic()
    timing(fp, "send_start", kind="voice")
    code, status = None, "error"
    try:
        proc = subprocess.run(route(), input=packet, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=timeout)
        code, status = proc.returncode, "returned"
        if len(proc.stdout) > 8192 or len(proc.stdout.splitlines()) != 1:
            return "unconfirmed", False
        result = json.loads(proc.stdout)
        if (isinstance(result, dict) and result.get("event_id") == fp
                and type(result.get("retry_allowed")) is bool):
            if (code == 0 and result.get("ok") is True and result.get("completed") is True
                    and not result["retry_allowed"]):
                return "confirmed", False
            reason = result.get("result")
            if (code == 1 and result.get("ok") is False and result.get("completed") is False
                    and reason != "confirmed"
                    and isinstance(reason, str) and re.fullmatch("[a-z_]{1,64}", reason)):
                return reason, result["retry_allowed"] and reason == "desktop_busy_before_action"
    except subprocess.TimeoutExpired:
        status = "timeout"
    except (OSError, ValueError):
        pass
    finally:
        timing(fp, "ssh_return", kind="voice", elapsed=round(time.monotonic() - start, 3),
               status=status, returncode=code)
    return "unconfirmed", False


def detach(fp):
    """Linux CLI only. Fork after taking this event's lock and checking its receipt.

    No chat text or credentials in argv, no inherited tool pipes keeping the
    Worker waiting. The child retains the flock until its final receipt.
    """
    if os.fork():
        timing(fp, "voice_submitted")
        return True
    os.setsid()
    with open(os.devnull, "r+b", buffering=0) as null:
        for fd in (0, 1, 2):
            os.dup2(null.fileno(), fd)
    return False


def send(req, *, submit=False):
    fp = req["fp"]
    if superseded(fp):
        raise Failure("superseded")
    deadline = time.monotonic() + min(180, req["expires_at"] - time.time())
    folder = directory(cache_root() / fp)
    key = hashlib.sha256(json.dumps([req["chat"], fp, req["text"], req["expires_at"]]).encode()).hexdigest()
    with locked(folder):
        receipt = folder / "receipt.json"
        cached = folder / "clip.mp3"
        previous = {}
        if receipt.exists():
            previous = json.loads(receipt.read_bytes())
            if not isinstance(previous, dict) or previous.get("key") != key:
                raise Failure("request_changed")
            if previous.get("result") == "confirmed":
                raise Failure("already_confirmed")
            if previous.get("retry_allowed") is not True:
                raise Failure("retry_blocked")
        if submit and detach(fp):
            return "submitted", False
        if submit:
            save(receipt, json.dumps(dict(key=key, result="submitted", retry_allowed=False)).encode())
        try:
            content, digest, seconds = audio(req, folder, previous, deadline)
            if superseded(fp):
                raise Failure("superseded")
            header = dict(chat=req["chat"], fp=fp, expires_at=req["expires_at"],
                          size=len(content), sha256=digest)
            packet = json.dumps(header).encode() + b"\n" + content
            left = min(deadline - time.monotonic(), req["expires_at"] - time.time())
            if left < seconds + SEND_RESERVE:
                raise Failure("insufficient_time")
        except (Failure, OSError, ValueError) as exc:
            if submit:
                # No process is waiting for the exit code of a detached job.
                reason = str(exc) if isinstance(exc, Failure) else "host_error"
                save(receipt, json.dumps(dict(key=key, result=reason, retry_allowed=False)).encode())
            raise
        # Record uncertainty before invoking SSH so a killed worker cannot resend.
        state = dict(key=key, sha256=digest, result="unconfirmed", retry_allowed=False)
        save(receipt, json.dumps(state).encode())
        cached.unlink(missing_ok=True)
        # Allow the VM to unwind a recording and return its receipt after the deadline.
        # This grace does not change expires_at on the wire or in the VM state.
        result, retry = transfer(req, packet, left + 12)
        # Only the first explicitly safe rejection may offer a manual cached retry.
        retry = retry and not previous
        if retry:
            save(cached, content)
        state.update(result=result, retry_allowed=retry)
        save(receipt, json.dumps(state).encode())
        return result, retry


def check():
    """A no-send readiness check even when the host has no pending events."""
    script = Path(os.environ.get("WUYU_FISH_SCRIPT", "~/workspace/fish-tts/say.py")).expanduser()
    checks = dict(fish_script=script.is_absolute() and script.is_file(),
                  ffprobe=bool(shutil.which("ffprobe")), ssh_stdin=False, vm_dependencies=False)
    challenge = bytes(range(256)) + os.urandom(32)
    cmd = route()
    cmd[-1] += " --probe"
    try:
        proc = subprocess.run(cmd, input=challenge, capture_output=True, timeout=18, check=True)
        info = json.loads(proc.stdout)
        if isinstance(info, dict) and info.get("sent") is False:
            checks["ssh_stdin"] = info.get("probe") == hashlib.sha256(challenge).hexdigest()
            checks["vm_dependencies"] = info.get("missing") == []
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    print(json.dumps(dict(ok=all(checks.values()), checks=checks, sent=False)))
    return 0 if all(checks.values()) else 1


def main(args):
    os.umask(0o077)
    if args == ["--check"]:
        return check()
    fp, retry = None, False
    start = time.monotonic()
    try:
        if args not in ([], ["--send"], ["--submit"]):
            raise Failure("invalid_arguments")
        raw = sys.stdin.read(32769)
        if len(raw) > 32768:
            raise Failure("invalid_request")
        req = json.loads(raw)
        if isinstance(req, dict) and valid_fp(req.get("fp")):
            fp = req["fp"]
        validate(req)
        if not args:
            print(json.dumps(dict(valid=True, sent=False)))
            return 0
        timing(fp, "voice_start", remaining=round(req["expires_at"] - time.time(), 3))
        result, retry = send(req, submit=args == ["--submit"])
        if result == "submitted":
            print(json.dumps(dict(accepted=True, completed=False, event_id=fp,
                                  result="submitted", retry_allowed=False)))
            return 0
    except Failure as exc:
        result = str(exc)
    except (OSError, ValueError, RuntimeError, OverflowError):
        result = "host_error"
    ok = result == "confirmed"
    timing(fp, "voice_end", elapsed=round(time.monotonic() - start, 3), status=result)
    print(json.dumps(dict(ok=ok, completed=ok, result=result, event_id=fp, retry_allowed=retry)))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
