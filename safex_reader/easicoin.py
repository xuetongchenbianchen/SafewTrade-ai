"""EasiCoin USDT perpetual contract API. No redirects, proxies or automatic write retries."""
import hashlib
import hmac
import http.client
import json
import re
import ssl
import threading
import time
from copy import deepcopy
from decimal import Decimal as D, InvalidOperation
from urllib.parse import urlencode

HOST = 'api.easicoin.io'
WINDOW = '5000'
# Local expectation only. create-order has no field for account leverage or margin mode.
DEFAULT_LEVERAGE = 200
INSTRUMENT_TTL = 10  # seconds, for estimates only
INSTRUMENT_LIMIT = 64


class Blocked(ValueError):
    """The signal or the account does not meet a precondition."""


class RemoteError(Exception):
    """Invalid response or uncertain exchange outcome."""


class ExchangeError(RemoteError):
    def __init__(self, code):
        self.code = code
        super().__init__('EasiCoin 错误码 ' + str(code))


def require(condition, reason):
    if not condition:
        raise Blocked(reason)


def number(value):
    try:
        n = D(str(value))
    except (InvalidOperation, TypeError):
        raise Blocked("接口数值格式异常") from None
    require(n.is_finite() and -24 <= n.as_tuple().exponent <= 24 and abs(n) < D("1e24"), "接口数值越界")
    return n


def positive(value):
    n = number(value)
    require(n > 0, "价格或数量须大于零")
    return n


def dec(n):
    return format(n, "f")


def signature(key, secret, timestamp, payload):
    raw = str(timestamp) + key + WINDOW + payload
    return hmac.new(secret.encode(), raw.encode(), hashlib.sha256).hexdigest()


def one(rows, field, expected):
    found = [r for r in rows if r.get(field) == expected]
    require(len(found) == 1, "无法唯一确定 " + str(expected) + " 数据")
    return found[0]


def position_link(value):
    require(isinstance(value,str) and value.strip()==value and 0<len(value)<=128,
            "缺少有效的分仓编号")
    return value


def order_link(value):
    require(isinstance(value,str) and value.strip()==value and 0<len(value)<=36,
            "缺少有效的客户委托编号")
    return value


def _check_plan_pair(a, b):
    """Compare the immutable terms of two observations for one client order."""
    require(a.get("side") in ("Buy","Sell") and a.get("order_type") in ("Market","Limit")
            and a.get("position_idx")==(1 if a["side"]=="Buy" else 2)
            and all(type(r.get("position_idx")) is int and r.get("reduce_only") is False for r in (a,b))
            and all(a[k]==b.get(k) for k in ("position_idx","side","order_type"))
            and positive(a.get("qty"))==positive(b.get("qty")), "计划委托回读方向、类型或数量冲突")
    if a.get("pz_link_id") and b.get("pz_link_id"):
        require(position_link(a["pz_link_id"])==position_link(b["pz_link_id"]), "计划委托分仓冲突")
    for key in ("take_profit","stop_loss","price"):
        if key in a and key in b:
            if key=="price" and a["order_type"]=="Market":
                require(not number(a[key] or "0") and not number(b[key] or "0"),"市价补仓含有限价")
                continue
            require(number(a[key])==number(b[key]), "计划委托价格或保护冲突")
    for key in ("time_in_force","tp_trigger_by","sl_trigger_by"):
        if key in a and key in b:
            require(a[key]==b[key], "计划委托有效期或保护触发源冲突")
    if a["order_id"]==b["order_id"]:
        for key in ("stop_order_type","trigger_by","trigger_direction"):
            if key in a and key in b:
                require(str(a[key])==str(b[key]), "计划委托触发条件冲突")
        if "trigger_price" in a and "trigger_price" in b:
            require(number(a["trigger_price"] or "0")==number(b["trigger_price"] or "0"),
                    "计划委托触发价冲突")


def _plan_child(parent, child):
    """An Active Stop can create one separate execution order under the same link."""
    _check_plan_pair(parent,child)
    require(position_link(parent.get("pz_link_id"))==position_link(child.get("pz_link_id")),
            "计划委托与触发后委托分仓不符")
    require(parent.get("stop_order_type")=="Stop" and parent.get("trigger_by")=="LastPrice"
            and number(parent.get("cum_exec_qty"))==0, "计划委托触发记录异常")
    level=positive(parent.get("trigger_price"))
    if parent.get("trigger_direction") is not None:
        require(str(parent["trigger_direction"])==("2" if parent["side"]=="Buy" else "1"),
                "计划委托触发方向不符")
    if parent["order_type"]=="Limit":
        require(positive(parent.get("price"))==level==positive(child.get("price")),
                "触发后限价与计划价不符")
    require(child.get("order_status") in ("Created","New","PartiallyFilled","PendingCancel",
                                          "Filled","Rejected","Cancelled")
            and child.get("stop_order_type") in (None,"","UNKNOWN","Stop"),
            "计划委托触发后的委托不唯一或状态异常")
    return dict(child,_plan_parent_id=parent["order_id"])


def check_mode(rows):
    for p in rows:
        require(p.get("is_separate_mode") is True, "未核实分仓模式")
        require(p.get("margin_mode") == "Cross", "只允许全仓，当前合约未核实为 Cross")
        if number(p["size"]) > 0:
            position_link(p.get("pz_link_id"))


class Exchange:
    def __init__(self, key='', secret=''):
        self.key, self.secret = key, secret
        self.lock = threading.Lock()
        self.conn = None
        self.last = 0
        self.context = ssl.create_default_context()
        self._spec_lock = threading.Lock()
        self._specs = {}

    def _request(self, endpoint, params, *, public=False, write=False):
        try:
            return self._once(endpoint, params, public, write)
        except RemoteError as exc:
            if write or not isinstance(exc.__cause__, (OSError, http.client.HTTPException)):
                raise
            return self._once(endpoint, params, public, write)

    def _once(self, endpoint, params, public, write):
        method = 'POST' if write else 'GET'
        payload = json.dumps(params, separators=(',', ':'), ensure_ascii=True) if write else urlencode(params)
        path = '/futures/' + ('public' if public else 'private') + '/v1/' + endpoint
        if payload and not write:
            path += '?' + payload
        with self.lock:
            # Stay below the contract API request limit, even on a fast connection.
            time.sleep(max(0, self.last + .115 - time.monotonic()))
            if self.conn and time.monotonic()-self.last > 5:
                self.conn.close()
                self.conn = None
            self.last = time.monotonic()
            headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
            if not public:
                require(self.key and self.secret, "请先连接 EasiCoin")
                stamp = str(time.time_ns() // 1000000)
                headers.update({'Access-Key': self.key, 'Access-Timestamp': stamp, 'Recv-Window': WINDOW,
                                'Access-Sign': signature(self.key, self.secret, stamp, payload)})
            if self.conn is None:
                self.conn = http.client.HTTPSConnection(HOST, timeout=6, context=self.context)
            try:
                self.conn.request(method, path, body=payload.encode() if write else None, headers=headers)
                response = self.conn.getresponse()
                if response.status != 200:
                    raise RemoteError('EasiCoin HTTP ' + str(response.status))
                raw = response.read(2000001)
                if len(raw) > 2000000:
                    raise RemoteError("响应过长")
                result = json.loads(raw)
                if not isinstance(result, dict) or type(result.get('code')) is not int:
                    raise RemoteError("返回格式异常")
                if result['code'] != 0:
                    raise ExchangeError(result['code'])
                if not isinstance(result.get('data'), dict):
                    raise RemoteError("未返回 data")
                return result['data']
            except Exception as exc:
                self.conn.close()
                self.conn = None
                if isinstance(exc, RemoteError):
                    raise
                raise RemoteError("EasiCoin 通信失败 · " + type(exc).__name__) from exc

    def wallet(self):
        coin = one(self._request('account/balance', {'coin':'USDT'})['list'], 'coin', 'USDT')
        return number(coin['wallet_balance']), number(coin['available_balance'])

    def instrument(self, symbol):
        """Short-lived estimate. Write preflights must call fresh_instrument."""
        with self._spec_lock:
            item = self._specs.get(symbol)
            if item and time.monotonic() < item[0]:
                return deepcopy(item[1])
            return self._load_instrument(symbol)

    def fresh_instrument(self, symbol):
        with self._spec_lock:
            return self._load_instrument(symbol)

    def _load_instrument(self, symbol):
        # Drop the old value first. A failed refresh or a trading halt must
        # never leave the previous Trading response eligible for reuse.
        self._specs.pop(symbol, None)
        expires = time.monotonic() + INSTRUMENT_TTL
        data = self._request('instruments', {'symbol':symbol}, public=True)
        info = one(data['list'], 'symbol', symbol)
        require(info['status'] == 'Trading' and info['contract_type'] == 'LinearPerpetual'
                and info['quote_coin'] == 'USDT' and info['base_coin']+'USDT' == symbol
                and not info.get('margin_amount_per_lot'), "只支持交易中的 USDT 线性永续合约")
        if len(self._specs) >= INSTRUMENT_LIMIT:
            self._specs.pop(next(iter(self._specs)))
        self._specs[symbol] = (expires, deepcopy(info))
        return info

    def ticker(self, symbol):
        data = self._request('market/tickers', {'symbol':symbol}, public=True)
        return one(data['list'], 'symbol', symbol)

    def risk(self, symbol):
        data = self._request('position-risk-limit', {'symbol':symbol}, public=True)
        return [r for r in data['list'] if r['symbol'] == symbol]

    def positions(self, symbol):
        data = self._request("position/list", {"symbol":symbol})
        require(data.get("is_separate_mode") is True, "只允许 USDT 分仓模式，禁止合仓或未知模式")
        rows = data.get("list")
        require(isinstance(rows, list) and not data.get("next_page_cursor") and all(
            isinstance(p,dict) and p.get("symbol") == symbol
            and type(p.get("position_idx")) is int and p["position_idx"] in (1,2)
            and number(p.get("size")) >= 0 for p in rows), "仓位信息不完整")
        require(rows or not any(k in data for k in ("margin_mode","leverage","buy_leverage","sell_leverage")),
                "空仓响应包含未识别的账户设置，请核对交易所")
        check_mode(rows)
        return rows

    def active(self, symbol):
        params = {'symbol':symbol, 'order_filter':'All', 'limit':100}
        orders, cursors, seen = [], set(), set()
        while True:
            page = self._request('trade/activity-orders',params)
            require(isinstance(page.get('list'),list),"活动委托列表格式异常")
            for row in page["list"]:
                oid = row.get('order_id')
                require(oid and oid not in seen and row.get('symbol')==symbol, "活动委托重复或合约不匹配")
                seen.add(oid)
                orders.append(row)
            cursor = page.get('next_page_cursor')
            if not cursor:
                return orders
            require(isinstance(cursor,str) and cursor not in cursors and len(cursors)<10,
                    "活动委托无法完整核对")
            cursors.add(cursor)
            params = dict(params,cursor=cursor)

    def linked_order(self, symbol, row):
        # Active orders can have an empty pz_link_id even when history has the ID.
        if row.get('pz_link_id'):
            position_link(row['pz_link_id'])
            return row
        oid = row['order_id']
        params = dict(symbol=symbol,order_id=oid)
        if row.get('stop_order_type')=='Stop':
            params['order_filter']='All'
        data = self._request('trade/orders',params)
        # A new protection or resting limit can appear before its history.
        # Leave the bounded read retry to the supervisor. Never repeat a write.
        require(isinstance(data.get('list'),list),"分仓委托历史尚未同步")
        saved = one(data['list'],'order_id',oid)
        require(saved.get('symbol')==symbol and saved.get('position_idx')==row['position_idx']
                and saved.get('side')==row['side'], "分仓委托回读不匹配")
        if row.get('order_link_id'):
            require(saved.get('order_link_id') in (None,'',row['order_link_id']), "分仓委托客户编号冲突")
        if row.get('stop_order_type')=='Stop':
            require(not data.get('next_page_cursor'), "计划委托分仓回读不完整")
            _check_plan_pair(row,saved)
        link=saved.get('pz_link_id')
        if not link and number(row.get('cum_exec_qty','0'))>0:
            fills=self.fills(symbol,oid,positive_evidence=True)
            require(sum(positive(f['exec_qty']) for f in fills)==positive(row['cum_exec_qty']),
                    '成交明细数量与累计成交不一致')
            links={f.get('pz_link_id') for f in fills}
            require(len(links)==1 and all(f.get('side')==row['side'] and f.get('position_idx')==row['position_idx']
                                         for f in fills), '成交回读无法唯一确定原分仓')
            link=links.pop()
        return dict(row,pz_link_id=position_link(link))

    def protection(self, symbol):
        return [self.linked_order(symbol,row) for row in self.active(symbol)]

    def check(self, symbol):
        info = getattr(self, "fresh_instrument", self.instrument)(symbol)
        ticker = self.ticker(symbol)
        rows = self.positions(symbol)
        orders = self.active(symbol)
        check_mode(rows)
        return dict(合约=symbol, 最新价=ticker["last_price"], 最高杠杆=info['leverage_filter']['max_leverage'],
                    数量步进=info['lot_size_filter']['qty_step'], 现有委托数=len(orders),
                    持仓模式="分仓",保证金模式="全仓" if rows else "空仓未返回全仓和杠杆，无法从持仓核实",
                    方向=[dict(仓位="多" if p["position_idx"] == 1 else "空", 模式=p["margin_mode"],
                            当前杠杆=p["leverage"], 持仓币数=p["size"]) for p in rows],
                    无仓无单=not orders and all(number(p["size"]) == 0 for p in rows))

    def flat(self, symbol, idx):
        """Verify a closed position when resolving an alert or finishing a close."""
        rows = self.positions(symbol)
        check_mode(rows)
        require(all(number(r['size']) == 0 for r in rows), "该合约已有持仓")
        require(not self.active(symbol), "该合约已有挂单或条件单")
        if rows == []:
            return None
        return positive(one(rows, 'position_idx', idx)['leverage'])

    def set_cross(self, symbol):
        try:
            self._request('position/switch-margin-mode',dict(symbol=symbol,margin_mode="Cross"),write=True)
        except ExchangeError as exc:
            if exc.code == 14120085:  # "unchanged" alone does not prove the current mode
                return False
            raise
        return True

    def create(self, body):
        data = self._request("create-order", body, write=True)
        if not data.get("order_id") or data.get("order_link_id") not in (None, "", body["order_link_id"]):
            raise RemoteError("订单回执缺失或不匹配")
        return data["order_id"], data.get('pz_link_id')

    def order(self, symbol, link):
        params = {'symbol':symbol,'order_link_id':link}
        # The order archive can lag the matching engine. Check live orders first.
        for endpoint in ('trade/activity-orders','trade/orders'):
            page=self._request(endpoint,params)
            rows=page.get('list')
            # A null list during matching is inconclusive. Never infer cancellation or flatness.
            if 'list' in page and rows is None:
                continue
            require(isinstance(rows, list), '订单列表格式异常')
            if rows:
                return one(rows, 'order_link_id', link)
        return None

    def planned_order(self, symbol, link):
        """Resolve one exact client link across the conditional and execution phases."""
        orders={}
        for endpoint in ('trade/activity-orders','trade/orders'):
            params=dict(symbol=symbol,order_link_id=order_link(link),order_filter='All')
            cursors,seen=set(),set()
            while True:
                page=self._request(endpoint,params)
                rows=page.get("list")
                cursor=page.get("next_page_cursor")
                if 'list' in page and rows is None and not cursor and not cursors:
                    break  # Matching may briefly produce a null list.
                require(isinstance(rows,list),"计划委托列表格式异常")
                for row in rows:
                    require(isinstance(row,dict) and row.get("symbol")==symbol
                            and row.get("order_link_id")==link and "_plan_parent_id" not in row,
                            "计划委托合约或客户编号不符")
                    oid=row.get("order_id")
                    require(isinstance(oid,str) and oid and oid.strip()==oid and oid not in seen,
                            "计划委托编号无效或重复")
                    seen.add(oid)
                    if oid in orders:
                        # History can lag. Preserve live status and use a matching
                        # historical observation only to complete a missing split ID.
                        live=orders[oid]
                        _check_plan_pair(live,row)
                        if not live.get("pz_link_id") and row.get("pz_link_id"):
                            orders[oid]=dict(live,pz_link_id=position_link(row["pz_link_id"]))
                    else:
                        orders[oid]=row
                    require(len(orders)<=2,"同一补仓编号对应多笔委托")
                if not cursor:
                    break
                require(isinstance(cursor,str) and cursor not in cursors and len(cursors)<10,
                        "计划委托分页不完整")
                cursors.add(cursor)
                params=dict(params,cursor=cursor)
        if len(orders)<2:
            return next(iter(orders.values()),None)
        parent=one(orders.values(),"order_status","Active")
        child=next(row for row in orders.values() if row is not parent)
        return _plan_child(parent,child)

    def fills(self,symbol,oid=None,*,since=None,positive_evidence=False):
        params=dict(symbol=symbol,limit=100,exec_type='Trade')
        if oid:
            params['order_id']=oid
        if since:
            params['start_time']=str(int(since))
        cursors,seen,rows=set(),{},[]
        while True:
            data=self._request("trade/fills",params)
            require(isinstance(data.get('list'),list),"成交明细格式异常")
            for r in data['list']:
                if r.get('exec_type')=='Funding':
                    continue
                require(r.get('exec_type')=='Trade' and r.get('symbol')==symbol
                        and r.get("order_id") and (not oid or r['order_id']==oid)
                        and isinstance(r.get('exec_id'),str) and r['exec_id'], "成交编号、合约或类型不符")
                eid=r["exec_id"]
                if eid in seen:
                    require(r==seen[eid],"重复成交编号的内容冲突")
                    continue
                seen[eid]=r
                rows.append(r)
            cursor=data.get('next_page_cursor')
            if not cursor:
                return rows
            # Some fills queries echo the requested cursor on an empty final page.
            # Only callers that independently prove the exact expected volume can
            # use this as positive evidence. Never infer absence from a repeated cursor.
            if positive_evidence and rows and not data["list"] and cursor==params.get("cursor"):
                return rows
            require(isinstance(cursor,str) and cursor not in cursors and len(cursors)<10,"成交分页不完整")
            cursors.add(cursor)
            params['cursor']=cursor

    def protection_result(self,symbol,oid):
        data=self._request('trade/orders',dict(symbol=symbol,order_id=oid))
        require(isinstance(data.get('list'),list),"保护成交列表异常")
        row=one(data["list"],"order_id",oid)
        require(row.get("symbol")==symbol,"保护单合约不一致")
        return self.linked_order(symbol,row)

    def resize_tp(self,symbol,oid,price,qty):
        self._request('position/replace-tpsl',dict(symbol=symbol,order_id=oid,take_profit=price,
                      tp_size=qty,tp_trigger_by='LastPrice'),write=True)

    def partial_tp(self,symbol,idx,pz,price,qty):
        data=self._request('position/create-tpsl',dict(symbol=symbol,position_idx=idx,pz_link_id=position_link(pz),
                           tp_sl_mode='Partial',take_profit=price,tp_size=qty,tp_trigger_by='LastPrice'),write=True)
        rows=data.get('list')
        require(isinstance(rows,list) and len(rows)==1 and rows[0].get('order_id')
                and rows[0].get('pz_link_id')==pz and rows[0].get('stop_order_type') in ('TakeProfit','PartialTakeProfit'),
                '分批止盈回执需核对')
        return rows[0]['order_id']

    def move_stop(self, symbol, order_id, price, qty):
        self._request('position/replace-tpsl',dict(symbol=symbol,order_id=order_id,stop_loss=price,
                      sl_size=qty,sl_trigger_by="LastPrice"),write=True)

    def cancel(self, symbol, link):
        data=self._request('cancel-order', {'symbol':symbol, 'order_link_id':order_link(link)}, write=True)
        if data.get('order_link_id') not in (None,'',link):
            raise RemoteError("撤单回执与客户委托编号不符")


UNLIMITED = "unlimited"


def validate_multiplier(value):
    require(type(value) is int and 1 <= value <= 5, "跟单倍率须为 1 至 5 的整数")
    return value


def strategy_limit(value):
    """Unlimited is distinct from invalid, zero, or missing numeric input."""
    if value == UNLIMITED:
        return UNLIMITED
    require(re.fullmatch(r"[1-9][0-9]?", str(value)), "策略数量请选不限或填写 1 至 99 的整数")
    return int(value)


def policy(values, *, allow_signal_size=False):
    extra = dict(max_strategies=strategy_limit(values.get("max_strategies", UNLIMITED)))
    anonymous=values.get("anonymous_followups","deny")
    require(anonymous in ("deny","reply","unique"),"A 群匿名跟进规则无效")
    if anonymous!="deny":
        extra["anonymous_followups"]=anonymous
    require(type(values.get("reuse_labels",False)) is bool,"A 群编号复用选项无效")
    if values.get("reuse_labels"):
        extra["reuse_labels"]=True
    symbols = sorted(set(s.strip().upper() for s in values['symbols'].split(',')))
    require(1 <= len(symbols) <= 30 and all(re.fullmatch('[A-Z][A-Z0-9]{0,19}USDT', s) for s in symbols),
            "请填允许的合约，例如 ETHUSDT,BTCUSDT")
    lev = positive(values.get('leverage', DEFAULT_LEVERAGE))
    require(lev <= 1000 and lev == int(lev), "请检查杠杆上限")
    if values.get('sizing') == 'fixed_loss':
        require(values.get('percent') in ('', None), "止损金额模式不能同时指定仓位比例")
        loss = str(values.get('loss_usdt', '')).strip()
        require(re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', loss) and number(loss) > 0,
                "请填写大于零的单笔止损预算（USDT）")
        return dict(symbols=symbols, leverage=int(lev), percent=None, loss_usdt=loss, **extra)
    require('loss_usdt' not in values, "填写止损预算时须选择按止损金额计算")
    if values.get('sizing') == 'signal':
        require(allow_signal_size and values.get('percent') in ('',None),
                "按原文仓位仅适用于只读试算或 AI 跟单，不能同时填写比例上限")
        pct = None
    else:
        pct = positive(values.get('percent'))
        require(pct <= 100, "请检查仓位上限")
    return dict(symbols=symbols, percent=dec(pct) if pct is not None else None, leverage=int(lev), **extra)


def check_signal_limits(fields, rules):
    require(fields['contract_candidate'] in rules['symbols'], "合约不在允许名单内")
    pct = positive(fields['position_percent_each_as_written'])
    require(pct <= 100 and (rules['percent'] is None or pct <= positive(rules['percent'])),
            "原文仓位比例无效或超过上限")
    written = fields['leverage_as_written']
    require(written is None or (type(written) is int and written == DEFAULT_LEVERAGE),
            f"原文杠杆与默认 {DEFAULT_LEVERAGE} 倍不符，跳过开仓")
    require(DEFAULT_LEVERAGE <= rules['leverage'], "默认杠杆超过跟单上限")


def check_add_price(add, price, direction, reference, tp, sl, last, *, adding, planned):
    """Validate the quoted level before reserving risk and again before sending a Stop."""
    long = direction == "LONG"
    if add is not None:
        require(number(price["min_price"]) <= add < positive(price["max_price"])
                and add % positive(price["tick_size"]) == 0, "补仓价不符合合约步进或范围")
        require(direction in ("LONG", "SHORT") and
                (sl < add < reference < tp if long else tp < reference < add < sl),
                "补仓价、入场价与止盈止损方向不符")
    if planned is not None:
        require(adding and add is not None and planned in ("Limit", "Market"),
                "计划委托仅用于有明确补仓价的补仓")
        require(last > add if long else last < add, "最新成交价已触及或越过补仓价，不追单")


def entry_body(symbol, long, qty, tp, sl, entry, *, limit, planned):
    """Build the order before the engine binds the verified position and client IDs."""
    body = dict(symbol=symbol, position_idx=1 if long else 2, side="Buy" if long else "Sell",
                order_type="Limit" if limit else "Market", qty=dec(qty), take_profit=dec(tp),
                stop_loss=dec(sl), tp_trigger_by="LastPrice", sl_trigger_by="LastPrice",
                time_in_force="GoodTillCancel" if limit else "ImmediateOrCancel")
    if limit:
        body["price"] = dec(entry)
    if planned is not None:
        body.update(stop_order_type="Stop", trigger_price=dec(entry), trigger_by="LastPrice")
    return body


def plan(fields, rules, wallet, info, risks, ticker, *, adding=False, budget=None, qty_cap=None,
         estimate_cap=None, planned=None, follow_multiplier=1):
    """Size A in coins. Stored add budgets and recheck caps are already scaled."""
    follow_multiplier = validate_multiplier(follow_multiplier)
    f = fields
    symbol = f['contract_candidate']
    check_signal_limits(f,rules)
    require(info['symbol'] == ticker['symbol'] == symbol, "行情与合约不匹配")
    long = f['direction'] == 'LONG'
    mult = DEFAULT_LEVERAGE
    pct = positive(f['position_percent_each_as_written'])
    lf = info['leverage_filter']
    require(positive(lf['min_leverage']) <= mult <= positive(lf['max_leverage'])
            and (mult-number(lf['min_leverage'])) % positive(lf['leverage_step']) == 0, "合约不支持默认杠杆")
    reference = positive(f['reference_entry'])
    tp, sl = positive(f['take_profit']), positive(f['stop_loss'])
    fixed_loss = 'loss_usdt' in rules
    require(not (fixed_loss and adding), "止损金额模式不允许补仓")
    add = positive(f['add_entry']) if not fixed_loss and f['add_entry'] else None
    limit = f['entry_type'] == 'LIMIT' and not adding
    price = info['price_filter']
    for value in [tp,sl] + ([reference] if limit else []):
        require(number(price['min_price']) <= value <= positive(price['max_price']) and
                value % positive(price['tick_size']) == 0, "原文价格不符合合约步进或范围")
    bid, ask = positive(ticker['bid_price']), positive(ticker['ask_price'])
    require(bid <= ask, "买卖报价无效")
    last, mark = positive(ticker['last_price']), positive(ticker['mark_price'])
    quote = ask if long else bid
    for value in (last, quote, mark):
        require(min(tp,sl) < value < max(tp,sl), "行情已越过止盈或止损")
    if adding and planned is None:
        planned = "Limit"
    check_add_price(add, price, f['direction'], reference, tp, sl, last, adding=adding, planned=planned)
    favorable_quote = False
    if planned is not None:
        # The price of a future fill is unknown. Reserve against the trigger.
        entry, limit = add, planned == "Limit"
    else:
        if add:
            require(all(x > add if long else x < add for x in (last,quote,mark)), "已越过补仓价，不追单")
        entry = reference if limit else quote
        if limit:
            require(reference < ask if long else reference > bid, "限价已可立即成交，不追价")
        else:
            target = reference
            favorable_quote = quote < target if long else quote > target
            # Only adverse moves count. Both the executable quote and last trade must pass.
            adverse = max(quote,last) - target if long else target - min(quote,last)
            require(adverse <= target*D(".005"), "报价或最新成交价向不利方向偏离超过 0.5%")
    legs = 2 if add else 1
    total, available = wallet
    lot = info['lot_size_filter']
    # Scale the sizing step with the budget to reproduce M times the rounded
    # 1x quantity at each price. The exchange's min/max apply to the final qty.
    lot_step = positive(lot['qty_step'])
    step = lot_step * follow_multiplier
    def checked_qty(qty, cap=None):
        if cap is not None:
            qty = min(qty,positive(cap))
            require(qty % lot_step == 0, "计划数量与当前合约步进不符")
            require(qty % step == 0, "计划数量与跟单倍率不符")
        require(positive(lot['min_trading_qty']) <= qty <= positive(lot['max_trading_qty']),
                "按预算向下取整后数量超出合约限制")
        return qty

    add_qty = None
    loss_usdt = rules.get('loss_usdt')
    if fixed_loss:
        require(sl < entry < tp if long else tp < entry < sl, "开仓方向与止盈止损不符")
        # Round down in whole lots. The loss budget applies to the first entry only.
        loss_budget = positive(loss_usdt) * follow_multiplier
        if follow_multiplier != 1:
            loss_usdt = dec(loss_budget)
        spend = min(loss_budget,positive(estimate_cap)) if estimate_cap is not None else loss_budget
        qty = checked_qty((spend // (abs(entry - sl) * step)) * step, qty_cap)
        notional = qty * entry
        margin = notional / mult
    else:
        margin = positive(budget) if adding else positive(total) * pct / 100 * follow_multiplier
        notional = margin * mult
        if add and not adding:
            add_qty=dec(checked_qty((notional/add // step)*step))
        qty = (notional/entry // step)*step
        if estimate_cap is not None:
            # A allocates equal margin, not equal quantities. Keep the
            # add's planned stop loss reserved when the first quote moves.
            reserved=positive(add_qty)*abs(add-sl) if add_qty else D(0)
            remaining=positive(estimate_cap)-reserved
            require(remaining>0 and entry!=sl,"复查时入场与止损价差或可用止损额无效")
            qty=min(qty,(remaining // (abs(entry-sl)*step))*step)
        qty = checked_qty(qty,qty_cap)

    require(margin*(1 if adding else legs) <= available, "可用余额不足")
    tiers = [r for r in risks if r['symbol']==symbol and positive(r['limit']) >= notional*legs]
    require(tiers, "超过合约风险限额")
    tier = min(tiers, key=lambda r: positive(r['limit']))
    require(mult <= positive(tier['max_leverage']), "超过当前风险档位杠杆")
    body = entry_body(symbol, long, qty, tp, sl, entry, limit=limit, planned=planned)
    # Cross margin draws on shared collateral. Screen new exposure against free USDT.
    # This is a stress estimate at the stop, not the account liquidation price.
    exposure = [(entry,positive(body["qty"]))]
    if add_qty:
        exposure.append((add,positive(add_qty)))
    loss = sum(abs(price-sl)*qty for price,qty in exposure)
    if fixed_loss:
        require(loss <= loss_budget, "预计止损损失超过单笔预算")
    maintenance = sum(max(price,sl)*qty for price,qty in exposure)*positive(tier['maintain_margin'])
    require(loss + maintenance < available, "全仓可用余额不足以覆盖预计止损损失和维持保证金")
    return dict(body=body, margin=dec(margin), notional=dec(notional), favorable_quote=favorable_quote,
                follow_multiplier=follow_multiplier, base_qty=dec(qty / follow_multiplier),
                loss_usdt=loss_usdt,
                stop_loss_estimate=dec(loss), maintenance_estimate=dec(maintenance),
                add_qty=add_qty, leverage=mult)
