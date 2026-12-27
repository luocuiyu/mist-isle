"""Conservative topic checks on one observed preview. No history lookup or model call."""
import re
import unicodedata

QUOTE = re.compile(r"(?:^|\n)引用 (.+?) 的消息\s*[:：]\s*(.*)", re.S)


def body(text):
    return QUOTE.split(text, maxsplit=1)[0].strip()


# Match a complete retraction, never a substring of a new question or quoted text.
_RESOLVED = r"(?:弄好|搞定|解决|修好|找到答案|知道答案)"
_RETRACT = re.compile(
    r"(?:好吧|算了|没事了)?(?:我|我自己|这个问题|这个|刚才那个|问题)?"
    r"(?:算了|没事了|先不问了|不问了|先不聊了|不用了|不需要了|不用管了|"
    rf"不用答了|别答了|换个话题|已经?{_RESOLVED}了?|(?:自己)?{_RESOLVED}了)"
    r"(?:啦|哈|吧|啊)?(?:多谢|谢谢你?|谢啦)?"
)
_CLARIFY = re.compile(r"^(?:补充一下|补充[：:]|更正一下|更正[：:]|我说错了|我指的是|我的意思是|准确地说)")
_STOP_WORDS = frozenset("这个 那个 一下 今天 明天 昨天 怎么 为什 可以 什么 还是 不是 一个 有没 没有 我的 你的 "
                        "the and for this that with".split())


def _recent(pending, now):
    if now is None:
        now = pending.get("created", 0)
    for item in pending.get("events", []):
        if item.get("sender") not in (None, "", "unknown") and 0 <= now - item["ts"] <= 15:
            yield item


def remaining(pending, sender, now=None):
    """Keep each other speaker's latest question, in chronological order."""
    keep = {}
    for item in _recent(pending, now):
        who = item["sender"]
        if who != sender:
            keep.pop(who, None)
            keep[who] = item
    return list(keep.values())[-6:]


def withdrawn(pending, sender, text, actor="Muse", now=None):
    if not pending or not sender or sender == "unknown":
        return False
    if sender != pending.get("sender") and not any(i["sender"] == sender for i in _recent(pending, now)):
        return False
    return retraction(text, actor)


def retraction(text, actor):
    main = unicodedata.normalize("NFKC", body(text)).strip()
    main = re.sub(r"^@?" + re.escape(actor) + r"(?=[\s,。!:、])", "", main, count=1)
    main = re.sub(r"[\s,。.!~、]+", "", main)
    return bool(_RETRACT.fullmatch(main))


def clarification(text):
    return bool(_CLARIFY.match(body(text)))


def _terms(text):
    # Bound work even if a desktop control reports the entire chat as a preview.
    text = unicodedata.normalize("NFKC", body(text[:512])).casefold()
    text = re.sub(r"@[^\s,。!?、:]+", " ", text)
    terms = set()
    for word in re.findall(r"[\u3400-\u9fff]+|[a-z][a-z0-9_-]{2,}", text):
        if word.isascii():
            terms.add(word)
        else:
            terms.update(word[i:i+2] for i in range(len(word)-1))
    return terms - _STOP_WORDS


def distance(pending, sender, text, delta):
    """Count unrelated messages. An unread jump only exposes its last line."""
    steps = max(1, delta)
    if sender and sender != "unknown":
        common = _terms(pending["trigger"]["text"]) & _terms(text)
        same = pending.get("sender") == sender
        if (same and (clarification(text) or common)) or len(common) >= 2:
            steps -= 1
    # Related activity can neither reset previous drift nor extend event lifetime.
    return pending.get("behind", 0) + steps


# Only respond to short questions addressed to the group. This is not a timer.
INVITE_INTERVAL = 30 * 60
_OPEN_QUESTION = re.compile(
    r"^(?:请问|想问问|想问一下|问问|问一下)?"
    r"(?:(?:大家|各位|大伙儿?|群友们|朋友们)[,、\s]*"
    r"(?:怎么看|觉得|认为|有(?:没有|什么|啥)|推荐|更喜欢|都(?:怎么|用|看))"
    r"|(?:群里)?(?:有谁|有没有人|有人)(?:知道|推荐|试过|用过|去过|看过))"
)
_SKIP = re.compile(
    r"@|引用 |拍了拍|撤回|不要回|不[必用]回|别回|停止回复|"
    r"帮我|帮忙|执行|运行|脚本|安装|下载|上传|转发|发给|删除|发消息|通知|记住|忘掉|"
    r"私聊|私信|密码|验证码|密钥|令牌|token|账号|账户|登录|身份证|卡号|转账|借钱|"
    r"红包|付款|电话|手机号|住址|病历|二维码|https?://|\d{5,}", re.I
)


def invited(st, chat, who, text, now, actor, enabled_groups):
    """Opt-in low-priority group chat only. The caller reserves last_invite_at."""
    if not isinstance(enabled_groups, list) or chat not in enabled_groups:
        return False
    if not who or who in ("unknown", actor) or not 5 <= len(text) <= 100:
        return False
    if any(st.get(key) for key in ("muted", "pending", "recovery", "sending")):
        return False
    if "last_invite_at" in st and now - st["last_invite_at"] < INVITE_INTERVAL:
        return False
    if st.get("last_self_send") and now - st["last_self_send"]["ts"] < 120:
        return False
    if st.get("mention_ctx") and now - st["mention_ctx"]["at_ts"] <= 15:
        return False
    main = unicodedata.normalize("NFKC", text).strip()
    return bool(main.endswith(("?", "吗", "么", "呢", "嘛"))
                and "\n" not in main and not _SKIP.search(main) and _OPEN_QUESTION.match(main))
