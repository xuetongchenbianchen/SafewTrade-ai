"""No network. Ensure that diagnostics cannot authorize a trade or invent coverage."""
import json
import unittest
from decimal import Decimal
from unittest.mock import Mock

import test_runtime_isolation as runtime
import test_swing as f
from safex_reader.easicoin import Blocked, Exchange
from safex_reader.source import PEER


class Observations(unittest.TestCase):
    def setUp(self):
        t=self.t=runtime.RuntimeIsolation()
        self.addCleanup(t.doCleanups)
        t.setUp()
        self.m,self.e,self.x=t.m,t.e,t.x

    def read(self):
        return self.m.app.action("/readiness",dict(symbol="ETHUSDT"))

    def view(self):
        result=self.e.status()
        json.dumps(result)
        return result["runs"][0]

    def test_probe_does_not_infer_from_other_positions_or_write(self):
        self.t.start_a()
        self.m.arm(leverage="")
        self.x.seed("P42","ETHUSDT","0.30","2100","1920")
        self.x.fresh_instrument=Mock(wraps=self.x.instrument)
        a,b=self.read()["groups"]
        self.x.fresh_instrument.assert_called_once_with("ETHUSDT")
        self.assertEqual(a["sides"][0]["leverage"],200)
        self.assertIn("估算",a["sides"][0]["source"])
        self.assertEqual(b["sides"][0]["other"],1)
        self.assertIn("无预设",b["sides"][0]["blocked"])
        self.x.pos["config"]=dict(self.x.pos["P42"],position_idx=2,side="Sell",size="0",pz_link_id="",leverage="100")
        b=self.read()["groups"][1]
        self.assertEqual(b["sides"][1]["leverage"],100)
        self.assertIn("blocked",b["sides"][0])
        self.assertEqual(self.e.swing_rules["leverage"],{})
        self.assertFalse(self.x.orders or self.x.mutations)
        self.assertFalse(self.e.stream.status()["enabled"])

    def test_b_maximum_authorization_distinguishes_product_cap_from_live_leverage(self):
        self.t.start_a()
        self.e.configure_swing(dict(f.CFG,leverage=""))
        args=dict(consent=True,trust_group=True,rules=self.e.swing_rules,message_scope="publisher_text_v3",
                  peer=f.SWING,account="11",confirm="确认实盘跟单",add_mode="Limit")
        for invalid in ("true",1,None):
            with self.assertRaises(Blocked):
                self.m.app.action("/swing-arm",dict(args,estimate_at_max=invalid))
        self.assertIsNone(self.e.swing_arm)
        self.m.app.action("/swing-arm",dict(args,estimate_at_max=True))
        self.assertTrue(self.m.app.status()["swing"]["estimate_at_max"])
        self.assertNotIn("estimate_at_max",self.e.swing_rules)
        a,b=self.read()["groups"]
        self.assertEqual(a["sides"][0]["leverage"],200)
        for row in b["sides"]:
            self.assertEqual(row["product_max_leverage"],200)
            self.assertIsNone(row["leverage"])
            self.assertNotIn("margin_leverage",row)
        self.x.pos["setting"]=dict(symbol="ETHUSDT",size="0",position_idx=1,side="Buy",
                                   margin_mode="Cross",is_separate_mode=True,leverage="75")
        row=self.read()["groups"][1]["sides"][0]
        self.assertEqual((row["leverage"],row["product_max_leverage"]),(75,200))
        self.e.disarm(f.SWING)
        self.m.app.action("/swing-arm",args)
        self.assertFalse(self.m.app.status()["swing"]["estimate_at_max"])
        self.assertIn("blocked",self.read()["groups"][1]["sides"][1])
        self.assertTrue(self.e.armed)
        self.assertFalse(self.x.orders or self.x.mutations)

    def test_probe_lock_and_preconditions_are_read_only(self):
        self.m.arm()
        with self.e.probe_lock, self.assertRaises(Blocked):
            self.read()
        with self.assertRaises(Blocked):
            self.m.app.action("/readiness",dict(symbol="ETHUSDT/../"))
        result=self.read()
        self.assertIn("尚无法核实",result["margin"])
        self.assertEqual(result["groups"][1]["sides"][0]["source"],"B 群合约预设")
        self.assertFalse(self.x.orders)

    def test_coverage_recovery_and_late_confirmations(self):
        self.m.arm()
        self.m.feed(1,f.BPLAN)
        self.e.tick()
        self.assertEqual(self.e.run["intent"]["stage"],"resize")
        with self.assertRaises(Blocked):
            self.read()
        self.e.run["intent_at"]-=19
        self.e.tick()
        observation=self.view()["observation"]
        self.assertTrue(observation["shortfall"])
        self.assertEqual(Decimal(observation["sl"]),Decimal(".30"))
        self.assertEqual(Decimal(observation["tp"]),Decimal(".15"))
        self.e.run["intent_at"]-=19
        self.e.tick()
        r=self.view()
        self.assertEqual(r["state"],"持仓中")
        self.assertFalse(r["observation"]["shortfall"])
        self.assertIn("last_gap_s",r["observation"])
        self.assertEqual(Decimal(r["observation"]["stop_loss_estimate"]),12)
        self.assertGreaterEqual(r["timing"]["protected"],r["timing"]["fill"])
        self.assertEqual(len(self.x.stops),3)
        self.assertEqual(len(self.x.mutations),1)
        self.x.half("P1","2100")
        self.x.price="2100"
        self.e.tick()
        self.e.run["intent_at"]-=19
        self.e.tick()
        r=self.view()
        self.assertTrue(r["half_done"])
        self.assertGreaterEqual(r["timing"]["breakeven"],r["timing"]["half"])
        self.assertEqual(Decimal(r["observation"]["stop_loss_estimate"]),0)

    def test_late_unconfirmed_child_is_quarantined_without_repost(self):
        self.m.arm()
        self.m.feed(1,f.BPLAN)
        self.e.tick()
        self.x.partial_tp=Mock(return_value="not-yet-present")
        self.e.tick()
        self.e.run["intent_at"]-=19
        self.e.supervise(self.e.run,{})
        self.assertTrue(self.e.run["review"])
        self.assertTrue(self.view()["observation"]["shortfall"])
        self.assertFalse(self.e.pending_protection())
        self.x.partial_tp.assert_called_once()

    def test_conflicting_remaining_quantity_never_displayed_as_covered(self):
        self.m.arm()
        self.m.feed(1,f.SINGLE)
        self.m.advance()
        self.x.stops[0]["leaves_qty"]="0.01"
        self.e.supervise(self.e.run,{})
        self.assertFalse(self.view()["observation"]["valid"])

    def test_primary_anonymous_followup_warnings(self):
        self.t.start_a()
        self.m.feed(1,f.LONG,PEER,sender_id=None)
        self.assertIn("跟进已禁用",self.view()["followup"])
        self.assertFalse(self.e.armed["rules"].get("anonymous_followups"))

    def test_matches_keep_unique_ids_and_reject_conflicting_executions(self):
        x=Exchange()
        row=dict(exec_type="Trade",order_id="O",symbol="ETHUSDT",exec_qty="0.3",exec_id="T")
        x._request=Mock(return_value=dict(list=[row,dict(row)]))
        self.assertEqual(x.fills("ETHUSDT","O"),[row])
        x._request.return_value=dict(list=[row,dict(row,exec_qty="0.4")])
        with self.assertRaises(Blocked):
            x.fills("ETHUSDT","O")

    def test_finished_trade_fee_is_scoped_to_verified_split(self):
        self.m.arm()
        self.m.feed(1,f.SINGLE)
        self.m.advance()
        q=self.e.run["filled"]
        self.x.pos.clear()
        self.x.stops.clear()
        first=dict(pz_link_id="P1",side="Buy",exec_qty=q,position_idx=1,exec_type="Trade",exec_id="e1",exec_fee=".1")
        self.x.fills=Mock(return_value=[first,dict(first,side="Sell",exec_id="e2",exec_fee=".02"),
                                        dict(first,pz_link_id="other",exec_id="e3",exec_fee="7")])
        self.e.tick()
        self.e.tick()
        self.assertFalse(self.e.runs)
        last=self.e.status()["steps"][0]
        self.assertEqual(last["trade_fees"],"0.12")
        self.assertEqual(Decimal(last["budget"]),12)
