#!/usr/bin/env python3
"""雾屿监听适配层（独立实现，供 Muse / CowAgent 灵活调用）。

思路来自雾屿主程序 adapters/desktop.py 的 AT-SPI 扫描，但接口独立：
只做三件事——会话列表快照、快照 diff 检测新消息、权限判定；
发送走已安装的 wuyu-wxcal 内核 CLI（0.5.17），不重复实现点击。

权限模型（四档）：
  owner    主人：可聊天、可派活（执行任务）
  trusted  信任联系人：可聊天，派活需主人审批
  ordinary 普通联系人：只能聊天，派活请求直接拒绝
  group    群聊：只能聊天；mention_only=True 时仅被 @ 才回复

未登录/无桌面时 conversations() 返回 {"status": "unavailable", ...}，不抛异常。
"""
from __future__ import annotations

import os
import time
import re
import subprocess
import sys
from dataclasses import dataclass, field

# 已安装的发送内核（wuyu-wxcal 0.5.17）
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "service"))
sys.path.insert(0, "/usr/lib/wuyu-wxcal")

ROLES = ("owner", "trusted", "ordinary", "group")


def _ensure_env():
    """补齐桌面环境变量：DISPLAY 默认 :99，会话总线从 xfce4-session 进程取。"""
    os.environ.setdefault("DISPLAY", ":99")
    os.environ.setdefault("GDK_BACKEND", "x11")

    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        try:
            pid = subprocess.check_output(
                ["pgrep", "-f", "xfce4-session"], text=True
            ).split()[0]
            raw = open(f"/proc/{pid}/environ", "rb").read().decode(errors="ignore")
            for part in raw.split("\0"):
                if part.startswith("DBUS_SESSION_BUS_ADDRESS="):
                    os.environ["DBUS_SESSION_BUS_ADDRESS"] = part.split("=", 1)[1]
        except Exception:
            pass


# ---------- 预览解析（纯函数，可单测） ----------

_BADGE = re.compile(r"^\[(?:(\d+)条|有人@我)\]\s*")


def parse_preview(lines):
    """解析会话列表一行的多行文本 -> (预览文本, 未读数, 是否有人@我)。"""
    unread, tagged = 0, False
    for line in lines:
        value = line.strip()
        while m := _BADGE.match(value):
            if m[1]:
                unread = int(m[1])
            else:
                tagged = True
            value = value[m.end():]
        if value:
            return value, unread, tagged
    return "", unread, tagged


def mentions(text, alias):
    """文本是否 @ 了 alias（引用部分不算）。"""
    body = re.split(r"\r?\n引用 [^\n]+? 的消息\s*[:：]", text or "", maxsplit=1)[0]
    alias = (alias or "").strip().lstrip("@＠").strip()
    return bool(
        alias
        and re.search(r"[@＠]" + re.escape(alias) + r"(?=\s|$|[，。！？、：；,.!?:;])", body)
    )


# ---------- 快照与 diff（纯逻辑，可单测） ----------

@dataclass
class ChatState:
    preview: str = ""
    unread: int = 0
    tagged: bool = False  # 有人@我
    clock_label: str = ""


@dataclass
class Snapshot:
    chats: dict = field(default_factory=dict)  # name -> ChatState；重名时 preview=None

    @classmethod
    def from_rows(cls, rows, allowlist=None):
        """rows: 每行是会话列表项的多行文本列表，第一行是标题。"""
        snap = cls()
        for row in rows:
            if len(row) < 2:
                continue
            title = row[0].strip()
            if allowlist is not None and title not in allowlist:
                continue  # 名单外的会话不解析、不保留预览（隐私）
            if title in snap.chats:
                snap.chats[title].preview = None  # 重名：标记不可靠，不参与 diff
                continue
            try:
                text, count, tagged = parse_preview(row[1:])
                label = row[2].strip() if len(row) > 2 else ""
                if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", label):
                    label = ""
                snap.chats[title] = ChatState(text, count, tagged, label)
            except (ValueError, TypeError, AttributeError):
                snap.chats[title] = ChatState(preview=None)
        return snap


@dataclass
class Change:
    name: str
    preview: str
    unread_delta: int
    new_mention: bool


def diff(old: Snapshot, new: Snapshot):
    """对比两轮快照，返回有新消息的会话。

    判定：预览文本变化，或未读数增加（同文重复发送），或新出现[有人@我]。
    首轮（old 为空）不报，避免把登录同步的历史未读当新消息。
    """
    changes = []
    for name, cur in new.chats.items():
        prev = old.chats.get(name)
        if prev is None or cur.preview is None or prev.preview is None:
            continue
        unread_delta = max(0, cur.unread - prev.unread)
        new_mention = cur.tagged and not prev.tagged
        if cur.preview != prev.preview or unread_delta > 0 or new_mention:
            if cur.preview:
                changes.append(Change(name, cur.preview, unread_delta, new_mention))
    return changes


# ---------- 权限判定（纯函数，可单测） ----------

@dataclass
class Decision:
    allowed: bool
    action: str  # reply / task / approve / refuse / ignore
    reason: str


def judge(role, *, is_task=False, mentioned=False, mention_only=True):
    """按角色判定一条消息如何处理。is_task=派活类请求（执行任务/文件/命令）。"""
    if role not in ROLES:
        return Decision(False, "ignore", "不在名单内，不处理")
    if role == "owner":
        return Decision(True, "task" if is_task else "reply", "主人，最高权限")
    if role == "trusted":
        if is_task:
            return Decision(True, "approve", "信任联系人派活，需主人审批后执行")
        return Decision(True, "reply", "信任联系人，可聊天")
    if role == "ordinary":
        if is_task:
            return Decision(False, "refuse", "普通联系人只能聊天，不能派活")
        return Decision(True, "reply", "普通联系人，可聊天")
    # group
    if is_task:
        return Decision(False, "refuse", "群聊只能聊天，不能派活")
    if mention_only and not mentioned:
        return Decision(False, "ignore", "群聊未被 @，不回复")
    return Decision(True, "reply", "群聊，可聊天")


# ---------- AT-SPI 快照（真实桌面，未登录优雅降级） ----------

_entries = None


def _conversation_list(ui):
    """Use a validated accessibility path across short-lived SSH invocations."""
    import json
    from pathlib import Path
    a,g = ui._atspi()
    app = ui._app(a)
    cache = Path(os.environ.get("WUYU_HOME") or Path(__file__).resolve().parents[1]) / "service/state/atspi_path.json"
    try:
        path = json.loads(cache.read_text())
        node = app
        if isinstance(path,list) and 1 <= len(path) <= 36:
            for i in path:
                if not isinstance(i,int) or not 0<=i<300:
                    raise ValueError("unexpected path")
                node = node.get_child_at_index(i)
            node.clear_cache()
            if (node.get_role_name()=="list" and node.get_name()=="会话"
                    and node.get_state_set().contains(a.StateType.SHOWING)):
                return node
    except Exception:
        pass
    lists = [n for n,r,name in ui._walk(app,a,g) if r=="list" and name=="会话"]
    if len(lists)!=1:
        raise RuntimeError("会话列表不可用")
    try:
        node, path = lists[0], []
        while node.get_role_name()!="application" and len(path)<36:
            path.append(node.get_index_in_parent())
            node=node.get_parent()
        if node.get_role_name()=="application":
            tmp=cache.with_suffix("."+str(os.getpid())+".tmp")
            tmp.write_text(json.dumps(path[::-1]))
            tmp.replace(cache)
    except Exception:
        pass
    return lists[0]


def conversations(allowlist=None):
    """Cache only the list handle. Do not parse or save unlisted previews."""
    global _entries
    _ensure_env()
    try:
        import wxcal as ui
        if _entries is None:
            _entries = _conversation_list(ui)
        _entries.clear_cache()
        if not _entries.get_state_set().contains(ui._atspi()[0].StateType.SHOWING):
            raise RuntimeError("会话列表已隐藏")
        rows = []
        size = _entries.get_child_count()
        if size <= 0:
            raise RuntimeError("会话列表为空")
        skipped = 0
        for i in range(min(100,size)):
            for attempt in range(2):
                try:
                    item = _entries.get_child_at_index(i)
                    item.clear_cache()
                    value = item.get_name()
                    if allowlist is None or value.partition("\n")[0].strip() in allowlist:
                        rows.append(value.splitlines())
                    break
                except Exception:
                    if attempt:
                        skipped += 1
        if skipped == min(100,size):
            raise RuntimeError("会话列表无法读取")
        return "ok", Snapshot.from_rows(rows,allowlist), "partial" if skipped else ""
    except Exception as exc:
        _entries = None
        return "unavailable", None, type(exc).__name__


class TextBlocked(Exception):
    """Fixed diagnostic code. The send button has not been touched."""


def _open_text(ui, a, g, name):
    """Reuse only control paths, never a previous title, composer or window."""
    from context_read import _resolve
    from dispatch import load
    try:
        geometry = ui.main_window()
        if ui._xdotool("getactivewindow").stdout.strip() == geometry[0]:
            nodes = _resolve(ui._app(a), load("context_paths.json", {}), a)
            target = ui._chat(nodes, name, a)
            entries = _conversation_list(ui)
            if entries.get_child_count() <= 300 and ui.unique_entry(entries, name) is not None:
                ui._no_foreign_draft(a, nodes)
                return dict(target=target, geometry=geometry)
    except (KeyError, ValueError, TypeError, AttributeError, OSError, ui.CalibrateError, g.Error):
        pass
    # Qt can rebuild the chat controls while opening. Only retry discovery,
    # never insertion or a click. Never clear an existing draft or search.
    for attempt in range(2):
        try:
            return ui.open_chat(name, require_clean_composer=True)
        except ui.CalibrateError as exc:
            reason = str(exc)
            if "草稿" in reason:
                raise TextBlocked("draft_present") from exc
            if "同名" in reason:
                raise TextBlocked("ambiguous_chat") from exc
            if "搜索框有其他内容" in reason:
                raise TextBlocked("search_in_use") from exc
            if attempt or "未就绪" not in reason:
                raise TextBlocked("chat_unavailable") from exc
            time.sleep(.12)


def _compose_text(ui, a, g, opened, name, text, guard):
    """One insert, one verified click. A slow Qt repaint cannot trigger Enter."""
    target = opened["target"]
    main = opened["geometry"][0]

    def current():
        nonlocal target
        target = ui.recheck_chat(target, name, a, g)
        if ui._xdotool("getactivewindow").stdout.strip() != main:
            raise TextBlocked("focus_lost")
        return a.Text.get_text(target["input"], 0, -1)

    guard()
    if current() != "":
        raise TextBlocked("draft_present")
    target["input"].get_component_iface().grab_focus()
    if current() != "":
        raise TextBlocked("draft_changed")
    editor = target["input"]
    if not a.EditableText.set_text_contents(editor, text):
        raise TextBlocked("insert_failed")
    clicked = False
    try:
        ready = time.monotonic() + .8
        while True:
            value = current()
            if value == text and target["send"].get_state_set().contains(a.StateType.ENABLED):
                break
            if value not in ("", text):
                raise TextBlocked("draft_changed")
            if time.monotonic() >= ready:
                raise TextBlocked("send_disabled")
            time.sleep(.04)
        guard()
        if current() != text or target["input"] != editor:
            raise TextBlocked("draft_changed")
        if not target["send"].get_state_set().contains(a.StateType.ENABLED):
            raise TextBlocked("send_disabled")
        clicked = True
        ui._click(target["send"], a)
        until = time.monotonic()+1.6
        while True:
            value = current()
            if value == "":
                return True, "sent"
            if value != text or time.monotonic() >= until:
                return False, "composer_not_cleared"
            time.sleep(.07)
    except (ui.CalibrateError, g.Error, TextBlocked) as exc:
        if clicked:
            return False, "post_click_unverified"
        raise
    finally:
        if not clicked:
            try:
                if current() == text and target["input"] == editor:
                    a.EditableText.set_text_contents(editor, "")
            except Exception:
                pass  # Never touch an unverified or foreign draft.


def checked_text(name, text, guard):
    _ensure_env()
    import wxcal as ui
    a, g = ui._atspi()
    with ui._desktop_lock():
        try:
            opened = _open_text(ui, a, g, name)
            return _compose_text(ui, a, g, opened, name, text, guard)
        except (ui.CalibrateError, g.Error) as exc:
            raise TextBlocked("controls_changed") from exc


def send_text(name, text, state_dir=None, fp=None):
    from delivery import deliver
    result = deliver(name, text, fp)
    return result["ok"], result["result"]


def read_messages(name, limit=20):
    """Verify each page's chat, keep repeated messages and restore the latest tail."""
    _ensure_env()
    try:
        import wxcal as ui
        from group_trigger import join_pages
        a,g = ui._atspi()
        opened = ui.open_chat(name, require_clean_composer=True)
        def bubbles():
            target = ui.recheck_chat(opened["target"],name,a,g)
            opened["target"] = target
            view = target["messages"]
            view.clear_cache()
            rows = []
            for i in range(view.get_child_count()):
                child = view.get_child_at_index(i)
                child.clear_cache()
                rows.append(child.get_name())
            return rows

        def scroll(n, key):
            target = ui.recheck_chat(opened["target"],name,a,g)
            if ui._xdotool("getactivewindow").stdout.strip()!=opened["geometry"][0]:
                raise RuntimeError("focus lost")
            x,y,w,h = ui._bounds(target["messages"],a)
            ui._xdotool("mousemove",str(x+w//2),str(y+h//2),"click","--repeat",
                        str(n),"--delay","55",key)
            time.sleep(.22)

        limit = max(1,min(20,int(limit)))
        rows = bubbles()
        if limit<=6 or len(rows)>=limit:
            return True, rows[-limit:]
        steps, tail = 0, rows[-6:]
        try:
            for _ in range(6):
                steps += 4
                scroll(4,"4")
                merged = join_pages(bubbles(),rows)
                if len(merged)<=len(rows):
                    break
                rows = merged
                if len(rows)>=limit:
                    break
        finally:
            if steps:
                scroll(steps+5,"5")
        if bubbles()[-6:] != tail:
            return False,"message tail changed"
        return True,rows[-limit:]
    except Exception as exc:
        return False,type(exc).__name__

def _composer_text():
    """读当前会话输入框文本；读不到返回 None。"""
    _ensure_env()

    try:
        import wxcal as ui

        a, g = ui._atspi()
        app = ui._app(a)
        nodes = ui._walk(app, a, g)
        for n, r, name in nodes:
            if r == "text" and name != "搜索" and "EditableText" in n.get_interfaces():
                return a.Text.get_text(n, 0, -1)
    except Exception:
        return None
    return None


def _calibrated_click(x, y, button=1):
    """AT-SPI 坐标按 100/96 缩放校准后点击（本机虚拟显示器实测）。"""
    _ensure_env()
    scale = 100 / 96
    cx, cy = int(x * scale), int(28 + (y - 27) * scale)
    subprocess.run(
        ["xdotool", "mousemove", str(cx), str(cy), "click", str(button)],
        env=dict(os.environ), timeout=10,
    )
    return cx, cy


def send_image(name, path, guard=lambda: None):
    """剪贴板粘贴发图：切会话 -> xclip 载入图片 -> Ctrl+V -> 回车 -> 核对。"""
    import time

    _ensure_env()
    env = dict(os.environ)
    mime = "image/png" if str(path).lower().endswith(".png") else "image/jpeg"
    p = subprocess.run(["wuyu-wxcal", "open", name], capture_output=True,
                       text=True, timeout=30, env=env)
    if p.returncode != 0:
        return False, (p.stderr or p.stdout or "").strip()
    if _composer_text():
        return False, "输入框已有草稿，已取消"
    clip = subprocess.Popen(
        ["xclip", "-selection", "clipboard", "-t", mime, "-i", str(path)], env=env)
    try:
        time.sleep(0.5)
        guard()
        subprocess.run(["xdotool", "key", "ctrl+v"], env=env, timeout=10)
        time.sleep(1.5)
        guard()
        subprocess.run(["xdotool", "key", "Return"], env=env, timeout=10)
        time.sleep(2)
    finally:
        clip.terminate()
    ok, msgs = read_messages(name, limit=3)
    if ok and msgs and msgs[-1].strip() == "图片":
        return True, "sent image"
    return False, f"未确认图片发出，最后消息：{msgs[-1] if ok and msgs else msgs}"


def send_file(name, path, guard=lambda: None):
    """Use the native file picker. Reject unknown attachments before clicking."""
    from file_send import send, FileBlocked
    _ensure_env()
    try:
        return send(name, path, guard)
    except FileBlocked as exc:
        raise TextBlocked(str(exc)) from exc


def receive_latest_media(name, out_dir=None):
    """另存会话里最近一条图片/文件气泡到本地，返回 (ok, 路径或错误)。"""
    import time
    import uuid
    from pathlib import Path

    _ensure_env()
    env = dict(os.environ)
    ok, msgs = read_messages(name, limit=20)
    if not ok:
        return False, msgs
    # 找最近一条媒体气泡的下标（从尾部数）
    idx = None
    kind = filename = None
    for i in range(len(msgs) - 1, -1, -1):
        lines = msgs[i].strip().splitlines()
        if lines and lines[0] == "图片":
            idx, kind, filename = i, "image", "image.jpg"
            break
        if len(lines) >= 2 and lines[0] in ("文件", "[文件]"):
            idx, kind, filename = i, "file", lines[1].strip()
            break
    if idx is None:
        return False, "最近消息里没有图片/文件"
    out = Path(out_dir or os.environ.get("WUYU_INBOX") or os.path.expanduser("~/wuyu-desktop/inbox"))
    out.mkdir(parents=True, exist_ok=True)
    dest = out / f"{uuid.uuid4().hex[:8]}-{filename}"
    # 定位气泡控件并右键
    import wxcal as ui

    a, g = ui._atspi()
    app = ui._app(a)
    nodes = ui._walk(app, a, g)
    msg_list = next(n for n, r, nm in nodes if r == "list" and nm == "消息")
    msg_list.clear_cache()
    total = msg_list.get_child_count()
    item = msg_list.get_child_at_index(total - len(msgs) + idx)
    item.clear_cache()
    x, y, w, h = ui._bounds(item, a)
    # 气泡行是全宽的：自己发的在右侧、对方发的在左侧，两个位置都试
    menu_item = None
    for click_x in (x + w - 200, x + 180):
        _calibrated_click(click_x, y + h // 2, button=3)
        time.sleep(0.8)
        app.clear_cache()
        for _ in range(8):
            nodes = ui._walk(app, a, g)
            for n, r, nm in nodes:
                if r == "menu item" and nm in ("另存为...", "另存为", "另存为…", "图片另存为..."):
                    menu_item = n
                    break
            if menu_item:
                break
            time.sleep(0.25)
        if menu_item:
            break
        subprocess.run(["xdotool", "key", "Escape"], env=env, timeout=10)
        time.sleep(0.3)
    if not menu_item:
        subprocess.run(["xdotool", "key", "Escape"], env=env, timeout=10)
        return False, "右键菜单里没有另存为"
    bx, by, bw, bh = ui._bounds(menu_item, a)
    _calibrated_click(bx + bw // 2, by + bh // 2)
    time.sleep(1)
    # 另存对话框：Ctrl+L 或直接打路径后回车（Qt 文件对话框支持输入路径）
    subprocess.run(["xdotool", "key", "ctrl+l"], env=env, timeout=10)
    time.sleep(0.3)
    subprocess.run(["xdotool", "type", "--delay", "5", str(dest)], env=env, timeout=30)
    time.sleep(0.3)
    subprocess.run(["xdotool", "key", "Return"], env=env, timeout=10)
    for _ in range(40):
        time.sleep(0.25)
        if dest.is_file() and dest.stat().st_size:
            return True, str(dest)
    return False, "未确认附件已保存"


if __name__ == "__main__":
    import json as _json

    if len(sys.argv) >= 3 and sys.argv[1] == "read":
        ok, result = read_messages(sys.argv[2], int(sys.argv[3]) if len(sys.argv)>3 else 20)
        print(_json.dumps({"ok": ok, "messages": result}, ensure_ascii=False))
    elif sys.argv[1:2] in (["search-sticker"], ["send-sticker"]):
        _ensure_env()
        from stickers import cli
        sys.exit(cli(sys.argv[1], sys.argv[2:]))
    elif len(sys.argv) >= 4 and sys.argv[1] in ("send","send-image","send-file"):
        from delivery import cli
        sys.exit(cli(sys.argv[2],sys.argv[3],sys.argv[4:],sys.argv[1]))
    elif len(sys.argv) >= 3 and sys.argv[1] == "receive":
        ok, result = receive_latest_media(sys.argv[2])
        print(_json.dumps({"ok": ok, "result": result}, ensure_ascii=False))
    else:
        status, snap, note = conversations()
        print(status, note, f"chats={len(snap.chats) if snap else 0}")
