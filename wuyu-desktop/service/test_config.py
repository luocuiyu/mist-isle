"""Test public configuration without network or desktop access."""
import unittest
import group_trigger as engine


class ConfigTests(unittest.TestCase):
    def tearDown(self):
        engine.configure()

    def test_literal_nickname(self):
        engine.configure("小助手.1")
        self.assertTrue(engine.mention("@小助手.1 你好"))
        self.assertFalse(engine.mention("@小助手X1 你好"))
        self.assertFalse(engine.mention("@Muse 你好"))
        self.assertTrue(engine.PAT.search("“甲” 拍了拍 “小助手.1”"))

    def test_owner_only(self):
        engine.configure("小助手", "甲")
        state = {"snapshot": dict(preview="", unread=0, tagged=False)}
        def step(person, n):
            row = dict(preview=person+": 小助手，早", unread=n, tagged=False)
            return engine.scan(state, "测试", row, n, lambda _: [])["triggered"]
        self.assertFalse(step("乙", 1))
        self.assertTrue(step("甲", 2))

    def test_empty_name(self):
        with self.assertRaises(ValueError):
            engine.configure("  ")
