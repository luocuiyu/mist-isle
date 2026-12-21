"""WeChat adapter — desktop WeChat behind two local bridges.

Pipeline extracted from modules/adapters/wechat/wechat-desktop.mjs:

  weagent  (HTTP 38080, Bearer api-token)
      GET  /ilink/bot/userinfo              -> {account_id}
      POST /ilink/bot/getupdates {cursor}   -> {messages: [...], cursor}
      POST /ilink/bot/friends?...           -> contact list
      POST /ilink/bot/groups                -> groups
  ui_bridge (HTTP 38081, Bearer ui-token)
      POST /show                            -> bring the WeChat window up (one serialized lock)
      POST /send {text, name, aliases}      -> paste + click send, verifies composer emptied
      POST /send-image {path, name}         -> attach image via file dialog
      POST /calibrate {name, kind}          -> rebind a chat title template

Why the original felt slow (measured from its ledger + session logs):
  * 4 s quiet window + 8 s max wait before the LLM is even called            -> 4-8 s
  * the model ran as the full DSH agent (25 tool steps on a casual message)  -> 5-290 s
  * ui_bridge serializes /show and /send behind one screenshot lock            -> 1-3 s
  * after every bubble it re-reads getupdates for up to 18 s to find a receipt -> 1-18 s
This adapter shortens the waits; the receipt step stays because it is the only
proof the message really left the desktop client.
"""

from __future__ import annotations

from ..aio import run_daemon

import asyncio
import json
import logging
import time
from pathlib import Path

import requests

from ..models import Inbound
from ..store import JsonState

log = logging.getLogger("mist_isle.wechat")


class WeChatAdapter:
    name = "wechat"

    def __init__(self, cfg: dict, on_inbound, owner_wx: str, state_dir: str):
        self.cfg = cfg
        self.on_inbound = on_inbound
        self.owner_wx = owner_wx or cfg.get("direct", {}).get("peer", "")
        self.owner_name = cfg.get("owner_name") or (cfg.get("direct") or {}).get("name", "") or "主人"
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state = JsonState(
            self.state_dir / "state.json", {"cursor": str(int(time.time() * 1000)), "seen": []}
        )
        self.account_id = ""
        self._closed = False
        self._task: asyncio.Task | None = None
        self._in_flight: set[str] = set()
        self.api_token = cfg.get("api_token") or self._read_secret(cfg.get("api_token_file", ""))
        self.ui_token = cfg.get("ui_token") or self._read_secret(cfg.get("ui_token_file", ""))
        self._session = requests.Session()
        self.receipt_text_timeout = float(cfg.get("receipt_text_timeout_s", 6.0))
        self.receipt_image_timeout = float(cfg.get("receipt_image_timeout_s", 4.0))
        # fallback name for a bound chat when an inbound message carries no chat_name
        self.route_names: dict[str, str] = {}
        for row in [
            self.cfg.get("direct") or {},
            *(self.cfg.get("private_users") or []),
            *(self.cfg.get("groups") or []),
        ]:
            if row.get("peer") or row.get("id"):
                self.route_names[str(row.get("peer") or row.get("id"))] = str(row.get("name") or "")

    @staticmethod
    def _read_secret(path: str) -> str:
        if not path:
            return ""
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    # ---------- HTTP helpers (blocking requests offloaded to threads) ----------
    def _call(
        self, base: str, route: str, token: str, body: dict | None = None, timeout: float = 20.0
    ) -> dict:
        headers = {
            "AuthorizationType": "ilink_bot_token",
            "Authorization": "Bearer " + token,
            "X-WECHAT-UIN": "mist_isle",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        # ui_bridge answers GET /health and /status; everything else is POST with JSON.
        # weagent answers GET /ilink/bot/userinfo and rejects a POST with 405.
        is_ui = base == self.cfg.get("ui_base")
        if (is_ui and route in ("/health", "/status", "/poll")) or (not is_ui and body is None):
            resp = self._session.get(base + route, headers=headers, timeout=timeout)
        else:
            resp = self._session.post(
                base + route,
                headers=headers,
                data=json.dumps(body) if body is not None else None,
                timeout=timeout,
            )
        try:
            value = resp.json()
        except ValueError:
            raise RuntimeError(f"bridge non-json response {resp.status_code}")
        # weagent reports failures in the body with ret/errcode (e.g. -14 login unavailable); it also needs
        # AuthorizationType in addition to Bearer. Surface those as errors so callers see the real cause.
        if (
            not resp.ok
            or value.get("ok") is False
            or value.get("ret") not in (None, 0)
            or value.get("errcode") not in (None, 0)
        ):
            detail = (
                value.get("error")
                or value.get("errmsg")
                or (
                    f"code {value.get('errcode')}"
                    if value.get("errcode") is not None
                    else resp.status_code
                )
            )
            raise RuntimeError(f"bridge rejected {route}: {detail}")
        return value

    async def api(self, route: str, body: dict | None = None, timeout: float = 20.0) -> dict:
        return await run_daemon(
            self._call, self.cfg["reader_base"], route, self.api_token, body, timeout
        )

    async def ui(self, route: str, body: dict, timeout: float = 150.0) -> dict:
        return await run_daemon(self._call, self.cfg["ui_base"], route, self.ui_token, body, timeout)

    # ---------- access rules (mirrors desktopRoute in chat-routes.mjs) ----------
    def route(self, room: str) -> dict | None:
        direct = self.cfg.get("direct") or {}
        if direct.get("peer") == room and direct.get("enabled", True):
            return {**direct, "kind": "direct", "role": "owner"}
        for row in self.cfg.get("private_users") or []:
            if row.get("id") == room:
                return {**row, "peer": row["id"], "kind": "direct", "role": "chat", "mode": "private"}
        for g in self.cfg.get("groups") or []:
            if (
                g.get("id") == room
                and g.get("enabled", True)
                and room.endswith("@chatroom")
                and g.get("mode") in ("free", "ordinary")
            ):
                return {**g, "kind": "group"}
        return None

    def _valid(self, m: dict, account: str) -> bool:
        route = self.route(m.get("roomid", ""))
        if not route or not m.get("from") or m.get("from") == account:
            return False
        if str(m.get("from", "")).isdigit():
            return False
        if route["kind"] == "group" and m.get("msgtype") in ("image", "emotion", "voice"):
            return False  # groups: this version cannot read images/voice yet, stay quiet instead of answering blind
        since = route.get("since")
        if route["kind"] == "group" and since and (m.get("msgtime") or 0) < since:
            return False
        if route["kind"] != "group" and m.get("from") != route.get("peer"):
            return False
        return m.get("msgtype") in ("text", "reply", "image", "emotion", "voice")

    # ---------- receive loop ----------
    async def start(self) -> None:
        self._task = asyncio.ensure_future(self._run())

    async def stop(self) -> None:
        self._closed = True
        if self._task:
            self._task.cancel()

    async def _run(self) -> None:
        delay = 1.0
        poll = max(0.05, self.cfg.get("poll_interval_ms", 250) / 1000.0)
        while not self._closed:
            try:
                info = await self.api("/ilink/bot/userinfo", timeout=8)
                account = str(info.get("account_id") or "")
                if not account:
                    raise RuntimeError("wechat login unavailable")
                self.account_id = account
                cursor = str(self.state.data.get("cursor") or int(time.time() * 1000))
                # weagent getupdates is a long poll: the server holds the request ~35 s before
                # answering with an empty batch. The original used a 60 s client timeout; 30 s
                # here timed out on every idle poll and starved real inbound messages.
                res = await self.api("/ilink/bot/getupdates", {"cursor": cursor}, timeout=75)
                delay = 1.0
                for m in res.get("messages") or []:
                    await self._accept(m, account)
                if res.get("cursor"):
                    self.state.data["cursor"] = str(res["cursor"])
                    self.state.save()
                await asyncio.sleep(poll)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                if not self._closed:
                    self.account_id = ""
                    log.warning("wechat poll failed: %s (retry in %.0fs)", e, delay)
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 10)

    async def _accept(self, m: dict, account: str) -> None:
        if not self._valid(m, account):
            return
        msg_id = str(m.get("msgid") or "")
        seen = self.state.data.setdefault("seen", [])
        if not msg_id or msg_id in seen or msg_id in self._in_flight:
            return
        self._in_flight.add(msg_id)
        self.state.data["seen"].append(msg_id)
        self.state.data["seen"] = self.state.data["seen"][-500:]
        self.state.save()
        route = self.route(m["roomid"])
        try:
            parts = [
                {"type": m.get("msgtype"), "raw": {k: v for k, v in m.items() if k not in ("text",)}}
            ]
            text = ""
            if m.get("msgtype") in ("text", "reply"):
                text = str(
                    (m.get("text") or {}).get("content") or (m.get("reply") or {}).get("title") or ""
                )
            elif m.get("msgtype") == "voice":
                text = "[语音消息，当前版本未转写]"
            sender_id = str(m.get("from") or "")
            sender_name = ""
            if route["kind"] == "group":
                members = route.get("members") or {}
                sender_name = str(members.get(sender_id) or "")
                if not sender_name:
                    sender_name = self._group_sender_name(m)
                if not sender_name and sender_id == self.owner_wx:
                    sender_name = self.owner_name
            else:
                sender_name = route.get("name", "")
            inbound = Inbound(
                channel="wechat",
                account_id=account,
                conversation_type="group" if route["kind"] == "group" else "direct",
                chat_id=m["roomid"],
                sender_id=sender_id,
                text=text,
                msg_id=msg_id,
                ts=float(m.get("msgtime") or time.time()) / 1000.0,
                chat_name=route.get("name") or self.route_names.get(m["roomid"], ""),
                sender_name=sender_name,
                parts=parts,
                group_mode=route.get("mode"),
                role=route.get("role", "member"),
                addressed=self._addressed(m, account),
            )
            self.on_inbound(inbound)
        finally:
            self._in_flight.discard(msg_id)

    @staticmethod
    def _group_sender_name(m: dict) -> str:
        """Best-effort display name of the sender from fields weagent attaches."""
        for k in ("sender_name", "senderName", "from_name", "fromName", "nickname"):
            if isinstance(m.get(k), str) and m[k].strip():
                return m[k].strip()
        sender = m.get("sender")
        if isinstance(sender, dict):
            for k in ("displayName", "remark", "nickname"):
                if isinstance(sender.get(k), str) and sender[k].strip():
                    return sender[k].strip()
        return ""

    @staticmethod
    def _addressed(m: dict, account: str) -> bool:
        ids = m.get("mentioned_ids") or m.get("mentionedIds") or []
        return bool(ids) and account in [str(x) for x in ids]

    # ---------- sending ----------
    async def _wait_receipt(self, room: str, bot_id: str, step: dict, timeout: float) -> str | None:
        """Look for our own outgoing message in getupdates near step['at'].

        This is the original's receipt rule: match room + from == bot_id + time
        window + identical text (whitespace-normalized). Returns receipt msgid or None.
        """
        deadline = time.monotonic() + timeout
        expected = " ".join((step.get("text") or "").split())
        while time.monotonic() < deadline:
            try:
                data = await self.api(
                    "/ilink/bot/getupdates", {"cursor": str(int(step["at"] * 1000) - 1000)}, timeout=8
                )
                matches = [
                    mm
                    for mm in data.get("messages") or []
                    if mm.get("roomid") == room
                    and str(mm.get("from")) == str(bot_id)
                    and (step["at"] - 1.0) * 1000
                    <= (mm.get("msgtime") or 0)
                    <= (step["at"] + 60.0) * 1000
                ]
                if step.get("kind") == "text":
                    found = []
                    for mm in matches:
                        got = " ".join(str((mm.get("text") or {}).get("content") or "").split())
                        if got == expected:
                            found.append(mm)
                        elif (
                            expected
                            and got.endswith(expected)
                            and got[: -len(expected)].lstrip().startswith("@")
                        ):
                            found.append(mm)  # "@name text" echo of a group reply
                else:
                    found = [mm for mm in matches if mm.get("msgtype") in ("image", "emotion", "link")]
                if len(found) == 1:
                    return str(found[0].get("msgid"))
            except Exception as e:  # noqa: BLE001
                log.debug("receipt poll error: %s", e)
            await asyncio.sleep(0.25)
        return None

    def _fast_send(self, name: str, text: str) -> bool:
        """Send plain text straight over AT-SPI when the desktop is reachable.

        ui_bridge's own send path walks the whole Qt tree ~6 times per chat switch
        (about 30 s); this one walks only visible nodes (about 2-4 s). Returns False
        when the fast path is unavailable so the caller falls back to ui_bridge.
        The fast path only drives a real, named WeChat chat; anything else (tests
        with fake bridges, unnamed rows) goes to ui_bridge.
        """
        from .. import wxcal

        state_dir = self.cfg.get("ui_state_dir") or wxcal.DEFAULT_STATE_DIR
        if not wxcal.has_route(name, state_dir) or not wxcal.available():
            return False
        wxcal.send_text(state_dir, name, text)
        return True

    def _mention_aliases(self, room: str) -> dict:
        for g in self.cfg.get("groups") or []:
            if g.get("id") == room:
                aliases = g.get("mention_aliases")
                return dict(aliases) if isinstance(aliases, dict) else {}
        return {}

    async def send_step(self, row: dict, step: dict, ui_lock: asyncio.Lock) -> None:
        """Send one bubble through ui_bridge and confirm with a receipt.

        ui_lock is shared by all WeChat chats: the desktop window has one focus.
        Sets step.status to confirmed / uncertain; raises only if the UI bridge
        refused before the send button (nothing was typed away).
        """
        name = row.get("chat_name") or ""
        step["status"] = "sending"
        step["at"] = time.time()
        step.pop("error", None)
        async with ui_lock:
            try:
                if step.get("kind") == "image" and step.get("file"):
                    await self.ui("/send-image", {"path": step["file"], "name": name})
                else:
                    body = {"text": step.get("text", ""), "name": name}
                    if row.get("conversation_type") == "group":
                        # the model may write "@昵称" for a group member; ui_bridge turns
                        # that into a real mention when we hand it the alias map
                        aliases = self._mention_aliases(row["chat_id"])
                        if aliases and "@" in body["text"]:
                            body["aliases"] = aliases
                    if "aliases" not in body and await run_daemon(self._fast_send, name, body["text"]):
                        pass
                    else:
                        await self.ui("/send", body)
            except Exception as e:  # noqa: BLE001
                step["status"] = "uncertain"
                step["error"] = str(e)[:300]
                return
        # proof of delivery: our own message echoed back by the reader bridge.
        # Group chats mention the sender: "@name " sits in front of our text and the
        # first bubble may be "@name\u2005text" with a thin space, so compare on a
        # suffix match of the text after the mention.
        timeout = (
            self.receipt_image_timeout if step.get("kind") == "image" else self.receipt_text_timeout
        )
        receipt = await self._wait_receipt(
            row["chat_id"], self.account_id or row.get("account_id", ""), step, timeout
        )
        if receipt:
            step["receipt"] = receipt
            step["status"] = "confirmed"
            step.pop("error", None)
        else:
            step["status"] = "uncertain"
            step.pop("receipt", None)
            step["error"] = (
                "ui bridge reported success but no receipt arrived in time (not resent automatically)"
            )
