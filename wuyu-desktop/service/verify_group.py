"""Read-only Muse test group monitor. Run beside group_trigger.py in service/."""
import argparse
import copy
import fcntl
import json
import os
from pathlib import Path
import sys
import subprocess
import time

from group_trigger import configure, scan, mention, fingerprint, join_pages

ROOT = Path(__file__).resolve().parent.parent
CHAT = "测试"
VERIFY_TITLE = ""


def load(path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf8"))


def atomic(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf8")
    tmp.replace(path)


def log(path, value):
    with path.open("a", encoding="utf8") as file:
        print(json.dumps(value, ensure_ascii=False), file=file)


def process(directory, state, row, ts, read):
    candidate = copy.deepcopy(state)
    if not state and row.get("preview") is not None:
        # Do not resurrect old mentions from before start.
        candidate["processed"] = {fingerprint(CHAT, s): ts for s in read(20) if mention(s)}
    result = scan(candidate, CHAT, row, ts, read)
    if "preview" in result:
        log(directory / "preview_events.jsonl", result["preview"])
    if "msgs" in result:
        log(directory / "fulltext.jsonl", dict(ts=ts, chat=CHAT, **result))
    if result["triggered"]:
        log(directory / "decisions.jsonl", dict(ts=ts, dry_run=True,
                                                pending=candidate["pending"],
                                                ctx=candidate.get("mention_ctx")))
    if state.get("snapshot") != candidate.get("snapshot") or "preview" in result or (
            "pending" in state and "pending" not in candidate):
        for src, dst in [("pending", "pending"), ("mention_ctx", "mention_ctx"),
                         ("processed", "processed_at_fps")]:
            atomic(directory / (dst + ".json"), {CHAT: candidate[src]} if src in candidate else {})
        atomic(directory / "checkpoint.json", candidate)
    state.clear()
    state.update(candidate)
    return result


class TestList:
    """Cache only the AT-SPI list handle. Refresh each item before reading."""
    def __init__(self):
        self.entries = None

    def sample(self):
        import wxcal
        from listener import Snapshot
        if self.entries is None:
            a, g = wxcal._atspi()
            nodes = wxcal._walk(wxcal._app(a), a, g)
            lists = [n for n, role, name in nodes if role == "list" and name == "会话"]
            if len(lists) != 1:
                raise RuntimeError("ambiguous conversation list")
            self.entries = lists[0]
        self.entries.clear_cache()
        rows = []
        for i in range(min(100, self.entries.get_child_count())):
            item = self.entries.get_child_at_index(i)
            item.clear_cache()
            parts = item.get_name().splitlines()
            if parts[:1] == [CHAT]:
                rows.append(parts)
        row = Snapshot.from_rows(rows, [CHAT]).chats.get(CHAT)
        if row is None or row.preview is None:
            raise RuntimeError("test group absent or ambiguous")
        return vars(row)


def visible_messages():
    import wxcal
    a, g = wxcal._atspi()
    nodes = wxcal._walk(wxcal._app(a), a, g)
    if not any(role == "label" and name == VERIFY_TITLE for _, role, name in nodes):
        raise RuntimeError("unexpected chat header")
    lists = [n for n, role, name in nodes if role == "list" and name == "消息"]
    if len(lists) != 1:
        raise RuntimeError("ambiguous message list")
    view = lists[0]
    view.clear_cache()
    rows = []
    for index in range(view.get_child_count()):
        item = view.get_child_at_index(index)
        item.clear_cache()
        rows.append(item.get_name())
    return rows, wxcal._bounds(view, a)


def history(n):
    """Only scroll a verified test group. Restore its tail even on failure."""
    messages, bounds = visible_messages()
    if len(messages) >= n:
        return messages[-n:]

    def scroll(count, button):
        x, y, w, h = bounds
        subprocess.run(["xdotool", "mousemove", str(x + w // 2), str(y + h // 2),
                        "click", "--repeat", str(count), "--delay", "65", button],
                       timeout=6, check=True)
        time.sleep(.35)

    steps = 0
    tail = messages[-6:]
    try:
        for _ in range(8):
            steps += 4
            scroll(4, "4")
            older, bounds = visible_messages()
            merged = join_pages(older, messages)
            if len(merged) <= len(messages):
                break
            messages = merged
            if len(messages) >= n:
                break
    finally:
        _, bounds = visible_messages()
        scroll(steps + 5, "5")
        restored, _ = visible_messages()
        if restored[-6:] != tail:
            raise RuntimeError("message tail changed during expansion")
    return messages[-n:]


def monitor(directory, seconds):
    sys.path.insert(0, str(ROOT / "adapter"))
    from listener import _ensure_env, read_messages
    _ensure_env()
    sampler = TestList()
    global CHAT, VERIFY_TITLE
    cfg = load(Path(os.environ.get("WUYU_CONFIG") or ROOT / "config.json"), {})
    configure(cfg.get("account","Muse"), cfg.get("owner",""))
    CHAT = cfg.get("verify_group", "测试")
    count = cfg.get("verify_members", 3)
    if not CHAT or cfg.get("groups", {}).get(CHAT) != "group" or not isinstance(count,int) or count<2:
        raise RuntimeError("check verify_group, verify_members and groups in config.json")
    VERIFY_TITLE = f"{CHAT}({count})"
    state = load(directory / "checkpoint.json", {})
    # After a restart, absence of samples must not count as a short gap.
    if state:
        state["scanned_at"] = 0
    end = time.monotonic() + seconds
    errors, scans, failures = 0, 0, 0
    started = last = time.monotonic()
    heartbeat = started
    longest = 0
    with open("/tmp/wuyu-ui.lock", "a") as lock:
        def read(n):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                ok, _ = read_messages(CHAT, 1)
                if not ok:
                    raise RuntimeError("test group unavailable")
                return history(n)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
        def report(status):
            atomic(directory / "health.json", dict(status=status, ts=time.time(), scans=scans,
                   errors=failures, seconds=round(time.monotonic() - started, 3),
                   longest_interval=round(longest, 3), dry_run=True))

        while time.monotonic() < end and not (directory / "stop").exists():
            tick = time.monotonic()
            try:
                row = sampler.sample()
                sampled = time.monotonic()
                if scans:
                    longest = max(longest, sampled - last)
                last = sampled
                result = process(directory, state, row, time.time(), read)
                scans += 1
                if result["triggered"] or scans == 1:
                    print("DRY_RUN", scans, result["reads"], result["triggered"], flush=True)
                if sampled >= heartbeat or result["triggered"]:
                    report("running")
                    heartbeat = sampled + 30
                errors = 0
            except Exception as exc:
                sampler.entries = None
                errors += 1
                failures += 1
                report("retrying" if errors < 3 else "failed")
                print("scan_error", type(exc).__name__, str(exc)[:80], flush=True)
                if errors >= 3:
                    raise
                time.sleep(1)
            time.sleep(max(0, tick + .3 - time.monotonic()))
    report("completed" if time.monotonic() >= end else "stopped")
    print("completed", scans, flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--seconds", type=int, default=60)
    args = parser.parse_args(argv)
    os.umask(0o077)
    directory = args.state.resolve()
    if directory == (ROOT / "service/state").resolve():
        parser.error("use a separate dry-run state directory")
    directory.mkdir(exist_ok=True, parents=True)
    with (directory / "monitor.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        monitor(directory, args.seconds)


if __name__ == "__main__":
    main()
