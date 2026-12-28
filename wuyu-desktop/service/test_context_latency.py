"""Synthetic context reads only. No desktop or user state is accessed."""
from contextlib import nullcontext
import json
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

import context_read as reader
import delivery
import dispatch


def event(fp, source="preview"):
    return dict(chat="secret-chat", role="group", sender="speaker",
                trigger=dict(fp=fp, text="secret-message", sender="speaker"),
                context_source=source, context_count=1, context_msgs=["secret-message"])


def wake(*items):
    return reader.PREFIX + json.dumps(items)


class PrivateSelection(unittest.TestCase):
    def setUp(self):
        self.ui, self.api = Mock(), Mock()
        self.entries, self.row = Mock(), Mock()
        self.entries.get_child_count.return_value = 3
        self.ui.main_window.return_value = ("123",0,0,800,600)
        self.ui._xdotool.return_value.stdout = "123\n"
        self.ui.unique_entry.return_value = self.row
        self.row.get_name.return_value = "me\n[1条] 你好吗\n20:30"
        self.ui._bounds.side_effect = lambda node,a: (
            (0,0,120,240) if node is self.entries else (0,30,120,40))
        self.api.Text.get_text.return_value = ""
        self.nodes = [(self.entries,"list","会话"),(Mock(),"text","搜索")]

    def select(self):
        with patch.object(reader.time,"sleep"):
            return reader._select_private(self.ui, "app", self.nodes, self.api, None, "me", "你好吗")

    def test_media_aliases_only_when_the_entire_label_matches(self):
        for preview,last in [("[图片]","图片"),("[文件] a.pdf","文件\na.pdf\n25KB"),
                             ('[语音] 1"','语音1"秒')]:
            self.assertTrue(reader._matches_preview(preview,last))
        for preview,last in [("[图片]","图片\n引用 甲"),("[文件] a","文件\na.pdf\n25KB"),
                             ('[语音] 1"','语音2"秒'),("好","好！")]:
            self.assertFalse(reader._matches_preview(preview,last))

    def test_unique_foreground_matching_row_is_rechecked(self):
        self.assertIs(self.select(), self.ui._chat.return_value)
        self.ui._click.assert_called_once_with(self.row, self.api)
        self.ui._chat.assert_called_once_with(self.ui._walk.return_value, "me", self.api)

    def test_never_select_on_changed_or_unsafe_window(self):
        self.ui._xdotool.return_value.stdout = "456"
        self.assertIsNone(self.select())
        self.ui._xdotool.return_value.stdout = "123"
        self.api.Text.get_text.return_value = "search active"
        self.assertIsNone(self.select())
        self.api.Text.get_text.return_value = ""
        self.row.get_name.return_value = "me\nnew text"
        self.assertIsNone(self.select())
        self.ui.unique_entry.side_effect = ValueError("ambiguous")
        with self.assertRaises(ValueError):
            self.select()
        self.ui._no_foreign_draft.side_effect = ValueError("draft")
        with self.assertRaisesRegex(ValueError,"draft"):
            self.select()
        self.ui._click.assert_not_called()

    def test_only_authorized_single_private_turn_can_select(self):
        st = dict(pending=dict(event_id="a",channel="A"),snapshot=dict(preview="asked"))
        for role,cfg,extra,select in [
                ("group",{}, {},False), ("owner",dict(prefetch_private=False),{},False),
                ("trusted",{},dict(sending={"id":"a"}),False),
                ("owner",{},dict(waiting=[{}]),False), ("owner",{}, {},True)]:
            state = ({"me":dict(st,**extra)},cfg,{"me":role})
            with patch.object(dispatch,"ui_lock",return_value=nullcontext()), \
                    patch.object(dispatch,"transaction",return_value=nullcontext(state)), \
                    patch.object(delivery,"validate"), patch.object(delivery,"check_row"), \
                    patch.object(reader,"visible_tail",return_value=["changed"]) as tail:
                result = reader.read("me","a")
                if select:
                    self.assertEqual(result, {"reason":"tail_mismatch"})
                    tail.assert_called_once_with("me",6,private_preview="asked")
                else:
                    tail.assert_called_once_with("me",6)


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.run = self.enter_patch(patch.object(reader.subprocess, "run"))
        self.log = Mock()

    def enter_patch(self, p):
        self.addCleanup(p.stop)
        return p.start()

    def test_batch_logs_each_source_without_crossing_event_boundaries(self):
        raw = wake(event("a"), event("b", "fulltext"), event("c"))
        self.assertEqual(reader.enrich(raw, 2, self.log), raw)
        self.run.assert_not_called()
        calls = [c.kwargs for c in self.log.call_args_list]
        self.assertEqual([(c["event_id"], c["action"], c["context"]) for c in calls], [
            ("a", "context_fallback", "preview"), ("b", "context_reused", "fulltext"),
            ("c", "context_fallback", "preview")])
        self.assertEqual(calls[0]["reason"], "batch")
        self.assertNotIn("secret", repr(calls))

    def test_keep_supplied_fulltext_even_at_loop_deadline(self):
        raw = wake(event("ready", "fulltext"))
        self.assertEqual(reader.enrich(raw, 0, self.log), raw)
        self.run.assert_not_called()
        self.assertEqual(self.log.call_args.kwargs["action"], "context_reused")

    def test_reserve_time_for_emit_and_send(self):
        self.run.return_value.stdout = "{}"
        with patch.object(reader.time, "time", return_value=100):
            for left, budget in [(4, 45), (120, .3)]:
                raw = wake(dict(event("short"), expires_at=100+left))
                self.assertEqual(reader.enrich(raw, budget, self.log), raw)
                self.assertEqual(self.log.call_args.kwargs["reason"], "budget")
            self.run.assert_not_called()
            for left, budget, cap in [(5.7, 45, .701), (120, 1, .851), (120, 45, 1.8)]:
                raw = wake(dict(event("bounded"), expires_at=100+left))
                self.assertEqual(reader.enrich(raw, budget, self.log), raw)
                self.assertLessEqual(self.run.call_args.kwargs["timeout"], cap)
                self.assertGreater(self.run.call_args.kwargs["timeout"], .2)

    def test_timeout_is_measured_for_the_original_fingerprint(self):
        self.run.side_effect = subprocess.TimeoutExpired("secret-message", 1.8)
        raw = wake(event("deadline"))
        with patch.object(reader.time, "monotonic", side_effect=[100, 100.01, 101.827]):
            self.assertEqual(reader.enrich(raw, 40, self.log), raw)
        self.log.assert_called_once_with("delivery.jsonl", action="context_fallback",
                                         reason="TimeoutExpired", context="preview",
                                         elapsed=1.827, event_id="deadline")

    def test_failed_diagnostics_do_not_block_wake_or_resurrect_superseded(self):
        self.log.side_effect = OSError("read-only log")
        raw = wake(event("changed"))
        self.run.return_value.stdout = '{"messages":["a","b"]}'
        result = reader.enrich(raw, 10, self.log)
        self.assertEqual(json.loads(result[len(reader.PREFIX):])[0]["context_source"], "fulltext")
        self.run.return_value.stdout = '{"obsolete":true}'
        self.assertIsNone(reader.enrich(raw, 10, self.log))
        self.run.return_value.stdout = '{"messages":[null]}'
        self.assertEqual(reader.enrich(raw, 10, self.log), raw)

    def test_busy_and_ambiguous_desktop_give_distinct_reasons(self):
        with patch.object(dispatch, "ui_lock", side_effect=TimeoutError):
            self.assertEqual(reader.read("g", "fp"), {"reason": "busy"})
        state = ({"g": {}}, {}, {"g": "group"})
        with patch.object(dispatch, "ui_lock", return_value=nullcontext()), \
                patch.object(dispatch, "transaction", return_value=nullcontext(state)), \
                patch.object(delivery, "validate"), \
                patch.object(reader, "visible_tail", return_value=["text"]), \
                patch.object(delivery, "check_row", side_effect=delivery.Rejected("missing_or_ambiguous_chat")):
            self.assertEqual(reader.read("g", "fp"), {"reason": "row_unverified"})


class ControlPathTests(unittest.TestCase):
    def test_common_control_ancestors_resolved_once_per_read(self):
        app, branch, leaf = Mock(), Mock(), Mock()
        app.get_child_at_index.return_value = branch
        branch.get_child_at_index.return_value = leaf
        controls = [Mock() for _ in reader.CONTROLS]
        leaf.get_child_at_index.side_effect = lambda i: controls[i]
        paths = {key: [5, 9, i] for i, key in enumerate(reader.CONTROLS)}
        for count in (1, 2):
            self.assertEqual([n for n, _, _ in reader._resolve(app, paths, Mock())], controls)
            self.assertEqual(app.get_child_at_index.call_count, count)
            self.assertEqual(branch.get_child_at_index.call_count, count)
            for node in controls:
                self.assertEqual(node.clear_cache.call_count, count)
        paths["input"] = [5, 9, True]
        with self.assertRaises(ValueError):
            reader._resolve(app, paths, Mock())

    def test_confirmed_other_chat_skips_walk_but_stale_paths_are_refreshed(self):
        ui = Mock()
        a, g = Mock(), Mock()
        ui._atspi.return_value = a, g
        ui._norm.side_effect = str.strip
        nodes = [(Mock(), "label", "other")] + [(Mock(), "", "")] * 3
        with patch.dict(sys.modules, {"wxcal": ui}), patch.object(dispatch, "load", return_value={}), \
                patch.object(reader, "_resolve", return_value=nodes):
            self.assertEqual(reader.visible_tail("expected"), [])
            ui._chat.assert_called_once_with(nodes, "other", a)
            ui._walk.assert_not_called()
            ui.recheck_chat.assert_not_called()
            ui._chat.side_effect = [ValueError("invalid path"), ValueError("wrong window")]
            with self.assertRaisesRegex(ValueError, "wrong window"):
                reader.visible_tail("expected")
            ui._walk.assert_called_once()
            self.assertEqual(ui._chat.call_args.args[1], "expected")


if __name__ == "__main__":
    unittest.main()
