"""Exercise the VM installer against synthetic releases in a private HOME, without WeChat."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

INSTALLER = Path(__file__).resolve().parents[1] / "deploy.py"
FRESH = ("--account", "TestBot", "--group", "Sandbox", "--members", "3")
PERSONA = "WECHAT_PERSONA.md"
POLL = "service/poll.py"


def put(root, name, data):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@unittest.skipUnless(sys.platform.startswith("linux"), "VM installer uses Linux file locks")
class DeployTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.target = self.home / "wuyu-desktop"
        self.release = self.home / "release"
        self.ui = self.home / "isolated.lock"
        self.files = {
            "deploy.py": INSTALLER.read_bytes(),
            "config.example.json": b'{"owner":"example","roles":{"sample":"owner"},"groups":{"other":"group"}}',
            PERSONA: b"default profile\n",
            POLL: b"version = 1\n",
            "service/poll_loop.py": b"# no polling\n",
            "adapter/listener.py": b"# no sending\n",
            "examples/install_host.py": b"# host fixture\n",
        }
        self.package()

    def package(self, version="2026.12.27.1"):
        for name, data in self.files.items():
            put(self.release, name, data)
        receipt = dict(version=version, tag="kernel-" + version, commit="a" * 40,
                       files={n: hashlib.sha256(d).hexdigest() for n, d in self.files.items()})
        put(self.release, "RELEASE.json", json.dumps(receipt).encode())

    def run_tool(self, *args, ok=True, inject=None):
        cmd = [sys.executable, "-B"] + (["-c", inject] if inject else ["deploy.py"])
        env = dict(os.environ, HOME=str(self.home), WUYU_UI_LOCK=str(self.ui))
        result = subprocess.run(cmd + list(args), cwd=self.release, env=env, timeout=15,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertIs(report["ok"], ok)
        return report

    def test_clean_install_and_repeat(self):
        self.assertEqual(self.run_tool()["action"], "install")
        self.run_tool("--apply", ok=False)
        self.run_tool("--apply", *FRESH[:-1], "1", ok=False)
        self.assertFalse(self.target.exists())
        self.assertEqual(self.run_tool("--apply", *FRESH)["action"], "install")
        cfg = json.loads((self.target / "config.json").read_bytes())
        self.assertEqual((cfg["account"], cfg["verify_group"], cfg["verify_members"]),
                         ("TestBot", "Sandbox", 3))
        self.assertEqual(cfg["groups"], {"Sandbox": "group"})
        self.assertEqual((cfg["roles"], cfg["owner"]), ({}, ""))
        self.assertTrue((self.target / "service/state").is_dir())
        stamps = {p: p.stat().st_mtime_ns for p in self.target.rglob("*")}
        self.assertEqual(self.run_tool("--apply")["action"], "current")
        self.assertEqual(stamps, {p: p.stat().st_mtime_ns for p in self.target.rglob("*")})
        self.assertFalse(list(self.home.glob(".wuyu-backup-*")))

    def test_legacy_upgrade_preserves_user_files(self):
        user_files = {PERSONA: b"local profile", "config.json": b'{"groups":{"existing":"group"}}',
                      "service/state/engine_state.json": b'{"chat":{"pending":null}}',
                      "service/state/memory/notes.md": b"private notes", "service/local.py": b"# extra"}
        for name, data in user_files.items():
            put(self.target, name, data)
        put(self.target, POLL, b"# old")
        put(self.target, "adapter/listener.py", b"# previous")
        plan = self.run_tool("--check", ok=False)
        self.assertEqual(set(plan["custom"]), {POLL, "adapter/listener.py"})
        self.assertEqual((plan["previous"], plan["persona"]), ("legacy", "custom_preserved"))
        self.assertFalse(self.ui.exists())
        self.assertFalse((self.target / "RELEASE.json").exists())
        result = self.run_tool("--apply", "--replace-custom")
        self.assertEqual((Path(result["backup"]) / POLL).read_bytes(), b"# old")
        self.assertEqual((self.target / POLL).read_bytes(), self.files[POLL])
        self.assertEqual(self.run_tool("--apply")["action"], "current")
        for name, data in user_files.items():
            self.assertEqual((self.target / name).read_bytes(), data)

    def test_review_custom_program_and_reject_downgrade(self):
        self.run_tool("--apply", *FRESH)
        edited = put(self.target, POLL, b"# custom")
        self.assertIn(POLL, self.run_tool("--apply", ok=False)["custom"])
        self.assertEqual(edited.read_bytes(), b"# custom")
        result = self.run_tool("--apply", "--replace-custom")
        self.assertEqual((Path(result["backup"]) / POLL).read_bytes(), b"# custom")
        self.assertEqual(edited.read_bytes(), self.files[POLL])
        self.files[POLL] = b"version = 2\n"
        for version in ("2026.12.27.1", "2026.12.26"):
            self.package(version)
            self.run_tool("--apply", "--replace-custom", ok=False)
            self.assertEqual(edited.read_bytes(), b"version = 1\n")

    def test_write_failure_rolls_back_changed_and_added_files(self):
        self.run_tool("--apply", *FRESH)
        previous = {p: p.read_bytes() for p in self.target.rglob("*") if p.is_file()}
        self.files.update({POLL: b"version = 2\n", "service/new.py": b"# new"})
        self.package("2026.12.27.2")
        result = self.run_tool("--apply", ok=False, inject="""
import deploy
write = deploy.write_files
def fail_after_write(root, changes):
    write(root, changes)
    raise OSError("simulated verification failure")
deploy.write_files = fail_after_write
raise SystemExit(deploy.main())
""")
        self.assertTrue(result["rolled_back"])
        self.assertFalse((self.target / "service/new.py").exists())
        for path, data in previous.items():
            self.assertEqual(path.read_bytes(), data)

    def test_reject_tampered_release_unsafe_paths_and_links(self):
        put(self.release, POLL, b"# damaged")
        self.run_tool("--apply", *FRESH, ok=False)
        self.assertFalse(self.target.exists())
        self.package()
        source = self.release / POLL
        source.unlink()
        external = put(self.home, "external", self.files[POLL])
        source.symlink_to(external)
        self.run_tool("--apply", *FRESH, ok=False)
        source.unlink()
        self.package()
        receipt = self.release / "RELEASE.json"
        data = json.loads(receipt.read_bytes())
        data["files"]["../external"] = data["files"][POLL]
        receipt.write_text(json.dumps(data))
        self.run_tool("--apply", *FRESH, ok=False)
        self.assertFalse(self.target.exists())
        self.package()
        self.run_tool("--apply", *FRESH)
        installed = self.target / POLL
        installed.unlink()
        installed.symlink_to(external)
        self.run_tool("--apply", "--replace-custom", ok=False)
        self.assertEqual(external.read_bytes(), self.files[POLL])

    def test_busy_work_and_ui_lock(self):
        import fcntl
        self.run_tool("--apply", *FRESH)
        self.files[POLL] = b"version = 2\n"
        self.package("2026.12.27.2")
        with self.ui.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertIn("Busy", self.run_tool("--apply", ok=False)["error"])
        for key in ("pending", "waiting", "sending", "recovery"):
            engine = put(self.target, "service/state/engine_state.json",
                         json.dumps({"chat": {key: {"fp": "fake"}}}).encode())
            self.assertIn("Active work", self.run_tool("--apply", ok=False)["error"])
            self.assertEqual((self.target / POLL).read_bytes(), b"version = 1\n")
        engine.write_text("{}")
        self.assertEqual(self.run_tool("--apply")["action"], "upgrade")
        self.assertEqual((self.target / POLL).read_bytes(), self.files[POLL])

    def test_unknown_directory_never_overwritten(self):
        other = put(self.target, "personal.txt", b"not an installation")
        self.run_tool("--apply", "--replace-custom", *FRESH, ok=False)
        self.assertEqual(list(self.target.iterdir()), [other])
        self.assertEqual(other.read_bytes(), b"not an installation")


if __name__ == "__main__":
    unittest.main()
