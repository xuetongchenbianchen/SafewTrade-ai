"""Separate B-group rules. Risk is expressed for the entire idea, never per-leg margin."""
from decimal import Decimal as D
import re
from .entry_limits import maximum_leverage, maximum_margin
from .easicoin import (Blocked, require, dec, number, positive, strategy_limit, UNLIMITED,
                       check_add_price, entry_body, validate_multiplier)

VERSION=4


def policy(raw):
    require(isinstance(raw,dict),"缺少波段交易规则")
    lev=raw.get("leverage")
    if lev in (None,""):
        lev={}
    if isinstance(lev,str):
        items=[s.strip().upper().split("=") for s in lev.split(",")]
        require(all(len(i)==2 for i in items) and len(dict(items))==len(items),"币种与杠杆格式应为 BTCUSDT=倍数")
        lev=dict(items)
    require(isinstance(lev,dict) and len(lev)<=30,"请配置每个合约对应的杠杆")
    out={}
    for sym,value in lev.items():
        require(isinstance(sym,str) and re.fullmatch("[A-Z0-9]{1,20}USDT",sym)
                and re.fullmatch(r"[1-9]\d{0,3}",str(value)) and int(value)<=1000,"合约或杠杆无效")
        out[sym]=int(value)
    sender=raw.get("sender")
    require(isinstance(sender,str) and re.fullmatch(r"(user|channel):[1-9][0-9]{0,18}",sender),"须确认具体的波段群发布者")
    rules=dict(leverage=out,sender=sender)
    for field in ("capital","loss_cap","total_loss","reserve_pct"):
        if field in ("capital","loss_cap","total_loss") and raw.get(field) in (None,""):
            rules[field]=None
            continue
        require(re.fullmatch(r"\d{1,12}(\.\d{1,8})?",str(raw.get(field,''))),"请明确本金、单笔、总预算与费用滑点预留")
        rules[field]=dec(number(raw[field]) if field=="reserve_pct" else positive(raw[field]))
    require(0<=number(rules["reserve_pct"])<100,"预留比例无效")
    if rules["loss_cap"] and rules["total_loss"]:
        require(positive(rules["loss_cap"])<=positive(rules["total_loss"]),"单笔预算不得高于总预算")
    counts = ("max_symbol", "max_group", "max_total")
    for field in counts:
        rules[field] = strategy_limit(raw.get(field, UNLIMITED))
    finite = [rules[k] for k in counts if rules[k] != UNLIMITED]
    require(finite == sorted(finite), "并发上限不合理")
    for field in ("near_limit","near_market","manual_add","symbol_actions","allow_mirror"):
        require(type(raw.get(field,False)) is bool,"选择项无效")
        rules[field]=raw.get(field,False)
    # Keep older stored authorizations byte-for-byte equivalent when disabled.
    for field in ("plain_market","ai_aliases","disclaimer_plan"):
        require(type(raw.get(field, False)) is bool,"选择项无效")
        if raw.get(field):
            rules[field] = True
    return rules


def exit_prices(targets):
    """Return the optional half-size exit and the final exit."""
    require(isinstance(targets,list) and 1<=len(targets)<=3 and all(isinstance(t,str) and t for t in targets),
            "波段需要一至三档止盈目标")
    return (targets[-2] if len(targets)>1 else None),targets[-1]


def entry_method(plan, rules):
    method=plan["method"]
    if method is None and plan.get("origin")=="ai":
        if plan.get("disclaimer_plan") is True and rules.get("disclaimer_plan"):
            return "MARKET"
        if plan["near"] and rules.get("near_market"):
            return "MARKET"
        if not plan["near"] and plan.get("plain_entry") is True and rules.get("plain_market"):
            return "MARKET"
    return method


def fields(plan,rules):
    require(plan and not plan["issues"],"参数关联有歧义")
    require(plan["author"]==rules["sender"],"发布者未经授权")
    require(not plan.get("disclaimer_plan") or (plan.get("origin")=="ai" and rules.get("disclaimer_plan")),
            "未授权按免责声明标记开仓")
    require(not plan.get("ai_alias") or (plan.get("origin")=="ai" and rules.get("ai_aliases")),
            "未授权按 AI 识别的中文币名开仓")
    method=entry_method(plan,rules)
    require(method in ("LIMIT","MARKET"),"未明确开仓方式且不符合已授权的附近价或价格加方向市价规则")
    require(method!="LIMIT" or not plan["near"] or rules["near_limit"],
            "附近挂单尚未授权按原参考价委托")
    first,final=exit_prices(plan["targets"])
    result=dict(contract_candidate=plan["symbol"],entry_type=method,direction=plan["direction"],
                reference_entry=plan["entry"],take_profit=final,stop_loss=plan["stop"],
                add_entry=plan.get("add") if rules["manual_add"] else None, strategy_label=None,
                risk_percent=plan["risk"],targets=plan["targets"],first_tp=first,swing=True)
    if plan.get("disclaimer_plan") is True:
        result["disclaimer_plan"]=True
    if plan.get("dual_entry") is True:
        require(plan.get("origin")=="ai" and result["add_entry"],"双价分批入场需要启用 B 群等量补仓")
        result["dual_entry"]=True
    return result


class CostChanged(Blocked):
    """The previously verified first fill can no longer justify an add."""


def current_loss(run,position,*,adding=False):
    """Value only this position, at the exchange average and verified stop."""
    b=run["body"]
    qty=positive(position["size"])
    require(position["symbol"]==b["symbol"] and position["position_idx"]==b["position_idx"]
            and position["side"]==b["side"] and position.get("pz_link_id")==run["pz_link_id"]
            and qty==positive(run["filled"]),"本仓数量或归属发生变化")
    try:
        entry=positive(position.get("entry_price"))
    except Blocked as exc:
        raise CostChanged("无法核实实际开仓均价，停止补仓") from exc
    if run.get("verified_entry") is not None and entry!=positive(run["verified_entry"]):
        raise CostChanged("实际开仓均价与已核实的均价不一致，停止补仓")
    sign=1 if b["side"]=="Buy" else -1
    loss=qty*max(D(0),sign*(entry-positive(b["stop_loss"])))
    if (adding or run.get("can_add")) and loss!=positive(run["first_loss"]):
        raise CostChanged("首仓均价与原成交风险不一致，停止补仓")
    require(loss<=positive(run["usable_loss"]),"本仓当前止损风险超过原预算")
    return loss


def verify_add(run,order,position):
    """Check the final protected snapshot against the actual quoted add."""
    loss=current_loss(run,position,adding=True)
    b=order["body"]
    qty=positive(b["qty"])
    stop=positive(b["stop_loss"])
    require(qty==positive(position["size"]) and stop==positive(run["body"]["stop_loss"])
            and positive(position["leverage"])==order["leverage"]==run["leverage"],
            "补仓前数量、杠杆或止损已变化")
    leg=abs(positive(order["notional"])-qty*stop)
    require(leg==positive(order["leg_loss"]) and loss+leg==positive(order["stop_loss_estimate"])
            and loss+leg<=min(positive(order["usable_loss"]),positive(run["usable_loss"])),
            "首仓实际成本与补仓报价合计风险超限或已变化")


def check_leverage(value,limits):
    """A contract limit is an eligibility check, never an account setting."""
    lev=positive(value)
    low=positive(limits.get("min_leverage"))
    high=positive(limits.get("max_leverage"))
    step=positive(limits.get("leverage_step"))
    require(low>=1 and lev==int(lev) and low<=lev<=high and not (lev-low)%step,
            "合约不支持已授权杠杆或实际杠杆")
    return int(lev)


def with_leverage(f,rules,rows,*,run=None,conservative_margin=False,estimate_at_max=False,limits=None):
    symbol=f["contract_candidate"]
    idx=1 if f["direction"]=="LONG" else 2
    # Existing split positions carry their own settings, never the setting
    # for a new position, even if all of them happen to agree.
    side_rows=[r for r in rows if r["symbol"]==symbol and r["position_idx"]==idx]
    require(not (conservative_margin and estimate_at_max),"杠杆估算方式冲突")
    checked=dict(rules,estimate_at_max=estimate_at_max is True and run is None)
    if run is None:
        applicable=[r for r in side_rows if not number(r["size"]) and r.get("pz_link_id") in (None,"")]
        side="Buy" if idx==1 else "Sell"
        require(all(r.get("side") in (None,"","None",side) for r in applicable),"空仓方向设置与仓位索引不符")
    else:
        applicable=[r for r in side_rows if r.get("pz_link_id")==run["pz_link_id"] and number(r["size"])>0]
        require(len(applicable)==1 and applicable[0].get("leverage"),"无法核实补仓目标分仓杠杆")
        checked["current_loss"]=dec(current_loss(run,applicable[0],adding=True))
        checked["current_notional"]=dec(positive(applicable[0]["size"])*positive(applicable[0]["entry_price"]))
    observed={positive(r["leverage"]) for r in applicable if r.get("leverage") not in (None,"")}
    configured=rules["leverage"].get(symbol)
    side="多单" if idx==1 else "空单"
    context=f"{symbol} {side}"
    require(len(observed)<=1,context+"有多个不同的杠杆设置，没有唯一可核实的合约杠杆")
    if not configured and not observed:
        if checked["estimate_at_max"]:
            return dict(checked,leverage={**rules["leverage"],symbol:None},
                        product_max_leverage=maximum_leverage(limits),
                        leverage_source="按合约及风险档位最高倍数估算，成交后核实")
        require(run is None and conservative_margin is True,
                context+"没有唯一可核实的合约杠杆，未返回新仓设置且该币种无预设")
        require(isinstance(limits,dict),"杠杆未知且合约规格缺失")
        minimum=check_leverage(limits.get("min_leverage"),limits)
        # Only a margin divisor. Never use it as the expected fill leverage.
        return dict(checked,leverage={**rules["leverage"],symbol:None},margin_leverage=minimum,
                    leverage_source="新仓杠杆未知，按合约最低倍数估算保证金，成交后核实")
    if configured and observed:
        actual=next(iter(observed))
        require(configured==actual,
                f"{context}持仓杠杆与预设不一致，交易所 {dec(actual)} 倍，预设 {configured} 倍")
    lev=configured or next(iter(observed))
    require(int(lev)==lev and lev>=1,"合约杠杆无效")
    source="本分仓实际杠杆" if run else "交易所空仓方向设置" if observed else "B 群合约预设"
    return dict(checked,leverage={**rules["leverage"],symbol:int(lev)},leverage_source=source)


def filled_leverage(run,pos,info,tiers,gross):
    """Validate the first reported leverage against this fill and both risk snapshots."""
    b=run["body"]
    symbol=b["symbol"]
    require(info.get("symbol")==symbol,"成交后合约规格不符")
    require(pos.get("symbol")==symbol and pos.get("pz_link_id")==run.get("pz_link_id")
            and run.get("pz_link_id") and pos.get("position_idx")==b["position_idx"]
            and pos.get("side")==b["side"] and positive(pos.get("size"))==positive(run["filled"]),
            "新分仓归属或数量不符，禁止采用其他仓位杠杆")
    require(pos.get("leverage") not in (None,""),"成交后未返回本分仓实际杠杆")
    actual=check_leverage(pos["leverage"],info["leverage_filter"])
    if not run.get("estimate_at_max"):
        require(actual>=positive(run["margin_leverage"]),"实际杠杆低于首仓保证金估算倍数")
    require(number(pos.get("liq_price") or 0)>0,"成交后未核实有效强平价")
    value=positive(pos.get("entry_price"))*positive(pos["size"])
    if pos.get("position_value") not in (None,""):
        value=max(value,positive(pos["position_value"]))
    eligible=[t for t in tiers if t.get("symbol")==symbol and positive(t["limit"])>=value]
    require(eligible,"成交后本分仓超出合约风险限额")
    combined=[t for t in eligible if positive(t["limit"])>=gross]
    require(combined,"成交后合约总敞口超出风险限额")
    tier=min(combined,key=lambda t:positive(t["limit"]))
    cap=min(positive(run["entry_leverage_cap"]),positive(tier["max_leverage"]))
    if pos.get("risk_id") not in (None,""):
        matched=[t for t in eligible if str(t.get("id"))==str(pos["risk_id"])]
        require(len(matched)==1,"未核实本分仓实际风险档位")
        cap=min(cap,positive(matched[0]["max_leverage"]))
    require(actual<=cap,"成交后实际杠杆超出风险档位")
    return actual


def size(f,rules,wallet,info,risks,ticker,*,run=None,qty_cap=None,estimate_cap=None,planned=None,
         keep_reference_limit=False,follow_multiplier=1):
    symbol=f["contract_candidate"]
    require(symbol==info["symbol"]==ticker["symbol"] and symbol in rules["leverage"],"波段合约规格不符")
    leverage=rules["leverage"][symbol]
    lf=info["leverage_filter"]
    use_max=rules.get("estimate_at_max") is True and run is None
    if use_max:
        if leverage is not None:
            check_leverage(leverage,lf)
    elif leverage is None:
        require(run is None and rules.get("margin_leverage")==positive(lf.get("min_leverage")),
                "缺少首仓保守估算依据或合约最低杠杆已变化")
        divisor=check_leverage(rules["margin_leverage"],lf)
    else:
        divisor=check_leverage(leverage,lf)
    sign=1 if f["direction"]=="LONG" else -1
    limit=f["entry_type"]=="LIMIT" and run is None
    bid,ask=positive(ticker['bid_price']),positive(ticker['ask_price'])
    require(bid<=ask,"报价交叉")
    quote=ask if sign==1 else bid
    last,mark=positive(ticker["last_price"]),positive(ticker["mark_price"])
    sl=positive(f["stop_loss"])
    ref=positive(f["reference_entry"])
    # Both snapshots use the original signal price. Once a marked order has
    # exceeded the adverse threshold it can only be submitted at that limit.
    excessive=any((v-ref)*sign>ref*D(".005") for v in (quote,last))
    reference_limit=(run is None and f["entry_type"]=="MARKET"
                     and f.get("disclaimer_plan") is True and rules.get("disclaimer_plan") is True
                     and (excessive or keep_reference_limit))
    require(not keep_reference_limit or reference_limit,"原价挂单授权已变化")
    limit=limit or reference_limit
    first,final=exit_prices(f["targets"])
    far=positive(final)
    split=first is not None
    near=positive(first) if split else far
    require(not split or (far-near)*sign>0,"止盈顺序或方向不符")
    add=positive(f["add_entry"]) if f.get("add_entry") else None
    pf=info["price_filter"]
    for v in (far,sl,*([near] if split else []),*([ref] if limit else [])):
        require(positive(pf["min_price"])<=v<=positive(pf["max_price"])
                and v%positive(pf["tick_size"])==0,"委托或保护价格不符合步进")
    for v in (last,mark,quote,ref):
        require((v-sl)*sign>0 and (near-v)*sign>0,"行情或参考价越过止损或首个执行止盈价")
    check_add_price(add,pf,f["direction"],ref,near,sl,last,adding=bool(run),planned=planned)
    if run is not None:
        require(planned is not None and rules.get("manual_add") is True and run.get("leg")==2
                and not run.get("half_done"),"未授权计划补仓或已减仓")
        # Adds belong to the submitted plan, including older 1x strategies.
        submitted=run.get("budget_plan") or run["ai_plan"]
        follow_multiplier=submitted.get("follow_multiplier",1)
        entry,limit=add,planned=="Limit"
        if f.get("dual_entry"):
            require(limit and (quote-add)*sign>0,"第二档须按原价挂限价单，当前报价已触及或越过该价")
    elif limit:
        require(reference_limit or (quote-ref)*sign>0,"限价已可成交，禁止追单")
        entry=ref
    else:
        require(not excessive,"波段市价偏离超过 0.5%")
        entry=quote
    if add and not run:
        require(all((x-add)*sign>0 for x in (quote,last,mark)),"已越过补仓参考价")
    follow_multiplier=validate_multiplier(follow_multiplier)
    capital=positive(rules.get("capital") or wallet[0])
    budget=capital*positive(f["risk_percent"])*follow_multiplier/100
    if run:
        # Keep the initial allocation. Fees or a wallet top-up cannot raise the budget.
        budget=min(budget,positive(submitted["loss_usdt"]))
    if rules.get("loss_cap"):
        budget=min(budget,positive(rules["loss_cap"]))
    require(capital<=positive(wallet[0]),"波段本金超过钱包余额")
    usable=budget*(100-number(rules["reserve_pct"]))/100
    lot=info["lot_size_filter"]
    step=positive(lot["qty_step"])
    min_qty=positive(lot['min_trading_qty'])
    parts=2 if split else 1
    # Scale the sizing increment with the budget to preserve the rounded 1x
    # quantity. Exchange lots, minimums and all submitted caps stay in coins.
    increment=step*parts*follow_multiplier
    distance=abs(entry-sl)
    if run:
        qty=positive(run["filled"])
        require(qty==positive(submitted["add_qty"]),"补仓须等于实际提交的首仓数量")
        require(qty_cap is None or qty<=positive(qty_cap),"超过计划补仓数量")
        loss=positive(rules["current_loss"])+qty*distance
        require(estimate_cap is None or loss<=positive(estimate_cap),"首仓与补仓预计总损失超过原计划")
    else:
        distance+=abs(add-sl) if add else 0
        # Each exit must be a whole number of lots.
        spend=min(usable,positive(estimate_cap)) if estimate_cap is not None else usable
        qty=(spend // (distance*increment))*increment
        if qty_cap is not None:
            qty=min(qty,positive(qty_cap))
        loss=qty*distance
    require(qty>=min_qty*parts and not qty%increment and qty<=positive(lot['max_trading_qty']),
            "数量无法按步长与最小数量精确分成两半" if split else "单档止盈数量不符合合约步长或数量限制")
    require(loss<=usable,"首仓与补仓预计总损失超过风险预算")
    notional=entry*qty
    total=notional+(positive(rules["current_notional"]) if run else qty*add if add else D(0))
    tiers=[t for t in risks if t["symbol"]==symbol and positive(t["limit"])>=total]
    require(tiers,"超过合约风险限额")
    tier=min(tiers,key=lambda t:positive(t["limit"]))
    mm=(total+sl*qty*(2 if add else 1))*positive(tier["maintain_margin"])
    if use_max:
        estimate=maximum_margin(lf,tier["max_leverage"],notional,total,leverage,wallet[1])
        estimate.update(estimate_at_max=True,margin_limits={k:dec(positive(lf[k])) for k in
                        ("min_leverage","max_leverage","leverage_step")})
    else:
        require(positive(tier['max_leverage'])>=divisor,"超过当前风险档位杠杆")
        margin=max(entry,add or entry)*qty/divisor
        required_margin=margin*(2 if add and not run else 1)
        reason="波段可用余额不足"
        if leverage is None and required_margin>wallet[1]:
            reason+=f"，按合约最低 {divisor} 倍估算需 {dec(required_margin)} USDT 保证金"
        require(required_margin<=wallet[1],reason)
        estimate=dict(margin=dec(margin))
        if leverage is None:
            estimate.update(margin_leverage=divisor,entry_leverage_cap=dec(positive(lf["max_leverage"])))
    require(loss+mm<wallet[1],"波段可用余额不足")
    # A dual entry rests at the second price immediately after the protected
    # first fill. Explicit equal-size add instructions keep their Stop order.
    body=entry_body(symbol,sign==1,qty,far,sl,entry,limit=limit,
                    planned=None if f.get("dual_entry") else planned)
    if reference_limit:
        estimate["reference_limit"]=True
    return dict(body=body,leverage=leverage,leverage_source=rules.get("leverage_source","B 群合约预设"),**estimate,
                follow_multiplier=follow_multiplier,base_qty=dec(qty/follow_multiplier),notional=dec(notional),
                add_qty=dec(qty) if add and not run else None,first_tp=dec(near) if split else None,
                step=dec(step),min_qty=dec(min_qty),
                tick=pf["tick_size"],loss_usdt=dec(budget),usable_loss=dec(usable),leg_loss=dec(qty*abs(entry-sl)),
                maintenance_estimate=dec(mm),stop_loss_estimate=dec(loss),favorable_quote=False)
