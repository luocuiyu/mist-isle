"""Save one incoming WeChat file card. Never open the document or type into chat."""
import time

import listener


class Blocked(Exception):
    """Fixed diagnostic code, never a file path or chat content."""


SAVE_MENU={"另存为","另存为…","另存为...","文件另存为","文件另存为…","文件另存为..."}
SAVE_DIALOG={"另存为","保存文件","保存","文件另存为","另存文件"}


def one(seq, error):
    values=list(seq)
    if len(values)!=1:
        raise Blocked(error)
    return values[0]


def select_card(view,name):
    """Match a full file header, not a filename substring, list position or quoted text."""
    view.clear_cache()
    count=view.get_child_count()
    if not 1<=count<=200:
        raise Blocked("unsafe_history")
    hits=[]
    for i in range(count):
        item=view.get_child_at_index(i)
        item.clear_cache()
        label=item.get_name() or ""
        if label.strip() in ("[文件] "+name,"[文件]"+name):
            # A typed preview lookalike must not select an older real card.
            raise Blocked("ambiguous_attachment")
        lines=label.splitlines()
        if len(lines)>=2 and lines[0] in ("文件","[文件]") and lines[1]==name:
            if any("引用 " in row or "已过期" in row or "无法下载" in row for row in lines[2:]):
                raise Blocked("attachment_unavailable")
            hits.append((item,label))
    view.clear_cache()
    if view.get_child_count()!=count:
        raise Blocked("messages_changed")
    if not hits:
        raise Blocked("attachment_not_visible")
    return one(hits,"ambiguous_attachment")


def _press(a,node):
    node.clear_cache()
    if not (node.get_state_set().contains(a.StateType.SHOWING)
            and node.get_state_set().contains(a.StateType.ENABLED)):
        raise Blocked("disabled_control")
    actions=[i for i in range(a.Action.get_n_actions(node))
             if a.Action.get_action_name(node,i).lower() in ("press","click","activate")]
    if not a.Action.do_action(node,one(actions,"ambiguous_action")):
        raise Blocked("action_refused")


def _dialog(ui,app,a,g,name,dest,guard):
    until=time.monotonic()+3
    dialogs=[]
    while time.monotonic()<until:
        app.clear_cache()
        dialogs=[n for n,r,_ in ui._walk(app,a,g) if r=="dialog"]
        if dialogs:
            break
        time.sleep(.1)
    dlg=one(dialogs,"save_dialog_unavailable")
    if dlg.get_name().strip(" ….") not in SAVE_DIALOG:
        raise Blocked("unexpected_dialog")
    controls=ui._walk(dlg,a,g)
    cancel=one((n for n,r,t in controls if r=="push button" and t=="取消"),"ambiguous_dialog")
    submitted=False
    try:
        save=one((n for n,r,t in controls if r=="push button" and t=="保存"),"save_button_missing")
        edit=one((n for n,r,_ in controls if r=="text" and "EditableText" in n.get_interfaces()
                  and a.Text.get_text(n,0,-1)==name),"filename_mismatch")
        # Only the exact native chooser's editable field may receive a path.
        # Never issue a global keypress, clipboard paste, or overwrite confirmation.
        if not a.EditableText.set_text_contents(edit,str(dest)):
            raise Blocked("destination_rejected")
        for _ in range(15):
            edit.clear_cache()
            save.clear_cache()
            if (a.Text.get_text(edit,0,-1)==str(dest)
                    and save.get_state_set().contains(a.StateType.ENABLED)):
                break
            time.sleep(.05)
        else:
            raise Blocked("destination_unverified")
        guard()
        dlg.clear_cache()
        if (dlg.get_name().strip(" ….") not in SAVE_DIALOG or dest.exists() or dest.is_symlink()
                or a.Text.get_text(edit,0,-1)!=str(dest)):
            raise Blocked("destination_changed")
        submitted=True
        _press(a,save)
    finally:
        if not submitted:
            try:
                _press(a,cancel)
            except Exception:
                pass


def request(chat,name,dest,guard,check_size,*,already_requested=False,reserve):
    """Short UI phase. The caller must release the desktop before waiting for bytes."""
    import wxcal as ui
    listener._ensure_env()
    a,g=ui._atspi()
    with ui._desktop_lock():
        guard()
        opened=ui.open_chat(chat,require_clean_composer=True)
        main=opened["geometry"][0]
        app=ui._app(a)
        target=opened["target"]

        def live():
            nonlocal target
            target=ui.recheck_chat(target,chat,a,g)
            if a.Text.get_text(target["input"],0,-1):
                raise Blocked("draft_present")
            return target["messages"]

        def check_focus():
            if ui._xdotool("getactivewindow").stdout.strip()!=main:
                raise Blocked("focus_lost")

        nodes=ui._walk(app,a,g)
        if any(r in ("dialog","menu item") for _,r,_ in nodes):
            raise Blocked("busy")
        check_focus()
        view=live()
        item,label=select_card(view,name)
        check_size(label)
        guard()
        item.clear_cache()
        if live()!=view or item.get_name()!=label:
            raise Blocked("messages_changed")
        x,y,w,h=ui._bounds(item,a)
        vx,vy,vw,vh=ui._bounds(view,a)
        # Incoming cards are on the left. Never probe the outgoing side.
        cx,cy=x+min(165,w//3),y+h//2
        if not (w>0 and h>0 and vx<=cx<vx+vw//2 and vy<=cy<vy+vh):
            raise Blocked("attachment_not_visible")
        check_focus()
        listener._calibrated_click(cx,cy,button=3)
        try:
            menu=[]
            for _ in range(10):
                app.clear_cache()
                menu=[(n,n.get_name()) for n,r,_ in ui._walk(app,a,g) if r=="menu item"]
                if menu:
                    break
                time.sleep(.09)
            guard()
            item.clear_cache()
            if (live()!=view or item.get_name()!=label or select_card(view,name)[0]!=item
                    or ui._bounds(item,a)!=(x,y,w,h)):
                raise Blocked("messages_changed")
            save=[n for n,t in menu if t in SAVE_MENU]
            download=[n for n,t in menu if t in ("下载","下载文件")]
            if not save and download:
                if already_requested:
                    raise Blocked("wechat_downloading")
                button=one(download,"ambiguous_download")
                reserve("wechat_downloading",label)
                _press(a,button)
                return "wechat_downloading",label
            _press(a,one(save,"save_action_unavailable"))
        except Exception:
            # Close only our own visible context menu, never a different application.
            if (ui._xdotool("getactivewindow").stdout.strip()==main
                    and any(r=="menu item" for _,r,_ in ui._walk(app,a,g))):
                ui._xdotool("key","Escape")
            raise
        def still_valid():
            guard()
            item.clear_cache()
            if live()!=view or item.get_name()!=label:
                raise Blocked("messages_changed")
            reserve("saving",label)
        _dialog(ui,app,a,g,name,dest,still_valid)
        return "saving",label
