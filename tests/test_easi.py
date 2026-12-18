import hashlib
import hmac
import json
import tempfile
import threading
import time
import unittest
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from safex_reader.ai_tools import entry_args, parse_signal
from safex_reader.easicoin import Blocked, Exchange, ExchangeError, RemoteError, plan, policy
from safex_reader.engine import Engine, verify_protection
from safex_reader.source import PEER, Source
from safex_reader.store import Store
from safex_reader.strategy import SAMPLE
from safex_reader.server import App

LONG = "ETH 2000 市价多 1980补仓 止盈2100 止损1960 建议仓位各1% 杠杆200x 策略1 @所有人"
SHORT = "ETH 2020挂单空 2030补仓 止盈1980 止损2050 建议仓位各 1％ 杠杆200倍 策2"
RULES = policy(dict(symbols="ETHUSDT",leverage=200,percent="2",max_strategies=1))
SYMBOL = "ETHUSDT"


def mock_model_response(**request):
    """Exchange tests use an offline Responses stub. Test the full dispatch path."""
    parsed = parse_signal(json.loads(request["input"])["message"])
    if parsed["extraction_complete"]:
        fields = parsed["fields"]
        name, args = "open_" + fields["entry_type"].lower(), entry_args(fields)
    else:
        name, args = "review", {}
    tool = SimpleNamespace(type="function_call", name=name, arguments=json.dumps(args))
    return SimpleNamespace(status="completed", output=[tool])


class Fake:
    key = 'offline-exchange-key'
    flat = Exchange.flat
    linked_order = Exchange.linked_order
    protection = Exchange.protection
    def __init__(self):
        self.price = "2000"
        self.balance = D(1000)
        self.orders, self.stops, self.cancels = [], [], []
        self.size, self.lev = D(0), 200
        self.idx = 1
        self.timeout = False
        self.margin_mode = "Cross"
        self.separate = True
        self.link = "pz-own"
        self.set_cross = Mock(return_value=True)
        self.row = None

    def instrument(self,s):
        return dict(symbol=s, leverage_filter=dict(min_leverage='1',max_leverage='200',leverage_step='1'),
                    price_filter=dict(min_price='0.01',max_price='100000',tick_size='0.01'),
                    lot_size_filter=dict(min_trading_qty="0.01",max_trading_qty="500",qty_step=".01"))

    def risk(self,s):
        return [dict(symbol=s,limit='500000',max_leverage='200',maintain_margin='.0025')]

    def wallet(self):
        return self.balance,self.balance

    def ticker(self,s):
        return dict(symbol=s,last_price=self.price,mark_price=self.price,ask_price=self.price,bid_price=self.price)

    def positions(self,s):
        return [dict(symbol=s,position_idx=i,size=str(self.size if i==self.idx else 0),
                     margin_mode=self.margin_mode,side="Buy" if i==1 else "Sell",leverage=str(self.lev),
                     is_separate_mode=self.separate,pz_link_id=self.link if i==self.idx and self.size else '',
                     liq_price="1910" if i==1 else "2110",position_status="Normal") for i in (1,2)]

    def active(self,s):
        if (self.row and self.row.get("stop_order_type")=="Stop"
                and self.row["order_status"] in ("Untriggered","New","PendingCancel","PartiallyFilled")):
            return [*self.stops,self.row]
        return self.stops

    def create(self,body):
        self.orders.append(body)
        self.row=dict(body,order_id=str(len(self.orders)),pz_link_id=self.link,reduce_only=False,cum_exec_qty="0",order_status='New')
        if body.get('stop_order_type')=='Stop':
            self.row['order_status']='Untriggered'
        if self.timeout:
            raise RemoteError("mock timeout")
        return self.row['order_id'],self.link

    def fill(self, qty=None):
        self.idx=self.row['position_idx']
        n=qty or self.row['qty']
        self.row.update(cum_exec_qty=n,order_status="PartiallyFilled" if qty else "Filled")
        self.size += D(n)
        for name,key in (('PartialStopLoss','stop_loss'),('PartialTakeProfit','take_profit')):
            self.stops.append(dict(stop_order_type=name, order_id='p'+str(len(self.stops)),
                symbol=SYMBOL,position_idx=self.idx,pz_link_id=self.link,side="Sell" if self.idx==1 else "Buy",
                trigger_price=self.row[key],qty=n,reduce_only=True,trigger_by="LastPrice",
                order_status="Untriggered"))

    def cancel(self,s,link):
        self.cancels.append(link)
        self.row['order_status']="Cancelled"

    def order(self,s,link):
        return self.row


class MarketPriceTests(unittest.TestCase):
    def quote(self,long,price,last=None,mark=None,*,adding=False,with_add=False):
        signal = LONG if long else SHORT.replace('2020挂单空','2000市价空').replace('2030补仓','2020补仓')
        fields = parse_signal(signal)['fields']
        if not (adding or with_add):
            fields['add_entry']=None
        x=Fake()
        ticker=dict(symbol=SYMBOL,last_price=last or price,mark_price=mark or price,
                    ask_price=price if long else str(D(price)+1),
                    bid_price=str(D(price)-1) if long else price)
        return plan(fields,RULES,x.wallet(),x.instrument(SYMBOL),x.risk(SYMBOL),ticker,
                    adding=adding,budget='10' if adding else None)

    def test_one_sided_market_boundary_and_both_quotes(self):
        for long,better,edge,worse in ((True,'1970','2010','2010.01'),(False,'2040','1990','1989.99')):
            with self.subTest(long=long):
                self.assertTrue(self.quote(long,better)['favorable_quote'])
                for ask_or_bid,last in [(edge,edge),(better,edge),(edge,better)]:
                    order=self.quote(long,ask_or_bid,last)
                    self.assertEqual(order['body']['order_type'],'Market')
                    self.assertNotIn('price',order['body'])
                for ask_or_bid,last in [(better,worse),(worse,better)]:
                    with self.assertRaisesRegex(Blocked,'不利方向'):
                        self.quote(long,ask_or_bid,last)

    def test_favorable_moves_still_respect_price_levels(self):
        for long,better,stop in ((True,'1970','1960'),(False,'2040','2050')):
            with self.subTest(long=long):
                with self.assertRaisesRegex(Blocked,'补仓价'):
                    self.quote(long,better,with_add=True)
                with self.assertRaisesRegex(Blocked,'止损'):
                    self.quote(long,stop)
                with self.assertRaisesRegex(Blocked,'止损'):
                    self.quote(long,better,mark=stop)

    def test_add_checks_its_own_target_and_trigger(self):
        for long,target,crossed in ((True,'1980','1965'),(False,'2020','2040')):
            with self.subTest(long=long):
                b = self.quote(long,'2000',adding=True)['body']
                self.assertEqual((b['stop_order_type'],b['order_type'],b['trigger_price'],b['price']),
                                 ('Stop','Limit',target,target))
                for last in (target,crossed):
                    with self.assertRaisesRegex(Blocked,'已触及'):
                        self.quote(long,'2000',last,adding=True)


class FixedLossTests(unittest.TestCase):
    profile = dict(symbols=SYMBOL, leverage=200, sizing="fixed_loss", loss_usdt="10")

    def setUp(self):
        self.x = Fake()

    def calculate(self, text, **kwargs):
        x = self.x
        return plan(parse_signal(text)['fields'], policy(self.profile), x.wallet(),
                    x.instrument(SYMBOL), x.risk(SYMBOL), x.ticker(SYMBOL), **kwargs)

    def test_market_qty_independent_of_wallet_percent_and_omitted_leverage(self):
        text = LONG.replace('1980补仓 ', '').replace('1960', '1980')
        order = self.calculate(text)
        self.assertEqual(order['body']['qty'], '0.50')
        self.assertEqual(D(order['stop_loss_estimate']), 10)
        self.assertEqual(D(order['margin']), 5)
        self.x.balance = D('2500')
        order = self.calculate(text.replace('1%', '0.1%').replace('杠杆200x', ''))
        self.assertEqual(order['body']['qty'], '0.50')
        self.assertEqual(D(order['margin']), 5)
        self.x.price = '2001'
        self.assertEqual(self.calculate(text)['body']['qty'], '0.47')

    def test_limit_short_uses_limit_price_and_rounds_down(self):
        order = self.calculate(SHORT)
        self.assertEqual(order['body']['price'], '2020')
        self.assertEqual(order['body']['qty'], '0.33')
        self.assertEqual(D(order['stop_loss_estimate']), D('9.90'))
        self.assertIsNone(order['add_qty'])
        with self.assertRaisesRegex(Blocked, '不允许补仓'):
            self.calculate(SHORT, adding=True)

    def test_invalid_or_ambiguous_loss_does_not_fall_back(self):
        for value in ('', None, 'NaN', 'Infinity', '-1', '0', '10U'):
            with self.subTest(value=value), self.assertRaises(Blocked):
                policy(dict(self.profile, loss_usdt=value))
        for values in (dict(self.profile, percent='1'), dict(self.profile, sizing='signal')):
            with self.assertRaises(Blocked):
                policy(values, allow_signal_size=True)

    def test_stop_and_account_checks_remain_active(self):
        self.x.balance = D(2)
        with self.assertRaisesRegex(Blocked, '可用余额'):
            self.calculate(LONG)
        self.x.balance = D(1000)
        self.profile = dict(self.profile, loss_usdt='0.01')
        with self.assertRaisesRegex(Blocked, '数量'):
            self.calculate(LONG)
        self.x.price = '1960'
        with self.assertRaisesRegex(Blocked, '止损'):
            self.calculate(LONG)

    def test_server_caps_and_read_only_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder/'signal-rules.json').write_text(json.dumps(self.profile))
            app = App(folder)
            try:
                app.engine.client = self.x
                out = json.loads(app.action('/preview', dict(text=LONG)))
                self.assertEqual(out['首仓币数'], '0.25')
                self.assertEqual(out['补仓'], '不补仓')
                self.assertEqual(D(out['预计止损损失USDT']), 10)
                for rules in (RULES, policy(dict(self.profile, loss_usdt="11"))):
                    with self.assertRaisesRegex(Blocked, '服务器上限'):
                        app.engine.check_rules(rules)
                app.engine.signal_rules = dict(RULES,percent='0.2')
                out = json.loads(app.action('/preview', dict(self.profile, text=LONG)))
                self.assertIn('保证金超过服务器上限', out['无法下单原因'])
                self.assertFalse(self.x.orders)
            finally:
                app.store.close()


class APITests(unittest.TestCase):
    def test_positions_require_explicit_separate_and_cross(self):
        x=Exchange()
        rows=Fake().positions(SYMBOL)
        x._request=Mock(return_value=dict(list=rows,is_separate_mode=True))
        self.assertEqual(x.positions(SYMBOL),rows)
        for bad in (dict(list=rows),dict(is_separate_mode=False,list=[]),
                    dict(is_separate_mode=True,list=[dict(rows[0],is_separate_mode=False)]),
                    dict(is_separate_mode=True,list=[dict(rows[0],margin_mode='Isolated')]),
                    dict(is_separate_mode=True,list=[dict(rows[0],size='1',pz_link_id='')])):
            x._request.return_value=bad
            with self.assertRaises(Blocked):
                x.positions(SYMBOL)
        x._request.return_value=dict(list=[],is_separate_mode=True)
        self.assertIsNone(x.flat(SYMBOL,1))

    def test_cross_request_never_falls_back(self):
        x=Exchange()
        x._request=Mock(return_value={})
        self.assertTrue(x.set_cross(SYMBOL))
        x._request.assert_called_once_with('position/switch-margin-mode',
                                           dict(symbol=SYMBOL,margin_mode='Cross'),write=True)
        x._request.side_effect=ExchangeError(14120061)
        with self.assertRaises(RemoteError):
            x.set_cross(SYMBOL)
        self.assertEqual(x._request.call_count,2)
        x._request.side_effect=ExchangeError(14120085)
        self.assertFalse(x.set_cross(SYMBOL))

    def test_malformed_position_data_cannot_pass_post_fill_checks(self):
        x = Exchange()
        empty = dict(list=[],is_separate_mode=True)
        live = dict(list=Fake().positions(SYMBOL),is_separate_mode=True)
        for bad in (dict(list=[]),dict(empty,is_separate_mode=False),dict(empty,list=None),
                    dict(empty,margin_mode='Isolated'),dict(empty,next_page_cursor='next'),
                    dict(empty,list=[dict(live['list'][0],position_idx=True)])):
            x._request = Mock(return_value=bad)
            with self.assertRaises(Blocked):
                x.flat(SYMBOL,1)
            self.assertEqual(x._request.call_count,1)

    def test_active_paged_and_empty_pz_uses_history(self):
        x=Exchange()
        row=dict(symbol=SYMBOL,order_id='sl',position_idx=1,side='Sell',pz_link_id='')
        x._request=Mock(side_effect=[dict(list=[row],next_page_cursor='next'),dict(list=[]),
                                      dict(list=[dict(row,pz_link_id='pz')])])
        self.assertEqual(x.protection(SYMBOL),[dict(row,pz_link_id='pz')])
        self.assertEqual(x._request.call_args_list[1].args[1]['cursor'],'next')
        x._request.assert_called_with('trade/orders',dict(symbol=SYMBOL,order_id='sl'))
        for saved in (row,dict(row,pz_link_id='pz',side='Buy'),dict(row,pz_link_id='pz',order_id='other')):
            x._request=Mock(return_value=dict(list=[saved]))
            with self.assertRaises(Blocked):
                x.linked_order(SYMBOL,row)
        x._request=Mock(return_value=dict(list=[],next_page_cursor='loop'))
        with self.assertRaises(Blocked):
            x.active(SYMBOL)

    @patch('http.client.HTTPSConnection')
    def test_signed_exact_query_and_body(self,conn):
        client=Exchange("ABC","DEF")
        call=conn.return_value
        response=call.getresponse.return_value
        response.status=200
        response.read.return_value=b'{"code":0,"data":{"order_id":"123","list":[]}}'
        client.active(SYMBOL)
        body=dict(order_link_id='unique',symbol=SYMBOL,side="Sell",position_idx=2,qty="0.01")
        client.create(body)
        self.assertEqual(conn.call_args.args[0],"api.easicoin.io")
        get,post=call.request.call_args_list
        self.assertEqual(get.args,('GET','/futures/private/v1/trade/activity-orders?symbol=ETHUSDT&order_filter=All&limit=100'))
        self.assertEqual(post.args,('POST','/futures/private/v1/create-order'))
        self.assertEqual(json.loads(post.kwargs['body']),body)
        for request in (get,post):
            headers=request.kwargs['headers']
            raw=request.kwargs['body'] or request.args[1].split('?')[1].encode()
            expected=hmac.new(b'DEF',headers['Access-Timestamp'].encode()+b'ABC5000'+raw,hashlib.sha256)
            self.assertEqual(headers['Access-Sign'],expected.hexdigest())

    @patch('http.client.HTTPSConnection')
    def test_no_redirect_or_write_retry(self,conn):
        call=conn.return_value
        call.getresponse.return_value.status=302
        with self.assertRaises(RemoteError):
            Exchange("ABC","DEF").create({})
        call.request.assert_called_once()

    @patch('http.client.HTTPSConnection')
    def test_wallet_and_public_do_not_mix(self,conn):
        client=Exchange("key","secret")
        response=conn.return_value.getresponse.return_value
        response.status=200
        response.read.return_value=b'{"code":0,"data":{"list":[{"coin":"USDT","wallet_balance":"12","available_balance":"5","equity":"14"}]}}'
        self.assertEqual(client.wallet(),(12,5))
        response.read.return_value=b'{"code":0,"data":{"list":[{"symbol":"ETHUSDT"}]}}'
        client.risk(SYMBOL)
        self.assertNotIn("Access-Key",conn.return_value.request.call_args.kwargs['headers'])

    @patch('http.client.HTTPSConnection')
    def test_error_does_not_echo_secret(self,conn):
        response=conn.return_value.getresponse.return_value
        response.status=200
        response.read.return_value=b'{"code":123,"message":"my-private-string"}'
        with self.assertRaises(RemoteError) as error:
            Exchange('key','secret').wallet()
        self.assertNotIn('my-private-string',str(error.exception))


class TradingTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir=Path(temp.name)
        self.store=Store(self.dir/'test.db')
        self.addCleanup(self.store.close)
        self.source=Source(self.dir,self.store)
        self.source.account={'account_id':'100'}
        self.source.connected.set()
        self.x=Fake()
        self.e=Engine(self.dir,self.source)
        self.e.client=self.x
        self.e.balance={'total':'1000'}
        self.e.ai.client = Mock()
        self.e.ai.client.responses.create.side_effect = mock_model_response
        self.e.ai.enabled = True
        self.e.ai.worker.start()
        self.addCleanup(self.e.ai.worker.join, 2)
        self.addCleanup(self.e.stopping.set)
        with patch.object(self.e.worker,"is_alive",return_value=True):
            self.e.arm(RULES)
        self.e.armed['since']-=10

    def feed(self,text=LONG,mid="1",**kw):
        data=dict(account_id='100',peer_id=PEER,event_kind='message_upsert',message_id=mid,
                  text=text,capture_origin='live',change_hint='new',sent_at=int(time.time())-1,edited_at=0)
        data.update(kw)
        self.store.append(data,account='100',peers=[PEER])
        self.e.process_batch()
        self.e.ai.jobs.join()
        self.e.ai.pump()
        return data

    def test_full_flow_market_add_protection_close(self):
        self.feed()
        req=self.x.orders[0]
        self.assertEqual((req['qty'],req['order_type'],req['side'],req['position_idx']),("1.00","Market","Buy",1))
        self.assertEqual((req['take_profit'],req['stop_loss']),('2100','1960'))
        self.assertNotIn('price',req)
        self.assertNotIn('pz_link_id',req)
        self.assertLessEqual(len(req['order_link_id']),36)
        self.x.fill()
        self.e.tick()
        self.assertEqual(self.e.run['state'],'持仓中')
        self.x.balance=D(2000)
        self.e.tick()
        self.assertEqual(self.x.orders[1]["stop_order_type"],"Stop")
        self.assertEqual(self.x.orders[1]["price"],"1980")
        self.x.price="1980"
        self.assertEqual(self.x.orders[1]['qty'],'1.01')
        self.assertEqual(self.x.orders[1]['pz_link_id'],self.x.link)
        self.assertNotEqual(req['order_link_id'],self.x.orders[1]['order_link_id'])
        self.x.fill()
        self.e.tick()
        self.e.tick()
        self.assertEqual(len(self.x.orders),2)
        self.x.size=0
        self.x.stops=[]
        self.e.tick()
        self.assertIsNone(self.e.run)
        self.assertIsNotNone(self.e.armed)

    def test_limit_short_wait_no_add_before_fill(self):
        self.feed(SHORT)
        self.e.tick()
        body=self.x.orders[0]
        self.assertEqual((body['side'],body['position_idx'],body['price'],body['qty']),('Sell',2,'2020','0.99'))
        self.assertEqual(body['time_in_force'],'GoodTillCancel')
        self.assertEqual(self.e.run['state'],'等待成交')
        self.x.fill()
        self.e.tick()
        self.assertEqual(self.e.run['state'],'持仓中')

    def test_partial_cancel_then_protect_no_add(self):
        self.feed(SHORT)
        self.x.fill("0.02")
        self.e.tick()
        self.e.tick()
        self.assertFalse(self.e.run["can_add"])
        self.assertEqual(self.e.run['filled'],"0.02")
        self.assertEqual(len(self.x.cancels),1)

    def test_disarm_only_cancels_own_unfilled(self):
        self.feed(SHORT)
        self.e.disarm()
        self.e.tick()
        self.e.tick()
        self.assertEqual(self.x.cancels,[self.x.orders[0]['order_link_id']])
        self.assertIsNone(self.e.run)

    def test_pending_cancel_waits_for_exchange_final_state_without_second_post(self):
        self.feed(SHORT)
        self.x.row['order_status'] = 'PendingCancel'
        self.e.disarm()
        self.e.tick()
        self.assertEqual(self.e.run['state'],'撤单中')
        self.x.row['order_status'] = 'Cancelled'
        self.e.tick()
        self.assertFalse(self.x.cancels)
        self.assertIsNone(self.e.run)

    def test_edit_suppresses_add(self):
        self.feed()
        self.x.fill()
        self.feed("撤销补仓",change_hint="edit",edited_at=int(time.time()))
        self.x.price="1980"
        self.e.tick()
        self.assertEqual(len(self.x.orders),1)
        self.assertFalse(self.e.run['can_add'])

    def test_delete_cancels_limit(self):
        self.feed(SHORT)
        self.store.append(dict(event_kind='message_delete',account_id='100',peer_id=PEER,
            message_id="1",capture_origin='live',change_hint='delete'),account='100',peers=[PEER])
        self.e.tick()
        self.assertEqual(len(self.x.cancels),1)

    def test_disarm_during_preflight(self):
        old=self.x.ticker
        def stop(s):
            self.e.disarm()
            return old(s)
        self.x.ticker=stop
        self.feed()
        self.assertFalse(self.x.orders)

    def test_historical_edited_wrong_group_indirect_stale_and_followup(self):
        self.feed(capture_origin="history",change_hint="snapshot")
        self.feed(mid="2",edited_at=int(time.time()))
        self.feed(mid="3",sent_at=int(time.time())-121)
        self.feed(mid="4",indirect=True)
        self.feed(mid="5",sent_at=int(time.time())+300)
        self.feed("策略1 取消补仓 止损上移",mid="6")
        with self.assertRaises(ValueError):
            self.feed(mid="7",peer_id="channel:9")
        self.assertFalse(self.x.orders)

    def test_disabled_and_cursor(self):
        self.e.disarm()
        self.feed()
        self.assertFalse(self.x.orders)
        self.assertEqual(self.e.ai.status()['logs'][0]['decision'],'仅分析')

    def test_untracked_position_is_detected_on_fill(self):
        self.x.size=D(1)
        self.feed()
        self.assertEqual(len(self.x.orders),1)
        self.x.fill()
        for _ in range(3):
            self.e.tick()
        with self.assertRaisesRegex(Blocked,'数量'):
            self.e.tick()
        self.assertEqual(len(self.x.orders),1)

    def test_foreign_order(self):
        self.x.stops=[{}]
        self.feed()
        self.assertFalse(self.x.orders)

    def test_unexpected_isolated_mode_stops_management_after_fill(self):
        self.x.margin_mode='Isolated'
        self.feed()
        self.x.fill()
        with self.assertRaisesRegex(Blocked,'Cross'):
            self.e.tick()
        self.x.set_cross.assert_not_called()

    def test_unexpected_merged_mode_stops_management_after_fill(self):
        self.x.separate=False
        self.feed()
        self.x.fill()
        with self.assertRaisesRegex(Blocked,'分仓'):
            self.e.tick()

    def test_limit_preflight_does_not_query_positions(self):
        self.x.positions=Mock(side_effect=AssertionError('unexpected position lookup'))
        self.feed(SHORT.replace('杠杆200倍',''))
        self.x.positions.assert_not_called()
        self.x.set_cross.assert_not_called()
        self.assertEqual(self.x.orders[0]['order_type'],'Limit')

    def test_cross_position_and_stops_must_share_verified_link(self):
        self.feed()
        self.x.fill()
        self.e.tick()
        self.assertEqual(self.e.run['pz_link_id'],self.x.link)
        for change in ({'pz_link_id':'wrong'}, {'margin_mode':'Isolated'}, {'is_separate_mode':False},
                       {'leverage':'10'}, {'liq_price':'1961'}):
            rows=self.x.positions(SYMBOL)
            rows[0].update(change)
            with self.assertRaises(Blocked):
                verify_protection(self.e.run,rows,self.x.stops)
        self.x.price="1980"
        self.x.stops[0]['pz_link_id']='other'
        with self.assertRaises(Blocked):
            self.e.tick()
        self.assertEqual(len(self.x.orders),1)

    def test_entry_receipt_pz_conflict(self):
        self.feed()
        self.x.fill()
        self.x.row['pz_link_id']='wrong'
        with self.assertRaises(Blocked):
            self.e.tick()
        self.assertEqual(len(self.x.orders),1)

    def test_filled_order_recovers_pz_after_lost_receipt(self):
        self.x.timeout=True
        self.feed()
        self.x.fill()
        self.x.row['pz_link_id']=''
        self.x.linked_order=Mock(side_effect=lambda s,r:dict(r,pz_link_id=self.x.link))
        self.e.tick()
        self.assertEqual(self.e.run["state"],"持仓中")
        self.assertEqual(self.e.run['pz_link_id'],self.x.link)
        self.assertEqual(len(self.x.orders),1)

    def test_cross_high_leverage_estimate(self):
        self.x.price='1397'
        self.x.lev=200
        self.feed("ETH 1397 市价多 止盈1440 止损1382 建议仓位各0.5% 杠杆200x 策略1")
        self.assertEqual(self.x.orders[0]['qty'],'0.71')
        self.assertEqual(D(self.e.run["margin"]),D('5'))
        self.assertEqual(D(self.e.run["stop_loss_estimate"]),D('10.65'))
        self.assertEqual(D(self.e.run["maintenance_estimate"]),D('2.479675'))

    def test_no_silent_leverage_reduction(self):
        self.x.lev=10
        self.feed(LONG.replace('200x','10x'))
        self.assertFalse(self.x.orders)
        self.assertEqual(self.x.lev,10)

    def test_no_repost_on_timeout_or_restart(self):
        self.x.timeout=True
        self.feed()
        self.assertEqual(self.e.run['state'],'查单中')
        self.feed(mid="2")
        new=Engine(self.dir,self.source)
        self.assertIsNone(new.armed)
        self.assertTrue(new.problem)
        self.assertEqual(new.run['body'],self.x.orders[0])
        self.assertFalse(new.process_batch())
        self.x.fill()
        self.e.tick()
        self.assertEqual(len(self.x.orders),1)

    def test_no_repeated_signal_after_end(self):
        self.feed()
        self.x.row['order_status']='Cancelled'
        self.e.tick()
        self.feed(LONG.replace("策略1","策略2").replace("2000 ","2000.0 "),mid="2")
        self.assertEqual(len(self.x.orders),1)
        self.assertIn("重复",self.e.ai.status()['logs'][0]['detail'])

    def test_failure_missing_stop_prevents_more_orders(self):
        self.feed()
        self.x.fill()
        self.x.stops.pop()
        self.x.price="1980"
        for _ in range(3):
            self.e.tick()
        with self.assertRaises(Blocked):
            self.e.tick()
        self.assertEqual(len(self.x.orders),1)

    def test_cross_uses_shared_balance_for_original_sample(self):
        self.x.price='2500.10'
        self.x.lev=200
        self.feed(SAMPLE)
        self.assertEqual(len(self.x.orders),1)
        self.assertGreater(D(self.e.run["stop_loss_estimate"]),D(self.e.run["margin"]))

    def test_cross_reject_insufficient_free_balance(self):
        self.x.price='1397'
        self.x.lev=200
        self.x.wallet=lambda:(D(1000),D(8))
        self.feed("ETH 1397 市价多 止盈1440 止损1382 建议仓位各0.5% 杠杆200x 策略1")
        self.assertIn("全仓可用余额",self.e.ai.status()['logs'][0]['detail'])
        self.assertFalse(self.x.orders)

    def test_bad_market_and_limits(self):
        for i, signal in enumerate([LONG.replace("止损1960","止损1960.001"),
                LONG.replace("200x","250x"),LONG.replace("1%","5%"),
                LONG.replace("ETH","BTC"),LONG.replace("2000","1989"),
                LONG.replace("1%","0.001%"),LONG+" 先观望"]):
            self.feed(signal,mid=str(i+1))
        self.assertEqual(self.x.orders,[])

    def test_source_config_validation(self):
        with self.assertRaises(ValueError):
            self.source.start({"api_hash":"wrong"})
        self.assertFalse(self.source.client_config.exists())

    def test_preview_cannot_order(self):
        app=App(self.dir)
        self.addCleanup(app.store.close)
        app.engine.client=self.x
        app.action("/preview",dict(text=LONG,symbols=SYMBOL,leverage=200,percent=1))
        self.assertFalse(self.x.orders)
        with self.assertRaises(Blocked):
            app.action("/arm",dict(confirm="确认实盘跟单"))


class ClientChecks(unittest.TestCase):
    def test_active_order_wins_over_archive(self):
        x=Exchange("ABC","DEF")
        x._request=Mock(return_value={'list':[{'order_link_id':'a'}]})
        self.assertEqual(x.order(SYMBOL,"a")['order_link_id'],'a')
        self.assertEqual(x._request.call_count,1)
        x._request=Mock(side_effect=[{'list':[]},{'list':[{'order_link_id':'a'}]}])
        self.assertEqual(x.order(SYMBOL,"a")['order_link_id'],'a')
        self.assertEqual(x._request.call_count,2)

    @patch('http.client.HTTPSConnection')
    def test_reconnect_read_no_replay_write(self,conn):
        call=conn.return_value
        response=Mock(status=200)
        response.read.return_value=b'{"code":0,"data":{"list":[]}}'
        call.getresponse.side_effect=[TimeoutError(),response,TimeoutError(),response]
        client=Exchange('key','secret')
        self.assertEqual(client.active(SYMBOL),[])
        with self.assertRaises(RemoteError):
            client.create({})
        self.assertEqual(call.request.call_count,3)

    def test_readiness_check_no_mutation(self):
        x=Fake()
        result=Exchange.check(x,SYMBOL)
        self.assertTrue(result["无仓无单"])
        self.assertEqual(result["保证金模式"],"全仓")
        x.stops=[{}]
        self.assertFalse(Exchange.check(x,SYMBOL)["无仓无单"])
        self.assertEqual(x.orders,[])
        self.assertEqual(x.cancels,[])

    def test_short_example(self):
        result=parse_signal("ETH 2425.40市价空\n2433.61补仓\n止盈2411.26\n\n止损2439.16\n建议仓位各 1%    杠杆 200x\n策略1\n@所有人")
        self.assertTrue(result['extraction_complete'])
        self.assertEqual(result['fields']['direction'],'SHORT')

    def test_threaded_capture_to_execution_and_latch(self):
        from safex_reader.bridge import Capture
        from safex_reader.direct import DirectBridge
        with tempfile.TemporaryDirectory() as tmp:
            app=App(Path(tmp))
            app.source.account=dict(account_id='100')
            app.source.connected.set()
            engine=app.engine
            client=engine.client=Fake()
            engine.balance={'total':'1000'}
            engine.ai.enabled = True
            engine.ai.client = Mock()
            engine.ai.client.responses.create.side_effect = mock_model_response
            app.start()
            try:
                app.action('/arm',dict(peer=PEER,account='100',confirm='确认实盘跟单',trust_group=True,
                    mode="ai_auto",symbols=SYMBOL,percent="1",leverage="200"))
                engine.armed['since']-=10
                cap=Capture(app.store,[PEER])
                cap.bind(dict(account_id='100',stream_id='stream'))
                bridge=DirectBridge.__new__(DirectBridge)
                bridge.selected={PEER}
                bridge.callback=cap.message
                bridge.sequence=0
                bridge.stream='stream'
                bridge.session=Mock(account_id='100')
                bridge.process_update(dict(_='updateNewChannelMessage',message={
                    '_':'message','id':237,'peer_id':{'_':'peerChannel','channel_id':int(PEER.split(':')[1])},
                    'date':int(time.time())-1,'message':LONG}))
                def wait_for(condition):
                    deadline=time.monotonic()+5
                    while not condition() and time.monotonic()<deadline:
                        time.sleep(.02)
                    self.assertTrue(condition())
                wait_for(lambda:len(client.orders)==1)
                client.fill()
                wait_for(lambda:engine.run and engine.run["state"]=="持仓中")
                client.stops.pop()
                wait_for(lambda:bool(engine.problem))
                self.assertTrue(engine.armed)
                self.assertTrue(engine.run["review"])
                self.assertFalse(engine.status()["group_problems"][PEER])
                rid=engine.run["id"]
                self.assertEqual(len(client.orders),1)
                with self.assertRaises(Blocked):
                    engine.resolve(rid)
                client.size=0
                client.stops=[]
                engine.resolve(rid)
                self.assertTrue(engine.armed)
                self.assertFalse(engine.problem)
            finally:
                app.close()
                app.store.close()
