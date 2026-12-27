"""Version-bound native WeChat sticker choices. Only the panel driver touches Qt."""
import argparse
import base64
import json
import os
import re
import secrets
import time
import unicodedata

import dispatch as d
import delivery
import turns

TTL = 90
LIMIT = 15
ID = re.compile(r"([a-f0-9]{32})-([1-9]|1[0-5])")


class StickerError(RuntimeError):
    pass


def keyword(value):
    text = value.strip()
    if not 1 <= len(text) <= 24 or any(unicodedata.category(c).startswith("C") for c in value):
        raise StickerError("invalid_keyword")
    return text


def _directory():
    folder = d.STATE / "stickers"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink() or folder.stat().st_uid != os.getuid() or folder.stat().st_mode & 0o077:
        raise StickerError("unsafe_sticker_directory")
    return folder


def _cleanup(folder, now):
    files = [p for p in folder.iterdir() if re.fullmatch(r"[a-f0-9]{32}\.(?:png|json)",p.name)]
    for i, path in enumerate(sorted(files, key=lambda p: p.lstat().st_mtime, reverse=True)):
        if i >= 30 or now - path.lstat().st_mtime >= TTL:
            path.unlink(missing_ok=True)


def _write(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(data)


def _ticket(chat, fp, token):
    match = ID.fullmatch(token)
    if not match or not fp:
        raise StickerError("invalid_choice")
    key, index = match.groups()
    path = _directory() / (key + ".json")
    if path.is_symlink() or not path.is_file():
        raise StickerError("choice_unavailable")
    record = json.loads(path.read_bytes())
    if record["chat"] != chat or record["fp"] != fp:
        raise StickerError("choice_not_for_event")
    if not record["created"] <= time.time() < record["expires_at"]:
        raise StickerError("choice_expired")
    if index not in record["choices"]:
        raise StickerError("invalid_choice")
    return record, int(index)


def _guard(chat, fp):
    if fp is not None:
        if not fp:
            raise StickerError("invalid_fp")
        with d.transaction() as (states, _, roles):
            delivery.sticker_allowed(states.get(chat, {}), roles.get(chat), fp, time.time())
        delivery.check_row(chat, fp)
    else:
        if chat not in d.config()[1]:
            raise StickerError("not_allowed")
        delivery.fresh(chat)


def search(chat, query, fp=None, limit=10, inline=False):
    """Hold the UI only for the search, never while a worker chooses a tile."""
    query = keyword(query)
    if not 1 <= limit <= LIMIT:
        raise StickerError("invalid_limit")
    if chat not in d.config()[1]:
        raise StickerError("not_allowed")
    from sticker_panel import Panel
    with d.ui_lock():
        _guard(chat, fp)
        with Panel(chat, query) as panel:
            choices, png = panel.preview(limit)
        _guard(chat, fp)
        now = time.time()
        expires = now + TTL
        if fp is not None:
            with d.transaction() as (states, _, roles):
                delivery.validate(states.get(chat, {}), roles.get(chat), fp, now)
                expires = min(expires, d.deadline(turns.find(states[chat],fp)))
        folder = _directory()
        _cleanup(folder, now)
        key = secrets.token_hex(16)
        preview = folder / (key + ".png")
        _write(preview, png)
        if fp:
            _write(folder / (key + ".json"), json.dumps(dict(
                chat=chat, fp=fp, keyword=query, created=now, expires_at=expires,
                choices=choices), ensure_ascii=False).encode())
    reply = dict(ok=True, keyword=query, sendable=bool(fp), expires_at=expires,
                 preview_path=str(preview), results=[
                     dict(index=i, id=f"{key}-{i}") for i in sorted(choices)])
    if inline:
        reply["preview_data_url"] = "data:image/png;base64," + base64.b64encode(png).decode()
    return reply


def send(chat, payload, fp, guard, claim):
    """Called under delivery's UI lock. The caller owns the final receipt."""
    record, index = _ticket(chat, fp, payload)
    from sticker_panel import Panel
    with Panel(chat, keyword(record["keyword"])) as panel:
        def before_click():
            guard()
            if time.time() >= record["expires_at"]:
                raise StickerError("choice_expired")
        def commit():
            if time.time() >= record["expires_at"]:
                raise StickerError("choice_expired")
            claim()
        return panel.choose(index, record["choices"][str(index)], before_click, commit)


def cli(command, argv):
    parser = argparse.ArgumentParser(prog="listener.py " + command)
    parser.add_argument("chat")
    sending = command == "send-sticker"
    parser.add_argument("choice" if sending else "keyword")
    parser.add_argument("--fp", required=sending)
    if not sending:
        parser.add_argument("--limit", type=int, default=10)
        parser.add_argument("--inline", action="store_true")
    opts = parser.parse_args(argv)
    try:
        if sending:
            reply = delivery.deliver(opts.chat, opts.choice, opts.fp, kind=command)
        else:
            reply = search(opts.chat, opts.keyword, opts.fp, opts.limit, opts.inline)
    except Exception as exc:
        detail = str(exc) if isinstance(exc, (StickerError, delivery.Rejected)) else type(exc).__name__
        reply = dict(ok=False, result=detail, completed=False)
        if not sending:
            reply["fallback_allowed"] = delivery.can_fallback(opts.chat,opts.fp,detail)
    print(json.dumps(reply, ensure_ascii=False))
    return 0 if reply["ok"] else 1
