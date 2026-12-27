"""Bound the single-chat desktop read. Never hold the poll state lock during it."""
import json
from pathlib import Path
import subprocess
import sys
import time

PREFIX = "WAKE new_messages "
CONTROLS = ("title", "messages", "input", "send")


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


def visible_tail(chat):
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
    for i in range(max(count-6,0),count):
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


def read(chat, fp):
    from dispatch import ui_lock, transaction
    from delivery import validate, check_row, Rejected
    try:
        with ui_lock(.04):
            with transaction(.1) as (states, _, roles):
                if chat not in roles:
                    return {"obsolete": True}
                validate(states.get(chat, {}), roles[chat], fp, time.time())
            msgs = visible_tail(chat)
            if msgs:
                check_row(chat, fp)
                return {"messages": msgs[-6:]}
    except Rejected as exc:
        return {"obsolete": str(exc) in ("no_current_event", "expired", "superseded", "not_allowed")}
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
        # Keep chat identifiers off the command line. Kill only this read on timeout.
        proc = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve())],
                              input=json.dumps([event["chat"], event["trigger"]["fp"]]),
                              text=True, capture_output=True, check=True, timeout=min(1.8,budget))
        data = json.loads(proc.stdout)
        if data.get("obsolete"):
            return None
        msgs = data.get("messages")
        if not msgs:
            return outcome
        event.update(context_msgs=msgs,context_source="fulltext",context_at=time.time())
        log("delivery.jsonl", action="context_ready", event_id=event["trigger"]["fp"],
            elapsed=round(time.monotonic()-start,3))
        return PREFIX + json.dumps(batch, ensure_ascii=False)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        log("delivery.jsonl", action="context_fallback", reason=type(exc).__name__)
        return outcome


if __name__ == "__main__":
    print(json.dumps(read(*json.load(sys.stdin))))
