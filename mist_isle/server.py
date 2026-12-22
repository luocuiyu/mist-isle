"""Tiny HTTP control surface + background loop.

Endpoints (all 127.0.0.1, optional bearer token):
  GET  /health          -> liveness + counters
  GET  /outbox          -> WeChat delivery ledger (latest first)
  POST /send            {"channel":"wechat|qq","chat_id":"...","name":"...","text":"..."} -> manual message (goes through the same confirmed path)
  POST /retry           {"row_id":"...","index":0,"confirm_not_received":true} -> manual resend of an uncertain bubble only
  POST /ack             {"row_id":"...","index":0} -> mark uncertain bubble as received by hand
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("mist_isle.server")


class ControlServer:
    def __init__(self, bridge, host="127.0.0.1", port=0, token=""):
        self.bridge = bridge
        self.loop: asyncio.AbstractEventLoop | None = None
        self.token = token or os.environ.get("MIST_ISLE_CONTROL_TOKEN", "")
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # silence default stderr spam
                pass

            def _json(self, code, obj):
                data = json.dumps(obj, ensure_ascii=False).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _auth(self):
                if not outer.token:
                    return False
                if self.headers.get("Authorization", "") == "Bearer " + outer.token:
                    return True
                return False

            def _run(self, coro, timeout=120):
                return asyncio.run_coroutine_threadsafe(coro, outer.loop).result(timeout)

            def do_GET(self):
                if not self._auth():
                    return self._json(401, {"ok": False, "error": "unauthorized"})
                if self.path.startswith("/health"):
                    return self._json(
                        200,
                        {
                            "ok": True,
                            **outer.bridge.stats,
                            "wechat": bool(getattr(bridge.wechat, "account_id", None)),
                            "qq": bool(getattr(bridge.qq, "online", False)),
                            "time": time.time(),
                        },
                    )
                if self.path.startswith("/outbox"):
                    rows = (outer.bridge.outbox.rows if outer.bridge.outbox else [])[::-1][:20]
                    return self._json(200, {"ok": True, "rows": rows})
                return self._json(404, {"ok": False})

            def do_POST(self):
                if not self._auth():
                    return self._json(401, {"ok": False, "error": "unauthorized"})
                size = self.headers.get("Content-Length", "0")
                if not size.isdigit() or len(size) > 6 or int(size) > 200000:
                    return self._json(400, {"ok": False})
                length = int(size)
                try:
                    body = json.loads(self.rfile.read(min(length, 200000)) or b"{}")
                except ValueError:
                    return self._json(400, {"ok": False, "error": "bad json"})
                try:
                    if self.path == "/send":
                        return self._json(200, self._run(handle_send(outer.bridge, body)))
                    if self.path == "/retry":

                        async def _retry(b=body):
                            return handle_retry(outer.bridge, b)

                        return self._json(200, self._run(_retry()))
                    if self.path == "/ack":
                        return self._json(200, handle_ack(outer.bridge, body))
                except Exception as e:  # noqa: BLE001
                    return self._json(500, {"ok": False, "error": str(e)[:300]})
                return self._json(404, {"ok": False})

        self.httpd = ThreadingHTTPServer((host, port), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self.thread.start()
        log.info("control server on http://%s:%d", *self.httpd.server_address[:2])

    def stop(self) -> None:
        self.httpd.shutdown()


async def handle_send(bridge, body: dict) -> dict:
    channel = body.get("channel")
    chat_id = str(body.get("chat_id") or "")
    text = str(body.get("text") or "")
    if channel not in ("wechat", "qq") or not chat_id or not text.strip():
        raise ValueError("channel, chat_id and text are required")
    if channel == "wechat":
        if (
            not bridge.wechat
            or bridge.wechat.route_names.get(chat_id) != body.get("name")
            or not body.get("name")
        ):
            raise ValueError("会话不在名单内")
    elif not bridge.qq or not (
        bridge.qq._private_role(chat_id)
        if body.get("conversation_type", "direct") == "direct"
        else bridge.qq._group_mode(chat_id)
    ):
        raise ValueError("会话不在名单内")
    from .models import Inbound

    m = Inbound(
        channel=channel,
        account_id="",
        conversation_type=body.get("conversation_type", "direct"),
        chat_id=chat_id,
        sender_id=str(body.get("sender_id") or ""),
        text=text,
        msg_id="manual",
        chat_name=str(body.get("name") or ""),
        role="owner",
    )
    await bridge._deliver_text(m, [text])
    return {"ok": True, "stats": bridge.stats}


def handle_retry(bridge, body: dict) -> dict:
    if bridge.outbox is None:
        raise ValueError("no outbox")
    row = bridge.outbox.get(str(body.get("row_id") or ""))
    if not row:
        raise ValueError("row not found")
    idx = int(body.get("index", 0))
    step = row["steps"][idx]
    if step.get("status") != "uncertain":
        raise ValueError("only uncertain bubbles can be retried")
    if not bridge.wechat or bridge.wechat.route_names.get(row["chat_id"]) != row["chat_name"]:
        raise ValueError("original route is not available")
    if body.get("confirm_not_received") is not True:
        raise ValueError("set confirm_not_received=true after checking the phone")
    step["status"] = "pending"
    step["manual_retry_at"] = time.time()
    bridge.outbox.save()
    asyncio.ensure_future(bridge._send_wechat_row(row))
    return {"ok": True, "row_id": row["id"], "index": idx}


def handle_ack(bridge, body: dict) -> dict:
    if bridge.outbox is None:
        raise ValueError("no outbox")
    row = bridge.outbox.get(str(body.get("row_id") or ""))
    if not row:
        raise ValueError("row not found")
    idx = int(body.get("index", 0))
    step = row["steps"][idx]
    if step.get("status") != "uncertain":
        raise ValueError("only uncertain bubbles can be acknowledged")
    step["status"] = "acknowledged"
    bridge.outbox.save()
    return {"ok": True, "row_id": row["id"], "index": idx}
