"""Glue: inbound -> burst coalescing -> per-chat serial turn -> bubbles -> delivery."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict

from .adapters.wechat import WeChatAdapter
from .burst import BurstInbox
from .config import Config
from .models import Inbound
from .responder import Responder
from .store import Outbox

log = logging.getLogger("mist_isle.core")


def batch_text(messages: list[Inbound]) -> str:
    """Same idea as burstText() in the original: a batch is answered once."""
    if len(messages) == 1:
        return messages[0].text or ""
    group = messages[-1].conversation_type == "group"
    lines = (
        ["以下是同一人在短时间连续发送的消息，请结合理解，只回复一轮。"]
        if not group
        else ["以下是群里短时间连续发来的几条消息（每条前面是发送者），请结合理解，只回复一轮。"]
    )
    for i, m in enumerate(messages, 1):
        who = f"{m.sender_name or '群成员'}：" if group else ""
        lines.append(f"【消息{i}】{who}{m.text or '（无文字）'}")
    return "\n".join(lines)


class Bridge:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.responder = Responder(cfg)
        self.wechat: WeChatAdapter | None = None
        self.qq = None
        self.outbox: Outbox | None = None
        self.ui_lock = asyncio.Lock()  # one WeChat desktop window -> serial sends
        self.chat_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        pacing = cfg["pacing"]
        self.inbox = BurstInbox(
            self._on_batch,
            quiet_ms=pacing["quiet_ms"],
            max_wait_ms=pacing["max_wait_ms"],
            max_messages=pacing["max_messages"],
            max_text_chars=pacing["max_text_chars"],
        )
        self.stats = {"inbound": 0, "turns": 0, "bubbles_confirmed": 0, "bubbles_uncertain": 0}

    # ---------- wiring ----------
    def start(self) -> None:
        cfg = self.cfg
        if cfg["wechat"]["enabled"]:
            adapter = WeChatAdapter
            if cfg["wechat"].get("mode") == "native":
                from .adapters.desktop import DesktopAdapter

                adapter = DesktopAdapter
            self.wechat = adapter(
                cfg["wechat"],
                self._on_inbound,
                cfg["owner"].get("wechat", ""),
                cfg["wechat"]["state_dir"],
            )
            self.outbox = Outbox(f"{cfg['wechat']['state_dir']}/outbox.json")
            asyncio.ensure_future(self.wechat.start())
        if cfg["qq"]["enabled"]:
            from .adapters.qq import QQAdapter

            self.qq = QQAdapter(cfg["qq"], self._on_inbound, cfg["owner"].get("qq", ""))
            asyncio.ensure_future(self.qq.start())

    async def stop(self) -> None:
        self.inbox.close()
        if self.wechat:
            await self.wechat.stop()
        if self.qq:
            await self.qq.stop()

    def _key(self, m: Inbound) -> str:
        return f"{m.channel}:{m.account_id}:{m.conversation_type}:{m.chat_id}"

    # ---------- inbound ----------
    def _on_inbound(self, m: Inbound) -> None:
        self.stats["inbound"] += 1
        if m.conversation_type == "group" and m.group_mode == "ordinary" and not m.addressed:
            return
        if m.conversation_type == "direct" and m.text.startswith("/"):
            asyncio.ensure_future(self._slash(m))
            return
        self.inbox.push(self._key(m), m)

    async def _slash(self, m: Inbound) -> None:
        if m.text.strip() == "/status":
            await self._deliver_text(m, ["Mist Isle 在线，延迟模式：快速。"])
        elif m.text.strip() == "/ping":
            await self._deliver_text(m, ["pong"])

    # ---------- one turn per batch, serial per chat ----------
    async def _on_batch(self, key: str, messages: list[Inbound]) -> None:
        last = messages[-1]
        async with self.chat_locks[key]:
            text = batch_text(messages)
            sender_name = last.sender_name or (
                self.cfg["owner"].get("name", "") if last.role == "owner" else ""
            )
            replies = await self.responder.reply(
                key,
                last.channel,
                last.role,
                last.group_mode,
                text,
                sender_name=sender_name,
            )
            self.stats["turns"] += 1
            if not replies:
                return
            await self._deliver_text(
                last,
                replies,
                reply_to=[m.msg_id for m in messages],
                at_user=last.sender_id if last.conversation_type == "group" else None,
                at_name=last.sender_name if last.conversation_type == "group" else None,
            )

    # ---------- delivery ----------
    async def _deliver_text(
        self,
        m: Inbound,
        bubbles: list[str],
        reply_to: list[str] | None = None,
        at_user: str | None = None,
        at_name: str | None = None,
    ) -> None:
        gap = self.cfg["pacing"]["bubble_gap_ms"] / 1000.0
        if m.channel == "qq" and self.qq:
            for i, bubble in enumerate(bubbles):
                if i:
                    await asyncio.sleep(gap)
                try:
                    # mention the sender only on the first bubble of a QQ group reply
                    receipt = await self.qq.send_text(
                        m.conversation_type, m.chat_id, bubble, at_user=at_user if i == 0 else None
                    )
                    if receipt:
                        self.stats["bubbles_confirmed"] += 1
                except Exception as e:  # noqa: BLE001
                    self.stats["bubbles_uncertain"] += 1
                    log.warning("QQ send failed: %s", e)
                    break
            return
        if m.channel == "wechat" and self.wechat and self.outbox is not None:
            chat_name = m.chat_name or self.wechat.route_names.get(m.chat_id, "")
            row = self.outbox.create(
                "wechat",
                m.chat_id,
                chat_name,
                m.account_id,
                [{"kind": "text", "text": b} for b in bubbles],
                reply_to=reply_to,
                conversation_type=m.conversation_type,
                at_user=at_user,
                at_name=at_name,
            )
            await self._send_wechat_row(row)

    async def _send_wechat_row(self, row: dict) -> None:
        assert self.wechat is not None and self.outbox is not None
        gap = self.cfg["pacing"]["bubble_gap_ms"] / 1000.0
        attempted = 0
        for step in row["steps"]:
            if step.get("status") not in ("pending",):
                continue
            if attempted:
                await asyncio.sleep(gap)
            attempted += 1
            try:
                step["status"] = "sending"
                self.outbox.save()
                await self.wechat.send_step(row, step, self.ui_lock)
            except Exception as e:  # noqa: BLE001
                step["status"] = "uncertain"
                step["error"] = str(e)[:300]
                self.outbox.save()
                self.stats["bubbles_uncertain"] += 1
                log.warning("wechat send failed (%s); remaining bubbles stay pending", e)
                break
            self.outbox.save()
            if step["status"] == "confirmed":
                self.stats["bubbles_confirmed"] += 1
            else:
                # never auto-resend an unconfirmed bubble; stop this batch for manual review
                self.stats["bubbles_uncertain"] += 1
                log.warning("wechat bubble unconfirmed: %s", step.get("error"))
                break
