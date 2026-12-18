"""End-to-end B entries using synthetic account snapshots and a simulated venue."""
import json
import unittest
from decimal import Decimal as D
from unittest.mock import Mock, patch

import test_runtime_isolation as runtime
import test_swing as f
from safex_reader.easicoin import Blocked, RemoteError
from safex_reader.source import SWING


BTC_PLAN = "大饼\n50690附近多\n损带50050\n目标 52000-53500\n损失控制在总仓位的 0.6%以内（以损定仓）"
BTC_ARGS = dict(f.BITCOIN, entry="50690", stop="50050", risk="0.6",
                evidence="50690附近多", targets=["52000", "53500"])
ADD = f.BPLAN.replace("损带", "1980附近补头仓一倍\n损带")


def long_setting():
    return dict(symbol="ETHUSDT", position_idx=1, size="0", side="Buy",
                margin_mode="Cross", is_separate_mode=True, leverage="75")


class ConservativeEntry(unittest.TestCase):
    def setUp(self):
        self.m = f.Multi()
        self.addCleanup(self.m.doCleanups)
        self.m.setUp()
        self.e, self.x = self.m.e, self.m.x

    def arm(self, leverage="", **rules):
        self.e.configure_swing(dict(f.CFG, leverage=leverage, **rules))
        self.e.arm_swing(conservative_margin=True)
        self.e.swing_arm["since"] -= 15

    def submit(self, text=f.BPLAN, mid=1):
        self.m.feed(mid, text)
        self.assertEqual(len(self.e.runs_for(SWING)), 1, self.e.ai.status()["logs"])
        return self.e.runs_for(SWING)[0]

    def check_quarantined(self, rid):
        retries = {}
        for _ in range(8):
            self.e.supervise(self.e.runs[rid], retries)
            if self.e.runs[rid].get("review"):
                break
        self.assertTrue(self.e.runs[rid].get("review"), self.e.runs[rid]["detail"])
        self.assertFalse(self.e.runs[rid]["can_add"])
        self.assertFalse(self.e.group_issue(SWING))
        self.assertFalse(self.e.account_problem)

    def test_btc_near_market_uses_minimum_for_margin_then_actual_for_protection(self):
        self.arm(near_market=True)
        self.x.price = "50690"
        with patch.dict(f.FIXTURES, {BTC_PLAN: BTC_ARGS}):
            run = self.submit(BTC_PLAN, 903)
        body, = self.x.orders
        self.assertEqual((body["symbol"], body["order_type"], body["side"]), ("BTCUSDT", "Market", "Buy"))
        self.assertFalse({"leverage", "margin_leverage", "margin_mode", "pz_link_id"} & body.keys())
        self.assertEqual((body["stop_loss"], body["take_profit"]), ("50050", "53500"))
        # 1000 * .006 / 640, rounded down to pairs of 0.001 BTC.
        self.assertEqual(D(body["qty"]), D(".008"))
        self.assertEqual(D(run["stop_loss_estimate"]), D("5.12"))
        self.assertEqual(D(run["margin"]), D("405.52"))
        self.assertIsNone(run["leverage"])
        self.assertEqual(run["margin_leverage"], 1)
        pz = run["pz_link_id"]
        self.x.pos[pz]["leverage"] = "75"
        self.m.advance(n=6)
        self.assertEqual(self.e.run["leverage"], 75)
        self.assertEqual(D(self.e.run["split_qty"]), D(".004"))
        self.e.holding(self.e.run)
        self.x.price = "52001"
        self.x.half(pz, "52000")
        self.m.advance(n=5)
        self.assertTrue(self.e.run["half_done"])
        self.assertEqual(D(self.e.run["filled"]), D(".004"))
        self.assertEqual(D(self.e.run["body"]["stop_loss"]), D("50690"))
        self.e.holding(self.e.run)
        self.assertEqual(len(self.x.orders), 1)
        self.x.set_cross.assert_not_called()

    def test_minimum_is_contract_specific_and_does_not_multiply_risk_quantity(self):
        self.arm()
        spec = self.x.instrument("ETHUSDT")
        spec["leverage_filter"]["min_leverage"] = "5"
        self.x.instrument = Mock(return_value=spec)
        self.x.wallet = Mock(return_value=(D(1000), D(150)))
        run = self.submit()
        self.assertIsNone(run["leverage"])
        self.assertEqual(run["margin_leverage"], 5)
        self.assertEqual(D(run["body"]["qty"]), D(".30"))
        self.assertEqual(D(run["margin"]), D(120))
        self.x.pos["P1"]["leverage"] = "50"
        self.m.advance(n=5)
        self.assertEqual(self.e.run["leverage"], 50)
        self.e.holding(self.e.run)

    def test_short_does_not_borrow_long_setting(self):
        self.arm(near_market=True)
        self.x.price = "50000"
        self.x.pos["long_setting"] = dict(symbol="BTCUSDT", position_idx=1, size="0", side="Buy",
                                           margin_mode="Cross", is_separate_mode=True, leverage="20")
        run = self.submit(f.SINGLE_SHORT)
        self.assertIsNone(run["leverage"])
        self.assertEqual((run["body"]["side"], run["body"]["position_idx"]), ("Sell", 2))
        self.x.pos["P1"]["leverage"] = "25"
        self.m.advance(n=3)
        self.assertEqual(self.e.run["leverage"], 25)
        self.e.holding(self.e.run)

    def test_add_binds_real_split_and_uses_its_leverage_even_after_restart(self):
        self.arm()
        self.x.seed("sibling", "ETHUSDT", "0.50", "2300", "1900")
        self.x.pos["sibling"]["leverage"] = "20"
        sibling = dict(self.x.pos["sibling"])
        run = self.submit(ADD)
        self.assertIsNone(run["leverage"])
        self.x.pos["P1"]["leverage"] = "50"
        self.m.advance(n=7)
        self.assertEqual(self.e.run["leverage"], 50)
        plan = self.e.run["add_plan"]
        self.assertEqual(plan["estimate"]["leverage"], 50)
        self.assertEqual((plan["body"]["pz_link_id"], plan["body"]["stop_order_type"]), ("P1", "Stop"))
        self.assertEqual(D(plan["body"]["qty"]), D(".20"))
        self.assertEqual(self.x.pos["sibling"], sibling)
        e = runtime.RuntimeIsolation.restart(self)
        e.resume_swing()
        self.assertTrue(e.swing_arm["conservative_margin"])
        e.reconcile_one()
        self.assertFalse(e.run.get("review"), e.run["detail"])
        self.assertEqual(e.run["leverage"], 50)
        self.x.price = "1980"
        self.x.fill_plan(plan["body"]["order_link_id"])
        self.x.pos["P1"]["leverage"] = "50"
        for _ in range(6):
            e.tick()
        self.assertEqual(e.run["leverage"], 50)
        self.assertEqual(D(e.run["filled"]), D(".40"))
        e.holding(e.run)
        self.assertEqual(self.x.pos["sibling"], sibling)
        self.assertEqual(len(self.x.orders), 2)

    def test_add_budget_counts_toward_required_available_cash_before_entry(self):
        self.arm()
        # First leg needs 400 USDT alone, first plus planned add needs at least 796.
        self.x.wallet = Mock(return_value=(D(1000), D(600)))
        self.m.feed(1, ADD)
        self.assertFalse(self.x.orders)
        self.assertIn("可用", str(self.e.ai.status()["logs"]))

    def test_lower_available_balance_between_quotes_blocks_first_leg(self):
        self.arm()
        self.x.wallet = Mock(side_effect=[(D(1000), D(1000)), (D(1000), D(400))])
        self.m.feed(1, f.BPLAN)
        self.assertEqual(self.x.wallet.call_count, 2)
        self.assertFalse(self.x.orders)
        self.assertIn("按合约最低 1 倍估算需 600", str(self.e.ai.status()["logs"]))

    def test_missing_positions_response_is_not_an_empty_position_list(self):
        self.arm()
        self.x.positions = Mock(side_effect=RemoteError("unavailable"))
        self.m.feed(1, f.BPLAN)
        self.assertFalse(self.x.orders)
        self.assertIn("unavailable", str(self.e.ai.status()["logs"]))

    def test_final_quote_may_replace_estimate_with_verified_setting(self):
        self.arm()
        with patch.object(self.x, "positions", side_effect=[[], [long_setting()]]):
            run = self.submit()
        self.assertIsNone(run["ai_plan"]["leverage"])
        self.assertEqual(run["leverage"], 75)
        self.assertEqual(D(run["margin"]), D(8))
        self.assertEqual(run["body"]["qty"], run["ai_plan"]["body"]["qty"])
        self.x.pos["P1"]["leverage"] = "75"
        self.m.advance(n=5)
        self.e.holding(self.e.run)

    def test_verified_setting_cannot_disappear_between_quotes(self):
        self.arm()
        with patch.object(self.x, "positions", side_effect=[[long_setting()], []]) as positions:
            self.m.feed(1, f.BPLAN)
        self.assertEqual(positions.call_count, 2)
        self.assertFalse(self.x.orders)
        self.assertIn("复查时杠杆", str(self.e.ai.status()["logs"]))

    def test_known_setting_conflict_never_falls_back(self):
        self.arm(leverage="ETHUSDT=50")
        self.x.pos["setting"] = long_setting()
        self.m.feed(1, f.BPLAN)
        self.assertFalse(self.x.orders)
        self.assertIn("预设不一致", str(self.e.ai.status()["logs"]))

    def test_known_setting_bypasses_conservative_estimate_and_remains_binding(self):
        self.arm()
        self.x.pos["setting"] = long_setting()
        self.x.wallet = Mock(return_value=(D(1000), D(100)))
        run = self.submit()
        self.assertEqual(run["leverage"], 75)
        self.assertEqual(D(run["margin"]), D(8))
        self.check_quarantined(run["id"])  # Simulated fill actually used 200.
        self.assertFalse(self.x.mutations)

    def test_waits_for_full_protection_before_binding_actual_leverage(self):
        self.arm()
        self.submit(ADD)
        stop = self.x.stops.pop()
        self.x.pos["P1"]["leverage"] = "75"
        self.e.tick()
        self.assertIsNone(self.e.run["leverage"])
        self.assertFalse(self.x.mutations)
        self.assertEqual(len(self.x.orders), 1)
        self.x.stops.append(stop)
        self.m.advance(n=6)
        self.assertEqual(self.e.run["leverage"], 75)
        self.assertEqual(self.e.run["add_plan"]["status"], "Untriggered")

    def test_missing_fill_leverage_cannot_resize_targets_or_affect_group_a(self):
        a = self.m.primary()
        self.arm()
        run = self.submit(ADD, 2)
        self.x.pos[run["pz_link_id"]].pop("leverage")
        stops = [dict(row) for row in self.x.stops]
        self.check_quarantined(run["id"])
        self.assertEqual(self.x.stops, stops)
        self.assertFalse(self.x.mutations)
        self.assertEqual(len(self.x.orders), 2)
        self.assertEqual(self.e.runs[a["id"]], a)
        self.e.holding(a)
        self.assertTrue(self.e.armed and self.e.swing_arm)

    def test_actual_leverage_must_respect_risk_tier(self):
        self.arm()
        tier, = self.x.risk("ETHUSDT")
        # The idea alone fits in the first tier. Including the other split
        # puts the aggregate over 1000 USDT, with a lower leverage cap.
        self.x.seed("sibling", "ETHUSDT", "0.50", "2300", "1900")
        self.x.risk = Mock(return_value=[dict(tier, limit="1000"), dict(tier, max_leverage="50")])
        run = self.submit(ADD)
        self.x.pos["P1"]["leverage"] = "100"
        self.check_quarantined(run["id"])
        self.assertEqual(len(self.x.orders), 1)
        self.assertFalse(self.x.mutations)

    def test_actual_position_risk_id_can_impose_a_stricter_cap(self):
        self.arm()
        tier, = self.x.risk("ETHUSDT")
        self.x.risk = Mock(return_value=[dict(tier, id=1), dict(tier, id=2, limit="800000", max_leverage="50")])
        run = self.submit(ADD)
        self.x.pos["P1"].update(leverage="100", risk_id=2)
        self.check_quarantined(run["id"])
        self.assertEqual(len(self.x.orders), 1)
        self.assertFalse(self.x.mutations)

    def test_leverage_remains_bound_after_first_observation(self):
        self.arm()
        run = self.submit()
        self.x.pos["P1"]["leverage"] = "75"
        self.m.advance(n=5)
        self.assertEqual(self.e.run["leverage"], 75)
        before = list(self.x.mutations)
        self.x.pos["P1"]["leverage"] = "25"
        self.check_quarantined(run["id"])
        self.assertEqual(self.x.mutations, before)
        self.assertEqual(self.e.run["leverage"], 75)

    def test_older_authorization_never_expands_on_restart(self):
        self.m.arm(leverage="")
        grant = json.loads(self.e.db.execute("SELECT authorization FROM group_state WHERE peer=?", (SWING,)).fetchone()[0])
        grant.pop("conservative_margin", None)
        with self.e.db:
            self.e.db.execute("UPDATE group_state SET authorization=? WHERE peer=?", (json.dumps(grant), SWING))
        e = runtime.RuntimeIsolation.restart(self)
        e.resume_swing()
        self.assertTrue(e.swing_arm)
        self.assertFalse(e.swing_arm.get("conservative_margin"))
        self.assertFalse(self.x.orders)

    def test_limit_uses_pending_order_price_and_validates_real_fill(self):
        self.arm()
        run = self.submit(f.BPLAN.replace("2000市价", "1990附近挂"))
        body = run["body"]
        self.assertEqual((body["order_type"], body["price"]), ("Limit", "1990"))
        self.assertIsNone(run["leverage"])
        self.assertEqual(D(run["margin"]), D(1990) * D(body["qty"]))
        self.x.pos["P1"].update(entry_price="1990", leverage="100")
        self.m.advance(n=6)
        self.assertEqual(self.e.run["leverage"], 100)
        self.e.holding(self.e.run)

    def test_panel_readiness_only_advertises_estimation_for_an_active_grant(self):
        self.arm()
        def probe():
            result = self.m.app.action("/readiness", dict(symbol="BTCUSDT"))
            return result["groups"][1]["sides"]
        for row in probe():
            self.assertIsNone(row["leverage"])
            self.assertEqual(row["margin_leverage"], 1)
        self.e.disarm(SWING)
        self.e.arm_swing()
        for row in probe():
            self.assertIn("杠杆", row["blocked"])
            self.assertNotIn("margin_leverage", row)
        self.assertFalse(self.x.orders)

    def test_conservative_authorization_requires_an_actual_boolean(self):
        self.e.configure_swing(dict(f.CFG, leverage=""))
        for value in ("true", "false", 1, None):
            with self.subTest(value=value), self.assertRaises(Blocked):
                self.e.arm_swing(conservative_margin=value)
            self.assertFalse(self.e.swing_arm)

    def test_sibling_arriving_after_limit_submission_changes_combined_cap(self):
        self.arm()
        tier, = self.x.risk("ETHUSDT")
        self.x.risk = Mock(return_value=[dict(tier, limit="1000"), dict(tier, max_leverage="50")])
        run = self.submit(f.BPLAN.replace("2000市价", "1990附近挂"))
        self.assertEqual(D(run["entry_leverage_cap"]), 200)
        self.x.pos["P1"].update(entry_price="1990", leverage="100")
        self.x.seed("sibling", "ETHUSDT", "0.50", "2300", "1900")
        self.check_quarantined(run["id"])
        self.assertIn("风险档位", self.e.run["detail"])
        self.assertFalse(self.x.mutations)
        self.assertFalse(self.x.cancels)

    def test_unknown_liquidation_price_cannot_authorize_split_or_add(self):
        self.arm()
        run = self.submit(ADD)
        self.x.pos["P1"]["liq_price"] = "0"
        self.check_quarantined(run["id"])
        self.assertIn("强平价", self.e.run["detail"])
        self.assertEqual(len(self.x.orders), 1)
        self.assertFalse(self.x.mutations)
        self.assertEqual(len(self.x.stops), 2)

    def test_api_activation_requires_explicit_opt_in_and_preserves_config(self):
        self.e.configure_swing(dict(f.CFG, leverage=""))
        args=dict(consent=True, trust_group=True, rules=self.e.swing_rules, message_scope="publisher_text_v3",
                  peer=SWING, account="11", confirm="确认实盘跟单", add_mode="Limit")
        with self.assertRaises(Blocked):
            self.m.app.action("/swing-arm", dict(args, conservative_margin="false"))
        self.assertFalse(self.e.swing_arm)
        self.m.app.action("/swing-arm", dict(args, conservative_margin=True))
        self.assertTrue(self.m.app.status()["swing"]["conservative_margin"])
        self.assertNotIn("conservative_margin", self.e.swing_rules)
        self.e.disarm(SWING)
        self.m.app.action("/swing-arm", args)
        self.assertFalse(self.m.app.status()["swing"]["conservative_margin"])
        self.assertFalse(self.x.orders)
