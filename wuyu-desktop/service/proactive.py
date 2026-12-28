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
