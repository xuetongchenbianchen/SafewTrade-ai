"""Synthetic SafeW events, temporary SQLite, fake model and fake venues only."""
import hashlib
import json
import time
import unittest
from types import SimpleNamespace

import test_ai as a
import test_swing as b
from safex_reader import swing_ai
from safex_reader.easicoin import Blocked
from safex_reader.source import PEER, SWING


class ProviderError(Exception):
    def __init__(self,status,**headers):
        super().__init__("private-upstream-body")
        self.status_code=status
        self.response=SimpleNamespace(headers=headers)
        self.request_id="private-request-id"


class FollowupSafety(unittest.TestCase):
    def primary(self):
        t=a.AIEngine()
        self.addCleanup(t.doCleanups)
        t.setUp()
        self.addCleanup(t.tearDown)
        return t

    def swing(self):
        m=b.Multi()
        self.addCleanup(m.doCleanups)
        m.setUp()
        m.arm()
        return m

    def pending(self,m,*events):
        for ev in events:
            m.e.store.append(ev,account="11",peers=[SWING,PEER])
        m.e.process_batch()
        m.e.ai.jobs.join()

    def pair(self):
        m=self.swing()
        m.feed(1,b.SINGLE)
        m.advance()
        m.feed(2,b.BPLAN.replace("2000市价","2001市价"))
        m.advance(list(m.e.runs)[-1])
        self.assertEqual(set(m.x.pos),{"P1","P2"})
        return m

    def test_ambiguous_exit_cannot_follow_an_earlier_targeted_exit(self):
        m=self.pair()
        self.pending(m,b.event(3,"ETH平仓",reply_to_id="2"),b.event(4,"ETH平仓"))
        m.e.ai.pump()
        m.e.ai.pump()
        self.assertEqual([o["pz_link_id"] for o in m.x.orders if o.get("reduce_only")],["P2"])
        self.assertEqual(list(m.x.pos),["P1"])
        self.assertIn("不唯一",m.e.ai.status()["logs"][0]["detail"])
        # Only a fresh message may use the now-unique target.
        m.feed(5,"ETH平仓")
        self.assertEqual(m.x.orders[-1]["pz_link_id"],"P1")
        self.assertFalse(m.x.pos)

    def test_arrival_during_close_stays_ambiguous_until_the_next_message(self):
        m=self.pair()
        self.pending(m,b.event(3,"ETH平仓",reply_to_id="2"))
        # The reader can commit #4 before the engine finishes #3. Delay
        # process_batch until the P2 finalization has been committed.
        m.e.store.append(b.event(4,"ETH平仓"),account="11",peers=[SWING])
        m.e.ai.pump()
        self.assertEqual(list(m.x.pos),["P1"])
        self.pending(m)
        m.e.ai.pump()
        self.assertEqual([o["pz_link_id"] for o in m.x.orders if o.get("reduce_only")],["P2"])
        m.feed(5,"ETH平仓")
        self.assertFalse(m.x.pos)

    def test_inflight_plan_withdrawn_before_dispatch_cannot_retarget_exit(self):
        m=self.swing()
        m.feed(1,b.SINGLE)
        m.advance()
        self.pending(m,b.event(2,b.BPLAN.replace("2000市价","2001市价")),b.event(3,"ETH平仓"))
        m.e.store.append(dict(account_id="11",peer_id=SWING,message_id="2",
                              event_kind="message_delete",capture_origin="live"),account="11",peers=[SWING])
        m.e.ai.pump()
        m.e.ai.pump()
        self.assertEqual(len(m.x.orders),1)
        self.assertIn("同币原单",m.e.ai.status()["logs"][0]["detail"])
        self.pending(m,b.event(4,b.BPLAN.replace("ETH","SOL")),b.event(5,"ETH平仓"))
        m.e.ai.pump()
        m.e.ai.pump()
        self.assertEqual(m.x.orders[-1]["pz_link_id"],"P1")
        self.assertNotIn("P1",m.x.pos)

    def test_deleted_or_quarantined_original_still_counts_for_ambiguity(self):
        m=self.pair()
        self.pending(m,b.event(3,"ETH平仓"))
        rid=list(m.e.runs)[-1]
        m.e.store.append(dict(account_id="11",peer_id=SWING,message_id="2",
                              event_kind="message_delete",capture_origin="live"),account="11",peers=[SWING])
        m.e.ai.pump()
        m.e.fail("synthetic review",rid)
        m.feed(4,"ETH平仓")
        m.feed(5,"ETH平仓",reply_to_id="2")
        self.assertEqual(len(m.x.orders),2)
        self.assertEqual(set(m.x.pos),{"P1","P2"})
        m.feed(6,"ETH平仓",reply_to_id="1")
        self.assertEqual(m.x.orders[-1]["pz_link_id"],"P1")
        self.assertEqual(list(m.x.pos),["P2"])

    def test_cancelled_zero_fill_releases_only_future_symbol_commands(self):
        m=self.swing()
        m.feed(1,b.SINGLE)
        m.advance()
        def park(order):
            m.x.orders.append(order)
            m.x.history[order["order_link_id"]]=dict(order,order_id="L",order_status="New",
                                                       cum_exec_qty="0",reduce_only=False,pz_link_id="")
            return "L",None
        m.x.create=park
        m.x.cancel=lambda _,link:m.x.history[link].update(order_status="Cancelled")
        m.feed(2,b.SINGLE.replace("2000市价","1990附近挂"))
        rid=list(m.e.runs)[-1]
        m.advance(rid,1)
        m.feed(3,"ETH撤单",reply_to_id="2")
        self.pending(m,b.event(4,"ETH平仓"))
        m.advance(rid,1)
        del m.x.create
        row=m.e.db.execute("SELECT active,value FROM strategy_runs WHERE id=?",(rid,)).fetchone()
        self.assertEqual(row[0],0)
        self.assertIs(json.loads(row[1])["zero_fill_confirmed"],True)
        m.e.ai.pump()
        self.assertEqual(list(m.x.pos),["P1"])
        # A pre-upgrade zero terminal without proof cannot disambiguate.
        with m.e.db:
            m.e.db.execute("UPDATE strategy_runs SET value=json_remove(value,'$.zero_fill_confirmed') WHERE id=?",(rid,))
        m.feed(5,"ETH平仓")
        self.assertEqual(list(m.x.pos),["P1"])
        with m.e.db:
            m.e.db.execute("UPDATE strategy_runs SET value=? WHERE id=?",(row[1],rid))
        m.feed(6,"ETH平仓")
        self.assertFalse(m.x.pos,m.e.ai.status())
        self.assertEqual(m.x.orders[-1]["pz_link_id"],"P1")

    def test_cancel_only_same_unfilled_limit_when_status_advances(self):
        t=self.primary()
        t.feed(a.SHORT)
        self.assertEqual(t.e.run["state"],"查单中")
        t.feed("策略2撤单",a.call("cancel_entry",strategy="2"),defer=True)
        t.e.tick()
        self.assertEqual(t.e.run["state"],"等待成交")
        t.ai.pump()
        self.assertEqual(t.x.cancels,[t.x.orders[0]["order_link_id"]])

    def test_cancel_cannot_jump_to_a_different_venue_order(self):
        t=self.primary()
        t.feed(a.SHORT)
        t.feed("策略2撤单",a.call("cancel_entry",strategy="2"),defer=True)
        t.e.save(dict(t.e.run,order_id="different"),"等待成交","changed order")
        t.x.row["order_id"]="different"
        t.ai.pump()
        self.assertFalse(t.x.cancels)

    def test_cancel_future_add_preserves_the_first_limit_and_its_state(self):
        t=self.primary()
        t.feed(a.SHORT)
        t.feed("策略2取消补仓",a.call("cancel_add",strategy="2"),defer=True)
        t.e.tick()
        t.ai.pump()
        self.assertFalse(t.e.run["can_add"])
        self.assertEqual(t.e.run["state"],"等待成交")
        self.assertFalse(t.x.cancels)
        t.x.fill()
        t.x.price="2030"
        t.e.tick()
        self.assertEqual(len(t.x.orders),1)

    def test_only_a_matching_authorized_control_holds_the_price_trigger(self):
        t=self.primary()
        t.position()
        for author in ("user:999",None):
            t.feed("策略1取消补仓",a.call("cancel_add",strategy="1"),author=author,defer=True)
            self.assertFalse(t.ai.pending_reductions(t.e.run))
        t.feed("策略1取消补仓",a.call("cancel_add",strategy="1"),defer=True)
        self.assertTrue(t.ai.pending_reductions(t.e.run))
        t.x.price="1980"
        t.e.tick()
        self.assertTrue(t.ai.pump(allow_entry=False))
        self.assertFalse(t.e.run["can_add"])
        self.assertFalse(t.ai.pending_reductions(t.e.run))
        self.assertEqual(len(t.x.orders),1)

    def test_deferred_entries_keep_peer_order_without_spinning(self):
        m=self.swing()
        m.e.arm(b.RULES)
        m.e.armed["since"]-=15
        m.feed(1,b.SINGLE)
        m.advance()
        self.pending(m,b.event(1,b.LONG,PEER),b.event(2,b.LONG,PEER),b.event(2,"ETH平仓"))
        m.e.store.wakeup.clear()
        self.assertTrue(m.e.ai.pump(allow_entry=False))
        self.assertEqual(len(m.x.orders),2)
        self.assertEqual(m.x.orders[-1]["pz_link_id"],"P1")
        self.assertFalse(m.e.ai.pump(allow_entry=False))
        self.assertFalse(m.e.store.wakeup.is_set())
        self.assertTrue(m.e.ai.pump())
        self.assertEqual(m.e.run["event"]["message_id"],"1")
        self.assertTrue(m.e.ai.pump())
        self.assertFalse(m.e.ai.inflight)
        self.assertEqual(len(m.x.orders),3)

    def test_add_cannot_be_overtaken_by_a_later_exit_in_its_peer(self):
        m=self.swing()
        m.feed(1,b.SINGLE.replace("损带","1980附近补头仓一倍\n损带"))
        m.advance()
        m.x.price="1980"
        self.pending(m,b.event(2,"ETH市价补仓"),b.event(3,"ETH平仓"))
        m.e.store.wakeup.clear()
        self.assertFalse(m.e.ai.pump(allow_entry=False))
        self.assertFalse(m.e.store.wakeup.is_set())
        self.assertEqual(len(m.x.orders),2)
        self.assertEqual(m.x.orders[1]["stop_order_type"],"Stop")
        self.assertEqual(list(m.x.pos),["P1"])

    def test_withheld_plans_and_past_tense_add_are_blocked(self):
        for tail in ("已出局","这单先放弃","历史单已结束","这单仅作演示","等我确认才可以进场",
                     "止盈后再入","已撤","见信号再做","此单已平","已离场","合约还没开","站稳再做",
                     "等我确认","这单先作参考","此单失效","此单撤回","严禁跟单","此单勿跟",
                     "请勿跟进","这单先停","撤掉","取消","明天再做","这单先等等"):
            text=b.SINGLE+"\n"+tail
            proposal=b.arguments(text,**b.FIXTURES[b.SINGLE],evidence="2000市价多")
            with self.subTest(tail=tail),self.assertRaises(Blocked):
                swing_ai.validate(proposal,text)
        m=self.swing()
        m.feed(1,b.SINGLE.replace("损带","1980附近补头仓一倍\n损带"))
        m.advance()
        m.x.price="1980"
        m.e.ai.client.responses.create.side_effect=[
            b.answer(b.arguments("ETH补了",kind="add_now",symbol="ETHUSDT")),
            b.answer(b.arguments(text,**b.FIXTURES[b.SINGLE]))]
        m.feed(2,"ETH补了",reply_to_id="1")
        m.feed(3,text)
        self.assertEqual(len(m.x.orders),2)
        self.assertEqual(m.x.orders[1]["stop_order_type"],"Stop")
        self.assertTrue(m.e.run["can_add"])

    def test_one_timeout_retry_counts_twice_but_dispatches_once(self):
        t=self.primary()
        api=t.bot.responses.create
        api.side_effect=[TimeoutError("secret-timeout"),a.reply(a.entry(a.MARKET))]
        t.feed()
        row=t.ai.status()["logs"][0]
        self.assertEqual((api.call_count,len(t.ai.times),row["attempts"],len(t.x.orders)),(2,2,2,1))
        self.assertEqual(len(row["task_id"]),12)
        self.assertIn("网络超时",row["model_trace"])
        self.assertIn("重试",row["model_trace"])
        self.assertNotIn("secret-timeout",str(row))

    def test_retries_redact_failures_and_leave_invalid_outputs_alone(self):
        m=self.swing()
        api=m.e.ai.client.responses.create
        api.side_effect=[ProviderError(429,**{"retry-after":"0"}),ProviderError(503),ProviderError(401),
                         ProviderError(503,**{"retry-after":"90"}),
                         b.answer(b.arguments(b.SINGLE,**dict(b.FIXTURES[b.SINGLE],stop="1910")))]
        m.feed(1,b.SINGLE)
        row=m.e.ai.status()["logs"][0]
        self.assertEqual((row["attempts"],row["tool"]),(2,"模型服务"))
        for part in ("HTTP 429","HTTP 503",hashlib.sha256(b"private-request-id").hexdigest()[:12]):
            self.assertIn(part,row["model_trace"])
        self.assertNotIn("private-",str(row))
        for mid in (2,3,4):
            m.feed(mid,b.SINGLE)
            self.assertEqual(m.e.ai.status()["logs"][0]["attempts"],1)
        self.assertEqual(api.call_count,5)
        self.assertFalse(m.x.orders)

    def test_server_error_recovers_using_the_same_b_message_once(self):
        m=self.swing()
        api=m.e.ai.client.responses.create
        api.side_effect=[ProviderError(503),b.answer(b.arguments(b.SINGLE,**b.FIXTURES[b.SINGLE]))]
        m.feed(1,b.SINGLE)
        row=m.e.ai.status()["logs"][0]
        self.assertEqual((api.call_count,row["attempts"],len(m.x.orders)),(2,2,1))
        self.assertEqual(api.call_args_list[0],api.call_args_list[1])
        self.assertIn("HTTP 503",row["model_trace"])
        self.assertEqual(len(m.e.book.read("11")["plans"]),1)

    def test_inactive_a_must_recheck_capture_epoch_before_retry(self):
        t=self.primary()
        t.e.disarm()
        def reconnect(**request):
            t.e.source.set("connecting","test")
            t.e.source.set("capturing","test")
            raise TimeoutError()
        t.bot.responses.create.side_effect=reconnect
        t.feed()
        self.assertEqual(t.bot.responses.create.call_count,1)
        self.assertIn("会话",t.ai.status()["logs"][0]["detail"])
        self.assertFalse(t.x.orders)

    def test_timeout_retry_requires_budget_authorization_and_same_message(self):
        m=self.swing()
        api=m.e.ai.client.responses.create
        m.e.swing_arm["since"]-=150
        api.side_effect=ProviderError(502)
        m.feed(1,b.SINGLE,age=118)
        def edited(**request):
            m.e.store.append(b.event(2,"撤回",edited_at=int(time.time()),change_hint="edit"),
                             account="11",peers=[SWING])
            raise ProviderError(500)
        api.side_effect=edited
        m.feed(2,b.SINGLE)
        def reconnect(**request):
            m.e.source.set("connecting","test")
            m.e.source.set("capturing","test")
            raise ProviderError(503)
        api.side_effect=reconnect
        m.feed(3,b.SINGLE)
        def stop(**request):
            m.e.disarm(SWING)
            raise TimeoutError()
        api.side_effect=stop
        m.feed(4,b.SINGLE)
        self.assertEqual(api.call_count,4)
        self.assertEqual(len(m.e.ai.times),4)
        self.assertFalse(m.x.orders)
