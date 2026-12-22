"""Exercise A's per-contract routing with the offline two-group exchange."""
import json
from decimal import Decimal
from unittest import TestCase

import test_swing as fake
from safex_reader import ai_tools
from safex_reader.easicoin import Blocked, policy
from safex_reader.server import CONFIRM
from safex_reader.source import PEER


BTC = "BTCUSDT 50000挂单空 止盈48000 止损51000 每笔仓位1% 杠杆200倍"
ETH = "ETH 2000市价多 止盈2100 止损1960 仓位1% 杠杆200x"


class AContracts(TestCase):
    def setUp(self):
        self.m = fake.Multi()
        self.addCleanup(self.m.doCleanups)
        self.m.setUp()
        self.e = self.m.e
        self.e.balance = dict(total="1000")
        self.args = dict(symbols="ETHUSDT,BTCUSDT", leverage=200, sizing="signal",
                         mode="ai_auto", peer=PEER, account="11", follow_multiplier=3,
                         trust_group=True, confirm=CONFIRM)
        self.e.signal_rules = policy(self.args, allow_signal_size=True)

    def arm(self, **changes):
        self.m.app.action("/arm", dict(self.args, **changes))
        self.e.armed["since"] -= 15

    def test_both_symbols_use_their_own_quantity_step_and_protection(self):
        self.m.arm()
        b = self.e.swing_arm
        self.arm()
        self.m.x.price = "49000"
        self.m.feed(1, BTC, PEER)
        self.assertEqual(len(self.m.x.orders), 1, self.e.ai.status()["logs"])
        btc = self.m.x.orders[0]
        self.assertEqual((btc["symbol"], btc["side"], btc["order_type"], btc["price"]),
                         ("BTCUSDT", "Sell", "Limit", "50000"))
        self.assertEqual((Decimal(btc["qty"]), btc["stop_loss"], btc["take_profit"]),
                         (Decimal("0.120"), "51000", "48000"))
        self.m.x.price = "2000"
        self.m.feed(2, ETH, PEER)
        self.assertEqual(len(self.m.x.orders), 2, self.e.ai.status()["logs"])
        eth = self.m.x.orders[1]
        self.assertEqual((eth["symbol"], eth["side"], Decimal(eth["qty"])),
                         ("ETHUSDT", "Buy", Decimal("3.00")))
        self.assertIs(self.e.swing_arm, b)
        saved, = self.e.db.execute("SELECT authorization FROM live_state WHERE id=1").fetchone()
        self.assertEqual(json.loads(saved)["follow_multiplier"], 3)
        self.assertEqual(self.e.resume_rules(saved)["symbols"], ["BTCUSDT", "ETHUSDT"])

    def test_model_must_match_one_explicit_symbol(self):
        args = dict(symbol="BTCUSDT", direction="SHORT", reference_entry="50000",
                    add_entry=None, stop_loss="51000", take_profit="48000",
                    percent="1", leverage=200, strategy=None)
        for symbol in ("BTC", "btc/usdt", "BTCUSDT", "BTC_USDT", "BTC-USDT"):
            with self.subTest(symbol=symbol):
                result = ai_tools.validate(BTC.replace("BTCUSDT", symbol), "open_limit", args)
                self.assertEqual(result["fields"]["contract_candidate"], "BTCUSDT")
        with self.assertRaises(Blocked):
            ai_tools.validate(BTC, "open_limit", dict(args, symbol="ETHUSDT"))
        for symbol in ("", "ETH BTC", "BTC ETH"):
            self.assertFalse(ai_tools.parse_signal(BTC.replace("BTCUSDT", symbol))["extraction_complete"])

    def test_both_server_and_live_allowlists_apply(self):
        with self.assertRaises(Blocked):
            self.arm(symbols="ETHUSDT,BTCUSDT,SOLUSDT")
        self.arm(symbols="ETHUSDT")
        self.m.x.price = "49000"
        self.m.feed(1, BTC, PEER)
        self.assertFalse(self.m.x.orders)
        self.m.x.price = "2000"
        self.m.feed(2, ETH, PEER)
        self.assertEqual([o["symbol"] for o in self.m.x.orders], ["ETHUSDT"])
