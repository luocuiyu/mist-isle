"""Anonymous Releases client. Only a pinned signing key may authorize a package."""

import os
import re
import subprocess
import tempfile
from pathlib import Path

import requests

from . import __version__

REPO = "luocuiyu/mist-isle"
KEY = Path(__file__).with_name("release.pub")
LIMIT = 16 * 1024 * 1024


def version(tag):
    if not re.fullmatch(r"v?[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}", tag):
        raise ValueError("无法识别版本")
    return tuple(map(int, tag.lstrip("v").split(".")))


def check():
    r = requests.get(f"https://api.github.com/repos/{REPO}/releases/latest", timeout=(5, 12))
    r.raise_for_status()
    release = r.json()
    tag = release["tag_name"]
    available = version(tag) > version(__version__)
    name = f"mist-isle_{tag.lstrip('v')}_all.deb"
    if available and not {name, name + ".sig"} <= {a["name"] for a in release["assets"]}:
        raise ValueError("发布文件尚未齐全")
    return dict(version=tag, available=available, checked=True, ready=False, name=name)


def verify(package, signature, expected):
    if version(expected) <= version(__version__):
        raise ValueError("拒绝降级或重复安装")
    result = subprocess.run(
        [
            "/usr/bin/openssl",
            "pkeyutl",
            "-verify",
            "-rawin",
            "-pubin",
            "-inkey",
            str(KEY),
            "-in",
            str(package),
            "-sigfile",
            str(signature),
        ],
        capture_output=True,
        timeout=10,
    )
    if result.returncode:
        raise ValueError("安装包签名无效")
    for field, value in [
        ("Package", "mist-isle"),
        ("Version", expected.lstrip("v")),
        ("Architecture", "all"),
    ]:
        actual = subprocess.check_output(
            ["/usr/bin/dpkg-deb", "-f", str(package), field], text=True, timeout=10
        )
        if actual.strip() != value:
            raise ValueError("包名、版本或架构不匹配")


def download(info, root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = info["name"]
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        for suffix, size in [(".sig", 64), ("", LIMIT)]:
            url = f"https://github.com/{REPO}/releases/download/{info['version']}/{name}{suffix}"
            with requests.get(url, stream=True, timeout=(8, 25)) as r:
                r.raise_for_status()
                with (Path(tmp) / (name + suffix)).open("xb") as f:
                    for chunk in r.iter_content(65536):
                        if f.tell() + len(chunk) > size:
                            raise ValueError("下载超过大小限制")
                        f.write(chunk)
        verify(Path(tmp) / name, Path(tmp) / (name + ".sig"), info["version"])
        for suffix in (".sig", ""):
            os.replace(Path(tmp) / (name + suffix), root / (name + suffix))
    return dict(info, ready=True)


def install(info, root):
    if not info.get("ready"):
        raise ValueError("请先下载并验证更新")
    pkg = root / info["name"]
    sig = root / (info["name"] + ".sig")
    verify(pkg, sig, info["version"])
    # pkexec supplies the admin prompt. The helper verifies its own private copy again.
    with tempfile.TemporaryFile() as payload:
        payload.write(sig.read_bytes() + pkg.read_bytes())
        payload.seek(0)
        subprocess.run(
            ["/usr/bin/pkexec", "/usr/lib/mist-isle/install-update", info["version"]],
            stdin=payload,
            check=True,
            timeout=300,
        )
