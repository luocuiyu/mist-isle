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
    for key in CONTROLS:
        path = paths[key]
        if not isinstance(path,list) or not 1 <= len(path) <= 36:
            raise ValueError("invalid desktop path")
        node = app
        for index in path:
            if type(index) is not int or not 0 <= index < 300:
                raise ValueError("invalid child")
            node = node.get_child_at_index(index)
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
        target = ui._chat(_resolve(app,paths,a),chat,a)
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
    except Rejected as exc:
        return {"obsolete": str(exc) in ("no_current_event", "expired", "superseded","already_confirmed",
                                         "not_allowed", "already_claimed", "claim_lost")}
    except Exception:
        # Desktop changes, inactive conversations and busy windows use the normal reader.
        pass
    return {}


def enrich(outcome, budget, log):
    if not outcome.startswith(PREFIX) or budget < .2:
        return outcome
    start = time.monotonic()
    try:
        batch = json.loads(outcome[len(PREFIX):])
        if len(batch) != 1 or batch[0].get("context_source") != "preview":
            return outcome
        event = batch[0]
        limit = _limit(event.get("context_read"))
        # Keep chat identifiers off the command line. Kill only this read on timeout.
        proc = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve())],
                              input=json.dumps([event["chat"], event["trigger"]["fp"], limit]),
                              text=True, capture_output=True, check=True, timeout=min(1.8,budget))
        data = json.loads(proc.stdout)
        if data.get("obsolete"):
            return None
        msgs = data.get("messages")
        if not msgs:
            return outcome
        event.update(context_source="fulltext",context_at=time.time())
        scope(event, msgs)
        log("delivery.jsonl", action="context_ready", event_id=event["trigger"]["fp"],
            elapsed=round(time.monotonic()-start,3), count=event["context_count"],
            primary=len(event["context_msgs"]), requested=limit)
        return PREFIX + json.dumps(batch, ensure_ascii=False)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        log("delivery.jsonl", action="context_fallback", reason=type(exc).__name__)
        return outcome


if __name__ == "__main__":
    print(json.dumps(read(*json.load(sys.stdin))))
