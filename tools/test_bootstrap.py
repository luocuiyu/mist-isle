"""Exercise the standalone installer download without contacting GitHub or a VM."""
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import bootstrap as b


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "stage"
        self.out.mkdir()
        self.release = self.root / "release.json"
        self.archive = self.root / "wuyu-kernel-2026.12.27.2.zip"
        self.files = {"deploy.py": b"raise SystemExit(13)",
                      "examples/install_host.py": b"raise SystemExit(14)",
                      "examples/wuyu-desktop-watch.sh": b"exit 15"}

    def build(self, *, extra=None, inner=None, outer=None, link=False):
        identity = dict(version="2026.12.27.2", tag="kernel-2026.12.27.2", commit="a" * 40)
        files = dict(self.files)
        if extra is not None:
            files[extra] = b"extra"
        hashes = {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}
        manifest = dict(identity, files=hashes)
        manifest.update(inner or {})
        with zipfile.ZipFile(self.archive, "w") as z:
            for name, content in files.items():
                member = zipfile.ZipInfo("wuyu-desktop/" + name)
                if link and name == "deploy.py":
                    member.create_system = 3
                    member.external_attr = 0o120777 << 16
                z.writestr(member, content)
            z.writestr("wuyu-desktop/RELEASE.json", json.dumps(manifest))
        info = dict(identity, archive=self.archive.name,
                    sha256=hashlib.sha256(self.archive.read_bytes()).hexdigest())
        info.update(outer or {})
        self.release.write_text(json.dumps(info), encoding="utf8")

    def cli(self):
        return subprocess.run([sys.executable, "-B", str(ROOT / "bootstrap.py"),
                               "--offline", str(self.root), "--dest", str(self.out)],
                              capture_output=True, text=True, timeout=15)

    def test_offline_extract_only_and_never_overwrite(self):
        self.build()
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        installed = self.out.resolve() / "wuyu-desktop"
        self.assertEqual(Path(result.stdout.strip()), installed)
        for name, content in self.files.items():
            self.assertEqual((installed / name).read_bytes(), content)
        (installed / "deploy.py").write_bytes(b"local")
        self.assertNotEqual(self.cli().returncode, 0)
        self.assertEqual((installed / "deploy.py").read_bytes(), b"local")

    def test_github_pins_second_request(self):
        self.build()
        urls = []

        def request(req, timeout):
            urls.append(req.full_url)
            self.assertGreater(timeout, 0)
            stream = io.BytesIO((self.release if len(urls) == 1 else self.archive).read_bytes())
            stream.geturl = lambda: "https://release-assets.githubusercontent.com/fixture"
            return stream

        with patch.object(b.urllib.request, "urlopen", side_effect=request):
            b.bootstrap(self.out)
        self.assertEqual(urls, [b.RELEASES + "/latest/download/release.json",
                                b.RELEASES + "/download/kernel-2026.12.27.2/" + self.archive.name])

    def test_bad_metadata_or_hashes(self):
        for bad in ({"outer": {"version": 2}}, {"outer": {"archive": "../secret"}},
                    {"outer": {"tag": "latest"}}, {"outer": {"commit": ""}},
                    {"outer": {"sha256": "0" * 64}}, {"inner": {"commit": "b" * 40}},
                    {"inner": {"tag": "kernel-2026.12.27.1"}}, {"inner": {"files": {}}},
                    {"inner": {"files": {name: "a" * 64 for name in self.files}}}):
            with self.subTest(case=bad), self.assertRaises(b.InvalidRelease):
                self.build(**bad)
                b.bootstrap(self.out, self.root)
            self.assertEqual(list(self.out.iterdir()), [])

    def test_reject_unsafe_archive(self):
        for extra in ("../outside.py", "/tmp/x", r"..\outside", "C:/windows", "NUL.txt",
                      "nested//file", "x/./file", "DEPLOY.py", None):
            with self.subTest(extra=extra), self.assertRaises(b.InvalidRelease):
                self.build(extra=extra, link=extra is None)
                b.bootstrap(self.out, self.root)
            self.assertEqual(list(self.out.iterdir()), [])

    def test_cli_redacts_input(self):
        self.release.write_text('{"tag":"secret", "tag":"hidden"}', encoding="utf8")
        result = self.cli()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("secret", result.stderr)
        self.assertNotIn("hidden", result.stderr)
        self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
