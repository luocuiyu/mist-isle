"""Optional desktop client discovery and user-initiated official downloads."""

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import requests

from . import settings

SITES = {"wechat": "https://linux.weixin.qq.com/", "qq": "https://im.qq.com/linuxqq/index.shtml"}
HOSTS = {"dldir1v6.qq.com", "dldir1.qq.com", "qqdl.gtimg.cn"}
CATALOG = "https://cdn-go.cn/qq-web/im.qq.com_new/latest/rainbow/linuxConfig.js"


def find(client):
    legacy = Path.home() / "qiqi/program"
    candidates = {
        "wechat": ["/opt/wechat/wechat", legacy / "wechat/wechat"],
        "qq": ["/opt/QQ/qq", legacy / "qq/opt/QQ/qq"],
    }[client]
    for path in (shutil.which(client), *candidates):
        if path and os.access(path, os.X_OK) and Path(path).is_file():
            return str(path)
    return None


def url(client, arch):
    if arch not in ("amd64", "arm64"):
        raise ValueError("当前架构请使用官网手动安装")
    if client == "wechat":
        slug = "x86_64" if arch == "amd64" else "arm64"
        return f"https://dldir1v6.qq.com/weixin/Universal/Linux/WeChatLinux_{slug}.deb"
    r = requests.get(CATALOG, timeout=12, allow_redirects=False)
    r.raise_for_status()
    info, _ = json.JSONDecoder().raw_decode(r.text.split("var params=", 1)[1].lstrip())
    return info["x64DownloadUrl" if arch == "amd64" else "armDownloadUrl"]["deb"]


def download(client, local=None):
    if client not in SITES:
        raise ValueError("未知客户端")
    arch = subprocess.check_output(["dpkg", "--print-architecture"], text=True).strip()
    link = None if local else url(client, arch)
    dest = settings.HOME / "clients"
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir=dest) as tmp:
        pkg = Path(tmp) / (client + ".deb")
        if local:
            source = Path(local)
            if not source.is_file() or source.suffix != ".deb" or source.stat().st_size > 1024**3:
                raise ValueError("请选择小于 1 GiB 的本地 deb 文件")
            shutil.copyfile(source, pkg)
        for _ in range(0 if local else 4):
            parts = urlsplit(link)
            if parts.scheme != "https" or parts.hostname not in HOSTS or parts.username or parts.port:
                raise ValueError("下载来源不在官方名单，请使用官网")
            with requests.get(link, stream=True, timeout=(12, 45), allow_redirects=False) as r:
                if r.is_redirect:
                    link = r.headers["Location"]
                    continue
                if r.status_code != 200:
                    raise ValueError("官方下载暂时不可用，请使用官网")
                with pkg.open("xb") as f:
                    for chunk in r.iter_content(256 * 1024):
                        if f.tell() + len(chunk) > 1024**3:
                            raise ValueError("客户端文件过大")
                        f.write(chunk)
                if r.headers.get("Content-Length") and not r.headers.get("Content-Encoding"):
                    if pkg.stat().st_size != int(r.headers["Content-Length"]):
                        raise ValueError("客户端包下载不完整")
                break
        if not pkg.exists():
            raise ValueError("客户端下载跳转次数过多")

        def meta(key):
            return subprocess.check_output(
                ["dpkg-deb", "-f", str(pkg), key], text=True, timeout=12
            ).strip()

        if (
            meta("Architecture") != arch
            or meta("Package")
            not in {"wechat": {"wechat", "wechat-universal"}, "qq": {"linuxqq", "qq"}}[client]
        ):
            raise ValueError("下载的客户端包名或架构不符")
        subprocess.run(
            ["dpkg-deb", "--contents", str(pkg)],
            check=True,
            timeout=120,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        target = dest / pkg.name
        os.replace(pkg, target)
        return target


def perform(action, client, local=None):
    if action == "site":
        subprocess.Popen(["xdg-open", SITES[client]])
        return "已打开官方网站"
    path = find(client)
    if action == "launch":
        if not path:
            raise ValueError("请先下载客户端")
        args = [path] + (["--force-renderer-accessibility"] if client == "wechat" else [])
        subprocess.Popen(args, env={**os.environ, "QT_LINUX_ACCESSIBILITY_ALWAYS_ON": "1"})
        return "已请求启动客户端，如已启动请直接使用原窗口"
    if path:
        raise ValueError("已检测到现有客户端，跳过下载")
    try:
        pkg = download(client, local)
    except (ValueError, KeyError, IndexError, OSError, subprocess.SubprocessError):
        if local:
            raise ValueError("无法校验本地安装包，请确认包名、架构及文件完整性")
        subprocess.Popen(["xdg-open", SITES[client]])
        return "自动下载或校验未成功，已打开官网，请选择对应架构的 deb"
    subprocess.Popen(["xdg-open", str(pkg)])
    return "已检查包名和架构，请在系统安装器中确认。文件位于 " + str(pkg)
