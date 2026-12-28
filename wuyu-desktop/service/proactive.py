"""Resolve an explicit owner request into one unambiguous group and exact text."""
import re


def instruction(text, groups):
    """No implicit 'last group', quote recovery, commands from context or guessed payload."""
    if not isinstance(text, str) or len(text) > 2048 or any(c in text for c in "\r\n\0"):
        return None
    text = text.strip()
    if (text.endswith(("…", "...")) or re.search(r"(?:取消|不要发|别发|先不发|不用发|撤回)", text)):
        return None
    matches = []
    for chat, role in groups.items():
        if role != "group" or not chat:
            continue
        name = re.escape(chat)
        target = rf"(?:「{name}」|“{name}”|{name})" + ("" if chat.endswith("群") else "群?") + "里?"
        match = re.fullmatch(
            rf"(?:请|麻烦)?(?:你)?(?:帮我)?(?:去|到|在|往|向|给)\s*{target}\s*"
            r"(?:(?:发送|发|说|通知)(?:一条)?(?:消息|文字)?(?:给大家)?\s*[:：]\s*(?P<body>.+)"
            r"|(?P<goodnight>(?:冒个泡[，,]\s*)?(?:跟大家|和大家|给大家)?(?:道|说|发)(?:一?声|个|一?句)?晚安[啊呀啦~～。！!]*)"
            r"|(?P<hello>冒个泡|打个招呼)[。！!]?)", text)
        if not match:
            continue
        body = match["body"]
        if body:
            parts = [s.strip() for s in body.split("||")]
            if not 1 <= len(parts) <= 4 or not all(parts):
                return None
        else:
            parts = ["大家晚安" if match["goodnight"] else "大家好呀"]
        matches.append(dict(chat=chat, reply=parts[0], then=parts[1:]))
    return matches[0] if len(matches) == 1 else None


def private_instruction(text, cfg):
    """Match the entire listed name. Never use nickname search or the last chat."""
    if (cfg.get("owner_proactive_private") is not True or not isinstance(text,str)
            or not 1 <= len(text) <= 2048 or any(c in text for c in "\r\n\0")
            or text.endswith(("…","...")) or re.search("取消|别发|不要发|先不发|不用发|撤回", text)):
        return None
    matches = []
    for chat, role in cfg.get("roles",{}).items():
        if (not chat or role not in ("trusted","ordinary") or chat == cfg.get("owner")
                or chat in cfg.get("groups",{})):
            continue
        name = re.escape(chat)
        target = rf"(?:「{name}」|“{name}”|{name})"
        prefix = r"(?:请|麻烦)?(?:你)?(?:帮我)?(?:去)?"
        msg = re.fullmatch(prefix + rf"(?:给|私聊|告诉|通知)\s*{target}\s*"
                           r"(?:(?:发送|发|说)(?:一条)?(?:消息|文字)?)?\s*[:：]\s*(.+)",text)
        if msg:
            parts = [s.strip() for s in msg[1].split("||")]
            if not 1 <= len(parts) <= 4 or not all(parts):
                return None
            matches.append(dict(chat=chat,reply=parts[0],then=parts[1:]))
        elif re.fullmatch(prefix+rf"叫\s*{target}\s*起床[啦啊呀！!。]*",text):
            matches.append(dict(chat=chat,reply="起床啦",then=[]))
    return matches[0] if len(matches)==1 else None


def plan_for(p, cfg):
    """Return an exact plan plus the consecutive owner bubbles required to authorize it."""
    if cfg.get("owner_proactive") is not True or p.get("relay_notice"):
        return None
    text = p["trigger"]["text"]
    groups = cfg.get("groups",{})
    group = instruction(text,groups)
    private = private_instruction(text,cfg)
    if group or private:
        if group and private:
            return None
        return (group or private), [text]
    # One precise amendment to the wake-up request. The person and first
    # line must be in this same still-pending turn, never in memory/history.
    events = p.get("events",[])
    if len(events)!=2 or cfg.get("owner_proactive_private") is not True:
        return None
    first, last = events
    if (any(m.get("sender") != cfg.get("owner") or m.get("source")!="A" for m in events)
            or last.get("text") != text or not 0<=last["ts"]-first["ts"]<=25
            or not re.fullmatch(r".*起床[啦啊呀！!。]*",first["text"])
            or re.search(r"[:：]",first["text"])):
        return None
    base = private_instruction(first["text"],cfg)
    more = re.fullmatch(r"(?:再|顺便)?(?:叫|告诉|提醒)([他她])([^：:\r\n\0]{1,120})", text)
    if (not base or base["reply"]!="起床啦" or not more or not more[2].strip()
            or text.endswith(("…","...")) or re.search(r"取消|撤回|别发|不要发|不用发|先不发|[|@＠]",text)):
        return None
    base["then"] = [more[2].strip()]
    return base, [first["text"],text]


def offer(item, p, cfg):
    if p.get("relay_notice"):
        item["relay_notice"]=p["relay_notice"]
        item["delivery"]=("本轮本地代发未取得完整确认，不得重新代发。只向主人报告 relay_notice，"
                          "目标未确认时不能宣称送达，不得猜测结果或换工具重试。")
        return
    result = plan_for(p,cfg)
    if not result:
        return
    plan, _ = result
    key = "group_request" if plan["chat"] in cfg.get("groups",{}) else "private_request"
    item[key] = dict(plan, proactive=True, fp=item["trigger"]["fp"], expires_at=item["expires_at"])
    item["relay"] = dict(fp=item["trigger"]["fp"],expires_at=item["expires_at"])
    item["delivery"] = ("主人本轮明确代发才执行。核对目标和逐句内容，疑义先问。只调用一次 "
        "python3 -B ~/hooks/scripts/reply.py --relay，标准输入传事件中的 relay。"
        "内核验证全文，发送成功后才向主人回执。分开看 target 和 receipt，不补发。")


def local_allowed(cfg, plan):
    """Only a second, explicit list opts a recipient into processing without a model."""
    allowed = cfg.get("fast_relay_chats")
    return isinstance(allowed,list) and plan["chat"] in allowed


def recover_local(st, states, now):
    """A failed or lost local process can only return a notice to Muse, never a retry."""
    p = st.get("pending") or {}
    job = p.get("local_relay")
    if not job or now < job["until"] or st.get("sending"):
        return
    target = states.get(job["chat"],{})
    if target.get("sending",{}).get("auth_fp")==job["fp"]:
        return
    confirmed = any(r.get("auth_fp")==job["fp"] and r.get("status")=="confirmed"
                    for r in target.get("proactive_receipts",[]) if isinstance(r,dict))
    p["relay_notice"]="target_confirmed" if confirmed else "target_unconfirmed"
    p.pop("issued",None)
    p.pop("local_relay")
    p.pop("slow_logged",None)
