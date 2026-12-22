"""One exchange-hosted add per protected split. Never replace a missing receipt."""
import hashlib
import time

from . import swing_policy
from .easicoin import Blocked, RemoteError, dec, number, positive, require
from .ledger import ADD_PENDING, ADD_TERMINAL, group, triggered_plan, verify_second_limit
from .source import SWING


ADD_TYPE = "Limit"


class PlannedAdds:
    def submit_plan(self,run,order):
        # Caller holds the write guard. Persist a separate child intent BEFORE
        # the only POST. The first leg remains the owner of the live protection.
        current=self.runs[run["id"]]
        b=order["body"]
        require(current.get("add_mode")==ADD_TYPE and not current.get("add_plan")
                and not current.get("last_add") and not current.get("half_done")
                and current["leg"]==1 and not current.get("manual") and current.get("can_add")
                and b["pz_link_id"]==current["pz_link_id"] and b["order_type"]==ADD_TYPE,
                "计划委托参数或补仓资格已变化")
        if current["fields"].get("dual_entry"):
            verify_second_limit(current,b)
        else:
            require(b.get("stop_order_type")=="Stop" and b.get("trigger_by")=="LastPrice"
                    and positive(b["trigger_price"])==positive(current["fields"]["add_entry"])
                    and (ADD_TYPE!="Limit" or positive(b["price"])==positive(b["trigger_price"])),
                    "计划委托参数或补仓资格已变化")
        plan=dict(body=b,order_id=None,status="Submitting",max_exec_qty="0",submitted=time.time(),
                  prior_children=run["prior_children"], key_id=self.arm_for(group(run))["key_id"],
                  estimate={k:v for k,v in order.items() if k!="body"})
        saved=dict(current,add_plan=plan)
        self.save(saved,"持仓中","已记录补仓计划，等待回执")
        self.audit(saved,"创建计划补仓",b)
        try:
            oid,pz=self.client.create(b)
        except RemoteError as exc:
            # Even a business rejection may race order publication.
            saved["add_plan"]=dict(plan,status="Unknown")
            self.save(saved,"持仓中","补仓回执未知，仅查原编号，禁止重挂 · "+self.tool_error(exc))
            return
        require(not pz or pz==b["pz_link_id"],"计划回执指向其他分仓，禁止重挂")
        saved["add_plan"]=dict(plan,order_id=oid,status="Submitted")
        self.save(saved,"持仓中","补仓计划已提交，等待交易所核实")

    def schedule_add(self,run,arm):
        if (run.get("add_mode")!=ADD_TYPE or run.get("add_plan") or run.get("last_add")
                or run.get("manual") or run.get("half_done") or not run.get("can_add")
                or run["leg"]!=1 or run["state"]!="持仓中" or run.get("unresolved_child")
                or self.awaiting_control(run) or self.pending_protection()):
            return
        try:
            self.open_leg(arm,dict(run,leg=2,can_add=False))
        except (Blocked,RemoteError) as exc:
            with self.guard:
                current=self.runs.get(run["id"])
                if not current or current["version"]!=run["version"]:
                    if current and current.get("add_plan"):
                        raise  # Failed after the durable submission boundary.
                    return
                self.save(dict(current,can_add=False),"持仓中","未挂计划，已停补 · "+self.tool_error(exc))

    def resume_withdrawal(self,old):
        """A stopped session may finish removing its own plan, never reopen it."""
        p=old.get("add_plan")
        if not p or old.get("review") or old.get("manual") or old["state"]!="持仓中":
            return False
        rid=old["id"]
        try:
            self.plan_account(p)
            b=p["body"]
            if (old["leg"]!=1 or rid!=self.signal_id(old["event"]) or
                    b["order_link_id"]!="sw"+rid+"2" or b["pz_link_id"]!=old["pz_link_id"]):
                return False
            with self.store.lock:
                for kind,token,role in (("link",b["order_link_id"],"add"),
                                        ("pz",old["pz_link_id"],"position"),
                                        ("order",old["order_id"],"entry"),
                                        ("order",p.get("order_id"),"add"),
                                        ("order",p.get("parent_id"),"add")):
                    if token:
                        owner=self.db.execute("SELECT run_id,role FROM owners WHERE kind=? AND token=?",
                                              (kind,token)).fetchone()
                        if not owner or tuple(owner)!=(rid,role):
                            return False
        except (KeyError,TypeError,Blocked):
            return False
        self.revoked_adds.add(rid)
        self.save(dict(old,can_add=False,withdraw_only=True),"持仓中","仅核实和撤销原补仓计划，未恢复交易授权")
        return True

    def plan_account(self,plan):
        require(self.client and self.client.key and
                plan["key_id"]==hashlib.sha256(self.client.key.encode()).hexdigest(),
                "补仓计划账户凭据已变化，禁止操作")

    def read_plan(self,run):
        plan=run["add_plan"]
        self.plan_account(plan)
        b=plan["body"]
        row=getattr(self.client,"planned_order",self.client.order)(b["symbol"],b["order_link_id"])
        if not row:
            return None
        plan=triggered_plan(plan,row)
        row=self.linked_add(dict(run,add_plan=plan),row)
        status=row["order_status"]
        require(plan["status"] not in ADD_TERMINAL or plan["status"]==status,"计划委托终态回退")
        updated=dict(plan,order_id=row["order_id"],status=status,max_exec_qty=dec(number(row["cum_exec_qty"])))
        if status in ("Triggered","Active","Created"):
            updated.setdefault("transition_at",time.time())
        else:
            updated.pop("transition_at",None)
        if status=="PendingCancel":
            updated.setdefault("cancel_at",time.time())
        updated.pop("missing_at",None)
        if updated!=run["add_plan"]:
            run["add_plan"]=updated
            note=ADD_PENDING.get(status,"补仓终态待核实 · "+status)
            if run["fields"].get("dual_entry") and status=="New":
                note="第二档限价单已挂，等待成交"
            self.save(run,"持仓中",note)
        return row

    def withdraw_plan(self,run,reason):
        """Cancel only after a fresh, exactly matched read, once per client ID."""
        with self.guard:
            plan=run["add_plan"]
            current=self.runs.get(run["id"])
            require(current and current["version"]==run["version"] and not current.get("review")
                    and not self.stopping.is_set(),"撤补仓前策略状态已改变")
            self.plan_account(plan)
            if plan.get("cancel_at") or plan["status"] in ADD_TERMINAL:
                return
            require(plan["order_id"] and plan["status"] in ("Untriggered","New","PartiallyFilled","Created"),
                    "等待交易所确认可撤的补仓计划")
            b=plan["body"]
            run.update(can_add=False,add_plan=dict(plan,cancel_at=time.time(),cancel_reason=reason))
            self.save(run,"持仓中","正在撤销补仓计划 · "+reason)
            self.audit(run,"撤销补仓计划",dict(order_link_id=b["order_link_id"],pz_link_id=b["pz_link_id"]))
            try:
                self.client.cancel(b["symbol"],b["order_link_id"])
            except RemoteError:
                self.save(run,"持仓中","撤补仓回执未知，按原编号核对，禁止重发")

    def cancel_for_control(self,item,current):
        """Defer close/stop changes until a zero-fill cancellation is established."""
        run=dict(current)
        row=self.read_plan(run)
        require(row and row["order_status"] in ("Untriggered","New","Created") and
                not number(row["cum_exec_qty"]) and not run["add_plan"].get("cancel_at"),
                "补仓已触发成交或撤销未决，请核对原分仓")
        with self.guard:
            self.permitted(item["arm"],item["event"])
            name=item["result"]["name"]
            if name=="cancel_add":
                self.mark_action(item["event"],run,name)
            self.withdraw_plan(run,"群内停补或管理指令")
            if name!="cancel_add":
                self.deferred_controls[run["id"]]=item
        # A successful cancel receipt is not a terminal state. The next tick
        # confirms both the matching order and the absence of residual orders.

    def finish_plan(self,run):
        p=run["add_plan"]
        qty=number(p["max_exec_qty"])
        if not qty or p.get("cancel_at"):
            traded=self.order_fills(run,p["order_id"])
            require(traded is None or traded==qty,"补仓终态与成交明细冲突")
        if not qty:
            # A cancellation race must never close a newly enlarged position.
            pending=[]
            positions,_=self.snapshot(run,plan_rows=pending)
            require(not pending and all(number(pos["size"])<=positive(run["filled"]) for pos in positions),
                    "补仓终态与活动委托或实际持仓冲突")
        deferred=self.deferred_controls.pop(run["id"],None)
        run.pop("add_plan")
        run.update(last_add={k:v for k,v in p.items() if k not in ("estimate","prior_children")},can_add=False)
        if run.pop("withdraw_only",False):
            # No live authority survived the restart. Even a late fill cannot
            # authorize a protection amendment or a deferred management action.
            self.save(dict(run,review=True),"人工核对",
                      "停补后已核实计划终态 "+p["status"]+"，补仓成交 "+dec(qty)+" 币，请核对实际分仓和保护")
            return True
        if not qty:
            self.save(run,"持仓中","补仓计划已结束，无成交 · "+p["status"])
            if deferred:
                # A new verification includes original message, peer, actor,
                # age, authorization and live protection. Never replay on restart.
                from .assistant import binding
                deferred["binding"]=binding(run)
                event=deferred["event"]
                try:
                    self.execute_tool(deferred)
                except Exception as exc:
                    outcome,note="拦截",self.tool_error(exc)
                else:
                    outcome,note="已交执行器","计划单已确认零成交撤销，继续原管理指令"
                self.ai.log(event["message_id"],deferred["result"]["action"],outcome,note,
                            peer=event["peer_id"],item=deferred)
                return True
            return False
        if deferred:
            ev=deferred["event"]
            self.ai.log(ev["message_id"],"计划撤单","拦截","撤单期间补仓已成交，未按原数量继续管理指令",
                        peer=ev["peer_id"],item=deferred)
        baseline=positive(run["filled"])
        # Keep the opening leg's 1x quantity and consent alongside budget_plan.
        run.update({k:v for k,v in p["estimate"].items() if k not in ("base_qty","follow_multiplier")})
        run.update(leg=2,body=p["body"],order_id=p["order_id"],baseline=dec(baseline),
                   prior_children=p["prior_children"],filled=dec(baseline+qty),last_fill=dec(qty),
                   max_exec_qty=dec(qty),submitted=p["submitted"],cancel=False,misses=0,
                   timing={"submitted":p["submitted"],"fill":time.time()})
        if group(run)==SWING:
            run["install_targets"]=True
        self.save(run,"核对保护","计划补仓成交 "+dec(qty)+" 币，复核实际持仓和保护")
        return False

    def monitor_plan(self,run,valid):
        """Returns true when this iteration must stop before normal management."""
        row=self.read_plan(run)
        p=run["add_plan"]
        now=time.time()
        if not row:
            if not p.get("missing_at"):
                run["add_plan"]=dict(p,missing_at=now)
                self.save(run,"持仓中","补仓计划暂未查到，仅按原编号核实")
            since=p["submitted"] if p["status"] in ("Submitting","Submitted","Unknown") else p.get("missing_at",now)
            require(now-min(since,p.get("cancel_at",now))<12,"补仓计划回读超时，禁止重挂")
            return True
        if p["status"] in ADD_TERMINAL:
            return self.finish_plan(run)
        if p.get("cancel_at"):
            require(now-p["cancel_at"]<12,"补仓撤单结果未知，禁止重发")
            return True
        if "transition_at" in p:
            require(now-p["transition_at"]<12,"补仓触发后缺少唯一的执行委托")
            return True
        if number(p["max_exec_qty"]) or not valid or not run["can_add"]:
            self.withdraw_plan(run,"撤销部分成交余量" if number(p["max_exec_qty"]) else "授权或补仓资格已失效")
            return True
        return False

    def check_pending_position(self,run,positions,orders,plan_rows):
        """An early exit or reduction invalidates the whole unfilled add."""
        if not plan_rows or number(plan_rows[0]["cum_exec_qty"]):
            # A race between order read and activity snapshot: read by link
            # again on the next tick instead of guessing the execution outcome.
            require(time.time()-run.get("plan_gap",time.time())<12,"补仓活动与委托回报持续不一致")
            if not run.get("plan_gap"):
                self.save(dict(run,plan_gap=time.time()),"持仓中","正在复核补仓触发状态")
            return True
        if run.pop("plan_gap",None):
            self.save(run,"持仓中","计划委托状态已核实")
        try:
            pos=self.check_protection(run,positions,orders)
            if group(run)==SWING:
                swing_policy.current_loss(run,pos,adding=True)
        except Blocked as exc:
            self.withdraw_plan(run,"原仓已退出、减仓或保护发生变化 · "+str(exc))
            return True
        return False
