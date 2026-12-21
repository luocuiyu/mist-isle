"""The 'brain': persona + per-chat history + one OpenAI-compatible completion.

This replaces the heavy DSH agent turn. No tools, no multi-step loop — one
request, a short reply, a few hundred milliseconds to a few seconds instead
of the 10-300 s the old path spent.
"""

from __future__ import annotations

from .aio import run_daemon

import asyncio
import json
import logging
import re
import time
import urllib.error
import urllib.request
from collections import defaultdict, deque

from .config import Config
from .longterm import LongTermMemory

log = logging.getLogger("mist_isle.responder")


def load_persona(cfg: Config) -> str:
    path = cfg["persona_file"]
    if path:
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read().strip()
            if text:
                return text
        except OSError:
            pass
    return cfg["persona_fallback"]


def split_bubbles(answer: str, max_bubbles: int = 3) -> list[str]:
    """Persona rule: blank line separates bubbles; a single thought stays one bubble."""
    if not answer:
        return []
    text = answer.strip()
    if (
        len(text) > 360
        or "```" in text
        or re.search(r"^\s*(?:#{1,6}\s|[-*+]\s|\d+[.)]\s|\|)", text, re.M)
    ):
        return [text]
    parts = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if len(parts) <= 1:
        return [text]
    if len(parts) > max_bubbles:
        return parts[: max_bubbles - 1] + ["\n\n".join(parts[max_bubbles - 1 :])]
    return parts


class Responder:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.persona = load_persona(cfg)
        self.ordinary_persona = cfg["ordinary_persona"]
        self.history: dict[str, deque] = defaultdict(lambda: deque(maxlen=max(2, cfg["recent_turns"])))
        lt = cfg.get("longterm", {}) or {}
        self.longterm: LongTermMemory | None = None
        if lt.get("enabled", True):
            root = getattr(cfg, "root", None)
            if root is not None:
                self.longterm = LongTermMemory(
                    root,
                    recent_turns=max(2, cfg["recent_turns"]),
                    summarize=bool(lt.get("summarize", True)),
                    summary_max_chars=int(lt.get("summary_max_chars", 1200)),
                    mirror_memory_md=str(lt.get("mirror_memory_md") or ""),
                )
        self._summarize_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    def _system_for(self, channel: str, role: str, group_mode: str | None) -> str:
        base = (
            self.persona
            if (role == "owner") or (group_mode is not None and self.cfg["persona_for_groups"])
            else self.ordinary_persona
        )
        today = time.strftime("%Y-%m-%d %H:%M")
        where = "微信" if channel == "wechat" else "QQ"
        hint = (
            f"\n\n【运行信息】现在是 {today}。你正在通过{where}回复消息。"
            "直接输出要发给对方的话本身：不要带“我：”之类前缀，不要解释自己是 AI，不要描述内心活动。"
            "普通聊天通常一条短气泡（十几到三十字），有第二个意思才空一行分段。"
        )
        if group_mode is not None:
            hint += (
                f"\n你在一个{where}群里，消息前【方括号】里是发送者名字，只回应最后说话的那位。"
                "群里可能有很多人、话题多变：不要透露主人的私人信息（住址、电话、账号、日程等），"
                "不知道的事就说不知道，别编。想 @ 群里某个人时可以写“@对方名字”。"
            )
            if group_mode == "free":
                hint += "这是一个自由参与的群，可以自然接话；如果觉得没必要开口，只输出 [不回复] 即可。"
            else:
                hint += "这一轮是有人 @ 你或回复你，需要给出回应。"
        return base + hint

    def build_messages(
        self,
        chat_key: str,
        channel: str,
        role: str,
        group_mode: str | None,
        user_text: str,
        sender_name: str = "",
        context: str = "",
    ) -> list[dict]:
        messages = [{"role": "system", "content": self._system_for(channel, role, group_mode)}]
        if context:
            messages.append({"role": "system", "content": context})
        if self.longterm is not None:
            lt_ctx = self.longterm.build_context(chat_key)
            if lt_ctx:
                messages.append({"role": "system", "content": lt_ctx})
            turns = self.longterm.recent(chat_key)
        else:
            turns = list(self.history[chat_key])
        for turn in turns:
            messages.append({"role": turn["role"], "content": turn["text"]})
        content = f"[{sender_name}] {user_text}" if sender_name else user_text
        messages.append({"role": "user", "content": content})
        return messages

    def remember(self, chat_key: str, role: str, text: str) -> None:
        self.history[chat_key].append({"role": role, "text": text, "at": time.time()})
        if self.longterm is not None:
            self.longterm.add(chat_key, role, text)

    # ---------- long-session rolling summary ----------
    def _summarize_prompt(self, old: list[dict], previous: str) -> list[dict]:
        lines = []
        for m in old:
            who = "对方" if m.get("role") == "user" else "我"
            lines.append(f"{who}：{m.get('text', '')}")
        sys_prompt = (
            "你是对话记忆整理助手。把下面的旧聊天记录压缩成一段简洁的中文长期记忆摘要，"
            "保留：双方关系与称呼、重要事实与约定、偏好与情绪、尚未结束的话题。"
            "不要编造，不要评论，不要加标题或项目符号，只输出摘要正文，控制在 400 字以内。"
        )
        user = ""
        if previous:
            user += f"【已有摘要】\n{previous}\n\n"
        user += "【新增旧对话】\n" + "\n".join(lines)
        return [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user}]

    async def _maybe_summarize(self, chat_key: str) -> None:
        if self.longterm is None or not self.longterm.needs_summary(chat_key):
            return
        async with self._summarize_locks[chat_key]:
            if not self.longterm.needs_summary(chat_key):
                return
            old, previous = self.longterm.take_for_summary(chat_key)
            if not old:
                return
            m = self.cfg["model"]
            messages = self._summarize_prompt(old, previous)
            started = time.monotonic()
            try:
                summary = await run_daemon(self._request, messages, float(m.get("timeout_s", 60)))
            except Exception as e:  # noqa: BLE001
                log.warning("longterm summary failed (%s); will retry on a later turn", e)
                return
            if not summary:
                return
            self.longterm.apply_summary(chat_key, old, summary)
            log.info(
                "longterm: summarized %d old messages in %.2fs (summary %d chars)",
                len(old),
                time.monotonic() - started,
                len(summary),
            )

    def _request(self, messages: list[dict], timeout: float) -> str:
        m = self.cfg["model"]
        url = m["base_url"].rstrip("/") + "/chat/completions"
        body = {
            "model": m["model"],
            "messages": messages,
            "temperature": m.get("temperature", 0.8),
            "max_tokens": m.get("max_tokens", 800),
            "stream": False,
        }
        headers = {"Content-Type": "application/json"}
        key = self.cfg.api_key()
        if key:
            headers["Authorization"] = "Bearer " + key
        req = urllib.request.Request(
            url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST"
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise RuntimeError(f"unexpected model response: {str(data)[:200]}")
        if isinstance(content, list):  # some gateways return content blocks
            content = "".join(c.get("text", "") for c in content if isinstance(c, dict))
        return str(content or "").strip()

    async def reply(
        self,
        chat_key: str,
        channel: str,
        role: str,
        group_mode: str | None,
        user_text: str,
        sender_name: str = "",
        context: str = "",
    ) -> list[str]:
        """Return bubbles to send. Keeps history on success."""
        import asyncio

        m = self.cfg["model"]
        messages = self.build_messages(
            chat_key, channel, role, group_mode, user_text, sender_name, context
        )
        started = time.monotonic()
        try:
            answer = await run_daemon(self._request, messages, float(m.get("timeout_s", 60)))
        except Exception as e:  # noqa: BLE001
            log.warning("model call failed: %s", e)
            raise
        log.info("model reply in %.2fs (%d chars)", time.monotonic() - started, len(answer))
        if group_mode is not None and answer.strip() in ("[不回复]", "（不回复）", "(不回复)"):
            # free groups may stay silent: remember what was said, send nothing
            self.remember(chat_key, "user", user_text)
            log.info("group reply skipped (model chose silence)")
            return []
        bubbles = split_bubbles(answer)
        self.remember(chat_key, "user", user_text)
        if answer:
            self.remember(chat_key, "assistant", answer)
        if self.longterm is not None and self.longterm.needs_summary(chat_key):
            try:
                asyncio.create_task(self._maybe_summarize(chat_key))
            except RuntimeError:
                pass
        return bubbles
