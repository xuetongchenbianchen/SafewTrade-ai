"""Synthetic exchange responses only. No service, live state or network."""
from decimal import Decimal as D
import json
import unittest
from unittest.mock import Mock

import test_easi as primary
import test_swing as swing
import test_runtime_isolation as runtime
from safex_reader.easicoin import Blocked
from safex_reader.entry_limits import pending_loss
from safex_reader.ledger import verify_pending


class Readback(unittest.TestCase):
    def start(self,*,lost=False):
        case=primary.TradingTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.e,self.x=case.e,case.x
        self.x.timeout=lost
        case.feed(primary.SHORT)

    def fill_row(self,qty):
        return dict(exec_type="Trade",exec_id="trade-1",exec_qty=qty,
                    **{k:self.x.row[k] for k in ("order_id","symbol","side","position_idx","pz_link_id")})

    def test_regression_never_erases_fill_or_reissues_cancel(self):
        self.start()
        e,x=self.e,self.x
        x.fill("0.02")
        e.tick()
        self.assertEqual(e.run["state"],"撤单中")
        x.row["cum_exec_qty"]="0"
        fill=self.fill_row("0.02")
        x.fills=Mock(return_value=[fill,dict(fill)])
        e.supervise(e.run,{})
        e.supervise(e.run,{})
        x.fills.assert_called_once_with("ETHUSDT","1")
        self.assertTrue(e.run["review"])
        self.assertEqual(e.run["max_exec_qty"],"0.02")
        self.assertIn("回退",e.run["detail"])
        self.assertIn("查到成交 0.02",e.run["detail"])
        self.assertEqual(e.recent_steps(1)[0]["filled"],"0.02")
        self.assertEqual(x.cancels,[x.row["order_link_id"]])
        self.assertEqual(len(x.orders),1)

    def test_zero_cancel_cannot_hide_existing_position(self):
        self.start()
        self.x.fill("0.02")
        self.x.row.update(order_status="Cancelled",cum_exec_qty="0")
        self.x.fills=Mock(return_value=[])
        self.e.supervise(self.e.run,{})
        self.assertTrue(self.e.run["review"])
        self.assertIn("零成交回报",self.e.run["detail"])
        self.assertFalse(self.e.run.get("zero_fill_confirmed"))

    def test_zero_cancel_cannot_hide_trade_if_position_absent(self):
        self.start()
        self.x.row.update(order_status="Cancelled")
        self.x.fills=Mock(return_value=[self.fill_row("0.01")])
        self.e.supervise(self.e.run,{})
        self.assertTrue(self.e.run["review"])
        self.assertEqual(self.e.run["max_exec_qty"],"0.01")

    def test_zero_confirmed_only_after_flat_snapshot(self):
        self.start()
        self.x.row.update(order_status="Cancelled")
        self.x.fills=Mock(return_value=[])
        self.e.tick()
        self.assertFalse(self.e.runs)
        saved=json.loads(self.e.db.execute("SELECT value FROM strategy_runs").fetchone()[0])
        self.assertTrue(saved["zero_fill_confirmed"])
        self.assertEqual(saved["state"],"未成交")

    def test_missing_receipt_cannot_hide_positive_fill_or_claim_unrelated_position(self):
        self.start(lost=True)
        e,x=self.e,self.x
        self.assertFalse(e.run.get("pz_link_id"))
        x.fill()
        fill=self.fill_row(x.row["qty"])
        x.row["pz_link_id"]=""
        x.linked_order=Mock(side_effect=Blocked("缺少分仓编号"))
        x.fills=Mock(return_value=[fill])
        e.supervise(e.run,{})
        self.assertTrue(e.run["review"])
        self.assertEqual(e.run["max_exec_qty"],x.row["qty"])
        rid=e.run["id"]
        x.row.update(order_status="Cancelled",cum_exec_qty="0")
        with self.assertRaises(Blocked):
            e.resolve(rid)
        x.row.update(order_status="Filled",cum_exec_qty=x.row["qty"],pz_link_id=x.link)
        x.linked_order=Mock(return_value=x.row)
        with self.assertRaises(Blocked):
            e.resolve(rid)
        x.size=D(0)
        x.stops.clear()
        e.resolve(rid)
        self.assertFalse(e.runs)
        self.assertEqual(len(x.orders),1)

    def test_missing_echo_allowed_explicit_drift_blocked(self):
        self.start()
        row=dict(self.x.row)
        for key in ("price","stop_loss","take_profit","time_in_force","tp_trigger_by","sl_trigger_by"):
            del row[key]
        verify_pending(self.e.run,row)
        for field,bad in (("price","2039"),("stop_loss","0"),("take_profit","0"),
                          ("time_in_force","ImmediateOrCancel"),("sl_trigger_by","MarkPrice")):
            with self.subTest(field=field),self.assertRaises(Blocked):
                verify_pending(self.e.run,dict(row,**{field:bad}))
        self.x.row.update(price="2039",stop_loss="0")
        self.e.supervise(self.e.run,{})
        self.assertTrue(self.e.run["review"])
        self.assertFalse(self.e.run["can_add"])
        self.assertFalse(self.x.cancels)

    def test_pending_cancel_can_fill_more_without_another_cancel(self):
        self.start()
        e,x=self.e,self.x
        x.fill("0.02")
        e.tick()
        x.row.update(order_status="PendingCancel",cum_exec_qty="0.03")
        e.tick()
        self.assertEqual(e.run["max_exec_qty"],"0.03")
        x.row.update(order_status="Cancelled")
        x.size=D("0.03")
        for o in x.stops:
            o["qty"]="0.03"
        e.tick()
        self.assertEqual(e.run["filled"],"0.03")
        self.assertEqual(e.run["state"],"持仓中")
        self.assertFalse(e.run["can_add"])
        self.assertEqual(len(x.cancels),1)


class SwingOrders(unittest.TestCase):
    def setUp(self):
        self.case=runtime.RuntimeIsolation()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.m,self.e,self.x=self.case.m,self.case.e,self.case.x

    def initial(self):
        self.m.arm(loss_cap="9")
        self.m.feed(1,swing.SINGLE.replace("损带","1980附近补头仓一倍\n损带"))
        self.m.advance(n=1)
        self.assertEqual(self.e.run["verified_entry"],"2000")
        self.assertEqual(self.e.run["filled"],"0.15")

    def restart(self):
        e=self.case.restart()
        e.resume_swing()
        e.reconcile_one()
        return e

    def test_cost_drifts_before_add(self):
        self.initial()
        self.x.pos["P1"]["entry_price"]="2020"
        self.e.tick()
        self.assertEqual(len(self.x.orders),1)
        self.assertFalse(self.e.run["can_add"])
        self.assertEqual(self.e.run["pz_link_id"],"P1")
        self.assertFalse(self.x.mutations)

    def test_cost_drifts_between_quote_and_final_holding(self):
        self.initial()
        ticker=self.x.ticker
        def drift(symbol):
            self.x.pos["P1"]["entry_price"]="2010"
            return ticker(symbol)
        self.x.ticker=drift
        self.e.tick()
        self.assertEqual(len(self.x.orders),1)
        self.assertFalse(self.e.run["can_add"])

    def test_restart_requires_remote_entry_even_if_ownership_known(self):
        self.initial()
        self.x.history.clear()
        self.x.order=Mock(wraps=self.x.order)
        e=self.restart()
        self.x.order.assert_called_once_with("ETHUSDT",self.x.orders[0]["order_link_id"])
        self.assertTrue(e.run["review"])
        self.assertFalse(e.run["can_add"])
        self.assertTrue(e.swing_arm)
        self.assertEqual(len(self.x.orders),1)

    def test_restart_requires_same_entry_cost(self):
        self.initial()
        self.x.pos["P1"]["entry_price"]="2020"
        e=self.restart()
        self.assertTrue(e.run["review"])
        self.assertIn("均价",e.run["detail"])
        self.assertFalse(e.run["can_add"])

    def test_restart_after_add_rechecks_both_orders(self):
        self.initial()
        self.e.tick()
        self.x.price="1980"
        self.x.fill_plan(self.e.run["add_plan"]["body"]["order_link_id"])
        self.m.advance(n=2)
        self.x.order=Mock(wraps=self.x.order)
        e=self.restart()
        self.assertEqual(e.run["state"],"持仓中",e.run["detail"])
        self.assertEqual([c.args[1] for c in self.x.order.call_args_list],
                         [o["order_link_id"] for o in self.x.orders])
        self.assertEqual(len(self.x.orders),2)
        self.assertFalse(self.x.mutations)

    def test_cannot_borrow_existing_leverage_or_opposite_setting(self):
        self.m.arm(leverage={})
        self.x.seed("other","ETHUSDT","0.50","2300","1900")
        self.m.feed(1,swing.BPLAN)
        self.assertFalse(self.x.orders)
        setting=dict(self.x.pos["other"],size="0",pz_link_id="",leverage="100",side="Sell",position_idx=2)
        self.x.pos["setting"]=setting
        self.m.feed(2,swing.BPLAN)
        self.assertFalse(self.x.orders)
        setting.update(side="Buy",position_idx=1)
        self.m.feed(3,swing.BPLAN)
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()["logs"])
        self.assertEqual(self.e.run["leverage"],100)
        self.assertEqual(self.e.run["leverage_source"],"交易所空仓方向设置")
        self.assertNotIn("pz_link_id",self.x.orders[0])

    def test_trigger_counts_against_optional_total_ceiling(self):
        self.m.arm(total_loss="15")
        conditional=dict(order_id="pending",position_idx=1,side="Buy",symbol="ETHUSDT",
                         order_status="Untriggered",order_type="Market",qty="1",reduce_only=False,
                         stop_loss="1999",price="0",trigger_price="2050")
        self.x.stops.append(conditional)
        self.assertEqual(pending_loss(conditional,D("2000")),51)
        self.assertEqual(pending_loss(dict(conditional,side="Sell",trigger_price="1950",
                                           stop_loss="2001"),D("2000")),51)
        self.assertEqual(pending_loss(dict(conditional,order_type="Limit",price="2010"),D("2000")),11)
        self.m.feed(1,swing.SINGLE)
        self.assertFalse(self.x.orders)
        self.assertIn("累计止损预算超限",self.e.ai.status()["logs"][0]["detail"])

    def test_untriggered_cover_rejects_conflicting_remaining_qty(self):
        self.m.arm()
        self.m.feed(1,swing.SINGLE)
        self.x.stops[1].update(cum_exec_qty="0.10",leaves_qty="0.20")
        for _ in range(4):
            self.e.supervise(self.e.run,{})
        self.assertTrue(self.e.run["review"])
        self.assertIn("剩余数量",self.e.run["detail"])
        self.assertFalse(self.x.mutations)

    def test_verify_actual_cover_before_second_write(self):
        self.m.arm()
        self.m.feed(1,swing.BPLAN)
        self.e.tick()
        self.x.stops[0]["leaves_qty"]="0.14"
        self.e.supervise(self.e.run,{})
        self.assertTrue(self.e.run["review"])
        self.assertEqual(len(self.x.stops),2)
        self.assertEqual(len(self.x.mutations),1)

    def test_unknown_sibling_allows_only_read_only_supervision(self):
        m,e,x=self.m,self.e,self.x
        m.arm()
        m.feed(1,swing.BPLAN)
        m.advance()
        first=e.run["id"]
        m.feed(2,swing.BPLAN.replace("2000市价","2001市价"))
        second=next(r for r in e.runs if r!=first)
        before=list(x.mutations)
        x.stops[-1]["pz_link_id"]=""
        x.linked_order=Mock(side_effect=Blocked("模拟历史记录缺少分仓号"))
        retries={}
        for _ in range(5):
            for rid in (second,first):
                e.supervise(e.runs[rid],retries)
        self.assertTrue(e.runs[second]["review"])
        stable=e.runs[first]
        self.assertFalse(stable.get("review"))
        self.assertTrue(stable.get("unresolved_child"))
        self.assertEqual(stable["pz_link_id"],"P1")
        m.feed(3,"ETH平仓",reply_to_id="1")
        self.assertEqual(len(x.orders),2)
        self.assertEqual(x.mutations,before)
        x.stops[-1]["pz_link_id"]="P2"
        e.tick(e.runs[first])
        self.assertFalse(e.runs[first].get("unresolved_child"))
