"""Long-session memory: persistent per-chat history + rolling summary.

Layout (under <root>/state/longterm/):
  sessions.json            {"version":1, "chats": {chat_key: ChatState}}
  chats/<sha1>.jsonl       append-only full transcript per chat (one JSON per line)
  summary.md               optional human-readable mirror (best effort)

A ChatState keeps:
  - summary:     text, the compressed memory of everything older than `recent`
  - recent:      list of {"role","text","at"} — the newest messages, sent verbatim
  - summarized_until: timestamp of the last message folded into `summary`
  - total:       number of messages ever seen in this chat

When len(recent) > 2*recent_turns the oldest half is compressed with one extra
model call into `summary` (rolling), so long conversations keep their gist
without blowing the token budget. Everything is best-effort: any storage error
is logged and the in-memory path keeps working.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path

log = logging.getLogger("mist_isle.longterm")


def _key_hash(chat_key: str) -> str:
    return hashlib.sha1(chat_key.encode("utf-8")).hexdigest()[:16]


class LongTermMemory:
    def __init__(
        self,
        root: str | os.PathLike,
        recent_turns: int = 12,
        summarize: bool = True,
        summary_max_chars: int = 1200,
        mirror_memory_md: str = "",
    ):
        self.dir = Path(root) / "state" / "longterm"
        self.chats_dir = self.dir / "chats"
        self.index_path = self.dir / "sessions.json"
        self.recent_turns = max(2, int(recent_turns))
        self.summarize = bool(summarize)
        self.summary_max_chars = int(summary_max_chars)
        self.mirror_memory_md = mirror_memory_md or ""
        self._lock = threading.RLock()
        self.chats: dict[str, dict] = {}
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            self.chats_dir.mkdir(parents=True, exist_ok=True)
            if self.index_path.exists():
                data = json.loads(self.index_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("chats"), dict):
                    self.chats = data["chats"]
        except Exception as e:  # noqa: BLE001
            log.warning("longterm: cannot load index (%s); starting empty", e)

    # ---------- persistence ----------
    def _save_index(self) -> None:
        try:
            tmp = self.index_path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps({"version": 1, "chats": self.chats}, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.index_path)
        except Exception as e:  # noqa: BLE001
            log.warning("longterm: cannot save index: %s", e)

    def _append_transcript(self, chat_key: str, role: str, text: str, at: float) -> None:
        try:
            p = self.chats_dir / f"{_key_hash(chat_key)}.jsonl"
            with open(p, "a", encoding="utf-8") as f:
                f.write(
                    json.dumps(
                        {"chat": chat_key, "role": role, "text": text, "at": at}, ensure_ascii=False
                    )
                    + "\n"
                )
            try:
                os.chmod(p, 0o600)
            except OSError:
                pass
        except Exception as e:  # noqa: BLE001
            log.warning("longterm: cannot append transcript: %s", e)

    def _mirror(self, chat_key: str, state: dict) -> None:
        """Optional: write the rolling summary into a markdown file."""
        if not self.mirror_memory_md:
            return
        try:
            p = Path(self.mirror_memory_md)
            p.parent.mkdir(parents=True, exist_ok=True)
            lines = ["<!-- mist_isle long-session mirror; auto-generated -->", ""]
            for k, st in sorted(self.chats.items()):
                if not st.get("summary"):
                    continue
                lines.append(f"## {k}")
                lines.append("")
                lines.append(st["summary"].strip())
                lines.append("")
            tmp = p.with_suffix(p.suffix + ".tmp")
            tmp.write_text("\n".join(lines), encoding="utf-8")
            os.replace(tmp, p)
        except Exception as e:  # noqa: BLE001
            log.debug("longterm: mirror failed: %s", e)

    # ---------- state ----------
    def state(self, chat_key: str) -> dict:
        with self._lock:
            st = self.chats.get(chat_key)
            if st is None:
                st = {"summary": "", "recent": [], "summarized_until": 0, "total": 0, "updated_at": 0}
                self.chats[chat_key] = st
            st.setdefault("recent", [])
            st.setdefault("summary", "")
            return st

    def recent(self, chat_key: str) -> list[dict]:
        with self._lock:
            return list(self.state(chat_key).get("recent", []))

    def summary(self, chat_key: str) -> str:
        with self._lock:
            return str(self.state(chat_key).get("summary") or "")

    def add(self, chat_key: str, role: str, text: str) -> None:
        at = time.time()
        with self._lock:
            st = self.state(chat_key)
            st["recent"].append({"role": role, "text": text, "at": at})
            st["total"] = int(st.get("total", 0)) + 1
            st["updated_at"] = at
            # hard cap so a summarizer outage cannot grow memory without bound
            cap = max(self.recent_turns * 3, 24)
            if len(st["recent"]) > cap:
                st["recent"] = st["recent"][-cap:]
            self._save_index()
            self._append_transcript(chat_key, role, text, at)

    def needs_summary(self, chat_key: str) -> bool:
        if not self.summarize:
            return False
        with self._lock:
            return len(self.state(chat_key).get("recent", [])) > self.recent_turns * 2

    def take_for_summary(self, chat_key: str) -> tuple[list[dict], str]:
        """Split off the oldest half of recent; caller must call apply_summary."""
        with self._lock:
            st = self.state(chat_key)
            recent = st["recent"]
            cut = len(recent) - self.recent_turns
            if cut <= 0:
                return [], st.get("summary", "")
            old = recent[:cut]
            return old, st.get("summary", "")

    def apply_summary(self, chat_key: str, old: list[dict], new_summary: str) -> None:
        with self._lock:
            st = self.state(chat_key)
            # drop exactly the messages we summarized (match by (role,text,at) prefix)
            ids = {(m["role"], m["text"], m["at"]) for m in old}
            st["recent"] = [m for m in st["recent"] if (m["role"], m["text"], m["at"]) not in ids]
            st["summary"] = new_summary[: self.summary_max_chars * 3]
            if old:
                st["summarized_until"] = old[-1].get("at", st.get("summarized_until", 0))
            st["updated_at"] = time.time()
            self._save_index()
            self._mirror(chat_key, st)

    def build_context(self, chat_key: str) -> str:
        s = self.summary(chat_key)
        if not s:
            return ""
        return "【更早对话的长期记忆摘要】\n" + s
