"""Versioned Muse delivery. Keeps old Hook syntax for a single unambiguous event."""
import json
import time

from dispatch import (transaction, ui_lock, normalize, observe, expire, log,
                      deadline, engine, cancel, STICKER_PREVIEWS)
import listener


class Rejected(Exception):
    pass


def validate(st, role, fp, now, active=False, before_lock=False):
    p = st.get("pending",{})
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
    if claim.get("sticker"):
        record["sticker"] = True
    return record


def check_row(chat, fp, active=False):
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
            if not active and st.get("sending"):
                old = st.pop("sending")
                st["echoes"] = (st.get("echoes", []) + [_echo_record(old, now)])[-4:]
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
        current = st.get("pending",{}).get("event_id") == event_id
        if confirmed:
            old = st.get("last_self_send")
            if old:
                st["echoes"] = (st.get("echoes",[])+[old])[-4:]
            st["last_self_send"] = _echo_record(sending, now)
            st["cooldown_until"] = now + engine.COOLDOWN
            st["receipts"] = (st.get("receipts",[])+[event_id])[-24:]
            if current:
                ctx = st.get("mention_ctx")
                if ctx and ctx["trigger"]["fp"] == st["pending"]["trigger"]["fp"]:
                    ctx["answered"] = True
                st.pop("pending")
        elif reason != "superseded":
            # A click with no confirmation may still have delivered. Never auto-retry.
            st["echoes"] = (st.get("echoes",[])+[_echo_record(sending, now)])[-4:]
            if current:
                cancel(st,now,"unconfirmed")
        log("delivery.jsonl",chat=chat, event_id=event_id, action=reason,
            elapsed=round(now-sending["ts"],3), kept_newer=not current, **diagnostics)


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
    if st["pending"].get("sticker_mode") == "off":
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


def deliver(chat, payload, fp=None, kind="send", transport=None):
    sticker = kind == "send-sticker"
    marker = {"send-image":"[图片]", "send-file":"[文件]", "voice":"[语音]",
              "send-sticker":STICKER_PREVIEWS[0]}.get(kind,payload)
    event_id = None
    started = False
    try:
        if not payload or not payload.strip():
            raise Rejected("empty_payload")
        if sticker and not fp:
            raise Rejected("fp_required")
        with transaction() as (states,cfg,roles):
            if chat not in roles:
                raise Rejected("not_allowed")
            st = states.get(chat,{})
            if sticker:
                event_id = sticker_allowed(st,roles[chat],fp,time.time())
            else:
                event_id = validate(st,roles[chat],fp,time.time(),before_lock=True)
        with ui_lock(4):
            def guard():
                check_row(chat,event_id,started)

            def claim():
                nonlocal started
                if started:
                    raise Rejected("already_claimed")
                guard()
                with transaction() as (states,cfg,roles):
                    st = states.get(chat,{})
                    now = time.time()
                    validate(st,roles.get(chat),event_id,now)
                    st["sending"] = dict(id=event_id,content=marker,ts=now,
                                         ttl=150 if kind=="voice" else 95)
                    if sticker:
                        st["sending"]["sticker"] = True
                    log("delivery.jsonl",chat=chat,action="sending",event_id=event_id,
                        age=round(now-st["pending"]["created"],3),kind=kind)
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
            elif kind == "send":
                ok, detail = listener.checked_text(chat,payload,guard)
            elif kind == "voice":
                from send_voice import send_voice
                ok, detail = send_voice(chat,payload,guard)
            else:
                fn = {"send-image":listener.send_image,"send-file":listener.send_file}[kind]
                ok, detail = fn(chat,payload,guard)
            diagnostics = {"click_state":detail} if sticker and not ok and isinstance(detail,dict) else {}
            finish(chat,event_id,ok,"confirmed" if ok else "unconfirmed",**diagnostics)
            reply = dict(ok=ok, result=detail if ok else "unconfirmed; verify before retry",
                         event_id=event_id, completed=ok)
            if sticker and not ok:
                reply["fallback_allowed"] = False
            return reply
    except Exception as exc:
        reason = str(exc) if isinstance(exc,Rejected) else type(exc).__name__
        if started:
            superseded = isinstance(exc,Rejected) and not sticker
            finish(chat,event_id,False,"superseded" if superseded else "unconfirmed")
            if sticker:
                reason = "unconfirmed; verify before retry: " + reason
        log("delivery.jsonl",chat=chat if event_id else None,event_id=event_id,
            action="refused",reason=reason)
        reply = dict(ok=False, result=reason, event_id=event_id, completed=False)
        if sticker:
            reply["fallback_allowed"] = not started and can_fallback(chat,fp,reason)
        return reply


def cli(chat,payload,args,kind):
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--fp")
    opts = ap.parse_args(args)
    reply = deliver(chat,payload,opts.fp,kind)
    print(json.dumps(reply,ensure_ascii=False))
    return 0 if reply["ok"] else 1
