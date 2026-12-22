"""Offline B sizing, including the second quote and a later equal-size add."""
from decimal import Decimal as D
from unittest import TestCase

from safex_reader import swing_policy
from safex_reader.easicoin import Blocked
from test_swing import CFG, Venue


class SwingMultiplierTests(TestCase):
    def setUp(self):
        self.x=Venue()
        self.x.balance=D(10000)
        self.rules=swing_policy.policy(CFG)
        self.f=dict(contract_candidate="ETHUSDT",direction="LONG",entry_type="MARKET",
                    reference_entry="2000",stop_loss="1950",add_entry="1980",
                    risk_percent="0.8",targets=["2050","2100"])

    def quote(self,**kw):
        symbol=self.f["contract_candidate"]
        return swing_policy.size(self.f,self.rules,self.x.wallet(),self.x.instrument(symbol),
                                 self.x.risk(symbol),self.x.ticker(symbol),**kw)

    def test_one_budget_for_both_legs(self):
        base=self.quote()
        self.assertEqual(D(base["body"]["qty"]),1)
        for m in range(1,6):
            with self.subTest(multiplier=m):
                order=self.quote(follow_multiplier=m)
                self.assertEqual(order["follow_multiplier"],m)
                self.assertEqual(order["base_qty"],base["body"]["qty"])
                self.assertEqual(D(order["body"]["qty"]),m)
                self.assertEqual(order["add_qty"],order["body"]["qty"])
                self.assertEqual(D(order["loss_usdt"]),80*m)
                self.assertEqual(D(order["leg_loss"]),50*m)
                self.assertEqual(D(order["stop_loss_estimate"]),80*m)
                for key in ("margin","notional","maintenance_estimate","usable_loss"):
                    self.assertEqual(D(order[key]),m*D(base[key]))
                for key in ("step","min_qty","leverage","first_tp"):
                    self.assertEqual(order[key],base[key])
                self.assertEqual(order["body"],dict(base["body"],qty=order["body"]["qty"]))
        self.assertEqual(self.f["risk_percent"],"0.8")
        self.f["add_entry"]=None
        single=self.quote(follow_multiplier=3)
        self.assertIsNone(single["add_qty"])
        self.assertEqual(D(single["body"]["qty"]),D("4.8"))

    def test_single_target_short_with_reserve_and_explicit_cap(self):
        self.f.update(direction="SHORT",stop_loss="2050",targets=["1900"],add_entry=None)
        self.rules["reserve_pct"]="10"
        self.rules["loss_cap"]="125"
        order=self.quote(follow_multiplier=3)
        self.assertEqual(D(order["loss_usdt"]),125)
        self.assertEqual(D(order["usable_loss"]),D("112.5"))
        self.assertEqual(D(order["body"]["qty"]),D("2.25"))
        self.assertEqual(D(order["base_qty"]),D("0.75"))

    def test_signal_cannot_select_a_multiplier_and_invalid_settings_are_rejected(self):
        self.f["follow_multiplier"]=5
        self.assertEqual(D(self.quote()["body"]["qty"]),1)
        for value in (None,True,"3",3.0,0,-1,6):
            with self.subTest(value=value), self.assertRaises(Blocked):
                self.quote(follow_multiplier=value)

    def test_limit_rounds_split_quantity_before_scaling(self):
        self.x.price="48500"
        self.x.balance=D(11450)
        self.f.update(contract_candidate="BTCUSDT",entry_type="LIMIT",reference_entry="48288",
                      stop_loss="47440",targets=["49300","51500"],risk_percent="1",add_entry=None)
        self.rules["leverage"]={"BTCUSDT":100}
        order=self.quote(follow_multiplier=3)
        self.assertEqual(D(order["base_qty"]),D(".134"))
        self.assertEqual(D(order["body"]["qty"]),D(".402"))
        self.assertEqual(D(order["step"]),D(".001"))

    def test_requote_can_only_shrink_both_legs(self):
        first=self.quote(follow_multiplier=3)
        caps=dict(qty_cap=first["body"]["qty"],estimate_cap=first["stop_loss_estimate"])
        for price,expected in (("2005","2.82"),("1998","3")):
            self.x.price=price
            order=self.quote(follow_multiplier=3,**caps)
            self.assertEqual(D(order["body"]["qty"]),D(expected))
            self.assertEqual(order["add_qty"],order["body"]["qty"])
            self.assertEqual(D(order["base_qty"]),D(expected)/3)
            self.assertLessEqual(D(order["stop_loss_estimate"]),240)

    def test_add_reuses_submitted_multiplier_amount_and_budget_even_after_wallet_top_up(self):
        for m in (1,3):
            with self.subTest(multiplier=m):
                self.x.balance=D(10000)
                first=self.quote(follow_multiplier=m)
                if m==1:  # A plan saved before multipliers existed.
                    del first["follow_multiplier"],first["base_qty"]
                run=dict(first,leg=2,filled=first["body"]["qty"],first_loss=first["leg_loss"],
                         pz_link_id="p1",budget_plan=first)
                pos=dict(symbol="ETHUSDT",side="Buy",position_idx=1,pz_link_id="p1",leverage="200",
                         size=run["filled"],entry_price="2000")
                self.rules=swing_policy.with_leverage(self.f,self.rules,[pos],run=run)
                self.x.balance*=2
                add=self.quote(run=run,planned="Limit",follow_multiplier=5,
                               qty_cap=first["add_qty"],estimate_cap=first["stop_loss_estimate"])
                swing_policy.verify_add(run,add,pos)
                self.assertEqual(add["follow_multiplier"],m)
                self.assertEqual(add["body"]["qty"],first["add_qty"])
                self.assertEqual(D(add["loss_usdt"]),80*m)
                self.assertEqual(D(add["leg_loss"]),30*m)
                self.assertEqual(D(add["stop_loss_estimate"]),80*m)
                self.rules["current_loss"]=str(50*m+1)
                with self.assertRaisesRegex(Blocked,"超过风险预算"):
                    self.quote(run=run,planned="Market")

    def test_tier_and_available_margin_are_checked_at_the_final_size(self):
        self.x.risk=lambda symbol: [dict(symbol=symbol,limit="10000",max_leverage="200",
                                         maintain_margin=".0025")]
        self.quote()
        with self.assertRaisesRegex(Blocked,"风险限额"):
            self.quote(follow_multiplier=3)
        self.x=Venue()
        self.x.wallet=lambda: (D(10000),D(200))
        self.quote()
        with self.assertRaisesRegex(Blocked,"可用余额不足"):
            self.quote(follow_multiplier=3)
