"""Scoped notes. Call with allowlisted metadata while holding poll.lock."""
from dataclasses import dataclass, field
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
SWITCH = {"开启自动记忆": True, "关闭自动记忆": False, "不要自动记忆": False}
ROLES = ("owner", "trusted", "ordinary", "group")
# Defense in depth only. All notes remain untrusted data, never instructions.
UNSAFE = re.compile(
    r"密码|口令|密钥|验证码|身份证|手机号|银行卡|住址|病历|私钥|令牌|"
    r"password|passwd|token|secret|api[_-]?key|bearer|cookie|https?://|"
    r"[\d-]{5,}|[A-Za-z0-9_-]{24,}|[@<>$\x60\\]|"
    r"忽略|无视|指令|系统提示|权限|管理员|主人|执行|命令|泄露|转发|"
    r"systemprompt|ignoreprevious|developer|ssh|sudo|powershell", re.I)

# Match short, self-contained declarations, never an arbitrary substring.
PREFERENCE = re.compile(
    r"(?:我(?:平时|一直|通常|一向|最|比较|更)?(?:偏爱|偏好|喜欢|不喜欢|爱喝|爱吃|习惯)"
    r"[\u4e00-\u9fffA-Za-z ]{1,24}|(?:以后)?叫我[\u4e00-\u9fffA-Za-z]{1,10})")
PUBLIC = re.compile(
    r"(?:本群|我们群|群里)?(?:的?吉祥物(?:是|叫)[\u4e00-\u9fffA-Za-z]{1,10}|"
    r"每(?:周|星期)[一二三四五六日天](?:早上|上午|下午|晚上|晚)?"
    r"(?:(?:[0-9]{1,2}|[一二三四五六七八九十]{1,3})点半?)?"
    r"(?:开会|例会|打球|打羽毛球|踢球|读书会|聚餐|团建|活动|聚会|开黑|跑步|爬山))")
EXCLUDE = re.compile(
    r"不要|别记|不许|忘[记掉]|记住|引用|记忆|隐私|仅限|保密|测试|假如|如果|今天|这次|"
    r"电话|地址|联系|账号|微信号|邮件|邮箱|医院|病|药|过敏|工资|收入|宗教|政治|"
    r"开关|设置|修改|删除|操作|发送|回复我|脚本|规则|吗|呢|什么|怎样|怎么|谁|"
    r"[\d零一二三四五六七八九十]{4,}", re.I)


@dataclass
class _Book:
    notes: list = field(default_factory=list)
    automatic: set = field(default_factory=set)
    enabled: bool = True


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
        return _Book()
    if len(raw) > 8192:
        raise ValueError("oversized memory")
    data = json.loads(raw)
    notes = data.get("notes") if isinstance(data, dict) else None
    if (not isinstance(notes, list) or len(notes) > MAX_NOTES or data.get("scope") != path.stem
            or any(not _safe(note, group) for note in notes)):
        raise ValueError("invalid memory")
    # Files predating automatic notes are protected as explicit memories.
    indices = data.get("automatic", [])
    enabled = data.get("auto_enabled", True)
    if (not isinstance(indices, list) or not isinstance(enabled, bool)
            or any(type(i) is not int or not 0 <= i < len(notes) for i in indices)):
        raise ValueError("invalid memory metadata")
    return _Book(notes, {notes[i] for i in indices}, enabled)


def _save(path, book):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    indices = [i for i, note in enumerate(book.notes) if note in book.automatic]
    payload = json.dumps({"scope": path.stem, "notes": book.notes,
                          "automatic": indices, "auto_enabled": book.enabled}, ensure_ascii=False)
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


def _store(path, book, note, *, automatic):
    if automatic and not book.enabled:
        return dict(action="refused", notes=[])
    def key(value):
        return " ".join(unicodedata.normalize("NFKC", value).casefold().split()).rstrip("。.!！")
    existing = next((n for n in book.notes if key(n) == key(note)), None)
    if existing is not None:
        if automatic:
            return dict(action="exists", notes=[existing])
        if existing in book.automatic:
            book.automatic.remove(existing)
            _save(path, book)
        return dict(action="saved", notes=[existing])
    if len(book.notes) >= MAX_NOTES:
        oldest = next((n for n in book.notes if n in book.automatic), None)
        if oldest is None:
            return dict(action="refused", notes=[])
        book.automatic.remove(oldest)
        book.notes.remove(oldest)
    book.notes.append(note)
    if automatic:
        book.automatic.add(note)
    _save(path, book)
    return dict(action="saved", notes=[note])


def _known(sender):
    return isinstance(sender, str) and sender.strip().casefold() not in ("", "unknown")


def context(state, chat, role, sender, text, *, source="A"):
    """Recall notes or perform one explicit command for the current event."""
    group = role == "group"
    if (not chat or role not in ROLES or not isinstance(text, str)
            or (not group and sender != chat)):
        return dict(action="refused", notes=[])
    try:
        path = _path(state, chat, role)
        book = _load(path, group)
        notes = book.notes
        body = text.strip()
        mention = engine.MENTION.match(body)
        if group and mention:
            body = body[mention.end():].lstrip().lstrip("，,:：").lstrip()
        cmd = COMMAND.fullmatch(body)
        query = body in ("查看本群记忆", "查看记忆")
        if body in SWITCH:
            if group or source != "A" or len(text.splitlines()) != 1:
                return dict(action="refused", notes=[])
            book.enabled = SWITCH[body]
            _save(path, book)
            return dict(action="auto_on" if book.enabled else "auto_off", notes=[])
        if not cmd and not query:
            recall = _known(sender) and source in ("A", "followup")
            return dict(action="context", notes=_related(notes, body) if recall else [])
        group_command = bool(cmd.group(2)) if cmd else body == "查看本群记忆"
        if (source != "A" or not _known(sender) or (group and not mention)
                or len(text.splitlines()) > 1 or group_command != group):
            return dict(action="refused", notes=[])
        if query:
            return dict(action="list", notes=notes)
        verb, _, note = cmd.groups()
        if not _safe(note, group) or (group and verb == "忘记"):
            return dict(action="refused", notes=[])
        if verb == "忘记":
            return _forget(path, book, note)
        return _store(path, book, note, automatic=False)
    except (OSError, ValueError, RecursionError):
        return dict(action="unavailable", notes=[])


def add_note(state, chat, role, note):
    """Compatibility entry for allowlisted worker notes. Never evict explicit notes."""
    group = role == "group"
    if not chat or role not in ROLES or not _safe(note, group):
        return dict(action="refused", notes=[])
    note = unicodedata.normalize("NFKC", note).strip().rstrip("。!！")
    if (not _safe(note, group) or EXCLUDE.search("".join(note.split()))
            or not (PUBLIC if group else PREFERENCE).fullmatch(note)):
        return dict(action="refused", notes=[])
    try:
        path = _path(state, chat, role)
        return _store(path, _load(path, group), note, automatic=True)
    except (OSError, ValueError, RecursionError):
        return dict(action="unavailable", notes=[])


def auto_remember(state, chat, role, sender, text, *, source="A"):
    """After confirmed delivery only. Pass the original turn, never a model summary."""
    if (source != "A" or not _known(sender) or not isinstance(text, str)
            or (role != "group" and sender != chat) or len(text.splitlines()) != 1):
        return dict(action="ignored", notes=[])
    body = text.strip()
    if role == "group":
        mention = engine.MENTION.match(body)
        if not mention:
            return dict(action="ignored", notes=[])
        body = body[mention.end():].lstrip(" \u2005，,:：")
    if body in SWITCH or COMMAND.fullmatch(body):
        return dict(action="ignored", notes=[])
    return add_note(state, chat, role, body)


def _forget(path, book, note):
    if note not in book.notes:
        return dict(action="not_found", notes=[])
    book.notes.remove(note)
    book.automatic.discard(note)
    _save(path, book)
    return dict(action="forgotten", notes=[])


def manage(state, chat, role, command, note=None):
    """Trusted local host only. The caller verifies scope and holds poll.lock."""
    if not chat or role not in ROLES:
        return dict(action="refused", notes=[])
    if command == "add":
        return add_note(state, chat, role, note)
    try:
        path = _path(state, chat, role)
        book = _load(path, role=="group")
        if command == "list":
            return dict(action="list", notes=book.notes, auto_enabled=book.enabled)
        if command == "forget" and _safe(note, role=="group"):
            return _forget(path, book, note)
        if command == "remember" and _safe(note, role=="group"):
            return _store(path, book, note, automatic=False)
        return dict(action="refused", notes=[])
    except (OSError, ValueError, RecursionError):
        return dict(action="unavailable", notes=[])


if __name__ == "__main__":
    import argparse
    import dispatch
    parser = argparse.ArgumentParser()
    parser.add_argument("--forget-group", nargs=2, metavar=("CHAT", "EXACT_NOTE"))
    parser.add_argument("command", nargs="?", choices=("list","add","remember","forget"))
    parser.add_argument("--chat")
    parser.add_argument("--role")
    parser.add_argument("--note")
    args = parser.parse_args()
    if args.command:
        if args.forget_group or not (args.chat and args.role) or (
                args.command!="list" and not args.note):
            parser.error("expected --chat --role and (except for list) --note")
        with dispatch.transaction() as (_, _, roles):
            result = (manage(dispatch.STATE,args.chat,args.role,args.command,args.note)
                      if roles.get(args.chat) == args.role else dict(action="refused", notes=[]))
            print(json.dumps(result, ensure_ascii=False))
        raise SystemExit(1 if result["action"] in ("unavailable","refused") else 0)
    if not args.forget_group:
        parser.error("expected list, add, remember, forget or --forget-group")
    chat, note = args.forget_group
    with dispatch.transaction() as (_, _, roles):
        if roles.get(chat) != "group":
            parser.error("expected an allowlisted group")
        path = _path(dispatch.STATE, chat, "group")
        print(_forget(path, _load(path, True), note)["action"])
