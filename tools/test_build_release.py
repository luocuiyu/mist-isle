"""Exercise the release format with a synthetic Git archive. No live VM or GitHub."""
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

if __package__:
    from . import build_release as release
else:
    import build_release as release


def snapshot(extra=None, skip=None):
    buf = io.BytesIO()
    readme = "\n".join(f'<a name="muse-{t}"></a>' for t in
                       ["prompts", "connect", "voice", "memory", "fallback"])
    readme += "\n[指南](wuyu-desktop/HOOK.md#section)\n## 工作方式\nnot included"
    files = {"README.md": readme.encode()}
    if skip != "AGENTS.md":
        files["AGENTS.md"] = b"AI deployment instructions"
    for path in release.REQUIRED | {"service/turns.py", "examples/ssh-config.example"}:
        if path != skip:
            files[release.PREFIX + path] = path.encode()
    if extra:
        files[release.PREFIX + extra] = b"private"
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
    return buf.getvalue()


class BuildTests(unittest.TestCase):
    def test_rebuild_and_verify(self):
        commit, version = "a" * 40, "2026.12.27.2"
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            for run in range(2):
                with patch.object(release, "git", side_effect=[commit.encode(), snapshot()]) as git:
                    release.build(version, "main", dest)
                    self.assertIn(commit, git.call_args.args)
                    self.assertIn("AGENTS.md", git.call_args.args)
                assets = {p.name: p.read_bytes() for p in dest.iterdir()}
                if run == 0:
                    first = assets
                self.assertEqual(assets, first)
            checks = assets.pop("SHA256SUMS").decode().splitlines()
            self.assertEqual(set(checks), {f"{hashlib.sha256(data).hexdigest()}  {name}"
                                          for name, data in assets.items()})
            info = json.loads(assets["release.json"])
            archive = assets[info["archive"]]
            self.assertEqual(info["archive"], f"wuyu-kernel-{version}.zip")
            self.assertEqual(info["sha256"], hashlib.sha256(archive).hexdigest())
            with zipfile.ZipFile(io.BytesIO(archive)) as z:
                root = release.PREFIX
                meta = json.loads(z.read(root + "RELEASE.json"))
                self.assertEqual(meta["commit"], commit)
                self.assertEqual(meta["tag"], "kernel-" + version)
                self.assertEqual(meta["version"], version)
                self.assertEqual(set(z.namelist()), {root + "RELEASE.json"} |
                                 {root + f for f in meta["files"]})
                for f, digest in meta["files"].items():
                    self.assertEqual(hashlib.sha256(z.read(root + f)).hexdigest(), digest)
                self.assertEqual(z.read(root + release.DEB), assets[Path(release.DEB).name])
                guide = z.read(root + "MUSE_PROMPTS.md").decode()
                self.assertIn("](HOOK.md#section)", guide)
                self.assertNotIn("not included", guide)
                self.assertIn("deploy.py", meta["files"])
                self.assertEqual(z.read(root + "AI_DEPLOY.md"), b"AI deployment instructions")
                self.assertIn("examples/install_host.py", meta["files"])

    def test_refuses_runtime_data_and_missing_installer(self):
        for path in ("config.json", "service/state/chat_memory/data.json", "secrets.key",
                     "service/secrets.py", "examples/credentials.py", "adapter/private_key.py",
                     ".env", "adapter/__pycache__/file.pyc", "backups/file.py", "../file"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                release.release_files(snapshot(extra=path))
        with self.assertRaisesRegex(ValueError, "deploy.py"):
            release.release_files(snapshot(skip="deploy.py"))
        with self.assertRaisesRegex(ValueError, "AI_DEPLOY.md"):
            release.release_files(snapshot(skip="AGENTS.md"))


if __name__ == "__main__":
    unittest.main()
