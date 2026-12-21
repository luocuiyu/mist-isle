"""Burst coalescing: several messages from one chat in quick succession become one turn."""

from __future__ import annotations

import asyncio
import time


class BurstInbox:
    """Groups messages per conversation key.

    A batch is flushed when the chat stays quiet for `quiet_ms`, or at the latest
    `max_wait_ms` after the first message, or immediately when full.
    """

    def __init__(
        self,
        on_batch,
        quiet_ms=1800,
        max_wait_ms=5000,
        max_messages=8,
        max_text_chars=8000,
        now=time.time,
    ):
        self.on_batch = on_batch
        self.quiet = quiet_ms / 1000.0
        self.max_wait = max_wait_ms / 1000.0
        self.max_messages = max_messages
        self.max_text_chars = max_text_chars
        self.now = now
        self._pending: dict[str, dict] = {}

    def push(self, key: str, message) -> None:
        batch = self._pending.get(key)
        if batch is None:
            batch = {
                "start": self.now(),
                "items": [],
                "chars": 0,
                "timer": asyncio.get_running_loop().call_later(self.quiet, self._fire, key),
            }
            self._pending[key] = batch
        batch["items"].append(message)
        batch["chars"] += len(getattr(message, "text", "") or "")
        batch["timer"].cancel()
        if (batch["items"] and len(batch["items"]) >= self.max_messages) or batch[
            "chars"
        ] > self.max_text_chars:
            self.flush(key)
            return
        # remaining time until max_wait; quiet timer restarts each message
        left = max(0.0, min(self.quiet, batch["start"] + self.max_wait - self.now()))
        batch["timer"] = asyncio.get_running_loop().call_later(left, self._fire, key)

    def _fire(self, key: str) -> None:
        self.flush(key)

    def flush(self, key: str):
        batch = self._pending.pop(key, None)
        if not batch:
            return None
        batch["timer"].cancel()
        task = asyncio.ensure_future(self._run(key, batch["items"]))
        return task

    async def _run(self, key, items):
        try:
            await self.on_batch(key, items)
        except Exception:
            import logging

            logging.getLogger("mist_isle.burst").exception("batch failed for %s", key)

    def close(self) -> None:
        for batch in self._pending.values():
            batch["timer"].cancel()
        self._pending.clear()
