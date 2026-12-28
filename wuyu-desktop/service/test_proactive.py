"""Owner-authorized text delivery to listed chats, without a desktop."""
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import dispatch as d
import delivery
import proactive
import poll
import relay

OWNER = "owner1"
GROUP = "g1"
AUTH = "a" * 32


class ProactiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.cfg = self.state / "cfg"
        self.cfg.write_text(json.dumps(dict(
            account="Muse", owner=OWNER, owner_proactive=True,
            roles={OWNER: "owner"}, groups={GROUP: "group"})))
        now = time.time()
        self.instruction = "去g1群发：晚安"
        self.owner_row = dict(preview=self.instruction, unread=0, tagged=False)
        states = {
            OWNER: {"snapshot": self.owner_row.copy(),
                    "pending": dict(event_id=AUTH, role="owner", sender=OWNER,
                                    issued=now, created=now,
                                    message_time_bound=now, channel="A",
                                    trigger=dict(text=self.instruction))},
            GROUP: {"snapshot": dict(preview="old", unread=0, tagged=False),
                    "scanned_at": now},
        }
        (self.state / "engine_state.json").write_text(json.dumps(states))
        for p in [patch.multiple(d, STATE=self.state, CFG=self.cfg,
                                 UI=str(self.state / "ui")),
                  patch.object(delivery, "fresh",
                               side_effect=lambda chat: self.owner_row.copy() if chat==OWNER else
                               dict(preview="old", unread=0, tagged=False)),
                  patch.object(d.context_read, "visible_tail", side_effect=lambda *a,**kw:[self.instruction]),
                  patch.object(delivery.listener, "checked_text",
                               side_effect=self.click)]:
            self.addCleanup(p.stop)
            p.start()
        self.sent = []

    def click(self, chat, text, guard):
        guard()
        self.sent.append((chat, text))
        return True, "sent"

    def test_owner_auth_sends_and_dedupes(self):
        reply = delivery.deliver_proactive(GROUP, "晚安", auth_fp=AUTH)
        self.assertTrue(reply["ok"] and reply["completed"] and reply["proactive"])
        self.assertEqual(self.sent, [(GROUP, "晚安")])
        again = delivery.deliver_proactive(GROUP, "晚安", auth_fp=AUTH)
        self.assertFalse(again["ok"])
        self.assertEqual(again["result"], "already_confirmed")
        self.assertEqual(len(self.sent), 1)

    def test_host_authorized_sends(self):
        args = dict(owner_authorized=True,host_instruction="在g1群说：通知")
        self.assertEqual(delivery.deliver_proactive(GROUP,"通知",**args)["result"],"host_proactive_disabled")
        self.cfg.write_text(json.dumps(dict(json.loads(self.cfg.read_text()),owner_host_proactive=True)))
        self.assertFalse(delivery.deliver_proactive(GROUP,"任意",owner_authorized=True)["ok"])
        self.assertFalse(delivery.deliver_proactive(GROUP,"替换",**args)["ok"])
        reply = delivery.deliver_proactive(GROUP, "通知", **args)
        self.assertTrue(reply["ok"])

    def test_only_explicit_group_and_matching_content(self):
        groups={"测试":"group","备用":"group"}
        for text in ["帮我去群里道晚安","昨天去测试群发：晚安","别去测试群发：晚安",
                     "去测试群发：晚安\n引用 别人 的消息：任意","去测试群发：没说完…",
                     "去测试群发：a||b||c||d||e","去测试群发：a||||b"]:
            self.assertIsNone(proactive.instruction(text,groups),text)
        self.assertIsNone(proactive.instruction("去测试群发：1",dict(groups,测试群="group")))
        self.assertEqual(proactive.instruction("去测试群冒个泡，跟大家说声晚安",groups)["reply"],"大家晚安")
        self.assertEqual(proactive.instruction("请在「测试」群发：第一句||第二句",groups),
                         dict(chat="测试",reply="第一句",then=["第二句"]))
        self.cfg.write_text(json.dumps(dict(json.loads(self.cfg.read_text()),groups={GROUP:"group","other":"group"})))
        for chat,body,more in [("other","晚安",[]),(GROUP,"替换",[]),(GROUP,"晚安",["再发"])]:
            result=delivery.deliver_proactive(chat,body,auth_fp=AUTH,extra=more)
            self.assertEqual(result["result"],"owner_instruction_mismatch")
        self.assertFalse(self.sent)

    def test_cross_chat_new_owner_message_before_click(self):
        def replaced(chat,text,guard):
            self.owner_row.update(preview="取消",unread=1)
            return self.click(chat,text,guard)
        with patch.object(delivery.listener,"checked_text",side_effect=replaced):
            self.assertFalse(delivery.deliver_proactive(GROUP,"晚安",AUTH)["ok"])
        self.assertFalse(self.sent)
        self.assertNotIn("sending",d.load("engine_state.json",{})[GROUP])

    def test_partial_group_send_preserves_genuine_turn_and_blocks_replay(self):
        self.instruction = "去g1群发：第一条||第二条"
        self.owner_row["preview"] = self.instruction
        with d.transaction() as (states,_,roles):
            states[OWNER]["snapshot"]=self.owner_row.copy()
            states[OWNER]["pending"]["trigger"]["text"]=self.instruction
            states[GROUP]["pending"]=dict(event_id="c"*32,created=time.time(),
                                          role="group",sender="guest",channel="A")
        with patch.object(delivery.listener,"checked_text",side_effect=[(True,"sent"),(False,"unknown")]):
            first=delivery.deliver_proactive(GROUP,"第一条",AUTH,extra=["第二条"])
        self.assertEqual(first["parts_confirmed"],1)
        self.assertFalse(first["completed"])
        self.assertEqual(delivery.deliver_proactive(GROUP,"第一条",AUTH,extra=["第二条"])["result"],
                         "prior_delivery_uncertain")
        self.assertEqual(d.load("engine_state.json",{})[GROUP]["pending"]["sender"],"guest")
        self.assertFalse(self.sent)

    def test_unknown_receipt_never_replays_or_clears_owner(self):
        with patch.object(delivery.listener,"checked_text",return_value=(False,"composer_not_cleared")):
            self.assertFalse(delivery.deliver_proactive(GROUP,"晚安",AUTH)["ok"])
        self.assertEqual(delivery.deliver_proactive(GROUP,"晚安",AUTH)["result"],"prior_delivery_uncertain")
        self.assertEqual(d.load("engine_state.json",{})[OWNER]["pending"]["event_id"],AUTH)
        self.assertFalse(self.sent)

    def test_owner_fulltext_must_match_and_auth_must_be_live(self):
        with patch.object(d.context_read,"visible_tail",return_value=[self.instruction+"\n引用：私密"]):
            self.assertEqual(delivery.deliver_proactive(GROUP,"晚安",AUTH)["result"],"owner_fulltext_unverified")
        with patch.object(time,"time",return_value=time.time()+181):
            self.assertEqual(delivery.deliver_proactive(GROUP,"晚安",AUTH)["result"],"owner_auth_expired")
        self.assertFalse(self.sent)

    def test_wake_offers_exact_request_without_sending(self):
        self.owner_row.update(preview="请到g1群发送：明天见",unread=1)
        with patch.object(poll,"sample",return_value={OWNER:self.owner_row}),patch.object(poll,"STATE",self.state):
            poll.tick()
            with patch.object(time,"time",return_value=time.time()+1):
                raw=poll.tick()
        event,=json.loads(raw.split(" ",2)[2])
        self.assertEqual(event["group_request"],dict(chat=GROUP,reply="明天见",then=[],proactive=True,
            fp=event["trigger"]["fp"],expires_at=event["expires_at"]))
        self.assertFalse(self.sent)

    def private(self, *messages):
        cfg=json.loads(self.cfg.read_text())
        cfg.update(owner_proactive_private=True)
        cfg["roles"][".朋友"]="trusted"
        self.cfg.write_text(json.dumps(cfg))
        self.instruction=messages[-1]
        self.owner_row["preview"]=self.instruction
        with d.transaction() as (states,_,roles):
            states[OWNER]["snapshot"]=self.owner_row.copy()
            states[".朋友"]=dict(snapshot=dict(preview="old",unread=0,tagged=False))
            p=states[OWNER]["pending"]
            p["events"]=[dict(sender=OWNER,text=s,ts=time.time()-18*(len(messages)-i-1),source="A")
                         for i,s in enumerate(messages)]
            p["trigger"]=p["events"][-1]
        return p,cfg

    def test_single_relay_confirmed_before_receipt_and_never_replays(self):
        p,cfg=self.private("给.朋友发：明天见")
        item=dict(trigger=dict(fp=AUTH),expires_at=time.time()+160)
        proactive.offer(item,p,cfg)
        self.assertEqual(item["private_request"]["reply"],"明天见")
        self.assertEqual(item["relay"]["fp"],AUTH)
        answer=relay.execute(AUTH)
        self.assertTrue(answer["completed"],answer)
        self.assertTrue(answer["target"]["completed"] and answer["receipt"]["completed"])
        self.assertFalse(relay.execute(AUTH)["completed"])
        self.assertEqual(self.sent,[(".朋友","明天见"),(OWNER,"已发给「.朋友」了。")])

    def test_two_bubbles_must_match_live_owner_tail(self):
        seq=["去叫.朋友起床","叫他别拖延了"]
        p,cfg=self.private(*seq)
        self.assertEqual(proactive.plan_for(p,cfg)[0],
                         dict(chat=".朋友",reply="起床啦",then=["别拖延了"]))
        self.assertFalse(relay.execute(AUTH)["completed"])
        self.assertFalse(self.sent)
        with patch.object(d.context_read,"visible_tail",return_value=seq):
            answer=relay.execute(AUTH)
        self.assertTrue(answer["completed"],answer)
        self.assertEqual(self.sent[:2],[(".朋友","起床啦"),(".朋友","别拖延了")])
        self.assertEqual(len(self.sent),3)

    def test_no_carryover_for_permission_change_quote_or_unknown_author(self):
        for msg in ("把主动私聊也打开","补发","给朋友发：晚安","取消","叫他别发了","提醒他先不发",
                    "给.朋友发：晚安\n引用别人","给owner1发：晚安"):
            self.private("去叫.朋友起床",msg)
            self.assertFalse(relay.execute(AUTH)["completed"],msg)
        p,cfg=self.private("去叫.朋友起床","再提醒她吃饭")
        p["events"][0]["ts"]-=60
        self.assertFalse(proactive.plan_for(p,cfg))
        p["events"][0].update(ts=p["events"][1]["ts"]-1,sender="not-owner")
        self.assertFalse(proactive.plan_for(p,cfg))
        self.assertFalse(self.sent)

    def test_disabled_or_modified_private_target_cannot_send(self):
        _,cfg=self.private("去叫.朋友起床")
        self.assertFalse(delivery.deliver_proactive(".朋友","换内容",AUTH)["ok"])
        self.assertFalse(delivery.deliver_proactive(GROUP,"起床啦",AUTH)["ok"])
        cfg["owner_proactive_private"]=False
        self.cfg.write_text(json.dumps(cfg))
        r=delivery.deliver_proactive(".朋友","起床啦",AUTH)
        self.assertEqual(r["result"],"owner_proactive_private_disabled")
        self.assertFalse(self.sent)

    def test_relay_never_reports_unknown_or_repeats_a_confirmed_target(self):
        self.private("私聊.朋友：明天见")
        with patch.object(delivery.listener,"checked_text",return_value=(False,"unknown")) as click:
            result=relay.execute(AUTH)
            self.assertFalse(result["completed"])
            self.assertIsNone(result["receipt"])
            click.assert_called_once()
        self.assertFalse(relay.execute(AUTH)["completed"])
        self.assertFalse(self.sent)

    def test_receipt_is_cancelled_on_new_owner_input(self):
        self.private("去叫.朋友起床")
        def interrupt(chat,text,guard):
            sent=self.click(chat,text,guard)
            self.owner_row.update(preview="还有别的事",unread=1)
            return sent
        with patch.object(delivery.listener,"checked_text",side_effect=interrupt):
            result=relay.execute(AUTH)
        self.assertTrue(result["target"]["completed"])
        self.assertFalse(result["completed"])
        self.assertEqual(self.sent,[(".朋友","起床啦")])
        self.assertEqual(d.load("engine_state.json",{})[OWNER]["pending"]["trigger"]["text"],"还有别的事")

    def test_no_auth_refused(self):
        reply = delivery.deliver_proactive(GROUP, "晚安")
        self.assertEqual(reply["result"], "owner_auth_required")

    def arm_local(self, allowed):
        p,cfg=self.private("给.朋友发：明天见")
        cfg["fast_relay_chats"]=allowed
        self.cfg.write_text(json.dumps(cfg))
        with d.transaction() as (states,_,_):
            p=states[OWNER]["pending"]
            p.update(due_at=time.time()-1,priority=10,reply_mode="normal",
                     reply_input={"action":"generate","body":self.instruction})
            p.pop("issued")
        for mock in [patch.object(poll,"STATE",self.state),
                     patch.object(poll,"sample",return_value={OWNER:self.owner_row}),
                     patch.object(poll,"_RELAY_CHILD",None),patch.object(poll,"launch_relay")]:
            self.addCleanup(mock.stop)
            self.launch=mock.start()

    def test_local_worker_one_job_no_model_wake_for_opted_in_target(self):
        self.arm_local([".朋友"])
        self.assertIn("SILENT",poll.tick(live=True))
        self.assertIn("SILENT",poll.tick(live=True))
        self.launch.assert_called_once_with(AUTH)
        self.assertEqual(poll.queue_status(OWNER)["pending"][0]["status"],"local_relay")
        self.assertEqual(relay.execute(AUTH)["result"],"local_relay_claimed")
        self.assertTrue(relay.local_worker(AUTH)["completed"])
        self.assertFalse(relay.local_worker(AUTH)["completed"])
        self.assertEqual(len(self.sent),2)

    def test_local_worker_opt_in_not_inherited_and_manual_probe_never_launches(self):
        self.arm_local(["other"])
        self.assertIn("WAKE",poll.tick(live=True))
        self.launch.assert_not_called()
        self.assertFalse(relay.local_worker(AUTH)["completed"])
        self.assertFalse(self.sent)

    def test_local_worker_disabled_in_probe_and_spawn_failure_falls_back_once(self):
        self.arm_local([".朋友"])
        self.assertIn("WAKE",poll.tick())
        self.launch.assert_not_called()
        with d.transaction() as (states,_,_):
            states[OWNER]["pending"].pop("issued")
        self.launch.side_effect=OSError
        self.assertIn("WAKE",poll.tick(live=True))
        self.assertIn("SILENT",poll.tick(live=True))
        self.assertTrue(relay.execute(AUTH)["completed"])

    def test_failed_or_crashed_local_job_only_wakes_for_notice(self):
        self.arm_local([".朋友"])
        self.assertIn("SILENT",poll.tick(live=True))
        with patch.object(time,"time",return_value=time.time()+26):
            event,=json.loads(poll.tick(live=True).split(" ",2)[2])
            self.assertEqual(event["relay_notice"],"target_unconfirmed")
            self.assertNotIn("relay",event)
            self.assertNotIn("private_request",event)
            self.assertIn("SILENT",poll.tick(live=True))
            self.assertFalse(relay.local_worker(AUTH)["completed"])
            self.assertFalse(relay.execute(AUTH)["completed"])
        self.assertFalse(self.sent)
        self.launch.assert_called_once()

    def test_uncertain_local_target_never_retries_or_claims_success(self):
        self.arm_local([".朋友"])
        self.assertIn("SILENT",poll.tick(live=True))
        with patch.object(delivery.listener,"checked_text",return_value=(False,"unknown")) as send:
            self.assertFalse(relay.local_worker(AUTH)["completed"])
            self.assertIn("target_unconfirmed",poll.tick(live=True))
            self.assertIn("SILENT",poll.tick(live=True))
            send.assert_called_once()
        self.assertEqual(self.sent, [])

    def test_non_whitelist_group_refused(self):
        reply = delivery.deliver_proactive("other", "晚安", auth_fp=AUTH)
        self.assertEqual(reply["result"], "not_allowed_group")
        self.assertEqual(self.sent, [])

    def test_bad_auth_refused(self):
        reply = delivery.deliver_proactive(GROUP, "晚安", auth_fp="b" * 32)
        self.assertEqual(reply["result"], "owner_auth_invalid")
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
