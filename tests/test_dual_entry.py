"""B dual-entry plans, using a fake model, exchange and temporary account ledger."""
import unittest
from decimal import Decimal as D
from unittest.mock import patch

import test_disclaimer_plan as marked
import test_planned_adds as adds
import test_runtime_isolation as runtime
import test_swing as b
from safex_reader import swing_ai, swing_policy
from safex_reader.easicoin import Blocked, RemoteError
from safex_reader.ledger import verify_add_order


FOOTER = "\n\n" + "\n".join(swing_ai._PLAN_NOTES) + "\n我开了 300\n@所有人"
ETH = "二饼\n1750/1730分批 多\n损带 1705\n目标 1880～2000\n损失控制在总仓位的 1%以内（以损定仓）"
BTC = "大饼\n49850/49400分批多\n损带49000\n目标51188-52800\n损失控制在总仓位的 0.8%以内（以损定仓）"
LONG = dict(b.BASE, asset_name="二饼", method=None, entry="1750", add="1730", stop="1705",
            targets=["1880","2000"], risk="1", evidence="1750/1730分批 多")
BITCOIN = dict(b.BASE, asset_name="大饼", symbol="BTCUSDT", method=None, entry="49850", add="49400",
               stop="49000", targets=["51188","52800"], risk="0.8", evidence="49850/49400分批多")
SHORT = "ETH\n2000 ／ 2020 分批做空\n止损2040\n目标1900\n损本金1.2%"
SELL = dict(b.BASE, direction="SHORT", method=None, add="2020", stop="2040",
            targets=["1900"], evidence="2000 ／ 2020 分批做空")


class DualParsing(unittest.TestCase):
    def test_both_aliases_and_combined_model_field(self):
        for text, data in ((ETH,LONG),(BTC,BITCOIN)):
            for entry,add in ((data["entry"],data["add"]), (data["entry"],None),
                              (data["entry"]+"/"+data["add"],None)):
                args=marked.extraction(text, **dict(data,entry=entry,add=add))
                result=swing_ai.validate(args,text+FOOTER,marked=True)
                self.assertTrue(result["dual_entry"] and result["disclaimer_plan"])
                self.assertEqual((result["entry"],result["add"]),(data["entry"],data["add"]))
                self.assertEqual(result["targets"],data["targets"])

    def test_plain_single_target_keeps_first_order_rules(self):
        args=b.arguments(SHORT,**SELL)
        plan=swing_ai.validate(args,SHORT)
        self.assertTrue(plan["dual_entry"] and plan["plain_entry"])
        source=dict(plan,origin="ai",author=b.AUTH,issues=[])
        for changes in (dict(plain_market=False), dict(plain_market=True,manual_add=False)):
            with self.assertRaises(Blocked):
                swing_policy.fields(source,dict(b.CFG,**changes))
        fields=swing_policy.fields(source,dict(b.CFG,plain_market=True))
        self.assertEqual((fields["entry_type"],fields["add_entry"]),("MARKET","2020"))

    def test_explicit_limit_and_decimal_prices_preserve_precision(self):
        text=ETH.replace("1750/1730分批 多","1750.50/1730.25 分批挂单做多")
        args=b.arguments(text,**dict(LONG,method="LIMIT",entry="1750.50",add="1730.25",
                                     evidence="1750.50/1730.25 分批挂单做多"))
        plan=swing_ai.validate(args,text)
        self.assertEqual((plan["entry"],plan["add"],plan["method"]),("1750.50","1730.25","LIMIT"))

    def test_ambiguous_mismatched_or_unsafe_pairs_block(self):
        for text,changes in (
            (ETH,dict(add="1720")), (ETH,dict(entry="1730",add="1750")),
            (ETH,dict(evidence="分批 多")), (ETH,dict(targets=["2000"])),
            (ETH+"\n这两笔二选一",{}), (ETH+"\n等确认",{}), (ETH+"\n三七分仓",{}),
            (ETH+"\n补仓1720",{}), (ETH+"\n不要跟",{}),
            (ETH.replace("1730","1705"),dict(add="1705",evidence="1750/1705分批 多")),
            (ETH.replace("1730","1760"),dict(add="1760",evidence="1750/1760分批 多")),
            (ETH.replace("1730","1730/1720"),dict(evidence="1750/1730/1720分批 多")),
            (ETH.replace("分批","二选一"),dict(evidence="1750/1730二选一 多")),
        ):
            with self.subTest(text=text,changes=changes), self.assertRaises(Blocked):
                swing_ai.validate(marked.extraction(text,**dict(LONG,**changes)),text+FOOTER,marked=True)


class RestingLimits(adds.ConditionalVenue):
    def create(self,body):
        if not body.get("pz_link_id") or body.get("reduce_only"):
            return super().create(body)
        link=body["order_link_id"]
        self.writes.append(("create",link))
        self.orders.append(dict(body))
        self.plans[link]=dict(body,order_id="second",reduce_only=False,order_status="New",
                              cum_exec_qty="0",leaves_qty=body["qty"],trigger_price="0.00",
                              trigger_by="UNKNOWN",trigger_direction="UNKNOWN",stop_order_type="UNKNOWN")
        if self.lose_receipt:
            raise RemoteError("missing ack")
        return "second",body["pz_link_id"]


class DualOrders(unittest.TestCase):
    def setUp(self):
        self.m=b.Multi()
        self.addCleanup(self.m.doCleanups)
        self.m.setUp()
        self.e=self.m.e
        self.x=self.e.client=self.m.x=RestingLimits()
        self.e.configure_swing(dict(b.CFG,disclaimer_plan=True,plain_market=True))
        self.e.arm_swing(estimate_at_max=True,follow_multiplier=3)
        self.e.swing_arm["since"]-=15

    def submit(self,text=ETH,terms=LONG,price="1750"):
        self.x.price=price
        self.e.ai.client.responses.create.side_effect=[b.answer(marked.extraction(text,**terms))]
        self.m.feed(1,text+FOOTER)
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()["logs"])
        self.assertFalse(self.x.plans)

    def second(self):
        self.m.advance(n=8)
        self.assertEqual(len(self.x.orders),2,self.e.run["detail"])
        first,second=self.x.orders
        self.assertEqual((second["order_type"],second["time_in_force"]),("Limit","GoodTillCancel"))
        self.assertFalse({"trigger_price","trigger_by","stop_order_type","trigger_direction"} & second.keys())
        self.assertEqual(second["pz_link_id"],self.e.run["pz_link_id"])
        for key in ("qty","take_profit","stop_loss","side","position_idx","symbol"):
            self.assertEqual(first[key],second[key])
        self.assertEqual(self.e.run["add_plan"]["status"],"New")
        return second["order_link_id"]

    def test_three_times_one_budget_resting_second_and_combined_protection(self):
        self.submit()
        self.assertEqual(self.x.orders[0]["order_type"],"Market")
        link=self.second()
        self.assertEqual(self.x.orders[1]["price"],"1730")
        self.assertEqual(D(self.e.run["loss_usdt"]),D(30))
        qty=D(self.x.orders[0]["qty"])
        self.assertEqual(qty,D("0.42"))
        self.assertLessEqual(qty*(45+25),D(30))
        self.x.execute(link)
        self.m.advance(n=7)
        self.assertEqual(D(self.e.run["filled"]),qty*2)
        self.e.holding(self.e.run)
        self.assertEqual(len(self.x.orders),2)

    def test_short_loss_of_ack_is_read_by_original_link_and_cancelled_on_stop(self):
        self.submit(SHORT,SELL,"2000")
        self.x.lose_receipt=True
        link=self.second()
        self.assertEqual((self.x.orders[1]["side"],self.x.orders[1]["price"]),("Sell","2020"))
        self.e.disarm()
        self.m.advance(n=4)
        self.assertEqual(self.x.cancels,[link])
        self.assertEqual(len(self.x.orders),2)

    def test_marked_first_converts_to_limit_and_waits_for_fill(self):
        self.submit(price="1760")
        first=self.x.orders[0]
        self.assertEqual((first["order_type"],first["price"]),("Limit","1750"))
        row=self.x.history[first["order_link_id"]]
        row.update(order_status="New",cum_exec_qty="0",leaves_qty=first["qty"])
        self.x.pos.clear()
        self.x.stops.clear()
        self.m.advance()
        self.assertEqual(self.e.run["state"],"等待成交")
        self.assertEqual(len(self.x.orders),1)
        self.x.price="1750"
        row.update(order_status="Filled",cum_exec_qty=first["qty"],leaves_qty="0")
        self.x.seed(row["pz_link_id"],row["symbol"],row["qty"],row["take_profit"],row["stop_loss"])
        self.second()
        self.assertEqual(self.x.orders[1]["price"],"1730")

    def test_btc_as_plain_limit_and_does_not_use_the_personal_amount(self):
        self.submit(BTC,BITCOIN,"49850")
        self.second()
        self.assertEqual(self.x.orders[1]["price"],"49400")
        self.assertEqual(D(self.e.run["loss_usdt"]),D(24))
        self.assertEqual(D(self.x.orders[1]["qty"]),D("0.018"))

    def test_initial_protection_failure_prevents_second(self):
        self.submit()
        self.x.stops.clear()
        for _ in range(6):
            self.e.supervise(self.e.run,{})
        self.assertTrue(self.e.run.get("review"))
        self.assertEqual(len(self.x.orders),1)

    def test_legacy_authorization_cannot_open_double_price_as_one_leg(self):
        self.e.swing_arm["add_mode"]=None
        self.e.ai.client.responses.create.side_effect=[b.answer(marked.extraction(ETH,**LONG))]
        self.m.feed(1,ETH+FOOTER)
        self.assertFalse(self.x.orders)
        self.assertIn("双价",self.e.ai.status()["logs"][0]["detail"])

    def test_price_crossed_before_second_no_chase(self):
        self.submit()
        self.x.price="1729"
        self.m.advance(n=8)
        self.assertFalse(self.e.run["can_add"])
        self.assertEqual(len(self.x.orders),1)
        self.e.holding(self.e.run)

    def test_missing_protection_history_waits_then_places_only_once(self):
        self.submit()
        self.m.advance(n=2)
        self.assertIn("oid",self.e.run["intent"])
        near=next(o for o in self.x.stops if o["order_id"]==self.e.run["intent"]["oid"])
        history=dict(near)
        near["pz_link_id"]=""
        with patch.object(self.x,"_request",return_value=dict(list=None)) as lookup:
            self.e.supervise(self.e.run,{})
            self.assertFalse(self.e.run.get("review"))
            self.assertEqual(len(self.x.orders),1)
            lookup.return_value=dict(list=[history])
            self.m.advance(n=1)
        near.update(history)
        self.second()
        self.assertEqual(len(self.x.stops),3)

    def test_partial_first_never_places_second(self):
        self.submit()
        row=self.x.history[self.x.orders[0]["order_link_id"]]
        row.update(order_status="Cancelled",cum_exec_qty="0.20")
        self.x.pos["P1"]["size"]="0.20"
        for child in self.x.stops:
            child["qty"]="0.20"
        self.m.advance(n=8)
        self.assertFalse(self.e.run["can_add"])
        self.assertEqual(len(self.x.orders),1)
        self.e.holding(self.e.run)

    def test_partial_second_cancels_only_remainder_and_protects_fill(self):
        self.submit()
        link=self.second()
        self.x.execute(link,"0.20","PartiallyFilled")
        self.m.advance(n=8)
        self.assertEqual(self.x.cancels,[link])
        self.assertEqual(D(self.e.run["filled"]),D("0.62"))
        self.assertEqual(len(self.x.orders),2)
        self.e.holding(self.e.run)

    def test_reject_wrong_limit_split_or_trigger(self):
        self.submit()
        link=self.second()
        for change in (dict(price="1729"),dict(pz_link_id="another"),dict(trigger_price="1730"),
                       dict(stop_order_type="Stop"),dict(order_status="Untriggered"),dict(order_id="foreign")):
            with self.subTest(change=change),self.assertRaises(Blocked):
                verify_add_order(self.e.run,dict(self.x.plans[link],**change))

    def check_restart(self,leg):
        self.e=self.m.e=runtime.RuntimeIsolation.restart(self)
        self.e.resume_swing()
        self.e.reconcile_one()
        self.assertFalse(self.e.run.get("review"),self.e.run["detail"])
        self.m.advance(n=4)
        self.assertEqual(self.e.run["leg"],leg)
        self.assertEqual(len(self.x.orders),2)

    def test_restart_waiting_never_reissues(self):
        self.submit()
        self.second()
        self.check_restart(1)

    def test_restart_filled_never_reissues(self):
        self.submit()
        link=self.second()
        self.x.execute(link)
        self.m.advance(n=6)
        self.check_restart(2)
