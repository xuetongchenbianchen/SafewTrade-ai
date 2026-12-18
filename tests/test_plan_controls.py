"""Preflight races, legacy consent and shutdown during a conditional withdrawal."""
import json
import unittest
from unittest.mock import patch

import test_planned_adds as plans
import test_runtime_isolation as runtime
from safex_reader.source import PEER, SWING


class PlanControls(unittest.TestCase):
    def setUp(self):
        self.t=plans.PlannedAdds()
        self.addCleanup(self.t.doCleanups)
        self.t.setUp()
        self.e,self.x=self.t.e,self.t.x

    def restart(self):
        # The production process loads the same API client during initialization.
        # Inject this fake there so that no outbound calls are possible.
        self.e.credential.write_text("{}")
        with patch("safex_reader.engine.Exchange",return_value=self.x):
            return runtime.RuntimeIsolation.restart(self.t)

    def test_price_crossing_during_last_holding_read_never_sends_a_stop(self):
        rid=self.t.start()
        self.e.tick()
        original=self.e.holding
        def crossed(*args,**kwargs):
            value=original(*args,**kwargs)
            self.x.price="1979"
            return value
        with patch.object(self.e,"holding",side_effect=crossed):
            self.e.tick()
        self.assertFalse(self.e.runs[rid]["can_add"])
        self.assertIn("提交前行情",self.e.run["detail"])
        self.x.price="2000"
        self.t.m.advance()
        self.assertEqual(len(self.x.writes),1)
        self.e.holding(self.e.run)

    def test_stop_then_restart_before_next_poll_removes_only_the_plan(self):
        link=self.t.planned(self.t.start())
        self.e.disarm(PEER)
        self.assertFalse(self.x.cancels)
        e=self.restart()
        self.assertFalse(e.armed or e.pending_resume)
        self.assertTrue(e.run.get("withdraw_only"))
        e.tick()
        e.tick()
        self.assertEqual(self.x.cancels,[link])
        self.assertTrue(e.run["review"])
        self.assertFalse(e.run.get("add_plan"))
        self.assertEqual(len(self.x.orders),2)
        self.assertTrue(self.x.pos)
        self.assertEqual(len(self.x.stops),2)

    def test_stop_during_recovery_does_not_abandon_a_live_order(self):
        link=self.t.planned(self.t.start(SWING,plans.B_SINGLE),quantity="0.20")
        e=self.restart()
        self.assertTrue(e.recovery)
        e.disarm(SWING)
        self.assertFalse(e.recovery or e.swing_pending)
        e.tick()
        e.tick()
        self.assertEqual(self.x.cancels,[link])
        self.assertTrue(e.run["review"])
        self.assertFalse(e.run.get("add_plan"))
        self.assertFalse(self.x.mutations)

    def test_confirm_late_fill_after_stopped_session_without_resending_cancel(self):
        link=self.t.planned(self.t.start())
        self.x.defer_cancel=True
        self.e.disarm()
        self.e.tick()
        self.assertEqual(self.x.cancels,[link])
        e=self.restart()
        e.tick()
        self.x.execute(link)
        e.tick()
        self.assertTrue(e.run["review"])
        self.assertEqual(e.run["last_add"]["status"],"Filled")
        self.assertEqual(self.x.cancels,[link])
        self.assertEqual(len(self.x.orders),2)

    def test_previous_grants_allow_entries_without_unattended_plans(self):
        self.e.balance=dict(total="1000")
        self.e.arm(plans.f.RULES)
        self.t.m.arm()
        for table in ("live_state","group_state"):
            grant=json.loads(self.e.db.execute("SELECT authorization FROM "+table).fetchone()[0])
            del grant["add_mode"]
            with self.e.db:
                self.e.db.execute("UPDATE "+table+" SET authorization=?",(json.dumps(grant),))
        e=self.restart()
        e.resume_if_ready()
        e.resume_swing()
        self.assertIsNone(e.armed["add_mode"])
        self.assertIsNone(e.swing_arm["add_mode"])
        for arm in (e.armed,e.swing_arm):
            arm["since"]-=15
        del e.ai.worker.is_alive
        e.ai.worker.start()
        self.addCleanup(e.ai.worker.join,1)
        self.addCleanup(e.stopping.set)
        e.ai.client.responses.create.side_effect=plans.f.model
        self.t.m.e=e
        self.t.m.feed(1,plans.f.LONG,PEER)
        self.t.m.advance(n=3)
        self.t.m.feed(2,plans.B_LONG,SWING)
        self.assertEqual(len(e.runs),2,str(e.ai.status()["logs"])[:600])
        for rid in e.runs:
            self.t.m.advance(rid,n=6)
            self.assertFalse(e.runs[rid]["can_add"])
        self.assertEqual(len(self.x.orders),2)
        self.assertFalse(self.x.plans)

    def test_previous_panel_cannot_enable_early_add_without_current_terms(self):
        self.e.configure_swing(plans.f.CFG)
        args=dict(consent=True,trust_group=True,rules=self.e.swing_rules,message_scope="publisher_text_v3",
                  peer=SWING,account="11",confirm="确认实盘跟单")
        with self.assertRaisesRegex(plans.f.Blocked,"计划限价单"):
            self.t.m.app.action("/swing-arm",args)
        self.assertFalse(self.e.swing_arm)
        self.t.m.app.action("/swing-arm",dict(args,add_mode="Limit"))
        self.assertEqual(self.e.swing_arm["add_mode"],"Limit")

    def test_public_status_provides_progress_without_internal_fingerprint(self):
        link=self.t.planned(self.t.start())
        state=self.e.status()
        for run in (state["current"],state["runs"][0]):
            plan=run["add_plan"]
            self.assertEqual(plan["body"]["order_link_id"],link)
            self.assertEqual(plan["status"],"Untriggered")
            self.assertNotIn("estimate",plan)
            self.assertNotIn("key_id",plan)
        self.assertIn("key_id",self.e.run["add_plan"])

    def test_b_cancel_add_message_after_activation_stops_unfilled_limit(self):
        link=self.t.planned(self.t.start(SWING,plans.B_SINGLE),quantity="0.20")
        self.x.activate(link)
        self.t.m.advance(n=2)
        notice="ETH撤销补仓计划单"
        with patch.dict(plans.f.FIXTURES,{notice:dict(kind="cancel_add",symbol="ETHUSDT")}):
            self.t.m.feed(2,notice,reply_to_id="1")
        self.t.m.advance(n=3)
        self.assertEqual(self.x.cancels,[link],str(self.e.ai.status()["logs"])[:300])
        self.assertEqual(self.e.run["last_add"]["status"],"Cancelled")
        self.assertFalse(self.e.run["can_add"])
        self.e.holding(self.e.run)

    def test_b_breakeven_waits_for_plan_cancellation(self):
        link=self.t.planned(self.t.start(SWING,plans.B_SINGLE),quantity="0.20")
        self.x.price="2020"
        self.x.defer_cancel=True
        self.t.m.feed(2,"ETH上保护",reply_to_id="1")
        self.t.m.advance(n=2)
        self.assertEqual(self.x.cancels,[link])
        self.assertFalse(self.x.mutations)
        self.x.plans[link]["order_status"]="Deactivated"
        self.t.m.advance(n=3)
        self.assertEqual(self.e.run["body"]["stop_loss"],"2000",str(self.e.ai.status()["logs"])[:300])
        self.assertEqual(len(self.x.mutations),1)
        self.e.holding(self.e.run)
