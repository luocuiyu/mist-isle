"""Single-user configuration. Never expose stored credentials to the UI."""

import json
import os
import secrets
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from .config import Config, DEFAULTS, _deep_merge

HOME = Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local/share") / "mist-isle"
PORT = 18732
SECRET_FIELDS = ("key", "reader_key", "writer_key", "token", "webui_key", "control")
INITIAL = dict(
    base="http://127.0.0.1:11434/v1",
    model="",
    quiet=1800,
    memory=True,
    summary=True,
    persona=DEFAULTS["persona_fallback"],
    ordinary=DEFAULTS["ordinary_persona"],
    auto=True,
    contacts=[],
    wechat=False,
    qq=False,
    mode="native",
    alias="",
    reader="http://127.0.0.1:38080",
    writer="http://127.0.0.1:38081",
    ws="ws://127.0.0.1:3001",
)


def save(data):
    HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=HOME, delete=False, encoding="utf8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(f.name, HOME / "settings.json")


def load():
    path = HOME / "settings.json"
    if not path.exists():
        save(dict(INITIAL, control=secrets.token_urlsafe(32)))
    return {**INITIAL, **json.loads(path.read_text(encoding="utf8"))}


def public(data):
    return {
        **{k: data[k] for k in INITIAL},
        **{k: bool(data.get(k)) for k in SECRET_FIELDS if k != "control"},
    }


def validate_contacts(data):
    ids, names, owners = set(), set(), set()
    for item in data["contacts"]:
        ch, role, name, ident = (item[k] for k in ("channel", "role", "name", "id"))
        if ch not in ("wechat", "qq") or role not in ("owner", "friend", "ordinary", "free"):
            raise ValueError("会话类型错误")
        if not ident or (ch == "qq" and not ident.isdigit()):
            raise ValueError("请输入有效的会话 ID")
        if (ch, ident) in ids or (ch == "wechat" and name in names):
            raise ValueError("会话 ID 或微信备注重复")
        ids.add((ch, ident))
        if ch == "wechat":
            if not name:
                raise ValueError("微信需要具体的会话标题")
            names.add(name)
            if data["mode"] == "bridge" and (
                ident == name or (role in ("free", "ordinary")) != ident.endswith("@chatroom")
            ):
                raise ValueError("桥接模式需要真实的好友或群 ID，请先编辑会话")
        if role == "owner":
            if ch in owners:
                raise ValueError("每个平台只允许一个主人")
            owners.add(ch)


def change(data, op, p):
    result = dict(data, contacts=list(data["contacts"]))
    if op in ("add", "edit", "remove"):
        idx = p["index"]
        if op != "add" and not 0 <= idx < len(result["contacts"]):
            raise ValueError("找不到会话")
        if op == "remove":
            result["contacts"].pop(idx)
        else:
            ident = p["peer"] or (
                p["name"] if p["network"] == "wechat" and data["mode"] == "native" else ""
            )
            item = dict(name=p["name"] or ident, id=ident, role=p["role"], channel=p["network"])
            if op == "add":
                result["contacts"].append(item)
            else:
                result["contacts"][idx] = item
    else:
        for k, v in p.items():
            if k in INITIAL and k != "contacts" or k in SECRET_FIELDS[:-1] and v:
                result[k] = v
        if p.get("clear_key"):
            result["key"] = ""
        if (
            "base" in p
            and p["base"] != data["base"]
            and data.get("key")
            and not (p.get("key") or p.get("clear_key"))
        ):
            raise ValueError("更改模型地址时请重新填写或清除密钥")
        if any(c in result.get("token", "") for c in "\r\n"):
            raise ValueError("访问令牌不能包含换行")
        result["quiet"] = int(result["quiet"])
        if not 100 <= result["quiet"] <= 5000:
            raise ValueError("合并等待应在 100 至 5000 毫秒之间")
        for k in ("base", "reader", "writer", "ws"):
            url = urlsplit(result[k])
            if not url.hostname or url.username or url.password or url.fragment or url.query:
                raise ValueError("接口地址格式不正确")
            if k != "base" and url.hostname not in ("127.0.0.1", "localhost", "::1"):
                raise ValueError("消息通道只允许本机地址")
            if url.scheme not in (("ws",) if k == "ws" else ("http", "https")):
                raise ValueError("接口协议有误")
    validate_contacts(result)
    return result


def engine(data):
    wx = [r for r in data["contacts"] if r["channel"] == "wechat"]
    qq = [r for r in data["contacts"] if r["channel"] == "qq"]
    owner = next((r for r in wx if r["role"] == "owner"), {})
    owner_qq = next((r["id"] for r in qq if r["role"] == "owner"), "")
    folder = HOME / "state"
    props = {
        "model": dict(base_url=data["base"], model=data["model"], api_key=data.get("key", "")),
        "owner": dict(name=owner.get("name", ""), wechat=owner.get("id", ""), qq=owner_qq),
        "wechat": dict(
            enabled=data["wechat"],
            mode=data["mode"],
            alias=data["alias"],
            contacts=wx,
            state_dir=str(folder / "wechat"),
            reader_base=data["reader"].rstrip("/"),
            ui_base=data["writer"].rstrip("/"),
            direct=dict(peer=owner.get("id", ""), name=owner.get("name", "")),
            owner_name=data["alias"],
            private_users=[r for r in wx if r["role"] == "friend"],
            groups=[dict(r, mode=r["role"]) for r in wx if r["role"] in ("ordinary", "free")],
        ),
        "qq": dict(
            enabled=data["qq"],
            ws_url=data["ws"],
            access_token=data.get("token", ""),
            state_dir=str(folder / "qq"),
            groups_enabled=True,
            private_qq=[r["id"] for r in qq if r["role"] == "friend"],
            group_ids=[r["id"] for r in qq if r["role"] == "ordinary"],
            autonomous_group_ids=[r["id"] for r in qq if r["role"] == "free"],
        ),
        "persona_fallback": data["persona"],
        "ordinary_persona": data["ordinary"],
        "pacing": {"quiet_ms": data["quiet"]},
        "longterm": dict(enabled=data["memory"], summarize=data["summary"]),
    }
    props["wechat"].update(api_token=data.get("reader_key", ""), ui_token=data.get("writer_key", ""))
    return Config(_deep_merge(DEFAULTS, props), HOME)
