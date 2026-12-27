"""Native Qt WeChat mention. Verify the rich-text object before one click."""
import re
import subprocess
import time
import unicodedata


class MentionError(RuntimeError):
    pass


def split_reply(sender, text, extra=()):
    """An explicit batch is one turn. Never split prose at punctuation."""
    if not sender or sender in {"unknown","所有人","全体成员","all"} or len(sender)>64 or any(
            c in "@＠" or unicodedata.category(c).startswith("C") for c in sender):
        raise MentionError("invalid_mention_target")
    parts = []
    prefix = re.compile(r"^[@＠]"+re.escape(sender)+r"(?=$|[\s,:，：、。!！?？;；])[\s,:，：、]*")
    for part in (text,*extra):
        if not isinstance(part,str) or len(parts)>=4:
            raise MentionError("invalid_batch")
        cleaned = "\n".join(prefix.sub("",line.strip()) for line in part.splitlines()).strip()
        if not cleaned or "\ufffc" in cleaned:
            raise MentionError("empty_or_invalid_message")
        parts.append(cleaned)
    return parts


def _popup(ui,app,a,g):
    app.clear_cache()
    found = []
    for i in range(app.get_child_count()):
        root = app.get_child_at_index(i)
        root.clear_cache()
        if root.get_role_name()!="filler" or not root.get_state_set().contains(a.StateType.SHOWING):
            continue
        nodes = list(ui._walk(root,a,g))
        lists = [n for n,r,_ in nodes if r=="list"]
        if len(lists)!=1 or any(r=="push button" for n,r,_ in nodes):
            raise MentionError("unexpected_popup")
        found.append((root,[n for n,r,_ in nodes if r=="list item"]))
    if len(found)>1:
        raise MentionError("ambiguous_popup")
    return found[0] if found else (None,[])


def _copied_target(ui, sender):
    # Qt exposes U+FFFC in the composer. Copying JUST that object resolves
    # to its actual display name, even if the search matched a substring.
    read = ["xclip","-selection","clipboard","-o"]
    def timestamp():
        try:
            return subprocess.check_output(read+["-t","TIMESTAMP"],timeout=1,
                                           stderr=subprocess.DEVNULL).strip()
        except subprocess.CalledProcessError:
            return b""
    before = timestamp()
    ui._xdotool("key","ctrl+a","ctrl+c")
    after = timestamp()
    if not after or after==before:
        raise MentionError("mention_copy_not_fresh")
    data = subprocess.check_output(read,timeout=1)
    if timestamp()!=after:
        raise MentionError("mention_clipboard_changed")
    if data.decode().strip() != "@"+sender:
        raise MentionError("mention_name_mismatch")
    ui._xdotool("key","Right","End")


def send(chat,sender,body,guard):
    import wxcal as ui
    a,g = ui._atspi()
    with ui._desktop_lock():
        opened = ui.open_chat(chat,require_clean_composer=True)
        main = opened["geometry"][0]
        app = ui._app(a)
        def target():
            if ui._xdotool("getactivewindow").stdout.strip()!=main:
                raise MentionError("focus_lost")
            return ui.recheck_chat(opened["target"],chat,a,g)
        def read():
            return a.Text.get_text(target()["input"],0,-1)
        def expect(value):
            if read()!=value:
                raise MentionError("draft_changed")
        guard()
        expect("")
        if _popup(ui,app,a,g)[0] is not None:
            raise MentionError("popup_in_use")
        editor = target()["input"]
        editor.get_component_iface().grab_focus()
        time.sleep(.07)
        expect("")
        typed = "@"+sender
        final = "\ufffc "+body
        clicked = False
        try:
            ui._xdotool("key","shift+2")
            time.sleep(.14)
            expect("@")
            if not _popup(ui,app,a,g)[1]:
                raise MentionError("missing_member_picker")
            ui._xdotool("type","--delay","55","--",sender)
            time.sleep(.16)
            expect(typed)
            popup,items = _popup(ui,app,a,g)
            if len(items)!=1:
                raise MentionError("member_missing_or_ambiguous")
            x,y,w,h = ui._bounds(items[0],a)
            bounds = ui._bounds(popup,a)
            if not (w>0 and h>0 and bounds[0]<=x and bounds[1]<=y
                    and x+w<=bounds[0]+bounds[2] and y+h<=bounds[1]+bounds[3]):
                raise MentionError("member_outside_picker")
            ids = ui._xdotool("search","--onlyvisible","--class","^wechat$").stdout.split()
            hits = [wid for wid in ids if wid!=main and ui._geometry(wid)==bounds]
            if len(hits)!=1 or ui._xdotool("getwindowpid",hits[0]).stdout!=ui._xdotool("getwindowpid",main).stdout:
                raise MentionError("unverified_picker")
            info = ui._xdotool("mousemove",str(x+w//2),str(y+h//2),"getmouselocation","--shell").stdout
            if "WINDOW="+hits[0] not in info.splitlines():
                raise MentionError("picker_obscured")
            expect(typed)
            ui._click(items[0],a)
            time.sleep(.12)
            expect("\ufffc")
            _copied_target(ui,sender)
            expect("\ufffc")
            if not a.EditableText.insert_text(target()["input"],1," "+body,len((" "+body).encode())):
                raise MentionError("insert_failed")
            time.sleep(.07)
            expect(final)
            guard()
            expect(final)
            button = target()["send"]
            button.clear_cache()
            if not button.get_state_set().contains(a.StateType.ENABLED):
                raise MentionError("send_disabled")
            clicked = True
            ui._click(button,a)
            for _ in range(12):
                time.sleep(.08)
                if read()=="":
                    return True,"sent mention"
            return False,"unconfirmed"
        finally:
            if not clicked:
                # Clear only drafts owned by this attempt. Escape may trigger
                # WeChat's logout dialog after the picker has already closed.
                try:
                    if read() in ("@",typed,"\ufffc",final):
                        a.EditableText.set_text_contents(target()["input"],"")
                except Exception:
                    pass
