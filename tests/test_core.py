import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mist_isle.burst import BurstInbox
from mist_isle.models import Inbound
from mist_isle.responder import Responder, split_bubbles
from mist_isle.store import Outbox
from mist_isle.adapters.wechat import WeChatAdapter


def msg(i, text):
    return Inbound(
        channel="wechat",
        account_id="bot",
        conversation_type="direct",
        chat_id="wxid_a",
        sender_id="wxid_a",
        text=text,
        msg_id=str(i),
    )


class BurstTests(unittest.IsolatedAsyncioTestCase):
    async def test_coalesces_rapid_messages(self):
        batches = []

        async def on_batch(key, items):
            batches.append((key, [m.text for m in items]))

        inbox = BurstInbox(on_batch, quiet_ms=80, max_wait_ms=300)
        inbox.push("k", msg(1, "a"))
        await asyncio.sleep(0.02)
        inbox.push("k", msg(2, "b"))
        await asyncio.sleep(0.02)
        inbox.push("k", msg(3, "c"))
        await asyncio.sleep(0.25)
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0][1], ["a", "b", "c"])

    async def test_max_wait_caps_steady_stream(self):
        batches = []

        async def on_batch(key, items):
            batches.append([m.text for m in items])

        inbox = BurstInbox(on_batch, quiet_ms=500, max_wait_ms=150)
        t0 = time.monotonic()
        for i in range(6):
            inbox.push("k", msg(i, "x"))
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.3)
        self.assertEqual(len(batches), 1)
        self.assertEqual(len(batches[0]), 6)
        self.assertLess(time.monotonic() - t0, 0.5)

    async def test_separate_chats_do_not_mix(self):
        seen = {}

        async def on_batch(key, items):
            seen[key] = [m.text for m in items]

        inbox = BurstInbox(on_batch, quiet_ms=60, max_wait_ms=200)
        inbox.push("A", msg(1, "hi"))
        inbox.push("B", msg(2, "yo"))
        await asyncio.sleep(0.2)
        self.assertEqual(seen, {"A": ["hi"], "B": ["yo"]})


class SplitTests(unittest.TestCase):
    def test_single_short(self):
        self.assertEqual(split_bubbles("嗯，记住啦"), ["嗯，记住啦"])

    def test_blank_line_bubbles(self):
        self.assertEqual(split_bubbles("啊？\n\n你还挺会安排"), ["啊？", "你还挺会安排"])

    def test_long_stays_single(self):
        long = "很长" * 200
        self.assertEqual(split_bubbles(long), [long])

    def test_max_three(self):
        out = split_bubbles("1\n\n2\n\n3\n\n4")
        self.assertEqual(len(out), 3)


class OutboxTests(unittest.TestCase):
    def test_restart_marks_sending_uncertain(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "outbox.json")
        ob = Outbox(path)
        row = ob.create("wechat", "wxid_a", "A", "bot", ["hello", "world"])
        row["steps"][0]["status"] = "sending"
        ob.save()
        ob2 = Outbox(path)
        self.assertEqual(ob2.rows[0]["steps"][0]["status"], "uncertain")
        self.assertEqual(ob2.rows[0]["steps"][1]["status"], "pending")


class FakeBridges:
    """ui_bridge + weagent stand-ins that reproduce the receipt rule."""

    def __init__(self):
        self.sent = []
        self.log = []  # simulated getupdates messages
        self.echo_transform = None
        self.ui_token = "ui"
        self.api_token = "api"
        outer = self

        class UI(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                if self.headers.get("Authorization") != "Bearer " + outer.ui_token:
                    self.send_response(401)
                    self.end_headers()
                    return
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                name = body.get("name")
                mid = str(1000 + len(outer.sent))
                outer.sent.append((name, body.get("text")))
                shown = (
                    outer.echo_transform(body.get("text")) if outer.echo_transform else body.get("text")
                )
                outer.log.append(
                    {
                        "msgid": mid,
                        "roomid": "wxid_a",
                        "from": "bot",
                        "msgtype": "text",
                        "msgtime": int(time.time() * 1000),
                        "text": {"content": shown},
                    }
                )
                data = json.dumps({"ok": True}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        class API(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, obj):
                data = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                if self.headers.get("Authorization") != "Bearer " + outer.api_token:
                    self.send_response(401)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(length) if length else b"{}"
                if self.path.startswith("/ilink/bot/userinfo"):
                    return self._send({"account_id": "bot"})
                if self.path.startswith("/ilink/bot/getupdates"):
                    return self._send({"messages": outer.log, "cursor": str(int(time.time() * 1000))})
                return self._send({"ok": True})

        self.ui = ThreadingHTTPServer(("127.0.0.1", 0), UI)
        self.api = ThreadingHTTPServer(("127.0.0.1", 0), API)
        for s in (self.ui, self.api):
            threading.Thread(target=s.serve_forever, daemon=True).start()


class WeChatAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_route_rules(self):
        d = tempfile.mkdtemp()
        cfg = {
            "direct": {"peer": "wxid_owner", "name": "主人", "enabled": True},
            "private_users": [{"id": "wxid_friend", "name": "F"}],
            "groups": [
                {"id": "123@chatroom", "name": "G", "mode": "free", "enabled": True},
                {"id": "456@chatroom", "name": "Off", "mode": "ordinary", "enabled": False},
            ],
        }
        a = WeChatAdapter(cfg, lambda m: None, "wxid_owner", d)
        self.assertEqual(a.route("wxid_owner")["role"], "owner")
        self.assertEqual(a.route("wxid_friend")["role"], "chat")
        self.assertEqual(a.route("123@chatroom")["kind"], "group")
        self.assertIsNone(a.route("456@chatroom"))
        self.assertIsNone(a.route("999@chatroom"))

    async def test_send_confirmed_by_receipt(self):
        d = tempfile.mkdtemp()
        fk = FakeBridges()
        cfg = {
            "direct": {"peer": "wxid_a", "name": "A", "enabled": True},
            "reader_base": f"http://127.0.0.1:{fk.api.server_address[1]}",
            "ui_base": f"http://127.0.0.1:{fk.ui.server_address[1]}",
        }
        a = WeChatAdapter(cfg, lambda m: None, "wxid_a", d)
        a.api_token, a.ui_token = "api", "ui"
        a.account_id = "bot"
        row = {"channel": "wechat", "chat_id": "wxid_a", "chat_name": "A", "account_id": "bot"}
        step = {"kind": "text", "text": "呱呱呱", "status": "pending"}
        await a.send_step(row, step, asyncio.Lock())
        self.assertEqual(step["status"], "confirmed")
        self.assertEqual(step["receipt"], "1000")

    async def test_send_uncertain_without_receipt(self):
        d = tempfile.mkdtemp()
        fk = FakeBridges()
        cfg = {
            "direct": {"peer": "wxid_a", "name": "A", "enabled": True},
            "reader_base": f"http://127.0.0.1:{fk.api.server_address[1]}",
            "ui_base": f"http://127.0.0.1:{fk.ui.server_address[1]}",
        }
        a = WeChatAdapter(cfg, lambda m: None, "wxid_a", d)
        a.api_token, a.ui_token = "api", "ui"
        a.account_id = "bot"
        # reader echoes a different text => no receipt match
        fk.echo_transform = lambda t: "别的内容"
        a.receipt_text_timeout = 0.4
        row = {"channel": "wechat", "chat_id": "wxid_a", "chat_name": "A", "account_id": "bot"}
        step = {"kind": "text", "text": "呱呱呱", "status": "pending"}
        await a.send_step(row, step, asyncio.Lock())
        self.assertEqual(step["status"], "uncertain")

    async def test_ui_failure_is_uncertain_not_raised(self):
        d = tempfile.mkdtemp()
        cfg = {
            "direct": {"peer": "wxid_a", "enabled": True},
            "reader_base": "http://127.0.0.1:9",
            "ui_base": "http://127.0.0.1:9",
        }
        a = WeChatAdapter(cfg, lambda m: None, "wxid_a", d)
        a.api_token, a.ui_token = "api", "ui"
        row = {"channel": "wechat", "chat_id": "wxid_a", "chat_name": "A", "account_id": "bot"}
        step = {"kind": "text", "text": "x", "status": "pending"}
        await a.send_step(row, step, asyncio.Lock())
        self.assertEqual(step["status"], "uncertain")


class ResponderTests(unittest.TestCase):
    def test_history_rolls(self):
        class Cfg(dict):
            def api_key(self):
                return ""

        cfg = Cfg(
            {
                "persona_file": "",
                "persona_fallback": "P",
                "ordinary_persona": "O",
                "recent_turns": 4,
                "persona_for_groups": False,
                "model": {},
            }
        )
        r = Responder(cfg)
        for i in range(10):
            r.remember("k", "user", f"u{i}")
            r.remember("k", "assistant", f"a{i}")
        self.assertEqual(len(r.history["k"]), 4)
        msgs = r.build_messages("k", "wechat", "owner", None, "hello")
        self.assertEqual(msgs[0]["role"], "system")
        self.assertEqual(msgs[-1]["content"], "hello")


if __name__ == "__main__":
    unittest.main()
