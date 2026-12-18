"""Protect B positions at the exchange. Confirm executions before changing a stop."""
import time
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
from .easicoin import require, Blocked, positive, number, dec
from .ledger import group
from .entry_limits import protection_qty
from .source import SWING


def child(o,role):
    return o.get("stop_order_type") in (role,"Partial"+role)


def same_price(o,value):
    return positive(o.get("trigger_price"))==positive(value)


def by_id(orders,oid):
    found=[o for o in orders if o["order_id"]==oid]
    require(len(found)==1,"保护子单不存在或重复")
    return found[0]


def projected_order(order,qty,**changes):
    # Validate the real report before projecting coverage after an amendment.
    protection_qty(order)
    return dict(order,qty=dec(qty),leaves_qty=dec(qty),**changes)


class Targets:
    def finish_flat(self,run):
        if hasattr(self.client,"fills"):
            if not run.get("flat_seen"):
                self.save(dict(run,flat_seen=time.time(),can_add=False),"确认结束","再次确认本仓成交与残留委托")
                return
            fills=self.client.fills(run["body"]["symbol"],since=run.get("started",run["submitted"])-5,
                                    positive_evidence=True)
            rows=[f for f in fills if f.get("pz_link_id")==run["pz_link_id"]]
            opened=sum(positive(f["exec_qty"]) for f in rows if f["side"]==run["body"]["side"])
            closed=sum(positive(f["exec_qty"]) for f in rows if f["side"]!=run["body"]["side"])
            expected=positive(run["filled"])*(2 if run.get("half_done") or run.get("protecting_half") else 1)
            require(all(f.get("position_idx")==run["body"]["position_idx"] and f.get("side") in ("Buy","Sell")
                        for f in rows),"成交回读方向或仓位索引不符")
            if opened!=expected or closed!=expected:
                require(time.time()-run["flat_seen"]<15,"目标仓位消失但成交尚未闭合，禁止判定已结束")
                return
            # Optional fee information is not evidence for closing a run.
            # Only use the complete trade set already fetched for reconciliation.
            if rows and all(f.get("exec_type")=="Trade" and f.get("exec_id") for f in rows):
                try:
                    run["trade_fees"]=dec(sum(number(f.get("exec_fee")) for f in rows))
                except Blocked:
                    pass  # An omitted fee is unknown, never zero.
        self.save(run,"已结束","已核对本仓归零，无本策略残留委托",done=True)

    def write_target(self,run,request,write,*args):
        # Serialize revocation against both the durable intent and its one POST.
        with self.guard:
            current=self.runs.get(run["id"])
            require(current and current["version"]==run["version"] and
                    self.target_authorized(run) and not self.stopping.is_set(),"波段管理授权已变化")
            require(not run.get("intent"),"保护调整仍待核对")
            run.update(intent=request,intent_at=time.time(),misses=0)
            self.save(run,"调整保护","分批保护已记录，等待交易所回读")
            return write(*args)

    def target_authorized(self,run):
        if self.revoking[group(run)].is_set():
            return False
        if run.get("manual"):
            current=self.runs.get(run["id"],{})
            return bool(current and not current.get("review") and not current.get("management_stopped"))
        return self.management_authorized(run)

    def monitor_targets(self,run,positions,orders,valid):
        # A new leg initially has a full-size stop and final TP. Split only this leg's TP.
        x=self.client
        body=run['body']
        sym=body['symbol']
        qty=positive(run["filled"])
        first=run["first_tp"]
        intent=run.get("intent")
        if first is None:
            require(not intent and not run.get("split_qty"),"单档止盈不应有分批保护操作")
            if not run.get("install_targets"):
                return False  # Normal full-size protection checks, as for group A.
        if intent:
            # A late but conclusive read is still evidence of the original
            # request. Apply the deadline only if evidence is missing.
            def waiting():
                require(time.time()-run['intent_at']<18,"保护调整结果不明，禁止重发")
                return True
            part=intent["stage"]
            if part=="resize":
                far=by_id(orders,intent['id'])
                if number(far['qty'])!=positive(intent["qty"]):
                    return waiting()
                # Verify the one expected missing TP slice, including the untouched SL.
                before=[projected_order(o,positive(intent["qty"])*2) if o is far else o for o in orders]
                self.check_protection(run,positions,before)
                self.register_children(run,orders)
                run.pop("intent")
                rid=self.write_target(run,dict(stage="create",price=first,qty=intent["qty"]),
                                      x.partial_tp,sym,body["position_idx"],run["pz_link_id"],first,intent["qty"])
                run["intent"]=dict(run["intent"],oid=rid)
                self.save(run,"调整保护","等待倒数第二档止盈回读")
                return True
            if part=="create":
                require(intent.get("oid"),"缺少新止盈编号，禁止重发")
                if not any(o['order_id']==intent["oid"] for o in orders):
                    return waiting()
                o=by_id(orders,intent["oid"])
                require(child(o,"TakeProfit") and same_price(o,first) and positive(o['qty'])==positive(intent["qty"]),
                        "分批止盈回读错误")
                run["split_qty"]=dec(number(run.get("split_qty",0))+positive(intent["qty"]))
                require(number(run["split_qty"])==qty/2,"两档止盈分配不符")
                run["early_ids"]={o["order_id"]:o["qty"] for o in orders if child(o,"TakeProfit") and same_price(o,first)}
                run["stop_sizes"]={o["order_id"]:o["qty"] for o in orders if child(o,"StopLoss")}
                run["install_targets"]=False
                run.pop("intent")
                self.check_protection(run,positions,orders)
                self.register_children(run,orders)
                self.save(run,"持仓中","两档各 50% 止盈与全量止损已核实")
                return True
            if part=="breakeven":
                current=by_id(orders,intent["id"])
                if not same_price(current,intent["price"]) or positive(current["qty"])!=positive(intent["qty"]):
                    return waiting()
                run.pop("intent")
                return self.protect_half(run,positions,orders)
            raise Blocked("未知保护调整动作")
        if run.get("install_targets"):
            position=self.check_protection(run,positions,orders)
            self.register_children(run,orders)
            require(position.get("entry_price"),"缺少实际均价")
            run["verified_entry"]=dec(positive(position["entry_price"]))
            loss=qty*abs(positive(position["entry_price"])-positive(body["stop_loss"]))
            require(loss<=positive(run["usable_loss"]),"实际成交价使风险预算超限，保留既有保护")
            if run["leg"]==1:
                run["first_loss"]=dec(loss)
            if first is None:
                run["install_targets"]=False
                self.save(run,"持仓中","单档止盈和止损均已覆盖 "+run["filled"]+" 币")
                return True
            leg=positive(run["last_fill"])
            half=leg/2
            require(half>=positive(run["min_qty"]) and not half%positive(run["step"]),
                    "部分成交数量无法等分，保留原始保护并人工核对")
            far=[o for o in orders if o.get("stop_order_type")=="PartialTakeProfit"
                 and same_price(o,body['take_profit']) and positive(o["qty"])==leg
                 and o['order_id'] not in run.get("prior_children",[])]
            require(len(far)==1,"不能唯一识别本次首仓或补仓的止盈子单")
            self.write_target(run,dict(stage="resize",id=far[0]["order_id"],qty=dec(half)),
                              x.resize_tp,sym,far[0]["order_id"],body["take_profit"],dec(half))
            return True
        if run.get("protecting_half"):
            return self.protect_half(run,positions,orders)
        if positions and positive(positions[0]["size"])<qty and not run.get("half_done"):
            require(number(run.get("split_qty",0))==qty/2 and run.get("early_ids"),"未知减仓，禁止改保护")
            if positive(positions[0]["size"])!=qty/2:
                require(time.time()-run.get("reduced_at",time.time())<12,"减仓未完整成交，请核对余仓")
                if not run.get("reduced_at"):
                    self.save(dict(run,reduced_at=time.time(),can_add=False),"核对减仓","等待半仓减仓成交")
                return True
            # Size alone is insufficient: prove the earlier TP orders actually filled.
            for oid,expected in run["early_ids"].items():
                row=x.protection_result(sym,oid)
                require(row['pz_link_id']==run['pz_link_id'] and row['order_status']=="Filled"
                        and row.get("reduce_only") is True and row["side"]!=body["side"] and child(row,"TakeProfit")
                        and row['position_idx']==body["position_idx"] and same_price(row,first)
                        and positive(row["cum_exec_qty"])==positive(expected),"未证实倒数第二档止盈成交")
            require(not any(o['order_id'] in run["early_ids"] for o in orders),"减仓后子单仍活动")
            if "timing" in run:
                run["timing"]=dict(run["timing"],half=time.time())
            run.update(protecting_half=True,can_add=False,filled=dec(qty/2),split_qty="0")
            return self.protect_half(run,positions,orders)
        return False

    def protect_half(self,run,positions,orders):
        b=run['body']
        symbol=b["symbol"]
        require(len(positions)==1 and positive(positions[0]["size"])==positive(run["filled"]),"减仓后余仓已变化")
        entry=positive(positions[0]["entry_price"])
        tick=positive(run["tick"])
        long=b["position_idx"]==1
        rounded=(entry/tick).to_integral_value(rounding=ROUND_CEILING if long else ROUND_FLOOR)*tick
        old=positive(b['stop_loss'])
        target=max(old,rounded) if long else min(old,rounded)
        require(target==number(run.get('be_price',target)),"保护调整期间开仓均价发生变化")
        run["be_price"]=dec(target)
        stops=[o for o in orders if child(o,"StopLoss")]
        require(stops and all(o["stop_order_type"]=="PartialStopLoss" for o in stops),"未核实原有部分止损子单")
        total=positive(run['filled'])
        # One verified stop per entry leg. Never increase the aggregate quantity.
        original=run.get("stop_sizes",{})
        proposed={}
        for o in stops:
            require(o["order_id"] in original,"原止损编号变化，禁止修改")
            old_qty=positive(original[o["order_id"]])
            amount=total if len(stops)==1 else old_qty/2
            require(positive(o["trigger_price"]) in (old,target)
                    and amount<=positive(o['qty']) and not amount%positive(run["step"])
                    and amount>=positive(run["min_qty"]),"止损价格或覆盖量变化")
            proposed[o["order_id"]]=amount
        require(sum(proposed.values())==total,"无法按原分仓止损子单分配余仓")
        checked=[projected_order(o,proposed[o["order_id"]],trigger_price=dec(target))
                 if child(o,"StopLoss") else o for o in orders]
        updated=dict(run,body=dict(b,stop_loss=dec(target)))
        self.check_protection(updated,positions,checked)
        self.register_children(run,orders)
        for o in stops:
            amount=proposed[o['order_id']]
            if same_price(o,target) and positive(o['qty'])==amount:
                continue
            ticker=self.client.ticker(symbol)
            for quote in ("last_price","mark_price"):
                require((positive(ticker[quote])-target)*(1 if long else -1)>0,"价格已越过成本保护价")
            self.write_target(run,dict(stage="breakeven",id=o["order_id"],price=dec(target),qty=dec(amount)),
                              self.client.move_stop,symbol,o["order_id"],dec(target),dec(amount))
            return True
        updated.update(protecting_half=False,half_done=True,fields=dict(run["fields"],stop_loss=dec(target)))
        self.save(updated,"持仓中","已减仓 50%，余仓成本保护和最终止盈已核实")
        return True
