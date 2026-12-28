"""Offline Muse voice command tests. The TTS, ffprobe, SSH and VM are local fixtures."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
AUDIO = b"ID3" + bytes(range(256)) * 10
SAY = """import os, sys, time
from pathlib import Path
with (Path.home() / "syntheses").open("a") as f:
    print(sys.argv[1], file=f)
if "HOLD_TTS" in os.environ:
    limit = time.monotonic() + 5
    while not (Path.home() / "continue").exists():
        if time.monotonic() > limit:
            raise SystemExit(1)
        time.sleep(.02)
print("private-output")
print("private-error",file=sys.stderr)
if "FAIL" in os.environ:
    raise SystemExit(1)
out = Path(sys.argv[2])
out.write_bytes(os.environ.get("HEADER", "ID3").encode() + bytes(range(256))*int(os.environ.get("BLOCKS","10")))
"""
PROBE = """#!/usr/bin/env python3
import json, os, sys
assert '-f' in sys.argv and 'mp3' in sys.argv
print(json.dumps(dict(streams=[dict(codec_name=os.environ.get('CODEC','mp3'))],
                      format=dict(duration=os.environ.get('DURATION','1.5')))))
"""
SSH = """#!/usr/bin/env python3
import sys, os, json
from pathlib import Path
if sys.argv[-1].endswith("service/voice_rpc.py --probe"):
    import hashlib
    print(json.dumps(dict(probe=hashlib.sha256(sys.stdin.buffer.read()).hexdigest(), missing=[], sent=False)))
    sys.exit(0)
assert sys.argv[-1].endswith("exec python3 -B service/voice_rpc.py")
assert "private-" not in str(sys.argv)
if sys.argv[0].endswith('/ssh'):
    assert 'BatchMode=yes' in sys.argv and sys.argv[-2]=='wuyu-vm'
else:
    assert len(sys.argv)==2
folder = Path.home()
packet = sys.stdin.buffer.read()
(folder / "packet").write_bytes(packet)
with (folder / "calls").open("a") as f:
    print("transfer",file=f)
header = json.loads(packet.split(b"\\n",1)[0])
result = os.environ.get("RESULT", "confirmed")
if result=="busy":
    result="desktop_busy_before_action"
if result=="invalid":
    print("private-stdout")
    sys.exit(0)
if result=="disconnect":
    sys.exit(255)
if result=="noise":
    print("private-noise")
    result="confirmed"
ok = result == "confirmed" and "CONTRADICTION" not in os.environ
print(json.dumps(dict(ok=ok,completed=ok,result=result,event_id=os.environ.get("EVENT",header["fp"]),
                      retry_allowed=result in ("desktop_busy_before_action", "unconfirmed"))))
sys.exit(0 if ok else 1)
"""


@unittest.skipUnless(sys.platform.startswith("linux"), "Muse host uses Linux file locks")
class HostVoiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.scripts = self.home / "hooks/scripts"
        self.scripts.mkdir(parents=True)
        for name in ("voice.py", "reply.py"):
            shutil.copyfile(EXAMPLES / name, self.scripts / name)
        self.wrapper = self.home / "workspace/wuyu-service/vm_ssh.sh"
        self.script = self.home / "workspace/fish-tts/say.py"
        for p, text in [(self.wrapper, SSH), (self.home / "bin/ssh", SSH),
                        (self.home / "bin/ffprobe", PROBE), (self.script, SAY)]:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
            p.chmod(0o700)
        self.fp = "a" * 32
        self.req = dict(chat="private-chat ' $(false)", text="private-text [warm] 你好",
                        fp=self.fp, expires_at=time.time() + 100)
        self.folder = self.home / ".wuyu/voice" / self.fp
        self.calls = self.home / "calls"
        self.syntheses = self.home / "syntheses"

    def invoke(self, data=None, *, success=False, args=("--send",), inject=None, **env):
        cmd = [sys.executable, "-B"] + (["-c", inject] if inject else ["voice.py"])
        proc = subprocess.run(cmd + list(args), cwd=self.scripts, text=True,
                              input=json.dumps(self.req if data is None else data),
                              env=dict(HOME=str(self.home), LD_LIBRARY_PATH=os.environ.get("LD_LIBRARY_PATH", ""),
                                       PATH=str(self.home / "bin") + ":"
                                       + str(Path(sys.executable).parent), **env),
                              capture_output=True, timeout=8)
        self.assertEqual(proc.returncode, 0 if success else 1, proc.stdout + proc.stderr)
        self.assertNotIn("private-", proc.stdout + proc.stderr)
        self.assertFalse(proc.stderr)
        return json.loads(proc.stdout)

    def test_request_validation_dry_run_and_deadline_before_synthesis(self):
        self.assertEqual(self.invoke(args=(), success=True), dict(valid=True, sent=False))
        for change in (dict(fp="bad"), dict(chat=""), dict(text=""), dict(text="a"*301),
                       dict(expires_at=float("nan")), dict(expires_at=True), dict(unknown="no"),
                       dict(expires_at=10**1024), dict(expires_at=time.time()+86400)):
            self.assertEqual(self.invoke(dict(self.req, **change))["result"], "invalid_request")
        response = self.invoke(dict(self.req, expires_at=time.time()+5))
        self.assertEqual(response["result"], "insufficient_time")
        self.assertEqual(response["event_id"], self.fp)
        self.assertFalse(self.syntheses.exists())
        self.assertFalse(self.calls.exists())

    def test_binary_packet_receipt_and_private_timings(self):
        result = self.invoke(success=True)
        self.assertTrue(result["ok"] and result["completed"])
        self.assertEqual(result["event_id"], self.fp)
        self.assertFalse(result["retry_allowed"])
        header, raw = (self.home / "packet").read_bytes().split(b"\n", 1)
        self.assertEqual(raw, AUDIO)
        self.assertEqual(json.loads(header), dict(chat=self.req["chat"], fp=self.fp,
                                                  expires_at=self.req["expires_at"],
                                                  sha256=hashlib.sha256(AUDIO).hexdigest(), size=len(AUDIO)))
        self.assertEqual(self.syntheses.read_text().strip(), self.req["text"])
        log = (self.home / ".wuyu/host_timing.jsonl").read_text()
        self.assertNotIn("private-", log)
        self.assertEqual([json.loads(line)["stage"] for line in log.splitlines()],
                         ["voice_start", "tts_start", "tts_finished", "tts_ready",
                          "send_start", "ssh_return", "voice_end"])
        self.assertFalse((self.folder / "clip.mp3").exists())
        self.assertEqual(self.invoke()["result"], "already_confirmed")
        self.assertEqual(self.calls.read_text().splitlines(), ["transfer"])

    def test_submit_releases_worker_but_keeps_fp_locked_until_receipt(self):
        try:
            result = self.invoke(args=("--submit",), success=True, HOLD_TTS="1")
            self.assertEqual(result, dict(accepted=True, completed=False, result="submitted",
                                          retry_allowed=False, event_id=self.fp))
            self.assertEqual(self.invoke(args=("--submit",))["result"], "in_progress")
            self.assertFalse(self.calls.exists())
        finally:
            (self.home / "continue").touch()
        log = self.home / ".wuyu/host_timing.jsonl"
        limit = time.monotonic() + 5
        while time.monotonic() < limit:
            stages = [json.loads(line) for line in log.read_text().splitlines()]
            if any(r["stage"] == "voice_end" and r["status"] == "confirmed" for r in stages):
                break
            time.sleep(.02)
        else:
            self.fail("Background voice did not finish")
        self.assertIn("voice_submitted", [r["stage"] for r in stages])
        self.assertEqual(json.loads((self.folder / "receipt.json").read_bytes())["result"], "confirmed")
        self.assertEqual(self.invoke(args=("--submit",))["result"], "already_confirmed")
        self.assertEqual(self.calls.read_text().splitlines(), ["transfer"])
        self.assertEqual(self.syntheses.read_text().splitlines(), [self.req["text"]])

    def test_background_failure_has_terminal_evidence_and_no_implicit_retry(self):
        self.invoke(args=("--submit",), success=True, FAIL="1")
        log = self.home/".wuyu/host_timing.jsonl"
        end = time.monotonic()+5
        while time.monotonic() < end:
            stages = [json.loads(line) for line in log.read_text().splitlines()]
            if any(r["stage"]=="voice_end" and r["status"]=="tts_failed" for r in stages):
                break
            time.sleep(.02)
        else:
            self.fail("no terminal voice status")
        self.assertEqual(json.loads((self.folder/"receipt.json").read_bytes())["result"], "tts_failed")
        self.assertEqual(self.invoke(args=("--submit",))["result"], "retry_blocked")
        self.assertFalse(self.calls.exists())

    def test_busy_slots_stop_the_waiter_not_active_syntheses(self):
        code = """
import time, voice, sys
with voice.synthesis_slot(voice.cache_root(), time.monotonic()+30):
    with voice.synthesis_slot(voice.cache_root(), time.monotonic()+30):
        real = voice.synthesis_slot
        voice.synthesis_slot = lambda root, deadline: real(root, time.monotonic()+voice.SEND_RESERVE+.05)
        sys.exit(voice.main(sys.argv[1:]))
"""
        outcome = self.invoke(inject=code)
        self.assertEqual(outcome["result"], "expired_in_voice_queue")
        self.assertFalse(self.calls.exists() or self.syntheses.exists())

    def test_revised_voice_never_starts_fish(self):
        event = dict(trigger=dict(fp="b"*32), supersedes=self.fp)
        subprocess.run([sys.executable, "-B", str(self.scripts/"reply.py"), "--record-wake"],
                       env=dict(os.environ,HOME=str(self.home)),input=json.dumps([event]),text=True,check=True)
        self.assertEqual(self.invoke()["result"], "superseded")
        self.assertFalse(self.calls.exists() or self.syntheses.exists())

    def test_receipt_outlives_short_audio_cache(self):
        request=dict(self.req,expires_at=time.time()+179)
        self.assertTrue(self.invoke(request,success=True)["completed"])
        older=time.time()-130
        os.utime(self.folder,(older,older))
        self.assertEqual(self.invoke(request)["result"],"already_confirmed")
        self.assertEqual(self.calls.read_text().splitlines(),["transfer"])

    def test_slow_synthesis_finishes_but_cannot_send_after_expiry(self):
        # Move only the helper's clock, leaving real subprocess timeouts intact.
        code = """
import os, sys, time, types, voice
elapsed = 0
voice.time = types.SimpleNamespace(time=lambda: time.time()+elapsed,
                                  monotonic=lambda: time.monotonic()+elapsed)
orig = voice.subprocess.run
def run(cmd, **kwargs):
    global elapsed
    if cmd[0] == sys.executable and cmd[2].endswith('/say.py'):
        assert 'timeout' not in kwargs
        elapsed += int(os.environ['TTS_SECONDS'])
    return orig(cmd, **kwargs)
voice.subprocess.run = run
sys.exit(voice.main(sys.argv[1:]))
"""
        request = dict(self.req, expires_at=time.time()+179)
        self.assertEqual(self.invoke(request,inject=code, TTS_SECONDS="130", success=True)["result"], "confirmed")
        stale = dict(request, fp="b"*32)
        self.assertEqual(self.invoke(stale, inject=code, TTS_SECONDS="190")["result"],
                         "expired_after_synthesis")
        self.assertEqual(self.calls.read_text().splitlines(), ["transfer"])
        log = (self.home / ".wuyu/host_timing.jsonl").read_text()
        finished = [r for r in map(json.loads, log.splitlines()) if r["stage"] == "tts_finished"]
        self.assertEqual([r["fp"] for r in finished], [self.fp, stale["fp"]])
        self.assertGreaterEqual(finished[0]["elapsed"], 130)
        self.assertGreaterEqual(finished[1]["elapsed"], 190)

    def test_retry_needs_explicit_permission_and_same_request(self):
        self.wrapper.unlink()  # Force the SSH alias through the local fake ssh.
        r = self.invoke(RESULT="busy")
        self.assertTrue(r["retry_allowed"])
        cached = self.folder / "clip.mp3"
        self.assertEqual(cached.read_bytes(), AUDIO)
        self.assertEqual(cached.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        for field in ("chat", "text"):
            self.assertEqual(self.invoke(dict(self.req, **{field: "other"}))["result"], "request_changed")
        changed = dict(self.req, expires_at=self.req["expires_at"] + 1)
        self.assertEqual(self.invoke(changed)["result"], "request_changed")
        self.invoke(success=True, FAIL="1")
        self.assertFalse(cached.exists())
        self.assertEqual(len(self.syntheses.read_text().splitlines()), 1)
        self.assertEqual(len(self.calls.read_text().splitlines()), 2)

    def test_only_one_manual_retry_even_if_vm_stays_busy(self):
        self.assertTrue(self.invoke(RESULT="busy")["retry_allowed"])
        self.assertFalse(self.invoke(RESULT="busy")["retry_allowed"])
        self.assertFalse((self.folder / "clip.mp3").exists())
        self.assertEqual(self.invoke()["result"], "retry_blocked")
        self.assertEqual(len(self.syntheses.read_text().splitlines()), 1)
        self.assertEqual(len(self.calls.read_text().splitlines()), 2)

    def test_uncertain_and_stale_results_never_resend(self):
        for i, env in enumerate((dict(RESULT="invalid"), dict(RESULT="disconnect"), dict(RESULT="expired"),
                                 dict(EVENT="0"*32), dict(CONTRADICTION="1"), dict(RESULT="noise"),
                                 dict(RESULT="unconfirmed"))):
            data = dict(self.req, fp=f"{i+1:032x}")
            r = self.invoke(data, **env)
            self.assertFalse(r["ok"] or r["retry_allowed"])
            self.assertEqual(self.invoke(data)["result"], "retry_blocked")
        self.assertEqual(len(self.calls.read_text().splitlines()), 7)

    def test_malformed_oversize_long_or_late_audio_is_not_transmitted(self):
        options = [dict(BLOCKS="1"), dict(BLOCKS="16385"), dict(DURATION="nan"),
                   dict(DURATION="56"), dict(CODEC="opus"), dict(HEADER="bad")]
        for env in options:
            self.assertEqual(self.invoke(**env)["result"], "invalid_audio")
        self.assertEqual(self.invoke(dict(self.req, expires_at=time.time()+30),
                                     DURATION="32")["result"], "insufficient_time")
        self.assertFalse(self.calls.exists())

    def test_fish_failure_no_extra_synthesis_or_alternate_engine(self):
        self.assertEqual(self.invoke(FAIL="1")["result"], "tts_failed")
        self.assertEqual(len(self.syntheses.read_text().splitlines()), 1)
        self.script.rename(self.home / "alternate.py")
        self.assertEqual(self.invoke()["result"], "fish_not_configured")
        self.assertFalse(self.calls.exists())
        self.invoke(success=True, WUYU_FISH_SCRIPT=str(self.home / "alternate.py"))

    def test_preflight_checks_binary_ssh_without_tts_or_delivery(self):
        cmd = [sys.executable, "-B", str(self.scripts/"voice.py"), "--check"]
        env = dict(os.environ, HOME=str(self.home), PATH=str(self.home/"bin")+":"+os.environ["PATH"])
        r = json.loads(subprocess.check_output(cmd, env=env))
        self.assertTrue(r["ok"] and r["checks"]["ssh_stdin"])
        self.assertFalse(r["sent"] or self.calls.exists() or self.syntheses.exists())
        self.wrapper.write_text("#!/bin/sh\nexit 0\n")
        bad = subprocess.run(cmd, env=env, capture_output=True)
        self.assertFalse(json.loads(bad.stdout)["checks"]["ssh_stdin"])
        self.assertEqual(bad.returncode, 1)

    def test_lock_is_only_for_this_fp(self):
        import fcntl
        self.folder.mkdir(mode=0o700, parents=True)
        for p in self.folder.parents:
            if p == self.home:
                break
            p.chmod(0o700)
        fd = os.open(self.folder, os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.assertEqual(self.invoke()["result"], "in_progress")
        self.assertFalse(self.syntheses.exists())
        self.invoke(dict(self.req, fp="b"*32), success=True)

    def test_symlink_and_modified_cache_are_rejected(self):
        self.folder.parent.parent.mkdir(mode=0o700)
        self.folder.parent.symlink_to(self.home)
        self.assertEqual(self.invoke()["result"], "unsafe_cache")
        self.folder.parent.unlink()
        self.invoke(RESULT="busy")
        cached = self.folder / "clip.mp3"
        cached.write_bytes(b"x"*1024)
        self.assertEqual(self.invoke()["result"], "cache_changed")
        self.assertEqual(len(self.calls.read_text().splitlines()), 1)
        os.utime(self.folder, (0, 0))
        self.invoke(dict(self.req, fp="b"*32), success=True)
        self.assertFalse(cached.exists())

    def test_subprocess_deadlines_and_transport_timeout(self):
        code = """
import voice, sys
orig = voice.subprocess.run
def run(cmd, **kwargs):
    if cmd[0].endswith('vm_ssh.sh'):
        assert 95 < kwargs['timeout'] <= 112
        raise voice.subprocess.TimeoutExpired(cmd, kwargs['timeout'])
    if 'say.py' in cmd[2]:
        assert 'timeout' not in kwargs
    return orig(cmd, **kwargs)
voice.subprocess.run = run
sys.exit(voice.main(sys.argv[1:]))
"""
        self.assertEqual(self.invoke(inject=code)["result"], "unconfirmed")
        self.assertEqual(self.invoke()["result"], "retry_blocked")
        self.assertFalse(self.calls.exists())
