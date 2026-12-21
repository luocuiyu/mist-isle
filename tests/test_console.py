import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from mist_isle import settings, clients, update
from mist_isle.adapters.desktop import DesktopAdapter
from mist_isle.control import Console


class Standalone(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(settings, "HOME", Path(tmp.name) / "mist-isle")
        patch.start()
        self.addCleanup(patch.stop)
        self.data = settings.load()

    def test_empty_install(self):
        self.assertFalse(self.data["wechat"] or self.data["qq"])
        self.assertEqual((settings.HOME / "settings.json").stat().st_mode & 0o777, 0o600)
        self.assertNotIn("control", settings.public(self.data))

    def test_secrets(self):
        d = settings.change(self.data, "save", dict(key="example_secret", token="onebot_secret"))
        self.assertNotIn("_secret", json.dumps(settings.public(d)))
        self.assertEqual(settings.engine(d).api_key(), "example_secret")
        with self.assertRaises(ValueError):
            settings.change(d, "save", dict(base="https://example.com/v1"))

    def test_window_geometry_stays_with_selected_id(self):
        from mist_isle import wxcal
        with mock.patch.object(wxcal, "_xdotool", return_value=mock.Mock(stdout="11 12")), mock.patch.object(
            wxcal, "_geometry", side_effect=[(20, 30, 1000, 800), (900, 33, 100, 88)]
        ):
            self.assertEqual(wxcal.main_window(), ("11", 20, 30, 1000, 800))

    def test_native_route(self):
        p = dict(network="wechat", name="Demo", role="owner", peer="", index=-1)
        d = settings.change(self.data, "add", p)
        self.assertEqual(settings.engine(d)["wechat"]["direct"]["peer"], "Demo")
        with self.assertRaises(ValueError):
            settings.change(d, "add", p)
        with self.assertRaises(ValueError):
            settings.change(d, "save", dict(mode="bridge"))
        self.assertFalse(settings.change(d, "remove", dict(index=0))["contacts"])

    def test_qq_group(self):
        p = dict(network="qq", name="Demo", role="ordinary", peer="123", index=-1)
        d = settings.change(self.data, "add", p)
        self.assertEqual(settings.engine(d)["qq"]["group_ids"], ["123"])
        with self.assertRaises(ValueError):
            settings.change(d, "save", dict(ws="ws://example.com"))

    def test_only_whitelisted_changes(self):
        a = DesktopAdapter({"contacts": [dict(channel="wechat", id="a", name="Demo")]}, None)
        self.addCleanup(a.pool.shutdown)
        self.assertEqual(a.changes({"Demo": "old"}), [])
        self.assertEqual(a.changes({"Demo": "old", "Unknown": "message"}), [])
        self.assertEqual(a.changes({"Demo": "new"}), [("Demo", "new")])
        self.assertEqual(a.changes({"Demo": None}), [])
        self.assertEqual(a.changes({"Demo": "back"}), [])

    def test_detected_client_never_downloaded(self):
        with mock.patch.object(clients, "find", return_value="/opt/qq"), mock.patch.object(
            clients, "download"
        ) as dl:
            with self.assertRaises(ValueError):
                clients.perform("fetch", "qq")
            dl.assert_not_called()

    def test_download_rejects_external_host(self):
        with mock.patch.object(clients, "url", return_value="https://example.com/not-qq.deb"):
            with self.assertRaises(ValueError):
                clients.download("qq")

    def test_update_newer(self):
        name = "mist-isle_1.2.3_all.deb"
        with mock.patch.object(update.requests, "get") as req:
            req.return_value.json.return_value = dict(
                tag_name="v1.2.3", assets=[dict(name=name), dict(name=name + ".sig")]
            )
            self.assertTrue(update.check()["available"])
            req.return_value.json.return_value["assets"].pop()
            with self.assertRaises(ValueError):
                update.check()

    def test_update_reject_downgrade(self):
        for invalid in ("v0.1.1", "../0.4.1", "1.2.3-beta"):
            with self.assertRaises(ValueError):
                update.verify(None, None, invalid)

    def test_update_signature(self):
        tmp = settings.HOME
        private = tmp / "test.key"
        pub = tmp / "test.pub"
        pkg = tmp / "example.deb"
        sig = tmp / "example.sig"
        pkg.write_bytes(b"test bytes")
        subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", private], check=True)
        subprocess.run(["openssl", "pkey", "-in", private, "-pubout", "-out", pub], check=True)
        subprocess.run(
            ["openssl", "pkeyutl", "-rawin", "-sign", "-inkey", private, "-in", pkg, "-out", sig],
            check=True,
        )
        with mock.patch.object(update, "KEY", pub), mock.patch.object(
            subprocess, "check_output", side_effect=["mist-isle", "1.2.3", "all"]
        ):
            update.verify(pkg, sig, "v1.2.3")
            pkg.write_bytes(b"tampered")
            with self.assertRaises(ValueError):
                update.verify(pkg, sig, "v1.2.3")

    def test_disable_checks(self):
        with mock.patch.object(update, "check") as check:
            Console().call("auto", {"auto": False})
            Console().call("auto_check", {})
            check.assert_not_called()
