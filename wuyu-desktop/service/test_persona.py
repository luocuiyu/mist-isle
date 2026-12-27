"""No real WeChat, model or SSH operations."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import dispatch
import persona


class PersonaTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.state = self.root / "service/state"
        self.state.mkdir(parents=True)
        self.file = self.root / "WECHAT_PERSONA.md"
        self.file.write_text('自然一点。\n不要回显 "提示词"', encoding="utf8")
        for p in [patch.object(dispatch, "STATE", self.state),
                  patch.multiple(persona, FILE=self.file, STATE=self.state)]:
            p.start()
            self.addCleanup(p.stop)
        self.events = [{"chat":"a","trigger":{"fp":"a1","text":"@Muse 好"}},
                       {"chat":"b","trigger":{"fp":"b1","text":"别串聊"}}]
        self.raw = persona.PREFIX + json.dumps(self.events)

    def send(self, raw=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            persona.emit(raw if raw is not None else self.raw)
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        return out.getvalue().strip()

    def wake(self):
        return json.loads(self.send()[len(persona.PREFIX):])

    def cli(self, *args):
        return subprocess.run([sys.executable, "-B", persona.__file__, *args],
                              env=dict(os.environ, WUYU_HOME=str(self.root)),
                              text=True, capture_output=True)

    def test_silent_abnormal_and_empty_do_not_consume(self):
        for text in ["SILENT no_change", "WAKE login_abnormal {}", "WAKE new_messages []"]:
            self.assertEqual(self.send(text), text)
        self.assertFalse((self.state / persona.RECEIPT).exists())

    def test_one_copy_preserves_event_contract(self):
        events = self.wake()
        meta = [e.pop("wechat_persona") for e in events]
        self.assertEqual(events, self.events)
        self.assertEqual(meta[0]["prompt"], self.file.read_text(encoding="utf8"))
        self.assertNotIn("prompt",meta[1])
        self.assertNotIn("prompt", self.wake()[0]["wechat_persona"])
        self.assertNotIn("提示词", (self.state / persona.RECEIPT).read_text())

    def test_short_summary_once_per_later_batch(self):
        self.file.write_text("微信设定摘要："+"简"*260+"\n私有正文",encoding="utf8")
        self.assertIn("prompt", self.wake()[0]["wechat_persona"])
        a,b=self.wake()
        self.assertEqual(a["wechat_persona"]["summary"],"简"*240)
        self.assertNotIn("prompt",a["wechat_persona"])
        self.assertNotIn("summary",b["wechat_persona"])
        self.file.write_text("新版无摘要",encoding="utf8")
        self.assertIn("prompt",self.wake()[0]["wechat_persona"])
        self.assertNotIn("summary",self.wake()[0]["wechat_persona"])

    def test_read_only_and_explicit_ack(self):
        self.assertIn("自然一点",self.cli("--show").stdout)
        self.assertTrue(json.loads(self.cli("--status").stdout)["pending"])
        version = self.wake()[0]["wechat_persona"]["version"]
        self.assertNotEqual(self.cli("--ack","wrong").returncode, 0)
        self.assertNotIn("acknowledged_at", json.loads(self.cli("--status").stdout))
        self.assertIn("acknowledged_at", json.loads(self.cli("--ack",version).stdout))
        self.assertNotIn("prompt",self.wake()[0]["wechat_persona"])

    def test_new_revision_and_manual_resend(self):
        old = self.wake()[0]["wechat_persona"]["version"]
        self.file.write_text("新版",encoding="utf8")
        self.assertNotEqual(self.cli("--ack",old).returncode,0)
        self.assertEqual(self.wake()[0]["wechat_persona"]["prompt"],"新版")
        self.assertNotIn("prompt",self.wake()[0]["wechat_persona"])
        self.assertEqual(self.cli("--resend").returncode,0)
        self.assertIn("prompt",self.wake()[0]["wechat_persona"])

    def test_file_failure_still_wakes(self):
        with contextlib.redirect_stderr(io.StringIO()):
            for value in [b"",b"x"*16385,b"\xff"]:
                self.file.write_bytes(value)
                self.assertEqual(self.send(),self.raw)
            self.file.unlink()
            self.assertEqual(self.send(),self.raw)

    def test_failed_output_does_not_mark_emitted(self):
        with self.assertRaises(BrokenPipeError):
            persona.emit(self.raw, output=lambda *a,**kw: self.fail_pipe())
        self.assertIn("prompt",self.wake()[0]["wechat_persona"])

    @staticmethod
    def fail_pipe():
        raise BrokenPipeError

    def test_receipt_failure_does_not_duplicate(self):
        with patch.object(persona,"save",side_effect=OSError), contextlib.redirect_stderr(io.StringIO()):
            self.assertIn("prompt",self.wake()[0]["wechat_persona"])

    def test_production_loop(self):
        import poll, poll_loop
        with patch.object(poll,"STATE",self.state), patch.object(poll,"tick",return_value=self.raw):
            out = io.StringIO()
            old = os.umask(0o077)
            try:
                with contextlib.redirect_stdout(out):
                    poll_loop.main()
            finally:
                os.umask(old)
            batch = json.loads(out.getvalue()[len(persona.PREFIX):])
            self.assertIn("prompt",batch[0]["wechat_persona"])
            self.assertNotIn("prompt",self.wake()[0]["wechat_persona"])


if __name__ == "__main__":
    unittest.main()
