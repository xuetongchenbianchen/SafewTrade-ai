"""Offline B-group plan extraction with fixed inputs, a fake model and a fake venue."""
import json
import unittest
from decimal import Decimal as D

import test_swing as b
from safex_reader import ai_tools, swing_ai, swing_policy
from safex_reader.easicoin import Blocked


MARKER = "上述内容仅供参考，不做为投资建议"
BODY = "二饼\n方向多，开仓参考2000\n防守线1960\n止盈2050-2100\n允许亏损0.8%"
TEXT = BODY + "\n🔵不扛单、不随意扩大仓位\n🔵" + MARKER + "\n我开了300\n@所有人"
PARAMS = dict(b.BASE,method=None,asset_name="二饼",evidence="方向多，开仓参考2000",
              targets=["2050","2100"],risk="0.8")
LOSS_LINE = "损失控制在总仓位的 0.5%以内（以损定仓）"
BTC_TEXT = ("大饼\n49730附近多\n损带49280\n目标50400-52300\n\n" + LOSS_LINE +
            "\n\n🔵单子遵循【以损定仓】去做，不是固定仓位\n🔵 严格执行止损，不扛单、不随意扩大仓位"
            "\n🔵上述内容仅供参考，不作为投资建议\n我开了300\n@所有人")
BTC_PARAMS = dict(b.BITCOIN,asset_name="大饼",entry="49730",stop="49280",evidence="49730附近多",
                  targets=["50400","52300"],risk="0.5")


def extraction(text,**params):
    args=b.arguments(text,**params)
    for field in ("kind","execution","qualifier","source_entry"):
        del args[field]
    return args


class DisclaimerPlan(unittest.TestCase):
    def swing(self,**rules):
        m=b.Multi()
        self.addCleanup(m.doCleanups)
        m.setUp()
        m.arm(**rules)
        return m

    def test_marked_loss_ceiling_preserves_source_precision_and_ignores_size(self):
        m=self.swing(disclaimer_plan=True,leverage="BTCUSDT=200")
        m.x.price="49730"
        text=BTC_TEXT.replace("0.5%","0.50 ％")
        data=extraction(text,**dict(BTC_PARAMS,risk="0.50"))
        api=m.e.ai.client.responses.create
        api.side_effect=[b.answer(data)]
        m.feed(1,text)
        self.assertEqual(api.call_count,1)
        self.assertIn("损失控制在总仓位",api.call_args.kwargs["instructions"])
        self.assertEqual(m.e.run["fields"]["risk_percent"],"0.50")
        # 1000 * 0.50% / (49730 - 49280), rounded down to pairs of .001 lots.
        self.assertEqual(D(m.x.orders[0]["qty"]),D(".010"))
        self.assertEqual(D(m.e.run["stop_loss_estimate"]),D("4.5"))

    def test_only_b_rechecks_missing_risk_and_dispatches_once(self):
        m=self.swing(disclaimer_plan=True,leverage="BTCUSDT=200")
        m.e.balance=dict(total="1000")
        m.e.arm(dict(b.RULES,max_strategies="unlimited"))
        m.e.armed["since"]-=15
        m.x.price="49730"
        data=extraction(BTC_TEXT,**BTC_PARAMS)
        api=m.e.ai.client.responses.create
        api.side_effect=[b.answer(dict(data,risk=None)),b.answer(data)]
        m.feed(750,BTC_TEXT)
        row=m.e.ai.status()["logs"][0]
        self.assertEqual((row["attempts"],len(m.e.ai.times),len(m.x.orders)),(2,2,1),row)
        self.assertIn("缺少亏损比例",row["model_trace"])
        first,second=[c.kwargs for c in api.call_args_list]
        self.assertEqual(json.loads(first["input"]),{"message":BTC_TEXT})
        self.assertEqual(first,dict(second,instructions=first["instructions"]))
        self.assertIn("上次未提取 risk",second["instructions"])
        self.assertEqual(len(m.e.book.read("11")["plans"]),1)
        self.assertEqual(D(m.x.orders[0]["qty"]),D(".010"))
        # A keeps its original tool set and treats 1% as margin for each leg.
        m.x.price="2000"
        api.side_effect=b.model
        m.feed(751,b.LONG,b.PEER)
        self.assertEqual(api.call_count,3)
        self.assertEqual(api.call_args.kwargs["tools"],ai_tools.TOOLS)
        self.assertEqual(api.call_args.kwargs["instructions"],ai_tools.PROMPT)
        self.assertEqual(len(m.x.orders),2,m.e.ai.status()["logs"])
        self.assertEqual(D(m.x.orders[1]["qty"]),D("1"))

    def test_recheck_cannot_replace_other_terms_or_consume_a_third_call(self):
        data=extraction(TEXT,**PARAMS)
        missing=b.answer(dict(data,risk=None))
        for first,second,reason in (
                (missing,missing,"亏损比例"),
                (missing,b.answer(dict(data,risk="8")),"亏损百分数"),
                (missing,b.answer(dict(data,near=True)),"其他开仓参数发生变化"),
                (missing,TimeoutError(),"网络超时"),
                (TimeoutError(),missing,"亏损比例")):
            with self.subTest(reason=reason):
                m=self.swing(disclaimer_plan=True)
                api=m.e.ai.client.responses.create
                api.side_effect=[first,second,b.answer(data)]
                m.feed(1,TEXT)
                self.assertEqual(api.call_count,2)
                self.assertIn(reason,m.e.ai.status()["logs"][0]["detail"])
                self.assertFalse(m.x.orders or m.e.book.read("11")["plans"])

    def test_only_one_explicit_loss_percentage_qualifies_for_recheck(self):
        data=extraction(BTC_TEXT,**BTC_PARAMS)
        for label in ("","仓位占比0.5%","保证金比例0.5%","价格下跌0.5%",LOSS_LINE+"，另损本金1%"):
            with self.subTest(label=label):
                m=self.swing(disclaimer_plan=True,leverage="BTCUSDT=200")
                m.x.price="49730"
                api=m.e.ai.client.responses.create
                api.side_effect=[b.answer(dict(data,risk=None)),b.answer(data)]
                m.feed(1,BTC_TEXT.replace(LOSS_LINE,label))
                self.assertEqual(api.call_count,1)
                self.assertIn("亏损比例",m.e.ai.status()["logs"][0]["detail"])
                self.assertFalse(m.x.orders)
        for label in ("仓位0.5%","保证金比例0.5%","总仓位的0.5%","用0.5%保证金","价格下跌0.5%",
                      "开0.5% 的仓位","保证金占本金0.5%"):
            with self.subTest(label=label),self.assertRaisesRegex(Blocked,"亏损依据"):
                swing_ai.validate(data,BTC_TEXT.replace(LOSS_LINE,label),marked=True)

    def test_missing_other_fields_plain_plan_and_manual_preview_do_not_retry(self):
        m=self.swing(disclaimer_plan=True)
        data=extraction(TEXT,**PARAMS)
        api=m.e.ai.client.responses.create
        api.side_effect=[b.answer(dict(data,stop=None,targets=[],risk=None)),
                         b.answer(b.arguments(b.SINGLE,**dict(b.FIXTURES[b.SINGLE],risk=None))),
                         b.answer(dict(data,risk=None))]
        m.feed(1,TEXT)
        detail=m.e.ai.status()["logs"][0]["detail"]
        for field in ("止损价","止盈目标","亏损比例"):
            self.assertIn(field,detail)
        m.feed(2,b.SINGLE)
        self.assertEqual(api.call_count,2)
        with self.assertRaisesRegex(Blocked,"亏损比例"):
            m.app.action("/swing-ai-preview",dict(consent=True,text=TEXT))
        self.assertEqual(api.call_count,3)
        self.assertFalse(m.x.orders)

    def test_risk_recheck_requires_time_and_unchanged_live_authorization(self):
        m=self.swing(disclaimer_plan=True)
        m.e.swing_arm["since"]-=150
        api=m.e.ai.client.responses.create
        missing=b.answer(dict(extraction(TEXT,**PARAMS),risk=None))
        api.side_effect=[missing]
        m.feed(1,TEXT,age=110)
        self.assertEqual(api.call_count,1)
        def withdraw(**request):
            m.e.store.append(dict(account_id="11",peer_id=b.SWING,message_id="2",
                                  event_kind="message_delete",capture_origin="live"),
                             account="11",peers=[b.SWING])
            return missing
        api.side_effect=withdraw
        m.feed(2,TEXT)
        self.assertEqual(api.call_count,2)
        def stop(**request):
            m.e.disarm(b.SWING)
            return missing
        api.side_effect=stop
        m.feed(3,TEXT)
        self.assertEqual(api.call_count,3)
        self.assertFalse(m.x.orders)

    def test_exact_phrase_anywhere_and_punctuation(self):
        for marker in [MARKER,MARKER.replace("做","作"),MARKER.replace("，",", "),
                       MARKER.replace("，","\n"),"上述内容 仅供参考， 不作\u200b为投资建议"]:
            for text in [marker+"\n"+BODY, BODY+"🔵"+marker+"。请控制风险", TEXT.replace(MARKER,marker)]:
                with self.subTest(marker=marker):
                    self.assertTrue(swing_ai.has_plan_marker(text))
                    plan=swing_ai.validate(extraction(text,**PARAMS),text,marked=True)
                    self.assertTrue(plan["disclaimer_plan"])
        inline=BODY+" "+MARKER+" 我开了300U @所有人"
        parsed=swing_ai.validate(extraction(inline,**PARAMS),inline,marked=True)
        self.assertTrue(parsed["disclaimer_plan"])
        for marker in ("仅供参考","不作为投资建议","上述内容仅供参考","上述内容仅供参考，作为投资建议",
                       "上述内容仅供参考。请勿跟单。不作为投资建议",""):
            self.assertFalse(swing_ai.has_plan_marker(marker))
            with self.assertRaises(Blocked):
                swing_ai.validate(extraction(BODY,**PARAMS),BODY+marker,marked=True)

    def test_entry_only_tool_market_and_exit_orders(self):
        m=self.swing(disclaimer_plan=True)
        api=m.e.ai.client.responses.create
        api.side_effect=[b.answer(extraction(TEXT,**PARAMS))]
        m.feed(1,TEXT)
        self.assertEqual(api.call_count,1)
        request=api.call_args.kwargs
        self.assertEqual(request["tools"],swing_ai.MARKED_TOOLS)
        self.assertNotIn("kind",request["tools"][0]["parameters"]["properties"])
        self.assertEqual(request["tool_choice"],"required")
        self.assertEqual(json.loads(request["input"]),{"message":TEXT})
        self.assertEqual(len(m.x.orders),1,m.e.ai.status()["logs"])
        first=m.x.orders[0]
        self.assertEqual((first["symbol"],first["side"],first["order_type"]),("ETHUSDT","Buy","Market"))
        self.assertEqual(D(first["qty"]),D("0.2"))
        m.advance()
        self.assertEqual({r["trigger_price"] for r in m.x.stops},{"1960","2050","2100"})
        record=m.app.status()["swing"]["plans"][0]
        self.assertTrue(record["disclaimer_plan"])
        self.assertEqual(record["entry_type"],"MARKET")
        old=swing_policy.policy(b.CFG)
        self.assertNotIn("disclaimer_plan",old)
        self.assertEqual(swing_policy.policy(dict(old,disclaimer_plan=False)),old)
        with self.assertRaises(Blocked):
            swing_policy.fields(m.e.book.read("11")["plans"][0],old)

    def test_marked_limit_is_not_converted_to_market(self):
        m=self.swing(disclaimer_plan=True)
        text=MARKER+"\n"+b.SINGLE.replace("2000市价","1990附近挂")
        data=extraction(text,**dict(b.BASE,entry="1990",method="LIMIT",near=True,
                                      targets=["2100"],evidence="1990附近挂多"))
        m.e.ai.client.responses.create.side_effect=[b.answer(data)]
        m.feed(1,text)
        self.assertEqual(len(m.x.orders),1,m.e.ai.status()["logs"])
        self.assertEqual((m.x.orders[0]["order_type"],m.x.orders[0]["price"]),("Limit","1990"))
        with self.assertRaises(Blocked):
            swing_ai.validate(dict(data,method=None),text,marked=True)

    def test_wrong_source_old_event_and_ordinary_text_get_no_new_access(self):
        m=self.swing(disclaimer_plan=True)
        api=m.e.ai.client.responses.create
        m.feed(1,TEXT,sender_id="user:100")
        m.feed(2,TEXT,age=180)
        m.feed(3,TEXT,capture_origin="history")
        api.assert_not_called()
        api.side_effect=[b.answer(b.arguments(BODY,**PARAMS))]
        m.feed(4,BODY)
        self.assertEqual(api.call_args.kwargs["tools"],swing_ai.TOOLS)
        self.assertFalse(m.x.orders)
        m=self.swing()
        api=m.e.ai.client.responses.create
        api.side_effect=[b.answer(b.arguments(TEXT,**PARAMS))]
        m.feed(1,TEXT)
        self.assertEqual(api.call_args.kwargs["tools"],swing_ai.TOOLS)
        self.assertFalse(m.x.orders)

    def test_marker_cannot_authorize_fabricated_or_incomplete_parameters(self):
        base=extraction(TEXT,**PARAMS)
        for change in (dict(kind="close_position"),dict(kind="ignore"),dict(symbol="BTCUSDT"),
                       dict(stop="1959"),dict(stop=None),dict(entry=None),dict(risk="8"),
                       dict(targets=[]),dict(targets=["2100"]),dict(direction="SHORT"),
                       dict(method="LIMIT"),dict(disclaimer_plan=True),dict(risk=None)):
            with self.subTest(change=change),self.assertRaises(Blocked):
                swing_ai.validate(dict(base,**change),TEXT,marked=True)
        with self.assertRaises(Blocked):
            swing_ai.validate(base,MARKER,marked=True)

    def test_preview_same_routing_no_writes(self):
        m=self.swing(disclaimer_plan=True)
        api=m.e.ai.client.responses.create
        local=json.loads(m.app.action("/swing-preview",dict(text=TEXT)))
        self.assertTrue(local["命中开仓标记"])
        self.assertTrue(local["按当前规则直接提取开仓参数"])
        api.assert_not_called()
        api.side_effect=[b.answer(extraction(TEXT,**PARAMS))]
        result=json.loads(m.app.action("/swing-ai-preview",dict(consent=True,text=TEXT)))
        self.assertTrue(result["disclaimer_plan"])
        self.assertEqual(result["按当前规则"],"市价开仓")
        self.assertEqual(api.call_args.kwargs["tools"],swing_ai.MARKED_TOOLS)
        self.assertFalse(m.x.orders)
        self.assertFalse(m.e.book.read("11")["notes"])

    def test_marker_fixes_opening_intent_even_for_negative_comments(self):
        for note,status in (("先不要跟","negated"),("等我确认","wait"),("此单已平","reported")):
            with self.subTest(note=note):
                m=self.swing(disclaimer_plan=True)
                text=TEXT+"\n"+note
                args=extraction(text,**PARAMS)
                api=m.e.ai.client.responses.create
                api.side_effect=[b.answer(args)]
                m.feed(1,text)
                self.assertEqual(len(m.x.orders),1,m.e.ai.status()["logs"])
                props=api.call_args.kwargs["tools"][0]["parameters"]["properties"]
                self.assertFalse({"kind","execution","qualifier","source_entry"} & set(props))
                with self.assertRaises(Blocked):
                    swing_ai.validate(b.arguments(text,**PARAMS,execution=status,qualifier=note),text)

    def test_adverse_deviation_places_one_reference_limit_and_deduplicates(self):
        m=self.swing(disclaimer_plan=True)
        data=extraction(TEXT,**PARAMS)
        m.e.ai.client.responses.create.side_effect=[b.answer(data)]*3
        m.x.price="2010.01"
        m.feed(1,TEXT)
        self.assertEqual(len(m.x.orders),1,m.e.ai.status()["logs"])
        order=m.x.orders[0]
        self.assertEqual((order["order_type"],order["time_in_force"],order["price"]),
                         ("Limit","GoodTillCancel","2000"))
        self.assertEqual((order["stop_loss"],order["take_profit"],D(order["qty"])),
                         ("1960","2100",D("0.2")))
        self.assertIn("转限价",m.e.ai.status()["logs"][0]["detail"])
        self.assertTrue(m.app.status()["swing"]["plans"][0]["reference_limit"])
        m.x.price="2010"
        m.feed(2,TEXT)
        self.assertEqual(len(m.x.orders),1)

    def test_both_snapshots_check_latest_and_executable_quote(self):
        # Reverting into range cannot turn a previously selected limit into a market order.
        for first,second,expected in (
                ({},{"ask_price":"2010.01"},"Limit"),
                ({},{"last_price":"2010.01"},"Limit"),
                ({"last_price":"2010.01"},{},"Limit"),
                ({"ask_price":"2010.01"},{"ask_price":"2005"},"Limit"),
                ({"ask_price":"2010"},{"ask_price":"2010"},"Market"),
                ({"ask_price":"1980","bid_price":"1979","last_price":"1980"},{},"Market")):
            with self.subTest(first=first,second=second):
                m=self.swing(disclaimer_plan=True)
                data=extraction(TEXT,**PARAMS)
                m.e.ai.client.responses.create.side_effect=[b.answer(data)]
                base=m.x.ticker("ETHUSDT")
                m.x.ticker=b.Mock(side_effect=[dict(base,**first),dict(base,**second)])
                m.feed(1,TEXT)
                self.assertEqual(len(m.x.orders),1,m.e.ai.status()["logs"])
                order=m.x.orders[0]
                self.assertEqual(order["order_type"],expected)
                if expected=="Limit":
                    self.assertEqual(order["price"],"2000")
                else:
                    self.assertNotIn("price",order)
                self.assertLessEqual(D(m.e.run["stop_loss_estimate"]),D("8"))
                self.assertLessEqual(D(order["qty"]),D(m.e.run["ai_plan"]["body"]["qty"]))

    def test_short_bid_boundary_and_explicit_market(self):
        text="ETH 2000市价空，止损2040，目标1900，损本金0.8%\n"+MARKER
        data=extraction(text,**dict(PARAMS,asset_name=None,method="MARKET",direction="SHORT",
                                     evidence="2000市价空",stop="2040",targets=["1900"]))
        for bid,expected in (("1990","Market"),("1989.99","Limit"),("2011","Market")):
            with self.subTest(bid=bid):
                m=self.swing(disclaimer_plan=True)
                m.e.ai.client.responses.create.side_effect=[b.answer(data)]
                base=m.x.ticker("ETHUSDT")
                m.x.ticker=b.Mock(return_value=dict(base,bid_price=bid,ask_price=str(max(D(bid),D("2000")))))
                m.feed(1,text)
                self.assertEqual(len(m.x.orders),1,m.e.ai.status()["logs"])
                order=m.x.orders[0]
                self.assertEqual((order["side"],order["order_type"]),("Sell",expected))
                if expected=="Limit":
                    self.assertEqual(order["price"],"2000")

    def test_unmarked_market_still_skips_excessive_move(self):
        m=self.swing(disclaimer_plan=True)
        m.x.price="2010.01"
        m.feed(1,b.BPLAN)
        self.assertFalse(m.x.orders)
        self.assertIn("偏离超过",m.e.ai.status()["logs"][0]["detail"])

    def test_converted_order_waits_and_can_be_cancelled_by_reply(self):
        m=self.swing(disclaimer_plan=True,leverage={})
        m.e.disarm(b.SWING)
        m.e.arm_swing(estimate_at_max=True)
        m.e.swing_arm["since"]-=15
        def park(body):
            m.x.orders.append(body)
            m.x.history[body["order_link_id"]]=dict(body,order_id="L",order_status="New",
                                                   cum_exec_qty="0",reduce_only=False,pz_link_id="")
            return "L",None
        m.x.price="2020"
        m.x.create=park
        m.x.cancel=lambda _,link:m.x.history[link].update(order_status="Cancelled")
        m.e.ai.client.responses.create.side_effect=[b.answer(extraction(TEXT,**PARAMS)),
            b.answer(b.arguments("ETH撤单",kind="cancel_entry",symbol="ETHUSDT"))]
        m.feed(1,TEXT)
        m.advance(n=1)
        self.assertEqual(m.e.run["state"],"等待成交")
        self.assertTrue(m.e.run["reference_limit"])
        self.assertEqual(m.e.run["body"]["price"],"2000")
        m.feed(2,"ETH撤单",reply_to_id="1")
        m.advance(n=1)
        self.assertFalse(m.e.runs)
        self.assertEqual(len(m.x.orders),1)
        self.assertFalse(m.x.pos)

    def test_converted_limit_respects_price_tick_and_protective_bounds(self):
        for entry,price in (("2000.001","2012"),("2000","2050"),("2000","1959")):
            with self.subTest(entry=entry,price=price):
                m=self.swing(disclaimer_plan=True)
                text=TEXT.replace("2000",entry)
                data=extraction(text,**dict(PARAMS,entry=entry,evidence="方向多"))
                m.e.ai.client.responses.create.side_effect=[b.answer(data)]
                m.x.price=price
                m.feed(1,text)
                self.assertFalse(m.x.orders)
