"""Owner-authorized proactive group text delivery, without a desktop."""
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

    def test_no_auth_refused(self):
        reply = delivery.deliver_proactive(GROUP, "晚安")
        self.assertEqual(reply["result"], "owner_auth_required")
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
