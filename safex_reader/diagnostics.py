"""Panel-only observations. No trading decision consumes these values."""
import re
import time
from decimal import Decimal as D

from . import swing_policy
from .easicoin import DEFAULT_LEVERAGE, Blocked, check_mode, dec, number, positive, require
from .entry_limits import protection_qty, maximum_leverage
from .ledger import group
from .source import PEER, SWING


def _direction(peer, rules, symbol, idx, rows, limits, *, conservative_margin=False,estimate_at_max=False):
    label="多" if idx==1 else "空"
    side=[r for r in rows if r["position_idx"]==idx and r["symbol"]==symbol]
    other=sum(number(r["size"])>0 for r in side)
    try:
        if peer==SWING:
            f=dict(contract_candidate=symbol,direction="LONG" if idx==1 else "SHORT")
            checked=swing_policy.with_leverage(f,rules,rows,limits=limits,conservative_margin=conservative_margin,
                                                estimate_at_max=estimate_at_max)
            leverage=checked["leverage"][symbol]
            source=checked["leverage_source"]
            if estimate_at_max:
                if leverage is not None:
                    swing_policy.check_leverage(leverage,limits)
                return dict(side=label,other=other,leverage=leverage,source=source,
                            product_max_leverage=maximum_leverage(limits))
            if leverage is None:
                return dict(side=label,other=other,leverage=None,margin_leverage=checked["margin_leverage"],source=source)
        else:
            require(symbol in rules["symbols"],"不在 A 群允许名单")
            leverage=DEFAULT_LEVERAGE
            reported=[r for r in side if r.get("leverage") not in (None,"")]
            require(all(positive(r["leverage"])==leverage for r in reported),"同向杠杆与 A 群规则冲突")
            source="本地估算，待成交后核实"
            if any(not number(r["size"]) and not r.get("pz_link_id") for r in reported):
                source="空仓方向设置与估算一致"
        low=positive(limits["min_leverage"])
        require(low<=leverage<=positive(limits["max_leverage"])
                and (D(leverage)-low)%positive(limits["leverage_step"])==0,"合约不支持该杠杆")
        return dict(side=label,other=other,leverage=leverage,source=source)
    except Blocked as exc:
        return dict(side=label,other=other,blocked=str(exc))


def probe(engine,symbol):
    """A deliberate single-symbol probe, never a dry-run authorization."""
    require(isinstance(symbol,str) and re.fullmatch("[A-Z0-9]{1,20}USDT",symbol),"请填写一个 USDT 合约")
    require(engine.probe_lock.acquire(blocking=False),"正在核对合约，请稍后再试")
    try:
        with engine.guard:
            x=engine.client
            require(x,"请先连接账户")
        # Use the existing REST limiter, without holding the trading guard.
        require(not engine.pending_protection(),"保护正在核对，稍后再查")
        info=getattr(x,"fresh_instrument",x.instrument)(symbol)
        require(info["symbol"]==symbol,"合约参数不匹配")
        require(not engine.pending_protection(),"保护正在核对，稍后再查")
        rows=x.positions(symbol)
        check_mode(rows)
        require(not engine.pending_protection(),"保护正在核对，稍后再查")
        _,available=x.wallet()
        groups=[]
        with engine.guard:
            require(engine.client is x,"交易账户已变化，请重新查询")
            for peer in (PEER,SWING):
                arm=engine.arm_for(peer)
                rules=arm["rules"] if arm else (engine.swing_rules if peer==SWING else engine.signal_rules)
                issues=[]
                if not arm:
                    issues.append("实盘未开启")
                if not engine.source.ready(peer):
                    issues.append("采集未就绪")
                if not engine.ai.ready(peer):
                    issues.append("AI 未就绪")
                if engine.account_problem or engine.group_issue(peer):
                    issues.append("账户或本群授权待核对")
                if available<=0:
                    issues.append("可用资金不足")
                if not rules:
                    issues.append("无已保存规则")
                sides=[_direction(peer,rules,symbol,idx,rows,info["leverage_filter"],
                                  conservative_margin=bool(arm and arm.get("conservative_margin")),
                                  estimate_at_max=bool(arm and arm.get("estimate_at_max")))
                       for idx in (1,2)] if rules else []
                groups.append(dict(group="A" if peer==PEER else "B",issues=issues,sides=sides))
        return dict(symbol=symbol,ts=int(time.time()),available=dec(available),groups=groups,
                    margin="已返回全仓记录" if rows else "未返回方向仓位，全仓设置尚无法核实")
    finally:
        engine.probe_lock.release()


def coverage(run,positions,orders):
    """Sum only identifiable, untriggered, reduce-only children for this position."""
    out=dict(ts=int(time.time()),valid=False)
    if len(positions)!=1:
        return out
    try:
        p=positions[0]
        b=run["body"]
        idx=b["position_idx"]
        require(p.get("pz_link_id")==run["pz_link_id"] and p["symbol"]==b["symbol"]
                and p["side"]==b["side"] and p["position_idx"]==idx,"仓位归属异常")
        size=positive(p["size"])
        out.update(size=dec(size),leverage=dec(positive(p["leverage"])))
        entry=positive(p["entry_price"]) if p.get("entry_price") else None
        if entry:
            out["entry"]=dec(entry)
        tp=sl=loss=D(0)
        seen=set()
        for o in orders:
            kind=o["stop_order_type"]
            require(o["order_id"] and o["order_id"] not in seen and o["symbol"]==b["symbol"]
                    and o["position_idx"]==idx and o["pz_link_id"]==run["pz_link_id"]
                    and o["side"]==("Sell" if idx==1 else "Buy")
                    and o["reduce_only"] is True and o["trigger_by"]=="LastPrice","保护归属异常")
            seen.add(o["order_id"])
            qty=protection_qty(o)
            price=positive(o["trigger_price"])
            if kind in ("StopLoss","PartialStopLoss"):
                sl+=qty
                if entry:
                    loss+=qty*max(D(0),(entry-price)*(1 if idx==1 else -1))
            elif kind in ("TakeProfit","PartialTakeProfit"):
                tp+=qty
            else:
                return out
        out.update(tp=dec(tp),sl=dec(sl),valid=True,shortfall=tp!=size or sl!=size)
        if sl==size and entry:
            out["stop_loss_estimate"]=dec(loss)
    except (Blocked,KeyError,TypeError,ValueError,ArithmeticError):
        # Malformed observations must not replace the executor's strict validation.
        pass
    return out


def mark_progress(run,state,now):
    """Persist local observation times alongside existing ledger transitions."""
    if state=="提交中":
        run["timing"]={"submitted":now}
    if "timing" not in run:
        return
    t=dict(run["timing"])
    if run.get("max_exec_qty") and "fill" not in t:
        t["fill"]=now
    if state=="持仓中" and not run.get("unresolved_child") and "fill" in t:
        t.setdefault("protected",now)
    if run.get("half_done") and "half" in t:
        t.setdefault("breakeven",now)
    run["timing"]=t


def public_run(run):
    view=dict(run)
    for key in ("add_plan","last_add"):
        if run.get(key):
            view[key]={k:v for k,v in run[key].items()
                       if k not in ("key_id","estimate","prior_children")}
    return view


def display(run,arm,observation):
    peer=group(run)
    if run.get("manual") or run.get("review") or not arm:
        followup="当前不接受群内跟进"
    elif peer==SWING:
        followup="限授权发布者，须唯一定位分仓"
    elif run["event"].get("sender_id") or run["event"].get("publisher_id"):
        followup="限同一发布者，须回复原单或明确策略号"
    else:
        mode=arm["rules"].get("anonymous_followups","deny")
        followup={"reply":"匿名原单，仅接受同群匿名精确回复",
                  "unique":"匿名原单，允许匿名精确回复或唯一策略号"}.get(mode,"原单无可核实作者，群内跟进已禁用")
    return dict(public_run(run),peer=peer,observation=observation,followup=followup)
