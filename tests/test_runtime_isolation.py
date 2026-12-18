"""Offline coordinated tests for both group workers and position ownership."""
import threading
import unittest
from unittest.mock import Mock

import test_ai
import test_easi
import test_swing as fixture
from safex_reader.easicoin import ExchangeError, RemoteError
from safex_reader.server import App
from safex_reader.source import PEER, SWING


class RuntimeIsolation(unittest.TestCase):
    def setUp(self):
        self.m=fixture.Multi()
        self.addCleanup(self.m.doCleanups)
        self.m.setUp()
        self.e,self.x=self.m.e,self.m.x

    def start_a(self):
        self.e.balance=dict(total="1000")
        self.e.arm(dict(fixture.RULES,max_strategies="unlimited"))
        self.e.armed["since"]-=15

    def restart(self):
        self.e.shutdown()
        self.e.ai.worker.join(1)
        app=App(self.m.root)
        self.addCleanup(app.store.close)
        e=app.engine
        e.source.account=dict(account_id="11")
        e.source.connected.set()
        e.client=self.x
        e.worker.is_alive=Mock(return_value=True)
        e.ai.client=Mock()
        e.ai.enabled=True
        e.ai.worker.is_alive=Mock(return_value=True)
        return e

    def append(self,*events):
        for ev in events:
            self.e.store.append(ev,account="11",peers=[PEER,SWING])
        self.e.process_batch()

    def test_btc_near_market_one_target_with_standard_footer(self):
        msg=("大饼\n50100附近小仓空\n损带50390\n目标 49200\n"
             "损失控制在总仓位的 0.4%以内（以损定仓）\n"
             "🔵单子遵循【以损定仓】去做，不是固定仓位\n"
             "🔵 严格执行止损，不扛单、不随意扩大仓位\n"
             "🔵上述内容仅供参考，不作为投资建议\n@所有人")
        self.m.arm(near_market=True,leverage="BTCUSDT=200")
        self.x.price="50100"
        proposal=fixture.arguments(msg,kind="plan",symbol="BTCUSDT",direction="SHORT",method=None,
                                   near=True,entry="50100",evidence="50100附近小仓空",
                                   stop="50390",targets=["49200"],risk="0.4")
        self.e.ai.client.responses.create.side_effect=[fixture.answer(proposal)]
        self.m.feed(1,msg)
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()["logs"])
        order=self.x.orders[0]
        self.assertEqual((order["side"],order["order_type"],order["qty"]),("Sell","Market","0.013"))
        self.m.advance(n=2)
        self.assertEqual(self.e.run["state"],"持仓中")
        self.assertEqual(fixture.D(self.e.run["first_loss"]),fixture.D("3.77"))
        self.assertEqual([(c["trigger_price"],c["qty"]) for c in self.x.stops],
                         [("49200","0.013"),("50390","0.013")])
        self.assertFalse(self.x.mutations)

    def test_change_of_key_during_inference_prevents_order(self):
        self.m.arm()
        def changed(**request):
            self.x.key="different-offline-credential"
            return fixture.model(**request)
        self.e.ai.client.responses.create.side_effect=changed
        self.m.feed(1,fixture.BPLAN)
        self.assertFalse(self.x.orders)
        self.assertIn("凭据",self.e.ai.status()["logs"][0]["detail"])

    def test_filtered_realtime_messages_only_log_reason(self):
        self.m.arm()
        self.m.feed(1,"sensitive-test-payload",indirect=True)
        self.e.ai.client.responses.create.assert_not_called()
        log=self.e.ai.status()["logs"][0]
        self.assertEqual(log["decision"],"跳过")
        self.assertNotIn("sensitive-test-payload",str(log))
        self.assertEqual(self.m.app.status()["messages"][0]["identity"],"间接来源")

    def test_waiting_order_poll_does_not_invalidate_cancellation(self):
        c=test_ai.AIEngine()
        c.setUp()
        self.addCleanup(c.doCleanups)
        self.addCleanup(c.tearDown)
        c.feed(test_ai.SHORT)
        c.e.tick()
        version=c.e.run["version"]
        c.feed("策略2取消吧",test_ai.call("cancel_entry",strategy="2"),defer=True)
        c.e.tick()
        self.assertEqual(version,c.e.run["version"])
        c.ai.pump()
        self.assertEqual(len(c.x.cancels),1,c.ai.status())

    def test_same_batch_explicit_reply_cancels_only_original_limit(self):
        self.m.arm()
        x=self.e.client=test_easi.Fake()
        msg=fixture.BPLAN.replace("2000市价","1990附近挂")
        self.append(fixture.event(1,msg),fixture.event(2,"ETH撤单",reply_to_id="1"))
        self.e.ai.jobs.join()
        self.e.ai.pump()
        self.e.ai.pump()
        self.assertEqual(len(x.orders),1)
        self.assertEqual(x.cancels,[x.orders[0]["order_link_id"]],self.e.ai.status())
        self.assertFalse(self.e.ai.inflight)

    def test_no_target_rebinding_for_untagged_action_in_same_batch(self):
        self.m.arm()
        x=self.e.client=test_easi.Fake()
        msg=fixture.BPLAN.replace("2000市价","1990附近挂")
        self.append(fixture.event(1,msg),fixture.event(2,"ETH撤单"))
        self.e.ai.jobs.join()
        self.e.ai.pump()
        self.e.tick()
        self.e.ai.pump()
        self.assertFalse(x.cancels)

    def test_protection_works_while_capture_and_model_temporarily_unavailable(self):
        self.m.arm()
        self.m.feed(1,fixture.BPLAN)
        self.m.advance()
        self.x.price="2111"
        self.x.half("P1","2100")
        self.e.source.connected.clear()
        self.e.ai.enabled=False
        self.m.advance(n=2)
        self.assertTrue(self.e.run["half_done"])
        self.assertEqual(self.e.run["body"]["stop_loss"],"2000")
        self.assertEqual(len(self.x.orders),1)

    def test_explicit_disarm_prevents_automatic_protection_change(self):
        self.m.arm()
        self.m.feed(1,fixture.BPLAN)
        self.m.advance()
        self.x.price="2111"
        self.x.half("P1","2100")
        before=len(self.x.mutations)
        self.e.disarm(SWING)
        retries={}
        for _ in range(4):
            self.e.supervise(self.e.run,retries)
        self.assertEqual(len(self.x.mutations),before)
        self.assertTrue(self.e.run["review"])

    def test_no_limit_cancellation_due_to_connection_loss_alone(self):
        self.m.arm()
        x=self.e.client=test_easi.Fake()
        self.m.feed(1,fixture.BPLAN.replace("2000市价","1990附近挂"))
        self.e.source.connected.clear()
        self.e.tick()
        self.assertFalse(x.cancels)
        self.e.disarm(SWING)
        self.e.tick()
        self.assertEqual(len(x.cancels),1)

    def test_restart_reconciles_both_groups_independently_without_a_write(self):
        a=self.m.primary(cap="unlimited")
        self.m.arm()
        self.m.feed(2,fixture.BPLAN)
        self.m.advance(self.e.runs_for(SWING)[0]["id"])
        self.x.stops=[o for o in self.x.stops if o["pz_link_id"]!=a["pz_link_id"]]
        before=list(self.x.mutations)
        e=self.restart()
        self.assertEqual(len(e.recovery),2)
        e.resume_if_ready()
        e.resume_swing()
        e.reconcile_one()
        e.reconcile_one()
        self.assertTrue(e.armed and e.swing_arm)
        self.assertTrue(e.runs_for(PEER)[0]["review"])
        self.assertEqual(e.runs_for(SWING)[0]["state"],"持仓中")
        self.assertFalse(e.recovery)
        self.assertEqual(len(self.x.orders),2)
        self.assertEqual(self.x.mutations,before)

    def test_balance_timeout_retries_without_replaying_an_order(self):
        self.m.arm()
        e=self.restart()
        self.x.wallet=Mock(side_effect=[RemoteError("timeout"),(1000,900)])
        e.resume_swing()
        self.assertTrue(e.swing_pending)
        self.assertFalse(e.swing_arm)
        e.resume_swing()
        self.x.wallet.assert_called_once()
        e.swing_retry=0
        e.resume_swing()
        self.assertTrue(e.swing_arm)
        self.assertFalse(self.x.orders)

    def test_explicit_stop_during_reconciliation_revokes_grant(self):
        self.m.arm()
        self.m.feed(1,fixture.BPLAN)
        self.m.advance()
        e=self.restart()
        e.resume_swing()
        old=self.x.positions
        def stop(symbol):
            e.disarm(SWING)
            return old(symbol)
        self.x.positions=Mock(side_effect=stop)
        e.reconcile_one()
        self.assertFalse(e.swing_arm or e.swing_pending or e.recovery)
        self.assertTrue(e.run["review"])
        self.assertFalse(e.run.get("recovery_pending"))
        self.assertEqual(len(self.x.orders),1)

    def test_restart_business_error_disarms_only_that_group(self):
        self.m.arm()
        e=self.restart()
        self.x.wallet=Mock(side_effect=ExchangeError(1234))
        e.resume_swing()
        self.assertFalse(e.swing_pending or e.swing_arm)
        self.assertIn("1234",e.swing_problem)
        self.assertFalse(e.account_problem)

    def test_only_verified_local_end_can_disambiguate_b(self):
        self.m.arm()
        self.m.feed(1,fixture.BPLAN)
        self.m.advance()
        self.m.feed(2,"ETH平仓",reply_to_id="1")
        self.assertFalse(self.x.pos)
        self.m.feed(3,fixture.BPLAN.replace("2200","2201"))
        self.m.advance()
        self.m.feed(4,"ETH平仓")
        self.assertFalse(self.x.pos,self.e.ai.status()["logs"])
        self.assertEqual(self.x.orders[-1]["pz_link_id"],"P3")

    def test_cross_group_parallel_inference_single_writer(self):
        self.start_a()
        self.m.arm()
        a=threading.Event()
        go=threading.Event()
        b=threading.Event()
        def delayed(**request):
            if request["tools"][0]["name"]!="read_swing":
                a.set()
                if not go.wait(3):
                    raise AssertionError("timed out waiting for group B")
            else:
                b.set()
            return fixture.model(**request)
        self.e.ai.client.responses.create.side_effect=delayed
        try:
            self.append(fixture.event(1,fixture.LONG,PEER))
            self.assertTrue(a.wait(2))
            self.append(fixture.event(1,fixture.BPLAN))
            self.assertTrue(b.wait(2))
            self.e.ai.jobs.queues[SWING].join()
            self.assertFalse(self.x.orders)
            self.e.ai.pump()
            self.assertEqual(len(self.x.orders),1)
            self.assertTrue(self.e.runs_for(SWING))
        finally:
            go.set()
        self.e.ai.jobs.join()
        self.e.ai.pump()
        self.assertEqual(len(self.x.orders),2)
        self.assertTrue(self.e.runs_for(PEER))
        for row in self.e.ai.status()["logs"]:
            for key in ("receive_ms","queue_ms","model_ms","execute_ms","total_ms"):
                self.assertGreaterEqual(row[key],0)

    def test_history_before_grant_cannot_acquire_post_grant_authority(self):
        ev=fixture.event(1,fixture.BPLAN)
        self.e.store.append(dict(ev,capture_origin="history",change_hint="snapshot"),account="11",peers=[SWING])
        self.m.arm()
        self.e.store.append(ev,account="11",peers=[SWING],verified_live=True)
        self.e.process_batch()
        self.e.ai.jobs.join()
        self.e.ai.pump()
        self.e.ai.client.responses.create.assert_not_called()
        self.assertFalse(self.x.orders)

    def test_history_then_explicit_live_after_grant_processed_once(self):
        self.m.arm()
        ev=fixture.event(1,fixture.BPLAN)
        self.e.store.append(dict(ev,capture_origin="history",change_hint="snapshot"),account="11",peers=[SWING])
        self.e.process_batch()
        self.e.store.append(ev,account="11",peers=[SWING],verified_live=True)
        self.e.store.append(ev,account="11",peers=[SWING],verified_live=True)
        self.e.process_batch()
        self.e.ai.jobs.join()
        self.e.ai.pump()
        self.assertEqual(len(self.x.orders),1,self.e.ai.status())
        self.e.ai.client.responses.create.assert_called_once()

    def test_failure_in_first_cycle_leaves_worker_alive(self):
        self.e.process_batch=Mock(side_effect=RuntimeError("synthetic"))
        self.e.store.wakeup.wait=Mock(side_effect=lambda *_:self.e.stopping.set())
        self.e.loop()
        self.assertTrue(self.e.account_problem)
        self.assertIsNotNone(self.e.heartbeat_age())


    def test_ownership_mismatch_quarantines_only_that_position(self):
        self.m.arm()
        self.m.feed(1,fixture.BPLAN)
        self.m.advance()
        with self.e.db:
            self.e.db.execute("UPDATE owners SET run_id='unrelated' WHERE kind='pz' AND token='P1'")
        e=self.restart()
        e.resume_swing()
        e.reconcile_one()
        self.assertTrue(e.swing_arm)
        self.assertTrue(e.run["review"])
        self.assertFalse(e.recovery or e.account_problem)
        self.assertEqual(e.db.execute("SELECT run_id FROM owners WHERE kind='pz'").fetchone()[0],"unrelated")

    def test_entry_owner_conflict_and_missing_link_only_quarantine_affected_runs(self):
        self.m.arm()
        for i in (1,2,3):
            self.m.feed(i,fixture.BPLAN.replace("2200",str(2200+i)))
            self.m.advance(list(self.e.runs)[-1])
        first,second,third=self.e.runs.values()
        with self.e.db:
            self.e.db.execute("UPDATE owners SET run_id='other' WHERE kind='order' AND token=?",
                              (first["order_id"],))
            self.e.db.execute("DELETE FROM owners WHERE kind='link' AND token=?",
                              (second["body"]["order_link_id"],))
        e=self.restart()
        e.resume_swing()
        for _ in range(3):
            e.reconcile_one()
        self.assertTrue(e.swing_arm)
        self.assertFalse(e.recovery or e.account_problem)
        for before in (first,second):
            self.assertTrue(e.runs[before["id"]]["review"])
            self.assertIn("委托号归属不符",e.runs[before["id"]]["detail"])
        self.assertFalse(e.runs[third["id"]].get("review"))
        self.assertEqual(len(self.x.orders),3)

    def test_group_a_bad_balance_does_not_clear_group_b_restore(self):
        self.start_a()
        self.m.arm()
        e=self.restart()
        self.x.wallet=Mock(side_effect=[ExchangeError(1234),(1000,900)])
        e.resume_if_ready()
        e.resume_swing()
        self.assertTrue(e.swing_arm and e.group_issue(PEER))
        self.assertFalse(e.armed or e.account_problem)
        self.assertFalse(self.x.orders)

    def test_disarm_permanently_drops_untriggered_add(self):
        self.m.primary(cap="unlimited")
        self.assertTrue(self.e.run["can_add"])
        self.e.disarm(PEER)
        self.start_a()
        self.x.price="1980"
        self.e.tick()
        self.assertFalse(self.e.run["can_add"])
        self.assertEqual(len(self.x.orders),1)

    def test_anonymous_followup_requires_specific_consent_and_never_mixes_known_authors(self):
        from safex_reader.assistant import authorized_followup
        from safex_reader.easicoin import policy
        ev=fixture.event(1,fixture.LONG,PEER,sender_id=None)
        update=fixture.event(2,"策略1平仓",PEER,sender_id=None)
        for mode,via_label,via_reply in (("deny",False,False),("reply",False,True),("unique",True,True)):
            rules=policy(dict(anonymous_followups=mode,symbols="ETHUSDT",leverage=200,percent="1"))
            arm=dict(rules=rules)
            self.assertEqual(authorized_followup(arm,ev,update),via_label)
            self.assertEqual(authorized_followup(arm,ev,dict(update,reply_to_id="1")),via_reply)
            self.assertFalse(authorized_followup(arm,ev,dict(update,reply_to_id="999")))
            self.assertFalse(authorized_followup(arm,ev,dict(update,sender_id="user:44",reply_to_id="1")))
            self.assertFalse(authorized_followup(arm,dict(ev,peer_id=SWING),dict(update,peer_id=SWING,reply_to_id="1")))
            self.assertTrue(authorized_followup(arm,dict(ev,sender_id="user:44"),dict(update,sender_id="user:44")))

    def test_label_reuse_requires_explicit_reply_to_manage(self):
        self.e.balance=dict(total="1000")
        self.e.arm(dict(fixture.RULES,max_strategies="unlimited",reuse_labels=True))
        self.e.armed["since"]-=15
        for i,message in enumerate((fixture.LONG,fixture.LONG.replace("2100","2150")),1):
            self.m.feed(i,message,PEER)
            self.m.advance(self.e.runs_for(PEER)[-1]["id"],n=1)
        self.assertEqual(len(self.x.orders),2)
        self.e.ai.client.responses.create.side_effect=lambda **kwargs:fixture.answer(dict(strategy="1"),"close_position")
        self.m.feed(3,"策略1平仓",PEER)
        self.assertEqual(len(self.x.orders),2)
        self.m.feed(4,"策略1平仓",PEER,reply_to_id="2")
        self.assertEqual(set(self.x.pos),{"P1"})

    def test_no_automatic_repost_when_partial_tp_writes_fail(self):
        self.m.arm()
        self.m.feed(1,fixture.BPLAN)
        self.m.advance(n=1)
        self.x.partial_tp=Mock(side_effect=RemoteError("timeout"))
        self.e.supervise(self.e.run,{})
        self.assertTrue(self.e.run["review"])
        self.assertIn("半仓",self.e.run["detail"])
        self.e.supervise(self.e.run,{})
        self.x.partial_tp.assert_called_once()

    def test_price_review_never_reuses_pending_full_exposure(self):
        self.m.primary(cap=1)
        e=self.restart()
        e.resume_if_ready()
        self.assertTrue(e.armed)
        self.assertTrue(e.run["recovery_pending"])
        fields=dict(e.run["fields"],strategy_label="2",take_profit="2122")
        with self.assertRaisesRegex(ValueError,"策略上限"):
            e.check_duplicate(fields)
        e.reconcile_one()
        self.assertFalse(e.run.get("review"))
        self.assertFalse(e.run["can_add"])
