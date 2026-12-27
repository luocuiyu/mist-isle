"""VM side scheduling. Desktop calls never run while the state lock is held."""
import contextlib
import copy
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import sys
import time
import unicodedata

ROOT = Path(os.environ.get("WUYU_HOME") or Path(__file__).resolve().parents[1])
STATE = ROOT / "service/state"
CFG = Path(os.environ.get("WUYU_CONFIG") or ROOT / "config.json")
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT / "adapter"))
import group_trigger as engine
import topic
import chat_memory

STOP = re.compile(r"不要回复|别回复|不要回了|别回了|不用回复|停止回复")
UI = os.environ.get("WUYU_UI_LOCK", "/tmp/wuyu-ui.lock")
MAX_AGE = 120
DRIFT = 6
HOLD = 0.32
MAX_HOLD = 1.2


def config():
    cfg = json.loads(CFG.read_text(encoding="utf8"))
    engine.configure(cfg.get("account", "Muse"), cfg.get("owner", ""))
    roles = {**cfg.get("roles", {}), **cfg.get("groups", {})}
    return cfg, {c: r for c, r in roles.items() if r in ("group","owner","trusted","ordinary")}


def load(name, default):
    try:
        return json.loads((STATE / name).read_text(encoding="utf8"))
    except FileNotFoundError:
        return default


def save(name, obj):
    tmp = STATE / (name + "." + str(os.getpid()) + ".tmp")
    with tmp.open("w", encoding="utf8") as f:
        os.fchmod(f.fileno(), 0o600)
        json.dump(obj, f, ensure_ascii=False)
    tmp.replace(STATE / name)


def log(name, **entry):
    with (STATE / name).open("a", encoding="utf8") as f:
        f.write(json.dumps(dict(ts=time.time(), **entry), ensure_ascii=False) + "\n")


@contextlib.contextmanager
def lock(path, seconds):
    with open(path, "a") as f:
        end = time.monotonic() + seconds
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise TimeoutError("busy: " + Path(path).name)
                time.sleep(.015)
        yield


@contextlib.contextmanager
def ui_lock(seconds=4):
    fd = int(os.environ.get("WUYU_UI_LOCK_FD", "-1"))
    if fd >= 0 and os.path.samestat(os.fstat(fd), os.stat(UI)):
        yield
    else:
        with lock(UI, seconds):
            yield


@contextlib.contextmanager
def transaction(timeout=1):
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock(STATE / "poll.lock", timeout):
        states = load("engine_state.json", {})
        before = copy.deepcopy(states)
        cfg, roles = config()
        for c in list(states):
            if c not in roles:
                del states[c]
                continue
            allowed = cfg.get("participation_groups", [])
            p = states[c].get("pending") if isinstance(states[c], dict) else None
            if (isinstance(p,dict) and p.get("channel")=="ambient" and
                    (not isinstance(allowed,list) or c not in allowed)):
                cancel(states[c], time.time(), "participation_disabled")
        yield states, cfg, roles
        if states != before:
            save("engine_state.json", states)
            for key, name in [("pending","pending"), ("mention_ctx","mention_ctx"),
                              ("snapshot","snapshot"), ("processed","processed_at_fps")]:
                save(name + ".json", {c:s[key] for c,s in states.items()
                                     if isinstance(s,dict) and s.get(key)})


def normalize(text):
    return "".join(unicodedata.normalize("NFKC", text or "").replace("\u200b", "").split())


# The native sticker preview can differ between clients. Only claims from
# the sticker tool use aliases, never literal text messages with these words.
STICKER_PREVIEWS = ("[动画表情]", "[表情]")


def sticker_preview(text):
    # Linux WeChat first reports "[动画表情]", then "[动画表情] 收到".
    return any(text == marker or
               (text.startswith(marker + " ") and len(text) <= len(marker)+65
                and "\n" not in text and "\r" not in text)
               for marker in STICKER_PREVIEWS)


def echo(st, text, delta, now):
    if delta > 0:
        return False
    raw = (text or "").strip()
    text = normalize(text)
    for item in [st.get("sending"), st.get("last_self_send"), *st.get("echoes", [])]:
        if not item or not (0 <= now-item["ts"] <= item.get("ttl", 15)):
            continue
        if item.get("sticker") and sticker_preview(raw):
            return True
        sent = normalize(item["content"])
        lines = item["content"].splitlines()
        first_line = normalize(lines[0]) if len(lines)>1 else ""
        if (text == sent or (len(first_line)>=6 and text==first_line)
                or (len(text) >= 12 and text.endswith("...") and sent.startswith(text[:-3]))):
            return True
    return False


def cancel(st, now, reason):
    p = st.pop("pending", None)
    if p and p.get("issued"):
        st["require_fp_until"] = now + MAX_AGE
    st.pop("mention_ctx", None)
    st.pop("recovery", None)
    st["last_drop"] = reason


def latest_possible(row, now):
    """WeChat shows local HH:MM. Bound age by the END of the displayed minute."""
    label = row.get("clock_label", "")
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", label):
        return now
    h, m = map(int, label.split(":"))
    t = time.localtime(now)
    minutes = (t.tm_hour - h) * 60 + t.tm_min - m
    if minutes < 0:
        if t.tm_hour != 0 or h != 23:
            return now
        minutes += 1440
    return min(now, int(now) - t.tm_sec - minutes * 60 + 60)


def version(st, now, previous, role, observed=None):
    p = st["pending"]
    p["role"] = role
    p["event_id"] = secrets.token_hex(16)
    p["created"] = now
    p["message_time_bound"] = now if observed is None else observed
    p["behind"] = 0
    p.pop("issued", None)
    if previous.get("issued"):
        st["require_fp_until"] = now + MAX_AGE
        p["supersedes"] = previous.get("event_id")
    first = previous.get("burst_at", now) if not previous.get("issued") else now
    p["burst_at"] = first
    p["due_at"] = min(first + MAX_HOLD, now + (.15 if p.get("supersedes") else HOLD))
    st.pop("recovery", None)


def observe(st, chat, role, row, now, actor="Muse", participation_groups=None):
    """Fast path. Queue only missing group mentions for desktop recovery."""
    if row.get("preview") is None:
        return
    expire(st, now)
    old = st.get("snapshot")
    prev_time = st.get("scanned_at", now)
    if old is None:
        st.update(snapshot=row.copy(), scanned_at=now)
        return
    delta = row["unread"] - old["unread"]
    rising = row["tagged"] and not old["tagged"]
    changed = old["preview"] != row["preview"] or delta > 0
    if not changed and not rising:
        if old != row:
            st["snapshot"] = row.copy()
            if not row["tagged"]:
                st["flag_consumed"] = False
        return
    group = role == "group"
    parts = (re.split("[:：]", row["preview"], 1)
             if group and not sticker_preview(row["preview"]) else [row["preview"]])
    who = parts[0].strip() if len(parts)==2 else ""
    text = parts[-1].strip()
    if (not who or who == actor) and echo(st, text, delta, now):
        st.update(snapshot=row.copy(), scanned_at=now)
        log("delivery.jsonl", chat=chat, action="echo_filtered")
        return
    if changed and STOP.search(engine.body(text)):
        cancel(st, now, "muted")
        st.update(snapshot=row.copy(), scanned_at=now, muted=group)
        return
    observed = latest_possible(row, now)
    if now - observed >= MAX_AGE:
        cancel(st, now, "stale_preview")
        st.update(snapshot=row.copy(), scanned_at=now)
        log("delivery.jsonl", chat=chat, action="stale_preview")
        return
    if group and st.get("muted") and not engine.mention(text):
        st.update(snapshot=row.copy(), scanned_at=now)
        return
    previous = copy.deepcopy(st.get("pending", {}))
    if group and changed and previous.get("channel") == "ambient":
        cancel(st, now, "conversation_advanced")
        previous = {}
    if changed and previous and topic.withdrawn(previous, who if group else chat, text, actor, now):
        others = topic.remaining(previous, who, now) if group else []
        cancel(st, now, "withdrawn")
        st.update(snapshot=row.copy(), scanned_at=now)
        if others:
            for item in others:
                engine.merge(st, item)
            version(st, now, previous, role, previous.get("message_time_bound", previous["created"]))
        return
    if group:
        if changed and st.get("recovery"):
            job = st["recovery"]
            job["later"] = job.get("later",0) + max(1,delta)
            if job["later"] >= DRIFT:
                st.pop("recovery")
        # A quick confirmed answer may already have cleared its slot. Reopen
        # only for a verified, one-time follow-up from the original sender.
        ctx = st.get("mention_ctx") or {}
        if (not previous and ctx.get("source")=="A" and who and who==ctx.get("sender")
                and not ctx.get("used") and 0 < now-ctx.get("at_ts",0) <= engine.WINDOW
                and not engine.mention(text)
                and (engine.DIRECT.search(engine.body(text)) or topic.clarification(text))
                and ctx.get("answered") and not st.get("muted")):
            engine.merge(st,ctx["trigger"])
        # A newer direct question must not be hidden by a previous higher priority.
        if engine.mention(text) and previous:
            st["pending"]["priority"] = 0
        # We already checked direction and unread growth for echo filtering.
        saved = st.pop("last_self_send", None)
        try:
            result = engine.scan(st, chat, row, now, lambda n: [])
        finally:
            if saved:
                st["last_self_send"] = saved
        triggered = result["triggered"]
        if (changed and not triggered and not result["reads"] and now-observed < 20 and
                topic.invited(st, chat, who, text, now, actor, participation_groups)):
            engine.install(st, dict(text=text, fp=engine.fingerprint(chat,text),
                                    sender=who, source="ambient", ts=now, priority=2))
            st["last_invite_at"] = now
            triggered = True
        if result["reads"] and not engine.mention(text) and not triggered:
            st["recovery"] = dict(id=secrets.token_hex(8), ts=now, delta=delta,
                                  old_text=re.split("[:：]",old["preview"] or "",1)[-1].strip(),
                                  previous=prev_time, row=row, tries=0, actor=actor,
                                  expand=20 in result["reads"], rising=rising)
    else:
        st.update(snapshot=row.copy(), scanned_at=now)
        triggered = changed and bool(text)
        if triggered:
            engine.install(st, dict(text=text, fp=engine.fingerprint(chat,text),
                           sender=chat, source="A", ts=now, priority=10))
    if changed:
        st["previews"] = (st.get("previews", []) + [row["preview"]])[-6:]
    if triggered:
        version(st, now, previous, role, observed)
        log("preview_events.jsonl", chat=chat, t=now, unread_delta=delta,
            content=text, sender=who if group else chat, event_id=st["pending"]["event_id"])
    elif group and changed and previous and st.get("pending"):
        p = st["pending"]
        p["behind"] = topic.distance(p, who, text, delta)
        if p["behind"] >= DRIFT:
            recovery = st.get("recovery")
            cancel(st, now, "conversation_advanced")
            if recovery:
                st["recovery"] = recovery


def lifetime(p):
    return 20 if p.get("channel") == "ambient" else MAX_AGE


def deadline(p):
    return p.get("message_time_bound", p.get("created", p.get("due_at", 0))) + lifetime(p)


def expire(st, now):
    p = st.get("pending")
    if p and now >= deadline(p):
        cancel(st, now, "expired")
    if now - st.get("recovery", {}).get("ts", now) > 25:
        st.pop("recovery", None)
    inflight = st.get("sending")
    if inflight and now - inflight["ts"] > inflight["ttl"]:
        st.pop("sending")
        if st.get("pending", {}).get("event_id") == inflight["id"]:
            cancel(st, now, "unconfirmed")


def sticker_mode(st, pending, memory):
    """Keep short-lived invitations and operational replies on their usual route."""
    if (pending["channel"] == "ambient" or pending["reply_input"].get("action") == "clarify"
            or memory.get("action") != "context"):
        return "off"
    recent = [st.get("last_self_send"), *st.get("echoes", [])]
    if any(item and item.get("sticker") and 0 <= pending["created"]-item["ts"] < MAX_AGE
           for item in recent):
        return "on_request"
    return "optional"


def event(chat, st, role):
    p = st["pending"]
    t = dict(p["trigger"], fp=p["event_id"])
    full = p.get("context_msgs") if p["channel"] == "B" else None
    # Preserve simultaneous questions by different senders, but not obsolete turns.
    questions = {}
    for item in p.get("events", []):
        if item["ts"] >= p["created"]-15 and item.get("sender"):
            questions.pop(item["sender"], None)
            questions[item["sender"]] = item["text"]
    latest = p.get("latest_related_content")
    memory = chat_memory.context(STATE, chat, role, t["sender"], latest or t["text"],
                                 source="followup" if latest else t["source"])
    p["sticker_mode"] = sticker_mode(st, p, memory)
    return dict(chat=chat, role=role, **st["snapshot"], trigger=t, sender=p["sender"],
                chat_memory=memory, sticker_mode=p["sticker_mode"],
                questions=[dict(sender=k,text=v) for k,v in list(questions.items())[-6:]],
                latest_related_content=p.get("latest_related_content"),
                priority=p["priority"], channel=p["channel"], due_at=p["due_at"],
                supersedes=p.get("supersedes"), expires_at=deadline(p),
                reply_input=p["reply_input"], followup=p.get("followup"),
                context_msgs=full or st.get("previews", []),
                context_source="fulltext" if full else "preview",
                delivery="文字用 listener.py send，原生表情按 sticker_mode 用宿主 sticker.py 搜图后看图选一张。"
                         "各命令都带原 chat 和 --fp <trigger.fp>，只发一种。过期就停，成功自动回写。")


def rank(e):
    return (-e["priority"], not bool(e.get("supersedes")), e["due_at"])


def ready(states, roles, now, visible):
    result = []
    for chat, st in states.items():
        expire(st, now)
        p = st.get("pending")
        if not p or chat not in visible or st.get("muted"):
            continue
        if st.get("sending") and st["sending"].get("id") == p.get("event_id"):
            continue
        if p.get("role") != roles[chat] or not p.get("event_id"):
            cancel(st, now, "old_format_or_role_change")
            continue
        if p.get("issued") or now < p["due_at"]:
            continue
        p["issued"] = now
        result.append(event(chat, st, roles[chat]))
        log("decisions.jsonl", chat=chat, pending=p, lag=round(now-p["created"],3))
    return sorted(result, key=rank)


def recover(st, chat, task, msgs, now):
    """Reconcile only the current recovery request. Delayed reads cannot undo newer work."""
    if st.get("recovery",{}).get("id") != task["id"] or now-task["ts"] > 25:
        return
    task = st.pop("recovery")
    if st.get("muted"):
        return
    processed = st.setdefault("processed", {})
    # If unread stays at zero, use the last known preview as an anchor.
    boundary = len(msgs)-task["delta"]-task.get("later",0)
    if task["delta"] <= 0 and task["rising"]:
        anchor = [i for i,m in enumerate(msgs) if m.strip()==task["old_text"]]
        boundary = anchor[-1]+1 if anchor else len(msgs)
    hits = []
    for idx, raw in enumerate(msgs):
        text = raw.strip()
        key = engine.fingerprint(chat, text)
        if engine.mention(text) and key not in processed:
            processed[key] = now
            if idx >= boundary:
                hits.append((idx,text,key))
    if not hits:
        return
    idx, text, key = hits[-1]
    # B cannot establish authorship. Never restore a buried question across
    # a correction, a withdrawal or a request to stop in the same batch.
    if any(topic.clarification(s) or topic.retraction(s, task.get('actor', 'Muse'))
           or STOP.search(engine.body(s)) for s in msgs[idx+1:]):
        log("delivery.jsonl", chat=chat, action="ambiguous_followup")
        return
    old = copy.deepcopy(st.get("pending", {}))
    if old.get("created",0) > task["ts"]:
        return
    if old:
        st["pending"]["priority"] = 0
    # No reliable sender in full-text bubbles. Never attribute a stranger's follow-up.
    engine.install(st, dict(text=text, fp=key, sender="unknown", source="B",
                            ts=task["ts"], priority=9))
    p = st["pending"]
    p["context_msgs"] = msgs[-20:]
    version(st, task["ts"], old, "group", latest_possible(task["row"], task["ts"]))
    # A burst already present when the mention was detected should not count
    # as later drift. Count only new chatter after the captured preview.
    p["behind"] = task.get("later",0)
    if p["behind"] >= DRIFT:
        cancel(st,now,"conversation_advanced")
        return
    log("fulltext.jsonl", chat=chat, count=len(msgs), source="B", hits=len(hits))
