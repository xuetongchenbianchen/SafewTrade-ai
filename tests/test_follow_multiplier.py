"""No network. Exercise both group authorizations, queued signals, reopening and protection."""
import json
from decimal import Decimal as D
from unittest import TestCase
from unittest.mock import patch

import test_swing as f
import test_planned_adds as plans
import test_runtime_isolation as runtime
from safex_reader.easicoin import Blocked
from safex_reader.server import CONFIRM
from safex_reader.source import PEER, SWING


class FollowMultiplier(TestCase):
    def setUp(self):
        self.m=f.Multi()
        self.addCleanup(self.m.doCleanups)
        self.m.setUp()
        self.e=self.m.e
        self.x=self.e.client=self.m.x=plans.ConditionalVenue()
        self.e.balance=dict(total="1000")
        self.e.configure_swing(f.CFG)
        self.action=self.m.app.action

    def start(self,peer,n=1,**options):
        args=dict(peer=peer,account="11",confirm=CONFIRM,trust_group=True,follow_multiplier=n)
        if peer==PEER:
            args.update(mode="ai_auto",symbols="ETHUSDT",percent="1",leverage=200)
            path="/arm"
        else:
            args.update(consent=True,rules=self.e.swing_rules,message_scope="publisher_text_v3",add_mode="Limit")
            path="/swing-arm"
        self.action(path,dict(args,**options))
        self.e.arm_for(peer)["since"]-=15

    def change_args(self,peer,n):
        state=self.m.app.status()["engine" if peer==PEER else "swing"]
        return dict(peer=peer,account="11",confirm="确认调整跟单倍率",follow_multiplier=n,
                    expected_multiplier=state["follow_multiplier"],multiplier_revision=state["multiplier_revision"])

    def change(self,peer,n):
        return self.action("/follow-multiplier",self.change_args(peer,n))

    def test_a_new_setting_does_not_resize_pending_add(self):
        self.start(PEER,3)
        self.start(SWING,2)
        self.m.feed(1,f.LONG,PEER)
        self.assertEqual([o["qty"] for o in self.x.orders],["3.00"],self.e.ai.status()["logs"])
        self.assertEqual(self.e.run["fields"]["position_percent_each_as_written"],"1")
        self.assertEqual(D(self.e.run["margin"]),30)
        self.change(PEER,1)
        self.assertEqual(self.e.swing_arm["follow_multiplier"],2)
        self.m.advance(n=8)
        self.assertEqual([o["qty"] for o in self.x.orders],["3.00","3.03"])
        self.assertEqual(self.e.run["follow_multiplier"],3)
        self.x.price="1980"
        self.x.execute(self.x.orders[1]["order_link_id"])
        self.m.advance(n=8)
        self.assertEqual(D(self.e.run["filled"]),D("6.03"))
        self.assertEqual(self.e.run["budget_plan"]["base_qty"],"1.00")
        self.assertEqual(self.e.run["base_qty"],"1.00")
        self.e.holding(self.e.run)
        self.assertEqual(len(self.x.orders),2)

    def test_b_split_targets_and_close_follow_real_size_after_switch(self):
        self.start(SWING,3)
        self.m.feed(1,plans.B_LONG)
        self.assertEqual(D(self.e.run["loss_usdt"]),36)
        self.change(SWING,5)
        self.m.advance(n=8)
        self.assertEqual([o["qty"] for o in self.x.orders],["0.60","0.60"])
        self.x.price="1980"
        self.x.execute(self.x.orders[1]["order_link_id"])
        self.m.advance(n=8)
        self.e.holding(self.e.run)
        self.assertEqual(D(self.e.run["filled"]),D("1.20"))
        self.assertEqual(D(self.e.run["split_qty"]),D("0.60"))
        self.m.feed(2,"ETH 全走掉",reply_to_id="1")
        self.assertEqual(len(self.x.orders),3,self.e.ai.status()["logs"])
        self.assertTrue(self.x.orders[-1]["reduce_only"])
        self.assertEqual(D(self.x.orders[-1]["qty"]),D("1.20"))

    def test_capture_and_queue_each_freeze_the_original_setting(self):
        self.start(SWING,2)
        self.e.store.append(f.event(1,f.BPLAN),account="11",peers=[SWING])
        self.change(SWING,3)
        self.change(SWING,4)
        self.e.process_batch()
        self.e.ai.jobs.join()
        self.change(SWING,5)
        self.e.ai.pump()
        self.assertEqual([o["qty"] for o in self.x.orders],["0.60"],self.e.ai.status()["logs"])
        self.m.advance(n=6)
        self.m.feed(2,f.BPLAN.replace("2200","2201"))
        self.assertEqual([o["qty"] for o in self.x.orders],["0.60","1.50"],self.e.ai.status()["logs"])

    def test_b_point_eight_percent_becomes_two_point_four_for_the_whole_strategy(self):
        self.start(SWING)
        self.change(SWING,3)
        self.x.balance=D(10000)
        text=plans.B_LONG.replace("1.2%","0.8%").replace("1960","1950")
        raw=dict(f.FIXTURES[plans.B_LONG],risk="0.8",stop="1950")
        with patch.dict(f.FIXTURES,{text:raw}):
            self.m.feed(1,text)
        self.assertTrue(self.e.run,self.e.ai.status()["logs"])
        self.assertIn("跟单 3×",self.e.ai.status()["logs"][0]["detail"])
        self.assertEqual(self.e.run["fields"]["risk_percent"],"0.8")
        self.assertEqual(D(self.e.run["loss_usdt"]),240)
        self.assertEqual(D(self.e.run["stop_loss_estimate"]),240)
        self.m.advance(n=8)
        self.assertEqual([D(o["qty"]) for o in self.x.orders],[3,3])
        self.assertEqual([o["stop_loss"] for o in self.x.orders],["1950","1950"])

    def test_a_fixed_loss_preview_and_order_match_even_after_recheck(self):
        rules=dict(sizing="fixed_loss",loss_usdt="10",percent="",symbols="ETHUSDT",leverage=200)
        review=json.loads(self.action("/preview",dict(rules,text=f.LONG,follow_multiplier=3)))
        self.assertEqual(D(review["止损预算USDT"]),30)
        self.assertNotIn("每笔保证金比例",review)
        self.start(PEER,3,**rules)
        self.m.feed(1,f.LONG,PEER)
        self.m.advance(n=8)
        self.assertEqual(D(self.e.run["loss_usdt"]),30)
        self.assertEqual([o["qty"] for o in self.x.orders],[review["首仓币数"]])
        self.assertEqual(D(self.x.orders[0]["qty"]),D(".75"))
        self.assertFalse(self.e.run["can_add"])

    def test_change_during_quote_does_not_compound(self):
        self.start(PEER,2)
        ticker=self.x.ticker
        def quote(symbol):
            if self.e.armed["follow_multiplier"]==2:
                self.change(PEER,4)
            return ticker(symbol)
        self.x.ticker=quote
        self.m.feed(1,f.LONG,PEER)
        self.assertEqual(self.e.armed["follow_multiplier"],4)
        self.assertEqual([o["qty"] for o in self.x.orders],["2.00"],self.e.ai.status()["logs"])
        self.assertEqual(self.e.run["follow_multiplier"],2)

    def test_settings_survive_restart_without_replaying_existing_strategy(self):
        self.start(PEER,3)
        self.start(SWING,2,estimate_at_max=True)
        self.m.feed(1,f.LONG,PEER)
        self.m.advance(n=8)
        self.change(PEER,4)
        self.change(SWING,3)
        before=self.change_args(PEER,2)
        saved=list(self.x.orders)
        e=runtime.RuntimeIsolation.restart(self)
        e.resume_if_ready()
        e.resume_swing()
        e.reconcile_one()
        self.assertEqual(e.armed["follow_multiplier"],4)
        self.assertEqual(e.swing_arm["follow_multiplier"],3)
        self.assertTrue(e.swing_arm["estimate_at_max"])
        self.assertNotEqual(e.armed["multiplier_revision"],before["multiplier_revision"])
        self.assertEqual(e.run["follow_multiplier"],3)
        self.assertEqual(e.run["state"],"持仓中",e.run["detail"])
        self.assertTrue(e.management_authorized(e.run))
        self.assertEqual(self.x.orders,saved)

    def test_legacy_grants_remain_first_leg_only(self):
        a=self.e.authorization(f.RULES,"11")
        b=self.e.swing_signature()
        for grant in (a,b):
            self.assertNotIn("follow_multiplier",grant)
            del grant["add_mode"]
        self.e.persist_live(a)
        self.e.persist_swing(b)
        e=runtime.RuntimeIsolation.restart(self)
        e.resume_if_ready()
        e.resume_swing()
        for peer in (PEER,SWING):
            arm=e.arm_for(peer)
            self.assertEqual(arm["follow_multiplier"],1)
            e.set_follow_multiplier(peer,"11",3,1,arm["multiplier_revision"])
            self.assertIsNone(arm["add_mode"])
        for table in ("live_state","group_state"):
            grant=json.loads(e.db.execute("SELECT authorization FROM "+table).fetchone()[0])
            self.assertNotIn("add_mode",grant)
            self.assertEqual(grant["follow_multiplier"],3)
        self.assertFalse(self.x.orders)

    def test_bad_settings_do_not_enable_or_change_either_group(self):
        for peer in (PEER,SWING):
            for bad in (True,False,3.0,"3",None,0,6,-1,[],{}):
                with self.subTest(peer=peer,bad=bad),self.assertRaises(Blocked):
                    self.start(peer,bad)
            self.assertIsNone(self.e.arm_for(peer))
            with self.assertRaises(Blocked):
                self.change(peer,2)
            self.start(peer)
            args=self.change_args(peer,2)
            for key,value in (("account","other"),("confirm",""),("expected_multiplier",True),
                              ("multiplier_revision","wrong"),("follow_multiplier",0),("peer","unknown")):
                with self.subTest(key=key),self.assertRaises(Blocked):
                    self.action("/follow-multiplier",dict(args,**{key:value}))
            self.action("/follow-multiplier",args)
            self.change(peer,1)
            with self.assertRaises(Blocked):
                self.action("/follow-multiplier",args)
        self.assertFalse(self.x.orders)
        self.assertFalse(self.x.mutations)

    def test_invalid_restored_multiplier_blocks_only_that_group(self):
        self.start(PEER,2)
        self.start(SWING,3)
        self.e.persist_swing(dict(self.e.swing_signature(),follow_multiplier=True))
        e=runtime.RuntimeIsolation.restart(self)
        e.resume_if_ready()
        e.resume_swing()
        self.assertEqual(e.armed["follow_multiplier"],2)
        self.assertIsNone(e.swing_arm)
        self.assertIn("倍率",e.swing_problem)
        self.assertFalse(self.x.orders)

    def test_grant_mismatch_and_write_failure_do_not_publish_a_new_setting(self):
        self.start(PEER)
        original=self.change_args(PEER,3)
        with patch.object(self.e,"persist_live",side_effect=OSError("offline")),self.assertRaises(OSError):
            self.change(PEER,3)
        self.assertEqual(original,self.change_args(PEER,3))
        self.x.key="other-key"
        with self.assertRaises(Blocked):
            self.change(PEER,3)
        self.assertEqual(original,self.change_args(PEER,3))
        self.assertFalse(self.x.orders)

    def test_previews_keep_signal_and_apply_multiplier_without_arming(self):
        self.e.signal_rules=f.RULES
        a=json.loads(self.action("/preview",dict(text=f.LONG,follow_multiplier=3)))
        self.assertEqual((a["原文每笔仓位比例"],a["每笔保证金比例"]),("1%","3%"))
        self.assertEqual((a["基础首仓币数"],a["首仓币数"],a["预计补仓币数"]),("1.00","3.00","3.03"))
        b=json.loads(self.action("/swing-ai-preview",dict(text=f.BPLAN,consent=True,follow_multiplier=2)))
        self.assertEqual((b["risk"],b["整单计划定损比例"]),("1.2","2.4%"))
        self.assertFalse(self.x.orders)
        self.assertFalse(self.e.live)
