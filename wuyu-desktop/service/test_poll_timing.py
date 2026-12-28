"""Exercise poll timing and the one-process Hook without a desktop or network."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import context_read
import dispatch
import persona
import poll_loop

EVENT = "WAKE new_messages " + json.dumps([
    dict(trigger=dict(fp="a"*32), chat="private", expires_at=10120, context_source="fulltext")
])


class Clock:
    def __init__(self):
        self.now = 100.

    def monotonic(self):
        return self.now

    def sleep(self, duration):
        self.now += duration


class PollTiming(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.clock = Clock()
        self.log = []
        for p in (patch.object(poll_loop, "time", self.clock),
                  patch.object(dispatch, "STATE", self.state),
                  patch.object(persona, "emit", side_effect=lambda outcome: self.clock.sleep(.025)),
                  patch.object(context_read, "enrich", side_effect=self.read)):
            p.start()
            self.addCleanup(p.stop)
        self.clock.time = lambda: 10000 + self.clock.now - 100

    def record(self, name, **fields):
        self.log.append((name, fields))

    def tick(self, *, live):
        self.assertTrue(live)
        self.clock.sleep(.015)
        return EVENT

    def read(self, outcome, budget, log):
        self.assertGreater(budget, 0)
        self.clock.sleep(.8)
        return outcome

    def test_first_round_then_short_handoff(self):
        poll_loop.run(self.state, self.tick, self.record)
        wake, summary = [row for _, row in self.log]
        self.assertEqual(wake["event_id"], "a"*32)
        self.assertEqual(wake["action"], "wake_emitted")
        self.assertEqual(wake["scan_to_wake"], .84)
        self.assertEqual(wake["context_elapsed"], .8)
        self.assertEqual(wake["tick_elapsed"], .015)
        self.assertEqual(wake["emit_elapsed"], .025)
        self.assertIsNone(summary["handoff_gap"])
        self.assertIsNone(summary["scan_gap"])
        self.clock.sleep(.35)
        poll_loop.run(self.state, self.tick, self.record)
        summary = self.log[-1][1]
        self.assertEqual(summary["handoff_gap"], .35)
        self.assertEqual(summary["scan_gap"], 1.19)
        self.assertNotIn("private", json.dumps(self.log))

    def test_idle_does_not_sleep_after_final_scan(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            poll_loop.run(self.state, lambda **kw: "SILENT no_change", self.record)
        self.assertEqual(out.getvalue(), "SILENT no_change\n")
        self.assertEqual(len(self.log), 1)
        info = self.log[0][1]
        self.assertEqual((info["scans"], info["seconds"], info["max_gap"]), (196, 48.75, .25))

    def test_bad_or_different_boot_does_not_invent_a_gap(self):
        for previous in ("not JSON", '{"boot":"previous","last_scan":1,"finished":2}'):
            (self.state / poll_loop.HANDOFF).write_text(previous)
            poll_loop.run(self.state, self.tick, self.record)
            self.assertIsNone(self.log[-1][1]["handoff_gap"])
        for invalid in ((100, 500), ("bad", 1), (101, 2)):
            self.assertEqual(poll_loop.gaps(invalid, 200), (None, None))
        # Once consumed by a round that exits abnormally, don't reuse this checkpoint.
        self.assertIsNotNone(poll_loop.previous_round(self.state)[1])
        self.assertIsNone(poll_loop.previous_round(self.state)[1])

    def test_unwritable_timing_does_not_swallow_emit(self):
        def broken(*args, **kwargs):
            raise OSError("no space")
        with patch.object(dispatch, "save", side_effect=broken):
            poll_loop.run(self.state, self.tick, broken)
        persona.emit.assert_called_once_with(EVENT)

    def test_superseded_read_records_skip_but_emits_only_the_final_tick(self):
        with patch.object(context_read, "enrich", side_effect=[None, EVENT]):
            poll_loop.run(self.state, self.tick, self.record)
        self.assertEqual(len(self.log),3)
        skipped,wake,summary=[row for _,row in self.log]
        self.assertEqual(skipped["action"],"wake_skipped")
        self.assertNotIn("scan_to_wake",skipped)
        self.assertEqual(wake["action"],"wake_emitted")
        self.assertEqual(wake["scan_to_wake"], .04)
        self.assertEqual(summary["scans"], 2)
        self.assertEqual(summary["seconds"], .055)
        persona.emit.assert_called_once_with(EVENT)


class CombinedHook(unittest.TestCase):
    def test_new_hook_sync_and_poll_share_a_process_even_on_profile_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            vm = home / "vm/wuyu-desktop"
            service = vm / "service"
            service.mkdir(parents=True)
            for name in ("dispatch", "group_trigger", "topic", "context_read", "turns",
                         "chat_memory", "poll_loop", "persona", "file_jobs"):
                shutil.copyfile(Path(__file__).with_name(name+".py"), service/(name+".py"))
            (service / "poll.py").write_text(
                "from dispatch import STATE, lock, log\n"
                "def still_current(outcome,*,obsolete=False): return not obsolete\n"
                "def tick(*,live): return " + repr(EVENT) + "\n")
            profile = vm / "WECHAT_PERSONA.md"
            profile.write_text("Private test profile")
            runtime = home / "runtime"
            runtime.write_text('wake() { echo "$2"; }\nsilent() { echo SILENT; }\n')
            wrapper = home / "workspace/wuyu-service/vm_ssh.sh"
            wrapper.parent.mkdir(parents=True)
            wrapper.write_text('#!/bin/sh\necho ssh >> "$HOME/calls"\n'
                               'export PATH="$HOME/vm:$PATH" HOME="$HOME/vm"\nexec sh -c "$1"\n')
            wrapper.chmod(0o700)
            python = home / "vm/python3"
            python.write_text('#!/bin/sh\necho python >> "$HOME/../calls"\nexec "$REAL_PYTHON" "$@"\n')
            python.chmod(0o700)
            env = dict(os.environ, HOME=str(home), REAL_PYTHON=sys.executable, WUYU_HOME=str(vm),
                       HATCH_HOOK_RUNTIME=str(runtime),
                       PATH=str(Path(sys.executable).parent)+":"+os.environ["PATH"])
            script = Path(__file__).resolve().parents[1] / "examples/wuyu-desktop-watch.sh"

            def hook():
                result = subprocess.run(["bash", str(script)], env=env, capture_output=True,
                                        text=True, check=True, timeout=8)
                return json.loads(result.stdout)["events"][0]

            self.assertEqual(hook()["wechat_persona"]["prompt"], profile.read_text())
            self.assertNotIn("prompt", hook()["wechat_persona"])
            receipt = json.loads((service / "state/persona.json").read_bytes())
            self.assertIn("persisted_at", receipt)
            profile.unlink()
            self.assertEqual(hook()["trigger"]["fp"], "a"*32)
            self.assertEqual((home / "calls").read_text().splitlines(), ["ssh", "python"]*3)


if __name__ == "__main__":
    unittest.main()
