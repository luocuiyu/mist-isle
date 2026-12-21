"""Structured messages shared by every adapter and the responder."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field


@dataclass
class Inbound:
    channel: str  # "wechat" | "qq"
    account_id: str  # bot's own id on that channel
    conversation_type: str  # "direct" | "group"
    chat_id: str  # room id / user id / group id
    sender_id: str
    text: str
    msg_id: str
    ts: float = field(default_factory=time.time)
    chat_name: str = ""
    sender_name: str = ""
    parts: list[dict] = field(default_factory=list)  # raw parts for images/voice/reply
    group_mode: str | None = None  # "free" | "ordinary" for groups
    addressed: bool = True
    role: str = "owner"  # "owner" | "chat" | "member"
    quoted_bot: bool = False
    received_at: float = field(default_factory=time.time)


@dataclass
class OutboundStep:
    kind: str  # "text" | "image"
    text: str = ""
    file: str | None = None  # local image path for kind == "image"
    status: str = "pending"  # pending -> sending -> confirmed | uncertain | failed
    at: float | None = None
    receipt: str | None = None
    error: str | None = None

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items()}


@dataclass
class Outbound:
    channel: str
    chat_id: str
    chat_name: str
    account_id: str
    steps: list[OutboundStep]
    reply_to: list[str] = field(default_factory=list)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    created_at: float = field(default_factory=time.time)
