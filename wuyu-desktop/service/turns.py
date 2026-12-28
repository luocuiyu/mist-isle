"""Independent group turns. Access only while holding the poll transaction."""
import re
import secrets
import group_trigger as engine
import topic

STOP = re.compile(r"^(?:(?:请|先|你|你先|请你)\s*)?(?:不要回复|别回复|不要回了|别回了|不用回复|停止回复|别回|不必回复)(?:我|了|啦|了啊)?$")
TRIM = " \t\r\n。，,！!：:~"
LIMIT = 64
ACK_AFTER = 7
ACK_UNTIL = 15


def can_ack(st, p, cfg, chat, now):
    """Only an isolated, unchanged group mention can take the local route."""
    groups = cfg.get("quick_ack_groups")
    if not (isinstance(groups,list) and chat in groups and p and p.get("ping")
            and p.get("issued") and p.get("role")=="group" and p.get("channel")=="A"
            and p.get("operation")=="ask" and not p.get("continuous")
            and len(p.get("events",[]))==1 and not p.get("supersedes")
            and not st.get("recovery") and not st.get("waiting") and not st.get("muted")
            and ACK_AFTER <= now-p["created"] < ACK_UNTIL
            and 0 <= now-p["message_time_bound"] < ACK_UNTIL):
        return False
    who, text = engine.preview_parts(st["snapshot"]["preview"].strip())
    return (known(who) and who==p.get("sender")==p["trigger"]["sender"]
            and text==p["trigger"]["text"] and engine.MENTION.fullmatch(text) is not None)


def reply_mode(p, role):
    """A hint for the host, never permission to send a canned answer."""
    if (role=="group" and p.get("channel")=="A" and known(p.get("sender"))
            and not p.get("continuous") and p.get("operation")=="ask"
            and not p.get("media") and len(p["events"])==1):
        text=p["trigger"]["text"]
        if engine.MENTION.fullmatch(text):
            return "ping"
        if engine.MENTION.match(text) and re.fullmatch(
                r"(?:你好|您好|嗨|哈喽|早|早安|早上好|下午好|晚上好|晚安|在吗|在不在|谢谢|辛苦了)[啊呀嘛啦？?！!。~～]*", main(text)):
            return "greeting"
    return "normal"


def all_pending(st):
    # The newest item stays at the legacy path so old one-turn files resume.
    return ([st["pending"]] if st.get("pending") else []) + st.get("waiting", [])


def outstanding(st):
    """File work lives outside the conversational queue and is never promoted into it."""
    return all_pending(st) + list(st.get("file_jobs",{}).values())


def find(st, fp):
    if fp is None:
        return st.get("pending")
    if isinstance(fp,str) and fp in st.get("file_jobs",{}):
        return st["file_jobs"][fp]
    return next((p for p in all_pending(st) if p.get("event_id")==fp), None)


def remove(st, p):
    jobs=st.get("file_jobs",{})
    if jobs.get(p.get("event_id")) is p:
        jobs.pop(p["event_id"])
        if not jobs:
            st.pop("file_jobs",None)
        return
    items = [other for other in all_pending(st) if other is not p]
    st.pop("pending", None)
    st.pop("waiting", None)
    if items:
        st["pending"] = items[0]
    if len(items)>1:
        st["waiting"] = items[1:]


def push(st, p):
    if st.get("pending"):
        st["waiting"] = all_pending(st)
    st["pending"] = p


def migrate(st, now):
    cont = st.pop("continuous", None)
    sessions = st.get("sessions", {})
    if isinstance(cont, dict) and cont.get("sender"):
        sessions[cont["sender"]] = cont.get("until", 0)
    sessions = {k:v for k,v in sessions.items() if v>now}
    if sessions:
        st["sessions"] = sessions
    else:
        st.pop("sessions", None)
    if st.get("mentions"):
        st["mentions"] = {k:v for k,v in st["mentions"].items()
                          if 0 <= now-v["at_ts"] <= engine.WINDOW}


def main(text):
    return engine.MENTION.sub("",engine.body(text)).strip(TRIM)


def bare(text):
    return engine.mention(text) and not main(text) and not engine.QUOTE.search(text)


def stop(text):
    return bool(STOP.fullmatch(main(text)))


def known(who):
    return isinstance(who,str) and who.strip().casefold() not in ("","unknown","所有人","全体成员","all")


def answerable(st, who):
    return next((p for p in all_pending(st) if known(who) and p.get("sender")==who
                 and p.get("channel")=="A"), None)


def decide(st, who, text, now, actor):
    """Classify without assigning an unattributed bubble to another speaker."""
    explicit = engine.mention(text)
    named = who and who == engine.OWNER and engine.NAME.search(engine.body(text))
    tapped = engine.PAT.search(engine.body(text))
    command = main(text)
    if named:
        command = engine.NAME.sub("",command).strip(TRIM)
    active = known(who) and st.get("sessions", {}).get(who,0)>now
    previous = answerable(st, who)
    mention = st.get("mentions",{}).get(who)
    if STOP.fullmatch(command) or (active and command in ("停","停止")):
        return "mute", previous
    if known(who) and command in engine.CONT_STOP and (active or explicit or named):
        return "close", previous
    if (explicit or named) and command in engine.CONT_START and known(who):
        return "open", None
    if previous and topic.retraction(text, actor):
        return "withdraw", previous
    if explicit or named or tapped:
        if tapped and previous and now-previous["created"]<=engine.WINDOW:
            return "nudge", previous
        if previous:
            # A new, complete question does not invalidate an older distinct
            # question. Immediate fragments, corrections and nudges can revise it.
            old = previous["trigger"]["text"]
            same = main(old) == command
            if not (same or bare(old) or engine.PAT.search(old) or
                    topic.clarification(command) or
                    (not previous.get("issued") and not engine.DIRECT.search(main(old))
                     and not engine.DIRECT.search(command))):
                previous = None
        return "ask", previous
    if not known(who) or not command or re.match(r"^[@＠]",command):
        return "ignore", None
    if active:
        related = previous and previous.get("continuous") and now-previous["created"]<=engine.WINDOW
        if related and previous.get("operation")=="open" and previous.get("issued"):
            related = False
        if (related and previous.get("issued") and engine.DIRECT.search(command)
                and engine.DIRECT.search(main(previous["trigger"]["text"]))
                and not topic.clarification(command)):
            related = False
        return "continue", previous if related else None
    if not mention or not 0<=now-mention["at_ts"]<=engine.WINDOW:
        return "ignore", None
    if previous and previous.get("thread_id")!=mention["thread_id"]:
        return "ignore", None
    if not previous and (not mention.get("answered") or mention.get("used")):
        return "ignore", None
    if command in engine.IMAGE:
        return ("media",previous) if previous or bare(mention["trigger"]["text"]) else ("ignore",None)
    if (bare(mention["trigger"]["text"]) or engine.DIRECT.search(command)
            or topic.clarification(command) or (previous and previous.get("media"))
            or (previous and now-previous["created"]<2.5 and not previous.get("issued"))):
        return "follow", previous
    return "ignore", None


def build(st, chat, who, text, now, action, previous):
    """New immutable revision, preserving only this speaker's ordered fragments."""
    sender = who or "unknown"
    history = list((previous or {}).get("events", []))
    follow = action in ("media","follow")
    if follow and not previous:
        history = [st["mentions"][who]["trigger"]]
    history = [e for e in history if e.get("sender")==sender]
    item = dict(text=text, sender=sender, ts=now, source="A",
                fp=engine.fingerprint(chat,text,sender),
                priority=10 if who and who==engine.OWNER else 9)
    thread = (st["mentions"][who]["thread_id"] if follow else
              (previous or {}).get("thread_id") or secrets.token_hex(12))
    if action=="open":
        st.setdefault("sessions",{})[who] = now+engine.CONTINUOUS
    active = st.get("sessions",{}).get(who,0)>now
    trigger = (st["mentions"][who]["trigger"] if follow else item)
    p = dict(thread_id=thread, sender=sender, channel="A", trigger=trigger,
             events=(history+[item])[-16:], priority=item["priority"],
             reply_input=engine.reply_input(text), continuous=active,
             continuous_stop=action=="close", operation=action)
    if text in engine.IMAGE or (previous and previous.get("media") and (follow or action=="continue")):
        p["media"]=True
    if follow:
        p.update(latest_related_content=text,followup=dict(sender=sender, content=text, t=now))
        if action=="follow":
            st["mentions"][who]["used"]=True
        else:
            st["mentions"][who]["media"]=True
    if follow and st["mentions"][who].get("media"):
        p["media"]=True
    elif action in ("ask","open") and known(who) and engine.mention(text):
        st.setdefault("mentions",{})[who]=dict(sender=who,thread_id=thread,
                trigger=item,at_ts=now,used=False)
    if text in engine.IMAGE or (p.get("media") and re.search(r"图片|长得|照片|这张|图中|看图|好看",text)):
        p["reply_input"]=dict(action="clarify",text="我看不清这张图，能用文字描述一下吗？")
    return p
