"""One verified WeChat file, using the Qt picker and an explicit Send button."""
from pathlib import Path
import subprocess
import time
from urllib.parse import unquote, urlsplit
import bubble


class FileBlocked(Exception):
    """No send click attempted. Only fixed error codes are returned to the worker."""


def _one(nodes, role, title):
    hits = [n for n,r,label in nodes if r == role and label == title]
    if len(hits) != 1:
        raise FileBlocked("file_control_ambiguous")
    return hits[0]


def _clipboard(kind):
    try:
        return subprocess.check_output(["xclip","-selection","clipboard","-o","-t",kind],
                                       timeout=1, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.SubprocessError):
        return b""


def _matches(raw, path):
    try:
        uri = raw.decode()
        if len(uri.splitlines()) != 1:
            return False
        parts = urlsplit(uri)
        return (parts.scheme=="file" and parts.netloc in ("","localhost")
                and not parts.query and not parts.fragment and unquote(parts.path, errors="strict")==str(path))
    except (UnicodeError, ValueError):
        return False


def _copy_matches(ui, path):
    before = _clipboard("TIMESTAMP")
    ui._xdotool("key","ctrl+a","ctrl+c")
    try:
        for _ in range(6):
            stamp = _clipboard("TIMESTAMP")
            if stamp and stamp != before:
                return _matches(_clipboard("text/uri-list"), path) and stamp == _clipboard("TIMESTAMP")
            time.sleep(.04)
        return False
    finally:
        # Right/End close the selection only. Never use Enter as a send fallback.
        if ui._xdotool("getactivewindow").stdout.strip()==ui.main_window()[0]:
            ui._xdotool("key","Right","End")


def _picker(ui, app, a, g, main, path, nodes):
    if any(r=="dialog" for _,r,_ in nodes):
        raise FileBlocked("file_dialog_busy")
    button = _one(nodes, "push button", "发送文件")
    if ui._xdotool("getactivewindow").stdout.strip()!=main:
        raise FileBlocked("focus_lost")
    ui._click(button,a)
    until = time.monotonic()+3
    while True:
        app.clear_cache()
        dialogs = []
        for i in range(min(app.get_child_count(),64)):
            n = app.get_child_at_index(i)
            n.clear_cache()
            if n.get_role_name()=="dialog" and n.get_state_set().contains(a.StateType.SHOWING):
                dialogs.append(n)
        if dialogs or time.monotonic()>=until:
            break
        time.sleep(.08)
    if len(dialogs)!=1 or dialogs[0].get_name()!="选择文件":
        raise FileBlocked("file_picker_unavailable")
    dialog = dialogs[0]
    sub = ui._walk(dialog,a,g)
    cancel = _one(sub,"push button","取消")
    try:
        inputs = [n for n,r,_ in sub if r=="text" and "EditableText" in n.get_interfaces()]
        if len(inputs)!=1 or a.Text.get_text(inputs[0],0,-1)!="":
            raise FileBlocked("file_picker_busy")
        edit = inputs[0]
        button = _one(sub,"push button","打开")
        if not a.EditableText.set_text_contents(edit,str(path)):
            raise FileBlocked("file_path_rejected")
        for _ in range(12):
            button.clear_cache()
            if (a.Text.get_text(edit,0,-1)==str(path)
                    and button.get_state_set().contains(a.StateType.ENABLED)):
                break
            time.sleep(.04)
        else:
            raise FileBlocked("file_path_unverified")
        if a.Action.get_action_name(button,0)!="Press" or not a.Action.do_action(button,0):
            raise FileBlocked("file_open_failed")
    except Exception:
        # Cancel only the dialog just opened, never a global Escape key.
        if (dialog.get_state_set().contains(a.StateType.SHOWING)
                and a.Action.get_action_name(cancel,0)=="Press"):
            a.Action.do_action(cancel,0)
        raise


def _appended(before, after, name):
    if not after or not after[1] or not isinstance(after[1][-1],str):
        return False
    if after[1][-1].splitlines()[:2] not in (["文件",name],["[文件]",name]):
        return False
    return (before==(0,[]) and after[0]==1) or bubble.advanced(before, after)


def send(chat, filename, guard):
    import wxcal as ui
    path = Path(filename).resolve(strict=True)
    if not path.is_file() or any(ch in str(path) for ch in "\r\n"):
        raise FileBlocked("invalid_file")
    original = path.stat()
    a,g = ui._atspi()
    with ui._desktop_lock():
        opened = ui.open_chat(chat,require_clean_composer=True)
        main = opened["geometry"][0]
        app = ui._app(a)
        nodes = ui._walk(app,a,g)
        target = ui._chat(nodes,chat,a)
        def check():
            nonlocal target
            target = ui.recheck_chat(target,chat,a,g)
            if ui._xdotool("getactivewindow").stdout.strip()!=main:
                raise FileBlocked("focus_lost")
            return a.Text.get_text(target["input"],0,-1)
        guard()
        if check()!="":
            raise FileBlocked("draft_present")
        _picker(ui,app,a,g,main,path,nodes)
        clicked = verified = False
        try:
            time.sleep(.12)
            for _ in range(14):
                if check()=="\ufffc":
                    break
                time.sleep(.08)
            else:
                raise FileBlocked("attachment_missing")
            editor = target["input"]
            editor.get_component_iface().grab_focus()
            if check()!="\ufffc" or not _copy_matches(ui,path):
                raise FileBlocked("attachment_unverified")
            verified = True
            before = bubble.tail(target["messages"])
            guard()
            latest = path.stat()
            if (not before or check()!="\ufffc" or target["input"]!=editor
                    or original.st_ino!=latest.st_ino or original.st_dev!=latest.st_dev
                    or original.st_size!=latest.st_size or original.st_mtime_ns!=latest.st_mtime_ns
                    or not target["send"].get_state_set().contains(a.StateType.ENABLED)):
                raise FileBlocked("attachment_changed")
            clicked = True
            ui._click(target["send"],a)
            until = time.monotonic()+4
            while time.monotonic()<until:
                if check()=="" and _appended(before,bubble.tail(target["messages"]),path.name):
                    return True,"sent file"
                time.sleep(.1)
            return False,"file_unconfirmed"
        except Exception:
            if clicked:
                return False,"file_unconfirmed"
            raise
        finally:
            if verified and not clicked:
                try:
                    if check()=="\ufffc" and target["input"]==editor and _copy_matches(ui,path):
                        if check()=="\ufffc" and target["input"]==editor:
                            a.EditableText.set_text_contents(editor,"")
                except Exception:
                    pass
