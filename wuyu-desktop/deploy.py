#!/usr/bin/env python3
"""Install or update the VM side from a verified, unpacked release. No WeChat I/O."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

SOURCE = Path(__file__).resolve().parent
PERSONA = "WECHAT_PERSONA.md"
# The last unversioned release (kernel-2026.12.27.1) shipped without RELEASE.json.
# Compare only managed files. Unknown changes require review even on the first upgrade.
LEGACY = {
    ".gitignore": "66c8d925a4de69314a3c49debf640ce86ac372b41f83d077e0b912a30deb3dbd",
    "HOOK.md": "50f4ab557daf8261817b0b6b0a93b5a9a1c87fe3cb6d199cd24e16bb9ce6d07c",
    "MUSE_PROMPTS.md": "924373d7271ec8e9a324a4fbe90f37adc0424efe13a2f3eb2b50ae431c034e04",
    "OPERATIONS.md": "2ed3007a3333d55e9a333e4263afea09cc1bee7269e8583245e0aba42eca9ab9",
    "README.md": "1c076373b3977c3b4f00434391e19320ad15f40640357380707ab3eaeb6456b4",
    "WECHAT_PERSONA.md": "28e6aca05d39cdee45c2f81a3c43b41694f840fc46553e41f9d84d1eec30da0b",
    "adapter/group_reply.py": "49df6594f4d56b31c22e30d6753ea7ea929162987918bf8a62c481fbca7ec5d6",
    "adapter/listener.py": "5028921e7e628a9e36f40c2b9ab08cae467e58df43e2fc3deac6e0ff34a98a6e",
    "adapter/send_voice.py": "9c5506112847260cc6ae7876b2882a7c9b6caf321228863e6714c0a926dc9cfb",
    "adapter/sticker_panel.py": "452786e01a713c63e731ac736c6c1071e2ec1d494c5ea4297aaab670717099b4",
    "adapter/stickers.py": "6147a062f24e1d6f7e20d9b7df69170d22ae1818e6c68a7a6c13db55403a1a46",
    "adapter/test_listener.py": "77a60855dc889573a2b76ca3d2039c179a1c8f07cb5d017e5dd6b54e47ed8bb8",
    "adapter/ui_lock.py": "832a5245e3da0f76ec5a1bdb35b8ecb7352c5da06588fe9ff8690d59aabc08c2",
    "config.example.json": "a741552c64616001deede3f7a8383c256119b29969bc3286a481d84b97eea08a",
    "examples/event.example.json": "eaf32ef32a2e998237f491e8215f755e5f85b1f5a1df312b89a98a249c363530",
    "examples/hook-config.example.json": "21ef6fbd0704aa3272e8ddb363e3fd994913d469307eca826e4453100d06b392",
    "examples/muse_persona.py": "e590f5c6f13fea66a530c92a29f120a0501206a5d4e31110ac8d3e209c67f4cc",
    "examples/reply.example.json": "ae68bbf1aa784ce1030faa3194a3a93f29b589bfabed1d148a6aecf41747b04d",
    "examples/reply.py": "cc43bbdd5de7540fe9832910adcb9680b2da9b16574a73cd59910d061a449910",
    "examples/ssh-config.example": "909ddb06aa45c4a5327eff9510f8b0818662f82845e1460c06da452a4395057d",
    "examples/sticker.py": "122dd837a6f1fad97341ff2ac413bd229cd63fa01253cd622fd72c0af319baa3",
    "examples/wuyu-desktop-watch.sh": "8ed66f766ad15ba24ce778d6098f652314e6165b1c36b92d9aaa90018be369e0",
    "kernel/wuyu-wxcal_0.5.17_all.deb": "06f9f34a3049fa68153b1daf61aaf83da21c554b4656c68eaad4fe119c25b651",
    "service/chat_memory.py": "f474d3644939cd30df00dc9536c34475b47d5ded076f38e603492e17a3bd0e71",
    "service/context_read.py": "df64f98711cf57d5aa6d0279609c85652e9522ec0e3ea6b49f565679111c3b6d",
    "service/delivery.py": "372c09660815d57bc0de6e123096d9e703146f38e15d1191c653a96b1f9b5be5",
    "service/dispatch.py": "79097fa23c795819900e227330cc5a1fc31dc8c8451933ae3949e7ee9dc0a4ca",
    "service/group_trigger.py": "faa35199eec5c2fbc8d633a11d88400d244e608c7ba9ad9ad784e484db82b829",
    "service/persona.py": "7f52d29a360d1e14c32c87dcafca4cb87f99a203fc6923df8c166b4b1be138ec",
    "service/poll.py": "a9bf7c63f6a646205667056947ddf777f8034bc64265a04558c87f5ac447e2df",
    "service/poll_loop.py": "8a1e29ac5bc37e2044cbb83f377bdb11c3fe1935be77979d77fb7836f76c2c75",
    "service/test_chat_memory.py": "77174df8d3a6abf3e4c6bbce4583d6020e09d07060ddf932267327a53571b10c",
    "service/test_config.py": "a4e9ef4c568b786abfc7261ccbef100dfa44376b5cda85ba3cd46c0a490d2707",
    "service/test_context_read.py": "7636ddd101827c93ebc543718ca665f21c5a03259ca8434a31c0e67b6c4e92a0",
    "service/test_dispatch.py": "6a38a5ba02fc3213971e3402e06d8e8b81f307cbb87153dd0b1411ede74b5134",
    "service/test_group_trigger.py": "2a10785be3bf14c5f58af1c6ff01bfebe947895d244a76cba2c004b4fc248049",
    "service/test_memory_sync.py": "ebc24ab58804dff6f58bc863fe07983d7dfffbd3c84182227d91baa3e4d8ec53",
    "service/test_persona.py": "d77e171ea1cb19dd30f547257065c2ac6ef026810229b479a77587e148d98ed7",
    "service/test_sticker_host.py": "a676e16431d62874e9e0d20e86ee10f44ddccab1df567e6708c5ba319a8a7de6",
    "service/test_sticker_panel.py": "64d36b7fd625174bc2efdf47f8c166034aade025fb874126fefd28873517ba64",
    "service/test_stickers.py": "3d200f7be800182d9cb10547126a6070b358d5551df3cc3240733f4071f3b5f6",
    "service/test_topic.py": "399deb38ca5265a44799a56f3f902d1b990feeb78a3d795edb288e8ea67bcb98",
    "service/topic.py": "8d4c625f60358e501c13fc64da59ade3c69b4e788200ca78da2946ac8854e897",
    "service/turns.py": "f9d43ea39c7a4b47d3989c7b094ae6d7f3b82cfb99c5c4885222cb5b536c0e7c",
    "service/verify_group.py": "2261761e24529dabf136046ffc7a656216748fbaacd607426603c7a3c80af97a",
}
RECEIPT = "RELEASE.json"
MANAGED = re.compile(
    r"(?:service|adapter|examples)/[a-zA-Z0-9_-]+\.py"
    r"|examples/(?:[a-zA-Z0-9_-]+\.example\.json|ssh-config\.example|wuyu-desktop-watch\.sh)"
    r"|kernel/wuyu-wxcal_[0-9.]+_all\.deb|\.gitignore|config\.example\.json|deploy\.py"
    r"|(?:README|AI_DEPLOY|HOOK|OPERATIONS|MUSE_PROMPTS|WECHAT_PERSONA)\.md"
)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read_json(path):
    obj = json.loads(path.read_bytes())
    if not isinstance(obj, dict):
        raise ValueError("Invalid object in " + path.name)
    return obj


def safe_file(root, name):
    path = root / name
    if path.parent.is_symlink() or path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("Unsafe path: " + name)
    return path


def manifest(root):
    data = read_json(safe_file(root, RECEIPT))
    version, files = data.get("version"), data.get("files")
    if (not isinstance(version, str) or not re.fullmatch(r"\d{4}\.\d\d\.\d\d(?:\.\d+)?", version)
            or data.get("tag") != "kernel-" + version
            or not re.fullmatch("[0-9a-f]{40}", str(data.get("commit", "")))
            or not isinstance(files, dict)
            or not {PERSONA, "deploy.py", "service/poll.py", "service/poll_loop.py", "adapter/listener.py",
                    "examples/install_host.py", "config.example.json"} <= files.keys()
            or any(not MANAGED.fullmatch(k) or not re.fullmatch("[0-9a-f]{64}", str(v))
                   for k, v in files.items())):
        raise ValueError("Invalid or unsupported release manifest")
    return data


def payload():
    info = manifest(SOURCE)
    blobs = {}
    for name, digest in info["files"].items():
        data = safe_file(SOURCE, name).read_bytes()
        if sha(data) != digest:
            raise ValueError("Damaged release file: " + name)
        if name.endswith(".py"):
            compile(data, name, "exec")
        blobs[name] = data
    blobs[RECEIPT] = (SOURCE / RECEIPT).read_bytes()
    return info, blobs


def atomic_write(path, data, mode):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            os.fchmod(f.fileno(), mode)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def write_files(root, changes):
    for name, data in changes.items():
        atomic_write(root / name, data, 0o700 if name.endswith(".sh") else 0o600)
    for name, data in changes.items():
        if (root / name).read_bytes() != data:
            raise OSError("Installed content mismatch: " + name)


def check_idle(root, stack, apply):
    state = root / "service/state"
    if state.is_symlink() or (root / "service").is_symlink():
        raise ValueError("Check symlinked state manually")
    if apply:
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
    locks = [state / "loop.lock", state / "recovery.lock",
             Path(os.environ.get("WUYU_UI_LOCK", "/tmp/wuyu-ui.lock")),
             state / "poll.lock", state / "persona.lock"]
    for path in locks:
        if not apply and not path.exists():
            continue
        fd = os.open(path, os.O_NOFOLLOW | os.O_NONBLOCK | os.O_WRONLY | (os.O_CREAT if apply else 0), 0o600)
        stack.callback(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    engine = safe_file(state, "engine_state.json")
    if engine.exists():
        busy = any(not isinstance(s, dict) or any(s.get(k) for k in
                     ("pending", "waiting", "sending", "recovery", "file_jobs")) for s in read_json(engine).values())
    else:
        pending = safe_file(state, "pending.json")
        busy = pending.exists() and bool(read_json(pending))
    if busy:
        raise ValueError("Active work in state. Drain the queue, pause the Hook and retry.")


def fresh_config(args):
    if not (args.group and args.group.strip() and args.account and args.account.strip()
            and args.members and args.members >= 2):
        raise ValueError("Fresh install requires --account NAME --group TEST_GROUP --members N (>=2)")
    cfg = read_json(SOURCE / "config.example.json")
    group = args.group.strip()
    cfg.update(account=args.account.strip(), groups={group: "group"}, roles={}, owner="",
               verify_group=group, verify_members=args.members, participation_groups=[], quick_ack_groups=[])
    return (json.dumps(cfg, ensure_ascii=False, indent=2) + "\n").encode()


def update(root, changes, report):
    backup = Path(tempfile.mkdtemp(prefix=".wuyu-backup-", dir=root.parent))
    report["backup"] = str(backup)
    added = []
    for name in changes:
        old = root / name
        if old.exists():
            (backup / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(old, backup / name)
        else:
            added.append(name)
    (backup / "ADDED.json").write_text(json.dumps(added), encoding="utf8")
    try:
        write_files(root, changes)
    except BaseException:
        report["rolled_back"] = False
        for name in reversed(changes):
            dest, saved = root / name, backup / name
            if name in added:
                dest.unlink(missing_ok=True)
            elif not dest.exists() or dest.read_bytes() != saved.read_bytes():
                atomic_write(dest, saved.read_bytes(), saved.stat().st_mode & 0o777)
        report["rolled_back"] = True
        raise


def deploy(args, report):
    root = args.target.expanduser().absolute()
    if (root.is_symlink() or root.resolve() != root or root == Path.home() or root == Path("/")
            or not root.parent.is_dir() or root in SOURCE.parents or SOURCE == root
            or SOURCE in root.parents or (root / ".git").exists()):
        raise ValueError("Use a separate installation directory under an existing, real parent")
    info, blobs = payload()
    report.update(version=info["version"], commit=info["commit"], target=str(root),
                  missing_commands=[n for n in ("wuyu-wxcal", "xdotool", "xclip") if not shutil.which(n)])
    with contextlib.ExitStack() as stack:
        parent = os.open(root.parent, os.O_DIRECTORY)
        stack.callback(os.close, parent)
        fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not root.exists() or not any(root.iterdir()):
            report.update(action="install", requires=["account", "group", "members"])
            if args.apply or any(v is not None for v in (args.account, args.group, args.members)):
                blobs["config.json"] = fresh_config(args)
                report["requires"] = []
            if args.apply:
                with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
                    staged = Path(tmp) / root.name
                    write_files(staged, blobs)
                    (staged / "service/state").mkdir(mode=0o700)
                    staged.rename(root)
            return

        if not all(safe_file(root, n).is_file() for n in
                   ("config.json", "service/poll.py", "adapter/listener.py")):
            raise ValueError("Unrecognized installation. Inspect the target before continuing.")
        cfg = read_json(root / "config.json")
        if not all(isinstance(cfg.get(n, {}), dict) for n in ("roles", "groups")):
            raise ValueError("Invalid existing account configuration")
        old = manifest(root) if safe_file(root, RECEIPT).exists() else {}
        previous = old.get("version", "legacy")
        report.update(previous=previous, action="upgrade", config="preserved")
        if old and (tuple(map(int, previous.split("."))) > tuple(map(int, info["version"].split(".")))
                    or (previous == info["version"] and old != info)):
            raise ValueError("Refusing a downgrade or a different build of the installed version")
        changes, custom = {}, []
        for name, data in blobs.items():
            path = safe_file(root, name)
            current = path.read_bytes() if path.exists() else None
            if current == data:
                continue
            baseline = old.get("files", LEGACY).get(name)
            if name == PERSONA and current is not None and sha(current) != baseline:
                report["persona"] = "custom_preserved"
                continue
            if name != RECEIPT and current is not None and sha(current) != baseline:
                custom.append(name)
            changes[name] = data
        report.update(changes=list(changes), custom=custom)
        if not changes:
            report["action"] = "current"
            return
        if custom and not args.replace_custom:
            raise ValueError("Review modified files before using --apply --replace-custom")
        check_idle(root, stack, args.apply)
        if args.apply:
            update(root, changes, report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="inspect only (default)")
    action.add_argument("--apply", action="store_true", help="install after pausing the Hook")
    parser.add_argument("--target", type=Path, default=Path.home() / "wuyu-desktop")
    parser.add_argument("--account", help="fresh install only: display name used in @mentions")
    parser.add_argument("--group", help="fresh install only: authorized test group")
    parser.add_argument("--members", type=int, help="fresh install only: group size")
    parser.add_argument("--replace-custom", action="store_true", help="replace reviewed program edits")
    args = parser.parse_args()
    os.umask(0o077)
    result = dict(ok=False, mode="apply" if args.apply else "check")
    try:
        if sys.version_info < (3, 10):
            raise ValueError("Python 3.10+ required on Linux")
        deploy(args, result)
        result["ok"] = True
    except BlockingIOError:
        result["error"] = "Busy. Wait for the active Hook, UI operation or installer to finish."
    except (OSError, ValueError, SyntaxError) as exc:
        result["error"] = str(exc)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
