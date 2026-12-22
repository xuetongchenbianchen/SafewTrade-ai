"""Group-scoped authorization and swing candidate routing."""
import hashlib
import json
import time
from . import swing, swing_policy
from .easicoin import Blocked, ExchangeError, RemoteError, require, number, positive, dec, validate_multiplier
from .ledger import group, verify_pending, triggered_plan
from .source import SWING, PEER, private_write
from .planned_adds import ADD_TYPE
from .multipliers import multiplier_session, multiplier_status, with_multiplier


class Groups:
    def load_groups(self,directory,orphaned):
        self.swing_file=directory/"swing-rules.json"
        self.swing_rules=None
        self.swing_arm=None
        self.swing_pending=None
        self.swing_problem=""
        self.swing_resume_note=""
        self.swing_retry=0
        self.book=swing.Book(self.store)
        if self.swing_file.exists():
            try:
                self.swing_rules=swing_policy.policy(json.loads(self.swing_file.read_text()))
            except Exception:
                self.swing_problem="规则无法读取，请重新配置"
        with self.store.lock,self.db:
            row=self.db.execute("SELECT authorization FROM group_state WHERE peer=?",(SWING,)).fetchone()
            if (row and row[0] and not self.account_problem and not self.group_issue(SWING)
                    and SWING not in orphaned and not self.source.paused.exists()):
                self.swing_pending=row[0]
            else:
                self.persist_swing(None)

    def check_held(self,peer,rules):
        """A verified position may coexist with a fresh authorization. No task is replayed."""
        for r in self.runs_for(peer):
            if r.get("review"):
                continue  # New consent never reactivates a quarantined strategy.
            require(r.get("event",{}).get("account_id")==self.source.account_id,"已有策略归属其他账号")
            require(r["state"]=="持仓中" and r.get("pz_link_id")
                    and not r.get("intent") and not r.get("management_stopped"),
                    "请核对本群未决委托")
            if not r.get("manual"):
                same_rules=r.get("original_rules")==rules
                if peer==PEER and r.get("original_rules"):
                    same_rules=({"max_strategies":1,**r["original_rules"]}=={"max_strategies":1,**rules})
                require(same_rules and self.valid_run(r),
                        "已有策略的规则或原消息已变化")
            else:
                require(peer==SWING and r.get("stop_sizes") and not r.get("install_targets"),
                        "测试仓保护仍待核对")

    def configure_swing(self,raw):
        rules=swing_policy.policy(raw)
        with self.guard:
            require(not self.swing_arm and not self.swing_pending and not self.trial_job,
                    "请先停止 B 群自动授权再保存规则")
            require(not any(not r.get("manual") and not r.get("review") for r in self.runs_for(SWING)),
                    "B 群仍有自动策略，原规则需保持至策略结束")
            private_write(self.swing_file,rules)
            self.swing_rules=rules
            self.swing_problem=""

    def swing_signature(self,conservative_margin=False,estimate_at_max=False,follow_multiplier=1):
        require(self.client and self.client.key and self.source.account_id and self.swing_rules,"B 群授权信息不完整")
        require(type(conservative_margin) is bool and type(estimate_at_max) is bool
                and not (conservative_margin and estimate_at_max),"B 群保证金估算授权无效")
        signature=dict(account=self.source.account_id,peer=SWING,version=swing_policy.VERSION,add_mode=ADD_TYPE,
                       key=hashlib.sha256(self.client.key.encode()).hexdigest(),rules=self.swing_rules)
        # Absence represents the original strict grant, including on restart.
        if conservative_margin:
            signature["conservative_margin"]=True
        if estimate_at_max:
            signature["estimate_at_max"]=True
        return with_multiplier(signature,follow_multiplier)

    def persist_swing(self,signature):
        with self.store.lock,self.db:
            self.db.execute("INSERT OR REPLACE INTO group_state VALUES(?,?)",
                            (SWING,json.dumps(signature) if signature else None))

    def arm_swing(self,*,restore=None,conservative_margin=False,estimate_at_max=False,follow_multiplier=1):
        with self.guard:
            self.check_new_risk(SWING)
            require(not self.trial_job and not self.swing_arm and self.swing_rules,"B 群任务进行中或未配置")
            self.check_held(SWING,self.swing_rules)
            require(self.source.ready(SWING) and self.ai.ready(SWING) and not self.stopping.is_set()
                    and self.worker.is_alive(),"波段群、AI 或执行器未就绪")
            grant=json.loads(restore) if restore is not None else None
            if restore is not None:
                require(isinstance(grant,dict) and conservative_margin is False and estimate_at_max is False
                        and validate_multiplier(follow_multiplier)==1,
                        "B 群恢复授权无效")
                conservative_margin=grant.get("conservative_margin",False)
                estimate_at_max=grant.get("estimate_at_max",False)
                follow_multiplier=grant.get("follow_multiplier",1)
            signature=self.swing_signature(conservative_margin,estimate_at_max,follow_multiplier)
            if restore is None:
                grant=signature
            # Preserve old authorizations for first legs. They required a
            # second message and do not authorize unattended advance placement.
            require(restore is self.swing_pending and isinstance(grant,dict) and
                    (grant==signature or (not conservative_margin and not estimate_at_max and "add_mode" not in grant
                                          and dict(grant,add_mode=ADD_TYPE)==signature)),
                    "B 群恢复授权不一致")
            client=self.client
            epoch=self.stop_epoch
        total,available=client.wallet()
        with self.guard:
            require(restore is self.swing_pending and client is self.client and not self.swing_arm
                    and self.source.ready(SWING) and self.ai.ready(SWING) and not self.stopping.is_set()
                    and self.stop_epoch==epoch
                    and signature==self.swing_signature(conservative_margin,estimate_at_max,follow_multiplier),
                    "波段授权已变化")
            self.check_new_risk(SWING)
            self.check_held(SWING,self.swing_rules)
            self.balance=dict(total=dec(total),available=dec(available),ts=int(time.time()))
            self.persist_swing(grant)
            self.swing_arm=dict(since=time.time(),cursor=self.maxseq(),account=self.source.account_id,
                                add_mode=grant.get("add_mode"),conservative_margin=conservative_margin,
                                estimate_at_max=estimate_at_max,
                                rules=self.swing_rules,peer=SWING,key_id=signature["key"],
                                **multiplier_session(follow_multiplier))
            self.swing_pending=None
            self.swing_problem=""
            self.swing_retry=0
            self.swing_resume_note=""

    def set_follow_multiplier(self, peer, account, follow_multiplier, expected_multiplier, multiplier_revision):
        """Change future sizing only. Keep the arm identity used by in-flight controls."""
        new=multiplier_session(follow_multiplier)
        old=validate_multiplier(expected_multiplier)
        require(peer in (PEER,SWING) and follow_multiplier!=old,"请核对目标群并选择新的跟单倍率")
        with self.guard, self.store.lock:
            arm=self.arm_for(peer)
            require(arm and arm["account"]==account==self.source.account_id
                    and not self.stopping.is_set() and not self.revoking[peer].is_set()
                    and self.source.ready(peer) and self.ai.ready(peer) and not self.source.paused.exists(),
                    "本群未开启或连接、授权已变化，请刷新面板")
            self.check_new_risk(peer)
            require(arm["follow_multiplier"]==old and multiplier_revision
                    and arm["multiplier_revision"]==multiplier_revision,"跟单倍率或授权已变化，请刷新面板")
            # Validate the original grant, including the account/key and any legacy
            # absence of advance-add consent. Never regenerate unrelated permissions.
            if peer==PEER:
                row=self.db.execute("SELECT authorization FROM live_state WHERE id=1").fetchone()
            else:
                row=self.db.execute("SELECT authorization FROM group_state WHERE peer=?",(peer,)).fetchone()
            require(row and row[0],"本群授权已失效")
            saved=json.loads(row[0])
            require(validate_multiplier(saved.get("follow_multiplier",1))==old
                    and saved.get("add_mode")==arm.get("add_mode"),"本群授权已变化")
            if peer==PEER:
                require(arm["rules"]==self.resume_rules(row[0]) and arm["key_id"]==saved["key_id"],
                        "A 群授权已变化")
                persist=self.persist_live
            else:
                expected=self.swing_signature(arm["conservative_margin"],arm["estimate_at_max"],old)
                if "add_mode" not in saved:
                    expected.pop("add_mode")
                require(saved==expected and arm["rules"]==saved["rules"] and arm["key_id"]==saved["key"],
                        "B 群授权已变化")
                persist=self.persist_swing
            cursor=self.maxseq()
            persist(with_multiplier(saved,follow_multiplier))
            # The store lock orders this update against message capture. Keep the
            # first previous value when several changes have no messages between.
            changes=arm.setdefault("multiplier_changes",[])
            if cursor>arm["cursor"] and (not changes or changes[-1][0]<cursor):
                changes.append((cursor,old))
            arm.update(new)

    def resume_swing(self):
        pending=self.swing_pending
        if not pending or self.stopping.is_set():
            return
        with self.guard:
            if pending is not self.swing_pending:
                return
            if self.source.paused.exists():
                self.disarm(SWING,stop_manual=False)
                return
            if not self.ai.ready(SWING) and (not self.ai.enabled or not self.ai.client):
                self.disarm(SWING,stop_manual=False)
                self.swing_problem="AI 配置不可用，已取消 B 群自动恢复"
                return
            if not self.source.ready(SWING) or not self.ai.ready(SWING):
                self.swing_resume_note="等待 SafeW 连接和 AI 就绪"
                return
            if time.monotonic()<self.swing_retry:
                return
        try:
            self.arm_swing(restore=pending)
        except Exception as exc:
            with self.guard:
                if pending is not self.swing_pending or self.stopping.is_set():
                    return
                if isinstance(exc,RemoteError) and not isinstance(exc,ExchangeError):
                    self.swing_retry=time.monotonic()+15
                    self.swing_resume_note="无法读取账户余额，15 秒后重试"
                    return
                if isinstance(exc,Blocked) and not self.source.ready(SWING):
                    return
                self.disarm(SWING,stop_manual=False)
                self.swing_problem="B 群恢复核验未通过，需重新授权 · "+self.tool_error(exc)

    def management_authorized(self,run):
        """A previously authorized owner may protect an existing position offline."""
        if run.get("manual"):
            return self.target_authorized(run)
        if run.get("withdraw_only"):
            return False
        peer=group(run)
        arm=self.arm_for(peer)
        current=self.runs.get(run["id"])
        return bool(arm and current and not current.get("review") and not current.get("management_stopped")
                    and not self.account_problem and not self.group_issue(peer) and not self.stopping.is_set()
                    and not self.source.paused.exists() and peer not in self.source.disabled
                    and arm["account"]==self.source.account_id==run["event"]["account_id"]
                    and self.client and self.client.key
                    and arm.get("key_id")==hashlib.sha256(self.client.key.encode()).hexdigest()
                    and arm["rules"]==run.get("original_rules") and self.valid_run(run))

    def cancel_recovery(self,peer=None):
        for rid,old in list(self.recovery.items()):
            if peer is not None and group(old)!=peer:
                continue
            self.recovery.pop(rid)
            if self.resume_withdrawal(old):
                continue
            current=dict(self.runs[rid])
            current.pop("recovery_pending",None)
            self.save(current,"人工核对","自动恢复已取消，原分仓未接管")

    def reconcile_entries(self,run,client,owned):
        """Verify both original fills after an add, using pre-amendment bodies."""
        with self.store.lock:
            writes=[json.loads(row[0]) for row in self.db.execute(
                """SELECT payload FROM writes WHERE id=? AND (action='创建订单'
                   OR (action='创建计划补仓' AND ?=2)) ORDER BY rowid""",(run["id"],run["leg"]))]
            links=dict(self.db.execute("SELECT token,role FROM owners WHERE kind='link' AND run_id=?",
                                       (run["id"],)))
        require(len(writes)==run["leg"] and writes[-1]["order_link_id"]==run["body"]["order_link_id"],
                "原始委托记录缺失或重复")
        opened=positive(run["filled"])*(2 if run.get("half_done") else 1)
        baseline=number(run.get("baseline","0"))
        for i,b in enumerate(writes):
            role="entry" if i==0 else "add"
            link=b["order_link_id"]
            direct=i and run.get("fields",{}).get("dual_entry")
            last=run.get("last_add") if direct or (i and b.get("stop_order_type")=="Stop") else None
            if direct:
                require(last,"双价入场缺少第二档原委托记录")
            ids=[oid for oid,v in owned.items() if v==role and (not last or oid!=last.get("parent_id"))]
            require(len(ids)==1 and links.get(link)==role and
                    all(b[k]==run["body"][k] for k in ("symbol","side","position_idx")),
                    "原委托或客户委托号归属不符")
            if last:
                require(last["body"]==b and last["order_id"]==ids[0],"已成交计划委托归属不符")
                self.plan_account(last)
                row=getattr(client,"planned_order",client.order)(b["symbol"],link)
                require(row and triggered_plan(last,row)==last and
                        (not last.get("parent_id") or owned.get(last["parent_id"])=="add"),
                        "成交补仓计划的父单编号或归属变化")
                row=self.linked_add(dict(run,add_plan=last),row)
            else:
                row=client.order(b["symbol"],link)
                verify_pending(dict(run,body=b,order_id=ids[0]),row)
            require(row and row.get("order_status") in ("Filled","Cancelled","Rejected"),
                    "原委托成交终态无法核实")
            qty=number(row["cum_exec_qty"])
            expected=baseline if len(writes)==2 and i==0 else opened-baseline
            require(0<=qty==expected<=positive(b["qty"]) and
                    (row["order_status"]!="Filled" or qty==positive(b["qty"])) and
                    (row["order_status"]!="Rejected" or not qty) and (i or qty),
                    "原委托成交数量与原分仓不一致")
            if qty:
                linked=client.linked_order(b["symbol"],row)
                require(linked.get("pz_link_id")==run["pz_link_id"],"原委托成交分仓不符")

    def reconcile_one(self):
        """Check one stable pre-restart position. Never create, cancel or amend here."""
        with self.guard:
            candidate=next((r for r in self.recovery.values() if self.arm_for(group(r)) and
                            self.source.ready(group(r)) and time.monotonic()>=r.get("_retry",0)),None)
            if not candidate:
                return
            run=dict(candidate)
            attempts=run.pop("_attempts",0)
            run.pop("_retry",None)
            peer=group(run)
            rid=run["id"]
            arm=self.arm_for(peer)
            client=self.client
        try:
            require(arm["account"]==run["event"]["account_id"]==self.source.account_id and
                    arm["rules"]==run["original_rules"] and self.valid_run(run),"授权、规则或原消息已变化")
            require(run["id"]==self.signal_id(run["event"]) and
                    (peer!=SWING or swing.actor(run["event"])==arm["rules"]["sender"]),"策略来源不符")
            pending=run.get("add_plan")
            if pending:
                # A conditional order can fill while the service is down. Do
                # not assume the pre-shutdown size or re-submit a missing order.
                self.plan_account(pending)
                b=pending["body"]
                with self.store.lock:
                    info=self.db.execute("SELECT run_id,role FROM owners WHERE kind='link' AND token=?",
                                         (b["order_link_id"],)).fetchone()
                require(info and tuple(info)==(rid,"add") and run["leg"]==1 and
                        b["order_link_id"]=="sw"+rid+"2" and b["pz_link_id"]==run["pz_link_id"],
                        "重启后计划归属不符")
                row=getattr(client,"planned_order",client.order)(b["symbol"],b["order_link_id"])
                if row:
                    pending=triggered_plan(pending,row)
                    self.linked_add(dict(run,add_plan=pending),row)
                    run["add_plan"]=dict(pending,order_id=row["order_id"])
                # Reject a collision here before saving any newly discovered
                # child ID. An ownership fault must remain local to this run.
                before=candidate["add_plan"]
                with self.store.lock:
                    for key in ("order_id","parent_id"):
                        oid=run["add_plan"].get(key)
                        if not oid:
                            continue
                        recorded=oid in (before.get("order_id"),before.get("parent_id"))
                        found=self.db.execute("SELECT run_id,role FROM owners WHERE kind='order' AND token=?",
                                              (oid,)).fetchone()
                        require((not recorded and not found) or (found and tuple(found)==(rid,"add")),
                                "补仓计划委托编号归属冲突")
                orders=[]  # Normal tick reconciles actual fills before any protection changes.
            else:
                positions,orders=self.snapshot(run)
                self.observe_coverage(run,positions,orders)
                position=self.check_protection(run,positions,orders)
            with self.store.lock:
                owned=dict(self.db.execute("SELECT token,role FROM owners WHERE run_id=? AND kind='order'",(rid,)))
                owner=self.db.execute("SELECT run_id,role FROM owners WHERE kind='pz' AND token=?",
                                      (run["pz_link_id"],)).fetchone()
                link=self.db.execute("SELECT run_id,role FROM owners WHERE kind='link' AND token=?",
                                     (run["body"]["order_link_id"],)).fetchone()
            role="add" if run["leg"]==2 else "entry"
            require(link and tuple(link)==(rid,role) and owned.get(run["order_id"])==role,
                    "原委托或客户委托号归属不符")
            require(owner and tuple(owner)==(rid,"position") and
                    all(owned.get(o["order_id"])==o["stop_order_type"] for o in orders),
                    "原分仓或保护子单编号不符")
            self.reconcile_entries(run,client,owned)
            if not pending and peer==SWING:
                swing_policy.current_loss(run,position)
                run["verified_entry"]=dec(positive(position["entry_price"]))
            if not pending and run.get("early_ids") and not run.get("half_done"):
                require(set(run["early_ids"])=={o["order_id"] for o in orders
                        if o["stop_order_type"].endswith("TakeProfit") and number(o["trigger_price"])==positive(run["first_tp"])},
                        "减半止盈单归属不符")
            error=None
        except Exception as exc:
            error=exc
        with self.guard:
            if (self.recovery.get(rid) is not candidate or self.arm_for(peer) is not arm or self.stopping.is_set()
                    or self.client is not client):
                return
            if not self.source.ready(peer):
                return
            if isinstance(error,RemoteError) and not isinstance(error,ExchangeError) and attempts<2:
                candidate.update(_attempts=attempts+1,_retry=time.monotonic()+3)
                return
            current=dict(self.runs[rid])
            current.pop("recovery_pending",None)
            if error or not self.valid_run(run) or arm["account"]!=self.source.account_id:
                self.save(current,"人工核对","原分仓恢复失败 · "+(self.tool_error(error) if error else "原始授权已变化"))
            else:
                # Never retroactively place an unsent add after a gap.
                if run.get("add_plan"):
                    self.save(run,"持仓中","重启后仅按原补仓编号继续查单，等待持仓及保护核实")
                else:
                    run["can_add"]=False
                    self.save(run,"持仓中","重启后已按原分仓核实持仓及止盈止损")
            self.recovery.pop(rid,None)

    def verify_sources(self,arm,refs,*,fresh):
        for ev in refs:
            require(ev["peer_id"]==SWING and ev["capture_origin"]=="live" and ev["change_hint"]=="new"
                    and not ev.get("edited_at") and not ev.get("indirect")
                    and swing.actor(ev)==arm["rules"]["sender"],"预告来源无效或历史预告")
            self.permitted(arm,ev,adding=not fresh)
            with self.store.lock:
                seq=self.db.execute("SELECT seq FROM events WHERE event_id=?",(ev["event_id"],)).fetchone()
            require(seq and min(seq[0],ev.get("first_observed_seq",seq[0]))>arm['cursor'] and ev['sent_at']>arm['since'],"预告早于授权")

    def swing_route(self,event,arm):
        require(arm and arm is self.swing_arm and swing.actor(event)==arm["rules"]["sender"],
                "B 群仅在独立授权后处理指定发布者的实时指令")
        self.permitted(arm,event)
        view=self.book.read(event["account_id"])
        data=view["notes"].get(event["message_id"],{})
        plan=self.book.route(event)
        require(plan and not plan["issues"],"无法核实波段原始参数")
        if data["kind"]=="plan":
            require(not plan["sources"] and plan["origin"]=="ai","新开仓只能使用本条详细参数单")
            fields=swing_policy.fields(plan,arm["rules"])
            require(not fields.get("dual_entry") or arm.get("add_mode")==ADD_TYPE,
                    "当前授权不支持双价分批入场")
            return dict(name="open_"+fields['entry_type'].lower(),fields=fields,arguments=data,
                        sources=plan["sources"],action="波段开仓"),None
        require(event.get("reply_to_id") or arm["rules"]["symbol_actions"],"请明确回复原参数单")
        run=self.runs.get(plan["id"])
        require(run and group(run)==SWING and not run.get("manual") and not run.get("review")
                and run["event"]["event_id"]==plan["source"]["event_id"],"未跟随此计划、原单已变或有告警")
        self.verify_sources(arm,run.get("sources",[]),fresh=False)
        args={"strategy":None}
        if data["kind"]=="move_stop":
            args["stop_loss"]=data["stop"]
        return dict(name=data["kind"],arguments=args,action=swing.LABELS[data["kind"]]),run

    def valid_run(self,run):
        return self.unchanged(run["event"]) and all(self.unchanged(s) for s in run.get("sources",[]))

    def dashboard(self,account):
        view=self.book.read(account)
        with self.guard:
            result=dict(config=self.swing_rules,armed=bool(self.swing_arm),pending=bool(self.swing_pending),
                        add_mode=self.swing_arm and self.swing_arm.get("add_mode"),
                        conservative_margin=bool(self.swing_arm and self.swing_arm.get("conservative_margin")),
                        estimate_at_max=bool(self.swing_arm and self.swing_arm.get("estimate_at_max")),
                        problem=self.swing_problem,resume_note=self.swing_resume_note,plans=[],summaries=list(view["summaries"].values())[-8:],
                        drafts=len(view["drafts"]),**multiplier_status(self.swing_arm))
            for plan in reversed(view["plans"][-50:]):
                record={k:v for k,v in plan.items() if k not in ("source","sources")}
                r=self.runs.get(plan["id"])
                record["linked"]=r["state"] if r else "无本地活动策略"
                record["drafts"]=[d["message_id"] for d in plan["sources"]]
                record["issue"]="、".join(plan["issues"])
                if self.swing_rules:
                    try:
                        record["entry_type"]=swing_policy.fields(plan,self.swing_rules)["entry_type"]
                        if r and r.get("reference_limit"):
                            record.update(entry_type="LIMIT",reference_limit=True)
                    except Blocked as exc:
                        record["issue"]=record["issue"] or str(exc)
                result["plans"].append(record)
            return result
