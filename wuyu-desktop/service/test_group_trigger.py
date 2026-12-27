"""The 22 handover cases plus regressions. No WeChat login required."""
import json
import unittest
from group_trigger import (scan, merge, complete, fingerprint, install,
                           reply_input, self_recent, join_pages)

CHAT = "测试"
AT = "@Muse 在吗"


class GroupTests(unittest.TestCase):
    def setUp(self):
        self.state = {}
        self.step("之前", 0, 0)

    def step(self, text, t=1, unread=1, sender="张三", at=False, msgs=None):
        preview = f"{sender}: {text}" if sender else text
        return scan(self.state, CHAT, dict(preview=preview, unread=unread, tagged=at),
                    t, lambda n: (msgs if msgs is not None else [text])[-n:])

    def ordinary(self):
        self.state["cooldown_until"] = 6
        merge(self.state, dict(text="普通", sender="张三", priority=7,
                               ts=1, fp="normal", source="A"))

    def test_01_preview(self):
        self.assertTrue(self.step(AT)["triggered"])
        p = self.state["pending"]
        self.assertEqual((p["priority"], p["sender"], p["channel"]), (9, "张三", "A"))
        self.assertTrue(p["channel_b_confirmed"])

    def test_02_same_snapshot(self):
        self.step(AT)
        self.assertFalse(self.step(AT, 2)["triggered"])

    def test_03_burst(self):
        for i in range(30):
            self.step(AT + str(i), 1 + i / 4, i + 1)
        p = self.state["pending"]
        self.assertEqual(len(p["events"]), 30)
        self.assertEqual(p["trigger"]["text"], AT + "29")

    def test_04_same_sender(self):
        self.step(AT)
        self.assertTrue(self.step("回答我", 6, 2)["triggered"])
        self.assertTrue(self.state["mention_ctx"]["used"])
        self.assertEqual(self.state["pending"]["latest_related_content"], "回答我")
        self.assertFalse(self.step("还在吗", 7, 3)["triggered"])

    def test_05_other_sender(self):
        self.step(AT, at=True)
        self.assertFalse(self.step("回答我", 6, 2, "李四", True)["triggered"])

    def test_06_expired(self):
        self.step(AT)
        self.assertFalse(self.step("回答我", 21, 2)["triggered"])

    def test_07_chatter(self):
        self.assertFalse(self.step("哈哈", sender="李四")["triggered"])

    def test_08_pat(self):
        self.assertTrue(self.step('“王五” 拍了拍 “Muse”', sender="")["triggered"])
        self.assertEqual(self.state["pending"]["priority"], 9)

    def test_09_echo(self):
        self.state["last_self_send"] = {"content": "好的", "ts": 1}
        self.assertTrue(self.step("好的", 3)["preview"]["self"])

    def test_10_echo_expires(self):
        self.state["last_self_send"] = {"content": "好的", "ts": 1}
        self.assertFalse(self_recent(self.state, "好的", 6))

    def test_11_fallback(self):
        self.step("5", unread=3, msgs=["1", "2", "3", "4", AT, "5"])
        self.assertEqual(self.state["pending"]["channel"], "B")

    def test_12_persistent_dedup(self):
        self.step("5", unread=3, msgs=[AT, "5"])
        self.state = json.loads(json.dumps(self.state))
        self.assertFalse(self.step("6", 2, 6, msgs=[AT, "5", "6"])["triggered"])

    def test_13_consume_tag(self):
        msgs = list(map(str, range(20)))
        a = self.step("19", at=True, msgs=msgs)
        b = self.step("20", 2, 2, at=True, msgs=msgs + ["20"])
        self.assertEqual((a["reads"], b["reads"]), ([6, 20], []))
        self.assertFalse(a["triggered"] or b["triggered"])

    def test_14_unread_gap(self):
        self.assertEqual(self.step("三", unread=3)["reads"], [6])

    def test_15_open_window(self):
        self.assertEqual(self.step("三", unread=0)["reads"], [])

    def test_16_delay(self):
        self.ordinary()
        self.assertFalse(complete(self.state, 5))
        self.assertEqual(self.state["pending"]["due_at"], 6)
        self.assertTrue(complete(self.state, 6))

    def test_17_breakthrough(self):
        self.ordinary()
        self.step(AT, 1)
        self.step("回答我", 2, 2)
        self.assertEqual(self.state["pending"]["priority"], 10)
        self.assertTrue(complete(self.state, 2.3, "好的"))
        self.assertEqual(self.state["pending"]["due_at"], 10.3)
        self.assertEqual(self.state["pending"]["trigger"]["text"], "普通")

    def test_18_unmute(self):
        self.state["muted"] = True
        self.assertTrue(self.step(AT)["triggered"])
        self.assertFalse(self.state["muted"])

    def test_19_stay_muted(self):
        self.state["muted"] = True
        self.assertFalse(self.step("闲聊")["triggered"])
        self.assertTrue(self.state["muted"])

    def test_20_image(self):
        self.step("@Muse 看看\n引用 张三 的消息: 图片")
        self.assertEqual(self.state["pending"]["reply_input"]["action"], "clarify")

    def test_21_quote(self):
        self.assertEqual(reply_input("引用 张三 的消息: 明天几点")["quote"], "明天几点")

    def test_22_system(self):
        msgs = ['“李四” 拍了拍 “Muse”', "张三撤回了一条消息", "2", "3", "4", "5"]
        self.assertFalse(self.step("5", unread=3, msgs=msgs)["triggered"])
        self.assertTrue(self.step("6", 2, 6, msgs=msgs[:4]+[AT, "6"])["triggered"])

    def test_23_identical_preview_changed_unread(self):
        self.step("回答我", 1, 4)
        a = self.step("回答我", 2, 6, msgs=[AT, "回答我"])
        self.assertEqual(a["preview"]["unread_delta"], 2)
        self.assertFalse(self.state["mention_ctx"]["used"])
        self.assertEqual(self.state["pending"]["sender"],"unknown")
        self.assertNotIn("followup",self.state["pending"])

    def test_24_late_context(self):
        self.step("回答我", 8, 1)
        install(self.state, dict(text=AT, fp=fingerprint(CHAT, AT), sender="张三",
                                 source="B", ts=2, priority=9))
        self.assertTrue(self.state["mention_ctx"]["used"])

    def test_25_unknown_author(self):
        self.step("回答我", 20, 3, msgs=[AT, "其他人", "回答我"])
        self.assertFalse(self.state["mention_ctx"]["used"])
        self.assertEqual(self.state["pending"]["sender"], "unknown")

    def test_26_expand(self):
        msgs = [AT] + list(map(str, range(19)))
        self.assertEqual(self.step("18", at=True, msgs=msgs)["reads"], [6, 20])
        self.assertEqual(self.state["pending"]["trigger"]["text"], AT)

    def test_27_ignore_quoted_mention(self):
        self.assertFalse(self.step("闲聊\n引用 张三 的消息: @Muse 在吗")["triggered"])

    def test_28_fifteen_seconds(self):
        self.step(AT)
        self.assertTrue(self.step("回答我", 16, 2)["triggered"])

    def test_29_repeated_tail_survives_scroll(self):
        older = ["回答我", "A01", "回答我", "A02", "回答我", "A03"]
        newer = ["A02", "回答我", "A03", "回答我", "A04", "回答我"]
        self.assertEqual(join_pages(older, newer), older[:3] + newer)

    def test_30_ambiguous_page_does_not_invent_messages(self):
        self.assertEqual(join_pages(["A"] + ["1"] * 6, ["1"] * 6), ["1"] * 6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
