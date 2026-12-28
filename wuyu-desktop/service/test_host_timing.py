"""Host timing, without a real runtime, SSH session or desktop."""
import importlib.util
import io
import json
import os
import shlex
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
spec = importlib.util.spec_from_file_location("host_reply", EXAMPLES / "reply.py")
reply = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reply)


class HostTimingTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.log = self.home / ".wuyu/host_timing.jsonl"
        self.fp = "a" * 32
        self.request = dict(fp=self.fp, chat="private-chat", reply="private-text")
        self.events = [dict(chat=self.request["chat"], trigger=dict(fp=fp, text="private-text"))
                       for fp in [self.fp, "b"*32]]
        self.scripts = self.home / "hooks/scripts"
        self.scripts.mkdir(parents=True)
        (self.scripts / "muse_persona.py").write_text('print("none")\n')
        self.recorder = self.scripts / "reply.py"
        shutil.copyfile(EXAMPLES / "reply.py", self.recorder)
        runtime = self.home / "runtime"
        runtime.write_text('wake() { printf "%s\\n" "$2"; }\nsilent() { echo SILENT; }\n')
        shim = self.home / "workspace/wuyu-service/vm_ssh.sh"
        shim.parent.mkdir(parents=True)
        shim.write_text('#!/bin/sh\necho call >> "$HOME/calls"\nprintf "%s\\n" "$RESULT"\n')
        shim.chmod(0o700)
        env = patch.dict(os.environ, HOME=str(self.home), HATCH_HOOK_RUNTIME=str(runtime),
                         PATH=str(Path(sys.executable).parent) + ":" + os.environ["PATH"])
        env.start()
        self.addCleanup(env.stop)

    def hook(self, result=None):
        if result is None:
            result = "WAKE new_messages " + json.dumps(self.events)
        return subprocess.check_output(["bash", str(EXAMPLES / "wuyu-desktop-watch.sh")],
                                       env=dict(os.environ, RESULT=result), text=True,
                                       timeout=6).strip()

    def invoke(self, args, payload):
        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                patch.object(sys, "stdout", io.StringIO()):
            return reply.main(args)

    def records(self):
        raw = self.log.read_text()
        self.assertNotIn("private-", raw)
        return [json.loads(line) for line in raw.splitlines()]

    def test_real_hook_batch_and_one_send_with_mocked_ssh(self):
        self.assertEqual(json.loads(self.hook()), dict(events=self.events))
        self.assertEqual((self.home / "calls").read_text().splitlines(), ["call"])
        with patch.object(reply.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.assertEqual(self.invoke(["--started"], dict(fp=self.fp)), 0)
            run.assert_not_called()
            self.assertEqual(self.invoke(["--send"], self.request), 0)
            run.assert_called_once()
        rows = self.records()
        self.assertEqual([r["stage"] for r in rows],
                         ["wake", "wake", "worker_started", "send_start", "ssh_return"])
        self.assertEqual([r["fp"] for r in rows], [self.fp, "b"*32, self.fp, self.fp, self.fp])
        self.assertTrue(all(isinstance(r["ts"], float) for r in rows))
        self.assertEqual(rows[-1]["returncode"], 0)
        self.assertGreaterEqual(rows[-1]["elapsed"], 0)
        self.assertEqual(self.log.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.log.parent.stat().st_mode & 0o777, 0o700)

    def test_relay_is_one_ssh_and_cannot_change_a_recipient_or_reuse_old_authorization(self):
        request=dict(fp=self.fp,expires_at=time.time()+170)
        with patch.object(reply.subprocess,"run") as run:
            run.return_value.returncode=0
            self.assertEqual(self.invoke(["--relay"],request),0)
            self.assertEqual(shlex.split(run.call_args.args[0][-1])[-2:],["service/relay.py",self.fp])
            self.assertEqual(self.invoke(["--relay"],dict(request,chat="other")),2)
            self.assertEqual(self.invoke(["--relay"],dict(request,expires_at=0)),1)
            reply.timing(self.fp,"superseded")
            self.assertEqual(self.invoke(["--relay"],request),1)
            run.assert_called_once()

    def test_reply_uses_same_ssh_route_as_hook_with_quoted_body(self):
        wrapper=self.home/"workspace/wuyu-service/vm_ssh.sh"
        request=dict(self.request,reply="a' $(false)\n中文",then=["继续"])
        route,remote=reply.command(request)
        self.assertNotIn("adapter/ui_lock.py", remote)
        self.assertEqual(route,str(wrapper))
        self.assertEqual(shlex.split(remote)[-5:],
                         [request["chat"],request["reply"],"--fp",self.fp,"--then=继续"])
        wrapper.chmod(0o600)
        self.assertEqual(reply.command(request)[-2:],["wuyu-vm",remote])

    def test_parallel_batch_voice_cannot_starve_text_and_report_wrong_fp(self):
        text_ready = threading.Event()
        def send(cmd, **kwargs):
            item = json.loads(kwargs["input"])
            if "text" in item:
                if not text_ready.wait(2):
                    raise TimeoutError()
                self.assertTrue(cmd[2].endswith("/voice.py"))
                self.assertEqual(cmd[-1], "--send")
                self.assertNotIn("timeout", kwargs)
            else:
                self.assertTrue(cmd[2].endswith("/reply.py"))
                self.assertGreater(kwargs["timeout"], 0)
                text_ready.set()
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(dict(
                event_id=item["fp"] if "text" not in item else "d"*32, ok=True, completed=True)))
        items = [dict(fp="b"*32, chat="other", text="ok", expires_at=time.time()+60), self.request]
        with patch.object(reply.subprocess, "run", side_effect=send) as run:
            rows = reply.batch(items)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(rows[0]["result"], "unconfirmed")
            self.assertTrue(rows[1]["completed"])
            with self.assertRaises(ValueError):
                reply.batch([self.request, self.request])
            self.assertEqual(run.call_count, 2)

    def test_batch_submit_only_detaches_voice_and_never_claims_delivery(self):
        voice = dict(fp="b"*32, chat="other", text="ok", expires_at=time.time()+60)

        def send(cmd, **kwargs):
            item = json.loads(kwargs["input"])
            if "text" in item:
                self.assertEqual(cmd[-1], "--submit")
                self.assertNotIn("timeout", kwargs)
                result = dict(event_id=item["fp"], accepted=True, completed=False, result="submitted")
            else:
                self.assertEqual(cmd[-1], "--send")
                self.assertGreater(kwargs["timeout"], 0)
                result = dict(event_id=item["fp"], ok=True, completed=True)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(result))

        with patch.object(reply.subprocess, "run", side_effect=send) as run, \
                patch.object(sys, "stdin", io.StringIO(json.dumps([voice, self.request]))), \
                patch.object(sys, "stdout", io.StringIO()) as out:
            self.assertEqual(reply.main(["--batch-submit"]), 0)
            self.assertEqual(run.call_count, 2)
        submitted, confirmed = json.loads(out.getvalue())
        self.assertEqual(submitted, dict(event_id=voice["fp"], accepted=True,
                                         completed=False, result="submitted"))
        self.assertEqual(confirmed, dict(event_id=self.fp, ok=True, completed=True, result="confirmed"))

    def test_late_text_never_starts_ssh(self):
        with patch.object(reply.subprocess, "run") as run:
            self.assertEqual(self.invoke(["--send"], dict(self.request, expires_at=time.time()-1)), 1)
            run.assert_not_called()

    def test_revision_skips_only_the_exact_old_worker_before_ssh(self):
        newer = dict(self.events[1], supersedes=self.fp)
        self.assertEqual(self.invoke(["--record-wake"], [newer]),0)
        with patch.object(reply.subprocess,"run") as run:
            run.return_value.returncode=0
            self.assertEqual(self.invoke(["--send"],self.request),1)
            run.assert_not_called()
            self.assertEqual(self.invoke(["--send"],dict(self.request,fp="b"*32,expires_at=time.time()+179)),0)
            run.assert_called_once()
        self.assertEqual(self.records()[2]["status"],"superseded")

    def test_proactive_has_its_own_receipt_and_original_auth(self):
        item = dict(self.request,proactive=True,expires_at=time.time()+175)
        self.assertIn("--owner-auth-fp",reply.command(item)[-1])
        receipt = dict(proactive=True, auth_fp=self.fp, event_id="f"*32, ok=True, completed=True)
        with patch.object(reply.subprocess,"run") as run:
            run.return_value = subprocess.CompletedProcess([],0,stdout=json.dumps(receipt))
            self.assertEqual(reply.batch([item])[0]["event_id"],"f"*32)
            run.return_value = subprocess.CompletedProcess([],0,stdout=json.dumps(dict(receipt,auth_fp="e"*32)))
            self.assertFalse(reply.batch([item])[0]["completed"])

    def test_job_checkpoint_metadata_and_trace(self):
        mark=dict(fp=self.fp,job_id="c"*32,stage="parse",done=4,total=20)
        with patch.object(reply.subprocess,"run") as run:
            run.return_value=subprocess.CompletedProcess([],0,stdout=json.dumps(dict(
                event_id=self.fp,job_id=mark["job_id"],ok=True)))
            self.assertEqual(self.invoke(["--job"],mark),0)
            self.assertEqual(json.loads(run.call_args.kwargs["input"]),mark)
            self.assertIn("service/file_jobs.py",run.call_args.args[0][-1])
            self.assertEqual(self.invoke(["--job"],dict(mark,raw_text="secret")),2)
            self.assertEqual(self.invoke(["--job"],dict(mark,done=99)),2)
            run.assert_called_once()
        reply.timing("b"*32,"unrelated")
        with patch.object(sys,"stdout",io.StringIO()) as out:
            self.assertEqual(reply.main(["--trace",self.fp]),0)
        rows=json.loads(out.getvalue())["events"]
        self.assertEqual([r["stage"] for r in rows],["job_parse","job_return"])
        self.assertEqual(rows[0]["done"],4)
        self.assertTrue(rows[1]["accepted"])

    def test_long_expiry_only_when_bound_to_a_task(self):
        item=dict(self.request,expires_at=time.time()+1500)
        with patch.object(reply.subprocess,"run") as run:
            run.return_value.returncode=0
            self.assertEqual(self.invoke(["--send"],item),1)
            self.assertEqual(self.invoke(["--send"],dict(item,job_id="b"*32)),0)
            run.assert_called_once()
            self.assertIn("--job-id",run.call_args.args[0][-1])

    def test_idle_dry_run_and_invalid_marks_never_record(self):
        self.assertEqual(self.hook("SILENT no_change"), "SILENT")
        with patch.object(reply.subprocess, "run") as run:
            self.assertEqual(self.invoke([], self.request), 0)
            self.assertEqual(self.invoke(["--started"], self.request), 2)
            self.assertEqual(self.invoke(["--started"], {"fp":"private-invalid"}), 2)
            self.assertEqual(self.invoke(["--record-wake"], [None, {}, {"trigger":{}}]), 0)
            run.assert_not_called()
        self.assertFalse(self.log.exists())

    def test_missing_or_failing_recorder_preserves_wake(self):
        self.recorder.unlink()
        self.assertEqual(json.loads(self.hook()), dict(events=self.events))
        self.recorder.write_text('print("noise")\nraise SystemExit(2)\n')
        self.assertEqual(json.loads(self.hook()), dict(events=self.events))
        self.assertFalse(self.log.exists())

    def test_unsafe_destination_is_skipped(self):
        self.log.parent.mkdir(mode=0o700)
        target = self.home / "existing"
        target.write_text("untouched")
        self.log.symlink_to(target)
        self.assertEqual(json.loads(self.hook()), dict(events=self.events))
        self.assertEqual(target.read_text(), "untouched")

    def test_ssh_timeout_is_recorded_once_without_private_command(self):
        error = subprocess.TimeoutExpired(["ssh", "private-command"], 75)
        with patch.object(reply.subprocess, "run", side_effect=error) as run:
            self.assertEqual(self.invoke(["--send"], self.request), 1)
            run.assert_called_once()
        start, end = self.records()
        self.assertEqual(start["stage"], "send_start")
        self.assertEqual((end["stage"], end["status"], end["returncode"]),
                         ("ssh_return", "timeout", None))
