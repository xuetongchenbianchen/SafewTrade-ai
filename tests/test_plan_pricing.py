"""Offline sizing, order construction and REST evidence for exchange-hosted adds."""
from decimal import Decimal as D
from unittest import TestCase
from unittest.mock import Mock, call

from safex_reader import swing_policy
from safex_reader.easicoin import Blocked, Exchange, RemoteError, plan
from test_easi import Fake, RULES, SYMBOL


class PlanPricing(TestCase):
    def setUp(self):
        venue=Fake()
        self.info=venue.instrument(SYMBOL)
        self.risks=venue.risk(SYMBOL)
        self.ticker=venue.ticker(SYMBOL)
        self.wallet=venue.wallet()

    @staticmethod
    def fields(long=True):
        tp="2100" if long else "1900"
        return dict(contract_candidate=SYMBOL,direction="LONG" if long else "SHORT",
                    entry_type="MARKET",reference_entry="2000",add_entry="1980" if long else "2020",
                    take_profit=tp,stop_loss="1960" if long else "2040",
                    position_percent_each_as_written="1",leverage_as_written=200,
                    risk_percent="1.2",targets=["2050" if long else "1950",tp])

    def a(self, fields, *, rules=RULES, **kw):
        return plan(fields,rules,self.wallet,self.info,self.risks,self.ticker,**kw)

    def b(self, fields, rules, **kw):
        return swing_policy.size(fields,rules,self.wallet,self.info,self.risks,self.ticker,**kw)

    def swing_run(self, fields):
        rules=dict(manual_add=True,leverage={SYMBOL:200},reserve_pct="0")
        first=self.b(fields,rules)
        self.assertNotIn("trigger_price",first["body"])
        run=dict(first,leg=2,filled=first["body"]["qty"],first_loss=first["leg_loss"],
                 pz_link_id="split-1",budget_plan=first)
        position=dict(symbol=SYMBOL,size=run["filled"],entry_price="2000",leverage="200",
                      pz_link_id="split-1",position_idx=first["body"]["position_idx"],side=first["body"]["side"])
        return run,position,swing_policy.with_leverage(fields,rules,[position],run=run)

    def test_both_sides_and_execution_types_use_original_trigger(self):
        for long in (True,False):
            fields=self.fields(long)
            first=self.a(fields)
            self.assertNotIn("trigger_price",first["body"])
            run,position,rules=self.swing_run(fields)
            self.assertNotIn("add_requested",run)
            # Deliberately more than 0.5% from the trigger. No market chase check here.
            self.ticker["last_price"]="2030" if long else "1970"
            for kind in ("Limit","Market"):
                with self.subTest(long=long,kind=kind):
                    a=self.a(fields,adding=True,budget=first["margin"],qty_cap=first["add_qty"],planned=kind)
                    b=self.b(fields,rules,run=run,qty_cap=run["filled"],estimate_cap="12",planned=kind)
                    swing_policy.verify_add(run,b,position)
                    self.assertEqual(D(a["body"]["qty"]),D("1.01" if long else ".99"))
                    self.assertEqual(D(a["stop_loss_estimate"]),D(a["body"]["qty"])*20)
                    self.assertEqual(D(b["body"]["qty"]),D(".20"))
                    self.assertEqual(D(b["notional"]),D(".20")*D(fields["add_entry"]))
                    self.assertEqual(D(b["leg_loss"]),4)
                    self.assertEqual(D(b["stop_loss_estimate"]),12)
                    for order in (a,b):
                        expected=dict(symbol=SYMBOL,side="Buy" if long else "Sell",position_idx=1 if long else 2,
                                      order_type=kind,qty=order["body"]["qty"],stop_order_type="Stop",
                                      trigger_price=fields["add_entry"],trigger_by="LastPrice",
                                      time_in_force="GoodTillCancel" if kind=="Limit" else "ImmediateOrCancel",
                                      take_profit=fields["take_profit"],stop_loss=fields["stop_loss"],
                                      tp_trigger_by="LastPrice",sl_trigger_by="LastPrice")
                        if kind=="Limit":
                            expected["price"]=fields["add_entry"]
                        self.assertEqual(order["body"],expected)
            self.ticker["last_price"]="2000"

    def test_first_orders_and_invalid_adds_never_become_stop_orders(self):
        f=self.fields()
        run,_,rules=self.swing_run(f)
        for quote in (lambda: self.a(f,planned="Limit"),
                      lambda: self.b(f,rules,planned="Market"),
                      lambda: self.a(f,adding=True,budget="10",planned="limit"),
                      lambda: self.a(f,rules=dict(RULES,loss_usdt="3"),adding=True,budget="10",planned="Limit"),
                      lambda: self.b(f,dict(rules,manual_add=False),run=run,planned="Limit"),
                      lambda: self.b(f,rules,run=dict(run,leg=1),planned="Limit"),
                      lambda: self.b(f,rules,run=dict(run,half_done=True),planned="Limit"),
                      lambda: self.b(f,rules,run=dict(run,add_requested=True))):
            with self.assertRaises(Blocked):
                quote()
        for level in (None,"1980.005","1950","1960","2000","2010"):
            changed=dict(f,add_entry=level)
            with self.subTest(level=level), self.assertRaises(Blocked):
                self.a(changed,adding=True,budget="10",planned="Market")
            with self.subTest(level=level), self.assertRaises(Blocked):
                self.b(changed,rules,run=run,planned="Limit")
        with self.assertRaises(Blocked):
            self.b(dict(f,add_entry="1980.005"),rules)

    def test_last_price_must_still_be_on_the_untriggered_side(self):
        for long in (True,False):
            f=self.fields(long)
            run,_,rules=self.swing_run(f)
            for last in (f["add_entry"],"1979.99" if long else "2020.01"):
                self.ticker["last_price"]=last
                with self.assertRaisesRegex(Blocked,"补仓价"):
                    self.a(f,adding=True,budget="10",planned="Limit")
                with self.assertRaisesRegex(Blocked,"补仓价"):
                    self.b(f,rules,run=run,planned="Market")
            self.ticker["last_price"]="2000"

    def test_existing_quantity_loss_and_available_balance_limits_still_apply(self):
        f=self.fields()
        run,_,rules=self.swing_run(f)
        order=self.a(f,adding=True,budget="10",planned="Limit",qty_cap=".50",estimate_cap="7.89")
        self.assertEqual(D(order["body"]["qty"]),D(".39"))
        for change in (dict(qty_cap=".19"),dict(estimate_cap="11.99")):
            with self.assertRaises(Blocked):
                self.b(f,rules,run=run,planned="Limit",**change)
        with self.assertRaises(Blocked):
            self.b(f,dict(rules,current_loss="8.01"),run=run,planned="Limit")
        self.wallet=(D(1000),D(1))
        with self.assertRaises(Blocked):
            self.a(f,adding=True,budget="10",planned="Market")
        with self.assertRaises(Blocked):
            self.b(f,rules,run=run,planned="Limit")


class PlannedOrderREST(TestCase):
    def setUp(self):
        self.x=Exchange()
        self.child=dict(symbol=SYMBOL,order_id="child",order_link_id="add-1",pz_link_id="split-1",
                        side="Buy",position_idx=1,reduce_only=False,order_type="Limit",
                        price="1980",qty="0.2",order_status="New",cum_exec_qty="0")
        self.parent=dict(self.child,order_id="parent",order_status="Active",stop_order_type="Stop",
                         trigger_price="1980",trigger_direction=2,trigger_by="LastPrice")

    def lookup(self,*pages):
        self.x._request=Mock(side_effect=pages)
        return self.x.planned_order(SYMBOL,"add-1")

    def test_both_endpoints_include_conditional_orders_and_preserve_link_across_pages(self):
        result=self.lookup(dict(list=[self.child]),dict(list=[self.parent],next_page_cursor="a+b"),
                           dict(list=[dict(self.child,qty=".20",order_status="Created")]))
        self.assertEqual(result,dict(self.child,_plan_parent_id="parent"))
        params=dict(symbol=SYMBOL,order_link_id="add-1",order_filter="All")
        self.assertEqual(self.x._request.call_args_list,
                         [call("trade/activity-orders",params),call("trade/orders",params),
                          call("trade/orders",dict(params,cursor="a+b"))])

    def test_active_alone_does_not_confirm_execution(self):
        self.assertEqual(self.lookup(dict(list=None),dict(list=[self.parent])),self.parent)
        self.assertIsNone(self.lookup(dict(list=[]),dict(list=[])))
        waiting=dict(self.parent,order_status="Untriggered")
        self.assertEqual(self.lookup(dict(list=[dict(waiting,pz_link_id="")]),dict(list=[waiting])),waiting)
        filled=dict(self.child,order_status="Filled",cum_exec_qty=".20")
        self.assertEqual(self.lookup(dict(list=[]),dict(list=[filled,self.parent])),
                         dict(filled,_plan_parent_id="parent"))

    def test_market_child_can_omit_the_parents_trigger_fields(self):
        parent=dict(self.parent,side="Sell",position_idx=2,trigger_direction="1",trigger_price="2020",
                    order_type="Market",price="")
        child=dict(self.child,side="Sell",position_idx=2,order_type="Market",price="0",
                   trigger_by="UNKNOWN",trigger_direction="UNKNOWN",stop_order_type="UNKNOWN",trigger_price="0")
        self.assertEqual(self.lookup(dict(list=[child]),dict(list=[parent])),
                         dict(child,_plan_parent_id="parent"))
        with self.assertRaises(Blocked):
            self.lookup(dict(list=[child]),dict(list=[dict(parent,trigger_direction="2")]))

    def test_missing_split_id_requires_consistent_history_by_exact_exchange_id(self):
        waiting=dict(self.parent,order_status="Untriggered")
        live=dict(waiting,pz_link_id="")
        self.x._request=Mock(return_value=dict(list=[waiting]))
        self.assertEqual(self.x.linked_order(SYMBOL,live),waiting)
        self.x._request.assert_called_once_with("trade/orders",
                                               dict(symbol=SYMBOL,order_id="parent",order_filter="All"))
        for change in (dict(order_link_id="other"),dict(qty=".21"),dict(trigger_price="1979")):
            self.x._request.return_value=dict(list=[dict(waiting,**change)])
            with self.assertRaises(Blocked):
                self.x.linked_order(SYMBOL,live)

    def test_reject_conflicting_or_ambiguous_evidence(self):
        for change in (dict(symbol="BTCUSDT"),dict(order_link_id="another"),dict(side="Sell"),
                       dict(position_idx=2),dict(reduce_only=True),dict(qty=".25"),dict(price="1981"),
                       dict(order_type="Market"),dict(pz_link_id=""),dict(pz_link_id="split-2"),
                       dict(order_status="Active"),dict(order_status="Untriggered"),dict(_plan_parent_id="bad")):
            with self.subTest(change=change), self.assertRaises(Blocked):
                self.lookup(dict(list=[dict(self.child,**change)]),dict(list=[self.parent]))
        with self.assertRaises(Blocked):
            self.lookup(dict(list=[self.child]),dict(list=[self.parent,dict(self.child,order_id="other")]))
        with self.assertRaises(Blocked):
            self.lookup(dict(list=[self.child]),dict(list=[dict(self.child,pz_link_id="split-2")]))
        for change in (dict(trigger_price="1979"),dict(trigger_by="MarkPrice"),dict(trigger_direction=1)):
            with self.subTest(change=change), self.assertRaises(Blocked):
                self.lookup(dict(list=[self.parent]),dict(list=[dict(self.parent,**change)]))
        with self.assertRaises(Blocked):
            self.lookup(dict(list=[]),dict(list=[],next_page_cursor="r"),dict(list=[],next_page_cursor="r"))

    def test_cancel_uses_one_client_id_and_does_not_replay_conflicting_receipt(self):
        self.x._request=Mock(return_value=dict(order_link_id="other"))
        with self.assertRaises(RemoteError):
            self.x.cancel(SYMBOL,"add-1")
        with self.assertRaises(Blocked):
            self.x.cancel(SYMBOL,"")
        self.x._request.assert_called_once_with("cancel-order",dict(symbol=SYMBOL,order_link_id="add-1"),write=True)
