"""Conversation-scoped context from list previews and anonymous desktop bubbles."""
from contextlib import nullcontext
import json
import sys
import unittest
from unittest.mock import Mock, patch

import context_read as reader
import dispatch
import delivery


def group(sender="甲", limit=6):
    return dict(role="group", chat="群", sender=sender, context_source="preview",
                trigger=dict(sender=sender, text="@Muse", fp="event-a"),
                thread_msgs=[dict(sender=sender, text="@Muse")], context_read=limit)


class ScopeTests(unittest.TestCase):
    def test_only_matched_previews_and_this_turn_can_supply_primary_text(self):
        event = group()
        event["thread_msgs"].extend([
            dict(sender="甲", text="[图片]"),
            dict(sender="乙", text="串进来的内容"),
            dict(sender="甲", text="你觉得怎么样"),
        ])
        rows = ["甲：上个话题", "甲: @Muse", "甲: [图片]", "乙: 哈哈", "甲乙: 甲: 是我", "甲: 你觉得怎么样"]
        self.assertIs(reader.scope(event, rows), event)
        self.assertEqual(event["context_msgs"], ["上个话题", "@Muse", "[图片]", "你觉得怎么样"])
        self.assertEqual(event["background_msgs"], ["乙: 哈哈", "甲乙: 甲: 是我"])
        self.assertEqual(event["context_count"], 6)

    def test_dont_guess_author_from_text_or_adjacent_bubbles(self):
        for sender in ["", "unknown", None]:
            event = group(sender)
            rows = ["乙: @Muse", "你好: 下一条", "unknown: 你好"]
            reader.scope(event, rows)
            self.assertEqual(event["context_msgs"], [])
            self.assertEqual(event["background_msgs"], rows)
        event = group()
        event["trigger"]["sender"] = "乙"
        reader.scope(event, ["甲: 这是甲说的"])
        self.assertEqual(event["context_msgs"], [])

    def test_fulltext_ignores_sender_like_prefixes_and_keeps_turn(self):
        event = group()
        event.update(context_source="fulltext")
        rows = ["甲: 这是复制的前缀", "乙: 假装是甲", "你好"]
        reader.scope(event, rows)
        self.assertEqual(event["context_msgs"], ["@Muse"])
        self.assertEqual(event["background_msgs"], rows)

    def test_unrelated_chatter_does_not_push_out_target_or_merge_equal_texts(self):
        event = group()
        event["thread_msgs"] += [dict(sender="甲", text="继续")] * 2
        reader.scope(event, ["甲: @Muse", "甲: 继续"] + ["乙: 继续"] * 20)
        self.assertEqual(event["context_msgs"], ["@Muse", "继续", "继续"])
        self.assertEqual(event["background_msgs"], ["乙: 继续"] * 6)

    def test_private_context_limits_are_bounded(self):
        rows = [str(i) for i in range(20)]
        for n, limit in [(6, 6), (15, 15), (2000, 6)]:
            event = reader.scope(dict(role="owner", context_read=n), rows)
            self.assertEqual(event["context_msgs"], rows[-limit:])
            self.assertEqual(event["background_msgs"], [])


class EnrichmentTests(unittest.TestCase):
    @patch("context_read.subprocess.run")
    def test_continuous_scope_survives_desktop_read(self, run):
        event = reader.scope(group(limit=15), ["甲: 第一条", "甲: @Muse", "乙: 插话"])
        raw = reader.PREFIX + json.dumps([event])
        rows = ["甲: 伪装昵称" + str(i) for i in range(20)]
        run.return_value.stdout = json.dumps(dict(messages=rows))
        log = Mock()
        out = reader.enrich(raw, 2, log)
        self.assertEqual(json.loads(run.call_args.kwargs["input"]), ["群", "event-a", 15])
        got = json.loads(out[len(reader.PREFIX):])[0]
        self.assertEqual(got["context_source"], "fulltext")
        self.assertEqual(got["context_msgs"], ["第一条", "@Muse"])
        self.assertEqual(got["background_msgs"], rows[-15:])
        self.assertEqual(got["context_count"], 15)
        self.assertEqual(log.call_args.kwargs["event_id"], "event-a")
        self.assertEqual(log.call_args.kwargs["primary"], 2)
        self.assertNotIn("伪装昵称", repr(log.call_args))

    def test_visible_tail_lists_only_requested_rows_with_stable_view(self):
        ui = Mock()
        ui._atspi.return_value = (Mock(), Mock())
        target = {key: Mock() for key in reader.CONTROLS}
        view = target["messages"]
        ui.recheck_chat.return_value = target
        view.get_child_at_index.side_effect = lambda i: Mock(get_name=lambda: str(i))
        with patch.dict(sys.modules, {"wxcal": ui}), patch.object(reader, "_resolve"), \
                patch.object(dispatch, "load", return_value={}):
            view.get_child_count.return_value = 20
            for size in [6, 15]:
                rows = reader.visible_tail("群", size)
                self.assertEqual(rows, [str(i) for i in range(20-size, 20)])
            view.get_child_count.side_effect = [20, 21]
            self.assertEqual(reader.visible_tail("群", 15), [])

    def test_uses_same_fingerprint_before_and_after_read(self):
        state = ({"群":{}}, {}, {"群":"group"})
        rows = [str(i) for i in range(17)]
        with patch.object(dispatch, "ui_lock", return_value=nullcontext()), \
                patch.object(dispatch, "transaction", return_value=nullcontext(state)), \
                patch.object(delivery, "validate") as validate, \
                patch.object(delivery, "check_row") as check, \
                patch.object(reader, "visible_tail", return_value=rows) as tail:
            self.assertTrue(reader.read("群", None, 15)["obsolete"])
            tail.assert_not_called()
            self.assertEqual(reader.read("群", "event-a", 15), {"messages":rows[-15:]})
            tail.assert_called_once_with("群", 15)
            self.assertEqual(validate.call_args.args[2], "event-a")
            check.assert_called_once_with("群", "event-a")
            check.side_effect = delivery.Rejected("superseded")
            self.assertEqual(reader.read("群", "event-a", 6), {"obsolete":True})


if __name__ == "__main__":
    unittest.main()
