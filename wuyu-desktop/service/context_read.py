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


def visible_tail(chat, limit=6):
    """Read only an already-visible, verified chat. A timeout cannot leave a search draft."""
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
                return []
        target = ui._chat(nodes,chat,a)
    except Exception:
        target = ui._chat(ui._walk(app,a,g),chat,a)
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


def read(chat, fp, limit=6):
    from dispatch import ui_lock, transaction
    from delivery import validate, check_row, Rejected
    if not fp:
        return {"obsolete": True}
    limit = _limit(limit)
    try:
        with ui_lock(.04):
            with transaction(.1) as (states, _, roles):
                if chat not in roles:
                    return {"obsolete": True}
                validate(states.get(chat, {}), roles[chat], fp, time.time())
            msgs = visible_tail(chat, limit)
            if msgs:
                check_row(chat, fp)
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
        proc = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve())],
                              input=json.dumps([event["chat"], event["trigger"]["fp"], limit]),
                              text=True, capture_output=True, check=True, timeout=min(MAX_READ,available))
        data = json.loads(proc.stdout)
        if data.get("obsolete"):
            _record(log, event, start, "context_obsolete", reason="event_changed")
            return None
        msgs = data.get("messages")
        if not msgs or not isinstance(msgs, list) or not all(isinstance(s, str) for s in msgs):
            _record(log, event, start, "context_fallback", reason=data.get("reason", "no_rows"))
            return outcome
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
