"""Versioned Muse delivery. Keeps old Hook syntax for a single unambiguous event."""
import hashlib
from pathlib import Path
import json
import time

from dispatch import (transaction, ui_lock, normalize, observe, expire, log,
                      deadline, engine, cancel, STICKER_PREVIEWS)
import listener
import turns
import dispatch
import chat_memory
import group_reply
import proactive
import file_jobs


class Rejected(Exception):
    pass


def validate(st, role, fp, now, active=False, before_lock=False):
    if not fp and (role=="group" or st.get("waiting") or st.get("file_jobs")):
        raise Rejected("ambiguous: pass the exact event --fp")
    if fp and fp in st.get("receipts",[]):
        raise Rejected("already_confirmed")
    p = turns.find(st,fp)
    if not p and st.get("pending") and fp:
        raise Rejected("superseded")
    if not p or p.get("role") != role or not p.get("issued") or st.get("muted"):
        raise Rejected("no_current_event")
    if now >= deadline(p):
        raise Rejected("expired")
    if fp is not None and fp != p["event_id"]:
        raise Rejected("superseded")
    if fp is None and st.get("require_fp_until",0) > now:
        raise Rejected("ambiguous: use --fp from the latest WAKE only; discard old reply")
    if active:
        if st.get("sending",{}).get("id") != p["event_id"]:
            raise Rejected("claim_lost")
    elif st.get("sending"):
        # A newer revision may wait for an older worker to release the desktop.
        # A claim for the same event must never cause a second attempt.
        if not before_lock or st["sending"]["id"] == p["event_id"]:
            raise Rejected("already_claimed")
    return p["event_id"]


def fresh(chat):
    ok, snap, detail = listener.conversations([chat])
    row = snap.chats.get(chat) if ok=="ok" and snap and detail!="partial" else None
    if not row or row.preview is None:
        raise Rejected("missing_or_ambiguous_chat")
    return vars(row)


def _echo_record(claim, now):
    record = dict(ts=now, content=claim["content"])
    if "voice_click" in claim:
        record.update(voice_click=claim["voice_click"], voice_seconds=claim["voice_seconds"])
    if claim.get("sticker"):
        record["sticker"] = True
    return record


def check_row(chat, fp, active=False, *, quick=False, voice_click=False):
    # Commit any newer messages even when the current worker must abort.
    start = time.time()
    row = fresh(chat)
    now = time.time()
    with transaction() as (states,cfg,roles):
        st = states.get(chat)
        if not st or chat not in roles:
            raise Rejected("not_allowed")
        expire(st,now)
        if st.get("scanned_at",0) <= start:
            observe(st,chat,roles[chat],row,now,cfg.get("account","Muse"),
                    cfg.get("participation_groups"))
        try:
            # This function only runs with the exclusive UI lock. A different
            # claim can only outlive its worker here, never a concurrent click.
            result = validate(st,roles[chat],fp,now,active,before_lock=not active)
            if voice_click:
                if not active or "voice_seconds" not in st.get("sending", {}):
                    raise Rejected("claim_lost")
                st["sending"]["voice_click"] = now
            if quick and not turns.can_ack(st,turns.find(st,fp),cfg,chat,now):
                raise Rejected("ping_changed")
            if not active and st.get("sending"):
                old = st.pop("sending")
                st["echoes"] = (st.get("echoes", []) + [_echo_record(old, now)])[-4:]
                abandoned = turns.find(st,old["id"])
                if abandoned:
                    # The old worker might have clicked before it died. Never
                    # make that version sendable again when another turn wins.
                    cancel(st,now,"unconfirmed",abandoned,chat)
                log("delivery.jsonl",chat=chat,event_id=old["id"],action="orphaned_claim")
        except Rejected as exc:
            result = exc
    if isinstance(result,Rejected):
        raise result
    return result


def finish(chat, event_id, confirmed, reason, **diagnostics):
    now = time.time()
    with transaction() as (states, cfg, roles):
        st = states.get(chat,{})
        sending = st.get("sending",{})
        if sending.get("id") != event_id:
            return
        st.pop("sending")
        p = turns.find(st,event_id)
        if sending.get("job_ack"):
            status="confirmed" if confirmed else "unconfirmed"
            if p and p.get("job"):
                p["job"]["ack"]=status
                file_jobs.audit(p,"ack_"+status)
            if confirmed:
                old=st.get("last_self_send")
                if old:
                    st["echoes"]=(st.get("echoes",[])+[old])[-8:]
                st["last_self_send"]=_echo_record(sending,now)
            elif reason!="blocked_before_click":
                st["echoes"]=(st.get("echoes",[])+[_echo_record(sending,now)])[-8:]
            log("delivery.jsonl",chat=chat,event_id=event_id,action="job_ack_"+status,
                elapsed=round(now-sending["ts"],3))
            return
        if p and p.get("job"):
            file_jobs.audit(p,"result_"+reason)
        if sending.get("proactive_key"):
            for entry in st.get("proactive_receipts", []):
                if entry.get("key") == sending["proactive_key"]:
                    entry.update(ts=now, status=reason)
        if confirmed:
            old = st.get("last_self_send")
            if old:
                st["echoes"] = (st.get("echoes",[])+[old])[-8:]
            st["last_self_send"] = _echo_record(sending, now)
            st["cooldown_until"] = now + engine.COOLDOWN
            st["receipts"] = (st.get("receipts",[])+[event_id])[-64:]
            if p:
                who = p.get("sender")
                if (roles.get(chat) in ("owner", "trusted", "ordinary")
                        and sending.get("voice_click") and not p.get("voice_repeat")):
                    # Only a confirmed private voice permits one explicit repeat request.
                    st["recent_voice"] = dict(ts=now, role=roles[chat], request=p["trigger"]["text"][:300])
                ctx = st.get("mentions",{}).get(who)
                if ctx and ctx["thread_id"] == p.get("thread_id"):
                    ctx["answered"] = True
                if (who and st.get("sessions",{}).get(who,0)>now
                        and not p.get("continuous_stop")):
                    st["sessions"][who] = now + engine.CONTINUOUS
                turns.remove(st,p)
                if p.get("channel")=="A" and who and p.get("role")==roles.get(chat):
                    text = p.get("latest_related_content") or p["trigger"]["text"]
                    try:
                        note = chat_memory.auto_remember(dispatch.STATE,chat,p["role"],who,text)
                        diagnostics["memory_action"] = note["action"]
                    except Exception:
                        # A memory failure must not invalidate an already sent receipt.
                        diagnostics["memory_action"] = "unavailable"
        elif reason != "superseded":
            if reason != "blocked_before_click":
                st["echoes"] = (st.get("echoes",[])+[_echo_record(sending, now)])[-8:]
            if p:
                cancel(st,now,reason,p,chat)
        log("delivery.jsonl",chat=chat,event_id=event_id,action=reason,
            source=sending.get("source","worker"),
            sender=sending.get("sender"),thread_id=sending.get("thread_id"),
            elapsed=round(now-sending["ts"],3), kept_newer=p is None, **diagnostics)


def acknowledge(chat, text, fp):
    # A late legacy --complete is an acknowledgement only. It must never convert
    # an old worker's answer into a successful send for a new event.
    with transaction() as (states,cfg,roles):
        st = states.get(chat,{})
        known = bool(fp and fp in st.get("receipts",[]))
        return dict(ok=known, already_completed=known, pending_left=bool(st.get("pending")),
                    status="confirmed" if known else "no_matching_receipt")


def sticker_allowed(st, role, fp, now):
    event_id = validate(st, role, fp, now, before_lock=True)
    if turns.find(st,event_id).get("sticker_mode") == "off":
        raise Rejected("sticker_disabled")
    return event_id


def can_fallback(chat, fp, reason):
    # Only known preparation failures are safe to downgrade. Text delivery
    # still needs its own fresh desktop check and the original fingerprint.
    if not fp or reason not in {"tile_changed", "tile_missing", "ambiguous_tile",
                                "results_changed", "no_stable_results", "tile_unavailable",
                                "no_results_or_timeout", "choice_expired", "choice_unavailable"}:
        return False
    try:
        with transaction() as (states, _, roles):
            validate(states.get(chat,{}), roles.get(chat), fp, time.time())
        return True
    except (Rejected, OSError, ValueError, KeyError, TypeError):
        return False


def deliver(chat, payload, fp=None, kind="send", transport=None, extra=(), *, quick=False,
            voice_seconds=None, job_ack=False, job_id=None):
    sticker = kind == "send-sticker"
    marker = {"send-image":"[图片]", "send-file":"[文件]", "voice":"[语音]",
              "send-sticker":STICKER_PREVIEWS[0]}.get(kind,payload)
    if kind == "send-file" and payload:
        marker = "[文件] " + Path(payload).resolve().name
    event_id = None
    started = False
    delivered = 0
    target = None
    received = time.time()
    waiting_for_ui = False
    try:
        if not payload or not payload.strip():
            raise Rejected("empty_payload")
        if (sticker or kind == "voice") and not fp:
            raise Rejected("fp_required")
        with transaction() as (states,cfg,roles):
            if chat not in roles:
                raise Rejected("not_allowed")
            st = states.get(chat,{})
            if fp and (kind != "voice" or voice_seconds is not None):
                log("delivery.jsonl",chat=chat,event_id=fp,action="send_request",
                    source="local_ping" if quick else "worker",received_at=received)
            if quick:
                p = turns.find(st,fp)
                if (kind!="send" or extra or transport or not fp or st.get("sending")
                        or not turns.can_ack(st,p,cfg,chat,time.time()) or not p.get("ack_scheduled")):
                    raise Rejected("ping_changed")
                ping_text = p["trigger"]["text"]
            if sticker:
                event_id = sticker_allowed(st,roles[chat],fp,time.time())
            else:
                event_id = validate(st,roles[chat],fp,time.time(),before_lock=True)
            p = turns.find(st,event_id)
            job=p.get("job")
            if job_id is not None and (not job or job["id"]!=job_id):
                raise Rejected("invalid_job")
            if job_ack and (not job or job.get("ack")!="requested" or kind!="send"):
                raise Rejected("invalid_job_ack")
            if job and (kind!="send" or extra or quick or transport):
                raise Rejected("file_job_text_only")
            remaining = deadline(p) - time.time()
            reserve = 0
            if kind == "voice" and not dispatch.voice_requested(p):
                raise Rejected("voice_not_requested")
            if voice_seconds is not None:
                if kind != "voice" or not 0 < voice_seconds <= 55 or transport is None:
                    raise Rejected("invalid_duration")
                reserve = voice_seconds + 5
                if remaining <= reserve:
                    raise Rejected("insufficient_time")
            if kind=="send" and roles[chat]=="group" and p.get("channel")=="A" and turns.known(p.get("sender")):
                target = p["sender"]
                parts = group_reply.split_reply(target,payload,extra)
                marker = "@"+target+" "+parts[0]
            elif extra:
                raise Rejected("batch_requires_known_group_sender")
        if kind == "voice" and voice_seconds is None:
            # Compatibility with the legacy local-file command. Decode outside
            # the state lock and pass the same event through the guarded path.
            import tempfile
            import send_voice
            if remaining <= 6:
                raise Rejected("insufficient_time")
            with tempfile.TemporaryDirectory(prefix="wuyu-local-voice-") as tmp:
                wav, seconds = send_voice.prepare_wav(payload, tmp, timeout=min(10, remaining-5))
                def play(guard):
                    return send_voice.send_prepared(chat, wav, seconds, guard, deadline(p))
                return deliver(chat, payload, fp, kind, transport=play, voice_seconds=seconds)
        # No state lock while waiting. Do not drop another person's short text
        # simply because a voice recording has held the desktop for five seconds.
        wait = 65 if kind == "send" else (18 if voice_seconds is not None else 8)
        waiting_for_ui = True
        with ui_lock(.15 if quick else max(0, min(wait, remaining-reserve))):
            waiting_for_ui = False
            if voice_seconds is not None and deadline(p) - time.time() <= reserve:
                raise Rejected("insufficient_time")
            def guard(*, voice_click=False):
                check_row(chat,event_id,started,quick=quick,voice_click=voice_click)

            if quick:
                # Do not open a different chat just to send an acknowledgement.
                # The popup and final guard still use the normal versioned route.
                guard()
                rows = dispatch.context_read.visible_tail(chat,6)
                if not rows or rows[-1].strip()!=ping_text:
                    raise Rejected("ping_not_last")

            def claim():
                nonlocal started
                if started:
                    raise Rejected("already_claimed")
                guard()
                with transaction() as (states,cfg,roles):
                    st = states.get(chat,{})
                    now = time.time()
                    validate(st,roles.get(chat),event_id,now)
                    p = turns.find(st,event_id)
                    if quick and not turns.can_ack(st,p,cfg,chat,now):
                        raise Rejected("ping_changed")
                    st["sending"] = dict(id=event_id,content=marker,ts=now,
                                         source="local_ping" if quick else "worker",
                                         thread_id=p.get("thread_id"),sender=p.get("sender"),
                                         ttl=150 if kind=="voice" else 95)
                    if job_ack:
                        if p["job"].get("ack")!="requested":
                            raise Rejected("already_claimed")
                        p["job"]["ack"]="sending"
                        st["sending"]["job_ack"]=True
                        st["sending"]["ttl"]=30
                    if p.get("job"):
                        file_jobs.audit(p,"ack_sending" if job_ack else "result_sending")
                    if sticker:
                        st["sending"]["sticker"] = True
                    if voice_seconds is not None:
                        st["sending"]["voice_seconds"] = voice_seconds
                    log("delivery.jsonl",chat=chat,action="sending",event_id=event_id,
                        source="local_ping" if quick else "worker",prepare=round(now-received,3),
                        age=round(now-p["created"],3),kind=kind,sender=p.get("sender"),
                        thread_id=p.get("thread_id"))
                started = True

            if not sticker:
                claim()
            if sticker:
                # Finding a candidate must not consume the event. Register the
                # intent only once the adapter is about to click the sticker.
                guard()
                import stickers
                try:
                    ok, detail = stickers.send(chat,payload,fp,guard,claim)
                except stickers.StickerError as exc:
                    raise Rejected(str(exc)) from exc
                if not started:
                    raise Rejected("sticker_not_claimed")
            elif transport is not None:
                ok, detail = transport(guard)
            elif target:
                ok,detail = group_reply.send(chat,target,parts[0],guard)
                delivered = int(ok)
                for part in parts[1:]:
                    if not ok:
                        break
                    guard()
                    with transaction() as (states,_,roles):
                        st = states.get(chat,{})
                        validate(st,roles.get(chat),event_id,time.time(),active=True)
                        current = st["sending"]
                        st["echoes"] = (st.get("echoes",[])+[_echo_record(current,time.time())])[-8:]
                        current["content"] = part
                        log("delivery.jsonl",chat=chat,event_id=event_id,action="part_confirmed",
                            part=delivered,sender=target)
                    ok,detail = listener.checked_text(chat,part,guard)
                    delivered += int(ok)
            elif kind == "send":
                ok, detail = listener.checked_text(chat,payload,guard)
            else:
                fn = {"send-image":listener.send_image,"send-file":listener.send_file}[kind]
                ok, detail = fn(chat,payload,guard)
            diagnostics = {"click_state":detail} if sticker and not ok and isinstance(detail,dict) else {}
            if not ok and detail in ("composer_not_cleared", "post_click_unverified","file_unconfirmed"):
                diagnostics["cause"] = detail
            if target:
                diagnostics.update(parts_confirmed=delivered,parts_requested=len(parts))
            finish(chat,event_id,ok,"confirmed" if ok else "unconfirmed",**diagnostics)
            reply = dict(ok=ok, result=detail if ok else "unconfirmed; verify before retry",
                         event_id=event_id, completed=ok)
            if target:
                reply.update(parts_confirmed=delivered,mention=target)
            if sticker and not ok:
                reply["fallback_allowed"] = False
            return reply
    except Exception as exc:
        reason = str(exc) if isinstance(exc,(Rejected,group_reply.MentionError,listener.TextBlocked)) else type(exc).__name__
        if waiting_for_ui and isinstance(exc, TimeoutError):
            reason = "desktop_busy_before_action"
        if started:
            superseded = (isinstance(exc,Rejected) or
                          (quick and isinstance(exc,group_reply.MentionError))) and not sticker and not delivered
            status = "superseded" if superseded else "unconfirmed"
            if isinstance(exc,listener.TextBlocked) and not delivered:
                status = "blocked_before_click"
            finish(chat,event_id,False,status,
                   parts_confirmed=delivered,cause=reason)
            if sticker:
                reason = "unconfirmed; verify before retry: " + reason
        if reason=="superseded" and fp:
            # The obsolete worker returned, so there is no longer contention
            # to absorb. Release only the matching successor, never the old text.
            try:
                with transaction(.1) as (states,_,roles):
                    successor = states.get(chat,{}).get("pending",{})
                    if (roles.get(chat)!="group" and not successor.get("issued")
                            and successor.get("supersedes")==fp):
                        successor.pop("worker_issued",None)
            except (OSError,TimeoutError,ValueError):
                pass
        log("delivery.jsonl",chat=chat,event_id=event_id or fp,
            action="ack_skipped" if quick else "refused",reason=reason)
        reply = dict(ok=False,result=reason,event_id=event_id,completed=False,parts_confirmed=delivered)
        if reason=="already_confirmed":
            reply.update(already_completed=True,retry_allowed=False)
        if sticker:
            reply["fallback_allowed"] = not started and can_fallback(chat,fp,reason)
        return reply


PROACTIVE_DEDUP_WINDOW = 1800


def _proactive_key(chat, parts, auth_key):
    raw = "\0".join([chat, auth_key, *parts])
    return hashlib.sha256(raw.encode("utf8")).hexdigest()


def _owner_auth(states, cfg, roles, auth_fp, now):
    owner = cfg.get("owner")
    if not owner or roles.get(owner) != "owner":
        raise Rejected("owner_not_configured")
    st = states.get(owner, {})
    p = turns.find(st, auth_fp) if auth_fp else None
    if (not p or p.get("job") or p.get("job_capacity") or p.get("role") != "owner"
            or p.get("sender") != owner or not p.get("issued")
            or p.get("channel") != "A" or st.get("muted") or st.get("sending")
            or auth_fp in st.get("receipts", [])):
        raise Rejected("owner_auth_invalid")
    if now >= deadline(p):
        raise Rejected("owner_auth_expired")
    return owner, p


def _proactive_validate(states, cfg, roles, chat, parts, auth_fp,
                        owner_authorized, now, active_id=None, *, host_instruction=None):
    """Authorize only a listed target and exact owner instructions."""
    if cfg.get("owner_proactive") is not True:
        raise Rejected("owner_proactive_disabled")
    if roles.get(chat) in ("trusted","ordinary") and chat != cfg.get("owner"):
        if cfg.get("owner_proactive_private") is not True:
            raise Rejected("owner_proactive_private_disabled")
    elif chat not in cfg.get("groups", {}) or roles.get(chat) != "group":
        raise Rejected("not_allowed_group")
    if not auth_fp and not owner_authorized:
        raise Rejected("owner_auth_required")
    owner = cfg.get("owner")
    if auth_fp:
        if owner_authorized or host_instruction is not None:
            raise Rejected("conflicting_authorization")
        owner, pending = _owner_auth(states, cfg, roles, auth_fp, now)
    elif not owner or roles.get(owner) != "owner":
        raise Rejected("owner_not_configured")
    elif cfg.get("owner_host_proactive") is not True:
        raise Rejected("host_proactive_disabled")
    else:
        pending = dict(trigger=dict(text=host_instruction))
    plan, evidence = proactive.plan_for(pending,cfg) or (None,[])
    if not plan or plan["chat"] != chat or [plan["reply"], *plan["then"]] != parts:
        raise Rejected("owner_instruction_mismatch")
    if pending.get("local_relay") and not proactive.local_allowed(cfg,plan):
        raise Rejected("local_relay_disabled")
    st = states.setdefault(chat, {})
    expire(st, now)
    if st.get("muted"):
        raise Rejected("muted")
    key = _proactive_key(chat, parts, auth_fp or "host")
    content_key = _proactive_key(chat, parts, "content")
    event_id = key[:32]
    receipts = [r for r in st.get("proactive_receipts", [])
                if isinstance(r, dict) and now - r.get("ts", 0) <= PROACTIVE_DEDUP_WINDOW]
    st["proactive_receipts"] = receipts[-64:]
    if active_id is None:
        if auth_fp and event_id in st.get("receipts", []):
            raise Rejected("already_confirmed")
        matches = {content_key}
        if len(evidence)>1:
            matches.add(_proactive_key(chat,parts[:1],"content"))
        for r in receipts:
            if r.get("key") == key or r.get("content_key") in matches:
                if r.get("status", "confirmed") == "confirmed":
                    raise Rejected("already_confirmed")
                if r.get("status") != "blocked_before_click":
                    raise Rejected("prior_delivery_uncertain")
        if st.get("sending"):
            raise Rejected("already_claimed")
    elif st.get("sending", {}).get("id") != active_id:
        raise Rejected("claim_lost")
    return owner, key, content_key, event_id, st


def deliver_proactive(chat, payload, auth_fp=None, owner_authorized=False, extra=(), *, host_instruction=None):
    """Send text to a listed group or contact on the owner's explicit instruction.

    Authorization is either a live owner-private event fp (worker route) or
    a separately enabled trusted host assertion with the exact instruction.
    No target event fp is consumed; the send is claimed,
    echo-recorded and logged like a normal delivery, and identical content
    to the same chat is refused for PROACTIVE_DEDUP_WINDOW seconds.
    """
    parts = [payload, *extra]
    event_id = None
    started = False
    finished = False
    delivered = 0
    received = time.time()
    try:
        if not all(isinstance(v, str) and v.strip() and "\0" not in v for v in parts) or len(parts) > 4:
            raise Rejected("empty_payload")
        event_id = _proactive_key(chat, parts, auth_fp or "host")[:32]
        with transaction() as (states, cfg, roles):
            owner, key, content_key, event_id, st = _proactive_validate(
                states, cfg, roles, chat, parts, auth_fp, owner_authorized, time.time(),
                host_instruction=host_instruction)
            if auth_fp:
                _, pending = _owner_auth(states,cfg,roles,auth_fp,time.time())
                _, evidence = proactive.plan_for(pending,cfg)
                select_owner = cfg.get("prefetch_private", True) is True
            log("delivery.jsonl", chat=chat, event_id=event_id,
                action="proactive_request", source="owner_proactive",
                auth_fp=auth_fp, owner_authorized=bool(owner_authorized),
                received_at=received)
        with ui_lock(65):
            def guard():
                if auth_fp:
                    # Re-read the authorizing chat even if the Hook is still between scans.
                    check_row(owner, auth_fp)
                start = time.time()
                row = fresh(chat)
                now = time.time()
                with transaction() as (states, cfg, roles):
                    _o, _k, _c, _e, st = _proactive_validate(
                        states, cfg, roles, chat, parts, auth_fp, owner_authorized,
                        now, active_id=event_id if started else None, host_instruction=host_instruction)
                    if st.get("scanned_at", 0) <= start:
                        observe(st, chat, roles[chat], row, now,
                                cfg.get("account", "Muse"),
                                cfg.get("participation_groups"))
            guard()
            if auth_fp:
                # Previews can omit quotes and truncate/reflow a multiline instruction.
                rows = dispatch.context_read.visible_tail(owner, 6, private_preview=evidence[-1] if select_owner else None)
                if not rows or [r.strip() for r in rows[-len(evidence):]] != evidence:
                    raise Rejected("owner_fulltext_unverified")
                guard()
            with transaction() as (states, cfg, roles):
                owner, key, content_key, event_id, st = _proactive_validate(
                    states, cfg, roles, chat, parts, auth_fp, owner_authorized,
                    time.time(), host_instruction=host_instruction)
                now = time.time()
                # Persist uncertainty with the claim, before any click. A crash or partial
                # send must not make the same content eligible on the next invocation.
                st["proactive_receipts"] = (st.get("proactive_receipts", []) + [
                    dict(key=key, content_key=content_key, ts=now, auth_fp=auth_fp,
                         status="in_progress")])[-64:]
                st["sending"] = dict(id=event_id, content=parts[0], ts=now,
                                     source="owner_proactive", thread_id=None,
                                     sender=owner, ttl=95,
                                     proactive_key=key, auth_fp=auth_fp)
                log("delivery.jsonl", chat=chat, action="sending",
                    event_id=event_id, source="owner_proactive",
                    prepare=round(now - received, 3), kind="proactive",
                    sender=owner, auth_fp=auth_fp)
            started = True
            ok, detail = False, "not_sent"
            for index, part in enumerate(parts):
                if index:
                    guard()
                    with transaction() as (states, cfg, roles):
                        _proactive_validate(states, cfg, roles, chat, parts,
                                            auth_fp, owner_authorized,
                                            time.time(), active_id=event_id, host_instruction=host_instruction)
                        st = states[chat]
                        current = st["sending"]
                        st["echoes"] = (st.get("echoes", []) +
                                        [_echo_record(current, time.time())])[-8:]
                        current["content"] = part
                        log("delivery.jsonl", chat=chat, event_id=event_id,
                            action="part_confirmed", part=delivered,
                            source="owner_proactive")
                ok, detail = listener.checked_text(chat, part, guard)
                delivered += int(ok)
                if not ok:
                    break
            finish(chat, event_id, ok, "confirmed" if ok else "unconfirmed",
                   parts_confirmed=delivered, proactive=True, auth_fp=auth_fp)
            finished = True
            return dict(ok=ok, result=detail if ok else "unconfirmed; verify before retry",
                        event_id=event_id, auth_fp=auth_fp, completed=ok, proactive=True,
                        parts_confirmed=delivered, parts_requested=len(parts),
                        retry_allowed=False)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, (Rejected,listener.TextBlocked)) else type(exc).__name__
        if isinstance(exc, TimeoutError) and not started:
            reason = "desktop_busy_before_action"
        if started and not finished and event_id:
            status = "blocked_before_click" if isinstance(exc,listener.TextBlocked) and not delivered else "unconfirmed"
            finish(chat, event_id, False, status,
                   parts_confirmed=delivered, cause=reason, proactive=True)
        log("delivery.jsonl", chat=chat, event_id=event_id, action="refused",
            reason=reason, source="owner_proactive", auth_fp=auth_fp)
        reply = dict(ok=False, result=reason, event_id=event_id, auth_fp=auth_fp, completed=False,
                     proactive=True, parts_confirmed=delivered,
                     retry_allowed=reason == "desktop_busy_before_action" and not started)
        if reason == "already_confirmed":
            reply.update(already_completed=True, retry_allowed=False)
        return reply



def cli(chat,payload,args,kind):
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--fp")
    ap.add_argument("--job-id")
    ap.add_argument("--owner-auth-fp")
    ap.add_argument("--owner-authorized",action="store_true",
                    help="trusted host only, read the original owner command on stdin")
    ap.add_argument("--then",action="append",default=[])
    opts = ap.parse_args(args)
    if opts.owner_auth_fp is not None or opts.owner_authorized:
        if kind != "send" or opts.job_id is not None or opts.fp is not None or opts.owner_auth_fp == "" or (
                opts.owner_auth_fp and opts.owner_authorized):
            print(json.dumps(dict(ok=False,result="proactive_text_only",completed=False),ensure_ascii=False))
            return 1
        import sys
        direct = (sys.stdin.read(2050).removesuffix("\n")
                  if opts.owner_authorized and not sys.stdin.isatty() else None)
        reply = deliver_proactive(chat,payload,opts.owner_auth_fp,
                                  opts.owner_authorized,extra=opts.then,host_instruction=direct)
    else:
        reply = deliver(chat,payload,opts.fp,kind,extra=opts.then,job_id=opts.job_id)
    print(json.dumps(reply,ensure_ascii=False))
    return 0 if reply["ok"] else 1
