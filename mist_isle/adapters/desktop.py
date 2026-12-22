"""User-session WeChat adapter. No database, key extraction or third-party service."""

import asyncio
import logging
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from .. import wxcal as ui
from ..models import Inbound

log = logging.getLogger(__name__)


def preview_text(lines):
    # Some Linux versions put the unread count on its own accessible line.
    for line in lines:
        value = re.sub(r"^\[\d+条\]\s*", "", line.strip())
        if value:
            return value
    return ""


def conversations():
    a, g = ui._atspi()
    nodes = ui._walk(ui._app(a), a, g)
    lists = [n for n, r, name in nodes if r == "list" and name == "会话"]
    if len(lists) != 1:
        raise ui.Unavailable("请登录微信并显示会话列表")
    result = {}
    entries = lists[0]
    for i in range(min(100, entries.get_child_count())):
        item = entries.get_child_at_index(i)
        item.clear_cache()
        row = item.get_name().splitlines()
        if len(row) >= 2:
            title = row[0].strip()
            result[title] = None if title in result else preview_text(row[1:])
    return result


def side(item, a):
    """Qt exposes a full-width item. Check only the avatar margins in memory."""
    import gi

    gi.require_version("Gdk", "3.0")
    gi.require_version("GdkX11", "3.0")
    from gi.repository import Gdk, GdkX11

    x, y, w, h = ui._bounds(item, a)
    if w < 300 or h < 35 or x < 0 or y < 0:
        return None
    display = Gdk.Display.get_default()
    if not isinstance(display, GdkX11.X11Display):
        raise ui.Unavailable("桌面直连需要 X11 或 XWayland")
    wid, bx, by, bw, bh = ui.main_window()
    if not (bx <= x and x + w <= bx + bw + 2 and by <= y and y + h <= by + bh + 2):
        return None
    # Sample the client surface, never other applications covering the window.
    window = GdkX11.X11Window.foreign_new_for_display(display, int(wid))
    if not window:
        return None

    def contrast(left):
        pix = Gdk.pixbuf_get_from_window(window, left - bx, y - by + 7, 48, min(40, h - 10))
        if not pix:
            raise ui.Unavailable("无法读取消息方向")
        colors = pix.get_pixels()[:: pix.get_n_channels()]
        return max(colors) - min(colors)

    left, right = contrast(x + 9), contrast(x + w - 57)
    if left > 45 and right < 22:
        return "in"
    if right > 45 and left < 22:
        return "out"
    return None


def latest(name, a, g):
    target = ui._chat(ui._walk(ui._app(a), a, g), name, a)
    msgs = target["messages"]
    msgs.clear_cache()
    n = msgs.get_child_count()
    if n < 1:
        return None, "", ()
    last = msgs.get_child_at_index(n - 1)
    last.clear_cache()
    tail = tuple(msgs.get_child_at_index(i).get_name() for i in range(max(n - 4, 0), n))
    return side(last, a), last.get_name().strip(), (n, tail)


def mentions(text, alias):
    return bool(alias and re.search(r"@" + re.escape(alias) + r"(?=\s|$|[，。！？,.!?])", text))


def matches(preview, text):
    preview = preview_text(preview.splitlines())
    return preview == text or preview.endswith(("：" + text, ": " + text, "： " + text))


def read_new(name, preview):
    with ui._desktop_lock():
        a, g = ui._atspi()
        ui.open_chat(name, require_clean_composer=True)
        direction, text, _ = latest(name, a, g)
        if direction != "in" or not text or text.startswith("["):
            return ""
        if not matches(preview, text):
            return ""
        return text


def deliver(name, text):
    with ui._desktop_lock():
        a, g = ui._atspi()
        opened = ui.open_chat(name, require_clean_composer=True)
        _, _, before = latest(name, a, g)
        ui._send_text_locked(a, g, ui.DEFAULT_STATE_DIR, name, text, opened=opened)
        for _ in range(3):
            direction, echo, after = latest(name, a, g)
            if direction == "out" and echo == text.strip() and before != after:
                return True
            time.sleep(0.35)
        return False


class DesktopAdapter:
    def __init__(self, cfg, on_inbound, *_):
        self.routes = {r["name"]: r for r in cfg["contacts"] if r["channel"] == "wechat"}
        self.route_names = {r["id"]: n for n, r in self.routes.items()}
        self.alias = cfg.get("alias", "")
        self.on_inbound = on_inbound
        self.account_id = ""
        self.previous = {}
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.task = None

    async def call(self, func, *args):
        return await asyncio.get_running_loop().run_in_executor(self.pool, func, *args)

    async def start(self):
        self.task = asyncio.create_task(self.run())

    async def stop(self):
        if self.task:
            self.task.cancel()
        self.pool.shutdown(wait=False, cancel_futures=True)

    def changes(self, snapshot):
        current = {k: v for k, v in snapshot.items() if k in self.routes and v is not None}
        changed = [
            (k, v) for k, v in current.items() if v and k in self.previous and self.previous[k] != v
        ]
        self.previous = current
        return changed

    async def run(self):
        while True:
            try:
                snapshot = await self.call(conversations)
                self.account_id = "desktop"
                for name, preview in self.changes(snapshot):
                    route = self.routes[name]
                    group = route["role"] in ("ordinary", "free")
                    if route["role"] == "ordinary" and not mentions(preview, self.alias):
                        continue
                    try:
                        text = await self.call(read_new, name, preview)
                    except ui.CalibrateError:
                        log.warning("会话或草稿未通过检查，已跳过本条")
                        continue
                    if text and (route["role"] != "ordinary" or mentions(text, self.alias)):
                        self.on_inbound(
                            Inbound(
                                channel="wechat",
                                account_id=self.account_id,
                                conversation_type="group" if group else "direct",
                                chat_id=route["id"],
                                chat_name=name,
                                sender_id=route["id"] if not group else "unknown",
                                text=text,
                                msg_id=uuid.uuid4().hex,
                                role="owner" if route["role"] == "owner" else "chat",
                                group_mode=route["role"] if group else None,
                            )
                        )
                await asyncio.sleep(1.2)
            except Exception as exc:
                self.account_id = ""
                self.previous.clear()
                log.warning("桌面读取暂停 · %s", type(exc).__name__)
                await asyncio.sleep(6)

    async def send_step(self, row, step, ui_lock):
        name = self.route_names.get(row["chat_id"])
        if not name or name != row["chat_name"] or step["kind"] != "text":
            raise ValueError("目标不在名单内或类型不支持")
        async with ui_lock:
            ok = await self.call(deliver, name, step["text"])
        step["status"] = "confirmed" if ok else "uncertain"
        if ok:
            step["receipt"] = "desktop-echo"
