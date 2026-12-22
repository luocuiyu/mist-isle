"""GTK window with a local-only WebKit interface. No web server for the UI."""

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import Gtk, GLib, WebKit2

from .control import Console

ASSETS = Path(__file__).parent / "gui"


def run(qq_login=False):
    from .settings import load

    load()
    console = Console()
    pool = ThreadPoolExecutor(max_workers=1)
    updates = ThreadPoolExecutor(max_workers=1)
    manager = WebKit2.UserContentManager()
    manager.register_script_message_handler("mist")
    view = WebKit2.WebView.new_with_user_content_manager(manager)
    settings = view.get_settings()
    settings.set_enable_developer_extras(False)
    settings.set_enable_html5_local_storage(False)
    view.connect("context-menu", lambda *_: True)
    url = (ASSETS / "index.html").resolve().as_uri()

    def policy(_, decision, kind):
        if kind in (
            WebKit2.PolicyDecisionType.NAVIGATION_ACTION,
            WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION,
        ):
            if decision.get_navigation_action().get_request().get_uri() != url:
                decision.ignore()
                return True
        return False

    def respond(packet):
        if view.get_uri() == url:
            script = "window.answer(" + json.dumps(packet, ensure_ascii=True) + ")"
            view.evaluate_javascript(script, -1, None, None, None, None, None)
        return False

    def execute(job):
        answer = {"id": job["id"]}
        try:
            answer["value"] = console.call(job["action"], job["params"])
        except Exception as exc:
            logging.warning("Operation %s: %s", job["action"], type(exc).__name__)
            answer["error"] = (
                str(exc)[:220] if isinstance(exc, ValueError) else "操作失败，请检查网络、权限及服务状态"
            )
        if job["id"]:
            GLib.idle_add(respond, answer)

    def receive(_, msg):
        if view.get_uri() != url:
            return
        job = json.loads(msg.get_js_value().to_string())
        if job["action"] in ("import-qq", "local"):
            profile = job["action"] == "import-qq"
            chooser = Gtk.FileChooserNative.new(
                "选择 OneBot 配置" if profile else "选择可信的官方安装包",
                win,
                Gtk.FileChooserAction.OPEN,
                "选择",
                "取消",
            )
            file_filter = Gtk.FileFilter()
            file_filter.add_pattern("*.json" if profile else "*.deb")
            chooser.add_filter(file_filter)
            accepted = chooser.run() == Gtk.ResponseType.ACCEPT
            filename = chooser.get_filename()
            chooser.destroy()
            if not accepted or not filename:
                respond(dict(id=job["id"], error="已取消"))
                return
            job["params"]["filename"] = filename
        queue = updates if job["action"] in ("check", "install", "download", "auto_check") else pool
        queue.submit(execute, job)

    def auto():
        updates.submit(execute, dict(id=0, action="auto_check", params={}))
        return True

    view.connect("decide-policy", policy)
    manager.connect("script-message-received::mist", receive)
    win = Gtk.Window(title="雾屿 · Mist Isle")
    win.set_icon_from_file(str(ASSETS / "icon.svg"))
    win.set_default_size(1180, 800)
    win.set_size_request(860, 570)
    win.connect("destroy", Gtk.main_quit)
    win.add(view)
    if qq_login:

        def on_load(web, event):
            if event == WebKit2.LoadEvent.FINISHED:
                web.evaluate_javascript("openQQ()", -1, None, None, None, None, None)

        view.connect("load-changed", on_load)
    view.load_uri(url)
    win.show_all()
    GLib.timeout_add_seconds(6 * 3600, auto)
    auto()
    Gtk.main()
    for executor in (updates, pool):
        executor.shutdown(wait=False, cancel_futures=True)
