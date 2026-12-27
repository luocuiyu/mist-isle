"""AI host adapter tests. No external connections."""
from contextlib import redirect_stdout
import base64
import io
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples"))
import sticker


class HostTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        home = patch.object(Path,"home",return_value=self.home)
        home.start()
        self.addCleanup(home.stop)
        remote = patch.object(subprocess,"run")
        self.run_remote = remote.start()
        self.addCleanup(remote.stop)

    def invoke(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            status = sticker.main(list(args))
        result = json.loads(output.getvalue())
        self.assertEqual(status, 0 if result["ok"] else 1)
        return result

    def test_local_sheet_only_and_safe_arguments(self):
        helper = self.home/"workspace/wuyu-service/vm_ssh.sh"
        helper.parent.mkdir(parents=True)
        helper.touch(mode=0o700)
        png = b"\x89PNG\r\n\x1a\nfixture"
        encoded = "data:image/png;base64,"+base64.b64encode(png).decode()
        data = dict(ok=True,preview_path="/vm/private.png",preview_data_url=encoded,
                    results=[dict(index=2,id="x-2")])
        self.run_remote.return_value = subprocess.CompletedProcess([],0,stdout=json.dumps(data))
        chat,query = "测试' $(false)", "收到; echo bad"
        result = self.invoke("search",chat,query,"--fp","abc","--limit","3")
        cmd = self.run_remote.call_args.args[0]
        self.assertEqual(cmd[0],str(helper))
        self.assertEqual(shlex.split(cmd[1])[-8:],
                         ["search-sticker",chat,query,"--fp","abc","--inline","--limit","3"])
        self.assertNotIn("preview_data_url",result)
        self.assertEqual(result["results"],data["results"])
        path=Path(result["preview_path"])
        self.assertEqual(path.read_bytes(),png)
        self.assertFalse(path.stat().st_mode & 0o077)

    def test_never_retry_on_indeterminate_send(self):
        self.run_remote.side_effect = subprocess.TimeoutExpired("ssh",35)
        result=self.invoke("send","测试","x-2","--fp","abc")
        self.assertFalse(result["ok"])
        self.assertIn("unconfirmed",result["result"])
        self.run_remote.assert_called_once()
        cmd=self.run_remote.call_args.args[0]
        self.assertEqual(cmd[0],"ssh")
        self.assertEqual(shlex.split(cmd[-1])[-5:],["send-sticker","测试","x-2","--fp","abc"])

    def test_send_needs_confirmed_receipt(self):
        self.run_remote.return_value = subprocess.CompletedProcess([],0,stdout='{"ok":true}')
        self.assertFalse(self.invoke("send","测试","x-2","--fp","abc")["ok"])
        self.run_remote.return_value.stdout='{"ok":true,"completed":true}'
        self.assertTrue(self.invoke("send","测试","x-2","--fp","abc")["completed"])

    def test_bad_preview_rejected(self):
        data=dict(ok=True,preview_data_url="data:image/png;base64,QUJD")
        self.run_remote.return_value = subprocess.CompletedProcess([],0,stdout=json.dumps(data))
        self.assertFalse(self.invoke("search","测试","点赞")["ok"])
        self.assertFalse(list(self.home.rglob("*.png")))
