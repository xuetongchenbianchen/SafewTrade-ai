"""Run the live decision pipeline against an offline model and exchange."""
import json
import unittest
from decimal import Decimal as D
from unittest.mock import Mock

import test_swing as cases
from safex_reader.easicoin import Blocked, ExchangeError
from safex_reader.engine import fingerprint


class EntrySafety(unittest.TestCase):
    def setUp(self):
        self.m=cases.Multi()
        self.addCleanup(self.m.doCleanups)
        self.m.setUp()
        self.e,self.x=self.m.e,self.m.x

    def primary(self):
        self.e.balance=dict(total="1000")
        self.e.arm(dict(cases.RULES,max_strategies="unlimited"))
        self.e.armed["since"]-=15

    def requote(self,price):
        ticker=self.x.ticker
        def changed(symbol):
            if self.x.ticker.call_count==2:
                self.x.price=price
            return ticker(symbol)
        self.x.ticker=Mock(side_effect=changed)

    def saved(self):
        return json.loads(self.e.db.execute("SELECT value FROM strategy_runs").fetchone()[0])

    def test_primary_keeps_the_add_budget_and_resizes_the_first_leg(self):
        self.primary()
        self.requote("2001")
        self.m.feed(1,cases.LONG,cases.PEER)
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()["logs"])
        r=self.saved()
        self.assertEqual(D(r["ai_plan"]["stop_loss_estimate"]),D("60.20"))
        self.assertEqual(D(r["stop_loss_estimate"]),D("59.97"))
        self.assertEqual(D(self.x.orders[0]["qty"]),D("0.97"))
        self.assertEqual(D(r["budget_plan"]["add_qty"]),D("1.01"))

    def test_swing_equal_add_is_resized_persisted_and_used(self):
        self.m.arm()
        self.requote("2000.10")
        self.m.feed(1,cases.BPLAN.replace("损带","1980附近补头仓一倍\n损带"))
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()["logs"])
        r=self.saved()
        self.assertEqual(D(r["ai_plan"]["add_qty"]),D(".20"))
        self.assertEqual(D(r["budget_plan"]["add_qty"]),D(".18"))
        self.assertEqual(D(r["budget_plan"]["body"]["qty"]),D(".18"))
        self.assertLess(D(r["stop_loss_estimate"]),D(r["ai_plan"]["stop_loss_estimate"]))
        self.m.advance()
        self.x.price="1980"
        self.m.feed(2,"ETH市价补仓",reply_to_id="1")
        self.assertEqual([D(o["qty"]) for o in self.x.orders],[D(".18")]*2,self.e.ai.status()["logs"])
        self.assertEqual(self.x.orders[1]["pz_link_id"],"P1")

    def test_swing_single_target_uses_a_single_lot_step(self):
        self.m.arm()
        self.requote("2000.10")
        self.m.feed(1,cases.SINGLE.replace("损带","1980附近补头仓一倍\n损带"))
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()["logs"])
        self.assertEqual(D(self.saved()["budget_plan"]["add_qty"]),D(".19"))
        self.assertEqual(D(self.x.orders[0]["qty"]),D(".19"))

    def test_favorable_requote_cannot_enlarge_planned_quantity(self):
        self.m.arm()
        self.requote("1995")
        self.m.feed(1,cases.BPLAN)
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()["logs"])
        self.assertEqual(D(self.x.orders[0]["qty"]),D(".30"))

    def test_primary_detects_a_new_directional_leverage_conflict_before_post(self):
        self.primary()
        row=dict(symbol="ETHUSDT",position_idx=1,size="0",leverage="10",
                 is_separate_mode=True,margin_mode="Cross")
        self.x.positions=Mock(side_effect=[[],[row]])
        self.m.feed(1,cases.LONG,cases.PEER)
        self.assertFalse(self.x.orders)
        self.assertIn("杠杆与计划不符，交易所 10 倍，计划 200 倍",str(self.e.ai.status()["logs"]))
        self.x.positions=Mock(return_value=[dict(row,position_idx=2)])
        self.m.feed(2,cases.LONG,cases.PEER)
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()["logs"])

    def test_missing_and_undersized_protections_identify_role_and_price(self):
        self.m.arm()
        self.m.feed(1,cases.SINGLE)
        self.m.advance(n=2)
        self.assertEqual(self.e.run["leverage_source"],"B 群合约预设")
        self.assertNotIn("leverage_source",self.x.orders[0])
        tp,sl=self.x.stops
        for orders,missing_role,price,other in (([tp],"止损","1960","止盈"),([sl],"止盈","2100","止损"),
                                               ([dict(tp,qty="0.01"),sl],"止盈","2100","止损")):
            self.x.stops=orders
            with self.assertRaises(Blocked) as error:
                self.e.tick()
            self.assertIn(missing_role+"覆盖不符 · "+price,str(error.exception))
            self.assertNotIn(other,str(error.exception))
        self.assertFalse(self.x.mutations)

    def test_swing_requires_unique_verified_or_configured_leverage(self):
        self.m.arm(leverage={})
        self.m.feed(1,cases.BPLAN)
        self.assertFalse(self.x.orders)
        self.assertIn("没有唯一可核实的合约杠杆",str(self.e.ai.status()["logs"]))

    def test_swing_leverage_rechecked_before_submit(self):
        self.m.arm()
        row=dict(symbol="ETHUSDT",position_idx=1,size="0",leverage="10",
                 is_separate_mode=True,margin_mode="Cross")
        self.x.positions=Mock(side_effect=[[],[row]])
        self.m.feed(1,cases.BPLAN)
        self.assertFalse(self.x.orders)
        self.assertIn("持仓杠杆与预设不一致，交易所 10 倍，预设 200 倍",str(self.e.ai.status()["logs"]))

    def test_pre_submit_block_consumes_only_message_not_signature(self):
        self.m.arm()
        self.requote("2011")
        ev=self.m.feed(1,cases.BPLAN)
        r=self.saved()
        d=self.e.db.execute("SELECT fingerprint,status FROM decisions").fetchone()
        self.assertEqual(tuple(d),(None,"拦截"))
        self.assertFalse(self.x.orders)
        with self.assertRaisesRegex(Blocked,"重复消息"):
            self.e.enter_signal(ev,r["fields"],self.e.swing_arm,r["ai_plan"])
        # Old databases recorded a signature on a failed preflight.
        with self.e.db:
            self.e.db.execute("UPDATE decisions SET fingerprint=?",(fingerprint(r["fields"]),))
        self.x.price="2000"
        self.m.feed(2,cases.BPLAN)
        self.m.feed(3,cases.BPLAN)
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()["logs"])
        self.assertIn("原B群 #2，状态",str(self.e.ai.status()["logs"]))

    def test_uncertain_submit_preserves_the_code_and_never_reposts(self):
        self.m.arm()
        self.x.create=Mock(side_effect=ExchangeError(32017))
        self.m.feed(1,cases.BPLAN)
        self.m.feed(2,cases.BPLAN)
        r=self.saved()
        self.assertEqual(r["submit_error_code"],32017)
        self.assertEqual(r["state"],"查单中")
        self.assertIn("32017",r["detail"])
        self.assertIn("原B群 #1，状态 查单中",str(self.e.ai.status()["logs"]))
        self.e.tick()
        self.assertIn("32017",self.saved()["detail"])
        with self.assertRaisesRegex(Blocked,"32017.*订单回读超时"):
            self.e.tick(dict(self.e.run,submitted=0))
        self.x.create.assert_called_once()

    def test_cross_group_duplicate_still_requires_mirror_authorization(self):
        self.m.arm()
        self.m.feed(1,cases.BPLAN)
        f=dict(self.saved()["fields"],swing=False)
        with self.assertRaisesRegex(Blocked,"跨群重复信号"):
            self.e.check_duplicate(f)
        self.e.swing_rules["allow_mirror"]=True
        self.e.check_duplicate(f)
