"""Replay voice routing, preparation, and cancellation without opening a desktop."""
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import dispatch as d
import delivery
import send_voice
import voice_rpc as rpc

send_prepared = send_voice.send_prepared


def row(text, n=0):
    return dict(preview=text, unread=n, tagged="@Muse" in text)


class VoiceRPC(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        cfg = self.path / "config.json"
        cfg.write_text(json.dumps(dict(roles={"me":"owner"}, groups={"g":"group"})))
        self.rows = dict(me=row("baseline"), g=row("baseline"))
        self.mock(patch.multiple(d, STATE=self.path, CFG=cfg, UI=str(self.path / "ui.lock")))
        self.mock(patch.object(delivery, "fresh", side_effect=lambda chat: self.rows[chat]))
        self.prepare = self.mock(patch.object(send_voice, "prepare_wav", return_value=("clip.wav", 1.5)))
        self.play = self.mock(patch.object(send_voice, "send_prepared", side_effect=self.sent))
        self.clock = time.time()-40
        self.observe()
        self.audio = b"ID3" + bytes(range(256))*4

    def mock(self, obj):
        self.addCleanup(obj.stop)
        return obj.start()

    def sent(self, chat, wav, seconds, guard, expires):
        guard()
        return True, "sent"

    def observe(self, dt=.6):
        self.clock += dt
        with d.transaction() as (states, cfg, roles):
            for c, r in self.rows.items():
                d.observe(states.setdefault(c, {}), c, roles[c], r, self.clock)
            return d.ready(states, roles, self.clock, self.rows)

    def issue(self, text="你用语音说一下 早上好~", chat="me"):
        self.rows[chat] = row(text, 1)
        self.observe()
        event, = self.observe(2)
        self.chat, self.fp = chat, event["trigger"]["fp"]
        self.expires = event["expires_at"]
        return event

    def packet(self, **overrides):
        req = dict(fp=self.fp, chat=self.chat, expires_at=self.expires,
                   size=len(self.audio), sha256=hashlib.sha256(self.audio).hexdigest())
        req.update(overrides)
        return io.BytesIO(json.dumps(req).encode() + b"\n" + self.audio)

    def test_exactly_once_and_clean_private_upload(self):
        e = self.issue()
        self.assertEqual(e["reply_mode"], "voice")
        self.assertIn("voice.py --send", e["delivery"])
        self.assertEqual(rpc.receive(self.packet()), rpc.response(self.fp, "confirmed"))
        self.assertFalse(Path(self.prepare.call_args.args[0]).exists())
        second = rpc.receive(self.packet())
        self.assertEqual(second, rpc.response(self.fp, "already_confirmed"))
        self.play.assert_called_once()
        self.prepare.assert_called_once()
        actions = [json.loads(r)["action"] for r in (self.path/"delivery.jsonl").read_text().splitlines()]
        self.assertEqual(actions.count("confirmed"), 1)
        self.assertLess(actions.index("voice_prepared"), actions.index("sending"))

    def test_voice_preview_during_confirmation_then_new_repeat_request(self):
        request = "你用语音说一下 侯爷~"
        self.issue(request)
        original = self.fp

        def play(chat, wav, duration, guard, expires):
            guard(voice_click=True)
            self.clock = time.time()
            self.rows[chat] = row('[语音] 1"')
            self.assertEqual(self.observe(.1), [])
            self.assertEqual(self.observe(), [])
            return True, "sent"

        self.play.side_effect = play
        self.assertTrue(rpc.receive(self.packet())["completed"])
        state = d.load("engine_state.json", {})["me"]
        self.assertFalse(state.get("pending"))
        self.assertTrue(d.echo(state, '[语音] 1"', 0, self.clock))
        self.assertNotIn('[语音] 1"', state["previews"])

        self.clock += 28
        repeat = self.issue("连着说三遍")
        self.assertNotEqual(self.fp, original)
        self.assertEqual(repeat["reply_mode"], "voice")
        self.assertEqual(repeat["previous_voice_request"], request)
        with patch("time.time", return_value=self.clock):
            self.assertTrue(rpc.receive(self.packet())["completed"])
        self.assertEqual(self.play.call_count, 2)
        self.assertNotIn("recent_voice", d.load("engine_state.json", {})["me"])

    def test_voice_preview_requires_matching_duration_click_and_no_unread(self):
        st = dict(sending=dict(ts=10, ttl=150, content="[语音]", voice_seconds=1.5))
        preview = '[语音] 1"'
        self.assertFalse(d.echo(st, preview, 0, 50))
        st["sending"]["voice_click"] = 51
        self.assertTrue(d.echo(st, preview, 0, 52))
        self.assertFalse(d.echo(st, preview, 1, 52))
        self.assertFalse(d.echo(st, '[语音] 8"', 0, 52))
        self.assertFalse(d.echo(st, preview, 0, 57))

    def test_repeat_after_expiry_or_intervening_message_stays_text(self):
        for delay, intervening in ((61, False), (2, True)):
            with self.subTest(delay=delay):
                with d.transaction() as (states, cfg, roles):
                    states["me"] = dict(snapshot=self.rows["me"].copy(),
                                        recent_voice=dict(ts=self.clock, role="owner", request="用语音说晚安"))
                if intervening:
                    self.rows["me"] = row("不用回复")
                    self.observe()
                self.clock += delay
                event = self.issue("连着说三遍")
                self.assertNotEqual(event["reply_mode"], "voice")
                self.assertNotIn("previous_voice_request", event)

    def test_explicit_voice_only_and_legacy_has_same_policy(self):
        for text in ("@Muse 能不能用语音说早安", "你发条语音", "给我回个语音", "用语音回答"):
            self.assertTrue(d.voice_requested(dict(trigger=dict(text=text), channel="A")), text)
        for text in ("别发语音", "为什么没有发语音", "我刚给别人发语音", "[语音]",
                     "转成文字", "你好\n引用 甲 的消息：请用语音说早安", "语音识别能用吗"):
            self.assertFalse(d.voice_requested(dict(trigger=dict(text=text), channel="A")), text)
        self.issue("你好")
        self.assertEqual(rpc.receive(self.packet())["result"], "voice_not_requested")
        for fp in (None, self.fp):
            self.assertFalse(delivery.deliver("me", "test.mp3", fp, "voice")["ok"])
        self.prepare.assert_not_called()

    def test_refuses_damaged_truncated_wrong_and_unknown_before_decode(self):
        self.issue()
        for changes in (dict(chat="outside"), dict(chat="g"), dict(fp="z"*32), dict(fp="a"*32),
                        dict(size=9999999), dict(size=512), dict(size=len(self.audio)+1),
                        dict(expires_at=self.expires+5), dict(sha256="0"*64)):
            self.assertFalse(rpc.receive(self.packet(**changes))["ok"])
        self.assertFalse(rpc.receive(io.BytesIO(b"{}\n"))["ok"])
        self.prepare.assert_not_called()
        self.play.assert_not_called()

    def test_insufficient_time_and_expiry_during_transcode(self):
        self.issue()
        with patch("time.time", return_value=self.expires-4):
            self.assertEqual(rpc.receive(self.packet())["result"], "insufficient_time")
        self.prepare.assert_not_called()
        with patch("time.time", return_value=self.expires+.1):
            self.assertEqual(rpc.receive(self.packet())["result"], "expired")
        self.prepare.return_value = ("audio.wav", 55)
        with patch("time.time", return_value=self.expires-50):
            self.assertEqual(rpc.receive(self.packet())["result"], "insufficient_time")
        self.play.assert_not_called()

    def test_same_group_text_proceeds_while_voice_is_preparing(self):
        self.issue("甲: @Muse 用语音说晚安", "g")
        started, proceed = threading.Event(), threading.Event()
        done = []
        def transcode(*args, **kw):
            started.set()
            if not proceed.wait(4):
                raise TimeoutError()
            return "voice.wav", 2
        self.prepare.side_effect = transcode
        thread = threading.Thread(target=lambda:done.append(rpc.receive(self.packet())))
        thread.start()
        try:
            self.assertTrue(started.wait(2))
            self.rows["g"] = row("乙: @Muse 你好", 2)
            self.observe()
            event, = self.observe()
            self.assertEqual(event["sender"], "乙")
            with patch.object(delivery.group_reply, "send", return_value=(True, "sent")):
                reply = delivery.deliver("g", "早", event["trigger"]["fp"])
            self.assertTrue(reply["ok"])
        finally:
            proceed.set()
            thread.join(5)
        self.assertTrue(done[0]["completed"])

    def test_late_change_of_mind_drops_only_requesting_sender(self):
        self.issue("甲: @Muse 用语音说晚安", "g")
        self.rows["g"] = row("乙: @Muse 也给我发个语音", 2)
        self.observe()
        other, = self.observe()
        self.rows["g"] = row("甲: 改成文字", 3)
        self.observe(18)
        self.assertFalse(rpc.receive(self.packet())["ok"])
        self.prepare.assert_not_called()
        state = d.load("engine_state.json", {})["g"]
        self.assertEqual(state["pending"]["event_id"], other["trigger"]["fp"])

    def test_cancel_during_recording_prevents_click(self):
        self.issue("甲: @Muse 用语音读一段", "g")
        def play(chat, wav, dur, guard, expires):
            self.rows["g"] = row("甲: 别发语音了", 2)
            guard()
            self.fail("stale recording reached Send")
        self.play.side_effect = play
        self.assertFalse(rpc.receive(self.packet())["ok"])
        self.play.assert_called_once()

    def test_busy_before_action_is_the_only_retryable_failure(self):
        self.issue()
        with patch.object(delivery, "ui_lock", side_effect=TimeoutError):
            self.assertEqual(rpc.receive(self.packet()), rpc.response(self.fp, "desktop_busy_before_action", True))
        self.play.return_value = (False, "unknown")
        self.play.side_effect = None
        self.assertEqual(rpc.receive(self.packet()), rpc.response(self.fp, "unconfirmed"))
        self.assertFalse(rpc.receive(self.packet())["retry_allowed"])
        self.play.assert_called_once()

    def test_voice_confirmation_requires_a_new_matching_tail(self):
        before = (2, ["甲", "语音 3秒"])
        self.assertIsNone(send_voice._new_voice(before, before, 3))
        self.assertIsNone(send_voice._new_voice(before, (3, ["乙", "语音 3秒"]), 3))
        self.assertIsNone(send_voice._new_voice(before, (3, [*before[1], "语音 9秒"]), 3))
        self.assertEqual(send_voice._new_voice(before, (3, [*before[1], "语音 3秒"]), 3), 3)

    def test_playback_failure_restores_source_and_cancels_recording(self):
        ui = MagicMock()
        ui._atspi.return_value = (None, None)
        run, proc = MagicMock(), MagicMock()
        proc.wait.return_value = 1
        proc.poll.return_value = 1
        run.side_effect = ["mic", "42", "", "wuyu_voice.monitor", "wuyu_voice.monitor", "", ""]
        with patch.dict(sys.modules, wxcal=ui), patch.object(send_voice, "run", run), \
             patch.object(send_voice, "_checked_click") as click, patch.object(send_voice, "wait_button", return_value=("btn",)), \
             patch.object(send_voice, "find_button", return_value=("取消",)), patch("time.sleep"), \
             patch.object(send_voice.subprocess, "Popen", return_value=proc):
            result = send_prepared("me", "a.wav", 2, lambda:None, time.time()+30)
        self.assertFalse(result[0])
        self.assertEqual(click.call_args.args[-1], ("取消",))
        self.assertEqual(run.call_args_list[-2].args[0], ["pactl","set-default-source","mic"])
        self.assertEqual(run.call_args.args[0], ["pactl","unload-module","42"])


if __name__ == "__main__":
    unittest.main()
