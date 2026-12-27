"""Versioned Muse delivery. Keeps old Hook syntax for a single unambiguous event."""
import json
import time

from dispatch import (transaction, ui_lock, normalize, observe, expire, log,
                      deadline, engine, cancel, STICKER_PREVIEWS)
import listener
import turns
import dispatch
import chat_memory
import group_reply


class Rejected(Exception):
    pass


def validate(st, role, fp, now, active=False, before_lock=False):
    if not fp and (role=="group" or st.get("waiting")):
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
            voice_seconds=None):
    sticker = kind == "send-sticker"
    marker = {"send-image":"[图片]", "send-file":"[文件]", "voice":"[语音]",
              "send-sticker":STICKER_PREVIEWS[0]}.get(kind,payload)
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
        reason = str(exc) if isinstance(exc,(Rejected,group_reply.MentionError)) else type(exc).__name__
        if waiting_for_ui and isinstance(exc, TimeoutError):
            reason = "desktop_busy_before_action"
        if started:
            superseded = (isinstance(exc,Rejected) or
                          (quick and isinstance(exc,group_reply.MentionError))) and not sticker and not delivered
            finish(chat,event_id,False,"superseded" if superseded else "unconfirmed",
                   parts_confirmed=delivered,cause=reason)
            if sticker:
                reason = "unconfirmed; verify before retry: " + reason
        log("delivery.jsonl",chat=chat,event_id=event_id or fp,
            action="ack_skipped" if quick else "refused",reason=reason)
        reply = dict(ok=False,result=reason,event_id=event_id,completed=False,parts_confirmed=delivered)
        if reason=="already_confirmed":
            reply.update(already_completed=True,retry_allowed=False)
        if sticker:
            reply["fallback_allowed"] = not started and can_fallback(chat,fp,reason)
        return reply


def cli(chat,payload,args,kind):
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--fp")
    ap.add_argument("--then",action="append",default=[])
    opts = ap.parse_args(args)
    reply = deliver(chat,payload,opts.fp,kind,extra=opts.then)
    print(json.dumps(reply,ensure_ascii=False))
    return 0 if reply["ok"] else 1
