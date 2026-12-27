"""Offline Linux-host integration tests. All writes and VM requests stay in a temporary HOME."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
HOOK = "wuyu-desktop-watch.sh"
SCRIPTS = (HOOK, "muse_persona.py", "reply.py", "sticker.py", "voice.py")
PROMPT = "测试专用设定"
VERSION = hashlib.sha256(PROMPT.encode()).hexdigest()[:16]
SSH = """#!/usr/bin/env python3
from pathlib import Path
import json, sys
assert len(sys.argv) == 2
command, known = sys.argv[1].rsplit(' ', 1)
assert command == 'cd "$HOME/wuyu-desktop" && python3 -B service/persona.py --sync'
with (Path.home() / 'calls').open('a') as f:
    print(known, file=f)
version = '%s'
print('WUYU_VERIFIED ' + version if known == version else
      'WUYU_PERSONA ' + json.dumps({'version':version, 'prompt':'%s'}))
""" % (VERSION, PROMPT)


@unittest.skipUnless(sys.platform.startswith("linux"), "Muse host uses bash and Linux file locks")
class InstallHostTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.folder = self.home / "hooks/scripts"
        self.wrapper = self.home / "workspace/wuyu-service/vm_ssh.sh"
        self.wrapper.parent.mkdir(parents=True)
        self.wrapper.write_text(SSH, encoding="utf8")
        self.wrapper.chmod(0o700)
        self.source = self.home / "examples"
        self.source.mkdir()
        for name in (*SCRIPTS, "install_host.py"):
            shutil.copyfile(EXAMPLES / name, self.source / name)

    def run_tool(self, *args, ok=True, **env):
        proc = subprocess.run([sys.executable, "-B", str(self.source / "install_host.py"), *args],
                              env=dict(os.environ, HOME=str(self.home), **env),
                              capture_output=True, text=True, timeout=45)
        self.assertEqual(proc.returncode, 0 if ok else 1, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertIs(report["ok"], ok)
        return report

    def test_preflight_and_idempotent_apply(self):
        info = self.run_tool()
        self.assertCountEqual(info["changes"], SCRIPTS)
        self.assertFalse(self.folder.exists())
        self.assertFalse((self.home / "calls").exists())
        memory = self.home / "MEMORY.md"
        memory.write_text("Existing notes\n")
        first = self.run_tool("--apply")
        self.assertEqual(first["persona_version"], VERSION)
        self.assertEqual(first["platform_hook"], "unmanaged")
        self.assertIn("Existing notes", memory.read_text())
        self.assertIn(PROMPT, (self.home / "memory/topics/wuyu.md").read_text())
        for name in SCRIPTS:
            self.assertEqual((self.folder / name).stat().st_mode & 0o777, 0o700)
        stamps = {p: p.stat().st_mtime_ns for p in [*self.folder.iterdir(), self.wrapper, memory]}
        second = self.run_tool("--apply", "--json")
        self.assertEqual(second["changes"], [])
        self.assertNotIn("backup", second)
        self.assertEqual(stamps, {p: p.stat().st_mtime_ns for p in stamps})
        self.assertEqual((self.home / "calls").read_text().splitlines(), ["none", VERSION, VERSION])

    def test_preserve_custom_until_explicit_replace(self):
        self.folder.mkdir(parents=True)
        extra = self.folder / "personal.py"
        extra.write_text("# user")
        reply = self.folder / "reply.py"
        reply.write_text("# custom")
        blocked = self.run_tool("--apply", ok=False)
        self.assertEqual(list(blocked["custom"]), ["reply.py"])
        self.assertEqual(reply.read_text(), "# custom")
        self.assertFalse((self.home / "calls").exists())
        result = self.run_tool("--apply", "--replace-custom")
        self.assertEqual((Path(result["backup"]) / "reply.py").read_text(), "# custom")
        self.assertEqual(extra.read_text(), "# user")
        self.assertEqual(self.wrapper.read_text(), SSH)

    def test_upgrade_and_rollback(self):
        self.run_tool("--apply")
        before = {p.name: p.read_bytes() for p in self.folder.iterdir()}
        src = self.source / "reply.py"
        with src.open("a") as f:
            f.write("\n# new release\n")
        self.wrapper.write_text("#!/bin/sh\nexit 7\n")
        failed = self.run_tool("--apply", ok=False)
        self.assertTrue(failed["scripts_rolled_back"])
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.folder.iterdir()})
        self.wrapper.write_text(SSH)
        result = self.run_tool("--apply")
        self.assertEqual(result["changes"], ["reply.py"])
        for name in SCRIPTS:
            self.assertEqual((Path(result["backup"]) / name).read_bytes(), before[name])
        self.assertIn("new release", (self.folder / "reply.py").read_text())

    def test_sync_failure_removes_new_scripts(self):
        self.wrapper.write_text("#!/bin/sh\necho 'unknown response'\n")
        result = self.run_tool("--apply", ok=False)
        self.assertTrue(result["scripts_rolled_back"])
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_fail_closed_before_writes(self):
        self.run_tool("--apply", PATH=str(self.home), ok=False)
        self.wrapper.chmod(0o600)
        self.run_tool("--apply", ok=False)
        self.wrapper.chmod(0o700)
        (self.source / "reply.py").write_text("def error(")
        self.run_tool("--apply", ok=False)
        self.assertFalse(self.folder.exists())
        shutil.copyfile(EXAMPLES / "reply.py", self.source / "reply.py")
        self.folder.mkdir(parents=True)
        (self.folder / HOOK).symlink_to(self.wrapper)
        self.run_tool("--apply", "--replace-custom", ok=False)
        self.assertEqual(self.wrapper.read_text(), SSH)
        self.assertFalse((self.home / "calls").exists())


if __name__ == "__main__":
    unittest.main()
