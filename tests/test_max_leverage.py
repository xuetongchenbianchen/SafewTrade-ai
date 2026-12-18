"""Offline B signals. Maximum eligible leverage estimates margin, never quantity."""
import unittest
from decimal import Decimal as D
from unittest.mock import Mock, patch

import test_conservative_entry as previous
import test_runtime_isolation as runtime
import test_swing as f
from safex_reader.easicoin import Blocked


class MaximumEntry(unittest.TestCase):
    def setUp(self):
        self.t = previous.ConservativeEntry()
        self.addCleanup(self.t.doCleanups)
        self.t.setUp()
        self.m, self.e, self.x = self.t.m, self.t.e, self.t.x

    def arm(self, available=100, leverage=""):
        self.x.wallet = Mock(return_value=(D(1000), D(available)))
        self.e.configure_swing(dict(f.CFG, leverage=leverage, near_market=True))
        self.e.arm_swing(estimate_at_max=True)
        self.e.swing_arm["since"] -= 15

    def tiers(self, *levels):
        tier, = self.x.risk("ETHUSDT")
        self.x.risk = Mock(return_value=[dict(tier, limit=str(limit), max_leverage=str(cap))
                                         for limit, cap in levels])

    def test_near_market_uses_wallet_risk_and_manages_lower_actual_leverage(self):
        self.arm(available=25)
        self.x.price = "50690"
        with patch.dict(f.FIXTURES, {previous.BTC_PLAN: previous.BTC_ARGS}):
            run = self.t.submit(previous.BTC_PLAN, 903)
        order, = self.x.orders
        self.assertEqual((order["symbol"], order["order_type"], order["side"]), ("BTCUSDT", "Market", "Buy"))
        self.assertEqual((order["stop_loss"], order["take_profit"]), ("50050", "53500"))
        self.assertFalse({"leverage", "margin_leverage", "margin_mode", "pz_link_id"} & order.keys())
        # The same 1000 * 0.6% / 640 risk calculation as the minimum-margin test.
        self.assertEqual(D(order["qty"]), D(".008"))
        self.assertEqual(D(run["stop_loss_estimate"]), D("5.12"))
        self.assertIsNone(run["leverage"])
        self.assertEqual(run["margin_leverage"], 200)
        self.assertEqual(D(run["margin"]), D("2.0276"))
        pz = run["pz_link_id"]
        self.x.pos[pz]["leverage"] = "75"
        self.m.advance(n=6)
        self.assertEqual(self.e.run["leverage"], 75)
        self.assertEqual(D(self.e.run["split_qty"]), D(".004"))
        self.x.price = "52001"
        self.x.half(pz, "52000")
        self.m.advance(n=5)
        self.assertTrue(self.e.run["half_done"])
        self.assertEqual(D(self.e.run["filled"]), D(".004"))
        self.assertEqual(D(self.e.run["body"]["stop_loss"]), D("50690"))
        self.e.holding(self.e.run)
        self.assertEqual(len(self.x.orders), 1)
        self.x.set_cross.assert_not_called()

    def test_other_contract_uses_its_own_ceiling(self):
        self.arm()
        spec = self.x.instrument("SOLUSDT")
        spec["leverage_filter"]["max_leverage"] = "100"
        self.x.instrument = Mock(return_value=spec)
        run = self.t.submit(f.BPLAN.replace("ETH", "SOL"))
        self.assertEqual(run["margin_leverage"], 100)
        self.assertEqual(D(run["margin"]), D(6))
        self.assertEqual(D(run["body"]["qty"]), D(".30"))
        self.x.pos["P1"]["leverage"] = "50"
        self.m.advance(n=5)
        self.assertEqual(self.e.run["leverage"], 50)
        self.e.holding(self.e.run)

    def test_maximum_obeys_increment_and_tier_even_when_caps_are_off_step(self):
        self.arm()
        spec = self.x.instrument("ETHUSDT")
        spec["leverage_filter"].update(min_leverage="5", max_leverage="100", leverage_step="2.5")
        self.x.instrument = Mock(return_value=spec)
        self.tiers((1000, "79.5"))
        run = self.t.submit()
        self.assertEqual(run["margin_leverage"], 75)
        self.assertEqual(D(run["margin"]), D(8))
        self.assertIsNone(run["leverage"])

    def test_planned_add_affects_tier_then_uses_the_verified_split(self):
        self.arm()
        # 400 USDT initial exposure, another 396 USDT planned.
        self.tiers((500, 200), (1000, 50))
        run = self.t.submit(previous.ADD)
        self.assertEqual(run["margin_leverage"], 50)
        self.assertEqual(D(run["margin"]), D(8))
        self.assertEqual(D(run["margin_required"]), D("15.92"))
        self.assertEqual(D(run["body"]["qty"]), D(".20"))
        self.x.pos["P1"]["leverage"] = "25"
        self.m.advance(n=7)
        p = self.e.run["add_plan"]
        self.assertEqual(p["estimate"]["leverage"], 25)
        self.assertEqual((p["body"]["pz_link_id"], p["body"]["price"]), ("P1", "1980"))
        self.assertEqual(D(p["body"]["qty"]), D(".20"))
        self.assertEqual(len(self.x.orders), 2)

    def test_short_estimate_does_not_use_higher_add_price_for_initial_margin(self):
        self.arm()
        text = previous.ADD.replace("市价多", "市价空").replace("1980", "2020").replace(
            "1960", "2040").replace("2050-2100-2200", "1900-1800")
        args = dict(f.BASE, direction="SHORT", stop="2040", add="2020", targets=["1900", "1800"])
        with patch.dict(f.FIXTURES, {text: args}):
            run = self.t.submit(text)
        self.assertEqual(run["body"]["side"], "Sell")
        self.assertEqual(D(run["body"]["qty"]), D(".20"))
        self.assertEqual(D(run["margin"]), D(2))  # .20 * 2000 / 200
        self.assertEqual(D(run["margin_required"]), D("4.02"))  # Both legs at their own prices.

    def test_only_remaining_pending_exposure_counts_alongside_sibling(self):
        self.arm()
        self.x.seed("other", "ETHUSDT", "0.15", "2300", "1900")
        sibling = dict(self.x.pos["other"])
        self.x.stops.append(dict(symbol="ETHUSDT", order_type="Limit", price="2000", reduce_only=False,
                                 order_id="pending", side="Buy", position_idx=1, order_status="PartiallyFilled",
                                 qty="0.50", cum_exec_qty="0.40", leaves_qty="0.10"))
        # 300 sibling + 200 remaining pending + 600 proposed = 1100 inclusive.
        self.tiers((1000, 200), (1100, 50), (5000, 10))
        run = self.t.submit()
        self.assertIsNone(run["leverage"])
        self.assertEqual(run["margin_leverage"], 50)
        self.assertEqual(D(run["margin"]), D(12))
        self.assertEqual(D(run["margin_required"]), D(12))
        self.x.pos["P1"]["leverage"] = "25"
        self.m.advance(n=5)
        self.e.holding(self.e.run)
        self.assertEqual(self.x.pos["other"], sibling)

    def test_higher_actual_leverage_blocks_only_add_crossing_the_tier(self):
        self.arm()
        self.tiers((500, 200), (1000, 50))
        run = self.t.submit(previous.ADD)
        self.assertEqual(run["margin_leverage"], 50)
        self.x.pos["P1"]["leverage"] = "100"
        self.m.advance(n=7)
        self.assertEqual(self.e.run["leverage"], 100)
        self.assertFalse(self.e.run["can_add"])
        self.assertEqual(self.e.run["state"], "持仓中")
        self.assertEqual(D(self.e.run["split_qty"]), D(".10"))
        self.assertEqual(len(self.x.orders), 1)
        self.e.holding(self.e.run)

    def test_known_setting_discovered_before_post_rechecks_real_margin(self):
        self.arm(available=40)
        setting = dict(previous.long_setting(), leverage="10")
        with patch.object(self.x, "positions", side_effect=[[], [setting]]) as reads:
            self.m.feed(1, f.BPLAN)
        self.assertEqual(reads.call_count, 2)
        self.assertFalse(self.x.orders)
        self.assertIn("可用", str(self.e.ai.status()["logs"]))

    def test_add_reserve_required_even_when_initial_margin_fits(self):
        self.arm(available=30)
        self.tiers((1000, 20))
        # Initial margin 20 fits, combined margin 39.80 does not.
        self.m.feed(1, previous.ADD)
        self.assertFalse(self.x.orders)
        self.assertIn("可用", str(self.e.ai.status()["logs"]))

    def test_stop_loss_and_maintenance_still_required_when_margin_fits(self):
        self.arm(available=10)
        self.m.feed(1, f.BPLAN)  # Margin 3, stop loss alone 12.
        self.assertFalse(self.x.orders)
        self.assertIn("可用", str(self.e.ai.status()["logs"]))

    def test_final_exposure_change_reprices_margin_without_enlarging_quantity(self):
        self.arm()
        self.tiers((1000, 200), (2000, 50))
        original = self.x.positions

        def positions(symbol):
            if self.x.positions.call_count == 2:
                self.x.seed("sibling", symbol, ".3", "2200", "1900")
            return original(symbol)

        self.x.positions = Mock(side_effect=positions)
        run = self.t.submit()
        self.assertEqual((run["ai_plan"]["margin_leverage"], run["margin_leverage"]), (200, 50))
        self.assertEqual(D(run["margin"]), D(12))
        self.assertEqual(D(run["body"]["qty"]), D(".30"))
        self.assertIn("sibling", run["existing"])

    def test_final_tier_recalculation_rechecks_available_cash(self):
        self.arm(available=40)
        tier, = self.x.risk("ETHUSDT")
        self.x.risk = Mock(side_effect=[[tier], [dict(tier, max_leverage="10")]])
        self.m.feed(1, f.BPLAN)
        self.assertEqual(self.x.risk.call_count, 2)
        self.assertFalse(self.x.orders)
        self.assertIn("可用", str(self.e.ai.status()["logs"]))

    def test_market_requote_recomputes_quantity_and_notional(self):
        self.arm()
        ticker = self.x.ticker

        def requote(symbol):
            if self.x.ticker.call_count == 2:
                self.x.price = "2001"
            return ticker(symbol)

        self.x.ticker = Mock(side_effect=requote)
        run = self.t.submit()
        self.assertEqual(D(run["ai_plan"]["body"]["qty"]), D(".30"))
        self.assertEqual(D(run["body"]["qty"]), D(".28"))
        self.assertEqual(D(run["margin"]), D(".28") * 2001 / 200)
        self.assertLessEqual(D(run["stop_loss_estimate"]), D(run["ai_plan"]["stop_loss_estimate"]))

    def test_known_lower_setting_is_binding_even_with_a_maximum_estimate(self):
        self.arm()
        self.x.pos["setting"] = previous.long_setting()
        run = self.t.submit()
        self.assertEqual((run["margin_leverage"], run["leverage"]), (200, 75))
        self.assertEqual(D(run["margin"]), D(3))
        # The simulated venue actually filled at 200, contrary to the known 75.
        self.t.check_quarantined(run["id"])
        self.assertFalse(self.x.mutations)

    def test_actual_preset_margin_can_be_unaffordable(self):
        self.arm(available=40, leverage="ETHUSDT=10")
        self.m.feed(1, f.BPLAN)  # 600 / 10 needs 60 even though 600 / 200 fits.
        self.assertFalse(self.x.orders)
        self.assertIn("可用", str(self.e.ai.status()["logs"]))

    def test_mismatch_between_setting_and_preset_still_blocks(self):
        self.arm(leverage="ETHUSDT=50")
        self.x.pos["setting"] = previous.long_setting()
        self.m.feed(1, f.BPLAN)
        self.assertFalse(self.x.orders)
        self.assertIn("预设不一致", str(self.e.ai.status()["logs"]))

    def test_unknown_actual_leverage_never_inherits_estimated_maximum(self):
        self.arm()
        run = self.t.submit(previous.ADD)
        self.x.pos["P1"].pop("leverage")
        self.t.check_quarantined(run["id"])
        self.assertIsNone(self.e.run["leverage"])
        self.assertFalse(self.x.mutations)
        self.assertEqual(len(self.x.orders), 1)

    def test_maximum_grant_and_verified_split_survive_restart(self):
        self.arm()
        run = self.t.submit()
        self.x.pos["P1"]["leverage"] = "50"
        self.m.advance(n=5)
        before = list(self.x.mutations)
        e = runtime.RuntimeIsolation.restart(self.t)
        e.resume_swing()
        self.assertTrue(e.swing_arm.get("estimate_at_max"))
        e.reconcile_one()
        self.assertFalse(e.run.get("review"), e.run["detail"])
        self.assertEqual((e.run["id"], e.run["leverage"]), (run["id"], 50))
        self.assertEqual(self.x.mutations, before)
        self.assertEqual(len(self.x.orders), 1)

    def test_minimum_grant_cannot_be_upgraded_to_maximum_by_restart(self):
        self.e.configure_swing(dict(f.CFG, leverage=""))
        self.e.arm_swing(conservative_margin=True)
        e = runtime.RuntimeIsolation.restart(self.t)
        e.resume_swing()
        self.assertTrue(e.swing_arm.get("conservative_margin"))
        self.assertFalse(e.swing_arm.get("estimate_at_max"))

    def test_ambiguous_or_non_boolean_authorization_is_rejected(self):
        self.e.configure_swing(dict(f.CFG, leverage=""))
        for grant in (dict(estimate_at_max=True, conservative_margin=True),
                      dict(estimate_at_max="false"), dict(estimate_at_max=1)):
            with self.subTest(grant=grant), self.assertRaises(Blocked):
                self.e.arm_swing(**grant)
            self.assertIsNone(self.e.swing_arm)
