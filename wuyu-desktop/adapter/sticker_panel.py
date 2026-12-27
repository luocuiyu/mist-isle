"""Native Linux WeChat sticker search. Never type into the message composer."""
import base64
from collections import deque
from contextlib import ExitStack
import io
import os
import re
import time

from stickers import LIMIT, StickerError


def inside(child, outer):
    x, y, w, h = child
    a, b, width, height = outer
    return w > 0 and h > 0 and a <= x and b <= y and x+w <= a+width and y+h <= b+height


def one(items, reason):
    if len(items) != 1:
        raise StickerError(reason)
    return items[0]


def new_sticker(before, after):
    """The message list may be virtualized, so the row count can go down."""
    if not after[1] or before[1] == after[1]:
        return False
    return bool(re.fullmatch(r"(?:动画表情|表情|\[(?:动画表情|表情)\])(?: \[[^\r\n]{1,64}\])?",
                             after[1][-1]))


def _pixels(image):
    # The search grid paints its transparent background #fafafa, or #ededed
    # on hover. Normalize just this colour BEFORE resizing, not whole images.
    if b"\xed\xed\xed" in image.tobytes():
        image = image.copy()
        image.putdata([(250,250,250) if rgb==(237,237,237) else rgb for rgb in image.getdata()])
    return image.resize((24,24)).tobytes()


def signature(image):
    return base64.b64encode(_pixels(image)).decode()


def matches(image, references):
    current = _pixels(image)
    for ref in references:
        original = base64.b64decode(ref, validate=True)
        if len(original) != len(current):
            continue
        errors = [abs(x-y) for x,y in zip(current, original)]
        if sum(errors) <= 4*len(current) and sum(v > 40 for v in errors) <= .025*len(current):
            return True
    return False


def loaded(tile):
    from PIL import ImageStat
    return max(ImageStat.Stat(tile).stddev) >= 12


def sheet(tiles):
    from PIL import Image, ImageDraw
    cols = min(5, len(tiles))
    rows = (len(tiles) + cols - 1) // cols
    grid = Image.new("RGB", (cols*130, rows*150), "#e9edf1")
    draw = ImageDraw.Draw(grid)
    for i, (index, tile) in enumerate(sorted(tiles.items())):
        x, y = i%cols*130, i//cols*150
        grid.paste(tile.resize((120,120)), (x+5,y+5))
        draw.rounded_rectangle((x+47,y+127,x+83,y+146), radius=5, fill="#233048")
        draw.text((x+65,y+136), str(index), fill="white", anchor="mm")
    out = io.BytesIO()
    grid.save(out, format="PNG")
    return out.getvalue()


class Panel:
    def __init__(self, chat, query):
        self.chat, self.query = chat, query
        self.stack = ExitStack()
        self.root = self.editor = self.popup_id = None

    def __enter__(self):
        import wxcal as ui
        self.ui = ui
        self.a, self.g = ui._atspi()
        self.app = ui._app(self.a)
        self.stack.enter_context(ui._desktop_lock())
        try:
            if self._panels():
                raise StickerError("sticker_panel_in_use")
            self._open()
            self._check_chat()
            if self._active() != self.main:
                raise StickerError("focus_lost")
            # Alt+E can leak a literal "e" into the editor on Linux. Only click
            # the named control on the verified chat's own composer toolbar.
            bar = self.target["input"].get_parent().get_parent()
            buttons = [n for n,r,t in ui._walk(bar, self.a, self.g)
                       if r=="push button" and t.split("(",1)[0]=="发送表情"]
            button = one(buttons, "missing_sticker_button")
            if not inside(ui._bounds(button,self.a), ui._bounds(bar,self.a)):
                raise StickerError("outside_composer")
            if self._active() != self.main:
                raise StickerError("focus_lost")
            ui._click(button, self.a)
            end = time.monotonic()+1.5
            panels = self._panels()
            while not panels and time.monotonic() < end:
                time.sleep(.08)
                panels = self._panels()
            self.root, nodes = one(panels, "missing_or_ambiguous_panel")
            self.box = ui._bounds(self.root, self.a)
            ids = ui._xdotool("search", "--onlyvisible", "--class", "^wechat$").stdout.split()
            self.popup_id = one([w for w in ids if w != self.main and ui._geometry(w)==self.box],
                                "unknown_popup")
            if self._pid(self.main) != self._pid(self.popup_id):
                raise StickerError("wrong_popup")
            self.stack.callback(self._close)
            self._check_window()
            if not self._editors(nodes):
                tab = one([n for n,r,t in nodes if r=="page tab" and t=="搜索表情"],
                          "missing_search_tab")
                self._point(ui._bounds(tab, self.a))
                ui._click(tab, self.a)
                nodes = self._nodes(self.root)
            self.editor = one(self._editors(nodes), "missing_sticker_search")
            if self._text() or any(r=="list" and n.get_child_count() for n,r,_ in nodes):
                raise StickerError("sticker_search_in_use")
            self._check_window()
            if not self.a.EditableText.set_text_contents(self.editor, self.query):
                raise StickerError("query_refused")
            self._wait_results()
            self._attach()
            return self
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, *exc):
        self.stack.close()

    def _open(self):
        # Reuse only a verified, already visible chat. Recheck uniqueness even on
        # the cached path, because a search may have changed the active window.
        import context_read
        import dispatch
        import listener
        try:
            paths = dispatch.load("context_paths.json", {})
            ns = context_read._resolve(self.app, paths, self.a)
            target = self.ui._chat(ns, self.chat, self.a)
            self.main = self.ui.main_window()[0]
        except Exception:
            target = None
        if (target and self._active() == self.main
                and self.ui.check_unique(listener._conversation_list(self.ui),self.chat)):
            self.target = target
            return
        opened = self.ui.open_chat(self.chat, require_clean_composer=True)
        self.main, self.target = opened["geometry"][0], opened["target"]
        try:
            dispatch.save("context_paths.json", context_read._paths(self.target))
        except Exception:
            pass

    def _nodes(self, root):
        # Do not walk thousands of cells on the default emoji tab.
        queue = deque([root])
        result = []
        while queue and len(result) < 64:
            n = queue.popleft()
            n.clear_cache()
            if not n.get_state_set().contains(self.a.StateType.SHOWING):
                continue
            role = n.get_role_name()
            result.append((n, role, n.get_name()))
            if role not in ("filler", "page tab list", "panel", "scroll pane"):
                continue
            for i in range(min(n.get_child_count(), 8)):
                queue.append(n.get_child_at_index(i))
        return result

    def _panels(self):
        self.app.clear_cache()
        found = []
        for i in range(self.app.get_child_count()):
            root = self.app.get_child_at_index(i)
            if root.get_role_name() != "filler":
                continue
            nodes = self._nodes(root)
            if any(r=="page tab" and t=="搜索表情" for _,r,t in nodes):
                found.append((root,nodes))
        return found

    def _editors(self, nodes):
        return [n for n,r,t in nodes if r=="text" and t in ("搜索","搜索表情")
                and "EditableText" in n.get_interfaces() and inside(self.ui._bounds(n,self.a),self.box)]

    def _text(self):
        self.editor.clear_cache()
        return self.a.Text.get_text(self.editor,0,-1)

    def _active(self):
        return self.ui._xdotool("getactivewindow").stdout.strip()

    def _pid(self, wid):
        return self.ui._xdotool("getwindowpid",wid).stdout.strip()

    def _check_window(self):
        self.root.clear_cache()
        if (self._active() not in (self.popup_id,self.main)
                or not self.root.get_state_set().contains(self.a.StateType.SHOWING)
                or self.ui._bounds(self.root,self.a) != self.box
                or self.ui._geometry(self.popup_id) != self.box):
            raise StickerError("popup_changed")

    def _check_chat(self):
        self.target = self.ui.recheck_chat(self.target, self.chat, self.a, self.g)
        if self.a.Text.get_text(self.target["input"],0,-1):
            raise StickerError("draft_present")

    def _check_query(self):
        self._check_window()
        if (self._text() != self.query or
                not self.editor.get_state_set().contains(self.a.StateType.SHOWING)):
            raise StickerError("query_changed")

    def _close(self):
        try:
            self._check_window()
            if self.editor is not None:
                if self._text() == self.query:
                    self.a.EditableText.set_text_contents(self.editor,"")
                elif self._text():
                    return
            self._check_window()
            self.ui._xdotool("key","Escape")
        except Exception:
            # A successful click hides the popup. Do not send Escape to another window.
            return

    def _point(self, box):
        if not inside(box,self.box):
            raise StickerError("outside_popup")
        x,y,w,h = box
        pos = str(x+w//2),str(y+h//2)
        info = self.ui._xdotool("mousemove", *pos, "getmouselocation", "--shell").stdout
        if not self._on_tile(info, pos):
            raise StickerError("popup_obscured")
        return pos

    def _on_tile(self, info, pos):
        return {"X="+pos[0], "Y="+pos[1], "WINDOW="+self.popup_id}.issubset(info.splitlines())

    def _click_state(self, pos, changed):
        # Diagnose a missed click before closing the popup. No chat content,
        # window titles or screenshots are written to the delivery log.
        status = {"tail_changed":changed}
        try:
            info = self.ui._xdotool("getmouselocation","--shell").stdout
            status["on_tile"] = self._on_tile(info,pos)
            self.root.clear_cache()
            status["popup_visible"] = self.root.get_state_set().contains(self.a.StateType.SHOWING)
            self.app.clear_cache()
            status["other_popup"] = any(
                n.get_role_name()=="filler" and n != self.root
                and n.get_state_set().contains(self.a.StateType.SHOWING)
                for n in (self.app.get_child_at_index(i) for i in range(self.app.get_child_count())))
        except Exception:
            status["probe_incomplete"] = True
        return status

    def _wait_results(self):
        end = time.monotonic()+3.5
        time.sleep(.24)
        while time.monotonic()<end:
            self._check_query()
            nodes = self._nodes(self.root)
            lists = [n for n,r,t in nodes if r=="list" and not t and n.get_child_count()]
            if lists:
                self.results = one(lists,"ambiguous_results")
                return
            time.sleep(.1)
        raise StickerError("no_results_or_timeout")

    def _attach(self):
        # Read only the verified X11 popup, never the desktop or the chat history.
        os.environ.setdefault("GDK_BACKEND","x11")
        import gi
        gi.require_version("Gdk","3.0")
        gi.require_version("GdkX11","3.0")
        from gi.repository import Gdk, GdkX11
        self.gdk = Gdk
        self.window = GdkX11.X11Window.foreign_new_for_display(
            Gdk.Display.get_default(),int(self.popup_id))
        if not self.window or self.window.get_scale_factor() != 1:
            raise StickerError("unsupported_popup_scale")

    def _cells(self, limit):
        self.results.clear_cache()
        viewport = self.ui._bounds(self.results,self.a)
        if (not self.results.get_state_set().contains(self.a.StateType.SHOWING)
                or not inside(viewport,self.box)):
            raise StickerError("results_changed")
        cells = {}
        for i in range(min(limit,self.results.get_child_count())):
            n = self.results.get_child_at_index(i)
            n.clear_cache()
            box = self.ui._bounds(n,self.a)
            x,y,w,h = box
            if (n.get_role_name()!="label" or not inside(box,viewport)
                    or not 52 <= w <= 140 or w != h):
                continue
            pad = max(4,round(w*.09))
            cells[i+1] = (x+pad,y+pad,w-2*pad,h-2*pad)
        return cells

    def _grab(self, box):
        from PIL import Image
        x,y,w,h = box
        pix = self.gdk.pixbuf_get_from_window(self.window,x-self.box[0],y-self.box[1],w,h)
        if pix is None or (pix.get_width(),pix.get_height()) != (w,h):
            raise StickerError("tile_unavailable")
        mode = "RGBA" if pix.get_has_alpha() else "RGB"
        return Image.frombytes(mode,(w,h),pix.get_pixels(),"raw",mode,pix.get_rowstride()).convert("RGB")

    def preview(self, limit):
        # WeChat fills cells out of order. Limit the sheet, not the scan.
        cells = self._cells(LIMIT)
        end = time.monotonic()+1.45
        previous = {}
        stable = {}
        while True:
            time.sleep(.105)
            self._check_query()
            tiles = {}
            for i,box in cells.items():
                tile = self._grab(box)
                if not loaded(tile):
                    stable.pop(i, None)
                    continue
                tiles[i] = tile
                # Prefer results which can be identified again after reopening.
                same = i in previous and matches(tile, [signature(previous[i])])
                stable[i] = stable.get(i,0)+1 if same else 0
            if sum(n >= 2 for n in stable.values()) >= limit or time.monotonic() >= end:
                break
            previous = tiles
        self._check_query()
        self._check_chat()
        if not tiles or self._cells(LIMIT) != cells:
            raise StickerError("no_stable_results")
        preferred = sorted(tiles, key=lambda i: (stable[i] < 2, i))
        tiles = {i:tiles[i] for i in preferred[:limit]}
        # Never authorize a loading graphic or a different result the user
        # did not see if the grid changed while the preview was being sampled.
        return {i:[signature(im)] for i,im in tiles.items()}, sheet(tiles)

    def _tail(self):
        view = self.target["messages"]
        view.clear_cache()
        count = view.get_child_count()
        tail = []
        for i in range(max(0,count-3),count):
            row = view.get_child_at_index(i)
            row.clear_cache()
            tail.append(row.get_name().strip())
        return count, tail

    def _locate(self, index, refs):
        # Results are re-ranked between searches. Never select by index alone.
        cells = self._cells(LIMIT)
        end = time.monotonic()+2.1
        while True:
            if index in cells and matches(self._grab(cells[index]), refs):
                return index, cells[index]
            found = [(k,b) for k,b in cells.items() if k!=index and matches(self._grab(b),refs)]
            if found:
                return one(found, "ambiguous_tile")
            if time.monotonic() >= end:
                raise StickerError("tile_changed")
            time.sleep(.08)
            self._check_query()

    def _verify_frame(self, index, box, refs, before):
        # A GIF may advance while AT-SPI checks the chat or we record a claim.
        # Wait for the exact preview to recur, never accept an unseen frame.
        end = time.monotonic()+1.35
        while True:
            self._check_chat()
            self._check_query()
            if self._tail() != before:
                raise StickerError("chat_changed")
            if self._cells(index).get(index) != box:
                raise StickerError("tile_changed")
            pos = self._point(box)
            if matches(self._grab(box),refs):
                return pos
            if time.monotonic() >= end:
                raise StickerError("tile_changed")
            time.sleep(.035)

    def choose(self, index, refs, guard, claim):
        self._check_chat()
        before = self._tail()
        guard()
        self._check_query()
        index,box = self._locate(index,refs)
        # Let Qt process the hover and load the selected sticker before we
        # verify it. Moving onto a thumbnail and instantly clicking can miss.
        self._point(box)
        time.sleep(.25)
        self._verify_frame(index,box,refs,before)
        claim()
        # A claim refreshes the conversation list and writes to disk. The
        # popup could have disappeared in the meantime. Never click through it.
        pos = self._verify_frame(index,box,refs,before)
        self.ui._xdotool("mousemove",*pos,"mousedown","1","sleep","0.07","mouseup","1")
        import delivery
        import dispatch
        for _ in range(12):
            time.sleep(.15)
            self._check_chat()
            after = self._tail()
            if new_sticker(before,after):
                row = delivery.fresh(self.chat)
                if row["unread"] == 0 and dispatch.sticker_preview(row["preview"]):
                    return True, "sent sticker"
        return False, self._click_state(pos, after != before)
