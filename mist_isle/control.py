"""Console operations. Runs off the GTK thread."""

import json
import os
import subprocess
import sys
import time

import requests

from . import __version__, settings as cfg, update, clients, gateway
from .responder import Responder

UNIT = "mist-isle.service"


def unit(*args, required=False):
    proc = subprocess.run(
        ["systemctl", "--user", *args, UNIT], capture_output=True, timeout=30, text=True
    )
    if required and proc.returncode:
        raise ValueError(proc.stderr.strip()[:240] or "服务操作失败，请查看日志")
    return proc.returncode == 0


def control(data, path, payload=None):
    with requests.Session() as session:
        session.trust_env = False
        r = session.request(
            "GET" if payload is None else "POST",
            f"http://127.0.0.1:{cfg.PORT}/" + path,
            json=payload,
            timeout=60 if path == "send" else 2,
            allow_redirects=False,
            headers={"Authorization": "Bearer " + data["control"]},
        )
        r.raise_for_status()
        return r.json()


def health(data):
    try:
        return control(data, "health")
    except (ValueError, requests.RequestException):
        return None


def unit_active(unit_name):
    return (
        subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", unit_name], timeout=5, capture_output=True
        ).returncode
        == 0
    )


def start(data):
    if not data["model"]:
        raise ValueError("请先配置模型")
    if not any(data[r["channel"]] for r in data["contacts"]):
        raise ValueError("请先启用消息通道并添加对应会话")
    if (data["wechat"] or data["qq"]) and any(
        unit_active(u) for u in ("fishbridge.service", "qiqi.service")
    ):
        raise ValueError("旧版消息服务正在运行，请先停止旧服务，避免重复回复")
    subprocess.run(["systemctl", "--user", "daemon-reload"], timeout=10, check=True)
    unit("start", required=True)
    for _ in range(30):
        time.sleep(0.15)
        if health(data):
            return "消息服务已启动"
    raise ValueError("服务尚未就绪，请检查服务日志")


class Console:
    def __init__(self):
        self.info = {}
        self.login_cache = {}
        self.cache = cfg.HOME / "updates"

    def call(self, action, p):
        data = cfg.load()
        if action == "status":
            h = health(data)
            rows = control(data, "outbox")["rows"] if h else []
            if not h:
                path = cfg.HOME / "state/wechat/outbox.json"
                if path.exists():
                    rows = json.loads(path.read_text(encoding="utf8"))[::-1][:20]
            return dict(
                version=__version__,
                config=cfg.public(data),
                health=h,
                rows=rows,
                boot=unit("is-enabled"),
                update=self.info,
                clients={c: bool(clients.find(c)) for c in clients.SITES},
            )
        if action == "logs":
            return (
                subprocess.run(
                    ["journalctl", "--user", "-u", UNIT, "-n", "100", "--no-pager", "-o", "short-iso"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                ).stdout
                or "无可用日志"
            )
        if action == "service":
            if p["start"]:
                return start(data)
            unit("stop", required=True)
            return "消息服务已停止"
        if action in ("qq-login", "qq-state"):
            return gateway.login(
                p.get("webui_key") or data.get("webui_key"), action == "qq-login", self.login_cache
            )
        if action == "import-qq":
            if unit("is-active"):
                raise ValueError("请先停止消息服务，再导入网关配置")
            try:
                values = gateway.profile(p["filename"])
            except (OSError, KeyError, TypeError, AttributeError, ValueError) as exc:
                raise ValueError("请检查配置中的本机正向 WebSocket、端口及令牌") from exc
            data.pop("webui_key", None)
            cfg.save(cfg.change(data, "save", values))
            return (
                "已导入本机网关及扫码配置"
                if "webui_key" in values
                else "已导入网关，扫码需另填 WebUI 令牌"
            )
        if action in ("save", "auto", "add", "edit", "remove"):
            changed = cfg.change(data, action, p)
            if "boot" in p and p["boot"] != unit("is-enabled"):
                unit("enable" if p["boot"] else "disable", required=True)
            active = action != "auto" and unit("is-active")
            if (
                active
                and (changed["wechat"] or changed["qq"])
                and any(unit_active(u) for u in ("fishbridge.service", "qiqi.service"))
            ):
                raise ValueError("请先停止旧版消息服务，避免重复回复")
            cfg.save(changed)
            if active:
                unit("restart", required=True)
                return "配置已保存，服务正在重启"
            return "已保存"
        if action == "test":
            candidate = cfg.change(data, action, p)
            if not candidate["model"]:
                raise ValueError("请填写模型名称")
            t = time.monotonic()
            reply = Responder(cfg.engine(candidate))._request(
                [{"role": "user", "content": "请只回复 OK"}], 15
            )
            if not reply:
                raise ValueError("模型返回空内容")
            return f"模型连接成功 · {time.monotonic()-t:.2f} 秒"
        if action in ("retry", "ack"):
            control(data, action, p)
            return "已提交"
        if action == "probe":
            proc = subprocess.run(
                (
                    ["/usr/bin/mist-isle", "probe"]
                    if os.path.isfile("/usr/bin/mist-isle")
                    else [sys.executable, "-m", "mist_isle", "probe"]
                ),
                capture_output=True,
                timeout=22,
            )
            if proc.returncode:
                raise ValueError("未找到会话列表，请确认微信已登录、显示主窗口并启用辅助功能")
            return "微信会话列表可访问"
        if action == "local":
            return clients.perform(action, p["client"], p["filename"])
        if action in ("launch", "fetch", "site"):
            return clients.perform(action, p["client"])
        if action == "repo":
            subprocess.Popen(["xdg-open", "https://github.com/" + update.REPO])
            return ""
        if action in ("auto_check", "check", "download"):
            if action == "auto_check" and not data["auto"]:
                return
            try:
                info = update.check()
                if self.info.get("version") == info["version"] and self.info.get("ready"):
                    info = self.info
                if action != "check" and info["available"] and not info["ready"]:
                    info = update.download(info, self.cache)
                self.info = info
                return "检查完成" if not info["ready"] else "更新已就绪"
            except Exception:
                self.info = {"message": "无法获取或验证更新，请稍后重试"}
                raise
        if action == "install":
            active = unit("is-active")
            update.install(self.info, self.cache)
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, timeout=15)
            if active:
                unit("restart", required=True)
            os.execl("/usr/bin/mist-isle", "mist-isle", "gui")
        raise ValueError("未知操作")
