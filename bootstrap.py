#!/usr/bin/env python3
"""Fetch and verify the latest Mist Isle release in an empty directory. Never install it."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import urllib.request
import zipfile

RELEASES = "https://github.com/luocuiyu/mist-isle/releases"
ROOT = "wuyu-desktop"
MAX_ZIP = 16 * 1024 * 1024
MAX_CONTENT = 64 * 1024 * 1024


class InvalidRelease(ValueError):
    """Safe diagnostic without any URL parameters, downloaded text or local secrets."""


def read_asset(offline, name, url, limit):
    if offline is not None:
        stream = (offline / name).open("rb")
    else:
        request = urllib.request.Request(url, headers={"User-Agent": "mist-isle-bootstrap"})
        stream = urllib.request.urlopen(request, timeout=45)
    with stream:
        if offline is None and not stream.geturl().startswith("https://"):
            raise InvalidRelease("Insecure release redirect")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise InvalidRelease("Release asset exceeds the size limit")
    return data


def metadata(raw):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise InvalidRelease("Duplicate manifest key")
        return obj

    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(obj, dict):
        raise InvalidRelease("Expected a JSON manifest")
    return obj


def fetch(offline):
    info = metadata(read_asset(offline, "release.json",
                               f"{RELEASES}/latest/download/release.json", 65536))
    version = info.get("version")
    if not (all(isinstance(info.get(k), str) for k in
                ("version", "tag", "commit", "archive", "sha256"))
            and re.fullmatch(r"[0-9]{4}\.[0-9]{2}\.[0-9]{2}(?:\.[0-9]+)?", version)
            and info["tag"] == f"kernel-{version}"
            and info["archive"] == f"wuyu-kernel-{version}.zip"
            and re.fullmatch("[0-9a-f]{40}", info["commit"])
            and re.fullmatch("[0-9a-f]{64}", info["sha256"])):
        raise InvalidRelease("Invalid release metadata")
    # Pin the second request even if a newer release is published while downloading.
    url = f"{RELEASES}/download/{info['tag']}/{info['archive']}"
    data = read_asset(offline, info["archive"], url, MAX_ZIP)
    if hashlib.sha256(data).hexdigest() != info["sha256"]:
        raise InvalidRelease("Archive SHA256 mismatch")
    return info, data


def safe_member(item):
    parts = item.orig_filename.split("/")
    if (parts[0] != ROOT or len(parts) < 2 or item.filename != item.orig_filename
            or stat.S_IFMT(item.external_attr >> 16) not in (0, stat.S_IFREG)
            or item.flag_bits & 1
            or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
        raise InvalidRelease("Invalid ZIP entry")
    for part in parts[1:]:
        if (not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", part) or part.endswith(".")
                or re.match(r"(?i)^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\.|$)", part)):
            raise InvalidRelease("Unsafe ZIP path")
    return "/".join(parts[1:])


def unpack(info, data, stage):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > 1024 or sum(x.file_size for x in entries) > MAX_CONTENT:
            raise InvalidRelease("Oversized ZIP contents")
        files = {safe_member(item): item for item in entries}
        if len({p.lower() for p in files}) != len(entries):
            raise InvalidRelease("Duplicate ZIP path")
        if not {"RELEASE.json", "deploy.py", "examples/install_host.py"} <= files.keys():
            raise InvalidRelease("Missing installer or release manifest")
        raw = archive.read(files.pop("RELEASE.json"))
        manifest = metadata(raw)
        expected = manifest.get("files")
        if (any(manifest.get(k) != info[k] for k in ("version", "tag", "commit"))
                or not isinstance(expected, dict) or expected.keys() != files.keys()):
            raise InvalidRelease("Inconsistent release metadata or file list")
        stage.mkdir(mode=0o700)
        (stage / "RELEASE.json").write_bytes(raw)
        for name, entry in files.items():
            content = archive.read(entry)
            if hashlib.sha256(content).hexdigest() != expected[name]:
                raise InvalidRelease("File SHA256 mismatch")
            path = stage / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as f:
                f.write(content)
            if name.endswith(".sh") and os.name == "posix":
                path.chmod(0o700)


def bootstrap(dest, offline=None):
    if dest.is_symlink() or (dest.exists() and (not dest.is_dir() or any(dest.iterdir()))):
        raise InvalidRelease("--dest must be a new or empty directory")
    info, data = fetch(offline)
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest) as tmp:
        stage = Path(tmp) / ROOT
        unpack(info, data, stage)
        return stage.rename(dest / ROOT).resolve()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, required=True, help="New or empty staging directory")
    parser.add_argument("--offline", type=Path, help="Directory containing release.json and its ZIP")
    args = parser.parse_args()
    try:
        print(bootstrap(args.dest, args.offline))
    except InvalidRelease as exc:
        parser.error(str(exc))
    except Exception as exc:
        # Signed GitHub redirects and local paths can contain sensitive information.
        parser.error(f"Could not fetch or unpack release ({type(exc).__name__})")


if __name__ == "__main__":
    main()
