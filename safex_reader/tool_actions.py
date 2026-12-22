"""Validated AI actions. Exchange identifiers and quantities never come from the model."""
import time

from .ai_tools import OPEN
from .ledger import verify_pending
from .source import SWING
from .assistant import authorized_followup
from .easicoin import require, positive, number, dec, RemoteError


class ToolActions:
    def prepare_tool(self, item):
        result, event, run = item['result'], item['event'], self.runs.get(item.get('run_id'))
        name, args = result['name'], result['arguments']
        if name in OPEN:
            require(not run, "已有运行策略")
            f = result['fields']
            self.check_duplicate(f)
            return self.prepare(f,item['arm']['rules'],follow_multiplier=item.get("follow_multiplier",1))
        require(run and run.get('ai_plan') and not run.get("manual"),"缺少本次 AI 跟单的活动策略")
        original=run["event"]
        require(all(event[k]==original[k] for k in ('account_id','peer_id')), "跨群或跨账号操作")
        require(authorized_followup(item["arm"],original,event),"发布者或群级跟进授权不符")
        label=run['fields']['strategy_label']
        reply=event.get("reply_to_id")
        require(not reply or reply==original["message_id"],"跟进回复了其他消息")
        require(args['strategy'] is None or args['strategy']==label,"策略编号冲突")
        require(event["peer_id"]==SWING or reply or (label and args["strategy"]==label),"缺少原消息回复或明确策略编号")
        require(event['sent_at'] >= original["sent_at"] and int(event['message_id'])>int(original['message_id']),
                "跟进消息早于开仓")
        body=run['body']
        symbol=body['symbol']
        x=self.client
        proposal=dict(原消息=original['message_id'],合约=symbol,方向=body['side'],策略=label,持仓币数=run['filled'],
                    分仓编号=run.get('pz_link_id'),保证金模式="全仓")
        if name=='cancel_entry':
            require(run["state"] in ("查单中","等待成交") and run.get("order_id") and body["order_type"]=="Limit" and not run["cancel"],
                    "没有本策略待撤限价单")
            row=x.order(symbol,body['order_link_id'])
            verify_pending(run,row)
            require(row and row['order_id']==run['order_id'] and row['symbol']==symbol
                and (not row.get('pz_link_id') or not run.get('pz_link_id') or row['pz_link_id']==run['pz_link_id'])
                and row['order_link_id']==body['order_link_id'] and row['order_status']=='New'
                and number(row['cum_exec_qty'])==0 and row["reduce_only"] is False,
                "原委托已改变，不能撤单")
            return dict(proposal,委托编号=run['order_id'],限价=body["price"],委托币数=body['qty'])
        if name=='cancel_add':
            require(run["state"] in ("持仓中","查单中","等待成交","核对保护") and not run.get("cancel"),
                    "首仓已不接受停补指令")
            require(run["can_add"] and run['leg']==1,"没有待触发的补仓")
            return dict(proposal,待取消补仓价=run['fields']['add_entry'])
        require(run['state']=='持仓中',"当前没有已保护的策略持仓")
        require(name!="add_now","补仓只使用首仓绑定的计划委托，不追加市价单")
        position,orders=self.holding(run,allow_plan=True)
        if name in ('move_stop','breakeven_stop'):
            old = positive(body['stop_loss'])
            if name=='breakeven_stop':
                require(position.get('entry_price') not in (None,''),"交易所未返回开仓均价")
                new = positive(position['entry_price'])
                require(new!=old,"止损已在开仓均价，无需重复调整")
                require(new>old if body['side']=='Buy' else new<old,"当前止损更有利，保留原止损")
                proposal.update(交易所开仓均价=dec(new),保留止盈=body['take_profit'])
            else:
                new = positive(args['stop_loss'])
            stops=[o for o in orders if o['stop_order_type'] in ('StopLoss','PartialStopLoss')]
            require(len(stops)==1,"仅支持有一张完整止损单的持仓")
            pf=getattr(x,"fresh_instrument",x.instrument)(symbol)["price_filter"]
            require(positive(pf['min_price'])<=new<=positive(pf['max_price']) and not new%positive(pf["tick_size"]),
                    "止损价格超出范围或不符合步进")
            market=x.ticker(symbol)
            for quote in ('last_price','mark_price'):
                price=positive(market[quote])
                require(old<new<price if body["side"]=="Buy" else old>new>price,
                        "仅允许向盈利方向收紧尚未触发的止损")
            return dict(proposal,止损单号=stops[0]['order_id'],新止损=dec(new),原止损=body['stop_loss'],
                        后续补仓="一并停用")
        require(name=='close_position',"未知操作")
        return dict(proposal,委托=dict(symbol=symbol,side="Sell" if body['side']=="Buy" else "Buy",
                    position_idx=body['position_idx'],pz_link_id=run['pz_link_id'],qty=run['filled'],order_type="Market",
                    time_in_force="ImmediateOrCancel",reduce_only=True))

    def execute_tool(self,item):
        self.ai.verify(item)
        result=item['result']
        name=result['name']
        proposal=self.prepare_tool(item)
        self.ai.verify(item)
        if name in OPEN:
            self.enter_signal(item['event'],result['fields'],item['arm'],proposal,result.get('sources',[]))
            return
        require(proposal==self.prepare_tool(item),"策略或价格已变化，取消执行")
        event=item['event']
        current=self.ai.verify(item)
        if current.get("add_plan"):
            require(name in ("cancel_add","close_position","move_stop","breakeven_stop"),"已有补仓计划委托")
            self.cancel_for_control(item,current)
            return
        with self.guard:
            current=self.ai.verify(item)
            run=dict(current,can_add=False)
            self.mark_action(event,run,name)
            symbol=run['body']['symbol']
            self.audit(run,"AI 自动执行 "+name,dict(mid=event['message_id'],order=proposal))
            if name=='cancel_add':
                self.save(run,run["state"],"已按信号停用补仓")
                return
            try:
                if name=='cancel_entry':
                    run.update(cancel=True,cancel_at=time.time())
                    self.save(run,"撤单中","等待撤单回读")
                    self.client.cancel(symbol,run['body']['order_link_id'])
                elif name in ('move_stop','breakeven_stop'):
                    self.save(run,"调整止损","等待保护回读")
                    self.client.move_stop(symbol,proposal["止损单号"],proposal["新止损"],run["filled"])
                    run["body"]=dict(run["body"],stop_loss=proposal["新止损"])
                    run["fields"]=dict(run["fields"],stop_loss=proposal["新止损"])
                    run["misses"]=0
                    self.save(run,"核对保护","已提交止损调整，等待复查")
                elif name=='close_position':
                    order = dict(proposal['委托'],order_link_id="exit"+self.signal_id(event))
                    run["exit_body"]=order
                    self.save(run,"平仓中","等待只减仓委托回读")
                    self.audit(run,"只减仓",order)
                    try:
                        receipt, receipt_link=self.client.create(order)
                        require(not receipt_link or receipt_link==run['pz_link_id'],"平仓回执指向其他分仓")
                    except RemoteError:
                        receipt=None
                    run["exit_id"]=receipt
                    run["exit_at"]=time.time()
                    self.save(run,"平仓中","已提交，等待成交核实")
            except Exception as exc:
                self.fail("管理指令结果不明，请核对交易所 · "+self.tool_error(exc),run["id"])
                raise

        if name=='close_position':
            try:
                self.check_exit(run)
            except Exception as exc:
                self.fail("平仓回读异常，请核对交易所 · "+self.tool_error(exc),run["id"])
                raise

    def check_exit(self,run):
        order=run["exit_body"]
        symbol=order["symbol"]
        row=self.client.order(symbol,order["order_link_id"])
        if not row or row["order_status"] in ("New","Created","PartiallyFilled","PendingCancel"):
            require(time.time()-run["exit_at"]<12,"平仓结果未知，禁止重发")
            return
        require(row["order_status"]=="Filled","退出未完全成交，需核对余仓和保护")
        row=self.client.linked_order(symbol,row)
        require(row['symbol']==symbol and row['order_link_id']==order['order_link_id']
                and row['pz_link_id']==run['pz_link_id'] and row['reduce_only'] is True
                and row["side"]==order["side"] and row['position_idx']==order['position_idx']
                and (not run.get("exit_id") or run["exit_id"]==row['order_id'])
                and number(row['cum_exec_qty'])==positive(order['qty']),"平仓回执不匹配")
        run["exit_id"]=row["order_id"]
        self.verify_flat(run)
        self.save(run,"已结束","已核对平仓成交、本仓归零及无残留订单",done=True)
