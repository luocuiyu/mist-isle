"""Persistent per-channel state: seen ids, pending incoming, delivery outbox, chat history."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path


class JsonState:
    """Atomic JSON file with a lock."""

    def __init__(self, path: str | Path, default: dict | list):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                self.data = default
        else:
            self.data = default
        if isinstance(default, dict) and isinstance(self.data, dict):
            for k, v in default.items():
                self.data.setdefault(k, v)

    def save(self) -> None:
        with self._lock:
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)


class Outbox:
    """Delivery ledger: one row per reply batch, one step per bubble.

    Rules (kept from the original, they are what make delivery safe):
      - a step first becomes `sending`, then `confirmed` only if a receipt matched;
      - if the receipt cannot be matched the step is `uncertain` and is never retried automatically.
    """

    def __init__(self, path: str | Path):
        self.json = JsonState(path, [])
        for row in self.json.data:
            for step in row.get("steps", []):
                if step.get("status") == "sending":
                    step["status"] = "uncertain"
                    step["error"] = "process restarted while sending"

    @property
    def rows(self) -> list[dict]:
        return self.json.data

    def create(
        self,
        channel,
        chat_id,
        chat_name,
        account_id,
        steps,
        reply_to=None,
        conversation_type="direct",
        at_user=None,
        at_name=None,
    ) -> dict:
        row = {
            "id": f"{int(time.time() * 1000):x}-{len(self.rows):x}",
            "channel": channel,
            "chat_id": chat_id,
            "chat_name": chat_name,
            "conversation_type": conversation_type,
            "account_id": account_id,
            "reply_to": reply_to or [],
            "created_at": time.time(),
            "steps": [],
        }
        if at_user:
            row["at_user"] = str(at_user)
        if at_name:
            row["at_name"] = str(at_name)
        for i, s in enumerate(steps):
            if isinstance(s, str):
                # in a group, the first bubble is addressed to the sender ("@昵称 ...")
                step = {"kind": "text", "text": s, "status": "pending"}
                if conversation_type == "group" and i == 0 and at_name and not s.startswith("@"):
                    step["text"] = f"@{at_name} {s}"
                row["steps"].append(step)
            else:
                step = {
                    "kind": s.get("kind", "text"),
                    "text": s.get("text", ""),
                    "file": s.get("file"),
                    "status": "pending",
                }
                if (
                    step["kind"] == "text"
                    and conversation_type == "group"
                    and i == 0
                    and at_name
                    and step["text"]
                    and not step["text"].startswith("@")
                ):
                    step["text"] = f"@{at_name} {step['text']}"
                row["steps"].append(step)
        self.rows.append(row)
        self.prune()
        self.json.save()
        return row

    def prune(self) -> None:
        now = time.time()
        keep = []
        for row in self.rows:
            done = all(s.get("status") in ("confirmed", "acknowledged") for s in row["steps"])
            if done and now - row["created_at"] > 7 * 86400:
                continue
            keep.append(row)
        self.rows[:] = keep[-80:]

    def save(self) -> None:
        self.json.save()

    def get(self, row_id: str) -> dict | None:
        for row in self.rows:
            if row["id"] == row_id:
                return row
        return None

    def recent_text(self, channel, chat_id, limit=6) -> list[dict]:
        out = []
        for row in reversed(self.rows):
            if row["channel"] != channel or row["chat_id"] != chat_id:
                continue
            for s in row["steps"]:
                if s.get("status") == "confirmed" and s.get("kind") == "text":
                    out.append({"role": "assistant", "text": s["text"], "at": row["created_at"]})
            if len(out) >= limit:
                break
        return list(reversed(out[:limit]))
