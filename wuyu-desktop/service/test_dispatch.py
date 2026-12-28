"""Isolated integration tests. No real desktop, SSH, Hook, credential or message."""
import json
import os
import time
import tempfile
import unittest
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import dispatch as d
import delivery as sender
import context_read
import subprocess
import poll

real_fresh = sender.fresh


class StickerError(RuntimeError):
    pass


def row(text, n=0, tag=False):
    return dict(preview=text,unread=n,tagged=tag)


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.roles = {"me":"owner", "g":"group", "b":"group"}
        (self.home/"cfg").write_text(json.dumps(dict(account="Muse",roles=self.roles)))
        p=patch.multiple(d,STATE=self.home,CFG=self.home/"cfg",UI=str(self.home/"ui"))
        p.start()
        self.addCleanup(p.stop)
        p=patch.object(poll,"STATE",self.home)
        p.start()
        self.addCleanup(p.stop)
        self.rows = {c:row("baseline") for c in self.roles}
        p=patch.object(sender,"fresh",side_effect=lambda c:self.rows[c])
        p.start()
        self.addCleanup(p.stop)
        self.now = time.time()-5
        self.run_once()

    def run_once(self):
        with d.transaction() as (states, cfg, roles):
            for c,r in self.rows.items():
                d.observe(states.setdefault(c,{}), c, roles[c], r, self.now)
            return d.ready(states, roles, self.now, self.rows)

    def advance(self, dt=.5):
        self.now += dt
        return self.run_once()

    def ask(self,chat="me",msg="hello"):
        self.rows[chat]=row(msg,1)
        self.advance(.1)
        return self.advance()[0]["trigger"]["fp"]

    def st(self,c="me"):
        return d.load("engine_state.json",{})[c]

    def send(self,fp=None,transport=None,chat="me"):
        def ok(guard):
            guard()
            return True,"sent"
        return sender.deliver(chat,"my answer",fp,transport=transport or ok)

    def sticker(self,fp,send,token="candidate-id"):
        fake=SimpleNamespace(send=send, StickerError=StickerError)
        with patch.dict("sys.modules", stickers=fake):
            return sender.deliver("me",token,fp,kind="send-sticker")

    def test_sticker_requires_candidate_and_explicit_current_fp(self):
        fp=self.ask()
        for version,token,reason in [(None,"id","fp_required"),("old","id","superseded"),
                                     (fp," ","empty_payload")]:
            result=self.sticker(version,None,token)
            self.assertEqual(result["result"],reason)
        self.assertEqual(self.st()["pending"]["event_id"],fp)
        self.assertNotIn("sending",self.st())

    def test_sticker_preparation_failure_allows_text_fallback(self):
        fp=self.ask()
        def prepare(chat,token,version,guard,claim):
            guard()
            self.assertNotIn("sending",self.st())
            raise StickerError("tile_changed")
        result=self.sticker(fp,prepare)
        self.assertEqual(result["result"],"tile_changed")
        self.assertTrue(result["fallback_allowed"])
        self.assertNotIn("sending",self.st())
        self.assertNotIn("echoes",self.st())
        self.assertTrue(self.send(fp)["ok"])

    def test_sticker_frequency_is_per_chat_and_resets(self):
        fp = self.ask()
        self.assertEqual(self.st()["pending"]["sticker_mode"],"optional")
        def click(chat, token, version, guard, claim):
            claim()
            return True,"sent"
        self.assertTrue(self.sticker(fp,click)["completed"])
        self.now = time.time()
        self.rows.update(me=row("好耶",2),g=row("甲: @Muse 哈哈哈",1))
        self.advance(.2)
        batch = {e["chat"]:e for e in self.advance()}
        self.assertEqual(batch["me"]["sticker_mode"],"on_request")
        self.assertEqual(batch["g"]["sticker_mode"],"optional")
        self.assertIn("sticker.py",batch["g"]["delivery"])
        self.rows["me"]=row("开心",3)
        self.advance(121)
        self.assertEqual(self.advance()[0]["sticker_mode"],"optional")

    def test_sticker_disabled_on_memory_and_clarification(self):
        for text in ("查看记忆", "看下\n引用 小明 的消息：[图片]"):
            fp = self.ask(msg=text)
            self.assertEqual(self.st()["pending"]["sticker_mode"],"off")
            result = self.sticker(fp,None)
            self.assertEqual(result["result"],"sticker_disabled")
            self.assertFalse(result["fallback_allowed"])
            self.assertTrue(self.send(fp)["ok"])

    def test_sticker_fallback_requires_same_live_event(self):
        first=self.ask()
        self.assertFalse(sender.can_fallback("me",first,"unconfirmed"))
        second=self.ask(msg="changed")
        self.assertFalse(sender.can_fallback("me",first,"tile_changed"))
        self.assertTrue(sender.can_fallback("me",second,"no_results_or_timeout"))
        self.assertFalse(sender.can_fallback("me",second,"draft_present"))
        self.assertTrue(self.send(second)["ok"])
        self.assertFalse(sender.can_fallback("me",second,"tile_changed"))

    def test_sticker_claim_checks_new_preview_after_search(self):
        fp=self.ask()
        def prepare(chat,token,version,guard,claim):
            guard()
            self.rows["me"]=row("newer",2)
            claim()
            self.fail("obsolete sticker clicked")
        result=self.sticker(fp,prepare)
        self.assertEqual(result["result"],"superseded")
        self.assertEqual(self.st()["pending"]["trigger"]["text"],"newer")
        self.assertNotIn("sending",self.st())

    def test_sticker_echo_before_and_after_confirmation(self):
        fp=self.ask()
        def click(chat,token,version,guard,claim):
            self.assertEqual((chat,token,version),("me","candidate-id",fp))
            claim()
            self.assertEqual(self.st()["sending"]["id"],fp)
            self.rows["me"]=row("[表情]")
            guard()
            return True,"sent"
        result=self.sticker(fp,click)
        self.assertTrue(result["completed"],result)
        self.assertNotIn("pending",self.st())
        self.assertNotIn("candidate-id",json.dumps(self.st()))
        self.assertTrue(sender.acknowledge("me","",fp)["ok"])
        self.assertFalse(self.send(fp)["ok"])
        self.now=time.time()
        self.rows["me"]=row("[动画表情]")
        self.advance()
        self.assertNotIn("pending",self.st())
        self.rows["me"]=row("[动画表情] 收到")
        self.advance()
        self.assertNotIn("pending",self.st())
        self.rows["me"]=row("[动画表情] 收到",1)
        self.advance()
        self.assertEqual(self.advance()[0]["trigger"]["text"],"[动画表情] 收到")

    def test_only_native_sticker_claims_match_sticker_captions(self):
        st={"last_self_send":dict(ts=self.now,content="[动画表情]",sticker=True)}
        for preview in ["[动画表情] 收到", "[表情] 好的", "[表情]"]:
            self.assertTrue(d.echo(st,preview,0,self.now+2))
            self.assertFalse(d.echo(st,preview,1,self.now+2))
            self.assertFalse(d.echo(st,preview,0,self.now+16))
        for preview in ["甲: [动画表情] 收到", "[图片] 收到", "[表情]有点奇怪", "[表情] 好\n明天"]:
            self.assertFalse(d.echo(st,preview,0,self.now+2))
        st["last_self_send"].pop("sticker")
        self.assertFalse(d.echo(st,"[动画表情] 收到",0,self.now+2))

    def test_sticker_post_claim_exception_cannot_retry(self):
        fp=self.ask()
        def click(chat,token,version,guard,claim):
            claim()
            raise StickerError("lost_confirmation")
        result=self.sticker(fp,click)
        self.assertIn("unconfirmed",result["result"])
        self.assertFalse(result["fallback_allowed"])
        self.assertEqual(self.st()["last_drop"],"unconfirmed")
        self.assertFalse(self.send(fp)["ok"])
        self.assertTrue(d.echo(self.st(),"[表情]",0,time.time()))
        self.assertFalse(d.echo(self.st(),"[图片]",0,time.time()))

    def test_sticker_failed_click_keeps_newer_pending(self):
        fp=self.ask()
        def click(chat,token,version,guard,claim):
            claim()
            self.rows["me"]=row("correction",2)
            guard()
            self.fail("stale guard")
        result=self.sticker(fp,click)
        self.assertIn("unconfirmed",result["result"])
        self.assertEqual(self.st()["pending"]["trigger"]["text"],"correction")
        self.assertNotIn("sending",self.st())

    def test_literal_text_is_not_a_sticker_alias(self):
        st={"last_self_send":dict(ts=self.now,content="[动画表情]")}
        self.assertFalse(d.echo(st,"[表情]",0,self.now+1))

    def test_simultaneous(self):
        self.rows.update(me=row("hi",1),g=row("甲: @Muse 测试",1,True),
                         b=row("乙: @Muse 好",1,True))
        self.assertFalse(self.advance())
        batch=self.advance()
        self.assertEqual(len(batch),3)
        self.assertEqual(batch[0]["chat"],"me")
        self.assertFalse(self.advance())

    def test_concurrent_senders(self):
        for n in range(10):
            self.rows["g"]=row(f"{n%2}: @Muse {n}",n+1,True)
            self.assertFalse(self.advance(.08))
        batch=self.advance()
        self.assertEqual({e["trigger"]["text"] for e in batch},{"@Muse 8","@Muse 9"})
        for e in batch:
            self.assertEqual({q["sender"] for q in e["questions"]},{e["sender"]})

    def test_bounded_coalescing(self):
        issued=[]
        for n in range(40):
            self.rows["me"]=row(str(n))
            issued.extend(self.advance(.05))
        self.assertEqual(len(issued),1)
        self.assertEqual(self.advance()[0]["trigger"]["text"],"39")

    def test_same_text_unread_rise(self):
        a=self.ask()
        self.rows["me"]=row("hello",2)
        self.advance(.1)
        self.assertNotEqual(a,self.advance()[0]["trigger"]["fp"])

    def test_unread_drop_no_duplicate(self):
        self.ask()
        self.rows["me"]=row("hello")
        self.assertFalse(self.advance())

    def test_live_window_message(self):
        self.ask()
        self.rows["me"]=row("second",0)
        self.advance()
        self.assertEqual(self.advance()[0]["trigger"]["text"],"second")

    def test_normal_legacy_hook(self):
        fp=self.ask()
        self.assertTrue(self.send()["ok"])
        self.assertTrue(sender.acknowledge("me","my answer",fp)["ok"])
        self.assertNotIn("pending",self.st())

    def test_echo_in_flight(self):
        fp=self.ask()
        def transport(guard):
            guard()
            self.rows["me"]=row("my answer")
            self.now=time.time()
            self.assertFalse(self.run_once())
            self.assertEqual(self.st()["pending"]["event_id"],fp)
            return True,"ok"
        self.assertTrue(self.send(fp,transport)["ok"])
        self.assertFalse(self.advance(61))

    def test_echo_normalization(self):
        fp=self.ask()
        self.assertTrue(self.send(fp)["ok"])
        self.now=time.time()
        self.rows["me"]=row("my　answer")
        self.advance(4)
        self.assertNotIn("pending",self.st())
        self.rows["me"]=row("my answer",2)
        self.advance(.1)
        self.assertTrue(self.advance())

    def test_racing_workers(self):
        fp=self.ask()
        entered,release=threading.Event(),threading.Event()
        sent=[]
        def slow(guard):
            guard()
            entered.set()
            release.wait(2)
            sent.append(1)
            return True,"ok"
        t=threading.Thread(target=lambda:self.send(fp,slow))
        t.start()
        try:
            self.assertTrue(entered.wait(1))
            self.assertFalse(self.send(fp)["ok"])
            self.rows["g"]=row("乙: @Muse 在吗",1,True)
            self.advance()
            self.assertEqual(self.advance()[0]["chat"],"g")
        finally:
            release.set()
            t.join()
        self.assertEqual(sent,[1])
        self.assertFalse(self.send(fp)["ok"])

    def test_guard_after_navigation(self):
        fp=self.ask()
        def change(guard):
            self.rows["me"]=row("new",2)
            guard()
            raise AssertionError("stale send")
        self.assertFalse(self.send(fp,change)["ok"])
        self.assertEqual(self.st()["pending"]["trigger"]["text"],"new")

    def test_new_message_during_send(self):
        fp=self.ask()
        def slow(guard):
            self.rows["me"]=row("new",2)
            self.advance()
            return True,"ok"
        self.assertTrue(self.send(fp,slow)["ok"])
        self.assertTrue(sender.acknowledge("me","my answer",fp)["pending_left"])
        self.assertEqual(self.advance()[0]["trigger"]["text"],"new")

    def test_followup_version(self):
        fp=self.ask("g","甲: @Muse 问题")
        self.rows["g"]=row("甲: 回答我",2)
        self.advance()
        event=self.advance()[0]
        self.assertEqual(event["latest_related_content"],"回答我")
        self.assertNotEqual(event["trigger"]["fp"],fp)
        self.assertFalse(self.send(fp,chat="g")["ok"])
        self.assertFalse(self.send(chat="g")["ok"])
        self.assertTrue(sender.acknowledge("g","a",fp)["pending_left"])
        self.assertTrue(self.send(event["trigger"]["fp"],chat="g")["ok"])

    def test_mute_cancels(self):
        fp=self.ask("g","甲: @Muse 问题")
        self.rows["g"]=row("甲: 不要回复")
        self.advance()
        self.assertFalse(self.send(fp,chat="g")["ok"])

    def test_chatter_does_not_cancel_an_explicit_question(self):
        fp=self.ask("g","甲: @Muse 问题")
        for i in range(6):
            self.rows["g"]=row("乙: "+str(i))
            self.advance(.2)
        self.assertEqual(self.st("g")["pending"]["event_id"],fp)
        self.assertTrue(self.send(fp,chat="g")["ok"])

    def test_withdraw_one_speaker_keeps_other(self):
        first=self.ask("g","甲: @Muse 周末玩什么？")
        old=self.ask("g","乙: @Muse 天气呢？")
        self.rows["g"]=row("乙: 算了我弄好了")
        self.advance(.1)
        self.assertFalse(self.advance())
        self.assertEqual(self.st("g")["pending"]["event_id"],first)
        self.assertFalse(self.send(old,chat="g")["ok"])
        self.rows["g"]=row("甲: 已经解决了")
        self.advance(.3)
        self.assertNotIn("pending",self.st("g"))

    def test_revision_for_clarification(self):
        fp=self.ask("g","甲: @Muse 看日志")
        self.rows["g"]=row("甲: 更正一下，是昨天的日志")
        self.advance(.1)
        event=self.advance()[0]
        self.assertEqual(event["supersedes"],fp)
        self.assertIn("昨天",event["latest_related_content"])

    def test_opt_in_low_priority_and_preemption(self):
        cfg=json.loads(d.CFG.read_text())
        cfg["participation_groups"]=["g"]
        d.CFG.write_text(json.dumps(cfg))
        self.rows["g"]=self.rows["b"]=row("甲: 大家觉得周末去哪玩？",1)
        self.rows["me"]=row("hello",1)
        with patch.object(poll,"sample",return_value=self.rows):
            poll.tick()
            with patch("time.time",return_value=time.time()+1):
                events=json.loads(poll.tick().split(" ",2)[2])
            self.assertEqual([e["chat"] for e in events],["me","g"])
            self.assertEqual(events[-1]["channel"],"ambient")
            self.assertEqual(events[-1]["sticker_mode"],"off")
            self.assertEqual(d.lifetime(self.st("g")["pending"]),20)
            self.rows["g"]=row("乙: @Muse 看新问题",2)
            poll.tick()
            self.assertEqual(self.st("g")["pending"]["channel"],"A")
            self.assertFalse(self.send(events[-1]["trigger"]["fp"],chat="g")["ok"])

    def test_inline_context_skips_batch_and_falls_back(self):
        self.rows["me"]=row("hi",1)
        self.advance(.1)
        batch=self.advance()
        raw=context_read.PREFIX+json.dumps(batch)
        mock=subprocess.CompletedProcess([],0,stdout=json.dumps({"messages":["text"]}))
        with patch.object(context_read.subprocess,"run",return_value=mock) as run:
            many=context_read.PREFIX+json.dumps(batch*2)
            self.assertEqual(context_read.enrich(many,2,d.log),many)
            run.assert_not_called()
            self.assertIn("fulltext",context_read.enrich(raw,2,d.log))
            mock.stdout='{"obsolete":true}'
            self.assertIsNone(context_read.enrich(raw,2,d.log))
            run.side_effect=subprocess.TimeoutExpired("read",1)
            self.assertEqual(context_read.enrich(raw,2,d.log),raw)

    def test_memory_only_for_current_chat(self):
        self.rows["me"]=row("记住：喜欢无糖咖啡",1)
        self.advance(.1)
        self.assertEqual(self.advance()[0]["chat_memory"]["action"],"saved")
        self.rows["g"]=row("甲: @Muse 查看本群记忆",1)
        self.rows["me"]=row("查看记忆",2)
        self.advance(.1)
        result={e["chat"]:e["chat_memory"] for e in self.advance()}
        self.assertIn("喜欢无糖咖啡",result["me"]["notes"])
        self.assertNotIn("喜欢无糖咖啡",result["g"]["notes"])

    def test_recovery(self):
        self.rows["g"]=row("乙: 结尾",2,True)
        self.advance(.2)
        with d.transaction() as (states,_,roles):
            st=states["g"]
            d.recover(st,"g",st["recovery"],["@Muse 出题","结尾"],self.now)
        self.assertEqual(self.advance()[0]["channel"],"B")

    def test_stale_preview_on_reconnect_and_midnight(self):
        self.now=time.mktime((2026,12,27,0,1,10,0,0,-1))
        self.rows["g"]=dict(row("甲: @Muse 旧消息",1),clock_label="23:57")
        self.rows["me"]=dict(row("稍早的消息",1),clock_label="23:58")
        self.advance(.1)
        event,=self.advance()
        self.assertEqual(event["chat"],"me")
        self.assertEqual(self.st("g")["last_drop"],"stale_preview")
        self.assertLess(event["expires_at"]-self.now,50)
        self.advance(51)
        self.assertNotIn("pending",self.st())

    def test_no_recovery_across_unknown_correction(self):
        self.rows["g"]=row("乙: 更正一下，只回蓝色",2,True)
        self.advance(.2)
        with d.transaction() as (states,_,roles):
            st=states["g"]
            d.recover(st,"g",st["recovery"],["@Muse 红色","更正一下，只回蓝色"],self.now)
        self.assertFalse(self.advance())
        self.assertNotIn("pending",self.st("g"))

    def test_followup_uses_current_query_without_replaying_memory_command(self):
        self.ask("g","甲: @Muse 记住本群：吉祥物是海星")
        self.rows["g"]=row("甲: 更正一下，只问吉祥物叫什么",2)
        self.advance(.1)
        result=self.advance()[0]["chat_memory"]
        self.assertEqual(result,dict(action="context",notes=["吉祥物是海星"]))

    def test_new_worker_can_clear_dead_older_claim_only_under_ui_lock(self):
        first=self.ask()
        with d.transaction() as (states,_,roles):
            states["me"]["sending"]=dict(id=first,content="old",ts=self.now,ttl=95)
        self.assertEqual(self.send(first)["result"],"already_claimed")
        current=self.ask("me","corrected")
        self.assertFalse(self.send(first)["ok"])
        self.assertTrue(self.send(current)["ok"])
        self.assertEqual(self.st()["echoes"][-1]["content"],"old")
        self.assertFalse(self.send(current)["ok"])

    def test_incomplete_list_cannot_verify_unique_send_target(self):
        snap=sender.listener.Snapshot.from_rows([["me","msg"]])
        with patch.object(sender.listener,"conversations",return_value=("ok",snap,"partial")):
            with self.assertRaises(sender.Rejected):
                real_fresh("me")

    def test_delayed_read(self):
        self.rows["g"]=row("乙: 结尾",2,True)
        self.advance()
        job=self.st("g")["recovery"]
        fp=self.ask("g","甲: @Muse 新消息")
        with d.transaction() as (states,_,roles):
            d.recover(states["g"],"g",job,["@Muse 旧","结尾"],self.now)
        self.assertEqual(self.st("g")["pending"]["event_id"],fp)

    def test_unconfirmed_never_auto_retries(self):
        fp=self.ask()
        self.assertFalse(self.send(fp,lambda g:(False,"unknown"))["ok"])
        self.assertFalse(self.send(fp)["ok"])
        self.assertFalse(self.advance(3))

    def test_draft_does_not_replace_real_question(self):
        fp=self.ask()
        self.rows["me"]=row("[草稿] 还没发",0)
        self.assertFalse(self.advance())
        self.rows["me"]=row("hello",0)
        self.assertFalse(self.advance())
        self.assertEqual(self.st()["pending"]["event_id"],fp)

    def test_draft_present_is_not_reported_as_clicked(self):
        fp=self.ask()
        with patch.object(sender.listener,"checked_text",side_effect=sender.listener.TextBlocked("draft_present")):
            self.assertEqual(sender.deliver("me","answer",fp)["result"],"draft_present")
        result=poll.queue_status("me")["recent"][-1]
        self.assertEqual((result["action"],result["cause"]),("blocked_before_click","draft_present"))
        self.assertNotIn("sending",self.st())
        self.assertFalse(self.st().get("echoes"))

    def test_file_receipt_filters_only_matching_self_preview(self):
        fp=self.ask()
        with patch.object(sender.listener,"send_file",return_value=(True,"sent file")):
            self.assertTrue(sender.deliver("me","/tmp/demo.txt",fp,kind="send-file")["ok"])
        self.assertTrue(d.echo(self.st(),"[文件] demo.txt",0,time.time()))
        self.assertFalse(d.echo(self.st(),"[文件] demo.txt",1,time.time()))
        self.assertFalse(d.echo(self.st(),"[文件] other.txt",0,time.time()))

    def test_timeout(self):
        fp=self.ask()
        self.advance(125)
        self.assertEqual(self.st()["pending"]["event_id"],fp)
        self.assertEqual(d.MAX_AGE,180)
        self.advance(55)
        self.assertFalse(self.send(fp)["ok"])

    def test_old_group_turn_cannot_break_other_chats(self):
        fp=self.ask("g","甲: @Muse 帮我看看")
        self.rows["g"]=row("乙: 普通插话",2)
        self.rows["me"]=row("new",1)
        self.advance(65)
        self.assertEqual([e["chat"] for e in self.advance()],["me"])
        self.assertEqual(self.st("g")["pending"]["event_id"],fp)
        self.advance(55)
        self.assertEqual(self.st("g")["pending"]["event_id"],fp)
        self.advance(60)
        self.assertEqual(self.st("g")["last_drop"],"expired")

    def test_bad_chat_rolls_back_only_that_observation(self):
        self.rows["me"]=row("hi",1)
        self.rows["g"]=row("甲: @Muse 好",1)
        def broken(st,chat,*args):
            if chat=="g":
                st["muted"]=True
                raise KeyError("pending")
            d.observe(st,chat,*args)
        with patch.object(poll,"sample",return_value=self.rows), patch.object(poll,"observe",broken):
            self.assertIn("SILENT",poll.tick())
            with patch("time.time",return_value=time.time()+1):
                outcome=poll.tick()
            self.assertEqual([e["chat"] for e in json.loads(outcome.split(" ",2)[2])],["me"])
        self.assertNotIn("muted", self.st("g"))
        self.assertIn("chat_error",(self.home/"delivery.jsonl").read_text())

    def test_new_version_can_wake_before_old_send_releases(self):
        fp=self.ask()
        def supersede(guard):
            self.rows["me"]=row("correction",2)
            self.advance(.1)
            new=self.advance(.2)[0]
            self.assertEqual(new["supersedes"],fp)
            guard()
            self.fail("obsolete send passed final guard")
        self.assertFalse(self.send(fp,supersede)["ok"])
        self.assertEqual(self.st()["pending"]["trigger"]["text"],"correction")

    def test_no_speaker_is_dropped_after_six_new_senders(self):
        events=[]
        for i,who in enumerate(["a","b","c","d","e","f","g","a"]):
            self.rows["g"]=row(f"{who}: @Muse {i}",i+1)
            events.extend(self.advance(.06))
        events.extend(self.advance())
        self.assertEqual({e["sender"] for e in events},set("abcdefg"))
        self.assertEqual(len({e["trigger"]["fp"] for e in events}),len(events))
        for e in events:
            self.assertEqual({q["sender"] for q in e["questions"]},{e["sender"]})

    def test_two_members_both_complete_in_reverse_order(self):
        first=self.ask("g","Alex: @Muse 早上好")
        second=self.ask("g","乙: @Muse 读书会几点开始？")
        self.assertNotEqual(first,second)
        self.assertFalse(self.send(chat="g")["ok"])
        self.assertTrue(self.send(second,chat="g")["ok"])
        self.assertEqual(self.st("g")["pending"]["sender"],"Alex")
        self.assertFalse(self.send(chat="g")["ok"])
        self.assertTrue(self.send(first,chat="g")["ok"])
        self.assertEqual(self.st("g")["receipts"],[second,first])
        self.assertFalse(self.send(first,chat="g")["ok"])

    def test_orphaned_group_claim_cannot_be_retried_by_old_worker(self):
        a=self.ask("g","甲: @Muse 问题一")
        b=self.ask("g","乙: @Muse 问题二")
        with d.transaction() as (states,_,roles):
            states["g"]["sending"]=dict(id=a,content="maybe sent",ts=self.now,ttl=95)
        self.assertTrue(self.send(b,chat="g")["ok"])
        self.assertFalse(self.send(a,chat="g")["ok"])
        self.assertFalse(self.st("g").get("pending"))
        self.assertNotIn(a,self.st("g")["receipts"])
        self.assertEqual(self.st("g")["last_drop"],"unconfirmed")

    def test_badge_lag_cannot_reissue_an_unchanged_mention(self):
        a=self.ask("g","甲: @Muse 你好")
        self.rows["g"]=row("甲: @Muse 你好",1,True)
        self.assertFalse(self.advance(.1))
        self.assertFalse(self.advance())
        self.assertEqual(self.st("g")["pending"]["event_id"],a)

    def test_identical_buried_mention_is_not_the_visible_speakers(self):
        self.rows["g"]=row("甲: @Muse 早",2,True)
        self.advance(.1)
        with d.transaction() as (states,_,roles):
            st=states["g"]
            d.recover(st,"g",st["recovery"],["@Muse 早","@Muse 早"],self.now)
        events=self.advance()
        self.assertEqual(len(events),2)
        self.assertEqual({e["reply_target"] for e in events},{None,"甲"})
        self.assertEqual(len({e["trigger"]["fp"] for e in events}),2)

    def test_bare_at_replied_before_media_can_still_see_the_question(self):
        self.rows["g"]=row("甲: @Muse",1)
        self.advance(.1)
        first,=self.advance(1.55)
        self.assertTrue(self.send(first["trigger"]["fp"],chat="g")["ok"])
        self.now=time.time()
        self.rows["g"]=row("甲: [图片]",2)
        self.advance(.1)
        self.rows["g"]=row("甲: 你觉得这张照片的颜色怎么样",3)
        self.advance(.1)
        second,=self.advance()
        self.assertEqual(first["thread_id"],second["thread_id"])
        self.assertEqual(second["reply_input"]["action"],"clarify")
        self.assertEqual(second["reply_target"],"甲")

    def test_new_speaker_during_navigation_cannot_cancel_claim(self):
        fp=self.ask("g","甲: @Muse 你好")
        def during(guard):
            self.rows["g"]=row("乙: @Muse 你好",2)
            guard()
            return True,"sent"
        self.assertTrue(self.send(fp,during,"g")["ok"])
        self.now=time.time()
        event,=self.advance()
        self.assertEqual(event["sender"],"乙")
        self.assertFalse(event["supersedes"])

    def test_two_distinct_questions_and_correct_latest_only(self):
        a=self.ask("g","甲: @Muse 明天几点开会？")
        b=self.ask("g","甲: @Muse 今天吃什么？")
        self.rows["g"]=row("甲: 更正一下，明天吃什么？",3)
        self.advance(.1)
        edited,=self.advance()
        self.assertEqual(edited["supersedes"],b)
        self.assertFalse(self.send(b,chat="g")["ok"])
        self.assertTrue(self.send(a,chat="g")["ok"])
        self.assertTrue(self.send(edited["trigger"]["fp"],chat="g")["ok"])

    def test_bare_mention_media_and_unpunctuated_followup(self):
        for i,msg in enumerate(["甲: @Muse","甲: [图片]","乙: 哈哈","丙: 吃饭没",
                                "甲: 你觉得这张照片的颜色怎么样"]):
            self.rows["g"]=row(msg,i+1)
            self.assertFalse(self.advance(.22))
        event,=self.advance()
        self.assertEqual(event["reply_target"],"甲")
        self.assertEqual(event["context_msgs"],["@Muse","[图片]","你觉得这张照片的颜色怎么样"])
        self.assertIn("乙: 哈哈",event["background_msgs"])
        self.assertEqual(event["reply_input"]["action"],"clarify")
        self.assertEqual(event["latest_related_content"],"你觉得这张照片的颜色怎么样")

    def test_other_speaker_does_not_break_followup_chain(self):
        a=self.ask("g","甲: @Muse 这个呢")
        b=self.ask("g","乙: @Muse 来啦")
        self.rows["g"]=row("甲: 它看起来好吃吗",3)
        self.advance(.1)
        event,=self.advance()
        self.assertEqual(event["supersedes"],a)
        self.assertTrue(self.send(b,chat="g")["ok"])
        self.assertEqual(event["latest_related_content"],"它看起来好吃吗")

    def test_stop_only_affects_speaker_not_group(self):
        a=self.ask("g","甲: @Muse 有空吗")
        b=self.ask("g","乙: @Muse 你好")
        self.rows["g"]=row("丙: 他说的是不要回复这句话",3)
        self.advance(.1)
        self.rows["g"]=row("乙: 不要回复",4)
        self.advance(.1)
        self.assertFalse(self.send(b,chat="g")["ok"])
        self.assertTrue(self.send(a,chat="g")["ok"])
        self.assertFalse(self.st("g").get("muted"))

    def test_continuous_is_per_person_renewal_and_closing(self):
        a=self.ask("g","甲: @Muse 开启连续对话")
        b=self.ask("g","乙: @Muse 开启连续对话")
        sessions=self.st("g")["sessions"]
        self.assertTrue(self.send(a,chat="g")["ok"])
        renewed=self.st("g")["sessions"]
        self.assertGreater(renewed["甲"],sessions["甲"])
        self.assertEqual(renewed["乙"],sessions["乙"])
        self.now=time.time()
        self.rows["g"]=row("丙: @Muse 你好",3)
        self.advance(.1)
        third,=self.advance()
        self.assertEqual(third["context_read"],6)
        self.assertFalse(third["continuous"])
        self.rows["g"]=row("甲: 不带提及也能听见吗",4)
        self.advance(.1)
        turn,=self.advance()
        self.assertTrue(turn["continuous"])
        self.assertEqual(turn["context_read"],15)
        self.rows["g"]=row("甲: 停止连续对话",5)
        self.advance(.1)
        close,=self.advance()
        self.assertTrue(close["continuous_stop"])
        self.assertEqual(list(self.st("g")["sessions"]),["乙"])
        self.assertTrue(self.send(b,chat="g")["ok"])
        self.rows["g"]=row("甲: 这句不唤醒",6)
        self.advance(.1)
        self.assertFalse(self.advance())
        self.advance(301)
        self.assertNotIn("sessions",self.st("g"))

    def test_legacy_continuous_and_two_line_turn(self):
        with d.transaction() as (states,_,roles):
            states["g"]["continuous"]=dict(sender="甲",until=self.now+300)
        a=self.ask("g","甲: 这周的书单呢？")
        self.rows["g"]=row("甲: 把书名都列出来",2)
        self.advance(.1)
        e,=self.advance()
        self.assertEqual(e["supersedes"],a)
        self.assertEqual([q["text"] for q in e["questions"]],["这周的书单呢？","把书名都列出来"])
        self.assertEqual(e["context_read"],15)

    def test_native_mention_only_once_in_a_batch(self):
        fp=self.ask("g","甲: @Muse 你在吗")
        with patch.object(sender.group_reply,"send",return_value=(True,"sent")) as mention, \
             patch.object(sender.listener,"checked_text",return_value=(True,"sent")) as plain:
            result=sender.deliver("g","@甲 你好",fp,extra=["@甲 你在干嘛"])
        self.assertTrue(result["completed"])
        self.assertEqual(result["parts_confirmed"],2)
        self.assertEqual(mention.call_args.args[:3],("g","甲","你好"))
        self.assertEqual(plain.call_args.args[:2],("g","你在干嘛"))
        self.assertTrue(d.echo(self.st("g"),"@甲 你好",0,time.time()))
        self.assertTrue(d.echo(self.st("g"),"你在干嘛",0,time.time()))
        self.assertFalse(self.send(fp,chat="g")["ok"])

    def test_partial_delivery_never_repeats_first_mention(self):
        fp=self.ask("g","甲: @Muse 聊聊天")
        with patch.object(sender.group_reply,"send",return_value=(True,"sent")), \
             patch.object(sender.listener,"checked_text",return_value=(False,"unknown")):
            result=sender.deliver("g","你好",fp,extra=["第二条"])
        self.assertEqual(result["parts_confirmed"],1)
        self.assertFalse(result["completed"])
        self.assertFalse(self.send(fp,chat="g")["ok"])

    def test_auto_notes_written_only_after_confirmed_reply(self):
        fp=self.ask(msg="我喜欢抹茶")
        self.assertFalse(self.send(fp,lambda guard:(False,"unknown"))["ok"])
        self.assertEqual(d.chat_memory.manage(self.home,"me","owner","list")["notes"],[])
        fp=self.ask(msg="我喜欢乌龙茶")
        self.assertTrue(self.send(fp)["ok"])
        self.assertEqual(d.chat_memory.manage(self.home,"me","owner","list")["notes"],["我喜欢乌龙茶"])

    def test_memory_switch_survives_coalesced_preference(self):
        self.rows["me"]=row("关闭自动记忆",1)
        self.assertFalse(self.advance(.1))
        self.rows["me"]=row("我喜欢绿茶",2)
        self.assertFalse(self.advance(.1))
        e,=self.advance()
        self.assertEqual(e["chat_memory"]["action"],"context")
        self.assertTrue(self.send(e["trigger"]["fp"])["ok"])
        book=d.chat_memory.manage(self.home,"me","owner","list")
        self.assertFalse(book["auto_enabled"])
        self.assertEqual(book["notes"],[])
        self.rows["me"]=row("开启自动记忆",3)
        self.advance(.1)
        self.assertEqual(self.advance()[0]["chat_memory"]["action"],"auto_on")

    def test_private_memory_commands_in_a_burst_apply_once_in_order(self):
        for count,msg in enumerate(("记住：喜欢绿茶","记住：喜欢红茶","忘记：喜欢绿茶"),1):
            self.rows["me"]=row(msg,count)
            self.assertFalse(self.advance(.1))
        e,=self.advance()
        self.assertEqual(e["chat_memory"]["action"],"forgotten")
        self.assertEqual(d.chat_memory.manage(self.home,"me","owner","list")["notes"],["喜欢红茶"])

    def test_queue_query_cannot_consume_or_confirm_a_task(self):
        a=self.ask("g","甲: @Muse 第一件")
        b=self.ask("g","乙: @Muse 第二件")
        self.assertEqual(len(poll.queue_status("g")["pending"]),2)
        self.assertFalse(poll.queue_status("无权限")["ok"])
        self.assertTrue(self.send(a,chat="g")["ok"])
        self.rows["g"]=row("乙: 算了",3)
        self.advance(.1)
        result=poll.queue_status("g")
        self.assertFalse(result["pending"])
        self.assertEqual({r["event_id"]:r["action"] for r in result["recent"]},
                         {a:"confirmed",b:"cancelled"})

    def test_twenty_simultaneous_questions_and_unrelated_chatter(self):
        batch=[]
        for i in range(20):
            self.rows["g"]=row(f"成员{i}: @Muse 一样的问题？",i+1)
            batch.extend(self.advance(.025))
        batch.extend(self.advance())
        for i in range(22):
            self.rows["g"]=row(f"路人: 哈哈{i}",i+21)
            self.assertFalse(self.advance(.02))
        self.assertEqual(len(batch),20)
        self.assertEqual(len(set(e["reply_target"] for e in batch)),20)
        for e in batch[::-1]:
            self.assertTrue(self.send(e["trigger"]["fp"],chat="g")["ok"])
        self.assertFalse(self.st("g").get("pending"))

    def test_native_prefix_is_added_only_by_sender_tool(self):
        m=sender.group_reply
        self.assertEqual(m.split_reply("甲","@甲 你好；你在干什么"),["你好；你在干什么"])
        self.assertEqual(m.split_reply("甲","你好\n@甲 干嘛呢"),["你好\n干嘛呢"])
        for who in ("all","所有人","unknown","甲\n乙","@Muse"):
            with self.assertRaises(m.MentionError):
                m.split_reply(who,"你好")
        with patch.object(m.subprocess,"check_output",side_effect=[b"1",b"2","@甲乙".encode(),b"2"]):
            with self.assertRaisesRegex(m.MentionError,"mention_name_mismatch"):
                m._copied_target(SimpleNamespace(_xdotool=lambda *args:None),"甲")
        with patch.object(m.subprocess,"check_output",return_value=b"1"):
            with self.assertRaisesRegex(m.MentionError,"mention_copy_not_fresh"):
                m._copied_target(SimpleNamespace(_xdotool=lambda *args:None),"甲")

    def test_poke_has_sender_and_never_eclipses_current_question(self):
        self.rows["g"]=row('"甲" 拍了拍 "Muse"')
        self.advance(.1)
        event,=self.advance()
        self.assertEqual(event["sender"],"甲")
        self.rows["g"]=row("甲: @Muse 你在干嘛")
        self.advance(.1)
        new,=self.advance()
        self.assertEqual(new["supersedes"],event["trigger"]["fp"])
        self.rows["g"]=row('"甲" 拍了拍 "Muse"')
        self.advance(.1)
        self.assertFalse(self.advance())
        self.assertEqual(self.st("g")["pending"]["event_id"],new["trigger"]["fp"])

    def test_outside_list(self):
        with patch.object(poll,"sample",return_value={"outside":row("private")}):
            poll.tick()
        self.assertNotIn("outside",d.load("snapshot.json",{}))
        self.assertFalse(self.send(chat="outside")["ok"])

    def test_ui_busy_does_not_hold_state(self):
        with d.lock(d.UI,0):
            self.assertTrue(self.ask("g","甲: @Muse 问题"))

    def test_repeat_after_reload(self):
        fp=self.ask()
        self.assertFalse(self.advance(4))
        self.assertEqual(self.st()["pending"]["event_id"],fp)

    def test_fast_reply_still_allows_one_followup(self):
        fp=self.ask("g","甲: @Muse 在吗")
        self.assertTrue(self.send(fp,chat="g")["ok"])
        self.rows["g"]=row("乙: 回答我",2)
        self.advance()
        self.assertNotIn("pending",self.st("g"))
        self.rows["g"]=row("甲: 回答我",3)
        self.advance()
        follow,=self.advance()
        self.assertEqual(follow["latest_related_content"],"回答我")
        self.assertTrue(self.send(follow["trigger"]["fp"],chat="g")["ok"])
        self.rows["g"]=row("甲: 还在吗",4)
        self.advance()
        self.assertFalse(self.advance())

    def test_expansion_recovers_buried_mention(self):
        self.rows["g"]=row("乙: 9",11,True)
        self.advance()
        with d.transaction() as (states,_,roles):
            st=states["g"]
            d.recover(st,"g",st["recovery"],["@Muse 早"]+list(map(str,range(10))),self.now)
        self.assertEqual(self.advance()[0]["trigger"]["text"],"@Muse 早")

    def test_multiline_echo(self):
        state={"last_self_send":dict(ts=self.now,content="第一行回复内容\n第二行回复内容")}
        self.assertTrue(d.echo(state,"第一行回复内容",0,self.now+4))
        self.assertFalse(d.echo(state,"第一行回复内容",1,self.now+4))

    def test_outdated_fulltext_after_six_chats(self):
        self.rows["g"]=row("乙: 短句",2,True)
        self.advance()
        job=self.st("g")["recovery"]
        for i in range(6):
            self.rows["g"]=row("乙: "+str(i),i+3,True)
            self.advance(.2)
        with d.transaction() as (states,_,roles):
            d.recover(states["g"],"g",job,["@Muse 迟到","短句"],self.now)
        self.assertNotIn("pending",self.st("g"))


if __name__=="__main__":
    unittest.main(verbosity=2)
