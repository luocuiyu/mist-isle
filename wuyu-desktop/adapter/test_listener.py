#!/usr/bin/env python3
"""listener.py 单元测试：权限判定 + diff + 预览解析（mock 数据，不依赖桌面）。"""
import unittest
from unittest.mock import Mock, patch
import listener

from listener import Change, Snapshot, diff, judge, mentions, parse_preview


def snap(rows, allowlist=None):
    return Snapshot.from_rows(rows, allowlist)


class TestParsePreview(unittest.TestCase):
    def test_partial_row_and_clock_label(self):
        entries = Mock()
        entries.get_child_count.return_value = 2
        good = Mock()
        good.get_name.return_value = "群\n[2条] 甲: 更正一下\n10:41\n消息免打扰\n"
        entries.get_child_at_index.side_effect = [RuntimeError(), RuntimeError(), good]
        with patch.object(listener, "_entries", entries), patch.object(listener, "_ensure_env"), \
             patch.dict("sys.modules", wxcal=Mock(_atspi=Mock(return_value=[Mock()]))):
            status, view, detail = listener.conversations(["群"])
        self.assertEqual((status, detail), ("ok","partial"))
        self.assertEqual(view.chats["群"].clock_label, "10:41")
        self.assertEqual(view.chats["群"].unread, 2)

    def test_bad_preview_does_not_hide_neighbor(self):
        view = snap([["甲", None], ["乙", "正常", "昨天"]])
        self.assertIsNone(view.chats["甲"].preview)
        self.assertEqual(view.chats["乙"].clock_label, "")

    def test_unread_badge(self):
        self.assertEqual(parse_preview(["[3条] 张三：你好"]), ("张三：你好", 3, False))

    def test_mention_badge(self):
        self.assertEqual(parse_preview(["[有人@我] @雾屿 在吗"]), ("@雾屿 在吗", 0, True))

    def test_both_badges(self):
        text, unread, tagged = parse_preview(["[2条][有人@我] 群消息"])
        self.assertEqual((text, unread, tagged), ("群消息", 2, True))

    def test_plain(self):
        self.assertEqual(parse_preview(["普通预览", "09:30"]), ("普通预览", 0, False))


class TestMentions(unittest.TestCase):
    def test_mention(self):
        self.assertTrue(mentions("@雾屿 帮我看看", "雾屿"))

    def test_no_mention(self):
        self.assertFalse(mentions("雾屿在吗", "雾屿"))

    def test_quoted_mention_ignored(self):
        self.assertFalse(mentions("好的\n引用 张三 的消息：@雾屿 在吗", "雾屿"))


class TestDiff(unittest.TestCase):
    def test_preview_change(self):
        old = snap([["张三", "你好"]])
        new = snap([["张三", "在吗"]])
        self.assertEqual(diff(old, new), [Change("张三", "在吗", 0, False)])

    def test_no_change(self):
        old = snap([["张三", "你好"]])
        self.assertEqual(diff(old, snap([["张三", "你好"]])), [])

    def test_first_round_no_report(self):
        # 首轮 old 为空：历史未读不当新消息
        new = snap([["张三", "[5条] 你好"]])
        self.assertEqual(diff(Snapshot(), new), [])

    def test_unread_increase_same_text(self):
        old = snap([["张三", "[1条] 嗯"]])
        new = snap([["张三", "[2条] 嗯"]])
        changes = diff(old, new)
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0].unread_delta, 1)

    def test_new_mention_badge(self):
        old = snap([["项目群", "张三：开会了"]])
        new = snap([["项目群", "[有人@我] 张三：@雾屿 开会了"]])
        changes = diff(old, new)
        self.assertEqual(len(changes), 1)
        self.assertTrue(changes[0].new_mention)

    def test_allowlist_filters(self):
        s = snap([["张三", "你好"], ["陌生人", "广告"]], allowlist={"张三"})
        self.assertEqual(list(s.chats), ["张三"])

    def test_duplicate_name_excluded(self):
        old = snap([["张三", "你好"]])
        new = snap([["张三", "在吗"], ["张三", "在吗"]])
        self.assertEqual(diff(old, new), [])


class TestJudge(unittest.TestCase):
    def test_owner_chat_and_task(self):
        self.assertEqual(judge("owner").action, "reply")
        self.assertEqual(judge("owner", is_task=True).action, "task")

    def test_trusted_task_needs_approval(self):
        d = judge("trusted", is_task=True)
        self.assertTrue(d.allowed)
        self.assertEqual(d.action, "approve")
        self.assertEqual(judge("trusted").action, "reply")

    def test_ordinary_cannot_task(self):
        d = judge("ordinary", is_task=True)
        self.assertFalse(d.allowed)
        self.assertEqual(d.action, "refuse")
        self.assertEqual(judge("ordinary").action, "reply")

    def test_group_mention_only(self):
        self.assertEqual(judge("group").action, "ignore")
        self.assertEqual(judge("group", mentioned=True).action, "reply")
        self.assertEqual(judge("group", mentioned=False, mention_only=False).action, "reply")

    def test_group_cannot_task_even_mentioned(self):
        d = judge("group", is_task=True, mentioned=True)
        self.assertFalse(d.allowed)
        self.assertEqual(d.action, "refuse")

    def test_unknown_role_ignored(self):
        self.assertEqual(judge("stranger").action, "ignore")
        self.assertFalse(judge("").allowed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
