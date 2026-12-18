"""One explicitly specified, non-recurring manual order. Never invoked from the message queue."""
from decimal import Decimal as D
import time
import queue
import json
from .source import SWING
from . import swing_policy
from .easicoin import require, positive, number, position_link, dec, Blocked, RemoteError

# A private one-off ticket must never ship with the source tree.
# Only the offline test suite injects a synthetic example.
APPROVAL = None


def known_positions(x,symbol):
    poses=x.positions(symbol)
    active=x.active(symbol)
    links=set()
    notional=D(0)
    for p in poses:
        if not number(p['size']):
            continue
        link=position_link(p.get('pz_link_id'))
        require(p["symbol"]==symbol and p['position_status']=="Normal" and p["side"]=="Buy"
                and p["position_idx"]==1 and positive(p["leverage"])==200
                and positive(p["size"])==1 and link not in links,"已知 BTC 分仓发生变化")
        links.add(link)
        notional+=positive(p["size"])*positive(p["entry_price"])
    require(len(links)==2,"当前账户不符合本次授权的两笔既有 BTC 多仓条件")
    covered=set()
    old_orders={}
    for o in active:
        require(o.get("stop_order_type") in ("TakeProfit","PartialTakeProfit","StopLoss","PartialStopLoss")
                and o.get('order_status')=="Untriggered" and o.get('reduce_only') is True
                and o.get('position_idx')==1 and o.get("side")=="Sell","存在未确定的 BTC 挂单")
        row=x.linked_order(symbol,o)
        require(row["pz_link_id"] in links and row["order_id"] not in old_orders,"已有单据归属不清")
        old_orders[row['order_id']]=[row["pz_link_id"],row['stop_order_type'],row["trigger_price"],row["qty"]]
        if row['stop_order_type'].endswith('StopLoss') and positive(row['qty'])>=1:
            covered.add(row["pz_link_id"])
    require(covered==links,"原分仓缺少可核实的止损")
    return sorted(links),old_orders,notional


class Trial:
    def trial_preview(self,expected):
        require(APPROVAL is not None and expected==APPROVAL,"请核对本次单笔授权明细")
        with self.guard:
            require(self.client and self.source.ready(SWING) and not self.live and not self.swing_pending
                    and not self.pending_resume and not self.stopping.is_set(),"须在跟单关闭且 B 群已连接时测试")
            require(all(r.get("review") and r["body"]["symbol"]=="ETHUSDT" for r in self.runs.values()),
                    "存在本次测试以外的运行策略")
            view=self.book.read(self.source.account_id)
            require(view["plans"] and view["plans"][-1]["mid"]==expected["mid"],"最新策略已变化")
            p=view["plans"][-1]
            require(not p["issues"] and p["method"]=="MARKET" and p["symbol"]=="BTCUSDT"
                    and p["entry"]==expected["entry"] and p["risk"]==expected["risk"] and p["direction"]=="LONG"
                    and p["stop"]==expected["stop_loss"] and p["targets"]==[expected["first_tp"],expected["final_tp"]]
                    and not p.get('add') and p['status']=="持有" and self.unchanged(p["source"])
                    and all(self.unchanged(s) for s in p["sources"]),"本次人工授权的参数和群内计划不符")
            with self.store.lock:
                require(not self.db.execute("SELECT 1 FROM decisions WHERE id=?",(p['id'],)).fetchone(),
                        "此单已有提交记录，禁止再次委托")
        x=self.client
        s=expected["symbol"]
        links,old_orders,prior=known_positions(x,s)
        info=getattr(x,"fresh_instrument",x.instrument)(s)
        tiers=x.risk(s)
        wallet=x.wallet()
        ticker=x.ticker(s)
        rules=dict(leverage={s:200},sender=p["author"],near_limit=False,manual_add=False,
                   reserve_pct="0",capital=None,loss_cap=None)
        f=swing_policy.fields(p,rules)
        price=positive(ticker["ask_price"])
        # Also cap the amount by sizing at the published price. No increase on a better fill.
        distance=max(price,positive(p["entry"]))-positive(f['stop_loss'])
        max_qty=positive(wallet[0])*positive(p["risk"])/100/distance
        step=positive(info["lot_size_filter"]["qty_step"])
        cap=min(positive(expected['cap']),max_qty//(2*step)*(2*step))
        require(cap>=2*step,"额度不足以分两档退出")
        order=swing_policy.size(f,rules,wallet,info,tiers,ticker,qty_cap=dec(cap))
        qty=positive(order["body"]["qty"])
        gross=prior+positive(order["notional"])
        brackets=[r for r in tiers if r["symbol"]==s and positive(r["limit"])>=gross]
        require(brackets and positive(min(brackets,key=lambda t:positive(t["limit"]))["max_leverage"])>=200,
                "当前三仓合计名义金额超出杠杆风险档，未提交")
        require(price<=positive(p["entry"]) and qty<=positive(expected['cap']),"最新报价或数量超出本次授权")
        return dict(plan=p,fields=f,order=order,existing=links,orders=old_orders,quote=dec(price),
                    created=time.time(),epoch=self.stop_epoch)

    def request_trial(self,args):
        require(args.get("confirm")=="确认单笔真实委托" and APPROVAL is not None and args.get("order")==APPROVAL
                and args.get("account")==self.source.account_id
                and 0<=time.time()-args.get("issued",0)<=30,"缺少新鲜的单次授权")
        with self.guard:
            require(not self.trial_job and self.worker.is_alive() and not self.stopping.is_set(),"任务忙或服务停止中")
            result=queue.Queue(1)
            self.trial_job=(args,result,self.stop_epoch)
            self.store.wakeup.set()
        try:
            state=result.get(timeout=55)
        except queue.Empty:
            raise Blocked("本地请求等待超时，只能查询状态，禁止再次提交")
        if isinstance(state,Exception):
            raise Blocked(self.tool_error(state))
        return state

    def process_trial(self):
        args,result,epoch=self.trial_job
        try:
            job=self.trial_preview(args['order'])
            p=job["plan"]
            order=job["order"]
            body=dict(order["body"],order_link_id="sw"+p["id"]+"1")
            run=dict(order,id=p["id"],event=p["source"],sources=p['sources'],manual=True,
                     existing=job['existing'],external_orders=job["orders"],fields=job["fields"],body=body,
                     ai_plan=order,filled="0",leg=1,baseline="0",cancel=False,order_id=None,
                     can_add=False,submitted=time.time(),started=time.time(),misses=0)
            with self.guard:
                require(self.stop_epoch==epoch and not self.stopping.is_set() and not self.live
                        and not self.revoking[SWING].is_set()
                        and self.source.ready(SWING) and self.source.account_id==args['account']
                        and time.time()-args['issued']<45 and time.time()-job['created']<3
                        and self.unchanged(p["source"]) and self.book.read(self.source.account_id)["plans"][-1]["id"]==p['id'],
                        "人工指令超时或账户状态改变")
                require(self.record(run["event"],run["fields"],"单笔测试","仅本次人工委托",self.fingerprint(run["fields"])),
                        "重复委托")
                self.save(run,"提交中","已记录单次授权和委托意图")
                self.audit(run,"单笔测试",body)
                try:
                    run['order_id'],link=self.client.create(body)
                    if link:
                        require(link not in run['existing'],"新委托关联既有分仓，立即人工核对")
                        run['pz_link_id']=position_link(link)
                except RemoteError:
                    self.save(run,"查单中","回执未知，禁止重发，等待回读")
                except Exception:
                    self.fail("人工委托回执异常，需核对",run["id"])
                    raise
                else:
                    self.save(run,"查单中","等待新分仓、成交和保护核验")
            result.put(dict(state="等待回读",id=run["id"],qty=body["qty"]))
        except Exception as exc:
            result.put(exc)
        finally:
            self.trial_job=None

    def manual_snapshot(self,run):
        x=self.client
        s=run["body"]["symbol"]
        pz=position_link(run.get("pz_link_id"))
        require(pz not in run["existing"],"不能管理原有分仓")
        positions=[r for r in x.positions(s) if r.get("pz_link_id")==pz and number(r["size"])]
        orders=[]
        for o in x.active(s):
            if o.get('order_id') in run["external_orders"]:
                require(o.get('pz_link_id')!=pz,"旧订单与新分仓冲突")
                continue
            if o.get('pz_link_id') in run["existing"]:
                continue
            if o.get('stop_order_type') in ("TakeProfit","PartialTakeProfit","StopLoss","PartialStopLoss"):
                o=x.linked_order(s,o)
            if o.get('pz_link_id')==pz:
                orders.append(o)
            elif not o.get('pz_link_id'):
                # A different local limit entry may have no position ID yet.
                # Match both order identifiers and the trading direction.
                with self.guard:
                    matches=[r for r in self.runs.values() if r["id"]!=run["id"] and r.get("order_id")
                             and o.get("order_id")==r["order_id"] and r["body"].get("order_link_id")
                             and o.get("order_link_id")==r["body"]["order_link_id"]
                             and all(o.get(k)==r["body"].get(k) for k in ("symbol","side","position_idx","order_type"))
                             and o.get("reduce_only") is False]
                require(len(matches)==1,"存在关联不明的新订单")
        return positions,orders


    def resume_protection(self,args):
        """Explicit operator handoff after maintenance. Cannot submit an entry or recover an uncertain write."""
        with self.guard,self.store.lock:
            rid=args.get('id')
            current=self.runs.get(rid)
            require(current and current.get("manual") and current.get("review")
                    and current.get("prior_state")=="持仓中" and not current.get("management_stopped")
                    and args.get("confirm")=="仅恢复已成交单的成本保护" and APPROVAL is not None and args.get("order")==APPROVAL
                    and self.source.ready(SWING) and self.worker.is_alive() and not self.stopping.is_set()
                    and not self.live and not self.trial_job and self.client
                    and 0<=time.time()-args["issued"]<30,"仅允许复核停机前已确认保护的独立测试仓")
            row=self.db.execute("SELECT value FROM strategy_runs WHERE id=? AND peer=? AND active=1 AND rev=?",
                                (rid,SWING,args.get('version'))).fetchone()
            require(row,"原策略版本不一致")
            run=json.loads(row[0])
            b=run["body"]
            qty=positive(run["filled"])
            pz=position_link(run["pz_link_id"])
            require(run.get("manual") and run["event"]["account_id"]==self.source.account_id==args.get("account")
                    and run["event"]["message_id"]==APPROVAL["mid"] and run["state"]=="持仓中"
                    and all(not run.get(k) for k in ("review","management_stopped","install_targets","intent",
                        "half_done","protecting_half","can_add","exit_body","cancel"))
                    and run["leg"]==1 and run["order_id"]==args.get("order_id") and pz==args.get("position")
                    and b["symbol"]==APPROVAL["symbol"] and b["side"]=="Buy" and b["position_idx"]==1
                    and b["order_type"]=="Market" and b["stop_loss"]==APPROVAL["stop_loss"]
                    and b["take_profit"]==APPROVAL["final_tp"] and run["first_tp"]==APPROVAL["first_tp"]
                    and qty==positive(args["qty"])==positive(b["qty"])<=positive(APPROVAL["cap"])
                    and positive(run["split_qty"])==qty/2,"仅限原单的未减仓状态，禁止更改参数")
            epoch=self.stop_epoch
            x=self.client
        entry=x.order(b["symbol"],b["order_link_id"])
        require(entry and entry["order_id"]==run["order_id"] and entry["order_status"]=="Filled"
                and all(entry[k]==b[k] for k in ("symbol","order_link_id","position_idx","side","order_type"))
                and entry.get("reduce_only") is False and entry.get("pz_link_id")==pz
                and positive(entry["cum_exec_qty"])==qty,"原成交凭证不匹配")
        positions,orders=self.manual_snapshot(run)
        self.check_protection(run,positions,orders)
        require(len(orders)==3 and len(run["early_ids"])==len(run["stop_sizes"])==1,
                "止盈止损数量已改变")
        with self.guard,self.store.lock:
            require(self.runs.get(rid) is current and self.client is x and self.stop_epoch==epoch
                    and not self.live and self.source.ready(SWING) and args["account"]==self.source.account_id
                    and not self.stopping.is_set() and 0<=time.time()-args["issued"]<45,"复核期间授权变化")
            for o in orders:
                oid=o["order_id"]
                owner=self.db.execute("SELECT run_id,role FROM owners WHERE kind='order' AND token=?",(oid,)).fetchone()
                require(owner and tuple(owner)==(rid,o["stop_order_type"]),"保护单与原归属不符")
                price=positive(o["trigger_price"])
                require((oid in run["early_ids"])==(price==positive(run["first_tp"]))
                        and (oid in run["stop_sizes"])==(price==positive(b["stop_loss"])),"子单编号与触发价不符")
            self.save(run,"持仓中","已复核原成交和三张保护单，仅监管本仓减半后移保本")
            self.store.wakeup.set()
            return "已恢复本仓保护管理，未开启自动跟单"
