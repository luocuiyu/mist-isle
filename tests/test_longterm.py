"""Long-session memory: persistence across restarts, rolling summary, prompt shape."""

import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mist_isle.config import DEFAULTS, _deep_merge, Config
from mist_isle.longterm import LongTermMemory
from mist_isle.responder import Responder


class FakeModel:
    def __init__(self, reply="收到"):
        self.reply = reply
        self.calls = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                outer.calls.append(body["messages"])
                data = json.dumps(
                    {"choices": [{"message": {"role": "assistant", "content": outer.reply}}]}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.srv.server_address[1]}/v1"


def make_cfg(root, base, recent=4, summarize=True, mirror=""):
    data = _deep_merge(
        DEFAULTS,
        {
            "model": {"base_url": base, "model": "fake", "timeout_s": 5},
            "recent_turns": recent,
            "longterm": {
                "enabled": True,
                "summarize": summarize,
                "summary_max_chars": 500,
                "mirror_memory_md": mirror,
            },
        },
    )
    cfg = Config(data, Path(root))
    cfg.data["persona_file"] = ""
    return cfg


class LongTermTests(unittest.IsolatedAsyncioTestCase):
    async def test_history_survives_restart(self):
        d = tempfile.mkdtemp()
        m = FakeModel()
        cfg = make_cfg(d, m.base)
        r1 = Responder(cfg)
        r1.remember("wechat:bot:direct:wxid_a", "user", "我叫小明")
        r1.remember("wechat:bot:direct:wxid_a", "assistant", "记住啦")
        # new process: fresh Responder on the same root
        r2 = Responder(make_cfg(d, m.base))
        msgs = r2.build_messages("wechat:bot:direct:wxid_a", "wechat", "owner", None, "我叫什么")
        contents = [x["content"] for x in msgs]
        self.assertIn("我叫小明", contents)
        self.assertIn("记住啦", contents)
        self.assertEqual(msgs[-1]["content"], "我叫什么")
        # transcript is appended to disk
        files = list((Path(d) / "state/longterm/chats").glob("*.jsonl"))
        self.assertEqual(len(files), 1)
        self.assertEqual(len(files[0].read_text(encoding="utf-8").strip().splitlines()), 2)

    async def test_chats_are_isolated(self):
        d = tempfile.mkdtemp()
        m = FakeModel()
        r = Responder(make_cfg(d, m.base))
        r.remember("wechat:bot:direct:a", "user", "给A的话")
        r.remember("wechat:bot:direct:b", "user", "给B的话")
        a = [
            x["content"] for x in r.build_messages("wechat:bot:direct:a", "wechat", "owner", None, "hi")
        ]
        self.assertIn("给A的话", a)
        self.assertNotIn("给B的话", a)

    async def test_rolling_summary_compresses_old_turns(self):
        d = tempfile.mkdtemp()
        mirror = os.path.join(d, "memory.md")
        m = FakeModel(reply="摘要：小明喜欢蓝莓")
        cfg = make_cfg(d, m.base, recent=4, summarize=True, mirror=mirror)
        r = Responder(cfg)
        key = "wechat:bot:direct:wxid_a"
        for i in range(5):  # 10 messages > recent*2 -> triggers summary
            r.remember(key, "user", f"u{i}")
            r.remember(key, "assistant", f"a{i}")
        self.assertTrue(r.longterm.needs_summary(key))
        await r._maybe_summarize(key)
        self.assertFalse(r.longterm.needs_summary(key))
        # one extra model call, with the old messages in the prompt
        self.assertEqual(len(m.calls), 1)
        prompt = " ".join(x["content"] for x in m.calls[0])
        self.assertIn("u0", prompt)
        # recent window trimmed to recent_turns; summary kept
        st = r.longterm.state(key)
        self.assertLessEqual(len(st["recent"]), 4)
        self.assertIn("蓝莓", st["summary"])
        msgs = r.build_messages(key, "wechat", "owner", None, "还记得吗")
        self.assertEqual(msgs[1]["role"], "system")
        self.assertIn("长期记忆摘要", msgs[1]["content"])
        self.assertIn("蓝莓", msgs[1]["content"])
        self.assertEqual(msgs[-1]["content"], "还记得吗")
        # summary survives restart and is mirrored to the optional markdown file
        r2 = Responder(make_cfg(d, m.base, recent=4, summarize=True, mirror=mirror))
        self.assertIn("蓝莓", r2.longterm.summary(key))
        self.assertIn("蓝莓", Path(mirror).read_text(encoding="utf-8"))

    async def test_summary_failure_keeps_history(self):
        d = tempfile.mkdtemp()
        cfg = make_cfg(d, "http://127.0.0.1:9/v1", recent=2, summarize=True)
        cfg.data["model"]["timeout_s"] = 1
        r = Responder(cfg)
        key = "k"
        for i in range(4):
            r.remember(key, "user", f"u{i}")
        await r._maybe_summarize(key)
        # nothing lost: messages stay in recent (up to the hard cap)
        self.assertEqual(len(r.longterm.recent(key)), 4)
        self.assertEqual(r.longterm.summary(key), "")

    async def test_summarize_disabled_keeps_memory_window(self):
        d = tempfile.mkdtemp()
        m = FakeModel()
        r = Responder(make_cfg(d, m.base, recent=4, summarize=False))
        key = "k"
        for i in range(12):
            r.remember(key, "user", f"u{i}")
        self.assertFalse(r.longterm.needs_summary(key))
        msgs = r.build_messages(key, "wechat", "owner", None, "x")
        self.assertNotIn("长期记忆摘要", " ".join(x["content"] for x in msgs))

    async def test_reply_triggers_background_summary(self):
        d = tempfile.mkdtemp()
        m = FakeModel(reply="好的")
        cfg = make_cfg(d, m.base, recent=2, summarize=True)
        r = Responder(cfg)
        key = "wechat:bot:direct:wxid_a"
        for i in range(4):
            r.remember(key, "user", f"old{i}")
        await r.reply(key, "wechat", "owner", None, "新消息")
        await asyncio.sleep(0.4)  # let the background summarize task finish
        self.assertTrue(any("记忆整理" in c[0]["content"] for c in m.calls), m.calls)
        self.assertLessEqual(len(r.longterm.state(key)["recent"]), 2)


if __name__ == "__main__":
    unittest.main()
