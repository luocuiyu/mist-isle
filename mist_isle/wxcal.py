"""AT-SPI navigation, title verification and draft-safe text delivery."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import subprocess
import tempfile
import time
from collections import deque
from pathlib import Path

DEFAULT_STATE_DIR = str(Path.home() / ".local/share/mist-isle/ui")


@contextlib.contextmanager
def _desktop_lock():
    """One WeChat window: serialise fast-path actions across mist_isle processes."""
    path = os.path.join(tempfile.gettempdir(), f"mist_isle-wechat-{os.getuid()}.lock")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


class Unavailable(RuntimeError):
    """No desktop / AT-SPI here: caller should fall back to ui_bridge /calibrate."""


class CalibrateError(RuntimeError):
    """WeChat could not be driven to calibrate this chat."""


def _atspi():
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        raise Unavailable("没有图形会话")
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        raise Unavailable("没有会话总线（DBUS_SESSION_BUS_ADDRESS）")
    try:
        import gi

        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi, GLib
    except Exception as e:  # noqa: BLE001
        raise Unavailable(f"AT-SPI 不可用：{e}")
    return Atspi, GLib


def _app(Atspi):
    desktop = Atspi.get_desktop(0)
    for i in range(desktop.get_child_count()):
        app = desktop.get_child_at_index(i)
        if app.get_name().lower() == "wechat":
            return app
    raise Unavailable("AT-SPI 里找不到微信（可能未登录或窗口未启动）")


def available() -> bool:
    try:
        Atspi, _ = _atspi()
        _app(Atspi)
        return True
    except Unavailable:
        return False


def _xdotool(*args: str, check: bool = True, timeout: float = 5.0) -> subprocess.CompletedProcess:
    p = subprocess.run(["xdotool", *args], capture_output=True, text=True, timeout=timeout)
    if check and p.returncode != 0:
        raise CalibrateError(f"xdotool {args[0]} 失败：{(p.stderr or '').strip()[:120]}")
    return p


def _geometry(wid: str) -> tuple[int, int, int, int]:
    out = _xdotool("getwindowgeometry", "--shell", wid).stdout
    vals = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    return int(vals["X"]), int(vals["Y"]), int(vals["WIDTH"]), int(vals["HEIGHT"])


def main_window() -> tuple[str, int, int, int, int]:
    """Locate the main WeChat window without changing focus; return (wid, x, y, w, h)."""
    ids = _xdotool("search", "--class", "^wechat$").stdout.split()
    best = None
    for wid in ids:
        try:
            x, y, w, h = _geometry(wid)
        except (CalibrateError, KeyError, ValueError):
            continue
        if w >= 700 and h >= 500 and (best is None or w * h > best[0]):
            best = (w * h, wid, x, y, w, h)
    if not best:
        raise CalibrateError("找不到微信主窗口，请确认电脑微信已登录且窗口没有最小化")
    return best[1:]


def activate_window():
    wid, *_ = main_window()
    _xdotool("windowmap", wid, "windowactivate", "--sync", wid)
    x, y, w, h = _geometry(wid)
    return wid, x, y, w, h


def _walk(app, Atspi, GLib) -> list[tuple]:
    """Showing nodes only; the 会话/消息 lists are returned but not expanded."""
    out = []
    pending = deque([app])
    visited = 0
    while pending and visited < 4000:
        node = pending.popleft()
        visited += 1
        try:
            if not node.get_state_set().contains(Atspi.StateType.SHOWING):
                continue
            role = node.get_role_name()
            name = node.get_name() if role in ("list", "text", "label", "push button", "frame") else ""
            out.append((node, role, name))
            if role == "list" and name in ("会话", "消息"):
                continue
            count = node.get_child_count()
            for i in range(min(count, 300)):
                pending.append(node.get_child_at_index(i))
        except GLib.Error:
            continue
    return out


def _bounds(node, Atspi) -> tuple[int, int, int, int]:
    r = node.get_component_iface().get_extents(Atspi.CoordType.SCREEN)
    return r.x, r.y, r.width, r.height


def _click(node, Atspi) -> None:
    node.clear_cache()
    if not node.get_state_set().contains(Atspi.StateType.SHOWING):
        raise CalibrateError("微信目标控件已隐藏")
    x, y, w, h = _bounds(node, Atspi)
    if w <= 0 or h <= 0:
        raise CalibrateError("微信目标控件位置无效")
    _xdotool("mousemove", str(x + w // 2), str(y + h // 2), "click", "1")


def _norm(text: str) -> str:
    return re.sub(r"[（(]\d+[）)]$", "", (text or "").strip()).strip()


def _chat(ns, name: str, Atspi) -> dict:
    msgs = [n for n, r, nm in ns if r == "list" and nm == "消息"]
    if len(msgs) != 1:
        raise CalibrateError("微信消息列表未就绪，请确认已登录")
    mx, my, mw, mh = _bounds(msgs[0], Atspi)
    labels = []
    for n, r, nm in ns:
        if r == "label" and _norm(nm) == name:
            try:
                bx, by, bw, _ = _bounds(n, Atspi)
            except Exception:  # noqa: BLE001
                continue
            if mx <= bx < mx + mw and my - 90 <= by < my:
                labels.append((bw, n))
    if not labels:
        raise CalibrateError("当前微信聊天标题与目标不一致")
    editors = []
    for n, r, nm in ns:
        if r == "text" and nm != "搜索":
            try:
                if "EditableText" not in n.get_interfaces():
                    continue
                bx, by, bw, bh = _bounds(n, Atspi)
            except Exception:  # noqa: BLE001
                continue
            if mx <= bx < mx + mw and by >= my + mh - 5:
                editors.append(n)
    if len(editors) != 1:
        raise CalibrateError("微信输入框未就绪，请确认已登录")
    ex, ey, ew, eh = _bounds(editors[0], Atspi)
    sends = []
    for n, r, nm in ns:
        if r == "push button" and nm == "发送":
            try:
                bx, by, bw, bh = _bounds(n, Atspi)
            except Exception:  # noqa: BLE001
                continue
            if by >= ey:
                sends.append(n)
    if len(sends) != 1:
        raise CalibrateError("微信发送按钮未就绪")
    return {
        "title": min(labels, key=lambda t: t[0])[1],
        "messages": msgs[0],
        "input": editors[0],
        "send": sends[0],
    }


def _results(ns, name: str, Atspi) -> list:
    hits = []
    for n, r, nm in ns:
        if r != "list" or nm in ("会话", "消息"):
            continue
        section = None
        try:
            count = n.get_child_count()
        except Exception:  # noqa: BLE001
            continue
        for i in range(min(count, 300)):
            try:
                row = n.get_child_at_index(i)
                label = row.get_name()
            except Exception:  # noqa: BLE001
                continue
            if label in ("群聊", "联系人", "搜索网络结果", "聊天记录", "公众号"):
                section = label
            elif section in ("群聊", "联系人") and label == name:
                hits.append(row)
    return hits


def _no_foreign_draft(Atspi, GLib, name: str) -> None:
    """Never type into a chat that already holds someone's unsent draft."""
    try:
        ns = _walk(_app(Atspi), Atspi, GLib)
        for n, r, nm in ns:
            if r == "text" and nm != "搜索" and "EditableText" in n.get_interfaces():
                if Atspi.Text.get_text(n, 0, -1):
                    raise CalibrateError("微信输入框已有草稿，请先处理")
    except CalibrateError:
        raise
    except Exception as exc:
        raise CalibrateError("无法确认微信草稿状态") from exc


def open_chat(name: str, known=(), require_clean_composer: bool = False) -> dict:
    """Open the WeChat chat whose title is exactly `name` (same rules as wechat_controls.open_chat)."""
    Atspi, GLib = _atspi()
    if require_clean_composer:
        _no_foreign_draft(Atspi, GLib, name)
    app = _app(Atspi)
    wid, x, y, w, h = activate_window()
    ns = _walk(app, Atspi, GLib)
    for node, role, label in ns:
        if role == "list" and label == "会话":
            titles = [
                node.get_child_at_index(i).get_name().split("\n", 1)[0].strip()
                for i in range(min(300, node.get_child_count()))
            ]
            if titles.count(name) > 1:
                raise CalibrateError("微信存在同名目标，请设置唯一备注后重试")
    try:
        return {"target": _chat(ns, name, Atspi), "geometry": (wid, x, y, w, h)}
    except CalibrateError:
        pass
    searches = [n for n, r, nm in ns if r == "text" and nm == "搜索"]
    if len(searches) != 1:
        raise CalibrateError("找不到微信搜索框")
    search = searches[0]
    previous = Atspi.Text.get_text(search, 0, -1)
    if previous and previous != name and previous not in known:
        raise CalibrateError("微信搜索框有其他内容，请先清空后重试")
    search.get_component_iface().grab_focus()
    if not Atspi.EditableText.set_text_contents(search, name):
        raise CalibrateError("微信搜索框未接受名称")
    last_ns = None
    try:
        deadline = time.monotonic() + 6
        while True:
            ns = _walk(app, Atspi, GLib)
            last_ns = ns
            hits = _results(ns, name, Atspi)
            if len(hits) > 1:
                raise CalibrateError("微信存在同名目标，请设置唯一备注后重试")
            if hits:
                _click(hits[0], Atspi)
                break
            if time.monotonic() >= deadline:
                raise CalibrateError("微信尚未找到目标会话，请确认名称与微信登录状态")
            time.sleep(0.15)
        deadline = time.monotonic() + 4
        while True:
            ns = _walk(app, Atspi, GLib)
            last_ns = ns
            try:
                target = _chat(ns, name, Atspi)
                return {"target": target, "geometry": (wid, x, y, w, h)}
            except CalibrateError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.15)
    finally:
        # Clear only our own query; preserve anything the user typed.
        try:
            nodes = last_ns if last_ns is not None else _walk(app, Atspi, GLib)
            for n, r, nm in nodes:
                if r == "text" and nm == "搜索" and Atspi.Text.get_text(n, 0, -1) == name:
                    Atspi.EditableText.set_text_contents(n, "")
        except Exception:  # noqa: BLE001
            pass


def has_route(name: str, state_dir: str | Path | None = None) -> bool:
    return bool(name) and name in _known_in(state_dir or DEFAULT_STATE_DIR)


def _known_in(state_dir: str | Path) -> set[str]:
    try:
        return set(json.loads((Path(state_dir) / "routes.json").read_text(encoding="utf-8")).keys())
    except (OSError, ValueError):
        return set()


def send_text(state_dir: str | Path, name: str, text: str) -> bool:
    """Type `text` into the open chat and press Send (same checks as wechat_controls.send_text).

    Only plain text: group mentions with aliases still go through ui_bridge.
    """
    Atspi, GLib = _atspi()
    with _desktop_lock():
        return _send_text_locked(Atspi, GLib, state_dir, name, text)


def _send_text_locked(Atspi, GLib, state_dir, name, text, opened=None) -> bool:
    opened = opened or open_chat(name, known=_known_in(state_dir), require_clean_composer=True)
    target = opened["target"]
    if Atspi.Text.get_text(target["input"], 0, -1):
        raise CalibrateError("微信输入框已有草稿，请先处理")
    target["input"].get_component_iface().grab_focus()
    if not Atspi.EditableText.set_text_contents(target["input"], text):
        raise CalibrateError("微信输入框未接受文本")
    time.sleep(0.2)
    app = _app(Atspi)
    target = _chat(_walk(app, Atspi, GLib), name, Atspi)
    if Atspi.Text.get_text(target["input"], 0, -1) != text:
        raise CalibrateError("微信输入内容校验失败")
    if not target["send"].get_state_set().contains(Atspi.StateType.ENABLED):
        raise CalibrateError("微信发送按钮尚不可用")
    if _xdotool("getactivewindow").stdout.strip() != opened["geometry"][0]:
        raise CalibrateError("微信窗口已失去焦点，已取消发送")
    _click(target["send"], Atspi)
    time.sleep(0.4)
    after = _chat(_walk(app, Atspi, GLib), name, Atspi)
    if Atspi.Text.get_text(after["input"], 0, -1).strip():
        raise CalibrateError("微信发送后草稿仍存在，请核对发送记录")
    return True
