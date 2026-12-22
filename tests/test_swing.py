"""No network: realistic two-group histories, execution lifecycle and single-ticket test."""
import json
import queue
import time
from pathlib import Path
from decimal import Decimal as D
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock,patch

from safex_reader import swing,swing_policy,swing_ai
from safex_reader.store import canonical_event
from safex_reader.source import PEER,SWING
from safex_reader.server import App
from safex_reader.easicoin import Exchange,Blocked,RemoteError
# Synthetic ticket used only with the fake exchange.
APPROVAL = dict(peer=SWING,mid="738",symbol="BTCUSDT",direction="LONG",order_type="Market",
                entry="48450",risk="1.2",cap="0.040",stop_loss="46900",first_tp="49500",final_tp="50800",
                fraction="0.5",breakeven=True,isolated_order=True,leave_existing_untouched=True)
from safex_reader.engine import Engine
from test_easi import Fake,LONG,RULES,mock_model_response

BPLAN="ETH（小波段）\n2000市价多\n损带1960\n目标2050-2100-2200\n损失控制在总仓位的1.2%以内（以损定仓）"
SINGLE=BPLAN.replace("2050-2100-2200","2100")
SINGLE_SHORT="大饼\n50000附近小仓空\n损带50300\n目标 49000\n损失控制在总仓位的 0.4%以内（以损定仓）\n@所有人"
BTC="大饼\n48450附近多\n损带46900\n目标 49500-50800\n损失控制在总仓位的 1.2%以内（以损定仓）"
AUTH="user:22"
CFG=dict(sender=AUTH, reserve_pct="0", max_total=6,max_group=5,max_symbol=3, leverage="ETHUSDT=200",
         near_limit=True,manual_add=True,symbol_actions=True)
SNAP="🟢截至目前有效策略单：\n未触发挂单：⬇️\n在持有的策略单：⬇️\nBTC 48450 多单\nBTC 47688 多单\n@所有人"


def event(mid,text,peer=SWING,age=1,**changes):
    return dict(dict(message_id=str(mid),peer_id=peer,account_id='11',sender_id=AUTH,
                     event_kind='message_upsert',sent_at=int(time.time())-age,capture_origin="live",
                     edited_at=0,change_hint="new",text=text),**changes)


class Venue(Fake):
    def __init__(self):
        super().__init__()
        self.history={}
        self.pos={}
        self.results={}
        self.mutations=[]
        self.child=0
        self.lost=False

    def instrument(self,s):
        data=super().instrument(s)
        if s=="BTCUSDT":
            data["lot_size_filter"].update(min_trading_qty=".001",qty_step=".001")
        return data

    def positions(self,s):
        return [dict(v) for v in self.pos.values() if v["symbol"]==s]

    def active(self,s):
        plans=[dict(o) for o in self.history.values() if o.get("stop_order_type")=="Stop"
               and o["symbol"]==s and o["order_status"]=="Untriggered"]
        return [dict(o) for o in self.stops if o['symbol']==s]+plans

    def cancel(self,s,link):
        row=self.history.get(link)
        if row and row.get("stop_order_type")=="Stop":
            self.cancels.append(link)
            row["order_status"]="Deactivated"
        else:
            super().cancel(s,link)

    def fill_plan(self,link):
        row=self.history[link]
        assert row["order_status"]=="Untriggered"
        pz=row["pz_link_id"]
        orig=self.pos[pz]
        n=D(row["qty"])
        avg=(D(orig["entry_price"])*D(orig["size"])+D(self.price)*n)/(n+D(orig["size"]))
        self.seed(pz,row["symbol"],row["qty"],row["take_profit"],row["stop_loss"],row["side"])
        self.pos[pz]["entry_price"]=str(avg)
        row.update(order_status="Filled",cum_exec_qty=row["qty"])

    def create(self,b):
        self.orders.append(b)
        pz=b.get("pz_link_id","P"+str(len(self.orders)))
        oid="order"+str(len(self.orders))
        r=dict(b,order_status="Filled",cum_exec_qty=b["qty"],order_id=oid,pz_link_id=pz,reduce_only=b.get("reduce_only",False))
        self.history[b["order_link_id"]]=r
        if b.get("stop_order_type")=="Stop":
            r.update(order_status="Untriggered",cum_exec_qty="0")
        elif b.get('reduce_only'):
            self.stops=[o for o in self.stops if o["pz_link_id"]!=pz]
            del self.pos[pz]
        else:
            self.seed(pz,b['symbol'],b['qty'],b['take_profit'],b['stop_loss'],b["side"])
        if self.lost:
            raise RemoteError("timeout")
        return oid,pz

    def seed(self,pz,s,qty,tp,sl,side="Buy"):
        base=self.pos.get(pz,{}).get("size","0")
        idx=1 if side=="Buy" else 2
        self.pos[pz]=dict(symbol=s,position_idx=idx,side=side,size=str(D(base)+D(qty)),is_separate_mode=True,
                          margin_mode="Cross",pz_link_id=pz,leverage="200",position_status="Normal",
                          liq_price="100" if idx==1 else "100000",entry_price=self.price)
        self.partial_tp(s,idx,pz,tp,qty)
        self.partial_tp(s,idx,pz,sl,qty,"PartialStopLoss")

    def order(self,s,link):
        return self.history.get(link)

    def partial_tp(self,s,idx,pz,price,qty,role="PartialTakeProfit"):
        self.child+=1
        oid="C"+str(self.child)
        self.stops.append(dict(order_id=oid,symbol=s,trigger_price=price,qty=qty,position_idx=idx,
                               reduce_only=True,trigger_by="LastPrice",order_status="Untriggered",pz_link_id=pz,
                               side="Sell" if idx==1 else "Buy",stop_order_type=role))
        return oid

    def resize_tp(self,s,oid,price,qty):
        self.mutations.append((s,oid,price,qty))
        next(r for r in self.stops if r["order_id"]==oid).update(trigger_price=price,qty=qty)

    move_stop=resize_tp

    def half(self,pz,price):
        for o in list(self.stops):
            if o["pz_link_id"]==pz and D(o['trigger_price'])==D(price):
                self.results[o["order_id"]]=dict(o,order_status="Filled",cum_exec_qty=o["qty"])
                self.stops.remove(o)
                self.pos[pz]["size"]=str(D(self.pos[pz]["size"])-D(o["qty"]))

    def protection_result(self,s,oid):
        return self.results[oid]


# Hand-written tool outputs, independent of production parsing.
BASE=dict(kind="plan",symbol="ETHUSDT",direction="LONG",method="MARKET",entry="2000",
          stop="1960",risk="1.2",targets=["2050","2100","2200"])
BITCOIN=dict(BASE,symbol="BTCUSDT",entry="48450",method=None,near=True,stop="46900",
             targets=["49500","50800"])
FIXTURES={
    BPLAN:BASE, BTC:BITCOIN,
    SINGLE:dict(BASE,targets=["2100"]),
    SINGLE_SHORT:dict(BITCOIN,direction="SHORT",entry="50000",stop="50300",targets=["49000"],
                      risk="0.4",evidence="50000附近小仓空"),
    SINGLE.replace("2000市价","1990附近挂"):dict(BASE,entry="1990",near=True,method="LIMIT",targets=["2100"]),
    SINGLE.replace("损带","1980附近补头仓一倍\n损带"):dict(BASE,add="1980",targets=["2100"]),
    "大饼市价做多":dict(kind="draft",symbol="BTCUSDT",direction="LONG",method="MARKET"),
    BTC.replace("48450","47688").replace("附近多","附近挂多"):dict(BITCOIN,entry="47688",method="LIMIT"),
    BPLAN.replace("ETH","SOL"):dict(BASE,symbol="SOLUSDT"),
    BPLAN.replace("2000市价","2001市价"):dict(BASE,entry="2001"),
    BPLAN.replace("2000市价","1990附近挂"):dict(BASE,entry="1990",near=True,method="LIMIT"),
    BPLAN.replace("损带","1980附近补头仓一倍\n损带"):dict(BASE,add="1980"),
    BPLAN.replace("市价多","市价空").replace("1960","2040").replace("2050-2100-2200","1900-1800"):
        dict(BASE,direction="SHORT",stop="2040",targets=["1900","1800"]),
    "47688的大饼全走掉":dict(kind="close_position",symbol="BTCUSDT",source_entry="47688"),
    "ETH 全走掉":dict(kind="close_position",symbol="ETHUSDT"),
    "ETH平仓":dict(kind="close_position",symbol="ETHUSDT"),
    "BTC平仓":dict(kind="close_position",symbol="BTCUSDT"),
    "ETH上保护":dict(kind="breakeven_stop",symbol="ETHUSDT"),
    "ETH撤单":dict(kind="cancel_entry",symbol="ETHUSDT"),
    "ETH市价补仓":dict(kind="add_now",symbol="ETHUSDT"),
    "eth可以补了，剩下的进去就行了，当前市价 @所有人":dict(kind="add_now",symbol="ETHUSDT"),
    SNAP:dict(complete=True,rows=[dict(symbol="BTCUSDT",entry=x,protected=False,direction="LONG",
                                       status="持有") for x in ("48450","47688")]),
}
for price in ("48050","48051"):
    FIXTURES[BTC.replace("48450附近多",price+"市价多")]=dict(BITCOIN,entry=price,method="MARKET",near=False)
for price in range(2201,2231):
    FIXTURES[BPLAN.replace("2200",str(price))]=dict(BASE,targets=["2050","2100",str(price)])


def arguments(text,**fields):
    data=dict.fromkeys(swing_ai.FIELDS)
    data.update(execution="now",near=False,evidence="48450附近多" if text==BTC else text[:80],targets=[])
    data.update(fields)
    return data


def answer(data,name="read_swing"):
    call=SimpleNamespace(type="function_call",name=name,arguments=json.dumps(data))
    return SimpleNamespace(status="completed",output=[call])


def model(**request):
    if request["tools"][0]["name"]!="read_swing":
        return mock_model_response(**request)
    text=json.loads(request["input"])["message"]
    if text==SNAP:
        return answer(FIXTURES[SNAP],"read_summary")
    return answer(arguments(text,**FIXTURES[text]))


class Multi(TestCase):
    def setUp(self):
        ticket = patch("safex_reader.trial.APPROVAL", APPROVAL)
        ticket.start()
        self.addCleanup(ticket.stop)
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.app=App(self.root)
        self.e=e=self.app.engine
        self.addCleanup(e.store.close)
        self.x=e.client=Venue()
        e.source.connected.set()
        e.source.account=dict(account_id="11")
        e.ai.client=Mock()
        e.ai.enabled=True
        e.ai.client.responses.create.side_effect=model
        e.worker.is_alive=Mock(return_value=True)
        e.ai.worker.start()
        self.addCleanup(e.ai.worker.join,1)
        self.addCleanup(e.stopping.set)

    def arm(self,**rules):
        e=self.e
        e.configure_swing(dict(CFG,**rules))
        e.arm_swing()
        e.swing_arm["since"]-=15

    def feed(self,*args,**kw):
        ev=event(*args,**kw)
        e=self.e
        e.store.append(ev,account="11",peers=[SWING,PEER])
        e.process_batch()
        e.ai.jobs.join()
        e.ai.pump()
        return ev

    def advance(self,rid=None,n=4):
        for _ in range(n):
            self.e.tick(self.e.runs[rid] if rid else None)

    def archived(self,mid,text,**kw):
        ev=canonical_event(self.feed(mid,text,**kw))
        data=(swing_ai.validate_summary(FIXTURES[text],text) if text==SNAP else
              swing_ai.validate(arguments(text,**FIXTURES[text]),text))
        with self.e.db:
            self.e.db.execute("INSERT INTO swing_notes VALUES(?,?,?)",
                              (ev["event_id"],"legacy",json.dumps(data)))
        self.e.book.version=None

    def test_drafts_summary_and_local_only(self):
        self.archived(737,"大饼市价做多",age=75)
        self.archived(738,BTC,age=7)
        self.archived(757,SNAP)
        d=self.app.status()
        self.assertEqual(d['swing']['plans'][0]['method'],"MARKET")
        self.assertEqual(d['swing']['plans'][0]['status'],"持有")
        self.assertEqual(d['swing']['summaries'][0]['rows'][1]['plans'],[])
        self.e.ai.client.responses.create.assert_not_called()
        self.assertFalse(self.x.orders)

    def test_original_binding(self):
        self.archived(101,BTC.replace("48450","47688").replace("附近多","附近挂多"))
        self.archived(738,BTC)
        for i,(body,coin,kw) in enumerate([("BTC 平仓","BTCUSDT",{}),
                  ("DOT 平仓","DOTUSDT",dict(reply_to_id="101")),
                  ("BTC 平仓","BTCUSDT",dict(reply_to_peer_id=PEER,reply_to_id="101"))]):
            ev=canonical_event(self.feed(739+i,body,**kw))
            self.e.book.remember(ev,dict(kind="close_position",symbol=coin))
            with self.assertRaises(Blocked):
                self.e.book.route(ev)
        ev=canonical_event(self.feed(742,"47688的大饼全走掉"))
        self.e.book.remember(ev,FIXTURES[ev["text"]])
        self.assertEqual(self.e.book.route(ev)["mid"],"101")

    def test_free_form_ai_is_primary_and_only_sees_original_text(self):
        self.arm()
        text="以太坊现在直接上多，参考2000，防守1960，先收2050、2100，最后2200，损本金1.2%。"
        api=self.e.ai.client.responses.create
        api.side_effect=None
        api.return_value=answer(arguments(text,**BASE))
        self.feed(1,text)
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()["logs"])
        self.assertEqual(self.x.orders[0]["order_type"],"Market")
        self.assertEqual(self.x.orders[0]["symbol"],"ETHUSDT")
        self.assertEqual(self.x.orders[0]["qty"],"0.30")
        self.assertEqual(api.call_count,1)
        self.assertEqual(json.loads(api.call_args.kwargs["input"]),{"message":text})
        self.assertFalse(api.call_args.kwargs["store"])
        self.advance()
        self.app.status()
        self.app.status()
        self.assertEqual(api.call_count,1)
        self.assertEqual(self.e.book.read("11")["plans"][0]["symbol"],"ETHUSDT")
        self.assertEqual(swing.Book(self.e.store).read("11")["plans"][0]["entry"],"2000")
        self.assertEqual(len(self.x.orders),1)

    def test_market_draft_never_supplies_method_when_near_market_disabled(self):
        self.arm()
        text="以太坊先按市价进个多单，我一会补参数"
        plan="以太坊2000 附近多，防守1960，目标依次是2050、2100、2200，亏损控制在本金的1.2%"
        self.e.ai.client.responses.create.side_effect=[
          answer(arguments(text,kind="draft",symbol="ETHUSDT",direction="LONG",method="MARKET")),
          answer(arguments(plan,**dict(BASE,method=None,near=True,evidence="2000 附近多")))]
        self.feed(1,text,age=7)
        self.assertFalse(self.x.orders)
        self.feed(2,plan,reply_to_id="1")
        self.assertFalse(self.x.orders)
        detail=self.e.book.read("11")["plans"][0]
        self.assertIsNone(detail["method"])
        self.assertEqual(detail["sources"],[])

    def test_ai_asset_name_without_local_alias_uses_one_message(self):
        self.arm(plain_market=True,ai_aliases=True)
        text=SINGLE.replace("ETH","姨太").replace("市价","")
        data=arguments(text,**dict(BASE,method=None,evidence="2000多",asset_name="姨太",targets=["2100"]))
        model_api=self.e.ai.client.responses.create
        model_api.side_effect=[answer(data)]
        self.feed(1,text)
        self.assertEqual(model_api.call_count,1)
        self.assertEqual(json.loads(model_api.call_args.kwargs["input"]),{"message":text})
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()["logs"])
        self.assertEqual(self.x.orders[0]["symbol"],"ETHUSDT")
        plan=self.e.book.read("11")["plans"][0]
        self.assertEqual(plan["ai_alias"],"姨太")
        with self.assertRaises(Blocked):
            swing_policy.fields(plan,swing_policy.policy(dict(CFG,plain_market=True)))

    def test_ai_asset_must_be_present_unambiguous_and_consistent(self):
        text=BPLAN.replace("ETH","姨太")
        data=arguments(text,**BASE,evidence="2000市价多",asset_name="姨太")
        for raw,name in [("姨太","柚子"),("姨太",None),("","姨太"),("","损失"),("","小波段"),
                         ("这个币","这个币"),("姨太、柚子","姨太"),("柚子和姨太","姨太"),
                         ("姨太 BTC","姨太"),("姨太 ETH","姨太"),("大饼","大饼"),
                         ("二饼 BTC","二饼"),("BTC","BTC"),("","我开了")]:
            with self.subTest(raw=raw,name=name),self.assertRaises(Blocked):
                swing_ai.validate(dict(data,asset_name=name),text.replace("姨太",raw))
        for name,coin in (("大饼","BTCUSDT"),("二饼","ETHUSDT"),("ETH","ETHUSDT")):
            parsed=swing_ai.validate(dict(data,asset_name=name,symbol=coin),text.replace("姨太",name))
            self.assertEqual(parsed["symbol"],coin)
            self.assertNotIn("ai_alias",parsed)

    def test_plain_market_uses_risk_not_publishers_size_and_splits_targets(self):
        self.arm(plain_market=True)
        text=("二饼\n2000多\n损带1960\n目标2050-2100\n损失控制在总仓位的 0.8%以内（以损定仓）\n\n"
              "🔵单子遵循【以损定仓】去做，不是固定仓位\n🔵 严格执行止损，不扛单、不随意扩大仓位\n"
              "🔵上述内容仅供参考，不作为投资建议\n我开了300\n@所有人")
        data=arguments(text,**dict(BASE,method=None,evidence="2000多",risk="0.8",targets=["2050","2100"]))
        self.e.ai.client.responses.create.side_effect=[answer(data)]
        self.feed(1,text)
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()["logs"])
        order=self.x.orders[0]
        self.assertEqual((order["symbol"],order["order_type"],order["side"]),("ETHUSDT","Market","Buy"))
        self.assertEqual(D(order["qty"]),D("0.20"))
        self.assertEqual(self.app.status()["swing"]["plans"][0]["entry_type"],"MARKET")
        self.advance()
        self.assertEqual({o["trigger_price"]:D(o["qty"]) for o in self.x.stops},
                         {"1960":D("0.20"),"2050":D("0.10"),"2100":D("0.10")})

    def test_plain_short_checks_price_and_does_not_enable_near(self):
        self.arm(plain_market=True)
        text="ETH 2000 做空，止损2040，目标1900，损本金1.2%"
        data=arguments(text,**dict(BASE,method=None,direction="SHORT",evidence="2000 做空",
                                   stop="2040",targets=["1900"]))
        self.e.ai.client.responses.create.side_effect=[
            answer(dict(data,near=True,evidence="2000附近做空")),answer(data),answer(data)]
        self.feed(1,text.replace("2000 ","2000附近"))
        self.assertFalse(self.x.orders)
        self.x.price="1989.99"
        self.feed(2,text)
        self.assertFalse(self.x.orders)
        self.x.price="1990"
        self.feed(3,text)
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()["logs"])
        self.assertEqual(self.x.orders[0]["side"],"Sell")
        self.assertEqual(self.x.orders[0]["order_type"],"Market")

    def test_plain_market_preserves_explicit_limit(self):
        self.arm(plain_market=True,near_market=True)
        self.feed(1,SINGLE.replace("2000市价","1990附近挂"))
        self.assertEqual(len(self.x.orders),1)
        self.assertEqual(self.x.orders[0]["order_type"],"Limit")
        self.assertEqual(self.x.orders[0]["price"],"1990")

    def test_plain_requires_separate_grant_and_locally_verified_price_phrase(self):
        text=BPLAN.replace("市价","")
        data=arguments(text,**dict(BASE,method=None,evidence="2000多"))
        plan=dict(swing_ai.validate(data,text),author=AUTH,issues=[],origin="ai")
        old=swing_policy.policy(dict(CFG,near_market=True))
        self.assertNotIn("plain_market",old)
        self.assertEqual(swing_policy.policy(dict(old,plain_market=False)),old)
        with self.assertRaises(Blocked):
            swing_policy.policy(dict(old,plain_market="false"))
        with self.assertRaises(Blocked):
            swing_policy.fields(plan,old)
        rules=swing_policy.policy(dict(old,plain_market=True))
        for change in (dict(origin="legacy"),dict(plain_entry=False),dict(author="user:33")):
            with self.assertRaises(Blocked):
                swing_policy.fields(dict(plan,**change),rules)
        for change in (dict(method="MARKET"),dict(near=True),dict(evidence="多"),dict(execution="wait"),
                       dict(qualifier="等确认"),dict(risk=None),dict(symbol=None),dict(targets=[]),
                       dict(stop=None),dict(entry=None),dict(plain_entry=True)):
            with self.subTest(change=change),self.assertRaises(Blocked):
                parsed=swing_ai.validate(dict(data,**change),text)
                swing_policy.fields(dict(parsed,author=AUTH,issues=[],origin="ai"),rules)
        for msg in (text.replace("ETH",""), text.split("损失控制")[0],
                    *(text.replace("2000多",prefix+"2000多") for prefix in
                      ("挂单","委托","附近","到","回踩","突破","已开","条件单","市价")),
                    *(text+"\n"+note for note in ("不要跟","等确认","仅供参考","我开了300，等确认",
                      "我开了300\n我开了200","我开了300%","我开了300\n先不要操作","还有300","我开了300再补"))):
            with self.subTest(msg=msg),self.assertRaises(Blocked):
                parsed=swing_ai.validate(data,msg)
                swing_policy.fields(dict(parsed,author=AUTH,issues=[],origin="ai"),rules)

    def test_near_market_standalone_detail_and_repeat_checks(self):
        self.arm(near_market=True)
        text=BPLAN.replace("市价","附近")
        self.e.ai.client.responses.create.side_effect=[
            answer(arguments(text,**dict(BASE,method=None,near=True,evidence="2000附近多")))]
        self.x.price="2010"
        self.feed(1,text)
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()["logs"])
        self.assertEqual(self.x.orders[0]["order_type"],"Market")
        self.assertEqual(self.e.run["sources"],[])
        detail=self.app.status()["swing"]["plans"][0]
        self.assertEqual(detail["entry_type"],"MARKET")
        self.assertIsNone(detail["method"])
        self.assertEqual(self.e.run["fields"]["reference_entry"],"2000")

    def test_near_short_and_adverse_quote_threshold(self):
        self.arm(near_market=True)
        long=BPLAN.replace("市价","附近")
        short="ETH 2000附近空，止损2040，目标1900、1800，损本金1.2%"
        buy=answer(arguments(long,**dict(BASE,method=None,near=True,evidence="2000附近多")))
        sell=answer(arguments(short,**dict(BASE,method=None,near=True,evidence="2000附近空",
                         direction="SHORT",stop="2040",targets=["1900","1800"])))
        self.e.ai.client.responses.create.side_effect=[buy,sell,sell]
        self.x.price="2010.1"
        self.feed(1,long)
        self.x.price="1989.9"
        self.feed(2,short)
        self.assertFalse(self.x.orders)
        self.x.price="1990"
        self.feed(3,short)
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()["logs"])
        self.assertEqual(self.x.orders[0]["order_type"],"Market")
        self.assertEqual(self.x.orders[0]["side"],"Sell")

    def test_limit_detail_overrides_multiple_conflicting_drafts(self):
        self.arm(near_market=True)
        draft="ETH市价多一点仓"
        plan=BPLAN.replace("2000市价","1990附近挂")
        pre=answer(arguments(draft,kind="draft",symbol="ETHUSDT",direction="LONG",method="MARKET"))
        self.e.ai.client.responses.create.side_effect=[pre,pre,answer(arguments(plan,**FIXTURES[plan]))]
        self.feed(1,draft,age=8)
        self.feed(2,draft,age=4)
        self.assertFalse(self.x.orders)
        self.feed(3,plan,reply_to_id="1")
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()["logs"])
        self.assertEqual(self.x.orders[0]["order_type"],"Limit")
        self.assertEqual(self.x.orders[0]["price"],"1990")
        self.assertEqual(self.e.run["sources"],[])

    def test_near_market_does_not_cover_missing_evidence_or_limit(self):
        self.arm(near_market=True)
        api=self.e.ai.client.responses.create
        api.side_effect=None
        for mid,(phrase,quote) in enumerate([("2000附近挂多","2000附近挂多"),
                 ("2000附近多","附近多"),("2000多","2000多"),
                 ("2000多，1980附近补多","1980附近补多")],1):
            text=BPLAN.replace("2000市价多",phrase)
            api.return_value=answer(arguments(text,**dict(BASE,method=None,near=True,evidence=quote)))
            self.feed(mid,text)
        self.assertFalse(self.x.orders)
        self.assertFalse(self.e.book.read("11")["plans"])

    def test_no_template_fallback_and_missing_method_no_order(self):
        self.arm()
        api=self.e.ai.client.responses.create
        api.side_effect=[TimeoutError(),TimeoutError(),answer(arguments(BPLAN,kind="ignore")),
                         answer(arguments(BPLAN,**dict(BASE,stop="1920"))),
                         answer(arguments(BPLAN,**dict(BASE,risk="12"))),
                         answer(arguments(BPLAN,**dict(BASE,symbol="SOLUSDT"))),
                         answer(arguments(BPLAN,**BASE,qty="12")),
                         answer(arguments(BPLAN,**BASE),"create_order"),
                         answer(arguments(BTC,**BITCOIN))]
        for i in range(1,9):
            self.feed(i,BPLAN if i<8 else BTC)
        self.assertEqual(api.call_count,9)  # eight messages plus the single timeout retry
        self.assertFalse(self.x.orders)
        self.assertFalse(self.e.runs)
        self.assertEqual(self.e.book.read("11")["plans"][0]["method"],None)

    def test_authorized_text_no_keywords_and_privacy_filters(self):
        self.feed(1,BPLAN)
        self.arm()
        api=self.e.ai.client.responses.create
        api.side_effect=None
        api.return_value=answer(arguments("大家好",kind="ignore"))
        for i,text in enumerate(["验证码 1234","https://example.org/","x"*1501,"","密码"],2):
            self.feed(i,text)
        self.feed(7,"随便看看",indirect=True)
        self.feed(8,BPLAN,sender_id="user:333")
        self.feed(9,BPLAN,age=200)
        api.assert_not_called()
        self.feed(10,"大家好")
        self.assertEqual(api.call_count,1)
        self.assertFalse(self.x.orders)
        self.assertEqual(self.e.book.read("11")["notes"]["10"]["kind"],"ignore")

    def test_edited_or_stopped_while_inference_pending(self):
        self.arm()
        for mid in (1,2):
            ev=event(mid,BPLAN)
            self.e.store.append(ev,account="11",peers=[SWING])
            self.e.process_batch()
            self.e.ai.jobs.join()
            if mid==1:
                edit=dict(ev,text="撤回",edited_at=int(time.time()),change_hint="edit")
                self.e.store.append(edit,account="11",peers=[SWING])
            else:
                self.e.disarm(SWING)
            self.e.ai.pump()
        self.assertFalse(self.x.orders)
        self.assertFalse(self.e.book.read("11")["plans"])

    def test_ai_action_cannot_bind_a_newer_revision(self):
        self.arm()
        self.feed(1,BPLAN)
        self.advance()
        self.e.store.append(event(2,"ETH平仓"),account="11",peers=[SWING])
        self.e.process_batch()
        self.e.ai.jobs.join()
        self.e.save(dict(self.e.run),"持仓中","state changed")
        self.e.ai.pump()
        self.assertIn("目标策略已变化",str(self.e.ai.status()["logs"]))
        self.assertEqual(len(self.x.orders),1)

    def test_preview_no_storage_and_no_implicit_outbound(self):
        text="SOL 现在直接上多，参考2000，防守1960，先看2050和2100，最后2200，损本金1.2%"
        self.assertTrue(json.loads(self.app.action("/swing-preview",dict(text=text)))["可发送"])
        with self.assertRaises(Blocked):
            self.app.action("/swing-ai-preview",dict(text=text))
        api=self.e.ai.client.responses.create
        api.assert_not_called()
        api.side_effect=None
        api.return_value=answer(arguments(text,**dict(BASE,symbol="SOLUSDT")))
        data=json.loads(self.app.action("/swing-ai-preview",dict(text=text,consent=True)))
        self.assertEqual(data["symbol"],"SOLUSDT")
        self.assertEqual(data["减半止盈"],"2100")
        self.assertFalse(self.x.orders)
        self.assertFalse(self.e.book.read("11")["notes"])

    def test_unsupported_symbols_digit_prefix_and_partial_price(self):
        text="1000PEPE 现在直接空 0.015，损放0.016，收米0.014和0.013，最多损本金1%"
        raw=arguments(text,kind="plan",symbol="1000PEPEUSDT",direction="SHORT",entry="0.015",
                      method="MARKET",stop="0.016",targets=["0.014","0.013"],risk="1")
        self.assertEqual(swing_ai.validate(raw,text)["symbol"],"1000PEPEUSDT")
        for change in [dict(symbol="PEPEUSDT"),dict(stop="16"),dict(direction="LONG"),dict(entry="0.01")]:
            with self.assertRaises(Blocked):
                swing_ai.validate(dict(raw,**change),text)
        for name in ("ETHFI","ETHUSDC","ETH/USD","ETH BTC"):
            msg=BPLAN.replace("ETH",name)
            with self.assertRaises(Blocked):
                swing_ai.validate(arguments(msg,**BASE),msg)

    def test_old_consent_does_not_expand_text_scope(self):
        self.e.configure_swing(CFG)
        with self.assertRaises(Blocked):
            self.app.action("/swing-arm",dict(consent=True,trust_group=True,rules=self.e.swing_rules,
                            peer=SWING,account="11",confirm="确认实盘跟单"))
        self.assertFalse(self.e.swing_arm)

    def test_single_target_short_preview_full_exit_and_flat_confirmation(self):
        self.arm(near_market=True,leverage="BTCUSDT=200")
        preview=json.loads(self.app.action("/swing-ai-preview",dict(text=SINGLE_SHORT,consent=True)))
        self.assertEqual(preview["止盈方式"],"单档全平")
        self.assertEqual(preview["最终止盈"],"49000")
        self.assertNotIn("减半止盈",preview)
        self.assertFalse(self.x.orders)
        self.assertFalse(self.e.book.read("11")["notes"])
        self.x.price="50000"
        self.feed(1,SINGLE_SHORT)
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()["logs"])
        order=self.x.orders[0]
        self.assertEqual((order["side"],order["order_type"],order["qty"]),("Sell","Market","0.013"))
        self.assertEqual((order["take_profit"],order["stop_loss"]),("49000","50300"))
        self.advance(n=2)
        self.assertEqual(self.e.run["state"],"持仓中")
        self.assertIsNone(self.e.run["first_tp"])
        self.assertFalse(self.e.run.get("split_qty"))
        self.assertEqual(D(self.e.run["first_loss"]),D("3.9"))
        self.assertEqual([(o["trigger_price"],o["qty"]) for o in self.x.stops],
                         [("49000","0.013"),("50300","0.013")])
        self.x.half("P1","49000")  # Fill all child orders at this price.
        self.assertEqual(D(self.x.pos["P1"]["size"]),0)
        with self.assertRaises(Blocked):
            self.e.tick()  # A residual stop prevents completion.
        self.x.stops.clear()
        opened=dict(pz_link_id="P1",side="Sell",position_idx=2,exec_qty="0.013")
        self.x.fills=Mock(return_value=[opened])
        self.advance(n=2)
        self.assertEqual(self.e.run["state"],"确认结束")
        self.x.fills.return_value.append(dict(opened,side="Buy"))
        self.e.tick()
        self.assertFalse(self.e.runs)
        self.assertFalse(self.x.mutations)
        self.assertEqual(len(self.x.orders),1)

    def test_single_target_minimum_lot_limit_and_unexpected_reduction(self):
        self.arm(loss_cap="0.30")
        self.feed(1,SINGLE.replace("2000市价","1990附近挂"))
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()["logs"])
        order=self.x.orders[0]
        self.assertEqual((order["order_type"],order["price"],order["qty"]),("Limit","1990","0.01"))
        self.x.pos["P1"]["entry_price"]="1990"
        self.advance(n=2)
        self.assertEqual(self.e.run["state"],"持仓中")
        self.x.stops[0]["qty"]="0.005"
        with self.assertRaisesRegex(Blocked,"覆盖"):
            self.e.tick()
        self.x.pos["P1"]["size"]="0.005"
        with self.assertRaises(Blocked):
            self.e.tick()
        self.assertFalse(self.x.mutations)

    def test_single_target_preserves_fill_risk_limit(self):
        self.arm()
        self.feed(1,SINGLE)
        self.x.pos["P1"]["entry_price"]="2001"
        for _ in range(4):
            self.e.supervise(self.e.run,{})
        self.assertTrue(self.e.run["review"])
        self.assertIn("风险预算超限",self.e.run["detail"])
        self.assertFalse(self.x.mutations)

    def test_single_target_planned_add_keeps_full_protection(self):
        self.arm(loss_cap="9")
        self.feed(1,SINGLE.replace("损带","1980附近补头仓一倍\n损带"))
        self.advance(n=2)
        self.assertEqual(self.x.orders[1]["stop_order_type"],"Stop")
        self.x.price="1980"
        self.e.tick()
        self.assertEqual(len(self.x.orders),2)
        self.feed(2,"ETH市价补仓",reply_to_id="1")
        self.assertEqual(len(self.x.orders),2,self.e.ai.status()["logs"])
        self.x.fill_plan(self.x.orders[1]["order_link_id"])
        self.advance(n=2)
        self.assertEqual(self.e.run["state"],"持仓中")
        self.assertEqual(D(self.e.run["filled"]),D("0.30"))
        self.assertEqual(self.x.orders[1]["pz_link_id"],"P1")
        self.assertEqual([(o["trigger_price"],o["qty"]) for o in self.x.stops],
                         [("2100","0.15"),("1960","0.15")]*2)
        self.assertFalse(self.x.mutations)

    def test_single_target_does_not_bypass_entry_checks(self):
        self.arm(leverage="BTCUSDT=200,ETHUSDT=200")
        self.x.price="50000"
        self.feed(1,SINGLE_SHORT)
        self.assertIn("未明确开仓方式",self.e.ai.status()["logs"][0]["detail"])
        for target in ("2100","1960"):
            self.x.price=target
            self.feed(2 if target=="2100" else 3,SINGLE)
            self.assertIn("越过",self.e.ai.status()["logs"][0]["detail"])
        self.assertFalse(self.x.orders)
        for targets in ([],["1900"],["2000"],["2100","2100"],["2050","2100","2150","2200"]):
            text=SINGLE.replace("2100","-".join(targets))
            with self.subTest(targets=targets), self.assertRaises(Blocked):
                swing_ai.validate(arguments(text,**dict(BASE,targets=targets)),text)

    def test_single_target_cannot_be_one_slice_of_a_larger_exit(self):
        for text in (BPLAN, SINGLE.replace("2100","2100、2200"), SINGLE.replace("2100","2100先走一半")):
            with self.subTest(text=text), self.assertRaisesRegex(Blocked,"单档全平"):
                swing_ai.validate(arguments(text,**FIXTURES[SINGLE]),text)
        quoted=SINGLE.replace("2100\n损失控制在总仓位的","2100，")
        self.assertEqual(swing_ai.validate(arguments(quoted,**FIXTURES[SINGLE]),quoted)["targets"],["2100"])

    def test_single_target_partial_fill_and_restart_leave_original_protection(self):
        self.arm()
        self.feed(1,SINGLE)
        row=self.x.history[self.e.run["body"]["order_link_id"]]
        row.update(order_status="Cancelled",cum_exec_qty="0.03")
        self.x.pos["P1"]["size"]="0.03"
        for child in self.x.stops:
            child["qty"]="0.03"
        before=self.x.active("ETHUSDT")
        self.advance(n=2)
        self.assertEqual(self.e.run["state"],"持仓中")
        self.assertEqual(self.e.run["filled"],"0.03")
        self.e.shutdown()
        new=App(self.root).engine
        self.addCleanup(new.store.close)
        new.client=self.x
        self.assertTrue(new.run["review"])
        self.assertIsNotNone(new.swing_pending)
        self.assertTrue(new.run["recovery_pending"])
        self.assertFalse(new.process_batch())
        new.tick()
        self.assertEqual(len(self.x.orders),1)
        self.assertEqual(self.x.active("ETHUSDT"),before)
        self.assertFalse(self.x.mutations)

    def test_multi_targets_and_breakeven(self):
        self.arm()
        self.feed(1,BPLAN)
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()['logs'])
        self.advance()
        self.assertEqual(self.e.run['state'],"持仓中")
        self.assertEqual(self.e.run['split_qty'],"0.15")
        self.assertEqual(set(o["trigger_price"] for o in self.x.stops),{"1960","2100","2200"})
        self.x.price="2050"
        self.e.tick()
        self.assertFalse(self.e.run.get("half_done"))
        self.x.price="2101"
        self.x.half("P1","2100")
        self.advance(n=2)
        self.assertEqual(self.e.run["filled"],"0.15")
        self.assertTrue(self.e.run["half_done"])
        self.assertEqual(D(self.e.run["body"]["stop_loss"]),D(2000))
        self.assertEqual(len(self.x.mutations),2)
        self.assertEqual(D(self.x.mutations[-1][-1]),D(".15"))
        self.x.half("P1","2200")
        with self.assertRaises(Blocked):
            self.e.tick() # remaining SL must disappear before confirming the close
        self.x.stops.clear()
        self.e.tick()
        self.assertFalse(self.e.runs)

    def test_coexistence_and_no_cross_close(self):
        self.arm()
        e=self.e
        e.arm(RULES)
        e.armed["since"]-=10
        self.feed(1,LONG,PEER)
        self.e.tick()
        self.feed(1,BPLAN)
        self.assertEqual(len(e.runs),2,e.ai.status()['logs'])
        a,b=e.runs.values()
        self.advance(b["id"])
        self.assertEqual(e.runs[a["id"]],a)
        self.feed(2,"ETH 全走掉")
        self.assertEqual(set(self.x.pos),{"P1"},e.ai.status()['logs'])
        self.assertEqual(e.run,a)
        self.assertEqual(self.x.orders[-1]["pz_link_id"],"P2")

    def test_add_already_placed_before_explicit_message(self):
        self.arm()
        self.feed(1,BPLAN.replace('损带','1980附近补头仓一倍\n损带'))
        self.advance()
        self.x.price="1979"
        self.x.balance=D("999.70")  # fees must not create a second budget
        self.e.tick()
        self.assertEqual(len(self.x.orders),2)
        self.assertEqual(self.x.orders[1]["stop_order_type"],"Stop")
        self.feed(2,"eth可以补了，剩下的进去就行了，当前市价 @所有人")
        self.assertEqual(len(self.x.orders),2,self.e.ai.status()["logs"])
        self.x.fill_plan(self.x.orders[1]["order_link_id"])
        self.advance()
        self.assertEqual(self.x.orders[0]['qty'],self.x.orders[1]['qty'])
        self.assertEqual(self.x.orders[1]['pz_link_id'],"P1")
        self.feed(3,"ETH市价补仓")
        self.assertEqual(len(self.x.orders),2)
        self.x.price='2101'
        self.x.half('P1','2100')
        self.advance(n=3)
        self.assertTrue(self.e.run["half_done"])

    def test_reject_wrong_source_history_or_outdated(self):
        self.arm()
        self.feed(1,BPLAN,sender_id="user:25")
        self.feed(2,BPLAN,capture_origin="history")
        self.feed(3,BPLAN,age=145)
        self.feed(4,BPLAN,reply_to_peer_id=PEER)
        self.feed(5,BPLAN,edited_at=int(time.time()))
        self.assertFalse(self.x.orders)
        self.e.ai.client.responses.create.assert_not_called()

    def test_unknown_protection_or_wrong_pz(self):
        self.arm()
        self.feed(1,BPLAN)
        self.advance()
        self.x.stops[0]["pz_link_id"]="alien"
        with self.assertRaises(Blocked):
            self.e.tick()

    def test_manual_scope_and_duplicate(self):
        e=self.e
        self.x.seed("O1","BTCUSDT","1","51000","46900")
        self.x.seed("O2","BTCUSDT","1","53000","45660")
        old=self.x.active("BTCUSDT")
        self.x.price="47880"
        self.x.balance=D(7200)
        self.archived(737,"大饼市价做多",age=6800,capture_origin="history")
        self.archived(738,BTC,age=6750,capture_origin="history")
        self.archived(757,SNAP,age=5800,capture_origin="history")
        with self.assertRaises(Blocked):
            e.trial_preview(dict(APPROVAL,cap="1"))
        e.problem="unrelated prior ETH alarm"
        self.x.lost=True
        out=queue.Queue()
        e.trial_job=(dict(order=APPROVAL,issued=time.time(),account='11'),out,e.stop_epoch)
        e.process_trial()
        self.assertEqual(len(self.x.orders),1)
        self.advance()
        self.assertEqual(e.run["split_qty"],"0.020")
        self.assertEqual(e.run['state'],"持仓中")
        self.assertEqual(self.x.active("BTCUSDT")[:4],old)
        with self.assertRaises(Blocked):
            e.trial_preview(APPROVAL)
        self.x.half("P1","49500")
        self.x.price="49501"
        self.advance(n=2)
        self.assertTrue(e.run['half_done'])
        self.assertEqual(self.x.active("BTCUSDT")[:4],old)
        self.assertFalse(e.live)

    def test_null_activity_recovers_history(self):
        x=Exchange()
        x._request=Mock(side_effect=[dict(list=None),dict(list=[{"order_link_id":"A"}])])
        self.assertEqual(x.order("ETHUSDT","A"),{"order_link_id":"A"})

    def test_ambiguous_and_non_command(self):
        for text,coin,kind in [("带成本保 @所有人 ADA","ADAUSDT","breakeven_stop"),
                               ("LINK 全走掉 @所有人","LINKUSDT","close_position")]:
            self.assertEqual(swing_ai.validate(arguments(text,kind=kind,symbol=coin),text)["symbol"],coin)
        notice="47688的大饼多仓已进，LINK 均价约 12.8"
        self.assertEqual(swing_ai.validate(arguments(notice,kind="notice"),notice)["kind"],"notice")
        for bad in ["ETH暂时不用平仓","等BTC涨了再上保护","ETH BTC平仓","ETH多单平仓吗",
                    "ETH 走一半","ETH 上保护然后平仓","不用平仓","ETH全走掉! BTC平仓",
                    BPLAN+"\n多开一份",BPLAN.replace("1960","2010")]:
            self.assertEqual(swing_ai.validate(arguments(bad,kind="review"),bad)["kind"],"review")
        for bad in ["ETH暂时不用平仓","ETH BTC平仓","ETH多单平仓吗","ETH全走掉! BTC平仓"]:
            with self.assertRaises(Blocked):
                swing_ai.validate(arguments(bad,kind="close_position",symbol="ETHUSDT"),bad)
        with self.assertRaises(Blocked):
            swing_ai.validate(arguments(BPLAN,**dict(BASE,stop="2010")),BPLAN.replace("1960","2010"))

    def test_maintenance_checks_exact_ownership_and_keeps_both_groups_off(self):
        e=self.e
        self.x.seed("O1","BTCUSDT","1","51000","46900")
        self.x.seed("O2","BTCUSDT","1","53000","45660")
        self.x.price="48051.125"
        self.x.balance=D("7200")
        self.archived(737,"大饼市价做多",age=6800,capture_origin="history")
        self.archived(738,BTC,age=6750,capture_origin="history")
        self.archived(757,SNAP,age=5800,capture_origin="history")
        out=queue.Queue()
        e.trial_job=(dict(order=APPROVAL,issued=time.time(),account='11'),out,e.stop_epoch)
        e.process_trial()
        self.advance()
        r=e.run
        args=dict(order=APPROVAL,issued=time.time(),account='11',id=r['id'],version=r['version'],
                  order_id=r['order_id'],position=r['pz_link_id'],qty=r['filled'],confirm="仅恢复已成交单的成本保护")
        def restart():
            app=App(self.root)
            new=app.engine
            self.addCleanup(new.store.close)
            new.client=self.x
            new.source.connected.set()
            new.source.account=dict(account_id='11')
            new.worker.is_alive=Mock(return_value=True)
            self.assertTrue(new.run.get('review'))
            return app
        e.shutdown()
        app=restart()
        new=app.engine
        before=self.x.active('BTCUSDT')
        with self.assertRaises(Blocked):
            app.action("/resume-protection",dict(args,position="O1"))
        self.x.stops[-1]["order_id"]="alien"
        with self.assertRaises(Blocked):
            new.resume_protection(args)
        self.x.stops=before
        app.action("/resume-protection",args)
        self.assertFalse(new.run.get('review'))
        self.assertFalse(new.live)
        self.assertEqual(self.x.active('BTCUSDT'),before)
        self.assertEqual(len(self.x.orders),1)
        with self.assertRaises(Blocked):
            new.resume_protection(args)
        args.update(version=new.run["version"])
        new.shutdown()
        stopped=restart().engine
        stopped.disarm(SWING)
        with self.assertRaises(Blocked):
            stopped.resume_protection(dict(args,version=stopped.run["version"]))

    def test_ambiguous_write_is_never_repeated(self):
        self.arm()
        self.feed(1,BPLAN)
        self.advance()
        self.x.half("P1","2100")
        self.x.price="2111"
        self.x.move_stop=Mock(side_effect=RemoteError("no receipt"))
        self.e.supervise(self.e.run,{})
        self.assertTrue(self.e.run['review'])
        self.x.move_stop.assert_called_once()

    def test_transient_read_after_half_then_confirm(self):
        self.arm()
        self.feed(1,BPLAN)
        self.advance()
        self.x.price="2111"
        self.x.pos["P1"]["entry_price"]="2000.011"
        self.x.half("P1","2100")
        self.x.protection_result=Mock(side_effect=[Blocked("sync"),next(iter(self.x.results.values()))])
        retries={}
        self.e.supervise(self.e.run,retries)
        self.assertEqual(len(self.x.mutations),1)
        self.assertEqual(retries[self.e.run["id"]],1)
        self.e.supervise(self.e.run,retries)
        self.e.supervise(self.e.run,retries)
        self.assertEqual(len(self.x.mutations),2)
        self.assertTrue(self.e.run["half_done"])
        self.assertEqual(self.e.run["body"]["stop_loss"],"2000.02")

    def test_fill_cursor_echo_is_only_positive_evidence(self):
        x=Exchange()
        rec=dict(symbol="BTCUSDT",side="Buy",position_idx=1,exec_id="E1",exec_type="Trade",
                 order_id="t",pz_link_id="P",exec_qty="0.02")
        page=dict(list=[rec],next_page_cursor="next")
        end=dict(list=[],next_page_cursor="next")
        x._request=Mock(side_effect=[page,end])
        with self.assertRaises(Blocked):
            x.fills("BTCUSDT")
        x._request=Mock(side_effect=[page,end])
        self.assertEqual(x.fills("BTCUSDT",positive_evidence=True),[rec])
        for pages in ([end,end],[page,page],[page,dict(end,list=None)]):
            x._request=Mock(side_effect=pages)
            with self.assertRaises(Blocked):
                x.fills("BTCUSDT",positive_evidence=True)
        row=dict(rec,pz_link_id="",cum_exec_qty=".04")
        x._request=Mock(side_effect=[dict(list=[row]),page,end])
        with self.assertRaises(Blocked):
            x.linked_order("BTCUSDT",row)

    def test_flat_requires_both_exact_fill_totals_after_half(self):
        self.arm()
        self.feed(1,BPLAN)
        self.advance()
        self.x.price="2101"
        self.x.half("P1","2100")
        self.advance(n=2)
        self.x.half("P1","2200")
        self.x.stops.clear()
        a=dict(pz_link_id="P1",side="Buy",position_idx=1,exec_qty=".15")
        b=dict(a,side="Sell")
        self.x.fills=Mock(return_value=[a,b])
        self.advance(n=2)
        self.assertEqual(self.e.run["state"],"确认结束")
        self.x.fills.return_value=[dict(a,exec_qty=".30"),b,b]
        self.e.tick()
        self.assertFalse(self.e.runs)

    def test_two_symbols_and_same_symbol_require_exact_reference(self):
        self.e.configure_swing(dict(CFG,leverage="ETHUSDT=200,SOLUSDT=200"))
        self.e.arm_swing()
        self.e.swing_arm["since"]-=15
        self.feed(10,BPLAN)
        self.advance()
        self.feed(11,BPLAN.replace("ETH","SOL"))
        sol=list(self.e.runs)[-1]
        self.advance(sol)
        self.feed(12,BPLAN.replace("2000市价","2001市价"))
        eth=list(self.e.runs)[-1]
        self.advance(eth)
        self.assertEqual(len(self.e.runs),3,self.e.ai.status()['logs'])
        self.x.price="2030"
        old=self.x.active("SOLUSDT")
        other=[o for o in self.x.active("ETHUSDT") if o["pz_link_id"]=="P1"]
        count=len(self.x.mutations)
        self.feed(13,"ETH上保护")
        self.feed(14,"ETH上保护",reply_to_id="11")
        self.assertEqual(len(self.x.mutations),count)
        self.feed(15,"ETH上保护",reply_to_id="12")
        self.advance(eth,n=1)
        self.assertEqual(len(self.x.mutations),count+1,self.e.ai.status()['logs'])
        self.assertEqual(self.e.runs[eth]["body"]["stop_loss"],"2000")
        self.assertEqual(self.x.active("SOLUSDT"),old)
        self.assertEqual([o for o in self.x.active("ETHUSDT") if o["pz_link_id"]=="P1"],other)

    def test_cancel_limit_only_matching_group(self):
        self.arm()
        e=self.e
        e.arm(RULES)
        e.armed["since"]-=10
        self.feed(1,LONG,PEER)
        e.tick()
        old=self.x.active("ETHUSDT")
        def park(body):
            self.x.orders.append(body)
            self.x.history[body["order_link_id"]]=dict(body,order_id="L",order_status="New",cum_exec_qty="0",
                                                       reduce_only=False,pz_link_id="")
            return "L",None
        self.x.create=park
        def cancel(sym,link):
            self.x.cancels.append(link)
            self.x.history[link]['order_status']="Cancelled"
        self.x.cancel=cancel
        self.feed(1,BPLAN.replace('2000市价','1990附近挂'))
        self.assertEqual(len(e.runs),2,e.ai.status()['logs'])
        a,b=e.runs.values()
        self.assertEqual(b["body"]["price"],"1990")
        self.advance(b["id"],1)
        self.feed(2,"ETH撤单",reply_to_id="1")
        self.assertEqual(self.x.cancels,[b["body"]["order_link_id"]],e.ai.status()['logs'])
        self.advance(b["id"],1)
        self.assertEqual(e.run,a)
        self.assertEqual(self.x.active("ETHUSDT"),old)
        self.assertEqual(len(e.runs),1)

    def test_risk_reservations_and_stop_single_group(self):
        self.e.configure_swing(dict(CFG,total_loss="20"))
        self.e.arm_swing()
        self.e.swing_arm["since"]-=15
        self.feed(1,BPLAN)
        self.advance()
        self.feed(2,BPLAN.replace("2000市价","2001市价"))
        self.assertEqual(len(self.x.orders),1)
        self.assertIn("账户累计止损预算超限",str(self.e.ai.status()['logs']))
        self.e.disarm(PEER)
        self.assertTrue(self.e.swing_arm)
        self.e.disarm(SWING)
        self.assertFalse(self.e.live)
        self.assertEqual(len(self.x.stops),3)

    def test_short_and_two_targets(self):
        self.arm()
        self.feed(1,BPLAN.replace("市价多","市价空").replace("1960","2040").replace("2050-2100-2200","1900-1800"))
        self.advance()
        self.x.price="1890"
        self.x.pos["P1"]["entry_price"]="2000.019"
        self.x.half("P1","1900")
        self.advance(n=2)
        self.assertTrue(self.e.run["half_done"])
        self.assertEqual(self.e.run["body"]["stop_loss"],"2000.01")
        self.assertEqual(self.e.run["body"]["take_profit"],"1800")

    def primary(self,cap=2):
        self.e.balance=dict(total=str(self.x.balance))
        self.e.arm(dict(RULES,max_strategies=cap))
        self.e.armed["since"]-=15
        self.feed(1,LONG,PEER)
        self.advance(n=1)
        return self.e.runs_for(PEER)[0]

    def test_primary_multiple_labels_reply_and_cancel_safely(self):
        a=self.primary()
        self.feed(2,LONG.replace("策略1","策略2").replace("2100","2150"),PEER)
        self.assertEqual(len(self.e.runs),2,self.e.ai.status()["logs"])
        b=list(self.e.runs.values())[-1]
        self.advance(b["id"],n=1)
        self.feed(3,LONG.replace("策略1","策略3").replace("2100","2170"),PEER)
        self.assertEqual(len(self.x.orders),2)
        def respond(**req):
            msg=json.loads(req["input"])
            label="2" if "策略2" in msg["message"] else None
            call=SimpleNamespace(type="function_call",name="close_position",
                                 arguments=json.dumps(dict(strategy=label)))
            return SimpleNamespace(status="completed",output=[call])
        self.e.ai.client.responses.create.side_effect=respond
        self.feed(4,"平仓",PEER)
        self.feed(5,"策略2平仓",PEER,reply_to_id="1")
        self.feed(6,"策略2平仓",PEER,sender_id="user:44")
        self.assertEqual(len(self.x.orders),2)
        self.feed(7,"策略2平仓",PEER)
        self.assertEqual(len(self.x.orders),3,self.e.ai.status()['logs'])
        self.assertEqual(self.x.orders[-1]["pz_link_id"],"P2")
        self.assertTrue(self.x.orders[-1]["reduce_only"])
        self.assertEqual(self.e.run,a)
        self.feed(8,"平仓",PEER,reply_to_id="1")
        self.assertEqual(self.x.orders[-1]["pz_link_id"],"P1")
        self.assertFalse(self.e.runs)

    def test_duplicate_label_and_explicit_single_are_blocked(self):
        self.primary()
        self.feed(2,LONG.replace("2100","2190"),PEER)
        self.assertEqual(len(self.x.orders),1)
        self.assertIn("相同策略编号",str(self.e.ai.status()["logs"]))
        self.e.armed["rules"]["max_strategies"]=1
        self.feed(3,LONG.replace("2100","2190").replace("策略1","策略2"),PEER)
        self.assertEqual(len(self.x.orders),1)
        self.assertIn("并发策略上限",str(self.e.ai.status()["logs"]))

    def test_unlimited_same_symbol_both_groups_still_check_duplicate_and_budget(self):
        self.e.balance=dict(total="1000")
        self.app.action("/arm",dict(peer=PEER,account="11",mode="ai_auto",trust_group=True,
                        confirm="确认实盘跟单",symbols="ETHUSDT",percent="2"))
        self.assertEqual(self.e.armed["rules"]["max_strategies"],"unlimited")
        self.e.armed["since"]-=15
        self.x.positions=Mock(wraps=self.x.positions)
        for i in range(1,4):
            self.feed(i,LONG.replace("策略1","策略"+str(i)).replace("2100",str(2100+i)),PEER)
            self.assertEqual(len(self.x.orders),i,self.e.ai.status()["logs"])
            if i==1:
                self.assertGreaterEqual(self.x.positions.call_count,2)
            self.advance(self.e.runs_for(PEER)[-1]["id"],1)
        self.feed(4,LONG.replace("2100","2120"),PEER)
        self.assertIn("相同策略编号",str(self.e.ai.status()["logs"]))
        cfg={k:v for k,v in CFG.items() if not k.startswith("max_")}
        self.e.configure_swing(cfg)
        for k in ("max_symbol","max_group","max_total"):
            self.assertEqual(self.e.swing_rules[k],"unlimited")
        self.assertEqual(swing_policy.policy(self.e.swing_rules),self.e.swing_rules)
        self.e.arm_swing()
        self.e.swing_arm["since"]-=15
        for i in range(1,8):
            self.feed(i,BPLAN.replace("2200",str(2200+i)))
            self.assertEqual(len(self.x.orders),3+i,self.e.ai.status()["logs"])
            self.advance(self.e.runs_for(SWING)[-1]["id"])
        self.assertEqual(len(self.x.pos),10)
        self.assertEqual(len(self.e.runs),10)
        self.feed(8,BPLAN.replace("2200","2207"))
        self.assertEqual(len(self.x.orders),10)
        self.e.swing_rules['total_loss']="20"
        self.feed(9,BPLAN.replace("2200","2210"))
        self.assertIn("账户累计止损预算超限",str(self.e.ai.status()["logs"]))
        self.assertEqual(len(self.x.orders),10)

    def test_explicit_server_ceiling_is_inherited_when_omitted(self):
        self.e.signal_rules=dict(RULES,max_strategies=3)
        self.e.balance=dict(total="1000")
        args=dict(peer=PEER,account="11",mode="ai_auto",trust_group=True,
                  confirm="确认实盘跟单",symbols="ETHUSDT",percent="2")
        with self.assertRaisesRegex(Blocked,"服务器上限"):
            self.app.action("/arm",dict(args,max_strategies="unlimited"))
        self.app.action("/arm",args)
        self.assertEqual(self.e.armed["rules"]["max_strategies"],3)

    def test_finite_caps_never_bypassed_by_unlimited_or_invalid_rule(self):
        self.e.signal_rules=dict(RULES,max_strategies=2)
        with self.assertRaisesRegex(Blocked,"服务器上限"):
            self.e.check_rules(dict(RULES,max_strategies="unlimited"))
        for bad in (0, None, True, -1, "", "any", "1.1"):
            with self.assertRaises(Blocked):
                swing_policy.policy(dict(CFG,max_total=bad))
        with self.assertRaises(Blocked):
            swing_policy.policy(dict(CFG,max_symbol=7,max_group="unlimited"))
        self.e.configure_swing(dict(CFG,max_symbol=1,max_group="unlimited",max_total="unlimited"))
        self.e.arm_swing()
        self.e.swing_arm["since"]-=15
        self.feed(1,BPLAN)
        self.advance()
        self.feed(2,BPLAN.replace("2200","2230"))
        self.assertEqual(len(self.x.orders),1)
        self.assertIn("单合约并发超限",str(self.e.ai.status()["logs"]))

    def test_review_does_not_stop_same_group_entry_add_or_reauthorization(self):
        a=self.primary()
        self.x.stops.pop()
        self.e.supervise(a,{})
        frozen=self.e.runs[a["id"]]
        self.assertTrue(frozen["review"])
        self.assertTrue(self.e.armed)
        before=dict(self.x.pos["P1"])
        with self.assertRaisesRegex(Blocked,"补仓目标"):
            self.e.prepare(a["fields"],self.e.armed["rules"],run=a)
        self.e.disarm(PEER)
        self.e.arm(dict(RULES,max_strategies=2))
        self.e.armed["since"]-=15
        self.feed(2,LONG.replace("策略1","策略2").replace("2100","2150"),PEER)
        self.assertEqual(len(self.x.orders),2,self.e.ai.status()["logs"])
        second=next(r for r in self.e.runs.values() if r["id"]!=a["id"])
        self.advance(second["id"],2)
        self.assertEqual(len(self.x.orders),3,self.e.runs[second["id"]]["detail"])
        self.assertEqual(self.x.orders[-1]["stop_order_type"],"Stop")
        self.x.price="1980"
        self.advance(second["id"],1)
        self.assertEqual(len(self.x.orders),3)
        self.assertEqual(self.x.orders[-1]["pz_link_id"],"P2")
        self.assertEqual(self.x.pos["P1"],before)
        self.assertEqual(self.e.runs[a["id"]],frozen)
        self.assertTrue(self.e.armed)

    def test_saved_grants_with_archived_alerts_restore_new_signals_only(self):
        a=self.primary()
        self.arm()
        self.feed(2,BPLAN)
        b=self.e.runs_for(SWING)[0]
        self.advance(b["id"])
        for item in (a,b):
            self.e.fail("旧告警",item["id"])
        self.e.shutdown()
        app=App(self.root)
        e=app.engine
        self.addCleanup(e.store.close)
        e.client=self.x
        e.source.connected.set()
        e.source.account=dict(account_id="11")
        e.worker.is_alive=Mock(return_value=True)
        e.ai.enabled=True
        e.ai.client=Mock()
        e.ai.worker.is_alive=Mock(return_value=True)
        self.x.positions=Mock(wraps=self.x.positions)
        self.x.active=Mock(wraps=self.x.active)
        self.assertTrue(e.pending_resume and e.swing_pending)
        e.resume_if_ready()
        e.resume_swing()
        self.assertTrue(e.armed and e.swing_arm,e.status()["group_problems"])
        self.assertTrue(all(r.get("review") for r in e.runs.values()))
        e.store.wakeup.wait=Mock(side_effect=lambda *_:e.stopping.set())
        e.loop()
        self.x.positions.assert_not_called()
        self.x.active.assert_not_called()
        self.assertFalse(e.process_batch())
        self.assertEqual(len(self.x.orders),2)

    def test_review_releases_label_without_retargeting_followups(self):
        old=self.primary(cap=1)
        self.e.fail("原仓告警",old["id"])
        self.feed(2,LONG.replace("2100","2150"),PEER)
        self.assertEqual(len(self.x.orders),2,self.e.ai.status()["logs"])
        self.assertNotIn("pz_link_id",self.x.orders[-1])
        new=self.e.runs_for(PEER)[-1]
        self.advance(new["id"],1)
        self.assertEqual(set(self.x.pos),{"P1","P2"})
        self.e.ai.client.responses.create.side_effect=lambda **kw:answer({"strategy":"1"},"close_position")
        self.feed(3,"策略1平仓",PEER,reply_to_id="1")
        self.feed(4,"策略1平仓",PEER)
        self.assertEqual(len(self.x.orders),2)
        self.feed(5,"策略1平仓",PEER,reply_to_id="2")
        self.assertEqual(len(self.x.orders),3,self.e.ai.status()["logs"])
        self.assertEqual(self.x.orders[-1]["pz_link_id"],"P2")
        self.assertEqual(set(self.x.pos),{"P1"})

    def test_review_no_longer_polled_or_consuming_budget_previous(self):
        self.e.balance=dict(total="1000")
        self.e.arm(dict(RULES,max_strategies="unlimited"))
        self.e.armed["since"]-=15
        old=dict(id="previous",event=event(901,"",PEER),body=dict(symbol="ETHUSDT",position_idx=2,
                 side="Sell",order_link_id="old"),fields=dict(strategy_label="4"),pz_link_id="oldposition",
                 review=True,leg=1,can_add=False,filled="0",prior_state="查单中",margin="999999")
        self.e.save(old,"人工核对","订单列表格式异常")
        frozen=self.e.runs[old["id"]]
        self.x.positions=Mock(wraps=self.x.positions)
        self.x.active=Mock(wraps=self.x.active)
        self.e.tick(frozen)
        self.e.supervise(frozen,{})
        self.x.positions.assert_not_called()
        self.x.active.assert_not_called()
        self.x.price="1600"
        signal="ETH 1600市价多 止盈1615 止损1594 建议市价仓位1% 杠杆200倍 策略1"
        self.feed(902,signal,PEER)
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()["logs"])
        self.assertEqual(self.x.orders[0]["order_type"],"Market")
        self.assertNotIn("pz_link_id",self.x.orders[0])
        self.advance(self.e.runs_for(PEER)[-1]["id"],1)
        self.assertEqual(self.e.runs_for(PEER)[-1]["state"],"持仓中")
        self.assertIs(self.e.runs[old["id"]],frozen)
        self.assertEqual(len(self.x.orders),1)

    def test_review_both_groups_missing_positions_and_stale_intent_do_not_gate_b(self):
        self.arm(max_group=1,max_symbol=1,max_total=1,total_loss="13")
        self.feed(1,BPLAN)
        self.advance()
        old=self.e.run
        self.e.fail("旧仓保护调整失败",old["id"])
        stopped=self.e.runs[old["id"]]
        stopped.update(intent={"stage":"resize"},exit_body={"order_link_id":"exit"},margin="bad",ai_plan={})
        self.x.pos.clear()
        self.x.stops.clear()
        self.feed(2,BPLAN.replace("2000市价","2001市价"))
        self.assertEqual(len(self.x.orders),2,self.e.ai.status()["logs"])
        new=self.e.runs_for(SWING)[-1]
        self.advance(new["id"])
        self.assertEqual(self.e.runs[new["id"]]["state"],"持仓中")
        self.feed(3,"ETH平仓",reply_to_id="1")
        self.assertEqual(len(self.x.orders),2)
        self.assertTrue(self.e.runs[old["id"]]["review"])

    def test_b_review_does_not_stop_new_b_same_contract(self):
        self.arm()
        self.feed(1,BPLAN)
        self.advance()
        b=self.e.run
        self.e.fail("单仓异常",b["id"])
        self.assertTrue(self.e.swing_arm)
        self.e.disarm(SWING)
        self.arm()
        self.feed(2,BPLAN.replace("2000市价","2001市价"))
        self.assertEqual(len(self.x.orders),2,self.e.ai.status()["logs"])
        self.assertTrue(self.e.runs[b["id"]]["review"])
        self.assertNotIn("pz_link_id",self.x.orders[-1])
        self.feed(3,"ETH平仓",reply_to_id="1")
        self.assertEqual(len(self.x.orders),2)

    def test_foreign_missing_link_does_not_break_new_position_management(self):
        old=self.primary()
        self.e.fail("原仓异常",old["id"])
        self.x.stops[0]["pz_link_id"]=""
        self.x.linked_order=Mock(side_effect=AssertionError("must not poll other owner"))
        self.arm()
        self.feed(2,BPLAN)
        new=self.e.runs_for(SWING)[0]
        self.advance(new["id"])
        self.x.linked_order.assert_not_called()
        self.assertEqual(self.e.runs[new["id"]]["state"],"持仓中")
        self.assertEqual({m[1] for m in self.x.mutations},{"C3"})

    def test_live_aggregate_tier_blocks_without_touching_foreign_positions(self):
        self.arm()
        self.x.seed("O1","ETHUSDT","1","2300","1950")
        prior=self.x.active("ETHUSDT")
        self.x.risk=Mock(return_value=[dict(symbol="ETHUSDT",limit="2500",max_leverage="200",maintain_margin=".0025")])
        self.feed(1,BPLAN)
        self.assertFalse(self.x.orders)
        self.assertIn("合约总敞口",str(self.e.ai.status()["logs"]))
        self.assertEqual(self.x.active("ETHUSDT"),prior)

    def test_current_pending_order_exposure_uses_only_live_remaining_quantity(self):
        self.arm()
        self.x.risk=Mock(return_value=[dict(symbol="ETHUSDT",limit="2500",max_leverage="200",maintain_margin=".0025")])
        self.x.stops.append(dict(symbol="ETHUSDT",order_id="other",order_status="New",
                           side="Buy",order_type="Limit",reduce_only=False,position_idx=1,qty="2",
                           cum_exec_qty="0",price="1900"))
        self.feed(1,BPLAN)
        self.assertFalse(self.x.orders)
        self.assertIn("合约总敞口",str(self.e.ai.status()["logs"]))
        self.x.stops[0]["cum_exec_qty"]="1.2"
        self.feed(2,BPLAN)
        self.assertEqual(len(self.x.orders),1)
        self.advance()
        self.assertEqual(self.e.run["state"],"持仓中")
        self.assertEqual(self.x.stops[0]["order_id"],"other")

    def test_a_alert_and_same_symbol_b_order_and_exit(self):
        a=self.primary()
        self.x.stops.pop()  # A no longer has its original stop
        prior=self.x.active("ETHUSDT")
        self.e.supervise(a,{})
        self.assertTrue(self.e.armed)
        self.assertTrue(self.e.runs[a["id"]]["review"])
        self.assertFalse(self.e.status()["group_problems"][PEER])
        self.assertFalse(self.e.status()["problem"])
        self.arm()
        self.feed(1,BPLAN)
        self.assertEqual(len(self.e.runs),2,self.e.ai.status()["logs"])
        b=self.e.runs_for(SWING)[0]
        self.advance(b["id"])
        self.assertEqual(self.x.active("ETHUSDT")[:1],prior)
        self.feed(2,"ETH平仓")
        self.assertEqual(self.x.orders[-1].get("pz_link_id"),"P2")
        self.assertEqual(self.x.active("ETHUSDT"),prior)
        self.assertTrue(self.e.swing_arm)
        self.assertTrue(self.e.runs[a["id"]]["review"])
        with self.assertRaises(Blocked):
            self.e.resolve(a["id"])
        self.x.pos.clear()
        self.x.stops.clear()
        self.e.resolve(a["id"])
        self.assertTrue(self.e.swing_arm)
        self.assertFalse(self.e.problem)

    def test_live_a_fault_preserves_b_and_aggregate_limit(self):
        self.e.configure_swing(dict(CFG,total_loss="50"))  # 40 live + 12 proposed, no planned add
        a=self.primary()
        self.e.arm_swing()
        arm=self.e.swing_arm
        arm['since']-=15
        self.e.fail("A group only",a["id"])
        self.assertIs(arm,self.e.swing_arm)
        self.assertFalse(self.e.group_issue(SWING))
        self.feed(1,BPLAN)
        self.assertEqual(len(self.x.orders),1,self.e.ai.status()['logs'])
        self.assertIn("账户累计止损预算超限",str(self.e.ai.status()["logs"]))

    def test_b_fault_does_not_block_a_or_cancel_its_authorization(self):
        self.arm()
        self.feed(1,BPLAN)
        self.advance()
        b=self.e.run
        self.e.fail("B alert",b["id"])
        self.assertTrue(self.e.swing_arm)
        self.assertFalse(self.e.group_issue(SWING))
        self.assertFalse(self.e.group_issue(PEER))
        self.app.action("/account",{})
        self.e.arm(RULES)
        self.e.armed["since"]-=15
        self.feed(1,LONG,PEER)
        self.assertEqual(len(self.x.orders),2,self.e.ai.status()["logs"])
        self.advance(self.e.runs_for(PEER)[0]["id"],1)
        self.assertTrue(self.e.armed)
        self.assertTrue(self.e.runs[b["id"]]["review"])
        self.e.fail("account failure")
        self.assertFalse(self.e.live)
        self.assertTrue(self.e.status()["problem"])

    def test_legacy_scoped_alert_migration_persists(self):
        msg="自动交易已暂停，请立即核对交易所仓位、挂单和保护 · 订单列表格式异常"
        run=dict(id="legacy",event=event(901,"",PEER),body=dict(symbol="ETHUSDT",position_idx=2),
                 pz_link_id="p",review=True,can_add=False)
        self.e.save(run,"人工核对",msg)
        with self.e.db:
            self.e.db.execute("DROP TABLE group_faults")
            self.e.db.execute("INSERT OR REPLACE INTO live_state VALUES(1,NULL,?)",(msg,))
        for _ in range(2):
            app=App(self.root)
            self.addCleanup(app.store.close)
            self.assertFalse(app.engine.account_problem)
            self.assertFalse(app.engine.group_issue(PEER))
            self.assertTrue(app.engine.run["review"])
            self.assertEqual(app.engine.run["detail"],msg)
            self.assertEqual(app.engine.problem,msg)
            self.assertFalse(app.engine.group_issue(SWING))
            self.assertEqual(app.engine.run["version"],1)
            self.assertFalse(app.engine.live)
        with self.e.db:
            self.e.db.execute("UPDATE live_state SET problem='账号身份不明'")
        app=App(self.root)
        self.addCleanup(app.store.close)
        self.assertEqual(app.engine.account_problem,"账号身份不明")
        with self.assertRaises(Blocked):
            app.engine.check_new_risk(SWING)

    def seed_manual(self):
        self.x.price="48050"
        self.x.balance=D("20000")
        self.x.seed("O1","BTCUSDT","1","51000","46900")
        self.x.seed("O2","BTCUSDT","1","53000","45660")
        self.archived(737,"大饼市价做多",age=6800,capture_origin="history")
        self.archived(738,BTC,age=6750,capture_origin="history")
        self.archived(757,SNAP,age=5800,capture_origin="history")
        out=queue.Queue()
        self.e.trial_job=(dict(order=APPROVAL,issued=time.time(),account="11"),out,self.e.stop_epoch)
        self.e.process_trial()
        result=out.get_nowait()
        self.assertIsInstance(result,dict,result)
        self.advance(result["id"])
        return self.e.runs[result["id"]]

    def test_a_alert_manual_trade_and_new_b_same_symbol_coexist(self):
        a=self.primary()
        self.e.fail("旧仓告警",a["id"])
        self.assertTrue(self.e.armed)
        self.e.disarm(PEER)
        manual=self.seed_manual()
        old=self.x.active("BTCUSDT")
        self.app.action("/swing-config",dict(CFG,leverage="ETHUSDT=200,BTCUSDT=200"))
        self.app.action("/swing-arm",dict(message_scope="publisher_text_v3",add_mode="Limit",consent=True,trust_group=True,rules=self.e.swing_rules,
                         peer=SWING,account="11",confirm="确认实盘跟单"))
        self.e.swing_arm["since"]-=15
        self.feed(760,"BTC平仓",reply_to_id="738")
        self.assertEqual(self.e.runs[manual["id"]],manual)
        self.assertEqual(self.x.active("BTCUSDT"),old)
        self.feed(761,BTC.replace("48450附近多","48050市价多"))
        self.assertEqual(len(self.e.runs),3,self.e.ai.status()["logs"])
        b=next(r for r in self.e.runs_for(SWING) if not r.get("manual"))
        self.assertEqual(set(b["existing"]),{"O1","O2",manual["pz_link_id"]})
        self.advance(b["id"])
        self.e.tick(self.e.runs[manual["id"]])
        self.feed(762,"BTC平仓",reply_to_id="761")
        self.assertEqual(self.x.orders[-1].get("pz_link_id"),b["pz_link_id"])
        self.assertTrue(self.x.orders[-1]["reduce_only"])
        self.assertEqual(self.x.active("BTCUSDT"),old)
        self.assertEqual(self.e.runs[manual["id"]],manual)
        self.assertTrue(self.e.runs[a["id"]]["review"])
        self.x.price="49501"
        self.x.half(manual["pz_link_id"],"49500")
        self.advance(manual["id"],n=2)
        self.assertTrue(self.e.runs[manual["id"]]["half_done"])

    def test_external_positions_and_old_stops_are_never_adopted(self):
        self.seed_manual()
        self.arm(leverage="ETHUSDT=200,BTCUSDT=200")
        self.x.stops[0]["qty"]="0.99"
        self.x.seed("unknown","BTCUSDT","1","53000","45660")
        prior=self.x.active("BTCUSDT")
        self.feed(760,BTC.replace("48450附近多","48050市价多"))
        self.assertEqual(len(self.x.orders),2,self.e.ai.status()["logs"])
        new=self.e.runs_for(SWING)[-1]
        self.assertEqual(set(new["existing"]),{"P1","O1","O2","unknown"})
        self.advance(new["id"])
        self.assertEqual(self.e.runs[new["id"]]["state"],"持仓中")
        self.assertEqual(self.x.active("BTCUSDT")[:len(prior)],prior)

    def test_new_entry_must_not_accept_an_existing_pz_even_after_lost_receipt(self):
        self.arm()
        self.x.seed("old","ETHUSDT","1","2300","1900")
        self.x.lost=True
        self.feed(1,BPLAN)
        self.assertEqual(len(self.x.orders),1)
        row=self.x.history[self.x.orders[0]["order_link_id"]]
        row["pz_link_id"]="old"
        self.e.supervise(self.e.run,{})
        self.assertTrue(self.e.run["review"])
        self.assertNotEqual(self.e.run.get("pz_link_id"),"old")
        self.assertEqual(self.x.mutations,[])

    def test_scoped_authorization_failure_and_account_halt(self):
        self.arm()
        arm=self.e.swing_arm
        self.e.fail_group(PEER,"授权不一致")
        self.assertIs(arm,self.e.swing_arm)
        self.feed(1,BPLAN)
        self.advance()
        self.e.resolve(peer=PEER)
        self.assertIs(arm,self.e.swing_arm)
        self.assertFalse(self.e.problem)
        self.e.fail("全局故障")
        self.assertFalse(self.e.live)
        self.assertTrue(self.e.account_problem)
        with self.assertRaises(Blocked):
            self.e.arm_swing()

    def test_a_stop_during_b_startup_does_not_block_b(self):
        self.e.configure_swing(CFG)
        def wallet():
            self.e.disarm(PEER)
            return D(1000),D(1000)
        self.x.wallet=wallet
        self.e.arm_swing()
        self.assertTrue(self.e.swing_arm)
        self.e.disarm(SWING)
        def halt():
            self.e.disarm(SWING)
            return D(1000),D(1000)
        self.x.wallet=halt
        with self.assertRaises(Blocked):
            self.e.arm_swing()
        self.assertFalse(self.e.live)

    def test_configure_swing_while_primary_active_and_policy_roundtrip(self):
        self.e.balance=dict(total="1000")
        args=dict(peer=PEER,account="11",mode="ai_auto",trust_group=True,
                  confirm="确认实盘跟单",symbols="ETHUSDT",percent="2",max_strategies="2")
        for limit in ("",0,-1,100,"1.5",True):
            with self.assertRaises(Blocked):
                self.app.action("/arm",dict(args,max_strategies=limit))
        self.app.action("/arm",args)
        arm=self.e.armed
        self.assertEqual(arm["rules"]["max_strategies"],2)
        stored=self.e.db.execute("select authorization from live_state where id=1").fetchone()[0]
        self.assertEqual(self.e.resume_rules(stored),arm["rules"])
        self.e.armed["since"]-=15
        self.feed(1,LONG,PEER)
        self.advance(n=1)
        self.app.action("/swing-config",CFG)
        self.assertIs(self.e.armed,arm)
        self.assertFalse(self.e.swing_arm)
        self.e.arm_swing()
        self.assertIs(self.e.armed,arm)
        self.assertTrue(self.e.swing_arm)
        self.e.disarm(SWING)
        self.assertIs(self.e.armed,arm)
        self.assertEqual(len(self.x.orders),1)

    def test_old_unknown_error_does_not_migrate(self):
        with self.e.db:
            self.e.db.execute("DROP TABLE group_faults")
            self.e.db.execute("INSERT OR REPLACE INTO live_state VALUES(1,NULL,'缺少账户证据')")
        app=App(self.root)
        self.addCleanup(app.store.close)
        self.assertEqual(app.engine.account_problem,"缺少账户证据")
        for peer in (SWING,PEER):
            with self.assertRaises(Blocked):
                app.engine.check_new_risk(peer)
