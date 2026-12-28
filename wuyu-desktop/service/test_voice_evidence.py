"""Read-only replay of Linux WeChat's voice labels and post-click evidence."""
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "adapter"))
import send_voice as voice


class VoiceEvidenceTests(unittest.TestCase):
    def test_preview_and_bubble_formats(self):
        for label, duration in [('语音1"秒', 1), ('[语音] 1"', 1), ('语音 3秒', 3),
                                ('[语音]\u00a012″', 12), ('语音 60” 秒', 60)]:
            with self.subTest(label=label):
                self.assertEqual(voice.parse_voice_duration(label), duration)

    def test_malformed_labels_and_message_text_are_not_voices(self):
        for text in (None, 3, "", "语音", "[语音]", '语音0"秒', '语音61"秒', '语音01"秒',
                     '语音1', '语音1.5秒', '[语音 3秒', '语音]3秒', '发个语音1"秒',
                     '甲: [语音] 1"', '引用 甲 的消息：语音1"秒', '语音1"秒\n你好', '语音1"秒？'):
            with self.subTest(text=text):
                self.assertIsNone(voice.parse_voice_duration(text))

    def test_single_appended_bubble_and_scrolled_window(self):
        before = (9, ["甲", "乙", "请念一下"])
        after = ["乙", "请念一下", '语音1"秒']
        self.assertEqual(voice._new_voice(before, (10, after), 1.145), 1)
        self.assertEqual(voice._new_voice(before, (9, after), 1.145), 1)
        self.assertEqual(voice._new_voice((1, ["问"]), (2, ["问", "语音 3秒"]), 2.6), 3)

    def test_ambiguous_bubble_evidence_is_never_confirmed(self):
        old_voice = '语音1"秒'
        before = (9, ["甲", "乙", old_voice])
        for after in [None, before, (9, ["甲", "乙", "语音 1秒"]),
                      (10, [old_voice]), (10, ["其他人", old_voice, old_voice]),
                      (11, [old_voice, "新消息", old_voice]),
                      (10, ["乙", old_voice, "语音8秒"]), (10, ["乙", old_voice, "语音3秒"]),
                      (10, ["乙", old_voice, "普通消息"]), (8, ["乙", old_voice, old_voice])]:
            with self.subTest(after=after):
                self.assertIsNone(voice._new_voice(before, after, 1.145))
        self.assertIsNone(voice._new_voice((0, []), (1, [old_voice]), 1.145))
        self.assertIsNone(voice._new_voice((1, ["问"]), (1, [old_voice]), 1.145))

    def test_list_changed_mid_read_is_discarded(self):
        view = MagicMock()
        view.get_child_count.side_effect = [2, 3]
        self.assertIsNone(voice._tail({"target": {"messages": view}}))

    def test_time_separator_and_resized_viewport(self):
        before=(8,["old","earlier","request","followup"])
        after=(7,["request","followup","10:19",'语音1"秒'])
        self.assertEqual(voice._new_voice(before,after,1.145),1)
        self.assertIsNone(voice._new_voice(before,(7,["x","followup","10:19",'语音1"秒']),1.145))

    def test_confirmation_checks_immediately_without_a_second_click(self):
        ui, guard = MagicMock(), MagicMock()
        ui._atspi.return_value = (MagicMock(), MagicMock())
        proc = MagicMock()
        proc.wait.return_value = proc.poll.return_value = 0
        sequence = ["mic", "42", "", "wuyu_voice.monitor", "wuyu_voice.monitor", "", ""]
        with patch.dict(sys.modules, wxcal=ui), patch.object(voice, "run", side_effect=sequence), \
             patch.object(voice, "wait_button", side_effect=[("发语音",), ("发送语音",)]), \
             patch.object(voice, "_checked_click") as click, patch.object(voice, "_active") as active, \
             patch.object(voice, "_tail", side_effect=[(1, ["问"]), (2, ["问", '语音1"秒'])]), \
             patch.object(voice.subprocess, "Popen", return_value=proc), patch("time.sleep") as sleep:
            ok, _ = voice.send_prepared("fixture", "fixture.wav", 1.145, guard, time.time() + 60)
        self.assertTrue(ok)
        self.assertEqual(guard.call_count, 2)
        self.assertEqual([c.args[-1][0] for c in click.call_args_list], ["发语音", "发送语音"])
        active.assert_called_once()
        sleep.assert_called_once_with(.35)  # No forced wait for an already visible receipt.


if __name__ == "__main__":
    unittest.main()
