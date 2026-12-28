#!/usr/bin/env python3
"""Install the Linux Muse helpers. Pause the platform Hook before --apply."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

SOURCE = Path(__file__).resolve().parent
HOOK = "wuyu-desktop-watch.sh"
# Last untracked release (b5c3305). Later installs record their own file hashes.
LEGACY = {
    "voice.py": None,
    "muse_persona.py": "e590f5c6f13fea66a530c92a29f120a0501206a5d4e31110ac8d3e209c67f4cc",
    "reply.py": "cc43bbdd5de7540fe9832910adcb9680b2da9b16574a73cd59910d061a449910",
    "sticker.py": "122dd837a6f1fad97341ff2ac413bd229cd63fa01253cd622fd72c0af319baa3",
    HOOK: "8ed66f766ad15ba24ce778d6098f652314e6165b1c36b92d9aaa90018be369e0",
}
RECEIPT = ".wuyu-host.json"
# Earlier direct copies did not record hashes. Accept only verified upstream builds.
PREVIOUS = {
    HOOK: "e2b8e7a2f398c65a0a83e1cf8053a2ba42ae080fc9570d53902abeeeccf2b38f",
    "reply.py": "8703fc746f38e9b9f59fe7497b0b59b846cc6e285f439bbe1cd3a204dbfc2742",
}
RELEASE_3 = {
    "voice.py": "dc194ed4eac01517ef522bc105a2b3ec720201a499281fb672cfa1de232bfcb4",
    "reply.py": "2f8ff0276e0a35a2b0ba6940451de60802d22f95681778faa64937dc9c4decc2",
}
KNOWN_UPGRADES = {
    "voice.py": {"606e54705128bd51edcaffd4a3e17d4487dfaeec55f8fc8558a417e902134a2e",
                 "11ac5b2403ea0d1c7dfda9264d263bca23b30d766835e589cc72ec81054342b7"},
    "reply.py": {"e0f29f95f2d7bc11d0ddf17a1174ed60b7131162ae420b973d8a2a9dfb2da319",
                 "6578746ce2a2c04f8e6d64e60089e204d0524d75980da5f71f162f7918c6456c",
                 "dc35611c73b72dc95b87f15955fe78b8b2d505970fe502f959b1085d4739d468",
                 "0aee8edcfe85dc67a95ff3b1430b37fca1e52b37a3be3a792878437d16d118b0",
                 "7cf24fb5d430573a539171dcde539121dfbcbb26cd6dfa21225a2c51f5f74a2b",
                 "c3feb0fe6629a04538472ba78a6085ce08a6933f0f7d1b9e12230e88385a8e9f"},
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def atomic_write(path, data, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            os.fchmod(stream.fileno(), mode)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def setup(home, args, report):
    folder = home / "hooks/scripts"
    wrapper = home / "workspace/wuyu-service/vm_ssh.sh"
    if wrapper.exists() and not (wrapper.is_file() and os.access(wrapper, os.X_OK)):
        raise ValueError(f"SSH wrapper is not executable: {wrapper}")
    report["transport"] = str(wrapper) if wrapper.exists() else "ssh wuyu-vm"
    required = ["bash", "timeout", "python3"] + ([] if wrapper.exists() else ["ssh"])
    missing = [cmd for cmd in required if not shutil.which(cmd)]
    if missing:
        raise ValueError("Missing dependencies: " + ", ".join(missing))
    subprocess.run(["python3", "-B", "-c", "import sys; sys.exit(sys.version_info < (3, 10))"],
                   check=True)
    for path in (folder.parent, folder):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ValueError(f"Unsafe destination: {path}")
    for name in (*LEGACY, RECEIPT):
        path = folder / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"Unsafe destination: {path}")
    receipt = folder / RECEIPT
    previous = json.loads(receipt.read_bytes()) if receipt.exists() else {}
    if not isinstance(previous, dict):
        raise ValueError("Invalid install receipt")
    files, hashes, changes, custom = {}, {}, [], {}
    for name, legacy in LEGACY.items():
        src, dest = SOURCE / name, folder / name
        if src.is_symlink() or not src.is_file():
            raise ValueError(f"Missing or unsafe source: {src}")
        files[name] = data = src.read_bytes().replace(b"\r\n", b"\n")
        if name == HOOK:
            subprocess.run(["bash", "-n"], input=data, check=True)
        else:
            compile(data, name, "exec")
        hashes[name] = digest(data)
        old = dest.read_bytes() if dest.exists() else None
        if old != data or dest.stat().st_mode & 0o777 != 0o700:
            changes.append(name)
        if old is not None and digest(old) not in (
                legacy, PREVIOUS.get(name), RELEASE_3.get(name), previous.get(name), hashes[name],
                *KNOWN_UPGRADES.get(name, ())):
            custom[name] = {"installed": digest(old), "release": hashes[name]}
    report.update(changes=changes, custom=custom)
    if custom and not args.replace_custom:
        raise ValueError("Review listed files with diff. To replace confirmed edits use --apply --replace-custom.")
    if not args.apply:
        return

    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup = None
    if changes and any((folder / name).exists() for name in LEGACY):
        backup = Path(tempfile.mkdtemp(prefix=".wuyu-host-backup-", dir=home))
        report["backup"] = str(backup)
        for name in (*LEGACY, RECEIPT):
            if (folder / name).exists():
                shutil.copy2(folder / name, backup / name)
    written = []
    try:
        for name in changes:
            atomic_write(folder / name, files[name], 0o700)
            written.append(name)
        check = subprocess.run(["timeout", "-k", "2", "30", "bash", str(folder / HOOK), "--sync-only"],
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=35)
        match = re.fullmatch(rb"Muse memory verified: ([0-9a-f]{16})\n?", check.stdout)
        if check.returncode or not match:
            raise ValueError(f"--sync-only failed (exit {check.returncode}). Check SSH, VM persona and Muse memory permissions.")
        report["persona_version"] = match[1].decode("ascii")
        if previous != hashes:
            atomic_write(receipt, json.dumps(hashes, sort_keys=True).encode(), 0o600)
    except BaseException:
        for name in reversed(written):
            if backup and (backup / name).exists():
                saved = backup / name
                atomic_write(folder / name, saved.read_bytes(), saved.stat().st_mode & 0o777)
            else:
                (folder / name).unlink()
        report["scripts_rolled_back"] = bool(written)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="offline preflight (default)")
    action.add_argument("--apply", action="store_true", help="install scripts and verify memory with the VM")
    parser.add_argument("--replace-custom", action="store_true", help="replace reviewed local changes")
    parser.add_argument("--json", action="store_true", help="JSON output (default)")
    args = parser.parse_args()
    os.umask(0o077)
    report = dict(ok=False, mode="apply" if args.apply else "check", platform_hook="unmanaged",
                  next_step="After successful --apply, use HOOK.md to update the worker prompt and enable one serial wuyu-desktop-watch Hook (5s interval, 60s timeout).")
    try:
        if not sys.platform.startswith("linux") or sys.version_info < (3, 10):
            raise ValueError("Run on Linux Muse host with Python 3.10+")
        import fcntl
        fd = os.open(Path.home(), os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            setup(Path.home(), args, report)
        finally:
            os.close(fd)
        report["ok"] = True
    except (OSError, ValueError, SyntaxError, subprocess.SubprocessError) as exc:
        report["error"] = str(exc)
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
