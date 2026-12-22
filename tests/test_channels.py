import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mist_isle import clients, gateway, settings
from mist_isle.adapters import desktop
from mist_isle.adapters.qq import QQAdapter


class DesktopTests(unittest.TestCase):
    def test_badge_not_body(self):
        text = desktop.preview_text(["[1条] ", "/ping", "09:16"])
        self.assertEqual(text, "/ping")
        self.assertTrue(desktop.matches("[2条] 阿明： 你好", "你好"))
        self.assertFalse(desktop.matches("昨天", "今天"))

    def test_focus_clearing_unread_count_is_not_another_message(self):
        route = dict(name="A", id="1", channel="wechat", role="owner")
        adapter = desktop.DesktopAdapter({"contacts": [route]}, None)
        self.addCleanup(adapter.pool.shutdown)
        self.assertEqual(adapter.changes({"A": "old"}), [])
        for lines, n in ((["[1条]", "new"], 1), (["new"], 0)):
            self.assertEqual(len(adapter.changes({"A": desktop.preview_text(lines)})), n)

    def test_exact_group_alias(self):
        self.assertTrue(desktop.mentions("小明：@小鱼\u2005你好", "小鱼"))
        self.assertFalse(desktop.mentions("@小鱼干 你好", "小鱼"))
        self.assertFalse(desktop.mentions("@ 你好", ""))

    def test_skip_outbound_or_stale_text(self):
        with mock.patch.object(desktop.ui, "_desktop_lock"), mock.patch.object(
            desktop.ui, "_atspi", return_value=(None, None)
        ), mock.patch.object(desktop.ui, "open_chat"), mock.patch.object(
            desktop, "latest", side_effect=[("out", "a", ()), ("in", "b", ()), ("in", "a", ())]
        ):
            self.assertEqual([desktop.read_new("A", "a") for _ in range(3)], ["", "", "a"])


class OneBotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        cfg = dict(groups_enabled=True, group_ids=["22", "23"], private_qq=["33"])
        self.bot = QQAdapter(cfg, self.events.append, "11")
        self.event = dict(
            post_type="message",
            self_id=99,
            user_id=11,
            message_type="private",
            message_id=100,
            message=[dict(type="text", data=dict(text="/ping"))],
        )

    def test_private_roles_and_replay(self):
        for uid in [11, 11, 33, 99, 44]:
            self.bot._on_event(dict(self.event, user_id=uid))
        self.assertEqual(
            [(x.role, x.text) for x in self.events], [("owner", "/ping"), ("chat", "/ping")]
        )

    async def test_group_reply_must_reference_bot_in_same_group(self):
        self.bot.self_id = "99"
        self.bot.call = mock.AsyncMock(return_value={"message_id": 77})
        await self.bot.send_text("group", "22", "test")
        for group, mid in [(22, 78), (23, 77), (22, 77)]:
            self.bot._on_event(
                dict(
                    self.event,
                    group_id=group,
                    message_type="group",
                    message=[dict(type="reply", data=dict(id=mid)), *self.event["message"]],
                )
            )
        self.assertEqual(len(self.events), 1)
        self.assertTrue(self.events[0].quoted_bot and self.events[0].addressed)

    def test_heartbeat_required_for_online(self):
        self.bot.ws = object()
        self.bot._presence(dict(meta_event_type="lifecycle", self_id=99))
        self.assertFalse(self.bot.online)
        for state in (True, False):
            self.bot._presence(dict(meta_event_type="heartbeat", status=dict(online=state)))
            self.assertEqual(self.bot.online, state)

    async def test_missing_receipt(self):
        self.bot.call = mock.AsyncMock(return_value={})
        with self.assertRaises(ValueError):
            await self.bot.send_text("direct", "11", "test")


class InstallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patch = mock.patch.object(settings, "HOME", self.root / "data")
        patch.start()
        self.addCleanup(patch.stop)

    def test_local_only_profile_and_secrets(self):
        path = self.root / "onebot11.json"
        web = dict(host="127.0.0.1", port=6099, token="private_key")
        (self.root / "webui.json").write_text(json.dumps(web))
        for host in ("0.0.0.0", "127.0.0.1"):
            server = dict(host=host, port=3010, token="private_token", enable=True)
            path.write_text(json.dumps(dict(network=dict(websocketServers=[server]))))
            if host == "0.0.0.0":
                with self.assertRaises(ValueError):
                    gateway.profile(path)
                continue
            cfg = settings.change(settings.load(), "save", gateway.profile(path))
            self.assertEqual(cfg["ws"], "ws://127.0.0.1:3010")
            self.assertEqual(cfg["webui_key"], "private_key")
            self.assertNotIn("private_", json.dumps(settings.public(cfg)))

    def test_qr_memory_only(self):
        with self.assertRaises(ValueError):
            gateway.image("https://example.org/login")
        self.assertTrue(gateway.image("https://qq.com/test").startswith("data:image/png;base64,iVBOR"))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_local_package(self):
        src = self.root / "pkg"
        (src / "DEBIAN").mkdir(parents=True)
        arch = subprocess.check_output(["dpkg", "--print-architecture"], text=True).strip()
        (src / "DEBIAN/control").write_text(
            f"Package: linuxqq\nVersion: 1\nArchitecture: {arch}\nMaintainer: Test\nDescription: Test\n"
        )
        deb = self.root / "test.deb"
        subprocess.run(["dpkg-deb", "--build", src, deb], check=True, capture_output=True)
        with mock.patch.object(clients, "url", side_effect=AssertionError):
            self.assertEqual(clients.download("qq", deb).read_bytes(), deb.read_bytes())
            with self.assertRaises(ValueError):
                clients.download("wechat", deb)
            deb.write_bytes(deb.read_bytes()[:-20])
            with self.assertRaises(subprocess.CalledProcessError):
                clients.download("qq", deb)
