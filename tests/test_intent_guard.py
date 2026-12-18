"""Offline checks of deliberately correct and incorrect model proposals."""
import unittest

from safex_reader import ai_tools, swing_ai
from safex_reader.easicoin import Blocked


DETAIL = "ETH2000市价多，SL1960，TP1 2100、TP2 2200，损本金1.2%"
PLAN = dict(kind="plan", symbol="ETHUSDT", direction="LONG", entry="2000", method="MARKET",
            stop="1960", targets=["2100", "2200"], risk="1.2")


def verify(text, **params):
    fields = dict.fromkeys(swing_ai.FIELDS)
    fields.update(execution="now", near=False, targets=[], evidence=text[:120], symbol="ETHUSDT")
    fields.update(params)
    return swing_ai.validate(fields, text)


class IntentGuard(unittest.TestCase):
    def test_model_must_confirm_unconditional_execution(self):
        for execution in ("wait","reported","negated","unknown",None):
            with self.subTest(execution=execution),self.assertRaises(Blocked):
                verify(DETAIL,execution=execution,**PLAN)
        with self.assertRaises(Blocked):
            verify(DETAIL,qualifier="等待确认",**PLAN)

    def test_standard_short_plan_notes_are_not_negative_instructions(self):
        body = ("大饼\n50000附近小仓空\n损带50300\n目标49000\n"
                "损失控制在总仓位的0.4%以内（以损定仓）")
        notes = ("\n🔵单子遵循【以损定仓】去做，不是固定仓位\n"
                 "🔵 严格执行止损，不扛单、不随意扩大仓位\n"
                 "🔵上述内容仅供参考，不作为投资建议\n@所有人")
        plan = dict(kind="plan", symbol="BTCUSDT", direction="SHORT", entry="50000", near=True,
                    stop="50300", targets=["49000"], risk="0.4", evidence="50000附近小仓空")
        for suffix in (notes, notes.replace("\n", "\r\n\n"), notes.replace("仓位", "仓位。")):
            self.assertEqual(verify(body + suffix, **plan), verify(body, **plan))
        for msg in ("这条不要开仓\n" + body + notes, body + "\n仅供参考" + notes,
                    body + notes.replace("不扛单", "不扛单、不要跟"),
                    body + notes.replace("固定仓位", "固定仓位2%"),
                    body + notes.replace("不作为投资建议", "不作为投资建议，暂缓交易"),
                    body + notes + "\n如果突破再开仓"):
            with self.subTest(msg=msg), self.assertRaises(Blocked):
                verify(msg, **plan)

    def test_numeric_boundaries(self):
        for name in ("ETH", "ETHUSDT", "1000PEPE", "1INCH"):
            msg = DETAIL.replace("ETH", name)
            coin = name.removesuffix("USDT") + "USDT"
            plan = dict(PLAN, symbol=coin)
            self.assertEqual(verify(msg, **plan)["symbol"], coin)
        for variant in (DETAIL.lower(), DETAIL.replace("TP1 ", "TP1:").replace("TP2 ", "TP2："),
                        DETAIL.replace("TP1 ", "TP").replace("TP2 ", "TP")):
            self.assertEqual(verify(variant, **PLAN)["targets"], ["2100", "2200"])
        for asset in ("ETHFI", "ETHUSDC", "ETH BTC", "1000ETH"):
            with self.subTest(asset=asset), self.assertRaises(Blocked):
                verify(DETAIL.replace("ETH", asset), **PLAN)

    def test_plan_needs_all_prices_and_loss_basis(self):
        for text in (DETAIL.replace("损本金", "保证金占本金"),
                     DETAIL.replace("损本金", "仓位"),
                     DETAIL.replace("损本金", "收益率"),
                     DETAIL.replace("损本金", "最多使用本金"),
                     DETAIL.replace("SL1960", "SL1960、1980等量补仓"),
                     DETAIL.replace("TP2 2200", "TP2 2200 TP3 2300"),
                     DETAIL.replace("2200", "2200 2300"),
                     DETAIL.replace("2200", "2300、2200"),
                     DETAIL.replace("2100", "2100先走一半"),
                     DETAIL.replace("市价多", "挂多"),
                     DETAIL.replace("市价多", "市价"),
                     DETAIL.replace("市价多", "市价空"),
                     DETAIL.replace("SL1960", "支撑1960"),
                     DETAIL.replace("TP2 ", "阻力"),
                     DETAIL.replace("TP2 ", "TP3 "),
                     DETAIL.replace("TP2 ", "TP1 "),
                     DETAIL.replace("损本金", "止损"),
                     DETAIL + "，先别跟", DETAIL + "，等待确认",
                     "若突破再进场，" + DETAIL, "假如" + DETAIL, "不要开仓 " + DETAIL):
            with self.subTest(text=text), self.assertRaises(Blocked):
                verify(text, **PLAN)
        msg = DETAIL.replace("SL1960", "1980附近补头仓1倍，SL1960")
        self.assertEqual(verify(msg, **dict(PLAN, add="1980"))["add"], "1980")
        for bad in ("半仓", "两倍", "2倍", "三成"):
            with self.subTest(bad=bad), self.assertRaises(Blocked):
                verify(msg.replace("1倍", bad), **dict(PLAN, add="1980"))

    def test_prices_cannot_trade_roles(self):
        for msg in ("ETH 1980市价多，2000等量补仓，止损1960，目标2100-2200，损本金1.2%",
                    "ETH 2000市价多，止损1980，1960等量补仓，目标2100-2200，损本金1.2%",
                    "ETH 2000挂多，1980市价等量补仓，止损1960，目标2100-2200，损本金1.2%"):
            with self.subTest(text=msg), self.assertRaises(Blocked):
                verify(msg, **dict(PLAN, add="1980"))
        with self.assertRaises(Blocked):
            verify(DETAIL, **dict(PLAN, evidence="ETH"))

    def test_one_target_must_be_complete(self):
        only = dict(PLAN, targets=["2100"])
        text = DETAIL.replace("、TP2 2200", "")
        self.assertEqual(verify(text, **only)["targets"], ["2100"])
        for msg in (DETAIL, text.replace("2100", "2100、2200"),
                    DETAIL.replace("2200", "2200."), text.replace("2100", "2100、2200.3.5"),
                    text.replace("2100", "2100先走三成"), text.replace("2100", "2100先止盈50%")):
            with self.subTest(msg=msg), self.assertRaises(Blocked):
                verify(msg, **only)

    def test_followups_require_the_requested_action(self):
        cases = {"close_position": "ETH 全走掉", "cancel_entry": "ETH 撤单",
                 "cancel_add": "ETH 取消补仓", "add_now": "ETH 市价补仓",
                 "breakeven_stop": "ETH 上保护", "move_stop": "ETH 止损上移至1960"}
        self.assertEqual(set(cases), set(swing_ai.swing.ACTIONS))
        for kind, text in cases.items():
            for proposed in cases:
                args = dict(kind=proposed, stop="1960" if proposed=="move_stop" else None)
                if kind == proposed:
                    self.assertEqual(verify(text, **args)["kind"], kind)
                else:
                    with self.subTest(text=text, proposed=proposed), self.assertRaises(Blocked):
                        verify(text, **args)
        self.assertEqual(verify("2000的ETH多单全走掉", direction="LONG", kind="close_position",
                                source_entry="2000")["source_entry"], "2000")
        with self.assertRaises(Blocked):
            verify("ETH全平", kind="close_position", evidence="ETH")

    def test_partial_conditional_or_unrelated_messages_cannot_exit(self):
        for msg in ("ETH 减仓50%", "ETH 平仓一半", "ETH 平仓50％", "ETH 平仓三成",
                    "ETH 减仓", "ETH 平一部分", "ETH 今天不错", "ETH 走势如何",
                    "ETH 多单别平", "ETH 别平仓", "ETH 等到了再平仓", "ETH 已平仓",
                    "ETH 上保护然后平仓", "ETH 平仓吗", "ETH 不平仓", "ETH 暂缓全平"):
            with self.subTest(msg=msg), self.assertRaises(Blocked):
                verify(msg, kind="close_position")

    def test_a_courtesy_does_not_relax_other_fields(self):
        text = "ETH2000市价多 止盈2100 止损1960 仓位1% 杠杆200x 策略1"
        args = dict(symbol="ETHUSDT", direction="LONG", reference_entry="2000", stop_loss="1960",
                    add_entry=None, take_profit="2100", percent="1", leverage=200, strategy="1")
        for end in ("，严格带止损", " 辛苦大家", " 注意风险！严格带好止损 @所有人"):
            self.assertEqual(ai_tools.validate(text + end, "open_market", args)["arguments"], args)
        for end in ("，严格带止损，等通知", "，注意风险，止盈2150", " 辛苦大家 不要开", "，辛苦大家 50%"):
            with self.subTest(end=end), self.assertRaises(Blocked):
                ai_tools.validate(text + end, "open_market", args)
        for key in args:
            wrong = dict(symbol="BTCUSDT", direction="SHORT", reference_entry="2010", stop_loss="1930",
                         add_entry="1980", take_profit="2200", percent="2", leverage=100, strategy="2")
            with self.subTest(key=key), self.assertRaises(Blocked):
                ai_tools.validate(text + " 辛苦大家", "open_market", dict(args, **{key:wrong[key]}))
