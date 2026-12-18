"""Offline Stop orders on existing split positions. All events and fills are synthetic."""
import json
import unittest
from decimal import Decimal as D
from unittest.mock import Mock, patch

import test_swing as f
from test_easi import SHORT
from safex_reader.easicoin import Exchange, RemoteError
from safex_reader.source import PEER, SWING


B_LONG = f.BPLAN.replace("损带", "1980附近补头仓一倍\n损带")
B_SINGLE = f.SINGLE.replace("损带", "1980附近补头仓一倍\n损带")
B_SHORT = B_SINGLE.replace("市价多", "市价空").replace("1980", "2020").replace(
    "1960", "2040").replace("2100", "1900")


class ConditionalVenue(f.Venue):
    """Keep Stop orders separate from protection and from immediately filled entries."""
    def __init__(self):
        super().__init__()
        self.plans = {}
        self.parents = {}
        self.lose_receipt = False
        self.defer_cancel = False
        self.writes = []
        self.executions = []

    def create(self, body):
        link = body["order_link_id"]
        self.writes.append(("create", link))
        if body.get("stop_order_type") != "Stop":
            return super().create(body)
        self.orders.append(dict(body))
        row = dict(body, order_id="stop-" + str(len(self.orders)), reduce_only=False,
                   order_status="Untriggered", cum_exec_qty="0", leaves_qty=body["qty"],
                   trigger_direction=2 if D(body["trigger_price"]) < D(self.price) else 1)
        self.plans[link] = row
        if self.lose_receipt:
            raise RemoteError("mock timeout after accept")
        return row["order_id"], row["pz_link_id"]

    def order(self, symbol, link):
        if link in self.plans:
            return dict(self.plans[link])
        return super().order(symbol, link)

    planned_order = Exchange.planned_order

    def _request(self, endpoint, params):
        link = params["order_link_id"]
        if endpoint == "trade/activity-orders":
            rows = [o for o in self.active(params["symbol"]) if o.get("order_link_id") == link]
        elif endpoint == "trade/orders":
            rows = [dict(source[link]) for source in (self.parents, self.plans) if link in source]
        else:
            raise AssertionError(endpoint)
        return dict(list=rows)

    def activate(self, link):
        self.parents[link] = dict(self.plans[link], order_status="Active")
        row = self.plans[link]
        row.update(order_status="New", order_id="child-" + row["order_id"])
        for key in ("stop_order_type", "trigger_price", "trigger_direction", "trigger_by"):
            del row[key]

    def active(self, symbol):
        return super().active(symbol) + [
            dict(row) for row in self.plans.values()
            if row["symbol"] == symbol and row["order_status"] not in
            ("Filled", "Cancelled", "Rejected", "Deactivated")]

    def cancel(self, symbol, link):
        self.writes.append(("cancel", link))
        self.cancels.append(link)
        row = self.plans[link]
        if self.defer_cancel:
            row["order_status"] = "PendingCancel"
        elif row["order_status"] == "Untriggered":
            row["order_status"] = "Deactivated"
        else:
            row["order_status"] = "Cancelled"

    def execute(self, link, qty=None, status="Filled"):
        row = self.plans[link]
        amount = D(qty or row["qty"])
        cumulative = D(row["cum_exec_qty"]) + amount
        row.update(order_status=status, cum_exec_qty=str(cumulative),
                   leaves_qty=str(D(row["qty"]) - cumulative))
        self.executions.append(dict(row, exec_id="trade-" + str(len(self.executions)),
                                    exec_type="Trade", exec_qty=str(amount), exec_price=row["price"]))
        pz = row["pz_link_id"]
        prior = self.pos[pz]
        cost = D(prior["entry_price"]) * D(prior["size"]) + D(row["price"]) * amount
        self.price = row["price"]
        self.seed(pz, row["symbol"], str(amount), row["take_profit"], row["stop_loss"], row["side"])
        self.pos[pz]["entry_price"] = str(cost / D(self.pos[pz]["size"]))

    def fills(self, symbol, oid=None, *, since=None, positive_evidence=False):
        trades = [r for r in self.executions if r["symbol"] == symbol and (not oid or r["order_id"] == oid)]
        for row in (*self.history.values(), *self.results.values()):
            if row["symbol"] != symbol or (oid and row["order_id"] != oid) or not D(row["cum_exec_qty"]):
                continue
            trades.append(dict(exec_id="fill-" + row["order_id"], exec_type="Trade",
                               exec_qty=row["cum_exec_qty"], **{k: row[k] for k in
                               ("order_id", "symbol", "side", "position_idx", "pz_link_id")}))
        return trades


class PlannedAdds(unittest.TestCase):
    def setUp(self):
        self.m = f.Multi()
        self.addCleanup(self.m.doCleanups)
        self.m.setUp()
        self.e = self.m.e
        self.x = self.e.client = self.m.x = ConditionalVenue()

    def start(self, peer=PEER, message=f.LONG):
        if peer == PEER:
            self.e.balance = dict(total="1000")
            self.e.arm(f.RULES)
            self.e.armed["since"] -= 15
        else:
            self.m.arm()
        self.m.feed(1, message, peer)
        runs = self.e.runs_for(peer)
        self.assertEqual(len(runs), 1, self.e.ai.status()["logs"])
        self.assertFalse(runs[0].get("add_plan"))
        return runs[0]["id"]

    def planned(self, rid, *, side="Buy", target="1980", quantity="1.01"):
        self.m.advance(rid, n=8)
        run = self.e.runs[rid]
        self.assertEqual((run["state"], run["leg"]), ("持仓中", 1), run["detail"])
        self.assertTrue(run.get("add_plan"), run["detail"])
        plan = run["add_plan"]
        body = plan["body"]
        link = body["order_link_id"]
        self.assertNotEqual(link, run["body"]["order_link_id"])
        self.assertTrue(0 < len(link) <= 36)
        self.assertEqual([b for b in self.x.orders if b.get("pz_link_id") == run["pz_link_id"]], [body])
        self.assertEqual((body["symbol"], body["side"], body["position_idx"], body["pz_link_id"]),
                         ("ETHUSDT", side, 1 if side == "Buy" else 2, run["pz_link_id"]))
        self.assertEqual((body["stop_order_type"], body["trigger_by"], body["trigger_price"]),
                         ("Stop", "LastPrice", target))
        self.assertEqual((body["order_type"], body["price"], body["time_in_force"]),
                         ("Limit", target, "GoodTillCancel"))
        self.assertEqual(D(body["qty"]), D(quantity))
        self.assertFalse(body.get("reduce_only"))
        for key in ("take_profit", "stop_loss", "tp_trigger_by", "sl_trigger_by"):
            self.assertEqual(body[key], run["body"][key])
        self.assertEqual(plan["order_id"], self.x.plans[link]["order_id"])
        self.assertEqual(plan["status"], "Untriggered")
        self.assertEqual(self.x.plans[link]["order_status"], "Untriggered")
        self.assertEqual(D(run["filled"]), D(run["body"]["qty"]))
        self.e.holding(run, allow_plan=True)
        return link

    def test_a_waits_for_both_protections_and_records_intent_before_lost_receipt(self):
        rid = self.start()
        stop = self.x.stops.pop()
        self.m.advance(n=2)
        self.assertEqual(len(self.x.orders), 1)
        self.x.stops.append(stop)
        self.x.lose_receipt = True
        create = self.x.create
        saved = []

        def submit(body):
            value = self.e.db.execute("SELECT value FROM strategy_runs WHERE id=?", (rid,)).fetchone()[0]
            saved.append(json.loads(value)["add_plan"]["body"])
            return create(body)

        self.x.create = Mock(side_effect=submit)
        link = self.planned(rid)
        self.assertEqual(saved, [self.x.orders[1]])
        self.x.price = "1980"
        self.m.advance()
        self.x.create.assert_called_once()
        self.x.execute(link)
        self.m.advance()
        self.assertEqual((self.e.run["state"], self.e.run["leg"]), ("持仓中", 2))
        self.assertEqual(D(self.e.run["filled"]), D("2.01"))
        self.e.holding(self.e.run)
        self.assertEqual(len(self.x.orders), 2)

    def test_a_short_add_uses_the_short_position_and_original_margin(self):
        rid = self.start(PEER, SHORT)
        self.x.price = self.x.pos["P1"]["entry_price"] = "2020"
        link = self.planned(rid, side="Sell", target="2030", quantity="0.98")
        self.assertEqual(self.x.plans[link]["trigger_direction"], 1)
        self.x.price = "2030"
        self.x.activate(link)
        self.m.advance(n=2)
        self.assertEqual(self.e.run["add_plan"]["parent_id"], self.x.parents[link]["order_id"])
        self.assertEqual(self.e.run["leg"], 1)
        self.x.execute(link)
        self.m.advance()
        self.assertEqual(D(self.e.run["filled"]), D("1.97"))
        self.assertEqual(self.e.run["order_id"], self.x.plans[link]["order_id"])
        self.assertEqual(len(self.x.orders), 2)
        self.e.holding(self.e.run)

    def test_b_split_targets_follow_fill_and_add_now_never_duplicates(self):
        rid = self.start(SWING, B_LONG)
        link = self.planned(rid, quantity="0.20")
        self.assertEqual(D(self.e.run["split_qty"]), D("0.10"))
        self.x.price = "1980"
        self.m.feed(2, "ETH市价补仓", reply_to_id="1")
        self.m.advance()
        self.assertEqual(len(self.x.orders), 2)
        self.assertFalse(self.x.cancels)
        self.x.execute(link)
        self.m.advance(n=8)
        self.m.feed(3, "ETH市价补仓", reply_to_id="1")
        self.assertEqual((self.e.run["state"], self.e.run["leg"]), ("持仓中", 2))
        self.assertEqual(D(self.e.run["filled"]), D("0.40"))
        self.assertEqual(D(self.e.run["split_qty"]), D("0.20"))
        self.e.holding(self.e.run)
        self.assertEqual(len(self.x.orders), 2)

    def test_b_short_single_target(self):
        data = dict(f.BASE, direction="SHORT", add="2020", stop="2040", targets=["1900"])
        with patch.dict(f.FIXTURES, {B_SHORT: data}):
            rid = self.start(SWING, B_SHORT)
            link = self.planned(rid, side="Sell", target="2020", quantity="0.20")
        self.x.execute(link)
        self.m.advance()
        self.assertEqual(D(self.e.run["filled"]), D("0.40"))
        self.assertEqual(D(self.e.run["verified_entry"]), D("2010"))
        self.e.holding(self.e.run)
        self.assertFalse(self.x.mutations)

    def test_b_half_take_profit_cancels_only_b_and_keeps_breakeven(self):
        a = self.planned(self.start())
        rid = self.start(SWING, B_LONG)
        b = self.planned(rid, quantity="0.20")
        self.x.price = "2101"
        self.x.half(self.x.plans[b]["pz_link_id"], "2100")
        self.m.advance(rid, n=8)
        self.assertEqual(self.x.cancels, [b])
        self.assertEqual(self.x.plans[a]["order_status"], "Untriggered")
        self.assertTrue(self.e.runs[rid]["half_done"])
        self.assertEqual(D(self.e.runs[rid]["body"]["stop_loss"]), D("2000"))
        for run in self.e.runs.values():
            self.e.holding(run, allow_plan=True)

    def test_close_waits_for_cancel_and_preserves_other_group(self):
        a = self.planned(self.start())
        rid = self.start(SWING, B_LONG)
        b = self.planned(rid, quantity="0.20")
        self.x.defer_cancel = True
        self.m.feed(2, "ETH平仓", reply_to_id="1")
        self.m.advance(rid, n=2)
        self.assertEqual(self.x.cancels, [b])
        self.assertFalse(any(body.get("reduce_only") for body in self.x.orders))
        self.x.plans[b]["order_status"] = "Deactivated"
        for _ in range(6):
            if rid in self.e.runs:
                self.e.tick(self.e.runs[rid])
        self.assertNotIn(rid, list(self.e.runs), self.e.ai.status()["logs"])
        self.assertEqual(self.x.cancels, [b])
        exit_order = self.x.orders[-1]
        self.assertTrue(exit_order["reduce_only"])
        self.assertEqual(exit_order["pz_link_id"], self.x.plans[b]["pz_link_id"])
        self.assertEqual(self.x.writes[-2:], [("cancel", b), ("create", exit_order["order_link_id"])])
        self.assertEqual(self.x.plans[a]["order_status"], "Untriggered")
        self.e.holding(self.e.run, allow_plan=True)

    def test_disarm_cancels_only_one_plan_and_leaves_both_protections(self):
        a = self.planned(self.start())
        rid = self.start(SWING, B_LONG)
        b = self.planned(rid, quantity="0.20")
        before = [dict(o) for o in self.x.stops]
        self.m.app.action("/stop", dict(peer=SWING))
        self.m.advance(rid, n=5)
        self.assertEqual(self.x.cancels, [b])
        self.assertEqual(self.x.plans[b]["order_status"], "Deactivated")
        self.assertEqual(self.x.plans[a]["order_status"], "Untriggered")
        self.assertEqual(self.x.stops, before)
        self.assertFalse(self.e.runs[rid].get("add_plan"))
        self.assertTrue(self.e.armed)
        self.assertFalse(self.e.swing_arm)

    def test_fill_during_close_cancellation_blocks_stale_exit(self):
        link = self.planned(self.start(SWING, B_SINGLE), quantity="0.20")
        self.x.defer_cancel = True
        self.m.feed(2, "ETH平仓", reply_to_id="1")
        self.assertEqual(self.x.cancels, [link])
        self.x.execute(link)
        self.m.advance(n=6)
        self.assertEqual(D(self.e.run["filled"]), D("0.40"))
        self.assertEqual(len(self.x.orders), 2)
        self.e.holding(self.e.run)

    def test_stop_add_handles_partial_execution_during_cancel_once(self):
        link = self.planned(self.start())
        self.x.defer_cancel = True
        self.e.ai.client.responses.create.side_effect = [f.answer({"strategy": "1"}, "cancel_add")]
        self.m.feed(2, "策略1取消补仓", PEER, reply_to_id="1")
        self.m.advance()
        self.assertEqual(self.x.cancels, [link], self.e.ai.status()["logs"])
        self.assertEqual(self.x.plans[link]["order_status"], "PendingCancel")
        self.x.execute(link, "0.25", "Cancelled")
        self.m.advance(n=8)
        self.assertEqual(self.e.run["state"], "持仓中")
        self.assertEqual(D(self.e.run["filled"]), D("1.25"))
        self.assertFalse(self.e.run["can_add"])
        self.e.holding(self.e.run)
        self.assertEqual(self.x.cancels, [link])
        self.assertEqual(len(self.x.orders), 2)

    def test_triggered_partial_fill_and_late_fill_are_counted_once(self):
        link = self.planned(self.start())
        self.x.defer_cancel = True
        self.x.price = "1980"
        row = self.x.plans[link]
        row["order_status"] = "Triggered"
        self.e.tick()
        self.assertEqual(self.e.run["leg"], 1)
        self.x.execute(link, "0.10", "PartiallyFilled")
        self.m.advance(n=2)
        self.assertEqual(self.x.cancels, [link])
        self.x.execute(link, "0.05", "Cancelled")
        self.m.advance(n=8)
        self.assertEqual(self.x.cancels, [link])
        self.assertEqual(D(self.e.run["filled"]), D("1.15"))
        self.assertFalse(self.e.run["can_add"])
        self.e.holding(self.e.run)
        self.assertEqual(len(self.x.orders), 2)

    def test_changed_position_link_freezes_without_cancelling_foreign_order(self):
        link = self.planned(self.start())
        self.x.plans[link]["pz_link_id"] = "other-position"
        self.e.supervise(self.e.run, {})
        self.assertTrue(self.e.run["review"])
        self.assertEqual(self.e.run["pz_link_id"], "P1")
        self.assertFalse(self.x.cancels)
        self.assertEqual(len(self.x.orders), 2)

    def test_full_take_profit_cancels_untriggered_add_before_finishing(self):
        link = self.planned(self.start())
        self.x.price = "2100"
        self.x.half("P1", "2100")
        self.x.stops.clear()
        for _ in range(8):
            if self.e.runs:
                self.e.tick()
        self.assertEqual(self.x.cancels, [link])
        self.assertFalse(self.e.runs)
        self.assertFalse(self.x.active("ETHUSDT"))
        self.assertEqual(len(self.x.orders), 2)

    def test_partial_first_fill_forbids_a_plan(self):
        self.start()
        entry = self.x.history[self.x.orders[0]["order_link_id"]]
        entry.update(order_status="Cancelled", cum_exec_qty="0.5")
        self.x.pos["P1"]["size"] = "0.5"
        for child in self.x.stops:
            child["qty"] = "0.5"
        self.m.advance(n=8)
        self.assertEqual(self.e.run["state"], "持仓中")
        self.assertFalse(self.e.run["can_add"])
        self.assertEqual(len(self.x.orders), 1)
