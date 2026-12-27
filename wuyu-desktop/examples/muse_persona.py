#!/usr/bin/env python3
"""Muse-side memory sync. Accept only the VM management record, never a WAKE."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

BEGIN = "<!-- wuyu-wechat:begin -->"
END = "<!-- wuyu-wechat:end -->"
TOPIC = Path("memory/topics/wuyu.md")
INDEX = Path("MEMORY.md")
LABEL = "微信设定摘要："
LINK = ("## 雾屿微信设定入口\n"
        "仅用于微信。主人询问微信设定、版本、语气或人格时，先读取 ~/memory/topics/wuyu.md "
        "中雾屿微信设定的最新版本和正文，说明人格与互动习惯。名单和权限另查当前配置。")


def revision(text):
    if not text.strip() or len(text.encode()) > 16384 or BEGIN in text or END in text:
        raise ValueError("invalid profile")
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def blocks(text):
    version = revision(text)
    summary = next((line for line in text.splitlines() if line.startswith(LABEL)), "")
    title = f"## 雾屿微信设定 · {version}"
    index = (title + "\n" + (summary[:240] + "\n" if summary else "") +
             "仅用于微信。主人询问微信设定、语气或人格时，先查 ~/memory/topics/wuyu.md "
             "内同版本的设定，说明人格和互动习惯。名单与权限另查当前配置。")
    return {TOPIC: title + "\n" + text, INDEX: index}


def read(path):
    if path.is_symlink():
        raise ValueError("refusing symlink")
    try:
        return path.read_bytes().decode("utf8")
    except FileNotFoundError:
        return ""


def section(source):
    """Return only the managed section. Refuse ambiguous boundaries."""
    if BEGIN not in source and END not in source:
        return ""
    if source.count(BEGIN) != 1 or source.count(END) != 1 or source.index(END) < source.index(BEGIN):
        raise ValueError("ambiguous memory markers")
    return source[source.index(BEGIN):source.index(END) + len(END)]


def wrap(body):
    return BEGIN + "\n" + body + "\n" + END


def verified(home):
    topic = section(read(home / TOPIC))
    if not topic:
        return "none"
    # Skip the marker and title, preserving all original line breaks in the profile.
    text = topic.split("\n", 2)[-1].removesuffix("\n" + END)
    expected = blocks(text)
    # Some Muse installations only allow the native editor to touch MEMORY.md.
    # Accept an explicitly provisioned, version-independent pointer in that case.
    index = section(read(home / INDEX))
    if topic != wrap(expected[TOPIC]) or index not in (wrap(expected[INDEX]), wrap(LINK)):
        return "none"
    return revision(text)


def replace(path, old, new):
    if new == old:
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(new.encode("utf8"))
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            if read(path) != old:
                raise ValueError("memory changed concurrently")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def install(home, record, known):
    text = record["prompt"]
    if set(record) != {"version", "prompt"} or revision(text) != record["version"]:
        raise ValueError("unexpected profile record")
    with (home / ".wuyu-persona.lock").open("a") as mutex:
        fcntl.flock(mutex, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # A manual sync can finish while the main Hook waits for its poll.
        current_version = verified(home)
        if current_version == record["version"]:
            return current_version
        if current_version != known:
            raise ValueError("memory updated since the poll began")
        changes = []
        for name, body in blocks(text).items():
            path = home / name
            if not path.resolve().is_relative_to(home.resolve()):
                raise ValueError("memory outside Muse home")
            old = read(path)
            current = section(old)
            if name == INDEX and current == wrap(LINK):
                continue
            if current:
                new = old.replace(current, wrap(body), 1)
            else:
                bom = "\ufeff" if old.startswith("\ufeff") else ""
                new = bom + wrap(body) + "\n\n" + old.removeprefix(bom)
            changes.append((path, old, new))
        for change in changes:
            replace(*change)
        version = verified(home)
        if version != record["version"]:
            raise ValueError("memory readback failed")
        return version


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--version", action="store_true", help="read back both files and print version or none")
    action.add_argument("--index-template", action="store_true", help="print the fixed entry for the Muse memory editor")
    action.add_argument("--install", metavar="KNOWN", help="install the VM record if memory is unchanged")
    args = parser.parse_args()
    if args.index_template:
        print(wrap(LINK))
        return
    try:
        home = Path.home()
        print(verified(home) if args.version else install(home, json.load(sys.stdin), args.install))
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        print("Muse memory sync failed:", type(exc).__name__, file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
