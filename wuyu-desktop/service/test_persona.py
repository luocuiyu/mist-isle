"""No real WeChat, model or SSH operations."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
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

    def private(self, question="你敏感吗"):
        now = time.time()
        st = {}
        for msg in ["old", question]:
            dispatch.observe(st, "me", "owner", dict(preview=msg, unread=0, tagged=False), now)
        e, = dispatch.ready({"me":st}, {"me":"owner"}, now+1, {"me"})
        e.update(context_source="fulltext", context_at=now,
                 chat_memory=dict(action="context", notes=["偏好简短回复"]))
        return dispatch.context_read.scope(e, ["1","2","3","4","5",question])

    def test_direct_requires_verified_profile_and_keeps_the_actual_message(self):
        self.file.write_text("微信设定摘要：自然短句\n设定正文", encoding="utf8")
        e = self.private()
        self.raw = persona.PREFIX + json.dumps([e])
        first, = self.wake()
        self.assertIn("prompt", first["wechat_persona"])
        self.assertNotIn("worker_path", first)
        normal, = self.wake()
        self.assertNotIn("worker_path", normal)
        version = first["wechat_persona"]["version"]
        with contextlib.redirect_stdout(io.StringIO()):
            persona.synchronize(version, self.file.read_text(), persona.status(version), version)
        reply, = self.wake()
        self.assertEqual(reply["worker_path"], "direct")
        for key in ("chat","sender","trigger","expires_at","context_msgs","chat_memory","thread_id"):
            self.assertEqual(reply[key], e[key])
        self.assertEqual(reply["wechat_persona"], dict(version=version, summary="自然短句"))
        self.assertEqual(reply["thread_msgs"], [{"sender":"me","text":"你敏感吗"}])
        self.assertIn("reply.py --send", reply["delivery"])
        record = json.loads((self.state/"delivery.jsonl").read_text().splitlines()[-1])
        self.assertEqual(record["event_id"], e["trigger"]["fp"])
        self.assertLess(record["bytes_after"], record["bytes_before"])
        self.assertNotIn("敏感", str(record))
        with patch.object(persona,"log",side_effect=OSError):
            self.assertEqual(self.wake(), [reply])
        self.raw = persona.PREFIX + json.dumps([e,e])
        self.assertTrue(all("worker_path" not in v for v in self.wake()))

    def test_compact_task_preserves_revision_memory_and_other_speakers(self):
        task = self.private("请查看文件")
        task.update(supersedes="a"*32, group_request={"chat":"group"}, context_source="preview")
        group = dict(task,role="group")
        short, untouched = json.loads(persona.payload([task,group],True))
        self.assertEqual(untouched, group)
        for key in ("supersedes","trigger","context_source","context_msgs","chat_memory",
                    "reply_input","group_request","expires_at"):
            self.assertEqual(short[key], task[key])
        self.assertNotIn("fp",short["thread_msgs"][0])
        self.assertNotIn("questions",short)
        self.assertEqual(json.loads(persona.payload([task],False)),[task])

    def test_burst_keeps_whole_thread_and_latest_version(self):
        e = self.private("补充一件事")
        e["thread_msgs"].insert(0,dict(text="第一件事",sender="me"))
        e["supersedes"]="d"*32
        short = persona.compact_event(e)
        self.assertEqual(short["worker_path"],"burst")
        self.assertEqual(short["trigger"],e["trigger"])
        self.assertEqual(short["supersedes"],"d"*32)
        self.assertEqual([r["text"] for r in short["thread_msgs"]],["第一件事","补充一件事"])
        for update in (dict(context_at=time.time()-8),dict(context_source="preview"),
                       dict(role="group"),dict(reply_mode="voice"),dict(sender="other")):
            self.assertNotIn("worker_path",persona.compact_event(dict(e,**update)))

    def test_full_payload_on_doubt(self):
        e = self.private("你现在忙吗")
        e["wechat_persona"] = dict(version="v", summary="自然")
        now = time.time()
        self.assertTrue(persona.direct_event(e, now))
        for updates in (dict(context_source="preview"), dict(role="group"), dict(unread=2),
                        dict(context_at=now-6), dict(reply_mode="voice"), dict(continuous=True),
                        dict(context_msgs=["别人发的"], context_count=1), dict(sender="other"),
                        dict(chat_memory={"action":"list"}), dict(reply_input={"action":"clarify"}),
                        dict(thread_msgs=e["thread_msgs"]*2), dict(supersedes="a"), dict(channel="B")):
            self.assertIsNone(persona.direct_event(dict(e, **updates), now), updates)
        for text in ("帮我改设置", "查看记忆", "用语音说晚安", "你好\n引用 x 的消息: [图片]", "别回复了啊"):
            self.assertFalse(persona.CHAT.fullmatch(text))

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
