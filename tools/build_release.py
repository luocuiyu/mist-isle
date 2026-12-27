#!/usr/bin/env python3
"""Build deterministic GitHub assets from one committed Git tree, never the live VM."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import tarfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "wuyu-desktop/"
DEB = "kernel/wuyu-wxcal_0.5.17_all.deb"
REQUIRED = {"README.md", "WECHAT_PERSONA.md", "HOOK.md", "OPERATIONS.md",
            "config.example.json", "deploy.py", "service/poll_loop.py",
            "examples/wuyu-desktop-watch.sh", "examples/reply.py", "examples/install_host.py",
            "examples/muse_persona.py", "adapter/listener.py", "adapter/send_voice.py",
            "examples/voice.py", "service/voice_rpc.py", "service/poll.py", DEB}
# Unexpected files fail the build rather than silently including state or credentials.
ALLOWED = re.compile(r"(?:adapter|service|examples)/[A-Za-z0-9_-]+\.py"
                     r"|examples/[A-Za-z0-9_-]+\.example\.json"
                     r"|examples/ssh-config\.example|\.gitignore")
PRIVATE = re.compile(r"(?:^|[/_-])(?:secrets?|credentials?|tokens?|passwords?|private)(?:[._-]|$)", re.I)


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encoded(obj):
    return (json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode()


def prompts(readme):
    doc = readme.decode("utf-8")
    start = doc.index('<a name="muse-prompts"></a>')
    end = doc.index("\n## 工作方式", start)
    section = doc[start:end].rstrip() + "\n"
    for key in ("connect", "voice", "memory", "fallback"):
        if f'<a name="muse-{key}"></a>' not in section:
            raise ValueError(f"Missing Muse prompt: {key}")
    return section.replace("](wuyu-desktop/", "](").encode()


def release_files(snapshot):
    files = {}
    with tarfile.open(fileobj=io.BytesIO(snapshot), mode="r:") as tree:
        for item in tree:
            if item.isdir():
                continue
            if not item.isfile():
                raise ValueError(f"Not a regular Git file: {item.name}")
            if item.name == "README.md":
                files["MUSE_PROMPTS.md"] = prompts(tree.extractfile(item).read())
                continue
            if item.name == "AGENTS.md":
                files["AI_DEPLOY.md"] = tree.extractfile(item).read()
                continue
            path = item.name.removeprefix(PREFIX)
            if (path == item.name or PRIVATE.search(path)
                    or (path not in REQUIRED and not ALLOWED.fullmatch(path))):
                raise ValueError(f"Refusing unexpected release path: {item.name}")
            files[path] = tree.extractfile(item).read()
    missing = (REQUIRED | {"MUSE_PROMPTS.md", "AI_DEPLOY.md"}) - files.keys()
    if missing:
        raise ValueError(f"Missing release files: {sorted(missing)}")
    return files


def build(version, ref, output):
    if not re.fullmatch(r"[0-9]{4}\.[0-9]{2}\.[0-9]{2}(?:\.[0-9]+)?", version):
        raise ValueError("Expected version YYYY.MM.DD or YYYY.MM.DD.N")
    commit = git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    files = release_files(git("archive", "--format=tar", commit, "README.md", "AGENTS.md", "wuyu-desktop"))
    info = dict(version=version, tag="kernel-" + version, commit=commit)
    files["RELEASE.json"] = encoded(dict(info, files={p: digest(b) for p, b in files.items()}))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for path, data in sorted(files.items()):
            # ZipInfo defaults to a fixed 1980 date. Never embed the build clock or OS.
            entry = zipfile.ZipInfo(PREFIX + path)
            entry.create_system = 3
            entry.external_attr = (0o100755 if path.endswith(".sh") else 0o100644) << 16
            archive.writestr(entry, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    name = f"wuyu-kernel-{version}.zip"
    assets = {name: buf.getvalue(), Path(DEB).name: files[DEB]}
    assets["release.json"] = encoded(dict(info, archive=name, sha256=digest(assets[name])))
    assets["SHA256SUMS"] = "".join(f"{digest(data)}  {key}\n" for key, data in assets.items()).encode()
    output.mkdir(parents=True, exist_ok=True)
    for key, data in assets.items():
        (output / key).write_bytes(data)
    return info


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True, help="e.g. 2026.12.27.2")
    parser.add_argument("--ref", default="HEAD", help="Git revision to package (default HEAD)")
    parser.add_argument("--output", type=Path, help="Asset directory (default dist/VERSION)")
    args = parser.parse_args()
    output = args.output or ROOT / "dist" / args.version
    try:
        info = build(args.version, args.ref, output)
    except (ValueError, OSError, tarfile.TarError, subprocess.CalledProcessError) as err:
        parser.error(str(err))
    print(f"{info['tag']} {info['commit']} -> {output}")


if __name__ == "__main__":
    main()
