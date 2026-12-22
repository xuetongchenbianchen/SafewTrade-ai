"""Offline A sizing for the multiplier locked to a strategy."""
from decimal import Decimal as D
from unittest import TestCase

from safex_reader.ai_tools import parse_signal
from safex_reader.easicoin import Blocked, plan, policy
from test_easi import Fake, LONG, RULES, SHORT, SYMBOL


class FollowMultiplierA(TestCase):
    def setUp(self):
        self.venue = Fake()
        self.venue.balance = D("10000")
        self.info = self.venue.instrument(SYMBOL)
        self.risks = self.venue.risk(SYMBOL)
        self.wallet = self.venue.wallet()
        self.fields = parse_signal(LONG.replace("1980", "1920").replace("1960", "1900"))["fields"]
        self.rules = dict(RULES, percent="1")

    def calculate(self, **kwargs):
        return plan(self.fields, self.rules, self.wallet, self.info, self.risks,
                    self.venue.ticker(SYMBOL), **kwargs)

    def test_each_price_rounds_separately_before_scaling(self):
        self.assertEqual(self.calculate(), self.calculate(follow_multiplier=1))
        base = self.calculate()
        self.assertEqual((base["body"]["qty"], base["add_qty"]), ("10.00", "10.41"))
        for factor in range(1, 6):
            with self.subTest(factor=factor):
                order = self.calculate(follow_multiplier=factor)
                self.assertEqual(order["follow_multiplier"], factor)
                self.assertEqual(order["base_qty"], "10.00")
                self.assertEqual(order["body"], dict(base["body"], qty=str(D("10.00") * factor)))
                self.assertEqual(D(order["add_qty"]), D("10.41") * factor)
                self.assertEqual(D(order["margin"]), 100 * factor)
                self.assertEqual(D(order["notional"]), 20000 * factor)
                self.assertEqual(D(order["stop_loss_estimate"]), D("1208.20") * factor)
                self.assertEqual(D(order["maintenance_estimate"]), D("99.968") * factor)
                self.assertEqual(order["leverage"], 200)
        self.assertEqual(self.info["lot_size_filter"]["qty_step"], ".01")
        self.assertEqual(self.fields["position_percent_each_as_written"], "1")

    def test_add_uses_locked_margin_even_if_wallet_changes(self):
        first = self.calculate(follow_multiplier=3)
        self.wallet = (D("20000"), D("19000"))
        for kind in ("Limit", "Market"):
            with self.subTest(kind=kind):
                order = self.calculate(follow_multiplier=3, adding=True, planned=kind,
                                       budget=first["margin"], qty_cap=first["add_qty"],
                                       estimate_cap="624.60")
                self.assertEqual(order["margin"], first["margin"])
                self.assertEqual(order["base_qty"], "10.41")
                self.assertEqual(order["body"]["qty"], "31.23")
                self.assertEqual(order["body"]["trigger_price"], "1920")
                self.assertEqual(D(order["stop_loss_estimate"]), D("624.60"))
                self.assertIsNone(order["add_qty"])

    def test_recheck_keeps_add_reserve_and_does_not_scale_caps(self):
        first = self.calculate(follow_multiplier=3)
        caps = dict(follow_multiplier=3, qty_cap=first["body"]["qty"],
                    estimate_cap=first["stop_loss_estimate"])
        self.assertEqual(self.calculate(**caps), first)
        self.venue.price = "1990"
        self.assertEqual(self.calculate(**caps)["body"]["qty"], "30.00")
        self.venue.price = "2005"
        checked = self.calculate(**caps)
        self.assertEqual(checked["body"]["qty"], "28.56")
        self.assertEqual(checked["base_qty"], "9.52")
        self.assertEqual(checked["add_qty"], "31.23")
        self.assertLessEqual(D(checked["stop_loss_estimate"]), D(first["stop_loss_estimate"]))

    def test_recheck_rejects_a_cap_that_cannot_represent_whole_base_lots(self):
        with self.assertRaisesRegex(Blocked, "合约步进"):
            self.calculate(qty_cap="9.995")
        with self.assertRaisesRegex(Blocked, "跟单倍率"):
            self.calculate(follow_multiplier=3, qty_cap="29.99")
        checked = self.calculate(follow_multiplier=3, qty_cap="29.97")
        self.assertEqual(checked["body"]["qty"], "29.97")
        self.assertEqual(checked["base_qty"], "9.99")

    def test_short_fixed_loss_scales_budget_once_and_disables_add(self):
        self.fields = parse_signal(SHORT)["fields"]
        self.rules = policy(dict(symbols=SYMBOL, sizing="fixed_loss", loss_usdt="10"))
        order = self.calculate(follow_multiplier=3)
        self.assertEqual(self.rules["loss_usdt"], "10")
        self.assertEqual(order["loss_usdt"], "30")
        self.assertEqual(order["base_qty"], "0.33")
        self.assertEqual(order["body"]["qty"], "0.99")
        self.assertEqual(D(order["stop_loss_estimate"]), D("29.70"))
        self.assertEqual(D(order["notional"]), D("1999.80"))
        self.assertEqual(D(order["margin"]), D("9.999"))
        self.assertIsNone(order["add_qty"])
        checked = self.calculate(follow_multiplier=3, qty_cap="0.99", estimate_cap="25")
        self.assertEqual(checked["body"]["qty"], "0.81")
        self.assertEqual(checked["loss_usdt"], "30")
        with self.assertRaisesRegex(Blocked, "不允许补仓"):
            self.calculate(follow_multiplier=3, adding=True)

    def test_legacy_fixed_loss_keeps_original_amount_text_at_one(self):
        self.rules = policy(dict(symbols=SYMBOL, sizing="fixed_loss", loss_usdt="010.00"))
        order = self.calculate()
        self.assertEqual(order["loss_usdt"], self.rules["loss_usdt"])
        self.assertEqual(order["follow_multiplier"], 1)
        self.assertEqual(order["body"]["qty"], order["base_qty"])
        self.assertEqual(self.calculate(follow_multiplier=2)["loss_usdt"], "20.00")

    def test_only_server_factor_is_used_and_filter_reads_original_percent(self):
        self.fields.update(follow_multiplier=5, add_entry=None)
        self.assertEqual(self.calculate()["body"]["qty"], "10.00")
        self.assertEqual(self.calculate(follow_multiplier=2)["body"]["qty"], "20.00")
        for invalid in (0, -1, 6, "3", True, 2.0, None):
            with self.subTest(invalid=invalid), self.assertRaises(Blocked):
                self.calculate(follow_multiplier=invalid)
        self.fields["position_percent_each_as_written"] = "1.01"
        with self.assertRaisesRegex(Blocked, "原文仓位"):
            self.calculate(follow_multiplier=3)

    def test_exchange_limits_apply_to_final_quantities_and_both_legs(self):
        self.wallet = (D("10000"), D("599"))
        with self.assertRaisesRegex(Blocked, "可用余额不足"):
            self.calculate(follow_multiplier=3)
        self.wallet = (D("10000"), D("3800"))
        with self.assertRaisesRegex(Blocked, "维持保证金"):
            self.calculate(follow_multiplier=3)
        self.wallet = self.venue.wallet()
        self.risks[0]["limit"] = "100000"
        self.risks.append(dict(self.risks[0], limit="200000", max_leverage="100"))
        with self.assertRaisesRegex(Blocked, "风险档位杠杆"):
            self.calculate(follow_multiplier=3)
        self.info["lot_size_filter"]["max_trading_qty"] = "31.22"
        with self.assertRaisesRegex(Blocked, "数量超出合约限制"):
            self.calculate(follow_multiplier=3)
        self.assertEqual(self.calculate()["body"]["qty"], "10.00")
