"""Single-account ledger. One strategy owns an order or position for its entire lifetime."""
import json
import re
import sqlite3
import time

from .easicoin import Blocked, RemoteError, require, number, positive, dec, position_link, order_link, check_mode
from .entry_limits import remaining
from .source import PEER, SWING

PROTECTIONS = {"TakeProfit","PartialTakeProfit","StopLoss","PartialStopLoss"}
ADD_TERMINAL = {"Filled","Cancelled","Deactivated","Rejected"}
ADD_PENDING = {
    "Untriggered":"补仓计划已挂，等待触发", "New":"计划已触发，限价单等待成交",
    "Triggered":"等待补仓触发回读", "Active":"等待核实触发后的活动委托",
    "Created":"计划委托创建中", "PendingCancel":"补仓撤单待回读",
    "PartiallyFilled":"补仓部分成交，等待撤余量",
}


def verify_pending(run,row):
    """Verify the original order, including any optional parameters echoed."""
    b=run["body"]
    require(row and all(row.get(k)==b[k] for k in ("symbol","side","position_idx","order_type","order_link_id"))
            and row.get("reduce_only") is False and number(row.get("qty"))==positive(b["qty"])
            and row.get("order_id") and (not run.get("order_id") or row["order_id"]==run["order_id"]),
            "订单回读与原始委托不匹配")
    if row.get("pz_link_id"):
        link=position_link(row["pz_link_id"])
        require(not run.get("pz_link_id") or run["pz_link_id"]==link,"委托分仓编号与回执冲突")
        require(link not in run.get("existing",[]),"分仓已有其他归属")
    for key,label in (("price","限价"),("stop_loss","止损"),("take_profit","止盈")):
        if key in b and key in row:
            require(number(row[key])==positive(b[key]),"订单回读与原始委托不匹配 · "+label+"已变化")
    for key in ("tp_trigger_by","sl_trigger_by","time_in_force"):
        if key in b and key in row:
            require(row[key]==b[key],"订单回读与原始委托不匹配 · 触发方式或有效期已变化")
    if row.get("order_status") in ("Created","New","PartiallyFilled","PendingCancel"):
        remaining(row)


def triggered_plan(plan,row):
    """Only planned_order's verified Active-parent pair may change the order ID."""
    parent=row.get("_plan_parent_id")
    if not parent:
        return plan
    require(plan["body"].get("stop_order_type")=="Stop" and
            parent!=row.get("order_id") and plan.get("order_id") in (None,parent,row.get("order_id"))
            and plan.get("parent_id",parent)==parent,"触发前后委托号不符")
    return dict(plan,parent_id=parent,order_id=row["order_id"])


def verify_second_limit(run,b):
    """A B dual entry has a single ordinary order, with no conditional parent."""
    require(group(run)==SWING and run["fields"].get("dual_entry") is True
            and b.get("order_link_id")=="sw"+run["id"]+"2" and b.get("reduce_only",False) is False
            and b.get("order_type")=="Limit" and b.get("time_in_force")=="GoodTillCancel"
            and not any(k in b for k in ("trigger_price","trigger_by","trigger_direction","stop_order_type"))
            and positive(b.get("price"))==positive(run["fields"]["add_entry"])
            and positive(b.get("qty"))==positive(run["budget_plan"]["add_qty"])
            and all(b.get(k)==run["budget_plan"]["body"][k] for k in
                    ("symbol","side","position_idx","take_profit","stop_loss","tp_trigger_by","sl_trigger_by")),
            "第二档限价单与原分仓计划不符")


def verify_add_order(run,row):
    """Match an ordinary limit, a conditional add or its child to the original split."""
    plan=run["add_plan"]
    b=plan["body"]
    pz=position_link(run.get("pz_link_id"))
    require(b.get("pz_link_id")==pz and order_link(b.get("order_link_id"))
            and all(b.get(k)==run["body"][k] for k in ("symbol","position_idx","side"))
            and b.get("order_type") in ("Limit","Market") and b.get("reduce_only",False) is False,
            "补仓计划与原分仓或触发条件不符")
    require(row and row.get("pz_link_id")==pz and type(row.get("position_idx")) is int
            and isinstance(row.get("order_id"),str) and row["order_id"].strip()==row["order_id"],
            "补仓计划回读缺少有效委托号或分仓归属")
    verify_pending(dict(run,body=b,order_id=plan.get("order_id")),row)
    state=row.get("order_status")
    if run.get("fields",{}).get("dual_entry"):
        verify_second_limit(run,b)
        require(not plan.get("parent_id") and not row.get("_plan_parent_id")
                and state in ("New","Created","PartiallyFilled","PendingCancel","Cancelled","Rejected","Filled")
                and positive(row.get("price"))==positive(b["price"])
                and row.get("stop_order_type") in (None,"","UNKNOWN")
                and row.get("trigger_by") in (None,"","UNKNOWN")
                and row.get("trigger_direction") in (None,"","UNKNOWN",0,"0")
                and not number(row.get("trigger_price") or "0"),"第二档限价单回读不符")
    else:
        _verify_conditional(plan,row,state)
    qty=positive(b["qty"])
    filled=number(row.get("cum_exec_qty"))
    require(0<=number(plan.get("max_exec_qty",0))<=filled<=qty,"补仓累计成交异常或回退")
    require(state in ADD_TERMINAL or state in ADD_PENDING,"补仓计划状态未知")
    require((state!="Filled" or filled==qty) and (state!="PartiallyFilled" or 0<filled<qty)
            and (state not in ("Untriggered","Rejected","Deactivated") or not filled),
            "补仓计划成交状态与数量不符")
    if state=="Untriggered":
        remaining(row)
    return row


def _verify_conditional(plan,row,state):
    b=plan["body"]
    require(b.get("stop_order_type")=="Stop" and b.get("trigger_by")=="LastPrice",
            "补仓计划与原分仓或触发条件不符")
    trigger=positive(b.get("trigger_price"))
    if b["order_type"]=="Limit":
        require(positive(b.get("price"))==trigger,"补仓限价与触发价不符")
    # Triggered orders and historical records may omit conditional fields.
    # Before triggering, absence cannot establish a live conditional order.
    waiting=state=="Untriggered"
    child=plan.get("parent_id")
    if child:
        require(state in ("New","Created","PartiallyFilled","PendingCancel","Cancelled","Rejected","Filled"),
                "补仓计划触发后状态异常")
    def echoed(key):
        # A verified ordinary child may use empty sentinels for parent-only fields.
        return key in row and not (child and row[key] in (None,"","UNKNOWN"))
    for key in ("stop_order_type","trigger_by"):
        if waiting or echoed(key):
            require(row.get(key)==b[key],"补仓计划触发方式不符")
    if waiting or echoed("trigger_price"):
        value=number(row.get("trigger_price"))
        require(value==trigger or (child and not value),"补仓计划触发价不符")
    if echoed("trigger_direction"):
        require(str(row["trigger_direction"])==("2" if b["side"]=="Buy" else "1"),
                "补仓计划触发方向不符")


# Descriptions on the public status path come exclusively from local labels.
# A save() detail may contain an exception, a prior message, or exchange data.
STEP_NOTES = {
    "提交中": "已登记委托意图", "查单中": "按原委托号回读",
    "等待成交": "等待交易所成交", "撤单中": "等待撤单回读",
    "未成交": "已确认未成交", "核对保护": "核对持仓及止盈止损覆盖",
    "调整保护": "分批保护等待回读", "调整止损": "止损调整等待回读",
    "持仓中": "持仓状态已更新", "核对减仓": "等待减仓成交",
    "平仓中": "等待平仓成交回读", "确认结束": "核对余仓及残留委托",
    "已结束": "已核对本仓归零和残留委托", "已解除": "已核对并解除告警",
    "拦截": "提交前核验未通过", "人工核对": "该策略暂停，需核对交易所",
}

STEP_MARKERS = (
    "第二档限价单已挂，等待成交",
    *ADD_PENDING.values(), "已记录补仓计划，等待回执", "补仓回执未知", "补仓计划已提交",
    "未挂计划，已停补", "补仓终态待核实", "正在撤销补仓计划", "撤补仓回执未知",
    "补仓计划已结束，无成交", "计划补仓成交", "补仓计划暂未查到", "补仓计划回读超时",
    "补仓撤单结果未知", "补仓计划可能仍在交易所", "正在复核补仓触发状态", "计划委托状态已核实",
    "提交结果未知", "回执未知", "仅按原委托号核实，不重发", "已收到订单编号",
    "等待交易所同步订单", "订单回读超时", "订单回读与原始委托不匹配",
    "撤销未成交余量", "等待仓单同步", "保护单无法核实归属",
    "止损覆盖不符", "止盈覆盖不符", "存在其他挂单或保护单不匹配",
    "分档止盈创建结果未知，止盈可能只覆盖半仓", "保本止损调整结果未知",
    "已核实止盈止损覆盖", "等待倒数第二档止盈回读",
    "两档各 50% 止盈与全量止损已核实", "单档止盈和止损均已覆盖",
    "余仓成本保护和最终止盈已核实", "已取消补仓", "已按信号停用补仓",
    "重启后已按原分仓核实持仓及止盈止损", "原分仓恢复失败", "已停止单笔保护管理",
)


def step_identifier(value):
    if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", value):
        return value
    return None


def record_step(db, run, done):
    state = run["state"]
    detail = run["detail"] if isinstance(run.get("detail"), str) else ""
    note = next((label for label in STEP_MARKERS if label in detail),
                STEP_NOTES.get(state, "策略状态已更新"))
    code = run.get("submit_error_code") if state in ("查单中", "未成交", "人工核对") else None
    # Preserve only the numeric error from the client's fixed ExchangeError format.
    match = re.search(r"EasiCoin 错误码 (-?[0-9]{1,10})(?![0-9])", detail)
    if match:
        code = int(match[1])
    if type(code) is not int or not -(1 << 63) <= code < 1 << 63:
        code = None
    filled = run.get("filled")
    if state in ("等待成交", "撤单中", "人工核对"):
        filled = run.get("readback_filled", filled)
    filled = str(filled) if re.fullmatch(r"[0-9]{1,24}(?:\.[0-9]{1,24})?", str(filled)) else None
    mid = str(run.get("event", {}).get("message_id"))
    db.execute("""INSERT INTO strategy_steps
        (ts_ms,run_id,version,peer,mid,symbol,leg,state,detail,filled,pz_link_id,order_id,error_code,done)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (time.time_ns() // 1_000_000, run["id"], run["version"], group(run),
         mid if re.fullmatch(r"[0-9]{1,19}", mid) else None,
         step_identifier(run["body"].get("symbol")), run.get("leg") if run.get("leg") in (1, 2) else None,
         state if state in STEP_NOTES else "其他", note, filled,
         step_identifier(run.get("pz_link_id")), step_identifier(run.get("exit_id") or run.get("order_id")),
         code, int(done)))


def group(run):
    return run.get("event",{}).get("peer_id",PEER)


def migrate(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS strategy_runs(
            id TEXT PRIMARY KEY, peer TEXT NOT NULL, rev INTEGER NOT NULL, active INTEGER NOT NULL,
            value TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS running ON strategy_runs(active,peer);
        CREATE TABLE IF NOT EXISTS strategy_steps(
            seq INTEGER PRIMARY KEY AUTOINCREMENT, ts_ms INTEGER NOT NULL,
            run_id TEXT NOT NULL, version INTEGER NOT NULL, peer TEXT NOT NULL, mid TEXT,
            symbol TEXT, leg INTEGER, state TEXT NOT NULL, detail TEXT NOT NULL,
            filled TEXT, pz_link_id TEXT, order_id TEXT, error_code INTEGER, done INTEGER NOT NULL,
            UNIQUE(run_id,version));
        CREATE INDEX IF NOT EXISTS steps_by_peer ON strategy_steps(peer,seq);
        CREATE TABLE IF NOT EXISTS owners(
            kind TEXT NOT NULL, token TEXT NOT NULL, run_id TEXT NOT NULL, role TEXT NOT NULL,
            PRIMARY KEY(kind,token));
        CREATE UNIQUE INDEX IF NOT EXISTS one_position ON owners(run_id) WHERE kind='pz';
        CREATE TABLE IF NOT EXISTS acted(
            event TEXT PRIMARY KEY, run_id TEXT NOT NULL, action TEXT NOT NULL, ts INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS group_state(
            peer TEXT PRIMARY KEY, authorization TEXT);
        CREATE INDEX IF NOT EXISTS group_events ON events(account_id,peer_id,seq);
    """)
    for table in ("decisions","ai_history"):
        cols = {c[1] for c in db.execute("PRAGMA table_info("+table+")")}
        if cols and "peer" not in cols:
            db.execute("ALTER TABLE "+table+" ADD COLUMN peer TEXT NOT NULL DEFAULT '"+PEER+"'")
    old=db.execute("SELECT value FROM current_run WHERE id=1").fetchone()
    if old:
        run=json.loads(old[0])
        require(group(run)==PEER, "旧策略来源异常")
        run.update(version=1,can_add=False,review=True)
        db.execute("INSERT INTO strategy_runs VALUES(?,?,1,1,?)",(run['id'],PEER,json.dumps(run)))
        claim_run(db,run)
        db.execute("DELETE FROM current_run WHERE id=1")
    return {r[0]:json.loads(r[1]) for r in db.execute("SELECT id,value FROM strategy_runs WHERE active=1")}


def claim(db,run,kind,token,role):
    if token is None:
        return
    require(isinstance(token,str) and token and token.strip()==token,"交易所编号无效")
    owner=db.execute("SELECT run_id,role FROM owners WHERE kind=? AND token=?",(kind,token)).fetchone()
    if owner:
        require(tuple(owner)==(run["id"],role),"仓位或委托编号归属冲突")
    else:
        try:
            db.execute("INSERT INTO owners VALUES(?,?,?,?)",(kind,token,run["id"],role))
        except sqlite3.IntegrityError:
            raise Blocked("禁止更换已绑定的分仓编号") from None


def claim_run(db,run):
    claim(db,run,'pz',run.get("pz_link_id"),"position")
    role="add" if run.get('leg')==2 else "entry"
    claim(db,run,'link',run['body'].get('order_link_id'),role)
    claim(db,run,'order',run.get("order_id"),role)
    plan=run.get("add_plan")
    if plan:
        require(plan["body"].get("pz_link_id")==position_link(run.get("pz_link_id")),
                "补仓计划未绑定原分仓")
        claim(db,run,'link',order_link(plan['body'].get('order_link_id')),"add")
        claim(db,run,'order',plan.get('parent_id'),"add")
        claim(db,run,'order',plan.get('order_id'),"add")
    if run.get("exit_body"):
        claim(db,run,'link',run['exit_body']['order_link_id'],"exit")
        claim(db,run,'order',run.get('exit_id'),"exit")


class Portfolio:
    def recent_steps(self, limit=30):
        """Newest committed transitions first, including finished strategies."""
        require(type(limit) is int and 0 <= limit <= 200, "策略记录条数应为 0–200")
        with self.store.lock:
            rows = self.db.execute("""SELECT seq,ts_ms,run_id,version,peer,mid,symbol,leg,
                        state,detail,filled,pz_link_id,order_id,error_code,done
                FROM strategy_steps ORDER BY seq DESC LIMIT ?""", (limit,))
            return [dict(row, done=bool(row["done"])) for row in rows]

    @property
    def run(self):
        # Backwards-compatible status view. Trading code must use an explicit strategy.
        return next(iter(self.runs.values()),None)

    @property
    def live(self):
        return bool(self.armed or self.swing_arm)

    def arm_for(self,peer):
        return self.swing_arm if peer==SWING else self.armed if peer==PEER else None

    def runs_for(self,peer):
        return [r for r in self.runs.values() if group(r)==peer]

    def save(self,run,state,detail,*,done=False):
        rid=run['id']
        version=run.get('version',0)
        updated=dict(run,state=state,detail=detail,version=version+1)
        with self.guard,self.store.lock:
            with self.db:
                if not version:
                    self.db.execute("INSERT INTO strategy_runs VALUES(?,?,?,?,?)",
                                    (rid,group(run),1,int(not done),json.dumps(updated)))
                else:
                    saved=self.db.execute("""UPDATE strategy_runs SET value=?,active=?,rev=rev+1
                        WHERE id=? AND rev=? AND active=1 AND peer=?""",
                        (json.dumps(updated),int(not done),rid,version,group(run)))
                    require(saved.rowcount==1,"策略版本已变化，禁止覆盖")
                # An alert records an observed conflict. Never re-claim an
                # unverified order or position while quarantining that conflict.
                if not (version and updated.get("review")):
                    claim_run(self.db,updated)
                record_step(self.db, updated, done)
                self.db.execute("UPDATE decisions SET status=?,detail=? WHERE id=?",(state,detail,rid))
                if updated.get("intent"):
                    self.db.execute("INSERT INTO writes(ts,id,action,payload) VALUES(?,?,?,?)",
                                    (int(time.time()),rid,state,json.dumps(updated["intent"])))
            run.update(state=state,detail=detail,version=version+1)
            if done:
                self.runs.pop(rid,None)
            else:
                self.runs[rid]=updated
        return updated

    def mark_action(self,event,run,name):
        with self.store.lock,self.db:
            wrote=self.db.execute("INSERT OR IGNORE INTO acted VALUES(?,?,?,?)",
                                  (self.signal_id(event),run["id"],name,int(time.time())))
            require(wrote.rowcount==1,"操作已处理，禁止重复执行")

    def register_children(self,run,orders):
        with self.store.lock,self.db:
            for o in orders:
                require(o.get("pz_link_id")==run["pz_link_id"] and o.get('order_id')
                        and o.get("stop_order_type") in PROTECTIONS,"保护子单缺少有效归属")
                claim(self.db,run,"order",o['order_id'],o['stop_order_type'])

    def linked_add(self,run,row):
        """Never infer the split from the symbol, side or a local plan alone."""
        require(row and row.get("order_id"),"补仓计划委托仍待核实")
        if not row.get("pz_link_id"):
            row=self.client.linked_order(run["body"]["symbol"],row)
        return verify_add_order(run,row)

    def snapshot(self,run,*,observe=None,unfilled=False,plan_rows=None,book=None):
        """Read one owner only. Unrelated positions cannot become action targets."""
        if run.get("manual"):
            return self.manual_snapshot(run)
        symbol=run["body"]["symbol"]
        pz=run.get("pz_link_id")
        if pz:
            position_link(pz)
        rows=self.client.positions(symbol) if book is None else book[0]
        check_mode(rows)
        positions=[p for p in rows if pz and p.get("pz_link_id")==pz and number(p["size"])]
        require(len(positions)<=1,"目标分仓重复")
        idx=run["body"]["position_idx"]
        require(all(p["symbol"]==symbol and p["position_idx"]==idx and
                    p["side"]==run["body"]["side"] for p in positions),"仓位方向与归属不符")
        order_ids={v for v in (run.get("order_id"),run.get("exit_id")) if v}
        links={b["order_link_id"] for b in (run["body"],run.get("exit_body"))
               if b and b.get("order_link_id")}
        plan=run.get("add_plan")
        with self.store.lock:
            owners=dict(self.db.execute("SELECT token,role FROM owners WHERE kind='order' AND run_id=?",
                                        (run["id"],)))
            # A residual order may reappear under its original client ID even
            # after an add was cancelled or became the second leg.
            links.update(r[0] for r in self.db.execute(
                "SELECT token FROM owners WHERE kind='link' AND run_id=?",(run["id"],)))
            if unfilled and not pz:
                # An unexplained new position could be this pending entry.
                # Other independently owned positions are not evidence for it.
                excluded=set(run.get("existing",[]))
                excluded.update(r[0] for r in self.db.execute(
                    "SELECT token FROM owners WHERE kind='pz' AND run_id!=?",(run["id"],)))
                require(not any(number(p["size"]) and p["position_idx"]==idx
                                and p.get("pz_link_id") not in excluded for p in rows),
                        "零成交回报与新增同向分仓冲突")
        orders=[]
        activity=self.client.active(symbol) if book is None else book[1]
        for row in activity:
            oid=row.get("order_id")
            client_id=row.get("order_link_id")
            planned=plan and ((oid and oid==plan.get("order_id")) or
                              (client_id and client_id==plan["body"]["order_link_id"]))
            known=planned or oid in owners or oid in order_ids or client_id in links
            child=row.get("stop_order_type") in PROTECTIONS
            if planned:
                row=self.linked_add(run,row)
            if child and not row.get("pz_link_id") and (known or ((pz or unfilled) and row.get("position_idx")==idx)):
                if not known:
                    with self.store.lock:
                        prior=self.db.execute("SELECT run_id FROM owners WHERE kind='order' AND token=?",
                                              (oid,)).fetchone()
                    if prior and prior[0]!=run["id"]:
                        continue  # A different owner validates its own child.
                try:
                    row=self.client.linked_order(symbol,row)
                except (Blocked,RemoteError):
                    if known or observe is None:
                        raise
                    # Only a fully accounted, previously owned position may
                    # keep being observed. This snapshot grants no writes.
                    observe.append(oid)
                    continue
            link=row.get("pz_link_id")
            if unfilled and not pz and child and row.get("position_idx")==idx:
                require(link in excluded,"零成交回报与未归属同向保护单冲突")
            if not known and not (pz and link==pz):
                continue
            require(oid and row.get("symbol")==symbol and row.get("position_idx")==idx and
                    (not link or link==pz),"目标委托或保护单的分仓归属变化")
            if child:
                require(pz and link==pz,"保护单无法核实归属")
            with self.store.lock:
                owner=self.db.execute("SELECT run_id,role FROM owners WHERE kind='order' AND token=?",
                                      (oid,)).fetchone()
            require(not owner or (owner[0]==run["id"] and (not child or owner[1]==row["stop_order_type"])),
                    "委托编号归属冲突")
            if planned and plan_rows is not None:
                require(not plan_rows and (not owner or owner[1]=="add"),"补仓计划委托重复或归属冲突")
                plan_rows.append(row)
            else:
                orders.append(row)
        if observe:
            require(orders and all(owners.get(o["order_id"])==o.get("stop_order_type") for o in orders),
                    "同向保护单归属待核，无法核实本仓原有保护")
            self.check_protection(run,positions,orders)
        return positions,orders

    def order_fills(self,run,oid):
        """A conflict never authorizes a write, even when trade IDs corroborate it."""
        if not oid or not hasattr(self.client,"fills"):
            return None
        b=run["body"]
        rows=self.client.fills(b["symbol"],oid)
        seen={}
        for f in rows:
            eid=f.get("exec_id")
            require(eid and f.get("order_id")==oid and f.get("exec_type")=="Trade"
                    and all(f.get(k)==b[k] for k in ("symbol","position_idx","side"))
                    and (not run.get("pz_link_id") or f.get("pz_link_id")==run["pz_link_id"]),
                    "成交记录与原委托归属冲突")
            require(eid not in seen or f==seen[eid],"成交编号重复且明细不一致")
            seen[eid]=f
        return sum(positive(f["exec_qty"]) for f in seen.values())

    def confirm_unfilled(self,run):
        """A cancellation cannot erase evidence of an earlier fill."""
        traded=self.order_fills(run,run["order_id"])
        if traded:
            run.update(max_exec_qty=dec(traded),readback_filled=dec(number(run["baseline"])+traded),
                       can_add=False)
            self.save(run,run["state"],"零成交回报与成交明细冲突")
            raise Blocked("零成交回报与成交明细冲突")
        if not number(run["baseline"]):
            positions,orders=self.snapshot(run,unfilled=True)
            require(not positions and not orders,"零成交回报与本仓持仓或活动委托冲突")
            run["zero_fill_confirmed"]=True

    def holding(self,run,*,allow_plan=False):
        plan=run.get("add_plan")
        require(not plan or (allow_plan and not plan.get("cancel_at") and plan.get("status") not in ADD_TERMINAL),
                "补仓计划委托仍待核实或撤销")
        plan_rows=[] if plan else None
        positions,orders=self.snapshot(run,plan_rows=plan_rows)
        if plan_rows is not None:
            require(len(plan_rows)==1 and plan_rows[0]["order_status"] in ("Untriggered","New")
                    and not number(plan_rows[0]["cum_exec_qty"]),"未核实唯一有效的零成交补仓计划")
        pos=self.check_protection(run,positions,orders)
        self.register_children(run,orders)
        return pos,orders

    def verify_flat(self,run):
        plan=run.get("add_plan")
        if plan:
            # No active row alone cannot prove cancellation after a lost receipt.
            if hasattr(self,"plan_account"):
                self.plan_account(plan)
            lookup=getattr(self.client,"planned_order",None) or self.client.order
            row=lookup(run["body"]["symbol"],plan["body"]["order_link_id"])
            require(row,"补仓计划委托仍待核实")
            plan=triggered_plan(plan,row)
            row=self.linked_add(dict(run,add_plan=plan),row)
            require(row["order_status"] in ADD_TERMINAL and
                    (plan.get("status") not in ADD_TERMINAL or plan["status"]==row["order_status"]),
                    "补仓计划终态仍待核实")
            with self.store.lock:
                owners=self.db.execute("SELECT run_id,role FROM owners WHERE kind='order' AND token IN (?,?)",
                                       (row["order_id"],plan.get("parent_id")))
                require(all(tuple(o)==(run["id"],"add") for o in owners),"补仓计划委托归属冲突")
            qty=number(row["cum_exec_qty"])
            traded=self.order_fills(run,row["order_id"])
            require(traded==qty or (traded is None and not qty),"补仓计划成交明细与终态不符")
        unbound=bool(run.get("body",{}).get("order_link_id") and not run.get("pz_link_id"))
        if unbound:
            symbol=run["body"]["symbol"]
            row=self.client.order(symbol,run["body"]["order_link_id"])
            verify_pending(run,row)
            qty=number(row["cum_exec_qty"])
            state=row.get("order_status")
            require(state in ("Filled","Rejected","Cancelled")
                    and max(number(run.get("max_exec_qty",0)),number(run.get("readback_filled",0)))<=qty
                    and qty<=positive(run["body"]["qty"]) and (state!="Rejected" or not qty)
                    and (state!="Filled" or qty==positive(run["body"]["qty"])),"原单成交终态仍待核实")
            if qty:
                # A late history response may finally identify a previously
                # unknown split. Never use it for a write or as a new owner.
                link=position_link(self.client.linked_order(symbol,row).get("pz_link_id"))
                with self.store.lock:
                    conflict=self.db.execute("SELECT 1 FROM owners WHERE kind='pz' AND token=? AND run_id!=?",
                                             (link,run["id"])).fetchone()
                require(not conflict and link not in run.get("existing",[]),"原成交分仓归属冲突")
                run=dict(run,pz_link_id=link)
            traded=self.order_fills(run,row["order_id"])
            require(traded==qty or (traded is None and not qty),"原单成交明细与终态不符")
        positions,orders=self.snapshot(run,unfilled=unbound)
        require(not positions and not orders,"本策略仍有持仓、挂单或保护单")
