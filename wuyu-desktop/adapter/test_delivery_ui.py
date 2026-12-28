"""Replay slow Qt repaints and attachment evidence with no real desktop."""
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

import listener
import file_send


class Composer(unittest.TestCase):
    def setUp(self):
        self.ui,self.a,self.g = Mock(),Mock(),Mock()
        self.ui.CalibrateError = ValueError
        self.g.Error = RuntimeError
        self.ui._xdotool.return_value.stdout="main"
        self.editor,self.button=Mock(),Mock()
        self.target={"input":self.editor,"send":self.button}
        self.ui.recheck_chat.return_value=self.target
        self.button.get_state_set.return_value.contains.return_value=True
        self.value=""
        self.a.Text.get_text.side_effect=lambda *args:self.value
        def insert(node,value):
            self.value=value
            return True
        self.a.EditableText.set_text_contents.side_effect=insert
        self.guard=Mock()
        self.now=0
        def sleep(dt):
            self.now+=dt
            if self.now>.65 and self.ui._click.called and self.clear:
                self.value=""
        self.clear=True
        for p in (patch.object(listener.time,"sleep",side_effect=sleep),
                  patch.object(listener.time,"monotonic",side_effect=lambda:self.now)):
            p.start()
            self.addCleanup(p.stop)

    def send(self):
        opened=dict(geometry=["main"],target=self.target)
        return listener._compose_text(self.ui,self.a,self.g,opened,"chat","test",self.guard)

    def test_slow_clear_single_click_no_enter(self):
        self.assertTrue(self.send()[0])
        self.assertGreater(self.now,.6)
        self.ui._click.assert_called_once_with(self.button,self.a)
        self.assertTrue(all(c.args==("getactivewindow",) for c in self.ui._xdotool.call_args_list))

    def test_never_retry_uncertain_click(self):
        self.clear=False
        self.assertEqual(self.send(),(False,"composer_not_cleared"))
        self.ui._click.assert_called_once()
        self.assertEqual(self.value,"test")
        self.ui._click.side_effect=ValueError("lost")
        self.value=""
        self.assertEqual(self.send(),(False,"post_click_unverified"))
        self.assertEqual(self.ui._click.call_count,2)

    def test_draft_and_version_guards(self):
        self.value="\ufffc"
        with self.assertRaisesRegex(listener.TextBlocked,"draft_present"):
            self.send()
        self.a.EditableText.set_text_contents.assert_not_called()
        self.value=""
        self.guard.side_effect=[None,PermissionError("superseded")]
        with self.assertRaises(PermissionError):
            self.send()
        self.assertEqual(self.value,"")
        self.ui._click.assert_not_called()

    def test_never_clear_foreign_text_or_click_after_focus_change(self):
        def changed():
            if self.value:
                self.value="somebody else"
        self.guard.side_effect=changed
        with self.assertRaisesRegex(listener.TextBlocked,"draft_changed"):
            self.send()
        self.assertEqual(self.value,"somebody else")
        self.ui._xdotool.return_value.stdout="different"
        with self.assertRaisesRegex(listener.TextBlocked,"focus_lost"):
            self.send()
        self.ui._click.assert_not_called()

    def test_wait_for_disabled_button_then_clean_exact_draft(self):
        self.button.get_state_set.return_value.contains.return_value=False
        with self.assertRaisesRegex(listener.TextBlocked,"send_disabled"):
            self.send()
        self.assertEqual(self.value,"")
        self.ui._click.assert_not_called()


class FileChecks(unittest.TestCase):
    def test_exactly_one_local_uri(self):
        path=Path("/tmp/one two #中文.txt")
        valid=path.as_uri().encode()
        self.assertTrue(file_send._matches(valid,path))
        for raw in [b"",valid+b"\n"+valid,valid+b".bak",b"file://server/tmp/name",
                    b"\xff",b"https://example.org/tmp/a"]:
            self.assertFalse(file_send._matches(raw,path))

    def test_new_file_bubble_only(self):
        file="文件\nreport.pdf\n2KB"
        before=(5,["a","b","c",file])
        self.assertTrue(file_send._appended(before,(6,["b","c",file,file]),"report.pdf"))
        self.assertFalse(file_send._appended(before,before,"report.pdf"))
        self.assertFalse(file_send._appended(before,(6,["b","c",file,file]),"report"))
        self.assertFalse(file_send._appended(before,(6,["x","y","z",file]),"report.pdf"))
        self.assertFalse(file_send._appended(before,(6,["b","c",file,"report.pdf"]),"report.pdf"))
        self.assertTrue(file_send._appended((0,[]),(1,[file]),"report.pdf"))

    def test_tall_file_evicts_rows_and_inserts_time(self):
        before=(9,["10:13","文件\nfirst.txt","text","文件\nsecond.txt"])
        after=(8,["text","文件\nsecond.txt","10:19","文件\nthird.txt\n51B"])
        self.assertTrue(file_send._appended(before,after,"third.txt"))
        for value in ("插话","28:10","10:60",""):
            self.assertFalse(file_send._appended(before,(8,[*after[1][:2],value,after[1][-1]]),"third.txt"))
