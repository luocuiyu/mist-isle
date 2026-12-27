"""Muse group decision engine. No desktop, network or message sending."""
import hashlib
import re
import topic

def configure(account="Muse", owner=""):
    """Configure local display names. A group nickname is never an authorization token."""
    global MENTION, PAT, NAME, OWNER
    if not isinstance(account, str) or not account.strip():
        raise ValueError("config.json: account must be a non-empty nickname")
    escaped = re.escape(account.strip())
    MENTION = re.compile(r"[@＠]" + escaped + r"(?=$|[\s，。！？、：；,.!?:;])")
    PAT = re.compile(r'拍了拍\s*["“]' + escaped + r'["”]')
    NAME = re.compile("^" + escaped + r"(?:$|[，,：:\s])")
    OWNER = (owner or "").strip()


configure()
QUOTE = topic.QUOTE
DIRECT = re.compile(r"回答我|在吗|[?？]$|(?:吗|么|呢|嘛|怎么样|如何|多少|为什么|咋办|怎么看)[呀啊啦。！! ]*$|你觉得|能不能|可不可以")
WINDOW, COOLDOWN, TTL = 15, 8, 3600
CONTINUOUS = 300
CONT_START = {"开启连续对话", "开始连续对话", "连续对话开启"}
CONT_STOP = {"停止连续对话", "关闭连续对话", "结束连续对话"}
IMAGE = {"[图片]", "【图片】", "[照片]", "[图片消息]"}


def preview_parts(value):
    """Use the sender prefix only. Never infer an author from a quote or @."""
    tapped = re.fullmatch(r'["“]([^"”\n]{1,64})["”]\s*拍了拍\s*["“][^"”\n]+["”].*', value)
    if tapped:
        return tapped[1], value
    parts = re.split("[:：]", value, maxsplit=1)
    if len(parts) == 2:
        sender = parts[0].strip()
        clock = re.search(r"\d$", sender) and re.match(r"\d\d(?:\D|$)", parts[1])
        if 0 < len(sender) <= 64 and not clock and not re.search(r"[@＠\r\n]|^引用 |^\[", sender):
            return sender, parts[1].strip()
    return "", value.strip()


def join_pages(older, newer):
    """Match only a contiguous boundary. Do not guess across identical screens."""
    for k in range(min(len(older), len(newer)), 1, -1):
        if older[-k:] == newer[:k] and len(set(newer[:k])) > 1:
            return older[:-k] + newer
    return newer


body = topic.body


def mention(text):
    main = body(text)
    return bool(MENTION.search(main) and not re.search(r"撤回了一条消息|拍了拍", main))


def reply_input(text):
    quoted = QUOTE.search(text)
    if not quoted:
        return {"action": "generate", "body": text}
    author, original = quoted.groups()
    if original.strip() in {"图片", "[图片]", "图片占位", "【图片】"}:
        return {"action": "clarify", "text": "我看不到引用的图片，能重发一下或用文字说明吗？"}
    return {"action": "generate", "body": body(text), "quote_author": author,
            "quote": original.strip()}


def fingerprint(chat, text, sender=""):
    return hashlib.sha1(("\0".join((chat, sender, text.strip()))).encode()).hexdigest()


def self_recent(state, text, now):
    item = state.get("last_self_send") or {}
    return item.get("content") == text and 0 <= now - item["ts"] <= 2


def merge(state, trigger):
    """Merge a single turn. Production isolates independent turns before merging."""
    now, priority = trigger["ts"], trigger["priority"]
    slot = state.setdefault("pending", {})
    slot["events"] = (slot.get("events", []) + [trigger])[-50:]
    if priority < 9:
        slot["ordinary_due"] = max(now + 1.5, state.get("cooldown_until", 0))
    if slot.get("priority", 0) > priority and not (
            trigger["source"] in ("A", "B") and slot.get("followup")):
        return
    for field in ("followup", "latest_related_content", "channel_b_confirmed", "context_msgs"):
        slot.pop(field, None)
    due = now + .3 if priority >= 9 else slot["ordinary_due"]
    slot.update(trigger=trigger, channel=trigger["source"], priority=priority,
                sender=trigger["sender"], due_at=due, reply_input=reply_input(trigger["text"]))


def complete(state, now, sent_text=None):
    """Call only after a confirmed send, or on a copy for a dry-run simulation."""
    slot = state["pending"]
    if now < slot["due_at"]:
        return False
    state["cooldown_until"] = now + COOLDOWN
    if sent_text is not None:
        state["last_self_send"] = {"content": sent_text, "ts": now}
    ordinary = [e for e in slot["events"] if e["priority"] < 9]
    del state["pending"]
    if slot["priority"] >= 9 and ordinary:
        for event in ordinary:
            merge(state, event)
        state["pending"]["due_at"] = state["pending"]["ordinary_due"] = now + COOLDOWN
    return True


def follow(state, ev, adjacent=False):
    ctx = state.get("mention_ctx")
    slot = state.get("pending")
    if not ctx or ctx["used"] or not slot or slot["trigger"]["fp"] != ctx["trigger"]["fp"]:
        return False
    dt = ev["t"] - ctx["at_ts"]
    if not (0 < dt <= WINDOW or (adjacent and dt == 0)):
        return False
    if not ev["sender"] or ev["sender"] != ctx["sender"] or ctx["sender"] == "unknown":
        return False
    content = body(ev["content"])
    if ev.get("handled") or mention(ev["content"]) or not (
            DIRECT.search(content) or topic.clarification(content)):
        return False
    ctx["used"] = ev["handled"] = True
    item = dict(ev, inferred=ctx.get("inferred", False))
    slot.update(followup=item, latest_related_content=ev["content"],
                priority=max(10, slot["priority"]), due_at=ev["t"] + .3,
                reply_input=reply_input(ev["content"]))
    return True


def install(state, trigger, inferred=False):
    state["muted"] = False
    merge(state, trigger)
    if mention(trigger["text"]):
        state["mention_ctx"] = dict(sender=trigger["sender"], source=trigger["source"],
                                    at_ts=trigger["ts"], used=False, trigger=trigger,
                                    inferred=inferred)
        for event in state.get("recent", []):
            if follow(state, event, adjacent=inferred):
                break


def scan(state, chat, cur, now, read):
    """Process one observed list row. read(n) returns chronological bubbles or raises."""
    result = {"reads": [], "triggered": False}
    if cur.get("preview") is None:
        return result
    old = state.get("snapshot")
    state.update(snapshot=cur.copy(), scanned_at=now)
    # Production expiry belongs to dispatch.expire(), including version invalidation.
    if old is None:
        return result
    delta = cur["unread"] - old["unread"]
    rising = cur["tagged"] and not old["tagged"]
    if not cur["tagged"]:
        state["flag_consumed"] = False
    if cur["preview"] == old["preview"] and delta <= 0 and not rising:
        return result
    sender, text = preview_parts(cur["preview"])
    ev = dict(chat=chat, sender=sender, content=text, t=now, unread=cur["unread"],
              at=cur["tagged"], unread_delta=delta)
    result["preview"] = ev
    if self_recent(state, text, now):
        ev["self"] = True
        return result
    state["recent"] = [e for e in state.get("recent", [])
                       if 0 <= now - e["t"] <= WINDOW][-63:] + [ev]
    done = state["processed"] = {k: v for k, v in state.get("processed", {}).items()
                                 if 0 <= now - v < TTL}
    # A fresh burst can bury another mention even if an earlier badge is sticky.
    tagged = cur["tagged"] and (not state.get("flag_consumed") or delta > 6)
    explicit = mention(text)
    named = bool(OWNER and sender == OWNER and NAME.search(body(text)))
    tapped = PAT.search(body(text))
    key = fingerprint(chat, text)
    if explicit or named or (tapped and not state.get("muted")):
        ev["handled"] = True
        install(state, dict(text=text, fp=key, sender=sender, source="A", ts=now,
                            priority=10 if named else 9))
        done[key] = now
        result["triggered"] = True
    if explicit or tagged or delta > 1:
        def fetch(n):
            result["reads"].append(n)
            return [s.strip() for s in read(n)[-n:] if s.strip()]

        msgs = fetch(6)
        if tagged and not explicit and not any(mention(s) and fingerprint(chat, s) not in done
                                               for s in msgs):
            msgs = fetch(20)
            result["scroll_failed"] = len(msgs) < 20 and not any(
                mention(s) and fingerprint(chat, s) not in done for s in msgs)
        if cur["tagged"]:
            state["flag_consumed"] = True
        result["msgs"] = msgs
        hits = []
        for idx, msg in enumerate(msgs):
            if not mention(msg):
                continue
            fp = fingerprint(chat, msg)
            # Unread growth bounds the new tail. Old messages may reappear
            # after scrolling back or when the one-hour fingerprint TTL expires.
            if fp not in done and (delta <= 0 or idx >= len(msgs) - delta or rising):
                hits.append((idx, msg, fp))
                done[fp] = now
        result["hits"] = [i for i, _, _ in hits]
        if explicit:
            slot = state["pending"]
            slot.update(context_msgs=msgs, channel_b_confirmed=text in msgs)
        elif hits and not ev.get("handled"):
            idx, msg, fp = hits[-1]
            # Adjacency is not proof of authorship.
            install(state, dict(text=msg, fp=fp, sender="unknown", source="B", ts=now, priority=9))
            state["pending"]["context_msgs"] = msgs
            result["triggered"] = True
    if not ev.get("handled") and follow(state, ev):
        result["triggered"] = True
    return result
