"""Independent entry checks. Only the proposed leg and live exchange data are inputs."""
from decimal import Decimal as D

from .easicoin import check_mode, dec, number, positive, position_link, require


def remaining(order):
    qty=positive(order["qty"])
    filled=number(order.get("cum_exec_qty","0"))
    require(0<=filled<=qty,"活动挂单的剩余数量不明")
    if "leaves_qty" in order:
        require(number(order["leaves_qty"])==qty-filled,"委托剩余量与累计成交不一致")
    return qty-filled


def protection_qty(order):
    """An untriggered TP/SL cannot already have executed even one lot."""
    left=remaining(order)
    require(order["order_status"]=="Untriggered" and left==positive(order["qty"]),
            "未触发保护单的累计成交或剩余数量异常")
    return left


def pending_loss(order,mark):
    stop=positive(order["stop_loss"])
    kind=order.get("order_type")
    price=number(order.get("price") or 0)
    trigger=number(order.get("trigger_price") or 0)
    require(kind in ("Market","Limit") and trigger>=0,"账户限额需要核实挂单类型和触发价")
    if kind=="Limit":
        distance=abs(positive(price)-stop)
    elif trigger:
        # Conditional market orders execute at or beyond the trigger. Include
        # the current mark too if the adverse move has already crossed it.
        side=order.get("side")
        require(side in ("Buy","Sell"),"账户限额需要核实条件单方向")
        adverse=max(mark,trigger) if side=="Buy" else min(mark,trigger)
        distance=abs(adverse-stop)
    else:
        require(order.get("order_status")!="Untriggered","条件市价单缺少有效触发价")
        distance=abs(mark-stop)
    return remaining(order)*distance


def live_loss(client,symbol,positions,orders,mark):
    """Only for an explicitly configured account loss ceiling. No historical plans."""
    stops={}
    loss=D(0)
    for o in orders:
        if o.get("reduce_only") is True:
            if o.get("stop_order_type") in ("StopLoss","PartialStopLoss"):
                row=client.linked_order(symbol,o)
                if row["order_status"]=="Untriggered":
                    stops.setdefault(position_link(row["pz_link_id"]),[]).append(row)
        else:
            require(o.get("reduce_only") is False and o.get("stop_loss"),"账户限额需要核实挂单止损")
            loss+=pending_loss(o,mark)
    for p in positions:
        if not number(p["size"]):
            continue
        qty=positive(p["size"])
        entry=positive(p["entry_price"])
        side=p["side"]
        levels=stops.get(p["pz_link_id"],[])
        require(side in ("Buy","Sell") and sum(protection_qty(o) for o in levels)==qty
                and all(o["position_idx"]==p["position_idx"] and o["side"]==("Sell" if side=="Buy" else "Buy") for o in levels),
                "账户限额需要核实持仓止损覆盖")
        sign=1 if side=="Buy" else -1
        loss+=sum(remaining(o)*max(D(0),(entry-positive(o["trigger_price"]))*sign) for o in levels)
    return loss


def maximum_leverage(limits,*caps):
    """Greatest whole multiple allowed by the product lattice and every applicable tier."""
    require(isinstance(limits,dict),"合约杠杆规格缺失")
    low=positive(limits.get("min_leverage"))
    high=positive(limits.get("max_leverage"))
    step=positive(limits.get("leverage_step"))
    ceiling=min([high]+[positive(v) for v in caps])
    require(1<=low<=ceiling and int(low)==low,"没有符合合约和风险档位的整数杠杆")
    # For a reduced step p/q, successive integer settings from an integer
    # minimum differ by p. This also handles e.g. 0.5 and 2.5 exactly.
    stride=step.as_integer_ratio()[0]
    return int(low)+((int(ceiling)-int(low))//stride)*stride


def maximum_margin(limits,cap,notional,proposed,known,available):
    """Infer margin from fixed coin quantities. Never size a position from this estimate."""
    lev=maximum_leverage(limits,cap)
    require(proposed<=available*lev,
            f"可用余额不足，按最高可用 {lev} 倍估算整单需 {dec(proposed/lev)} USDT 保证金")
    if known is not None:
        require(positive(known)<=lev,"已知杠杆超过当前合约或风险档位上限")
        require(proposed<=available*known,"按已知杠杆核算整单保证金，可用余额不足")
    return dict(margin_leverage=lev,margin=dec(notional/lev),margin_required=dec(proposed/lev))


def live_exposure(symbol,positions,orders,mark):
    """Use the same contract-wide value for preflight and a newly filled split."""
    existing=set()
    gross=D(0)
    for p in positions:
        if not number(p["size"]):
            continue
        link=position_link(p["pz_link_id"])
        require(p["symbol"]==symbol and link not in existing,"合约仓位快照不一致")
        existing.add(link)
        gross+=positive(p["size"])*max(mark,number(p.get("entry_price") or 0))
    for o in orders:
        if o.get("pz_link_id"):
            existing.add(position_link(o["pz_link_id"]))
        if o.get("reduce_only") is True:
            continue
        require(o.get("symbol")==symbol and o.get("reduce_only") is False and o.get("qty"),
                "无法核实活动挂单的合约敞口")
        gross+=remaining(o)*max(mark,number(o.get("price") or 0),number(o.get("trigger_price") or 0))
    return existing,gross


def check_entry(client,order,positions,ticker,tiers,available,*,add_price=None,
                adding=False,total_loss=None,other_symbols=()):
    """Check current contract tier and remember IDs a new receipt must never adopt."""
    symbol=order["body"]["symbol"]
    mark=positive(ticker["mark_price"])
    orders=client.active(symbol)
    if positions is None:
        # Legacy single-strategy A preview/entry has no position lookup.
        require(not orders,"该合约已有挂单或条件单")
        order["leverage_source"]="本地估算，待成交后复核"
        return
    check_mode(positions)
    # B verified its specific direction setting or the actual add target in
    # swing_policy.with_leverage. A keeps its same-direction conflict check.
    if "first_tp" not in order:
        idx=order["body"]["position_idx"]
        order["leverage_source"]="本地估算，交易所未返回"
        for p in positions:
            if p["position_idx"]!=idx or p.get("leverage") in (None,""):
                continue
            actual=positive(p["leverage"])
            planned=positive(order["leverage"])
            side="多" if idx==1 else "空"
            require(actual==planned,
                    f"{symbol} {side}单杠杆与计划不符，交易所 {dec(actual)} 倍，计划 {dec(planned)} 倍，未提交委托")
            order["leverage_source"]="交易所同方向已核实"
    existing,gross=live_exposure(symbol,positions,orders,mark)
    if not adding:
        order["existing"]=sorted(existing)
    proposed=positive(order["notional"])
    if order.get("add_qty"):
        proposed+=positive(order["add_qty"])*positive(add_price)
    eligible=[t for t in tiers if t["symbol"]==symbol and positive(t["limit"])>=gross+proposed]
    require(eligible,"合约总敞口超出风险档位")
    tier=min(eligible,key=lambda t:positive(t["limit"]))
    cap=positive(tier["max_leverage"])
    if order.get("estimate_at_max"):
        require(not adding and "first_tp" in order,"最高倍数估算仅适用于波段首仓")
        # Re-price after incorporating every open split and working entry.
        # Keep a second cap for the first fill alone. A planned add might
        # cross a tier and must never inhibit protection of the first fill.
        first=positive(order["notional"])
        first_tier=min((t for t in tiers if t["symbol"]==symbol and positive(t["limit"])>=gross+first),
                       key=lambda t:positive(t["limit"]))
        limits=order["margin_limits"]
        order.update(maximum_margin(limits,min(cap,positive(order["margin_leverage"])),
                                    first,proposed,order["leverage"],available))
        order["entry_leverage_cap"]=dec(min(positive(first_tier["max_leverage"]),positive(limits["max_leverage"])))
    elif order["leverage"] is None:
        require("first_tp" in order and not adding and positive(order.get("margin_leverage"))<=cap,
                "合约总敞口超出保守估算可用的杠杆档位")
        # Also enforce this combined-exposure cap on the actual split after fill.
        order["entry_leverage_cap"]=dec(min(cap,positive(order["entry_leverage_cap"])))
    else:
        require(order["leverage"]<=cap,"合约总敞口超出风险档位杠杆")
    maintenance=max(positive(order["maintenance_estimate"]),proposed*positive(tier["maintain_margin"]))
    require(maintenance+positive(order["stop_loss_estimate"])<available,"可用余额不足以覆盖本次风险")
    if total_loss:
        # Existing first legs are already in the snapshot when adding.
        loss=positive(order["leg_loss"] if adding and "leg_loss" in order else order["stop_loss_estimate"])
        loss+=live_loss(client,symbol,positions,orders,mark)
        for sym in other_symbols:
            if sym!=symbol:
                loss+=live_loss(client,sym,client.positions(sym),client.active(sym),
                                positive(client.ticker(sym)["mark_price"]))
        require(loss<=positive(total_loss),"账户累计止损预算超限")
