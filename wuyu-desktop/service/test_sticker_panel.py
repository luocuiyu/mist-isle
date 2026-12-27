"""Replay WeChat sticker panel decisions without a display or a send."""
import unittest
from unittest.mock import Mock, patch

import dispatch  # sets up the desktop adapter path
import sticker_panel as ui


class Tile:
    """Tiny image stub for systems without the optional Pillow desktop package."""
    def __init__(self, pixel):
        self.pixel = pixel

    def resize(self, size):
        return self

    def tobytes(self):
        return bytes(self.pixel) * (24*24)


class PanelTests(unittest.TestCase):
    def setUp(self):
        self.tile = Tile((21,40,160))
        self.other = Tile((66,40,160))
        self.refs = [ui.signature(self.tile)]
        self.panel = ui.Panel("测试","收到")
        self.panel.ui = Mock()
        self.panel._check_chat = Mock()
        self.panel._check_query = Mock()
        self.panel._point = Mock()
        self.cells = {1:(100,120,72,72),2:(188,120,72,72)}
        self.panel._cells = Mock(return_value=self.cells)
        self.panel._grab = Mock(side_effect=lambda box: self.tile if box==self.cells[2] else self.other)
        self.before = (3, ["你好","11:00","@Muse 收到吗"])
        self.after = (2, ["11:01","动画表情 [收到]"])
        self.panel._tail = Mock(side_effect=[self.before,self.after])
        self.guard = Mock()
        self.claim = Mock()

    def test_clipped_cells_are_not_candidates(self):
        self.assertTrue(ui.inside((1,1,10,10),(1,1,10,10)))
        for rect in [(0,1,5,5),(1,1,0,10),(1,5,10,10),(4,1,10,10)]:
            self.assertFalse(ui.inside(rect,(1,1,10,10)))

    def test_reordered_results_follow_the_unique_image(self):
        self.assertEqual(self.panel._locate(1,self.refs),(2,self.cells[2]))
        self.panel._grab.side_effect = lambda b:self.tile
        with self.assertRaisesRegex(ui.StickerError,"ambiguous_tile"):
            self.panel._locate(3,self.refs)

    def test_missing_image_never_clicks_or_claims(self):
        self.panel._grab.side_effect=lambda b:self.other
        with patch.object(ui.time,"monotonic",side_effect=[0,2]):
            with self.assertRaisesRegex(ui.StickerError,"tile_changed"):
                self.panel.choose(1,self.refs,self.guard,self.claim)
        self.claim.assert_not_called()
        self.panel.ui._xdotool.assert_not_called()

    def test_panel_switch_after_claim_stops_before_click(self):
        self.claim.side_effect = lambda: setattr(self.panel._check_query, "side_effect",
                                                  ui.StickerError("popup_changed"))
        with self.assertRaisesRegex(ui.StickerError,"popup_changed"):
            self.panel.choose(1,self.refs,self.guard,self.claim)
        self.claim.assert_called_once()
        self.panel.ui._xdotool.assert_not_called()

    def test_real_caption_and_a_new_bubble_are_both_required(self):
        self.assertTrue(ui.new_sticker(self.before,self.after))
        self.assertTrue(ui.new_sticker(self.before,(4, ["动画表情"])))
        self.assertFalse(ui.new_sticker(self.after,self.after))
        self.assertFalse(ui.new_sticker(self.after,(3,self.after[1])))
        for bubble in ["图片","想要动画表情 [收到]","动画表情怎么发","[表情] 你好"]:
            self.assertFalse(ui.new_sticker(self.before,(4,[bubble])))

    @patch("delivery.fresh",return_value=dict(unread=0,preview="[动画表情] 收到"))
    @patch("time.sleep")
    def test_click_once_and_confirm(self, sleep, fresh):
        ok,_=self.panel.choose(1,self.refs,self.guard,self.claim)
        self.assertTrue(ok)
        self.claim.assert_called_once()
        self.panel.ui._xdotool.assert_called_once_with("click","1")
        self.panel._point.assert_called_with(self.cells[2])

    @patch("delivery.fresh",return_value=dict(unread=1,preview="甲: [动画表情] 收到"))
    @patch("time.sleep")
    def test_peer_sticker_does_not_confirm_or_repeat_click(self, sleep, fresh):
        self.panel._tail.side_effect = [self.before]+[self.after]*12
        ok,_=self.panel.choose(1,self.refs,self.guard,self.claim)
        self.assertFalse(ok)
        self.panel.ui._xdotool.assert_called_once_with("click","1")


if __name__ == "__main__":
    unittest.main()
