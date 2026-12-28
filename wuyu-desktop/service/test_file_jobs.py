"""No network, desktop or user data. Replay the unread=2 incident with a fake clock."""
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import dispatch as d
import context_read
import delivery
import file_jobs as jobs
import persona
import poll
import turns

FILE="[文件] fixture.pdf"
BUBBLE="文件\nfixture.pdf\n66.1M"
ASK="帮我整理这份资料的重点"
CHAT="contact"


def row(text,n=0):
    return dict(unread=n,preview=text,tagged=False)


class FileJobs(unittest.TestCase):
    def setUp(self):
        home=tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.state=Path(home.name)
        self.cfg=self.state/"cfg"
        self.cfg.write_text(json.dumps(dict(roles={CHAT:"trusted","second":"ordinary"})))
        self.now=10000.
        self.rows={CHAT:row("old"),"second":row("old")}
        for mock in (patch.multiple(d,STATE=self.state,CFG=self.cfg,UI=str(self.state/"ui")),
                     patch.object(poll,"STATE",self.state),patch.object(poll,"sample",return_value=self.rows),
                     patch.object(time,"time",side_effect=lambda:self.now),
                     patch.object(delivery,"fresh",side_effect=lambda chat:self.rows[chat]),
                     patch.object(delivery.listener,"checked_text",side_effect=self.click)):
            self.addCleanup(mock.stop)
            mock.start()
        poll.tick(live=True)
        self.sent=[]

    def click(self,chat,text,guard):
        guard()
        self.sent.append((chat,text))
        return True,"sent"

    def state_of(self):
        return d.load("engine_state.json",{})[CHAT]

    def arrive(self,text,n=1):
        self.rows[CHAT]=row(text,n)
        poll.tick(live=True)

    def wake(self,rows=None):
        self.now+=.6
        raw=poll.tick(live=True)
        self.assertTrue(raw.startswith(context_read.PREFIX),raw)
        if rows:
            proc=subprocess.CompletedProcess([],0,stdout=json.dumps(dict(messages=rows)))
            with patch.object(context_read.subprocess,"run",return_value=proc):
                raw=context_read.enrich(raw,10,d.log)
        return json.loads(raw[len(context_read.PREFIX):])[0] if raw else None

    def issue(self):
        self.arrive(FILE,2)
        self.event=self.wake(["old",ASK,BUBBLE])
        self.start=self.event["file_task"]["start"]
        self.fp=self.start["fp"]

    def mark(self,stage,**kwargs):
        return jobs.update(dict(self.start,stage=stage,**kwargs))

    def test_text_then_file_fulltext_clock_and_separate_receipts(self):
        self.arrive(FILE,2)
        event=self.wake(["old","11:55",ASK,BUBBLE])
        self.assertEqual([m["text"] for m in event["thread_msgs"]],[ASK,FILE])
        self.assertEqual(persona.compact_event(event)["worker_path"],"file")
        self.assertEqual(event["trigger"]["text"],FILE)
        self.start=event["file_task"]["start"]
        fp=self.start["fp"]
        self.assertEqual(self.mark("start",ack=True)["ack"],"confirmed")
        self.assertNotIn(fp,self.state_of().get("receipts",[]))
        self.assertFalse(self.mark("start",ack=True)["ok"])
        self.assertEqual(len(self.sent),1)
        self.now+=181
        self.assertEqual(poll.tick(live=True),"SILENT no_change")
        self.assertTrue(self.mark("parse",done=2,total=10)["ok"])
        self.assertTrue(delivery.deliver(CHAT,"结果",fp,job_id=fp)["completed"])
        self.assertFalse(delivery.deliver(CHAT,"重复",fp,job_id=fp)["ok"])
        self.assertEqual(len(self.sent),2)
        self.assertFalse(self.state_of().get("file_jobs"))
        self.assertFalse(self.mark("heartbeat")["ok"])
        trace=(self.state/"worker.jsonl").read_text()
        for private in (ASK,"fixture.pdf","结果",CHAT):
            self.assertNotIn(private,trace)
        for step in ("queued","context_recovered","ack_confirmed","parse","result_confirmed"):
            self.assertIn(step,trace)

    def test_file_first_and_second_text_same_scan(self):
        self.arrive(ASK,2)
        event=self.wake(["old",BUBBLE,ASK])
        self.assertEqual([m["text"] for m in event["thread_msgs"]],[FILE,ASK])
        self.assertEqual(event["reply_mode"],"file")
        self.assertIn(event["trigger"]["fp"],self.state_of()["file_jobs"])

    def test_unread_recovery_no_guess_on_mismatch_or_quote(self):
        for rows in (["old",ASK,"文件\nother.pdf"],["old","引用 A 的消息：xxx",BUBBLE],[BUBBLE]):
            self.arrive(FILE,self.rows[CHAT]["unread"]+2)
            ev=self.wake(rows)
            self.assertEqual(len(ev["thread_msgs"]),1)
            self.assertNotIn("relay",ev)

    def test_current_stop_is_not_an_attachment_instruction(self):
        self.arrive(FILE,2)
        self.assertIsNone(self.wake(["old","别回复了",BUBBLE]))
        self.assertFalse(turns.outstanding(self.state_of()))

    def test_chat_is_independent_and_ordinary_deadline_still_applies(self):
        self.issue()
        self.arrive("现在几点了",3)
        ordinary=self.wake()
        self.assertEqual(ordinary["reply_mode"],"normal")
        self.assertFalse(delivery.deliver("second","结果",self.fp)["ok"])
        self.assertFalse(delivery.deliver(CHAT,"结果",self.fp,job_id="c"*32)["ok"])
        self.now+=181
        poll.tick(live=True)
        self.assertFalse(delivery.deliver(CHAT,"普通回复",ordinary["trigger"]["fp"])["ok"])
        self.assertTrue(self.mark("start")["ok"])
        self.assertTrue(delivery.deliver(CHAT,"长任务",self.fp)["ok"])
        self.assertEqual(self.sent,[(CHAT,"长任务")])

    def test_explicit_revision_replaces_fp_and_preserves_one_ack(self):
        self.issue()
        self.assertTrue(self.mark("start",ack=True)["ok"])
        self.arrive("重点分析第三章",3)
        newer=self.wake()
        self.assertEqual(newer["supersedes"],self.fp)
        self.assertEqual(newer["file_task"]["job_id"],self.fp)
        self.assertEqual(newer["file_task"]["ack"],"confirmed")
        self.assertFalse(self.mark("heartbeat")["ok"])
        self.assertFalse(delivery.deliver(CHAT,"过时答案",self.fp)["ok"])
        self.assertTrue(jobs.update(dict(newer["file_task"]["start"],ack=True))["ok"])
        self.assertEqual(len(self.sent),1)
        self.arrive("取消文件任务",4)
        self.assertFalse(self.state_of().get("file_jobs"))
        self.assertFalse(delivery.deliver(CHAT,"已停止",newer["trigger"]["fp"])["ok"])

    def test_stall_heartbeat_order_counters_and_hard_expiry(self):
        self.issue()
        self.now+=100
        poll.tick(live=True)
        info=poll.queue_status(CHAT)["pending"][0]["job"]
        self.assertEqual(info["stage"],"queued")
        self.assertTrue(info["stalled"])
        self.assertFalse(self.mark("heartbeat")["ok"])
        self.assertTrue(self.mark("start")["ok"])
        self.assertTrue(self.mark("analyze",done=1,total=7)["ok"])
        self.assertFalse(self.mark("parse")["ok"])
        self.assertFalse(self.mark("heartbeat",done=0,total=7)["ok"])
        self.assertFalse(self.mark("heartbeat",notes="private")["ok"])
        self.now+=1400
        self.assertEqual(self.mark("status")["expires_at"],10100.6+jobs.LEASE)
        for _ in range(4):
            self.assertTrue(self.mark("heartbeat")["ok"])
            self.now+=1400
        self.assertEqual(self.mark("status")["expires_at"],10000+jobs.MAX_LIFE)
        self.now=10000+jobs.MAX_LIFE
        self.assertEqual(self.mark("heartbeat")["result"],"expired")
        self.assertFalse(self.state_of().get("file_jobs"))

    def test_unknown_ack_does_not_duplicate_or_complete(self):
        self.issue()
        with patch.object(delivery.listener,"checked_text",return_value=(False,"unknown")) as send:
            self.assertEqual(self.mark("start",ack=True)["ack"],"unconfirmed")
            self.assertFalse(self.mark("start",ack=True)["ok"])
            send.assert_called_once()
        self.assertFalse(self.mark("failed",error="free text")["ok"])
        self.assertTrue(self.mark("failed",error="parse_failed")["ok"])
        self.assertFalse(self.mark("heartbeat")["ok"])
        self.assertFalse(delivery.deliver(CHAT,"late",self.fp)["ok"])

    def test_stop_before_click_and_role_change(self):
        self.issue()
        def cancel(chat,text,guard):
            self.rows[CHAT]=row("不要回复",3)
            return self.click(chat,text,guard)
        with patch.object(delivery.listener,"checked_text",side_effect=cancel):
            self.assertFalse(delivery.deliver(CHAT,"结果",self.fp)["ok"])
        self.assertEqual(self.sent,[])
        self.issue()
        self.cfg.write_text(json.dumps(dict(roles={CHAT:"owner"})))
        self.assertFalse(self.mark("start")["ok"])
        self.assertFalse(delivery.deliver(CHAT,"结果",self.fp)["ok"])
