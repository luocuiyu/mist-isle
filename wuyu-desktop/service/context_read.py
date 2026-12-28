"""Bound the single-chat desktop read. Never hold the poll state lock during it."""
from collections import Counter
import json
from pathlib import Path
import re
import subprocess
import sys
import time

PREFIX = "WAKE new_messages "
CONTROLS = ("title", "messages", "input", "send")
MAX_READ = 1.8
PRIVATE_READ = 3.2
EMIT_RESERVE = .15
SEND_RESERVE = 5.


def _limit(n):
    return 15 if n == 15 else 6


def scope(event, msgs):
    """Separate the current speaker's evidence from unattributed group history.

    The conversation list carries sender prefixes. An AT-SPI bubble contains
    only text, which can itself look like a prefix or repeat another person's
    words. Never derive its author from its contents or position in the list.
    """
    limit = _limit(event.get("context_read"))
    rows = list(msgs[-limit:])
    if event.get("role") != "group":
        event.update(context_msgs=rows, background_msgs=[], context_count=len(rows))
        return event

    sender = event.get("sender")
    trigger = event.get("trigger") or {}
    known = (isinstance(sender, str) and sender.strip() not in ("", "unknown")
             and trigger.get("sender", sender) == sender)
    preview = event.get("context_source") == "preview"
    primary, background = [], []
    if known:
        # Preserve any already scoped previews while a later desktop read
        # replaces the background. Legacy, unscoped preview lists lack count.
        if not preview and "context_count" in event:
            primary = event.get("context_msgs", [])[-limit:]
        else:
            primary = [m["text"] for m in event.get("thread_msgs", [])
                       if m.get("sender") == sender and m.get("text")]
            if not primary and trigger.get("text"):
                primary = [trigger["text"]]
    additional = []
    seen = Counter(primary)
    for row in rows:
        if known and preview:
            parts = re.split("[:：]", row, maxsplit=1)
            if len(parts) == 2 and parts[0].strip() == sender:
                text = parts[1].strip()
                if seen[text]:
                    seen[text] -= 1
                elif text:
                    additional.append(text)
                continue
        background.append(row)

    event.update(context_msgs=(additional + primary)[-limit:],
                 background_msgs=background, context_count=len(rows))
    return event


def _resolve(app, paths, a):
    nodes = []
    # The four controls normally share most of their AT-SPI path. Only cache
    # ancestors for this single lookup. Never cache messages or active chats.
    ancestors = {(): app}
    for key in CONTROLS:
        path = paths[key]
        if not isinstance(path,list) or not 1 <= len(path) <= 36:
            raise ValueError("invalid desktop path")
        prefix = ()
        for index in path:
            if type(index) is not int or not 0 <= index < 300:
                raise ValueError("invalid child")
            child = prefix + (index,)
            if child not in ancestors:
                ancestors[child] = ancestors[prefix].get_child_at_index(index)
            prefix = child
        node = ancestors[prefix]
        node.clear_cache()
        if not node.get_state_set().contains(a.StateType.SHOWING):
            raise ValueError("hidden control")
        nodes.append((node,node.get_role_name(),node.get_name()))
    return nodes


def _paths(target):
    paths = {}
    for key in CONTROLS:
        node, indices = target[key], []
        while node.get_role_name() != "application":
            if len(indices) >= 36:
                raise ValueError("deep desktop tree")
            indices.append(node.get_index_in_parent())
            node = node.get_parent()
        paths[key] = indices[::-1]
    return paths


def _select_private(ui, app, nodes, a, g, chat, expected):
    """Select only a visible, unique private row in the focused WeChat window.

    Never search, type, raise a window or change a draft. A killed reader can
    at most leave this already-authorized conversation selected.
    """
    from listener import Snapshot
    lists = [n for n,role,label in nodes if role=="list" and label=="会话"]
    if len(lists) != 1 or lists[0].get_child_count() > 300:
        return None
    ui._no_foreign_draft(a,nodes)
    for n,role,label in nodes:
        if role=="text" and label=="搜索" and a.Text.get_text(n,0,-1):
            return None
    win = ui.main_window()[0]
    if ui._xdotool("getactivewindow").stdout.strip() != win:
        return None
    row = ui.unique_entry(lists[0],chat)
    if row is None:
        return None
    x,y,w,h = ui._bounds(lists[0],a)
    rx,ry,rw,rh = ui._bounds(row,a)
    if not (rw>0 and rh>0 and x<=rx+rw//2<x+w and y<=ry+rh//2<y+h):
        return None
    row.clear_cache()
    item = Snapshot.from_rows([row.get_name().splitlines()], {chat}).chats.get(chat)
    if not item or item.preview != expected or ui._xdotool("getactivewindow").stdout.strip()!=win:
        return None
    ui._click(row,a)
    time.sleep(.12)
    # Verify the *new* title and message list. The old control paths may now
    # refer to another conversation even when the row kept the same position.
    return ui._chat(ui._walk(app,a,g),chat,a)


def visible_tail(chat, limit=6, *, private_preview=None):
    """Read a verified chat. Selection requires a fresh, authorized private event."""
    from dispatch import load, save
    import wxcal as ui
    a,g = ui._atspi()
    app = ui._app(a)
    cache = "context_paths.json"
    try:
        paths = load(cache,{})
        nodes = _resolve(app,paths,a)
        if nodes[0][1] == "label":
            current = ui._norm(nodes[0][2])
            if current and current != chat:
                # Only skip a costly rediscovery if all controls really belong
                # to a different visible chat. Stale paths still get rebuilt.
                ui._chat(nodes,current,a)
                if private_preview is None:
                    return []
                raise ValueError("private row not selected")
        target = ui._chat(nodes,chat,a)
    except Exception:
        nodes = ui._walk(app,a,g)
        try:
            target = ui._chat(nodes,chat,a)
        except Exception:
            if private_preview is None:
                raise
            target = _select_private(ui,app,nodes,a,g,chat,private_preview)
            if target is None:
                return []
        try:
            save(cache,_paths(target))
        except Exception:
            pass
    target = ui.recheck_chat(target,chat,a,g)
    view = target["messages"]
    view.clear_cache()
    count = view.get_child_count()
    rows = []
    for i in range(max(count-_limit(limit),0),count):
        child = view.get_child_at_index(i)
        child.clear_cache()
        rows.append(child.get_name())
    # Do not rediscover a different target after a window switch mid-read.
    nodes = []
    for key in CONTROLS:
        node = target[key]
        node.clear_cache()
        if not node.get_state_set().contains(a.StateType.SHOWING):
            return []
        nodes.append((node,node.get_role_name(),node.get_name()))
    ui._chat(nodes,chat,a)
    return rows if view.get_child_count()==count else []


def _matches_preview(preview, last):
    """WeChat uses different labels for the same attachment in the list and bubble."""
    preview, last = preview.strip(), last.strip()
    if preview == last:
        return True
    if preview == "[图片]" and last == "图片":
        return True
    if preview.startswith("[文件] "):
        rows = last.splitlines()
        return (len(rows)>=2 and rows[0] in ("文件","[文件]")
                and bool(rows[1]) and preview=="[文件] "+rows[1])
    if preview.startswith("[语音]"):
        from send_voice import parse_voice_duration
        duration = parse_voice_duration(preview)
        return duration is not None and duration == parse_voice_duration(last)
    return False


def read(chat, fp, limit=6):
    from dispatch import ui_lock, transaction
    from delivery import validate, check_row, Rejected
    if not fp:
        return {"obsolete": True}
    limit = _limit(limit)
    try:
        with ui_lock(.04):
            with transaction(.1) as (states, cfg, roles):
                if chat not in roles:
                    return {"obsolete": True}
                st = states.get(chat, {})
                validate(st, roles[chat], fp, time.time())
                pending = st.get("file_jobs",{}).get(fp) or st.get("pending") or {}
                preview = None
                if (roles[chat] in ("owner","trusted","ordinary") and cfg.get("prefetch_private",True) is True
                        and pending.get("event_id")==fp and pending.get("channel")=="A"
                        and not st.get("waiting") and not st.get("sending")):
                    preview = (st.get("snapshot") or {}).get("preview")
                    if pending.get("job") and preview!=pending["trigger"]["text"]:
                        return {"reason":"tail_mismatch"}
            msgs = (visible_tail(chat, limit, private_preview=preview) if preview
                    else visible_tail(chat, limit))
            if msgs:
                check_row(chat, fp)
                if preview and not _matches_preview(preview, msgs[-1]):
                    return {"reason": "tail_mismatch"}
                return {"messages": msgs[-limit:]}
            return {"reason": "not_visible_or_changed"}
    except Rejected as exc:
        if str(exc) in ("no_current_event", "expired", "superseded", "already_confirmed",
                        "not_allowed", "already_claimed", "claim_lost"):
            return {"obsolete": True}
        return {"reason": "row_unverified"}
    except TimeoutError:
        return {"reason": "busy"}
    except Exception as exc:
        return {"reason": type(exc).__name__}


def _record(log, event, start, action, **fields):
    """Diagnostics must never suppress a wake or include desktop text."""
    try:
        log("delivery.jsonl", action=action, event_id=event["trigger"]["fp"],
            elapsed=round(time.monotonic()-start, 3), context=event["context_source"], **fields)
    except (OSError, KeyError, TypeError):
        pass


def enrich(outcome, budget, log):
    if not outcome.startswith(PREFIX):
        return outcome
    start = time.monotonic()
    event = {}
    try:
        batch = json.loads(outcome[len(PREFIX):])
        # Never hold up the first worker in a batch to inspect a single chat.
        # Channel B already includes a scoped read, keep it exactly as supplied.
        for item in batch:
            if item.get("context_source") == "fulltext":
                _record(log, item, start, "context_reused", count=item.get("context_count"))
            elif len(batch) > 1 and item.get("context_source") == "preview":
                _record(log, item, start, "context_fallback", reason="batch")
        if len(batch) != 1 or batch[0].get("context_source") != "preview":
            return outcome
        event = batch[0]
        limit = _limit(event.get("context_read"))
        available = budget - EMIT_RESERVE - (time.monotonic()-start)
        if "expires_at" in event:
            available = min(available, event["expires_at"]-time.time()-SEND_RESERVE)
        if available < .2:
            _record(log, event, start, "context_fallback", reason="budget")
            return outcome
        # Keep chat identifiers off the command line. Kill only this read on timeout.
        cap = PRIVATE_READ if event.get("role") in ("owner","trusted","ordinary") else MAX_READ
        proc = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve())],
                              input=json.dumps([event["chat"], event["trigger"]["fp"], limit]),
                              text=True, capture_output=True, check=True, timeout=min(cap,available))
        data = json.loads(proc.stdout)
        if data.get("obsolete"):
            _record(log, event, start, "context_obsolete", reason="event_changed")
            return None
        msgs = data.get("messages")
        if not msgs or not isinstance(msgs, list) or not all(isinstance(s, str) for s in msgs):
            _record(log, event, start, "context_fallback", reason=data.get("reason", "no_rows"))
            return outcome
        if event.get("unread_span"):
            from file_jobs import recover
            if recover(event,msgs) is False:
                _record(log,event,start,"context_obsolete",reason="withdrawn")
                return None
        event.update(context_source="fulltext",context_at=time.time())
        scope(event, msgs)
        _record(log, event, start, "context_ready", count=event["context_count"],
                primary=len(event["context_msgs"]), requested=limit)
        return PREFIX + json.dumps(batch, ensure_ascii=False)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
        _record(log, event, start, "context_fallback", reason=type(exc).__name__)
        return outcome


if __name__ == "__main__":
    print(json.dumps(read(*json.load(sys.stdin))))
