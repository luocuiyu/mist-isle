"""QQ adapter — NapCat / OneBot 11 over WebSocket (reverse or forward ws://).

Protocol notes (what the original does through vendor/napcat-onebot.mjs):
  downstream: {"action": "send_private_msg", "params": {...}, "echo": "<uuid>"}
  upstream:   {"status": "ok"|"failed", "retcode": 0, "data": {...}, "echo": "<uuid>"}
  events:     {"post_type": "message", "message_type": "private"|"group", ...}
Receipts are the returned message_id — confirmed synchronously, so QQ has no
"uncertain" window like WeChat's screen-scrape path.
"""

from __future__ import annotations

from ..aio import run_daemon
from collections import deque

import asyncio
import base64
import json
import logging
import time
import uuid
from pathlib import Path

from ..models import Inbound
from ..ws import WebSocket, WebSocketClosed

log = logging.getLogger("mist_isle.qq")


class QQAdapter:
    name = "qq"

    def __init__(self, cfg: dict, on_inbound, owner_qq: str):
        self.cfg = cfg
        self.on_inbound = on_inbound
        self.owner_qq = str(owner_qq or cfg.get("owner_qq") or "")
        self.self_id: str = ""
        self.ws: WebSocket | None = None
        self._pending: dict[str, asyncio.Future] = {}
        self._task: asyncio.Task | None = None
        self._closed = False
        self._received = deque(maxlen=2048)
        self._sent = deque(maxlen=1024)
        self._last_online = 0.0

    @property
    def online(self):
        return bool(
            self.ws and self.self_id and self._last_online and time.monotonic() - self._last_online < 90
        )

    def _presence(self, frame):
        self.self_id = str(frame.get("self_id") or self.self_id)
        if frame.get("meta_event_type") == "heartbeat":
            status = frame.get("status") or {}
            self._last_online = time.monotonic() if status.get("online") is True else 0.0

    # ---------- connection ----------
    def _token(self) -> str:
        if self.cfg.get("access_token"):
            return str(self.cfg["access_token"])
        f = self.cfg.get("access_token_file")
        if f:
            try:
                return Path(f).read_text(encoding="utf-8").strip()
            except OSError:
                return ""
        return ""

    async def _connect(self) -> WebSocket:
        headers = {}
        if self._token():
            headers["Authorization"] = f"Bearer {self._token()}"
        ws = await run_daemon(WebSocket, self.cfg["ws_url"], headers, 10.0)
        return ws

    async def start(self) -> None:
        self._task = asyncio.ensure_future(self._run())

    async def stop(self) -> None:
        self._closed = True
        if self.ws:
            ws, self.ws = self.ws, None
            await run_daemon(ws.close)
        if self._task:
            self._task.cancel()

    async def _run(self) -> None:
        delay = 1.0
        while not self._closed:
            try:
                self.ws = await self._connect()
                log.info("QQ connected to %s", self.cfg["ws_url"])
                delay = 1.0
                try:
                    await self._read_loop()
                    if not self._closed:
                        raise ConnectionError("QQ link closed")
                finally:
                    ws, self.ws = self.ws, None
                    self.self_id = ""
                    self._last_online = 0.0
                    if ws:
                        await run_daemon(ws.close)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                for fut in self._pending.values():
                    if not fut.done():
                        fut.set_exception(ConnectionError("QQ link closed"))
                self._pending.clear()
                if not self._closed:
                    log.warning("QQ link down: %s (retrying in %.0fs)", type(e).__name__, delay)
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 30)

    async def _read_loop(self) -> None:
        assert self.ws is not None
        while not self._closed:
            try:
                raw = await run_daemon(self.ws.recv, 1.0)
            except TimeoutError:
                continue
            except WebSocketClosed:
                return
            try:
                frame = json.loads(raw)
            except ValueError:
                continue
            if "echo" in frame and frame.get("echo") in self._pending:
                fut = self._pending.pop(frame["echo"])
                if fut.done():
                    continue
                if (
                    frame.get("status", "ok") == "ok"
                    and frame.get("retcode", 0) == 0
                    and ("status" in frame or "retcode" in frame)
                ):
                    fut.set_result(frame.get("data"))
                else:
                    fut.set_exception(
                        RuntimeError(
                            f"onebot action failed: {frame.get('message') or frame.get('wording') or frame.get('retcode')}"
                        )
                    )
                continue
            if frame.get("post_type") == "meta_event":
                self._presence(frame)
                continue
            try:
                self._on_event(frame)
            except Exception:  # noqa: BLE001
                log.exception("QQ event handling failed")

    async def call(self, action: str, params: dict, timeout: float | None = None):
        if not self.ws:
            raise ConnectionError("QQ not connected")
        echo = uuid.uuid4().hex
        fut = asyncio.get_running_loop().create_future()
        self._pending[echo] = fut
        payload = json.dumps({"action": action, "params": params, "echo": echo}, ensure_ascii=False)
        try:
            await run_daemon(self.ws.send_text, payload)
            return await asyncio.wait_for(fut, timeout or self.cfg.get("action_timeout_s", 15))
        finally:
            self._pending.pop(echo, None)

    # ---------- access rules (mirrors modules/permissions/chat-routes.mjs) ----------
    def _group_mode(self, group_id: str) -> str | None:
        if not self.cfg.get("groups_enabled"):
            return None
        if group_id in {str(x) for x in self.cfg.get("autonomous_group_ids", [])}:
            return "free"
        if group_id in {str(x) for x in self.cfg.get("group_ids", [])}:
            return "ordinary"
        return None

    def _private_role(self, user_id: str) -> str | None:
        if self.owner_qq and user_id == self.owner_qq:
            return "owner"
        if user_id in {str(x) for x in self.cfg.get("private_qq", [])}:
            return "chat"
        return None

    def _on_event(self, event: dict) -> None:
        if event.get("post_type") != "message":
            return
        self_id = str(event.get("self_id") or self.self_id or "")
        if self_id:
            self.self_id = self_id
        user_id = str(event.get("user_id") or "")
        if not self_id or not user_id or user_id == self_id:
            return
        parts = (
            event.get("message")
            if isinstance(event.get("message"), list)
            else [{"type": "text", "data": {"text": str(event.get("raw_message") or "")}}]
        )
        reply = None
        msg_type = event.get("message_type")
        if msg_type == "private":
            role = self._private_role(user_id)
            if not role:
                return
            conv = "direct"
            chat_id = user_id
            group_mode = None
            addressed = True
        elif msg_type == "group":
            group_id = str(event.get("group_id") or "")
            group_mode = self._group_mode(group_id)
            if not group_mode:
                return
            mentioned = any(
                p.get("type") == "at" and str(p.get("data", {}).get("qq")) == self_id for p in parts
            )
            reply = next(
                (
                    p
                    for p in parts
                    if p.get("type") == "reply"
                    and (self_id, group_id, str(p.get("data", {}).get("id"))) in self._sent
                ),
                None,
            )
            if group_mode == "ordinary" and not mentioned and not reply:
                return
            conv = "group"
            chat_id = group_id
            addressed = mentioned or reply is not None
            role = "member"
        else:
            return
        msg_id = str(event.get("message_id") or "")
        key = (self_id, conv, chat_id, msg_id)
        if not msg_id or key in self._received:
            return
        text = "".join(
            str(p.get("data", {}).get("text", "")) for p in parts if p.get("type") == "text"
        ).strip()
        sender_name = str(
            event.get("sender", {}).get("card") or event.get("sender", {}).get("nickname") or ""
        )
        inbound = Inbound(
            channel="qq",
            account_id=self_id,
            conversation_type=conv,
            chat_id=chat_id,
            sender_id=user_id,
            text=text,
            msg_id=msg_id,
            ts=float(event.get("time") or time.time()),
            sender_name=sender_name,
            parts=parts,
            group_mode=group_mode,
            addressed=addressed,
            role=role,
            quoted_bot=(reply is not None),
        )
        if not text:
            return
        self._last_online = time.monotonic()
        self._received.append(key)
        self.on_inbound(inbound)

    # ---------- sending ----------
    async def _send(self, conv: str, chat_id: str, message: list[dict]):
        action = "send_group_msg" if conv == "group" else "send_private_msg"
        key = "group_id" if conv == "group" else "user_id"
        data = await self.call(
            action, {key: int(chat_id) if chat_id.isdigit() else chat_id, "message": message}
        )
        mid = data.get("message_id") if isinstance(data, dict) else None
        if mid is None:
            raise ValueError("QQ 未返回消息编号")
        if conv == "group":
            self._sent.append((self.self_id, str(chat_id), str(mid)))
        return str(mid)

    async def send_text(
        self, conv: str, chat_id: str, text: str, at_user: str | None = None
    ) -> str | None:
        message: list[dict] = []
        if at_user and conv == "group":
            message.append({"type": "at", "data": {"qq": str(at_user)}})
        message.append({"type": "text", "data": {"text": (" " if at_user else "") + text}})
        return await self._send(conv, chat_id, message)

    async def send_image(self, conv: str, chat_id: str, file: str) -> str | None:
        p = Path(file)
        b64 = base64.b64encode(p.read_bytes()).decode()
        return await self._send(conv, chat_id, [{"type": "image", "data": {"file": "base64://" + b64}}])
