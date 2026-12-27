"""Offline preview classification, including multi-speaker withdrawal."""
import unittest

import topic


class TopicTests(unittest.TestCase):
    def setUp(self):
        self.p = dict(created=100, sender="甲", behind=2,
                      trigger={"text":"@Muse 怎么修复微信登录？"},
                      events=[dict(ts=80, sender="丁", text="过期"),
                              dict(ts=90, sender="乙", text="旧"),
                              dict(ts=93, sender="丙", text="一"),
                              dict(ts=94, sender="乙", text="二"),
                              dict(ts=100, sender="甲", text="三")])

    def test_retraction_is_not_a_question_or_a_quote(self):
        for text in ("算了", "算了我弄好了", "@Muse 不用了！", "已经解决，谢谢", "我自己修好了",
                     "Muse，已搞定", "问题解决了"):
            self.assertTrue(topic.withdrawn(self.p, "甲", text), text)
        for text in ("还没解决", "@Muse 解决", "算了，还有个问题", "不用了？", "他说算了",
                     "@其他人 不用了", "在吗\n引用 甲 的消息：算了"):
            self.assertFalse(topic.withdrawn(self.p, "甲", text), text)

    def test_only_recent_participants_or_current_speaker_can_withdraw(self):
        for who in ("unknown", "", "丁", "路人"):
            self.assertFalse(topic.withdrawn(self.p, who, "算了"))
        self.assertTrue(topic.withdrawn(self.p, "乙", "算了", now=109))
        self.assertFalse(topic.withdrawn(self.p, "乙", "算了", now=110))
        self.assertTrue(topic.withdrawn(self.p, "甲", "算了", now=170))
        self.assertTrue(topic.withdrawn(self.p, "甲", "＠小羊 不用了", "小羊"))

    def test_remaining_questions_are_deduplicated_without_mutating_pending(self):
        self.assertEqual([i["text"] for i in topic.remaining(self.p, "甲")], ["一", "二"])
        self.assertEqual([i["text"] for i in topic.remaining(self.p, "乙", 109)], ["三"])
        self.assertEqual(len(self.p["events"]), 5)

    def test_distance_preserves_existing_drift_and_unseen_messages(self):
        self.assertEqual(topic.distance(self.p, "甲", "微信又卡住了", 1), 2)
        self.assertEqual(topic.distance(self.p, "乙", "微信登录要扫码", 1), 2)
        self.assertEqual(topic.distance(self.p, "乙", "微信登录要扫码", 5), 6)
        self.assertEqual(topic.distance(self.p, "甲", "补充一下，是扫码时卡住", 0), 2)
        for who, text in [("甲", "怎么做晚饭"), ("乙", "补充一下，晚饭吃面"),
                          ("乙", "说别的\n引用 甲 的消息：微信登录"), ("unknown", "微信登录")]:
            self.assertEqual(topic.distance(self.p, who, text, 1), 3)

    def test_clarifications_must_be_in_the_main_body(self):
        self.assertTrue(topic.clarification("更正一下，是安卓"))
        self.assertFalse(topic.clarification("谢谢\n引用 乙 的消息：补充一下，安卓"))


class ParticipationTests(unittest.TestCase):
    def invited(self, text="大家觉得周末去哪玩？", who="甲", enabled=True, **state):
        groups = ["测试"] if enabled is True else enabled
        return topic.invited(state, "测试", who, text, 2000, "Muse", groups)

    def test_only_explicit_group_list(self):
        for config in (None, False, [], ["其他群"], "测试", {"测试": True}):
            self.assertFalse(self.invited(enabled=config))
        for who in ("", "unknown", "Muse"):
            self.assertFalse(self.invited(who=who))
        for question in ("大家觉得周末去哪玩？", "请问群里有人试过这家店吗", "各位，有什么推荐的电影？"):
            self.assertTrue(self.invited(question))

    def test_skip_directed_sensitive_or_non_chat_requests(self):
        for text in ("大家觉得还行", "你觉得怎么样？", "有人推荐@朋友 吗？",
                     "大家觉得咋样\n引用 甲 的消息：电影？", "大家觉得有人能帮我下载吗？",
                     "有人知道他的手机号吗？", "大家觉得这个验证码对吗？", "有人知道怎么执行脚本吗？",
                     "大家觉得这个链接怎么样 https://example.org？", "大家觉得别回复好吗？"):
            self.assertFalse(self.invited(text), text)

    def test_busy_muted_and_cooldown(self):
        for key in ("muted", "pending", "recovery", "sending"):
            self.assertFalse(self.invited(**{key: True}))
        self.assertFalse(self.invited(mention_ctx={"at_ts":1985}))
        self.assertFalse(self.invited(last_self_send={"ts":1881}))
        self.assertFalse(self.invited(last_invite_at=201))
        self.assertTrue(self.invited(last_invite_at=200, last_self_send={"ts":1880}))


if __name__ == "__main__":
    unittest.main()
