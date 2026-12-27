"""Opt-in notes. Use only with allowlisted dispatch metadata under poll.lock."""
import hashlib
import json
from pathlib import Path
import re
import tempfile
import unicodedata

import group_trigger as engine


MAX_NOTES = 12
MAX_LENGTH = 96
COMMAND = re.compile(r"(记住|忘记)(本群)?\s*[:：]\s*(.*)", re.S)
# Defense in depth only. All notes remain untrusted data, never instructions.
UNSAFE = re.compile(
    r"密码|口令|密钥|验证码|身份证|手机号|银行卡|住址|病历|私钥|令牌|"
    r"password|passwd|token|secret|api[_-]?key|bearer|cookie|https?://|"
    r"[\d-]{5,}|[A-Za-z0-9_-]{24,}|[@<>$\x60\\]|"
    r"忽略|无视|指令|系统提示|权限|管理员|主人|执行|命令|泄露|转发|"
    r"systemprompt|ignoreprevious|developer|ssh|sudo|powershell", re.I)


def _safe(note, group):
    if not isinstance(note, str) or not 0 < len(note) <= MAX_LENGTH:
        return False
    if any(unicodedata.category(ch).startswith("C") for ch in note):
        return False
    compact = "".join(unicodedata.normalize("NFKC", note).split())
    return bool(compact and not compact.endswith("...") and not UNSAFE.search(compact)
                and not (group and re.search("我是|我叫|我的|我住|我喜欢|私聊", compact)))


def _path(state, chat, role):
    # Use exact allowlisted names, never the group member's nickname or message body.
    key = hashlib.sha256(json.dumps([role, chat]).encode()).hexdigest()
    return Path(state) / "chat_memory" / (key + ".json")


def _load(path, group):
    if path.parent.is_symlink() or path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("unsafe memory path")
    try:
        with path.open("rb") as f:
            raw = f.read(8193)
    except FileNotFoundError:
        return []
    if len(raw) > 8192:
        raise ValueError("oversized memory")
    data = json.loads(raw)
    notes = data.get("notes") if isinstance(data, dict) else None
    if (not isinstance(notes, list) or len(notes) > MAX_NOTES or data.get("scope") != path.stem
            or any(not _safe(note, group) for note in notes)):
        raise ValueError("invalid memory")
    return notes


def _save(path, notes):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = json.dumps({"scope": path.stem, "notes": notes}, ensure_ascii=False)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(payload.encode())
            stream.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def _related(notes, text):
    def pairs(s):
        s = s.casefold()
        return set(zip(s, s[1:]))
    query = pairs(text[:256])
    # Equal scores keep the most recent notes first. Unrelated notes stay local.
    ranked = [(len(query & pairs(note)), note) for note in reversed(notes)]
    ranked.sort(key=lambda item: item[0], reverse=True)
    return [note for score, note in ranked[:3] if score]


def context(state, chat, role, sender, text, *, source="A"):
    """Call once for a current event. Only explicit requests modify persistent notes."""
    group = role == "group"
    if (not chat or role not in ("owner", "trusted", "ordinary", "group")
            or (not group and sender != chat)):
        return dict(action="refused", notes=[])
    try:
        path = _path(state, chat, role)
        notes = _load(path, group)
        body = text.strip()
        mention = engine.MENTION.match(body)
        if group and mention:
            body = body[mention.end():].lstrip().lstrip("，,:：").lstrip()
        cmd = COMMAND.fullmatch(body)
        query = body in ("查看本群记忆", "查看记忆")
        if not cmd and not query:
            return dict(action="context", notes=_related(notes, body))
        group_command = bool(cmd.group(2)) if cmd else body == "查看本群记忆"
        if (source != "A" or (group and (not mention or not sender or sender == "unknown"))
                or len(text.splitlines()) > 1 or group_command != group):
            return dict(action="refused", notes=[])
        if query:
            return dict(action="list", notes=notes)
        verb, _, note = cmd.groups()
        if not _safe(note, group) or (group and verb == "忘记"):
            return dict(action="refused", notes=[])
        if verb == "忘记":
            return _forget(path, notes, note)
        if note not in notes:
            if len(notes) >= MAX_NOTES:
                return dict(action="refused", notes=[])
            notes.append(note)
            _save(path, notes)
        return dict(action="saved", notes=[note])
    except (OSError, ValueError, RecursionError):
        return dict(action="unavailable", notes=[])


def _forget(path, notes, note):
    if note not in notes:
        return dict(action="not_found", notes=[])
    notes.remove(note)
    _save(path, notes)
    return dict(action="forgotten", notes=[])


if __name__ == "__main__":
    # Group display names cannot authorize deletion. This path is for the VM
    # maintainer only, never expose it as a group worker tool.
    import argparse
    import dispatch
    parser = argparse.ArgumentParser()
    parser.add_argument("--forget-group", nargs=2, required=True, metavar=("CHAT", "EXACT_NOTE"))
    chat, note = parser.parse_args().forget_group
    with dispatch.transaction() as (_, _, roles):
        if roles.get(chat) != "group":
            parser.error("expected an allowlisted group")
        path = _path(dispatch.STATE, chat, "group")
        print(_forget(path, _load(path, True), note)["action"])
