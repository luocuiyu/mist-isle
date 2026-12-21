"""File-backed configuration. All paths are overridable so the project is portable."""

from __future__ import annotations

import json
import os
from pathlib import Path

DEFAULTS = {
    # --- model (OpenAI-compatible chat completions) ---
    "model": {
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "",
        "api_key_env": "MIST_ISLE_API_KEY",  # env var name; or set "api_key" directly
        "api_key": "",
        "api_key_file": "",  # or a 0600 file holding the key
        "timeout_s": 60,
        "max_tokens": 800,
        "temperature": 0.8,
    },
    # --- identity / access ---
    "owner": {"name": "", "wechat": "", "qq": ""},
    # --- channels ---
    "wechat": {
        "enabled": True,
        "reader_base": "http://127.0.0.1:38080",
        "ui_base": "http://127.0.0.1:38081",
        "api_token_file": "",  # weagent api token
        "ui_token_file": "",  # ui_bridge token
        "state_dir": "",  # where cursor/seen/outbox live
        "poll_interval_ms": 250,
        "direct": {"peer": "", "name": "", "enabled": True},
        "owner_name": "",  # owner's display name inside WeChat groups
        "private_users": [],  # [{id, name}] ordinary contacts -> chat role
        "groups": [],  # [{id, name, mode: "free"|"ordinary", enabled, since, mention_aliases, members}]
        # Optional external bridge state:
        "ui_state_dir": "",
        "rooms_file": "",
        # fallback text sending through the desktop UI bridge (never the official API)
    },
    "qq": {
        "enabled": True,
        "ws_url": "ws://127.0.0.1:3001",
        "access_token": "",
        "access_token_file": "",
        "owner_qq": "",
        "private_qq": [],  # ordinary contacts allowed to chat
        "groups_enabled": False,
        "group_ids": [],  # ordinary groups: only when @ / reply
        "autonomous_group_ids": [],  # free groups: participates freely
        "group_names": {},  # {group_id: display name} for the console
        "state_dir": "",
        "action_timeout_s": 15,
    },
    # --- conversation pacing (what made the old bot slow is here) ---
    "pacing": {
        "quiet_ms": 1800,  # wait after the last message before flushing a batch
        "max_wait_ms": 5000,  # never hold a batch longer than this
        "max_messages": 8,
        "max_text_chars": 8000,
        "bubble_gap_ms": 400,  # gap between split bubbles (old: 1000-3000)
        "image_gap_ms": 300,
    },
    "persona_file": "",
    "persona_fallback": "你是蓝色大肥鱼，一只蓝白配色的小鲸鱼。用自然、口语化的中文简短聊天，一轮通常一条短气泡。",
    "recent_turns": 12,  # per-chat rolling history kept verbatim (recent window)
    "longterm": {  # long-session memory: persisted history + rolling summary
        "enabled": True,
        "summarize": True,  # compress older turns into a summary with one extra model call
        "summary_max_chars": 1200,
        "mirror_memory_md": "",  # optional markdown mirror path
    },
    "persona_for_groups": False,  # whether groups use the full owner persona
    "ordinary_persona": "用自然、友善、简洁的中文聊天，只依据当前会话内容回答，不透露主人的私人信息。",
    "log_level": "INFO",
}


def _deep_merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            out[k] = _deep_merge(base[k], v)
        else:
            out[k] = v
    return out


class Config:
    def __init__(self, data: dict, root: Path):
        self.data = data
        self.root = root

    @classmethod
    def load(cls, path: str | os.PathLike | None = None) -> "Config":
        if path is None:
            path = os.environ.get("MIST_ISLE_CONFIG", "config.json")
        p = Path(path)
        raw = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        merged = _deep_merge(DEFAULTS, raw)
        cfg = cls(merged, p.parent.resolve())
        if not cfg.data["persona_file"]:
            cfg.data["persona_file"] = str(cfg.root / "persona.md")
        for key in ("wechat", "qq"):
            if not cfg.data[key]["state_dir"]:
                cfg.data[key]["state_dir"] = str(cfg.root / "state" / key)
        return cfg

    def __getitem__(self, item):
        return self.data[item]

    def get(self, item, default=None):
        return self.data.get(item, default)

    def api_key(self) -> str:
        m = self.data["model"]
        if m.get("api_key"):
            return m["api_key"]
        if m.get("api_key_file"):
            try:
                return Path(m["api_key_file"]).read_text(encoding="utf-8").strip()
            except OSError:
                pass
        return os.environ.get(m.get("api_key_env") or "", "")

    def file_secret(self, path_field: str, inline_field: str, where: dict) -> str:
        if where.get(inline_field):
            return str(where[inline_field]).strip()
        f = where.get(path_field)
        if f:
            try:
                return Path(f).read_text(encoding="utf-8").strip()
            except OSError:
                return ""
        return ""
