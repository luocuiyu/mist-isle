"""Exercise the real choice store and event checks without Qt, PIL or WeChat."""
import base64
from contextlib import ExitStack, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import dispatch as d
import delivery
import stickers


class StickerChoices(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        cfg = self.home / "config.json"
        cfg.write_text(json.dumps({"groups": {"测试": "group", "另一个群": "group"}}))
        stack.enter_context(patch.multiple(d, STATE=self.home, CFG=cfg, UI=str(self.home/"ui")))
        self.now = stack.enter_context(patch("time.time", return_value=10000))
        self.row = dict(preview="甲: @Muse 收到吗", unread=1, tagged=True)
        stack.enter_context(patch.object(delivery, "fresh", return_value=self.row))
        self.driver = stack.enter_context(patch("sticker_panel.Panel"))
        self.panel = self.driver.return_value.__enter__.return_value
        self.panel.preview.return_value = ({3: ["third"], 1: ["first"]}, b"preview")
        self.fp = "current"
        pending = dict(role="group", created=9998, issued=9999, event_id=self.fp)
        d.save("engine_state.json", {"测试": dict(snapshot=self.row, pending=pending)})

    def choice(self):
        result = stickers.search("测试", "收到", self.fp)
        self.assertTrue(result["sendable"])
        self.assertEqual([item["index"] for item in result["results"]], [1, 3])
        return result["results"][1]["id"]

    def test_keyword_and_limits_checked_before_ui(self):
        self.assertEqual(stickers.keyword("  收到 👍  "), "收到 👍")
        for query in ("", "   ", "啊"*25, "取消\n发送", "收到\t", "a\u200bb"):
            with self.subTest(query=query), self.assertRaisesRegex(stickers.StickerError, "invalid_keyword"):
                stickers.search("测试", query)
        for limit in (0, 16):
            with self.assertRaisesRegex(stickers.StickerError, "invalid_limit"):
                stickers.search("测试", "收到", limit=limit)
        with self.assertRaisesRegex(stickers.StickerError, "not_allowed"):
            stickers.search("未授权", "收到")
        with self.assertRaises(delivery.Rejected):
            stickers.search("测试", "收到", "stale")
        self.driver.assert_not_called()

    def test_inline_preview_cannot_be_reused_for_a_reply(self):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = stickers.cli("search-sticker", ["测试", "收到", "--inline", "--limit", "3"])
        self.assertEqual(rc, 0)
        data = json.loads(out.getvalue())
        self.assertFalse(data["sendable"])
        self.panel.preview.assert_called_once_with(3)
        path = Path(data["preview_path"])
        self.assertEqual(path.read_bytes(), b"preview")
        self.assertFalse(path.stat().st_mode & 0o077)
        self.assertEqual(data["preview_data_url"], "data:image/png;base64," +
                         base64.b64encode(path.read_bytes()).decode())
        with self.assertRaisesRegex(stickers.StickerError, "choice_unavailable"):
            stickers.send("测试", data["results"][0]["id"], self.fp, Mock(), Mock())
        self.panel.choose.assert_not_called()

    def test_only_the_selected_candidate_is_forwarded(self):
        token = self.choice()
        self.panel.choose.return_value = (False, "unconfirmed")
        self.assertEqual(stickers.send("测试", token, self.fp, Mock(), Mock()),
                         (False, "unconfirmed"))
        self.assertEqual(self.panel.choose.call_args.args[:2], (3, ["third"]))
        self.driver.assert_called_with("测试", "收到")

    def test_token_is_bound_to_chat_version_and_visible_indices(self):
        token = self.choice()
        key = token.split("-")[0]
        self.driver.reset_mock()
        for chat, fp in [("另一个群", self.fp), ("测试", "next")]:
            with self.assertRaisesRegex(stickers.StickerError, "choice_not_for_event"):
                stickers.send(chat, token, fp, Mock(), Mock())
        for bad in ("../"+token, "/"+token, token+"\n", key+"-0", key+"-2", key+"-16"):
            with self.assertRaisesRegex(stickers.StickerError, "invalid_choice"):
                stickers.send("测试", bad, self.fp, Mock(), Mock())
        self.driver.assert_not_called()

    def test_expiry_never_exceeds_event_or_ticket_lifetime(self):
        token = self.choice()
        self.now.return_value += stickers.TTL
        with self.assertRaisesRegex(stickers.StickerError, "choice_expired"):
            stickers.send("测试", token, self.fp, Mock(), Mock())
        data = stickers.search("测试", "收到", self.fp)
        self.assertEqual(data["expires_at"], 9998+d.MAX_AGE)

    def test_expired_while_finding_the_tile_never_claims(self):
        token = self.choice()
        claim = Mock()

        def delayed(index, refs, guard, commit):
            guard()
            self.now.return_value += stickers.TTL
            commit()

        self.panel.choose.side_effect = delayed
        with self.assertRaisesRegex(stickers.StickerError, "choice_expired"):
            stickers.send("测试", token, self.fp, Mock(), claim)
        claim.assert_not_called()

    def test_superseded_during_search_cannot_publish_a_ticket(self):
        with patch.object(delivery, "check_row", side_effect=[self.fp, delivery.Rejected("superseded")]):
            with self.assertRaisesRegex(delivery.Rejected, "superseded"):
                stickers.search("测试", "收到", self.fp)
        self.assertFalse(list((self.home / "stickers").glob("*")))

    def test_failed_search_is_reported_without_a_receipt(self):
        self.panel.preview.side_effect = stickers.StickerError("no_stable_results")
        out = io.StringIO()
        with redirect_stdout(out):
            rc = stickers.cli("search-sticker", ["测试", "收到", "--fp", self.fp])
        self.assertEqual(rc, 1)
        data = json.loads(out.getvalue())
        self.assertFalse(data["ok"])
        self.assertFalse(data["completed"])
        self.assertEqual(data["result"], "no_stable_results")
        self.assertTrue(data["fallback_allowed"])
        state = d.load("engine_state.json", {})["测试"]
        self.assertEqual(state["pending"]["event_id"], self.fp)
        self.assertNotIn("receipts", state)

    def test_disabled_event_cannot_open_search(self):
        with d.transaction() as (states,_,_):
            states["测试"]["pending"]["sticker_mode"] = "off"
        with self.assertRaisesRegex(delivery.Rejected,"sticker_disabled"):
            stickers.search("测试","收到",self.fp)
        self.driver.assert_not_called()


if __name__ == "__main__":
    unittest.main()
