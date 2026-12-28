"""Replay the bare @ timeout and racing delivery paths without a desktop."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import dispatch as d
import delivery
import poll
import poll_loop


def row(text, unread=1):
    return dict(preview=text,unread=unread,tagged="@Muse" in text)


class TimingTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state=Path(tmp.name)
        self.cfg=self.state/"cfg"
        self.configure(["g"])
        self.rows={"g":row("old",0)}
        self.now=10000.
        def start(p):
            self.addCleanup(p.stop)
            return p.start()
        start(patch.multiple(d,STATE=self.state,CFG=self.cfg,UI=str(self.state/"ui")))
        start(patch.multiple(poll,STATE=self.state,_ACK_CHILD=None))
        start(patch.object(poll,"sample",return_value=self.rows))
        start(patch.object(delivery,"fresh",side_effect=lambda c:self.rows[c]))
        start(patch("time.time",side_effect=lambda:self.now))
        self.launch=start(patch.object(poll,"launch_ack"))
        self.tail=start(patch.object(d.context_read,"visible_tail",return_value=["@Muse"]))
        self.clicked=start(patch.object(delivery.group_reply,"send",side_effect=self.click))
        self.tick(0)

    def configure(self,groups):
        self.cfg.write_text(json.dumps(dict(groups={"g":"group"},quick_ack_groups=groups)))

    def click(self,chat,target,body,guard):
        guard()
        return True,"sent"

    def tick(self,t,*,live=True):
        self.now=10000+t
        return poll.tick(live=live)

    def issue(self,text="@Muse",live=True):
        self.rows["g"]=row("甲: "+text)
        self.tick(0,live=live)
        out=self.tick(1.505,live=live)
        self.assertTrue(out.startswith(d.context_read.PREFIX))
        self.event=json.loads(out[len(d.context_read.PREFIX):])[0]
        self.fp=self.event["trigger"]["fp"]
        self.now=10002.442
        poll_loop.record_wake(out,d.log)

    def actions(self):
        return [json.loads(line)["action"] for line in
                (self.state/"delivery.jsonl").read_text().splitlines()]

    def test_164_second_delay_only_one_click_and_followup_still_possible(self):
        self.issue()
        self.assertEqual(self.event["reply_mode"],"ping")
        self.tick(6.95)
        self.launch.assert_not_called()
        self.tick(7.1)
        self.tick(7.4)
        self.launch.assert_called_once_with(self.fp)
        poll.ack_ping(self.fp)
        self.clicked.assert_called_once()
        self.assertEqual(d.context_read.read("g",self.fp),{"obsolete":True})
        self.assertEqual(self.clicked.call_args.args[:3],("g","甲","在呢"))
        self.tail.assert_called_once_with("g",6)
        self.rows["g"]=row("甲: 明天几点开会？",2)
        self.tick(9)
        self.assertIn("WAKE",self.tick(10))
        self.assertEqual(poll.queue_status("g")["pending"][0]["thread_id"],self.event["thread_id"])
        self.tick(166.89)
        late=delivery.deliver("g","旧回复",self.fp)
        self.assertFalse(late["ok"] or late["completed"] or late["retry_allowed"])
        self.assertEqual(late["result"],"already_confirmed")
        self.assertTrue(late["already_completed"])
        receipt=next(r for r in poll.queue_status("g")["recent"] if r["event_id"]==self.fp)
        self.assertEqual((receipt["action"],receipt["source"]),("confirmed","local_ping"))
        self.assertEqual(self.actions().count("confirmed"),1)
        self.assertEqual(self.clicked.call_count,1)

    def test_cloud_wins_before_local_process_starts(self):
        self.issue()
        self.tick(7.2)
        self.assertTrue(delivery.deliver("g","在",self.fp)["ok"])
        poll.ack_ping(self.fp)
        self.clicked.assert_called_once()
        self.tail.assert_not_called()

    def test_old_receipt_is_not_confused_with_another_person_or_expiry(self):
        self.issue()
        self.tick(7.1)
        poll.ack_ping(self.fp)
        self.rows["g"]=row("乙: @Muse 明天几点集合？",2)
        self.tick(14)
        other=json.loads(self.tick(15)[len(d.context_read.PREFIX):])[0]["trigger"]["fp"]
        self.assertEqual(delivery.deliver("g","迟到",self.fp)["result"],"already_confirmed")
        self.assertEqual(poll.queue_status("g")["pending"][0]["event_id"],other)
        self.tick(142)
        self.assertEqual(poll.queue_status("g")["pending"][0]["event_id"],other)
        self.tick(14+d.MAX_AGE)
        self.assertEqual(delivery.deliver("g","过期",other)["result"],"no_current_event")
        self.clicked.assert_called_once()

    def test_photo_then_question_invalidates_scheduled_ack(self):
        self.issue()
        self.tick(7)
        self.rows["g"]=row("甲: [图片]",2)
        poll.ack_ping(self.fp)
        self.clicked.assert_not_called()
        self.rows["g"]=row("甲: 这张照片好看吗",3)
        self.tick(8)
        follow=json.loads(self.tick(8.5)[len(d.context_read.PREFIX):])[0]
        self.assertEqual(follow["reply_input"]["action"],"clarify")
        self.assertEqual(follow["reply_mode"],"normal")

    def test_conversation_advances_before_click(self):
        self.issue()
        self.tick(7)
        def changed(chat,target,body,guard):
            self.rows["g"]=row("乙: 换了话题",2)
            guard()
            self.fail("stale ping sent")
        self.clicked.side_effect=changed
        poll.ack_ping(self.fp)
        self.assertIn("ack_skipped",self.actions())
        self.assertNotIn("confirmed",self.actions())
        self.assertTrue(poll.queue_status("g")["pending"])
        self.tick(31)
        self.assertFalse(poll.queue_status("g")["pending"])

    def test_missing_or_different_tail_does_not_consume_worker_reply(self):
        self.issue()
        self.tick(7)
        self.tail.return_value=["@Muse","别回复了"]
        poll.ack_ping(self.fp)
        self.clicked.assert_not_called()
        self.assertNotIn("sending",self.actions())
        self.assertEqual(poll.queue_status("g")["pending"][0]["status"],"issued")
        self.tick(9)
        self.assertEqual(self.launch.call_count,1)

    def test_disable_after_scheduling(self):
        self.issue()
        self.tick(7)
        self.configure([])
        poll.ack_ping(self.fp)
        self.clicked.assert_not_called()

    def test_manual_probe_never_schedules(self):
        self.issue(live=False)
        self.tick(7)
        self.launch.assert_not_called()

    def test_missed_window_never_schedules_a_late_local_reply(self):
        self.issue()
        self.tick(17)
        self.launch.assert_not_called()

    def test_private_burst_replays_observed_arrivals_without_delaying_other_chats(self):
        self.cfg.write_text(json.dumps(dict(roles={"g":"trusted","b":"ordinary"})))
        self.rows["b"]=row("old",0)
        arrivals = [0,5.406,11.607,20.677,23.475]
        seen, wakes, other = 0, [], []
        for i in range(121):
            now = i*.25
            if seen<len(arrivals) and now>=arrivals[seen]:
                seen+=1
                self.rows["g"]=row("part"+str(seen),seen)
            if now==6:
                self.rows["b"]=row("first")
            raw = self.tick(now)
            if raw.startswith(d.context_read.PREFIX):
                for event in json.loads(raw[len(d.context_read.PREFIX):]):
                    (wakes if event["chat"]=="g" else other).append((now,event))
        self.assertEqual([t for t,_ in other],[6.5])
        self.assertEqual(wakes[0][0],.5)
        self.assertLessEqual(len(wakes),3)
        self.assertLessEqual(wakes[-1][0],27)
        self.assertEqual([m["text"] for m in wakes[-1][1]["thread_msgs"]],
                         ["part"+str(i) for i in range(1,6)])
        for (_,older),(_,newer) in zip(wakes,wakes[1:]):
            self.assertEqual(older["trigger"]["fp"],newer["supersedes"])

    def test_fallback_race_drops_unsent_wake_and_preserves_followup(self):
        self.cfg.write_text(json.dumps(dict(roles={"g":"owner"})))
        self.rows["g"]=row("first")
        self.tick(0)
        raw=self.tick(.5)
        self.rows["g"]=row("second",2)
        self.now=10003.6
        self.assertFalse(poll.still_current(raw))
        event,=json.loads(self.tick(4)[len(d.context_read.PREFIX):])
        self.assertEqual([m["text"] for m in event["thread_msgs"]],["first","second"])
        self.assertFalse(event["supersedes"])
        self.assertTrue(poll.still_current(d.context_read.PREFIX+json.dumps([event])))

    def test_stale_submit_releases_only_the_replacement_and_never_clicks(self):
        self.cfg.write_text(json.dumps(dict(roles={"g":"trusted"})))
        self.rows["g"]=row("first")
        self.tick(0)
        old,=json.loads(self.tick(.5)[len(d.context_read.PREFIX):])
        self.rows["g"]=row("second",2)
        self.tick(5)
        self.assertIn("SILENT",self.tick(5.5))
        with patch.object(delivery.listener,"checked_text") as send:
            result=delivery.deliver("g","old reply",old["trigger"]["fp"])
            self.assertEqual(result["result"],"superseded")
            send.assert_not_called()
        self.assertIn("WAKE",self.tick(5.75))
        self.assertIn("SILENT",self.tick(6.5))

    def test_slow_private_worker_does_not_mark_next_revision_slow(self):
        self.cfg.write_text(json.dumps(dict(roles={"g":"owner"})))
        self.rows["g"]=row("第一条")
        self.tick(0)
        self.tick(1)
        self.tick(22)
        self.assertTrue(poll.queue_status("g")["pending"][0]["slow"])
        self.rows["g"]=row("下一条",2)
        self.tick(23)
        self.tick(24)
        self.assertFalse(poll.queue_status("g")["pending"][0]["slow"])
        self.tick(45)
        self.assertEqual(self.actions().count("waiting_for_send"),2)

    def test_stop_during_local_send_and_duplicate_launch(self):
        self.issue()
        self.tick(7.2)
        self.rows["g"]=row("甲: 不要回复",2)
        poll.ack_ping(self.fp)
        poll.ack_ping(self.fp)
        self.clicked.assert_not_called()
        self.assertFalse(poll.queue_status("g")["pending"])

    def test_greeting_is_a_worker_hint_only(self):
        self.issue("@Muse 你好呀")
        self.assertEqual(self.event["reply_mode"],"greeting")
        self.tick(8)
        self.launch.assert_not_called()

    def test_slow_flag_is_once_per_version_and_preserves_question(self):
        self.issue("@Muse 今天的集合地点是哪里？")
        self.assertEqual(self.event["reply_mode"],"normal")
        self.rows["g"]=row("乙: 插话",2)
        for age in (7,12,23,30,50,100):
            self.tick(age)
        self.launch.assert_not_called()
        self.assertEqual(self.actions().count("waiting_for_send"),1)
        self.assertIn("wake_emitted",self.actions())
        self.assertTrue(poll.queue_status("g")["pending"][0]["slow"])
        self.assertTrue(delivery.deliver("g","东门",self.fp)["ok"])
        self.assertIn("send_request",self.actions())

    def test_no_opt_in_preserves_original_timeout_without_retry(self):
        self.configure([])
        self.issue()
        self.tick(7.1)
        self.tick(d.MAX_AGE-.1)
        self.assertTrue(poll.queue_status("g")["pending"])
        self.tick(d.MAX_AGE+.3)
        self.launch.assert_not_called()
        self.assertFalse(delivery.deliver("g","在",self.fp)["ok"])
        self.clicked.assert_not_called()
        self.assertEqual(poll.queue_status("g")["recent"][-1]["reason"],"expired")
