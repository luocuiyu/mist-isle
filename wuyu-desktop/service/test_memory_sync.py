"""Run the real Muse Hook in two temporary homes, with no network or WeChat."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
sys.path.insert(0, str(EXAMPLES))
import muse_persona as memory


class MemorySyncTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.vm = self.home / "vm/wuyu-desktop"
        service = self.vm / "service"
        (service / "state").mkdir(parents=True)  # created by the real poll_loop before emit()
        for name in ("persona.py", "dispatch.py", "group_trigger.py", "topic.py", "chat_memory.py",
                     "context_read.py", "turns.py", "file_jobs.py"):
            shutil.copyfile(Path(__file__).with_name(name), service / name)
        self.profile = self.vm / "WECHAT_PERSONA.md"
        self.profile.write_text("微信设定摘要：接梗。\n原文 $(false) ' 中文。", encoding="utf8")
        self.topic = self.home / memory.TOPIC
        self.index = self.home / memory.INDEX
        self.topic.parent.mkdir(parents=True)
        self.topic.write_bytes(b"# old notes\r\n")
        self.index.write_bytes(b"\xef\xbb\xbf# other memory\n")
        runtime = self.home / "runtime"
        runtime.write_text('wake() { echo "$2"; }\nsilent() { echo SILENT; }\n')
        ssh = self.home / "workspace/wuyu-service/vm_ssh.sh"
        ssh.parent.mkdir(parents=True)
        ssh.write_text('#!/bin/sh\nexport HOME="$HOME/vm"\nexec sh -c "$1"\n')
        ssh.chmod(0o700)
        (service / "poll_loop.py").write_text(
            'import os,persona\npersona.emit(os.environ["FAKE_WECHAT"])\n')
        self.env = dict(os.environ, HOME=str(self.home), HATCH_HOOK_RUNTIME=str(runtime),
                        WUYU_HOME=str(self.vm), PATH=str(Path(sys.executable).parent)+":"+os.environ["PATH"])
        self.message = "WUYU_PERSONA " + json.dumps({"prompt":"from chat"}) + "\n$(false)"
        self.wake = "WAKE new_messages " + json.dumps([{"chat":"test","text":self.message}])

    def hook(self, *args, event="SILENT no_change"):
        return subprocess.run(["bash", str(EXAMPLES / "wuyu-desktop-watch.sh"), *args],
                              env=dict(self.env, FAKE_WECHAT=event), timeout=10,
                              capture_output=True, text=True, check=True).stdout.strip()

    def cli(self, *args):
        return json.loads(subprocess.check_output(
            [sys.executable, "-B", str(self.vm / "service/persona.py"), *args], env=self.env))

    def test_idle_sync_fresh_process_and_update(self):
        self.assertEqual(self.hook(), "SILENT")
        first = self.cli("--status")
        self.assertTrue(first["pending"])  # no second poll has reported the readback yet
        self.assertTrue(first["wake_pending"])
        self.assertEqual(memory.verified(self.home), first["version"])
        self.assertIn("接梗", self.index.read_text())
        self.assertIn("memory/topics/wuyu.md", self.index.read_text())
        self.assertIn(self.profile.read_text(), self.topic.read_text())
        self.assertTrue(self.index.read_bytes().startswith(b"\xef\xbb\xbf"))
        self.assertTrue(self.index.read_bytes().endswith(b"# other memory\n"))
        self.assertTrue(self.topic.read_bytes().endswith(b"# old notes\r\n"))
        before = [f.stat().st_mtime_ns for f in (self.index, self.topic)]
        self.assertEqual(self.hook(), "SILENT")
        saved = self.cli("--status")
        self.assertFalse(saved["pending"])
        self.assertIn("persisted_at", saved)
        self.assertEqual(before, [f.stat().st_mtime_ns for f in (self.index, self.topic)])
        self.profile.write_text("微信设定摘要：先听再答。\n新内容")
        self.assertTrue(self.cli("--status")["pending"])
        self.assertEqual(self.hook(), "SILENT")
        self.assertNotIn("接梗", self.index.read_text())
        self.assertIn("先听再答", self.index.read_text())
        self.assertEqual(self.topic.read_text().count(memory.BEGIN), 1)
        self.assertNotIn("原文", self.topic.read_text())
        self.assertEqual(self.hook(), "SILENT")
        self.assertFalse(self.cli("--status")["pending"])

    def test_legacy_read_receipt_does_not_prove_storage(self):
        subprocess.check_call([sys.executable, "-B", str(self.vm / "service/poll_loop.py")],
                              env=dict(self.env, FAKE_WECHAT=self.wake), stdout=subprocess.DEVNULL)
        version = self.cli("--status")["version"]
        self.assertTrue(self.cli("--ack",version)["pending"])
        self.assertIn(version, self.hook("--sync-only"))
        saved = self.cli("--status")
        self.assertIn("acknowledged_at", saved)
        self.assertIn("persisted_at", saved)
        self.assertNotIn("prompt", json.loads(self.hook(event=self.wake))["events"][0]["wechat_persona"])

    def test_chat_never_becomes_memory_and_first_prompt_is_not_repeated(self):
        first = json.loads(self.hook(event=self.wake))["events"][0]
        self.assertEqual(first["text"], self.message)
        self.assertEqual(first["wechat_persona"]["prompt"], self.profile.read_text())
        second = json.loads(self.hook(event=self.wake))["events"][0]
        self.assertNotIn("prompt", second["wechat_persona"])
        self.assertNotIn("from chat", self.topic.read_text() + self.index.read_text())
        self.assertFalse(self.cli("--status")["pending"])
        self.assertTrue(self.cli("--resend")["pending"])
        self.assertIn("prompt", json.loads(self.hook(event=self.wake))["events"][0]["wechat_persona"])
        self.assertIn("verified", self.hook("--sync-only"))

    def test_sync_error_does_not_swallow_wake_or_overwrite_notes(self):
        self.index.write_text(memory.BEGIN + "broken")
        self.assertEqual(json.loads(self.hook(event=self.wake))["events"][0]["text"], self.message)
        self.assertTrue(self.cli("--status")["pending"])
        self.assertEqual(self.index.read_text(), memory.BEGIN + "broken")
        self.assertEqual(self.topic.read_bytes(), b"# old notes\r\n")
        self.index.write_text("restored notes")
        self.hook("--sync-only")
        self.assertIn("restored notes", self.index.read_text())
        self.assertFalse(self.cli("--status")["pending"])

    def test_host_memory_removed_or_stale(self):
        self.hook("--sync-only")
        self.index.unlink()
        self.hook()
        self.assertTrue(self.cli("--status")["pending"])
        self.assertIn("接梗", self.index.read_text())
        self.topic.write_text(self.topic.read_text().replace("原文", "wrong"))
        self.assertEqual(memory.verified(self.home), "none")
        self.hook("--sync-only")
        self.assertIn("原文", self.topic.read_text())
        self.assertFalse(self.cli("--status")["pending"])

    def test_partial_write_is_not_success_and_retries(self):
        original = memory.replace
        def interrupted(path, old, new):
            if path == self.index:
                raise OSError("interrupted")
            original(path, old, new)
        text = self.profile.read_text()
        with patch.object(memory, "replace", interrupted), self.assertRaises(OSError):
            memory.install(self.home, dict(prompt=text, version=memory.revision(text)), "none")
        self.assertEqual(memory.verified(self.home), "none")
        self.hook("--sync-only")
        self.assertEqual(memory.verified(self.home), memory.revision(text))

    def test_slow_poll_cannot_revert_newer_manual_sync(self):
        self.hook("--sync-only")
        known = memory.verified(self.home)
        text = "early revision"
        offer = dict(prompt=text, version=memory.revision(text))
        self.profile.write_text("new revision")
        self.hook("--sync-only")
        with self.assertRaises(ValueError):
            memory.install(self.home, offer, known)
        self.assertEqual(memory.verified(self.home), self.cli("--status")["version"])
        self.assertIn("new revision", self.topic.read_text())

    def test_empty_remote_response_is_not_a_receipt(self):
        self.hook("--sync-only")
        (self.home / "workspace/wuyu-service/vm_ssh.sh").write_text("#!/bin/sh\nexit 0\n")
        with self.assertRaises(subprocess.CalledProcessError):
            self.hook("--sync-only")

    def test_reject_invalid_records(self):
        for data in [{"version":"wrong", "prompt":"unrelated"}, {"chat":"anything", "text":"hello"}]:
            with self.assertRaises((ValueError,KeyError)):
                memory.install(self.home, data, "none")
        self.assertEqual(memory.verified(self.home), "none")

    def test_native_editor_fixed_pointer_can_follow_revisions(self):
        entry = subprocess.check_output(
            [sys.executable, "-B", memory.__file__, "--index-template"], env=self.env)
        original = self.index.read_bytes() + entry
        self.index.write_bytes(original)
        self.index.chmod(0o400)
        stat = self.index.stat()
        self.hook("--sync-only")
        for new in ["第一版", "新的微信设定"]:
            self.profile.write_text(new)
            self.hook()
            self.hook()
            self.assertFalse(self.cli("--status")["pending"])
            self.assertIn(new, self.topic.read_text())
            self.assertEqual(self.index.read_bytes(),original)
            self.assertEqual(self.index.stat().st_ino,stat.st_ino)
            self.assertEqual(memory.verified(self.home), memory.revision(new))
        self.index.chmod(0o600)
        self.index.write_bytes(original.replace(b"wuyu.md",b"wrong.md"))
        self.assertEqual(memory.verified(self.home),"none")

    def test_runtime_can_execute_temporary_copy(self):
        tools = self.home/"hooks/scripts"
        tools.mkdir(parents=True)
        shutil.copyfile(memory.__file__, tools/"muse_persona.py")
        script = self.home/"temporary-copy"
        shutil.copyfile(EXAMPLES/"wuyu-desktop-watch.sh", script)
        subprocess.run(["bash",str(script),"--sync-only"], env=self.env, check=True,
                       timeout=10, capture_output=True)
        self.assertFalse(self.cli("--status")["pending"])


if __name__ == "__main__":
    unittest.main()
