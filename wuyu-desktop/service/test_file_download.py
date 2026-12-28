"""Exercise the VM RPC and host with synthetic desktop controls and private tmp dirs."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch,Mock

import dispatch as d
import delivery
import file_download as dl
import file_jobs as jobs
import file_receive as ui

EXAMPLE=Path(__file__).resolve().parents[1]/"examples"/"reply.py"
spec=importlib.util.spec_from_file_location("host_download",EXAMPLE)
host=importlib.util.module_from_spec(spec)
spec.loader.exec_module(host)

NAME="资料 01.pdf"
CHAT="Private Chat"
LABEL="文件\n"+NAME+"\n66.1M"
SIZE=round(66.1*1024**2)


class Transfer(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.state=self.root/"service/state"
        self.state.mkdir(parents=True)
        self.cfg=self.root/"config.json"
        self.cfg.write_text(json.dumps({"roles":{CHAT:"trusted"}}))
        self.row=dict(preview="[文件] "+NAME,unread=1,tagged=False)
        for mock in (patch.multiple(d,ROOT=self.root,STATE=self.state,CFG=self.cfg,UI=str(self.root/"ui")),
                     patch.dict(os.environ,HOME=str(self.root)),
                     patch.object(delivery,"fresh",side_effect=lambda chat:self.row.copy()),
                     patch.object(ui,"request",side_effect=self.save)):
            self.addCleanup(mock.stop)
            self.request=mock.start()
        with d.transaction() as (states,_,roles):
            st=states[CHAT]=dict(snapshot=dict(preview="old",unread=0,tagged=False))
            d.observe(st,CHAT,"trusted",self.row,time.time()-1)
            ev,=d.ready(states,roles,time.time(),{CHAT},live=True)
        self.start=ev["file_task"]["start"]
        self.args=ev["file_task"]["attachments"][0]["request"]
        self.fp=self.args["fp"]

    def save(self,chat,name,dest,guard,check_size,**kwargs):
        self.assertEqual((chat,name),(CHAT,NAME))
        self.assertNotIn(name,str(dest))
        check_size(LABEL)
        guard()
        with dest.open("xb") as f:
            f.write(b"%PDF-1.7\n")
            f.seek(SIZE-6)
            f.write(b"%%EOF\n")
        return "saving",LABEL

    def test_actual_size_and_sha_for_66_mib_no_real_media_or_ssh(self):
        self.assertEqual(dl.download(self.args)["result"],"not_started")
        self.assertTrue(jobs.update(self.start)["ok"])
        result=dl.download(self.args)
        self.assertTrue(result["ready"],result)
        path=Path(result["vm_path"])
        self.assertEqual(path.parent,self.root/"inbox"/self.fp)
        self.assertEqual(path.stat().st_mode & 0o777,0o600)
        self.assertEqual(path.stat().st_size,SIZE)
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),result["sha256"])
        second=dl.download(self.args)
        self.assertEqual(second["vm_path"],result["vm_path"])
        self.assertEqual(second["sha256"],result["sha256"])
        self.request.assert_called_once()
        info=jobs.update(dict(self.start,stage="status"))
        self.assertEqual(info["downloads"]["0"],dict(status="ready",bytes=SIZE))
        logs=(self.state/"worker.jsonl").read_text()
        self.assertIn("download_ready",logs)
        self.assertNotIn(NAME,logs)
        self.assertNotIn(CHAT,logs)
        self.assertNotIn(str(path),logs)

    def test_only_download_once_while_partial_bytes_exist(self):
        jobs.update(self.start)
        def partial(chat,name,dest,guard,check_size,**kw):
            guard()
            dest.write_bytes(b"%PDF-1.7\n")
            return "saving",LABEL
        self.request.side_effect=partial
        with patch.object(dl,"verify",side_effect=lambda p,b: (p.stat().st_size,None)):
            for _ in range(2):
                r=dl.download(self.args)
                self.assertEqual(r["result"],"saving")
                self.assertFalse(r["ready"])
                self.assertNotIn("vm_path",r)
        self.request.assert_called_once()
        path=next((self.root/"inbox"/self.fp).iterdir())
        self.assertIsNone(dl.verify(path,dl.bounds(LABEL),wait=0)[1])

    def test_disconnect_after_save_never_opens_picker_again(self):
        jobs.update(self.start)
        def interrupt(chat,name,dest,guard,check_size,**kw):
            kw["reserve"]("saving",LABEL)
            raise SystemExit()
        self.request.side_effect=interrupt
        with self.assertRaises(SystemExit):
            dl.download(self.args)
        with patch.object(dl,"verify",return_value=(100,None)):
            self.assertEqual(dl.download(self.args)["result"],"saving")
        self.request.assert_called_once()

    def test_lost_save_response_recovers_only_the_reserved_file(self):
        jobs.update(self.start)
        def lost_response(chat,name,dest,guard,check_size,**kw):
            kw["reserve"]("saving",LABEL)
            self.save(chat,name,dest,guard,check_size)
            raise ConnectionError("lost desktop connection")
        self.request.side_effect=lost_response
        first=dl.download(self.args)
        self.assertEqual(first["result"],"download_unconfirmed")
        self.assertNotIn("vm_path",first)
        self.assertEqual(jobs.update(dict(self.start,stage="status"))["downloads"]["0"]["status"],"saving")
        self.assertTrue(dl.download(self.args)["ready"])
        self.request.assert_called_once()
        self.cfg.write_text(json.dumps({"roles":{CHAT:"ordinary"}}))
        revoked=dl.download(self.args)
        self.assertFalse(revoked["ok"])
        self.assertNotIn("vm_path",revoked)
        self.request.assert_called_once()

    def test_chat_only_role_cannot_open_a_download(self):
        with d.transaction() as (states,_,roles):
            st=states["other"]=dict(snapshot=dict(preview="old",unread=0,tagged=False))
            d.observe(st,"other","ordinary",self.row,time.time()-1)
            event,=d.ready(states,dict(roles,other="ordinary"),time.time(),{"other"},live=True)
            self.assertNotIn("file_task",event)
            self.assertNotIn("--download",event["delivery"])
        self.request.assert_not_called()

    def test_busy_desktop_does_not_discard_request(self):
        jobs.update(self.start)
        self.request.side_effect=ui.Blocked("busy")
        self.assertEqual(dl.download(self.args)["result"],"busy")
        self.request.side_effect=[("wechat_downloading",LABEL)]
        self.assertEqual(dl.download(self.args)["result"],"wechat_downloading")

    def test_download_menu_then_save_without_duplicate_native_download(self):
        jobs.update(self.start)
        self.request.side_effect=[("wechat_downloading",LABEL),ui.Blocked("wechat_downloading")]
        self.assertEqual(dl.download(self.args)["result"],"wechat_downloading")
        self.assertEqual(dl.download(self.args)["result"],"wechat_downloading")
        self.assertFalse(self.request.call_args_list[0].kwargs["already_requested"])
        self.assertTrue(self.request.call_args_list[1].kwargs["already_requested"])

    def test_wrong_or_expired_job_no_desktop(self):
        jobs.update(self.start)
        for bad in (dict(index=True),dict(index=2),dict(fp="a"*32),dict(job_id="b"*32),
                    dict(chat="other"),dict(output="/tmp/anything"),dict(index=-1)):
            self.assertFalse(dl.download(dict(self.args,**bad))["ok"])
        with patch.object(time,"time",return_value=time.time()+jobs.LEASE+1):
            self.assertEqual(dl.download(self.args)["result"],"expired")
        self.request.assert_not_called()

    def test_stop_during_save_hides_path_and_does_not_reopen(self):
        jobs.update(self.start)
        def stop(chat,name,dest,guard,check_size,**kw):
            self.row.update(preview="不要回复",unread=2)
            guard()
            self.fail("withdrawn before save")
        self.request.side_effect=stop
        self.assertFalse(dl.download(self.args)["ok"])
        self.assertEqual(dl.download(self.args)["result"],"no_current_job")
        self.request.assert_called_once()

    def test_ui_lock_released_before_wait_and_revocation_before_result(self):
        jobs.update(self.start)
        def slow(dest,limits):
            with d.ui_lock(0):
                with d.transaction() as (states,_,roles):
                    d.cancel(states[CHAT],time.time(),"withdrawn",states[CHAT]["file_jobs"][self.fp])
            return 42,"0"*64
        with patch.object(dl,"verify",side_effect=slow):
            result=dl.download(self.args)
        self.assertFalse(result["ok"])
        self.assertNotIn("vm_path",result)

    def test_symlink_and_traversal_blocked(self):
        for name in ("../other","folder/name","..","a\\b","a\0.pdf","bad\nname","a…"):
            with self.assertRaises(ui.Blocked):
                dl.safe_name(name)
        self.assertEqual(dl.safe_name("unsafe.sh"),".bin")
        self.assertEqual(dl.safe_name("报告.PDF"),".pdf")
        with self.assertRaises(ui.Blocked):
            dl.bounds("文件\nz.zip\n1.1 GB")
        jobs.update(self.start)
        (self.root/"inbox").symlink_to(self.state)
        self.assertFalse(dl.download(self.args)["ok"])
        self.request.assert_not_called()
        link=self.root/"test.pdf"
        link.symlink_to(self.cfg)
        with self.assertRaises(ui.Blocked):
            dl.verify(link,(1,10240))

    def test_download_ssh_roundtrip_only_returns_matching_receipt(self):
        jobs.update(self.start)
        def rpc(cmd,**kw):
            self.assertIn("service/file_download.py",cmd[-1])
            self.assertNotIn(NAME,str(cmd))
            data=dl.download(json.loads(kw["input"]))
            return subprocess.CompletedProcess(cmd,0,stdout=json.dumps(data))
        with patch.object(host.subprocess,"run",side_effect=rpc),contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(host.download(self.args),0)
        result=json.loads(out.getvalue())
        self.assertTrue(result["ready"])
        records=(self.root/".wuyu/host_timing.jsonl").read_text()
        self.assertIn("download_return",records)
        self.assertNotIn(NAME,records)
        self.assertNotIn(result["vm_path"],records)
        for changes in (dict(event_id="e"*32),dict(index=4),dict(sha256="invalid"),
                        dict(vm_path="/tmp/anything"),dict(ready=False)):
            raw=json.dumps(dict(result,**changes))
            with patch.object(host.subprocess,"run",return_value=subprocess.CompletedProcess([],0,stdout=raw)),\
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertNotEqual(host.download(self.args),0)
                self.assertNotIn("vm_path",out.getvalue())


class NativeCard(unittest.TestCase):
    @staticmethod
    def view(*labels):
        items=[Mock() for _ in labels]
        for item,label in zip(items,labels):
            item.get_name.return_value=label
        view=Mock()
        view.get_child_count.return_value=len(items)
        view.get_child_at_index.side_effect=items.__getitem__
        return view

    def test_exact_name_not_last_card_or_plain_text(self):
        view=self.view("plain",LABEL,"文件\n另一个.pdf\n8M","图片")
        self.assertEqual(ui.select_card(view,NAME)[1],LABEL)
        for labels in ([LABEL,LABEL],[NAME],["图片\n"+NAME],[LABEL+"\n文件已过期"],[LABEL,"[文件] "+NAME]):
            with self.assertRaises(ui.Blocked):
                ui.select_card(self.view(*labels),NAME)

    def test_changed_list_is_rejected(self):
        view=self.view(LABEL)
        view.get_child_count.side_effect=[1,2]
        with self.assertRaises(ui.Blocked):
            ui.select_card(view,NAME)

    def test_native_menu_and_save_dialog_require_exact_field_and_current_chat(self):
        adapter=Mock()
        a,g=Mock(),Mock()
        adapter._atspi.return_value=a,g
        adapter._desktop_lock.return_value=contextlib.nullcontext()
        view=self.view(LABEL)
        target=dict(messages=view,input=Mock())
        adapter.open_chat.return_value=dict(target=target,geometry=("widget",))
        adapter.recheck_chat.return_value=target
        adapter._xdotool.return_value.stdout="widget"
        adapter._bounds.side_effect=lambda n,api: (0,0,800,500) if n is view else (0,100,750,100)
        button,dialog,cancel,save,edit=[Mock() for _ in range(5)]
        button.get_name.return_value="另存为…"
        dialog.get_name.return_value="保存文件"
        edit.get_interfaces.return_value=["EditableText"]
        adapter._walk.side_effect=[[],[(button,"menu item","")],[(dialog,"dialog","")],
                                   [(cancel,"push button","取消"),(save,"push button","保存"),(edit,"text","")]]
        value={edit:NAME,target["input"]:""}
        a.Text.get_text.side_effect=lambda n,*args:value[n]
        a.EditableText.set_text_contents.side_effect=lambda n,s:value.update({n:s}) or True
        a.Action.get_n_actions.return_value=1
        a.Action.get_action_name.return_value="Press"
        calls=[]
        a.Action.do_action.side_effect=lambda n,i:calls.append(n) or True
        with tempfile.TemporaryDirectory() as root,patch.dict(sys.modules,wxcal=adapter),\
                patch.object(ui.listener,"_ensure_env"),patch.object(ui.listener,"_calibrated_click") as click:
            path=Path(root)/"result.pdf"
            result=ui.request(CHAT,NAME,path,Mock(),Mock(),reserve=lambda action,label:calls.append(action))
            self.assertEqual(result,("saving",LABEL))
            self.assertEqual(calls,[button,"saving",save])
            self.assertEqual(value[edit],str(path))
            click.assert_called_once_with(165,150,button=3)
            self.assertEqual(value[target["input"]],"")
            self.assertTrue(all(call.args[0]=="getactivewindow" for call in adapter._xdotool.call_args_list))

    def test_other_file_in_dialog_refused_without_typing(self):
        adapter,a,dlg,cancel,edit,save=[Mock() for _ in range(6)]
        dlg.get_name.return_value="另存为"
        adapter._walk.side_effect=[[(dlg,"dialog","")],
                                   [(cancel,"push button","取消"),(save,"push button","保存"),(edit,"text","")]]
        edit.get_interfaces.return_value=["EditableText"]
        a.Text.get_text.return_value="另一个.pdf"
        with self.assertRaisesRegex(ui.Blocked,"filename_mismatch"):
            ui._dialog(adapter,Mock(),a,Mock(),NAME,Path("unused"),Mock())
        a.EditableText.set_text_contents.assert_not_called()
