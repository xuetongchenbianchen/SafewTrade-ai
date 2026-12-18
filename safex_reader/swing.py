"""B 群的本地证据和只读计划簿。历史、汇总和预告均无执行权限。"""
import hashlib
import json
from decimal import Decimal as D
from .easicoin import require
from .source import SWING

LABELS = dict(unread="未解析",plan="参数单", draft="预告", summary="策略汇总", notice="状态通知",
              reference="图片参考", ignore="说明或闲聊", review="待核对", filtered="敏感或超长",
              breakeven_stop="成本保护", move_stop="移动止损", cancel_entry="撤挂单",
              cancel_add="停止补仓", close_position="全部退出候选", add_now="确认补仓")
ACTIONS = frozenset(("breakeven_stop","move_stop","cancel_entry","cancel_add","close_position","add_now"))


def actor(ev):
    return ev.get("sender_id") or ev.get("publisher_id")


def source(ev):
    fields=("account_id","peer_id","message_id","event_id","sent_at","sender_id",
            "publisher_id","capture_origin","change_hint","edited_at","indirect")
    snapshot={k:ev.get(k) for k in fields}
    for field in ("first_observed_seq","capture_epoch"):
        if field in ev:
            snapshot[field]=ev[field]
    return snapshot


def identity(event):
    return hashlib.sha256("|".join(event[k] for k in ("account_id","peer_id","message_id")).encode()).hexdigest()[:28]


def key(row):
    return row["symbol"],row["direction"],D(row["entry"])


def project(records):
    """Pure replay of the group timeline, independent from exchange state."""
    drafts, plans, updates, summaries, notes = [], [], {}, {}, {}
    for ev,data,origin in records:
        mid, author = ev["message_id"],actor(ev)
        kind = data["kind"]
        notes[mid] = data
        if not author or ev.get("indirect"):
            continue
        if kind=="summary":
            summaries[author]=dict(**data,mid=mid,ts=ev["sent_at"])
        if kind=="draft":
            drafts.append(dict(ev=ev,data=data,origin=origin))
        if kind=="plan":
            plan=dict(**data,id=identity(ev),mid=mid,author=author,ts=ev["sent_at"],
                      status="未核对",source=source(ev),sources=[],issues=[],origin=origin)
            if origin=="legacy":
                # Keep historical reports and the manually authorized trial reproducible.
                # Book.route rejects these archived events as new orders.
                history=[d for d in drafts if d["origin"]=="legacy" and not d.get("used")
                         and actor(d["ev"])==author and 0<=ev["sent_at"]-d["ev"]["sent_at"]<=120
                         and all(d["data"][k]==data[k] for k in ("symbol","direction"))
                         and (not ev.get("reply_to_id") or d["ev"]["message_id"]==ev["reply_to_id"])]
                if len(history)>1 or (ev.get("reply_to_id") and not history):
                    plan["issues"].append("历史预告关联不唯一")
                if len(history)==1:
                    draft=history[0]
                    draft["used"]=True
                    plan["sources"].append(source(draft["ev"]))
                    method=draft["data"]["method"]
                    if method and data["method"] and method!=data["method"]:
                        plan["issues"].append("历史开仓方式冲突")
                    plan["method"]=data["method"] or method
            if ev.get("edited_at") or ev.get("reply_to_peer_id",SWING)!=SWING:
                plan["issues"].append("已编辑或跨群引用")
            plans.append(plan)
        if kind in ACTIONS:
            updates[mid]=dict(**data,author=author)
    for author,snap in summaries.items():
        for row in snap["rows"]:
            hits=[p for p in plans if p["author"]==author and int(p["mid"])<int(snap["mid"]) and key(p)==key(row)]
            row["plans"]=[p["mid"] for p in hits]
            if len(hits)==1:
                hits[0]["status"]=row["status"]
                hits[0]["reported_protection"]=row["protected"]
        if snap["complete"]:
            for p in plans:
                if p["author"]==author and int(p["mid"])<int(snap["mid"]) and p["status"]=="未核对":
                    p["status"]="汇总未列"
    return dict(plans=plans,summaries=summaries,notes=notes,updates=updates,
                drafts=[source(d["ev"]) for d in drafts if not d.get("used")])


class Book:
    """Project confirmed event revisions in message order, never replay them as orders."""
    def __init__(self,store):
        self.store=store
        self.version=None
        with store.lock,store.db:
            store.db.execute("""CREATE TABLE IF NOT EXISTS swing_notes(
                event_id TEXT PRIMARY KEY, origin TEXT NOT NULL, value TEXT NOT NULL)""")

    def remember(self,event,data):
        # The event digest includes account, peer, message id, author and body.
        # An edit or deletion can never inherit a previous interpretation.
        with self.store.lock,self.store.db:
            db=self.store.db
            require(event["peer_id"]==SWING and db.execute(
                "SELECT 1 FROM current_messages WHERE event_id=? AND deleted=0",
                (event["event_id"],)).fetchone(),"消息版本已变化")
            wrote=db.execute("INSERT OR IGNORE INTO swing_notes VALUES(?,?,?)",
                             (event["event_id"],"ai",json.dumps(data,ensure_ascii=False)))
            require(wrote.rowcount==1,"B 群消息已解析，禁止重放")
            self.version=None

    def read(self,account):
        with self.store.lock:
            db=self.store.db
            seq=db.execute("SELECT max(seq) FROM events WHERE account_id=? AND peer_id=?",(account,SWING)).fetchone()[0]
            if self.version!=(account,seq):
                rows=db.execute("""SELECT m.payload,n.value,n.origin FROM current_messages m
                                   JOIN swing_notes n ON n.event_id=m.event_id
                                   WHERE m.account_id=? AND m.peer_id=? AND m.deleted=0
                                   ORDER BY CAST(m.message_id AS INTEGER)""",(account,SWING))
                self.view=project((json.loads(ev),json.loads(value),origin) for ev,value,origin in rows)
                self.version=(account,seq)
            return self.view

    def candidates(self,event,*,received_seq=None):
        """Freeze the author's earlier plans and ambiguity evidence at this instant."""
        account,author,mid=event["account_id"],actor(event),int(event["message_id"])
        with self.store.lock:
            view=self.read(account)
            plans={p["id"]:p for p in view["plans"] if p["author"]==author and int(p["mid"])<mid}
            # Explicit replies never fall back to another plan. For a bare
            # symbol even a withdrawn or edited plan can still have live risk.
            if not event.get("reply_to_id"):
                # The store can receive a message during an exchange read.
                # A finalization that includes that sequence was still pending
                # when the message arrived, even if batch processing is later.
                rows=self.store.db.execute("""SELECT id,
                         CASE WHEN active=1 OR json_extract(value,'$.ended_after_seq')>=? THEN value END
                    FROM strategy_runs WHERE peer=? AND json_extract(value,'$.event.account_id')=?
                      AND (active=1 OR (active=0 AND (
                           json_extract(value,'$.state') IN ('已结束','已解除') OR
                           (json_extract(value,'$.state')='未成交'
                            AND json_type(value,'$.zero_fill_confirmed')='true'))))""",(received_seq,SWING,account))
                for rid,payload in rows:
                    if payload is None:
                        plans.pop(rid,None)
                        continue
                    if rid in plans:
                        continue
                    run=json.loads(payload)
                    source_event=run["event"]
                    if actor(source_event)!=author or int(source_event["message_id"])>=mid:
                        continue
                    fields=run.get("fields",{})
                    # Bind only to actual plans. These rows can veto a choice,
                    # never authorize one even when they are the sole match.
                    plans[rid]=dict(missing_source=True,symbol=fields.get("contract_candidate"),
                                    direction=fields.get("direction"),entry=fields.get("reference_entry"))
            return tuple(plans.values()),view["summaries"].get(author)

    @staticmethod
    def choose(event,data,candidates,*,earlier=()):
        plans,snap=candidates
        reply=event.get("reply_to_id")
        ref=data.get("source_entry")
        require(reply or data.get("symbol"),"缺少币种或原单回复")
        def matches(p):
            return (all(not data.get(k) or not p.get(k) or data[k]==p[k] for k in ("symbol","direction"))
                    and (not ref or not p.get("entry") or D(ref)==D(p["entry"])))
        require(not any(matches(plan) for plan in earlier),
                "收件时还有同币原单待解析，请回复原参数单")
        hits=[p for p in plans if matches(p) and (not reply or p["mid"]==reply)]
        require(len(hits)==1 and not hits[0].get("missing_source"),
                "原单不存在、冲突或同币策略不唯一，请回复原参数单")
        chosen=hits[0]
        if not reply:
            if snap:
                require(snap["complete"],"汇总无法完整解析，需回复原参数单")
                require(all(row.get("plans")==[chosen["mid"]] for row in snap["rows"] if matches(row)),
                        "群里另有同币计划，无法唯一关联")
            require(chosen["status"]!="汇总未列","汇总缺少该计划，需核对")
        return chosen

    def route(self,event):
        require(event["peer_id"]==SWING and event.get("reply_to_peer_id",SWING)==SWING
                and actor(event) and not event.get("indirect"),"来源、发布者或引用无法核实")
        view=self.read(event["account_id"])
        mid=event["message_id"]
        data=view["notes"].get(mid,{})
        with self.store.lock:
            current=self.store.db.execute("""SELECT m.event_id FROM current_messages m
                JOIN swing_notes n ON n.event_id=m.event_id WHERE m.account_id=? AND m.peer_id=?
                AND m.message_id=? AND m.deleted=0 AND n.origin='ai'""",
                (event["account_id"],SWING,mid)).fetchone()
        require(current and current[0]==event.get("event_id"),"缺少对应版本的实时 AI 解析")
        if data.get("kind")=="plan":
            return next((p for p in view["plans"] if p["mid"]==mid),None)
        require(data.get("kind") in ACTIONS,"非交易指令")
        return self.choose(event,data,self.candidates(event))
