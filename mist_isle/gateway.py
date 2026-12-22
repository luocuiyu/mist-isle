"""Read a user-selected local OneBot profile and request an in-memory login QR."""

import base64
import hashlib
import io
import json
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests


def profile(filename):
    path = Path(filename)
    if not path.is_file() or path.stat().st_size > 1024**2:
        raise ValueError("请选择本机 OneBot 配置文件")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    servers = data["network"]["websocketServers"]
    enabled = [s for s in servers if s.get("enable") is True and s.get("host") == "127.0.0.1"]
    if len(enabled) != 1:
        raise ValueError("需要一个启用的 127.0.0.1 正向 WebSocket 服务")
    server = enabled[0]
    port = int(server["port"])
    token = server.get("token")
    if not (1 <= port <= 65535 and isinstance(token, str) and token.strip()):
        raise ValueError("请在网关设置有效的端口和访问令牌")
    result = dict(ws=f"ws://127.0.0.1:{port}", token=token)
    web = path.with_name("webui.json")
    if web.is_file() and web.stat().st_size < 1024**2:
        ui = json.loads(web.read_text(encoding="utf-8-sig"))
        if (
            ui.get("host") == "127.0.0.1"
            and str(ui.get("port")) == "6099"
            and isinstance(ui.get("token"), str)
            and ui["token"]
        ):
            result["webui_key"] = ui["token"]
    return result


def image(url):
    import qrcode
    from qrcode.image.pure import PyPNGImage

    parts = urlsplit(url)
    host = parts.hostname or ""
    if (
        parts.scheme != "https"
        or not (host == "qq.com" or host.endswith(".qq.com"))
        or parts.username
        or parts.password
        or len(url) > 2048
    ):
        raise ValueError("无法核对 QQ 登录地址")
    png = io.BytesIO()
    qrcode.make(url, image_factory=PyPNGImage, box_size=6, border=4).save(png)
    return "data:image/png;base64," + base64.b64encode(png.getvalue()).decode("ascii")


def login(key, show=False, cache=None):
    if not key:
        raise ValueError("请先导入 NapCat 配置或填写 WebUI 令牌")
    with requests.Session() as session:
        session.trust_env = False

        def post(path, **body):
            r = session.post(
                "http://127.0.0.1:6099/api/" + path, json=body, timeout=5, allow_redirects=False
            )
            if r.status_code != 200:
                raise ValueError("本机 NapCat 登录接口不可用")
            response = r.json()
            if response.get("code") != 0:
                raise ValueError("NapCat 拒绝请求，请检查 WebUI 令牌及登录状态")
            return response.get("data") or {}

        try:
            cache = cache if cache is not None else {}
            digest = hashlib.sha256((key + ".napcat").encode()).hexdigest()
            if show or cache.get("digest") != digest:
                auth = post("auth/login", hash=digest)
                cache.update(digest=digest, credential=auth["Credential"])
            session.headers["Authorization"] = "Bearer " + cache["credential"]
            status = post("QQLogin/CheckLoginStatus")
            if status.get("isLogin") is True:
                return {"logged": True}
            if not show:
                return {"logged": False}
            if not status.get("qrLoginAccepted"):
                post("QQLogin/RefreshQRcode")
                time.sleep(1.5)
            link = post("QQLogin/GetQQLoginQrcode").get("qrcode")
            if not isinstance(link, str) or not link:
                raise ValueError("暂无二维码，请检查网关登录页面")
            return {"logged": False, "image": image(link)}
        except requests.RequestException as exc:
            raise ValueError("请确认本机 NapCat WebUI 已在 127.0.0.1 的 6099 端口启动") from exc
