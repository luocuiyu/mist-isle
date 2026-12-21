"""End-to-end simulation: fake weagent + fake ui bridge + fake model -> real Bridge.

Verifies the whole path a WeChat message takes, and that two quick messages are
answered once, fast, with a confirmed receipt.
"""

import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mist_isle.config import DEFAULTS, _deep_merge, Config  # noqa: E402
from mist_isle.core import Bridge  # noqa: E402


class Sim:
    def __init__(self, reply="好的，马上来"):
        self.reply = reply
        self.incoming = []  # getupdates queue
        self.echoed = []  # messages sent by the bot seen by the reader
        self.ui_sent = []
        self.ui_locked = 0
        self.model_calls = []
        self.cursor = str(int(time.time() * 1000))
        outer = self

        class UI(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                if self.path == "/show":
                    res = {"ok": True}
                elif self.path == "/send":
                    outer.ui_locked += 1
                    time.sleep(0.15)  # the desktop lock cost
                    mid = str(5000 + len(outer.ui_sent))
                    outer.ui_sent.append(body.get("text"))
                    outer.echoed.append(
                        {
                            "msgid": mid,
                            "roomid": "wxid_owner",
                            "from": "bot",
                            "msgtype": "text",
                            "msgtime": int(time.time() * 1000),
                            "text": {"content": body.get("text")},
                        }
                    )
                    res = {"ok": True}
                else:
                    res = {"ok": True}
                data = json.dumps(res).encode()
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

            def do_GET(self):
                # weagent serves /ilink/bot/userinfo as GET with AuthorizationType + Bearer
                if self.path.startswith("/ilink/bot/userinfo"):
                    if self.headers.get("AuthorizationType") != "ilink_bot_token":
                        return self._send(
                            {"ok": False, "errmsg": "missing or invalid AuthorizationType"}
                        )
                    return self._send({"account_id": "bot"})
                self.send_response(405)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0) or 0)
                raw = self.rfile.read(n) if n else b"{}"
                if self.path.startswith("/ilink/bot/userinfo"):
                    self.send_response(405)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path.startswith("/ilink/bot/getupdates"):
                    body = json.loads(raw or b"{}")
                    since = int(body.get("cursor") or 0)
                    msgs = outer.incoming + outer.echoed
                    out = (
                        [m for m in msgs if int(m.get("msgtime", 0)) >= since - 1000]
                        if since > 1000
                        else msgs
                    )
                    return self._send({"messages": out, "cursor": str(int(time.time() * 1000) + 1)})
                return self._send({"ok": True})

        class Model(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                outer.model_calls.append(body["messages"])
                time.sleep(0.05)
                time.sleep(0.0)
                data = json.dumps(
                    {"choices": [{"message": {"role": "assistant", "content": outer.reply}}]}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.ui = ThreadingHTTPServer(("127.0.0.1", 0), UI)
        self.api = ThreadingHTTPServer(("127.0.0.1", 0), API)
        self.model = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        for s in (self.ui, self.api, self.model):
            threading.Thread(target=s.serve_forever, daemon=True).start()

    def push(self, msgid, text):
        self.incoming.append(
            {
                "msgid": str(msgid),
                "roomid": "wxid_owner",
                "from": "wxid_owner",
                "msgtype": "text",
                "msgtime": int(time.time() * 1000),
                "text": {"content": text},
            }
        )


class EndToEnd(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.sim = Sim(reply="在的\n\n刚看到你消息")
        d = tempfile.mkdtemp()
        tok = os.path.join(d, "api-token")
        with open(tok, "w") as f:
            f.write("api")
        uitok = os.path.join(d, "ui-token")
        with open(uitok, "w") as f:
            f.write("ui")
        data = _deep_merge(
            DEFAULTS,
            {
                "model": {
                    "base_url": f"http://127.0.0.1:{self.sim.model.server_address[1]}/v1",
                    "model": "fake",
                    "timeout_s": 10,
                },
                "owner": {"name": "主人", "wechat": "wxid_owner"},
                "wechat": {
                    "enabled": True,
                    "reader_base": f"http://127.0.0.1:{self.sim.api.server_address[1]}",
                    "ui_base": f"http://127.0.0.1:{self.sim.ui.server_address[1]}",
                    "api_token_file": tok,
                    "ui_token_file": uitok,
                    "state_dir": os.path.join(d, "state"),
                    "poll_interval_ms": 50,
                    "receipt_text_timeout_s": 2.0,
                    "direct": {"peer": "wxid_owner", "name": "主人", "enabled": True},
                },
                "qq": {"enabled": False},
                "pacing": {"quiet_ms": 200, "max_wait_ms": 800, "bubble_gap_ms": 50},
            },
        )
        self.cfg = Config(data, __import__("pathlib").Path(d))
        self.cfg.data["persona_file"] = ""
        self.bridge = Bridge(self.cfg)
        self.bridge.start()

    async def asyncTearDown(self):
        await self.bridge.stop()

    async def test_burst_to_confirmed_bubbles(self):
        t0 = time.monotonic()
        self.sim.push(1, "在吗")
        await asyncio.sleep(0.1)
        self.sim.push(2, "问你个事")
        await asyncio.sleep(0.15 + 0.25 + 0.15 + 0.3 + 0.4)  # quiet + model + lock + gap + receipt
        elapsed = time.monotonic() - t0
        self.assertEqual(len(self.sim.model_calls), 1, "two quick messages must be one turn")
        self.assertEqual(self.sim.ui_sent, ["在的", "刚看到你消息"])
        rows = self.bridge.outbox.rows
        self.assertEqual(len(rows), 1)
        self.assertTrue(all(s["status"] == "confirmed" for s in rows[0]["steps"]), rows)
        self.assertTrue(all(s.get("receipt") for s in rows[0]["steps"]))
        self.assertLess(elapsed, 4.0)
        # history kept for follow-up context
        self.assertEqual(len(self.bridge.responder.history["wechat:bot:direct:wxid_owner"]), 2)


if __name__ == "__main__":
    unittest.main()
