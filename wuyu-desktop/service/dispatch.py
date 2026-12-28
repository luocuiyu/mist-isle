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
import context_read
import turns
import file_jobs

STOP = re.compile(r"不要回复|别回复|不要回了|别回了|不用回复|停止回复")
UI = os.environ.get("WUYU_UI_LOCK", "/tmp/wuyu-ui.lock")
MAX_AGE = 180
STICKER_COOLDOWN = 120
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
            save("pending.json", {c:turns.outstanding(s) for c,s in states.items()
                                  if isinstance(s,dict) and (s.get("pending") or s.get("file_jobs"))})
            for key, name in [("mentions","mention_ctx"),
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
        # The list uses [语音] 1" while the bubble reads 语音1"秒. Never
        # discard an unread increment or a voice received during synthesis.
        if "voice_seconds" in item:
            if "voice_click" in item and 0 <= now-item["voice_click"] <= 5:
                from send_voice import parse_voice_duration
                seconds = parse_voice_duration(raw)
                if raw == "[语音]" or (seconds and item["voice_seconds"]-1 < seconds <= item["voice_seconds"]+1.5):
                    return True
            continue
        sent = normalize(item["content"])
        lines = item["content"].splitlines()
        first_line = normalize(lines[0]) if len(lines)>1 else ""
        if (text == sent or (len(first_line)>=6 and text==first_line)
                or (len(text) >= 12 and text.endswith("...") and sent.startswith(text[:-3]))):
            return True
    return False


def cancel(st, now, reason, p=None, chat=None):
    if p is None:
        p = st.get("pending")
    if p:
        if p.get("job"):
            file_jobs.audit(p,"cancelled",reason=reason)
        turns.remove(st,p)
        if p.get("issued"):
            st["require_fp_until"] = now + MAX_AGE
        who = p.get("sender")
        ctx = st.get("mentions",{}).get(who)
        if ctx and ctx["thread_id"] == p.get("thread_id"):
            st["mentions"].pop(who)
        log("delivery.jsonl",chat=chat or p.get("chat"),action="cancelled",
            event_id=p.get("event_id"),sender=who,reason=reason,thread_id=p.get("thread_id"))
    st.pop("mention_ctx", None)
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
    p.pop("slow_logged", None)
    p.pop("local_relay",None)
    p.pop("relay_notice",None)
    if previous.get("issued"):
        st["require_fp_until"] = now + MAX_AGE
        p["supersedes"] = previous.get("event_id")
        if role != "group":
            p["worker_issued"] = previous["issued"]
    first = previous.get("burst_at", now) if not previous.get("issued") else now
    p["burst_at"] = first
    p["due_at"] = min(first + MAX_HOLD, now + (.15 if p.get("supersedes") else HOLD))


def private_due(p, now):
    """Bound a live revision burst without sleeping the poller or delaying first contact."""
    due = p["due_at"]
    if (p.get("role") not in ("owner", "trusted", "ordinary") or p.get("issued")
            or p.get("channel") != "A" or p.get("reply_mode") == "voice"
            or p.get("memory_result") or not p.get("supersedes") or not p.get("worker_issued")):
        return due
    # The old fp is invalid immediately. Only the latest *unissued* version
    # waits. Repeated edits must never move this window indefinitely.
    start = p["burst_at"]
    created = p["created"]
    events = p["events"]
    gap = created - events[-2]["ts"] if len(events)>1 else 0
    if gap < 0 or gap > 12 or now >= deadline(p)-10:
        return due
    quiet = min(6.5, max(1.1, gap+1.1)) if len(events)==2 else 3.25
    return max(due, min(start+7.25, created+quiet, p["worker_issued"]+12))


def observe(st, chat, role, row, now, actor="Muse", participation_groups=None):
    """Observe a single list-row change. Independent tasks share only the desktop."""
    if row.get("preview") is None:
        return
    expire(st, now)
    old = st.get("snapshot")
    if old is None:
        st.update(snapshot=row.copy(), scanned_at=now)
        return
    delta = row["unread"] - old["unread"]
    if delta <= 0 and row["preview"].lstrip().startswith("[草稿]"):
        # A transient composer preview is not an incoming turn. Keep the last
        # actual snapshot so returning to the same chat does not wake it again.
        return
    rising = row["tagged"] and not old["tagged"]
    changed = old["preview"] != row["preview"] or delta > 0
    st["snapshot"] = row.copy()
    if not row["tagged"]:
        st["flag_consumed"] = False
    if not changed and not rising:
        return
    previous_scan = st.get("scanned_at",now)
    st["scanned_at"] = now
    group = role=="group"
    raw = row["preview"].strip()
    who,text = engine.preview_parts(raw) if group else (chat,raw)
    if not changed:
        # WeChat may paint the @ badge one scan after the same preview. Do
        # not issue the same turn twice just because the badge caught up.
        if group and rising and not engine.mention(text) and not st.get("recovery"):
            st["recovery"] = dict(id=secrets.token_hex(8),ts=now,delta=0,old_text=text,
                                  previous=previous_scan,row=row,tries=0,actor=actor,
                                  expand=True,rising=True)
        st["flag_consumed"]=True
        return
    if echo(st, raw, delta, now) or (who==actor and echo(st,text,delta,now)):
        log("delivery.jsonl",chat=chat,action="echo_filtered")
        return
    observed = latest_possible(row, now)
    if now-observed >= MAX_AGE:
        st["last_drop"]="stale_preview"
        log("delivery.jsonl",chat=chat,action="stale_preview")
        return
    st["previews"] = (st.get("previews", []) + [raw])[-15:]
    if group:
        # Any intervening message makes an autonomous acknowledgement unsafe.
        # Keep the actual question available to its own worker.
        for item in turns.all_pending(st):
            if item.pop("ping",False):
                item["ping_moved"] = True
    if not group:
        if not changed or not text:
            return
        recent_voice = st.pop("recent_voice", None)
        stopping=bool(STOP.search(engine.body(text)) or topic.retraction(text,actor))
        if file_jobs.handle_input(st,text,role,now,observed,stopping):
            return
        if stopping or (file_jobs.STOP.fullmatch(text) and any(
                file_jobs.FILE.fullmatch(m["text"]) for m in st.get("pending",{}).get("events",[]))):
            cancel(st, now, "withdrawn", chat=chat)
            return
        previous = copy.deepcopy(st.get("pending",{}))
        engine.install(st, dict(text=text, fp=engine.fingerprint(chat,text),
                        sender=chat, source="A",ts=now,priority=10))
        st["pending"].pop("unread_span",None)
        if delta>1:
            st["pending"]["unread_span"]=delta
        st["pending"]["thread_id"] = previous.get("thread_id") or secrets.token_hex(12)
        st["pending"].pop("voice_repeat", None)
        if (recent_voice and recent_voice.get("role") == role and delta <= 1
                and not previous and 0 <= now-recent_voice["ts"] <= 60
                and VOICE_REPEAT.fullmatch(turns.main(text))):
            st["pending"]["voice_repeat"] = recent_voice["request"]
        # Apply explicit private changes in arrival order. A burst can replace
        # the trigger before ready(), including a request to stop remembering.
        st["pending"].pop("memory_result",None)
        if text in chat_memory.SWITCH or chat_memory.COMMAND.fullmatch(text):
            st["pending"]["memory_result"] = chat_memory.context(STATE,chat,role,chat,text)
    else:
        # A speaker can withdraw their own voice request even after the usual
        # follow-up window. Keep every other participant's pending turn intact.
        if turns.known(who) and VOICE_DENY.search(re.sub(r"\s+", "", turns.main(text))):
            for item in turns.all_pending(st):
                if item.get("sender") == who and voice_requested(item):
                    cancel(st,now,"voice_cancelled",item,chat)
        action, previous = turns.decide(st,who,text,now,actor)
        if st.get("muted"):
            if not engine.mention(text):
                return
            st["muted"] = False
        # Ambient invitations are disposable. Explicit questions are not.
        for item in turns.all_pending(st):
            if item.get("channel")=="ambient":
                cancel(st,now,"conversation_advanced",item,chat)
        if action in ("mute","close","withdraw"):
            if action=="withdraw":
                cancel(st,now,"withdrawn",previous,chat)
                return
            if not turns.known(who):
                return
            st.get("sessions",{}).pop(who,None)
            st.get("mentions",{}).pop(who,None)
            for item in turns.all_pending(st):
                if item.get("sender")==who:
                    cancel(st,now,"stopped_by_sender",item,chat)
            if action=="mute":
                return
            previous = None
        if action=="nudge":
            return
        done = st["processed"] = {k:v for k,v in st.get("processed",{}).items()
                                   if 0<=now-v<engine.TTL}
        tagged = row["tagged"] and (not st.get("flag_consumed") or delta>6)
        if row["tagged"]:
            st["flag_consumed"]=True
        if changed and st.get("recovery"):
            job = st["recovery"]
            job["later"] = job.get("later",0)+max(1,delta)
        if action=="ignore":
            if tagged or delta>1:
                st["recovery"] = dict(id=secrets.token_hex(8),ts=now,delta=delta,
                        old_text=engine.preview_parts(old["preview"] or "")[1],
                        previous=previous_scan,row=row,tries=0,actor=actor,
                        expand=bool(tagged or delta>6),rising=rising)
                return
            if not (changed and now-observed<20 and topic.invited(
                    st,chat,who,text,now,actor,participation_groups)):
                return
            engine.install(st, dict(text=text,fp=engine.fingerprint(chat,text,who),
                           sender=who,source="ambient",ts=now,priority=2))
            st["last_invite_at"]=now
        else:
            if not previous and len(turns.all_pending(st))>=turns.LIMIT:
                log("delivery.jsonl",chat=chat,action="capacity",sender=who)
                return
            p = turns.build(st,chat,who,text,now,action,previous)
            if previous:
                turns.remove(st,previous)
            turns.push(st,p)
            done[engine.fingerprint(chat,text,who)] = now
            if engine.mention(text):
                # The anonymous recovery path sees the same text without its author.
                done[engine.fingerprint(chat,text)] = now
            if delta>1 and not st.get("recovery"):
                st["recovery"] = dict(id=secrets.token_hex(8),ts=now,delta=delta,
                        old_text=engine.preview_parts(old["preview"] or "")[1],
                        previous=previous_scan,row=row,tries=0,actor=actor,
                        expand=delta>6,rising=rising)
    p = st["pending"]
    p["chat"] = chat
    version(st,now,previous or {},role,observed)
    p["reply_mode"] = "voice" if voice_requested(p) else turns.reply_mode(p,role)
    if p["reply_mode"]=="ping" and delta in (0,1) and not previous and not st.get("waiting"):
        p["ping"] = True
    if group and (turns.bare(text) or text in engine.IMAGE):
        p["due_at"]=min(now+1.4,p["burst_at"]+2.5)
    if p.get("supersedes"):
        log("delivery.jsonl",chat=chat,action="revised",sender=who,
            event_id=p["supersedes"],replacement=p["event_id"],thread_id=p.get("thread_id"))
    log("preview_events.jsonl",chat=chat,t=now,unread_delta=delta,
        content=text,sender=who,event_id=p["event_id"],thread_id=p.get("thread_id"))


def lifetime(p):
    if p.get("ping_moved") and p.get("reply_mode")=="ping":
        return 30
    return 20 if p.get("channel") == "ambient" else MAX_AGE


def deadline(p):
    if p.get("job"):
        return p["job"]["until"]
    return p.get("message_time_bound", p.get("created", p.get("due_at", 0))) + lifetime(p)


def expire(st, now):
    turns.migrate(st,now)
    if st.get("recent_voice") and now-st["recent_voice"]["ts"] > 60:
        st.pop("recent_voice",None)
    for p in turns.outstanding(st):
        if now>=deadline(p):
            cancel(st,now,"expired",p)
        elif p.get("job"):
            job=p["job"]
            if now-job["updated"]>=file_jobs.STALL and not job.get("reported_stall"):
                job["reported_stall"]=True
                file_jobs.audit(p,"progress_missing",idle=round(now-job["updated"],2))
        elif (p.get("issued") and now-p["issued"]>=20 and not p.get("slow_logged")
              and st.get("sending",{}).get("id")!=p.get("event_id")):
            p["slow_logged"]=True
            log("delivery.jsonl",chat=p.get("chat"),event_id=p["event_id"],
                action="waiting_for_send",since_issue=round(now-p["issued"],3),
                remaining=round(deadline(p)-now,3))
    if now - st.get("recovery", {}).get("ts", now) > 25:
        st.pop("recovery", None)
    inflight = st.get("sending")
    if inflight and now - inflight["ts"] > inflight["ttl"]:
        st.pop("sending")
        p = turns.find(st,inflight["id"])
        if inflight.get("job_ack"):
            if p and p.get("job"):
                p["job"]["ack"]="unconfirmed"
                file_jobs.audit(p,"ack_unconfirmed")
            return
        if p:
            cancel(st,now,"unconfirmed",p)


def sticker_mode(st, pending, memory):
    """Keep short-lived invitations and operational replies on their usual route."""
    if (pending["channel"] == "ambient" or pending["reply_input"].get("action") == "clarify"
            or memory.get("action") != "context"):
        return "off"
    recent = [st.get("last_self_send"), *st.get("echoes", [])]
    if any(item and item.get("sticker") and 0 <= pending["created"]-item["ts"] < STICKER_COOLDOWN
           for item in recent):
        return "on_request"
    return "optional"


# Route only a direct request in the current turn. A voice bubble, a quoted
# request, previous turns and background speakers cannot enable voice.
VOICE_REPEAT = re.compile(r"(?:请|麻烦)?(?:再|连续|连着|重复|重新|再连续|再连着)(?:说|念|读|喊|叫|讲|来)?(?:[1-9一二三四五六七八九两]遍|一次|一回)")
VOICE_ASK = re.compile(
    r"^(?:(?:请|你|麻烦|能不能|可以|能否|能|可不可以|帮我|给我|来|直接|再|就|试试|现在|这次|这条)[，,]?){0,6}"
    r"(?:(?:用|以|换成|改成)(?:一条|一段|个)?(?:微信|原生)?语音(?:条)?(?:来|给我)?"
    r"(?:说|读|念|喊|叫|讲|回|答|发|播|聊|复述|告诉|吧|$)"
    r"|(?:发|来|回)(?:给我|我)?(?:一|个|段|条|下|两){0,3}(?:微信|原生)?语音(?!识别|转|助手|包|功能)"
    r"|语音(?:条)?(?:回我|回复|回答|说一下|说一遍|读一下|念一下|吼一声))")
VOICE_DENY = re.compile(r"(?:别|不要|不想|不用|不许|取消|停止|禁止|无需|拒绝).{0,8}语音"
                        r"|语音.{0,5}(?:不要|算了|不用|取消|别发)|(?:改|换|只|用|请|直接)(?:成|用|回)?(?:打字|文字|文本)")


def voice_requested(p):
    if (p.get("channel") != "A" or p.get("continuous_stop")
            or p.get("role") == "group" and not turns.known(p.get("sender"))
            or (p.get("reply_input") or {}).get("action") == "clarify"):
        return False
    value = p.get("latest_related_content") or p["trigger"]["text"]
    if (p.get("voice_repeat") and p.get("role") in ("owner","trusted","ordinary")
            and VOICE_REPEAT.fullmatch(turns.main(value))):
        return True
    main = re.sub(r"\s+", "", turns.main(value))
    return bool(VOICE_ASK.search(main) and not VOICE_DENY.search(main))


def event(chat, st, role, p=None):
    p = p or st["pending"]
    t = dict(p["trigger"], fp=p["event_id"])
    full = p.get("context_msgs") if p["channel"] == "B" else None
    latest = p.get("latest_related_content")
    sender = p["sender"]
    items = [i for i in p.get("events",[]) if i.get("sender")==sender][-15:]
    questions = [dict(sender=sender,text=i["text"]) for i in items if i.get("text")]
    memory = p.get("memory_result") or chat_memory.context(
        STATE,chat,role,sender,latest or t["text"],source="followup" if latest else t["source"])
    p["sticker_mode"] = "off" if p.get("job") else sticker_mode(st,p,memory)
    continuous = bool(p.get("continuous"))
    target = sender if role=="group" and turns.known(sender) and p["channel"]=="A" else None
    hint = ("同群不同 fp 分别答，只答 thread_msgs 中提问者，background_msgs 仅背景，不能猜作者。"
            "有 reply_target 时内核只在首条原生@，正文不用写@。多条一次传，第二条起用 then 数组。"
            "文字走 reply.py --send，多事件并行用 --batch-send。表情按 sticker_mode 用 sticker.py。保留原 chat、fp，"
            "过期就停，只有 completed=true 才算回复成功。")
    mode = p.get("reply_mode","normal")
    if voice_requested(p):
        mode = "voice"
        p["sticker_mode"] = "off"
        hint = ("仅本轮明确要求原生语音时，立即将 {chat,fp,text,expires_at} 通过标准输入交给 "
                "python3 -B ~/hooks/scripts/voice.py --send。宿主已启用后台时改用 --submit，"
                "submitted 只表示接单。fp=trigger.fp，text 仅含要说的话。"
                "不要查队列、查接口、单独合成、传文件或补发。过期或结果不明即停。")
    elif role != "group":
        hint = ("私聊按本轮问题和记忆处理。新鲜全文直接用，只有预览时按规则补读一次。"
                "普通短聊不要查队列或日志。文字用 python3 -B ~/hooks/scripts/reply.py --send，"
                "标准输入传 JSON {chat,fp:trigger.fp,expires_at,reply}。过期或结果不明不补发。")
        if role=="owner" and re.search(r"文件|附件|发我|发给我|[Pp][Dd][Ff]",t["text"]):
            hint += ("仅当主人明确要求发送指定文件、路径已核实且文件已在 VM 时，"
                     "用 VM 的 python3 -B adapter/listener.py send-file <chat> <文件路径> --fp <trigger.fp> "
                     "作为本轮唯一回复。用参数数组传值，不手动点窗口，结果未知不重发。")
    elif mode in ("ping","greeting"):
        hint = ("若为最新全文且没有补问，直接回一句自然短话，一次调用 reply.py --send。"
                "无需查记忆、查队列、搜表情或汇报步骤。原 chat 和 trigger.fp 必须保留，"
                "内核负责@。若已答或过期就结束，禁止重发。")
    data = dict(chat=chat,role=role,reply_mode=mode,**st["snapshot"],trigger=t,sender=sender,
                thread_id=p.get("thread_id"),thread_msgs=items,reply_target=target,
                chat_memory=memory,sticker_mode=p["sticker_mode"],questions=questions,
                latest_related_content=latest,priority=p["priority"],channel=p["channel"],
                due_at=p["due_at"],supersedes=p.get("supersedes"),expires_at=deadline(p),
                reply_input=p["reply_input"],followup=p.get("followup"),
                context_source="fulltext" if full else "preview",
                continuous=continuous,continuous_stop=bool(p.get("continuous_stop")),
                operation=p.get("operation"),context_read=15 if continuous else 6,delivery=hint)
    if role=="group":
        data["preview"]=latest or t["text"]
    elif p.get("voice_repeat") and mode == "voice":
        data["previous_voice_request"] = p["voice_repeat"]
        data["delivery"] += "根据上次语音请求按本轮次数复述，合成一条语音，仅发一次。"
    if full and p.get("context_at"):
        data["context_at"] = p["context_at"]
    if p.get("unread_span"):
        data["unread_span"]=p["unread_span"]
    file_jobs.describe(data,p)
    return context_read.scope(data,full or st.get("previews",[]))


def rank(e):
    return (-e["priority"], not bool(e.get("supersedes")),
            {"ping":0,"greeting":0,"voice":2}.get(e.get("reply_mode"),1), e["due_at"])


def ready(states, roles, now, visible, *, live=False):
    result = []
    for chat, st in states.items():
        expire(st, now)
        if chat not in visible or st.get("muted"):
            continue
        for p in turns.outstanding(st):
            if st.get("sending",{}).get("id") == p.get("event_id") and p.get("event_id"):
                continue
            if p.get("role") != roles[chat] or not p.get("event_id"):
                cancel(st,now,"old_format_or_role_change",p,chat)
                continue
            if p.get("issued") or now < p["due_at"]:
                continue
            if live:
                due = private_due(p,now)
                if now < due:
                    continue
                if due > p["due_at"]:
                    log("delivery.jsonl",chat=chat, action="burst_ready", event_id=p["event_id"],
                        count=len(p["events"]), quiet=round(now-p["created"],3),
                        window=round(now-p["burst_at"],3))
            p["issued"]=now
            if not p.get("job"):
                file_jobs.attach(st,p,now)
            result.append(event(chat,st,roles[chat],p))
            log("decisions.jsonl",chat=chat,pending=p,lag=round(now-p["created"],3))
    return sorted(result, key=rank)


def recover(st, chat, task, msgs, now):
    """Reconcile only the current recovery request. Delayed reads cannot undo newer work."""
    if st.get("recovery",{}).get("id") != task["id"] or now-task["ts"] > 25:
        return
    task = st.pop("recovery")
    if st.get("muted") or (task.get("later") and len(msgs) <= task["later"]):
        return
    processed = st.setdefault("processed", {})
    # Limit to the original burst, excluding newer rows which the scanner
    # has already handled. Unread growth counts occurrences, not unique text.
    end = len(msgs)-task.get("later",0)
    boundary = max(0,end-task["delta"])
    if task["delta"] <= 0 and task["rising"]:
        anchor = [i for i,m in enumerate(msgs[:end]) if m.strip()==task["old_text"]]
        boundary = anchor[-1]+1 if anchor else end
    last_preview = engine.preview_parts(task["row"]["preview"])[1]
    # Only the visible last occurrence was handled by channel A. If another
    # person wrote identical words just before it, they still need their turn.
    if end and engine.mention(last_preview) and msgs[end-1].strip()==last_preview:
        end -= 1
    hits = []
    for idx in range(boundary,end):
        text = msgs[idx].strip()
        key = engine.fingerprint(chat, text)
        if engine.mention(text) and (task["delta"]>0 or key not in processed):
            processed[key] = now
            hits.append((idx,text,key))
    if not hits:
        return
    for idx,text,key in hits:
        if any(topic.clarification(s) or topic.retraction(s,task.get("actor","Muse"))
               or turns.stop(s) for s in msgs[idx+1:]):
            log("delivery.jsonl",chat=chat,action="ambiguous_followup")
            continue
        if len(turns.all_pending(st)) >= turns.LIMIT:
            log("delivery.jsonl",chat=chat,action="capacity")
            break
        # No sender evidence in a missed preview. Keep a separate anonymous
        # question, never attach another member's content or address them.
        isolated = {}
        engine.install(isolated,dict(text=text,fp=key,sender="unknown",source="B",
                                     ts=task["ts"],priority=9))
        p = isolated["pending"]
        p.update(context_msgs=msgs[-20:],context_at=now,thread_id=secrets.token_hex(12),chat=chat)
        turns.push(st,p)
        version(st,task["ts"],{},"group",latest_possible(task["row"],task["ts"]))
        if st.get("waiting") and st["waiting"][0].get("created",0)>task["ts"]:
            st["pending"],st["waiting"][0]=st["waiting"][0],p
    log("fulltext.jsonl",chat=chat,count=len(msgs),source="B",hits=len(hits))
