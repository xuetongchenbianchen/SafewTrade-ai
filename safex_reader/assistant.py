"""Bounded inference queue. Only the engine thread can execute live actions."""
import json
import queue
import threading
import time
from collections import deque
from pathlib import Path

from . import ai_tools as tools
from .easicoin import Blocked, number, require
from .source import PEER, SWING, private_write
from . import swing, swing_ai
from .multipliers import received_multiplier

PROBE = "ETH 2000市价多 止盈2040 止损1980 建议 市价仓位0.5% 杠杆 200x @所有人 策略一"


def actor(event):
    return event.get("sender_id") or event.get("publisher_id")


def authorized_followup(arm,original,event):
    """Unknown identities are never treated as a match. A can explicitly trust the group."""
    if not arm or any(event.get(k)!=original.get(k) for k in ("account_id","peer_id")):
        return False
    if actor(original) or actor(event):
        return bool(actor(event) and actor(event)==actor(original))
    if event["peer_id"]!=PEER:
        return False
    mode=arm["rules"].get("anonymous_followups","deny")
    if event.get("reply_to_id"):
        return mode in ("reply","unique") and event["reply_to_id"]==original["message_id"]
    return mode=="unique" and bool(tools.followup_label(event["text"]))


def binding(run):
    if not run:
        return None
    return (run["id"],run.get("version"),run["state"],run["leg"],run["filled"],run["can_add"],run["body"]["stop_loss"],
            run.get("pz_link_id"))


def pending_limit(run):
    """The one harmless revision allowed for an already identified cancellation."""
    if (not run or run.get("leg")!=1 or run.get("review") or run.get("cancel")
            or run["body"].get("order_type")!="Limit" or not run.get("order_id")
            or not run["body"].get("order_link_id") or number(run["filled"])
            or number(run.get("readback_filled","0")) or number(run.get("max_exec_qty","0"))):
        return None
    return (run["event"]["event_id"],run["order_id"],dict(run["body"]))


def context(run,event):
    if not run or any(run["event"].get(k)!=event.get(k) for k in ("account_id","peer_id")):
        return None
    f = run["fields"]
    return dict(symbol=f["contract_candidate"], direction=f["direction"], strategy=f["strategy_label"],
                state=run["state"], can_add=run["can_add"], reply_to_entry=event.get("reply_to_id")==run["event"]["message_id"],
                verified_author=bool(actor(event) and actor(event)==actor(run["event"])))


def primary_target(engine,event):
    runs=engine.runs_for(PEER)
    if not runs:
        return None
    reply=event.get("reply_to_id")
    if tools.parse_signal(event["text"])["extraction_complete"]:
        require(not reply or all(r.get("review") for r in runs),"A 群开仓消息带有引用，已有策略时请核对")
        return None
    label=tools.followup_label(event["text"])
    if not label and not reply:
        return None
    hits=[r for r in runs if (not reply or r["event"]["message_id"]==reply)
          and (not label or r["fields"].get("strategy_label")==label)]
    require(len(hits)==1,"A 群策略号或原单回复无法唯一定位")
    target=hits[0]
    require(authorized_followup(engine.armed,target["event"],event),"无法核实同一发布者或没有群级跟进授权")
    require(not target.get("review"),"该策略已停止自动管理，未执行跟进")
    return target


class GroupQueues:
    """One FIFO per peer. Reserve two slots per group for explicit follow-ups."""
    def __init__(self):
        self.queues={peer:queue.Queue(maxsize=14) for peer in (PEER,SWING)}

    def join(self):
        for jobs in self.queues.values():
            jobs.join()

    def qsize(self):
        return sum(jobs.qsize() for jobs in self.queues.values())


class Results:
    """Two producers, one consumer. A blocked entry cannot reorder its peer."""
    def __init__(self):
        self.queue=deque()
        self.lock=threading.Lock()

    def put(self,item):
        with self.lock:
            self.queue.append(item)

    def qsize(self):
        with self.lock:
            return len(self.queue)

    def empty(self):
        return not self.qsize()

    def _ready(self,allow_entry):
        blocked=set()
        for i,item in enumerate(self.queue):
            peer=item["event"]["peer_id"]
            if peer in blocked:
                continue
            if (allow_entry or "error" in item or (
                    item.get("result",{}).get("name") not in tools.OPEN
                    and item.get("interpretation",{}).get("kind") not in ("plan","add_now"))):
                return i
            blocked.add(peer)

    def take(self,allow_entry):
        with self.lock:
            i=self._ready(allow_entry)
            if i is None:
                return None,False
            item=self.queue[i]
            del self.queue[i]
            return item,self._ready(allow_entry) is not None


class InferenceWorkers:
    def __init__(self,assistant):
        self.threads={peer:threading.Thread(target=assistant.loop,args=(peer,jobs),
                      daemon=True,name="openai-tools-"+label)
                      for label,(peer,jobs) in zip(("A","B"),assistant.jobs.queues.items())}

    def start(self):
        for worker in self.threads.values():
            worker.start()

    def is_alive(self):
        return all(worker.is_alive() for worker in self.threads.values())

    def join(self,timeout=None):
        until=None if timeout is None else time.monotonic()+timeout
        for worker in self.threads.values():
            worker.join(None if until is None else max(0,until-time.monotonic()))


class Assistant:
    def __init__(self, directory, engine):
        self.path = Path(directory)/'openai.json'
        self.engine = engine
        self.client = None
        self.model = tools.DEFAULT_MODEL
        self.enabled = False
        self.version = 0
        self.cursor = engine.maxseq()
        self.jobs = GroupQueues()
        self.inflight = {}
        self.results = Results()
        self.times = deque()
        self.lock = engine.guard
        self.worker = InferenceWorkers(self)
        with engine.store.lock,engine.db:
            engine.db.execute("""CREATE TABLE IF NOT EXISTS ai_history (
              seq INTEGER PRIMARY KEY, ts INTEGER, mid TEXT, tool TEXT, decision TEXT, detail TEXT, peer TEXT)""")
            columns={r[1] for r in engine.db.execute("PRAGMA table_info(ai_history)")}
            for name in ("receive_ms","queue_ms","model_ms","execute_ms","total_ms","attempts"):
                if name not in columns:
                    engine.db.execute("ALTER TABLE ai_history ADD COLUMN "+name+" INTEGER")
            for name in ("model_trace","task_id"):
                if name not in columns:
                    engine.db.execute("ALTER TABLE ai_history ADD COLUMN "+name+" TEXT")
        if self.path.exists():
            try:
                config = json.loads(self.path.read_text())
                require(config["model"]==tools.DEFAULT_MODEL and config["base_url"]==tools.BASE_URL, "AI 配置不匹配")
                # Respect previous opt-outs. Only explicit consent may reactivate forwarding.
                if config.get("enabled") is True:
                    self.client = tools.make_client(config["key"])
                    self.enabled = True
            except Exception:
                self.log("-", "配置", "故障", "无法读取 AI 配置，已阻止自动执行")

            # Schema for pre-multi databases is upgraded by ledger.migrate.

    def log(self, mid, tool, decision, detail,peer=PEER,*,item=None):
        item=item or {}
        ev=item.get("event",{})
        def duration(start,end):
            return max(0,round((end-start)*1000)) if start is not None and end is not None else None
        receive=duration(ev.get("sent_at"),ev.get("observed_at_ms",0)/1000)
        queued=duration(item.get("queued_at"),item.get("started"))
        model=duration(item.get("started"),item.get("finished"))
        execution=duration(item.get("handling"),time.monotonic())
        total=duration(ev.get("sent_at"),time.time())
        attempts=item.get("attempts",[])
        trace=" · ".join(("首试" if not i else "重试")+f" {a['ms']}ms "+a.get("status","未完成")
                         +(" 请求摘要 "+a["request"] if a.get("request") else "")
                         for i,a in enumerate(attempts))
        with self.engine.store.lock, self.engine.db:
            self.engine.db.execute("""INSERT INTO ai_history
                (ts,mid,tool,decision,detail,peer,receive_ms,queue_ms,model_ms,execute_ms,total_ms,
                 attempts,model_trace,task_id)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (int(time.time()),mid,tool,decision,detail[:1200],peer,receive,queued,model,execution,total,
                 len(attempts),trace,ev.get("event_id","")[:12]))

    def status(self):
        with self.lock,self.engine.store.lock:
            rows = self.engine.db.execute("""SELECT ts,mid,tool,decision,detail,peer,receive_ms,
                queue_ms,model_ms,execute_ms,total_ms,attempts,model_trace,task_id
                FROM ai_history ORDER BY seq DESC LIMIT 40""")
            groups={p:dict(running=self.worker.threads[p].is_alive(),queued=q.qsize())
                    for p,q in self.jobs.queues.items()}
            return dict(base_url=tools.BASE_URL,enabled=self.enabled,configured=self.client is not None,model=self.model,
                        running=self.worker.is_alive(),queued=self.jobs.qsize(),ready_results=self.results.qsize(),groups=groups,
                        automatic=True,logs=[dict(r) for r in rows])

    def configure(self, args):
        e = self.engine
        with self.lock:
            require(not e.live and not e.runs and e.pending_resume is None and e.swing_pending is None,"请先停止跟单并处理现有策略")
        require(args.get('consent') is True,"请确认发送候选交易消息给 CloudUV")
        model = args.get("model") or tools.DEFAULT_MODEL
        require(model==tools.DEFAULT_MODEL, "模型固定为 "+tools.DEFAULT_MODEL)
        key = args.get('key')
        if not key and self.path.exists():
            key = json.loads(self.path.read_text())["key"]
        client = tools.make_client(key)
        try:
            probe = tools.interpret(client,model,PROBE)
            require(probe['name']=="open_market","模拟信号测试未通过，请检查模型")
            with self.lock:
                require(not e.live and not e.runs,"策略状态已改变，未修改配置")
                private_write(self.path,dict(model=model,key=key,enabled=True,base_url=tools.BASE_URL))
                self.client, self.model, self.enabled = client, model, True
                self.version += 1
                self.cursor = e.maxseq()
        except Exception:
            client.close()
            raise
        self.log("-", "连接测试", "通过", model+" · 合成样本，无交易")
        return "已启用 AI 工具，实盘保持关闭。新消息将自动分析"

    def ready(self,peer=None):
        if not self.enabled or self.client is None:
            return False
        return self.worker.is_alive() or (peer in self.worker.threads and self.worker.threads[peer].is_alive())

    def preview(self,text,*,follow_multiplier=1):
        with self.lock:
            require(self.enabled and self.client,"请先配置并启用 CloudUV")
            client, model = self.client, self.model
        result = tools.interpret(client,model,text)
        if result["name"] in tools.OPEN:
            result=dict(result,跟单倍率=follow_multiplier,说明="只演练原文提取，执行数量以跟单试算为准")
        return json.dumps({k:v for k,v in result.items() if k!='fields'},ensure_ascii=False,indent=2)

    def submit(self,seq,event):
        e=self.engine
        if "capture_epoch" not in event:
            event=dict(event,capture_epoch=e.source.epoch)
        peer=event["peer_id"]
        b=peer==SWING
        mid=event["message_id"]
        def skip(detail):
            self.log(mid,"接收","跳过",detail,peer,item={"event":event})
        first=min(seq,event.get("first_observed_seq",seq))
        with self.lock:
            if not self.enabled or first<=self.cursor:
                return skip("未启用模型或消息早于本次授权")
            if not 0<=time.time()-event["sent_at"]<=120:
                return skip("消息时间异常或已超过 120 秒")
            arm=e.arm_for(peer)
            if not arm or first<=arm["cursor"] or event["sent_at"]<=arm["since"]:
                arm=None
            if b:
                if not arm:
                    return skip("B 群未授权本条消息")
                if swing.actor(event)!=arm["rules"]["sender"]:
                    return skip("非 B 群指定发布者")
                if (event.get("capture_origin")!="live" or event.get("change_hint")!="new"
                        or event.get("edited_at") or event.get("indirect")
                        or event.get("reply_to_peer_id",SWING)!=SWING or not swing_ai.eligible(event.get("text"))):
                    return skip("来源或文字不符合外发条件")
            elif not tools.eligible(event.get("text")):
                return skip("非 A 群候选文字或触发隐私过滤")
            # Pin the exact earlier event at reception. FIFO alone cannot prove
            # that an order appearing during inference belongs to this reply.
            reference=self.inflight.get((peer,event.get("reply_to_id")))
            if reference and (arm is None or reference["arm"] is not arm or
                    reference["event"]["account_id"]!=event["account_id"] or
                    not authorized_followup(arm,reference["event"],event)):
                reference=None
            try:
                if b:
                    e.permitted(arm,event)
                run=None if b or reference else primary_target(e,event)
            except (ValueError,ArithmeticError) as exc:
                self.log(mid,"波段" if b else "A 群","待核对" if b else "拦截",str(exc),peer,item={"event":event})
                return
            jobs=self.jobs.queues[peer]
            if not self.ready(peer):
                return skip("AI 工作线程未就绪")
            if jobs.full() or (jobs.qsize()>=12 and not (event.get("reply_to_id") or run)):
                return skip("本群 AI 队列已满")
            hint=context(run,event)
            if reference and not b:
                hint=dict(state="原单解析中",reply_to_entry=True,verified_author=bool(actor(event)))
            if hint and not hint["verified_author"]:
                # Only authorized_followup may reach here with two anonymous messages.
                hint["group_followup_authorized"]=True
            item=dict(version=self.version,arm=arm,received_arm=e.arm_for(peer),event=event,context=hint,
                      follow_multiplier=received_multiplier(arm,first),
                      run_id=run and run["id"],binding=binding(run),queued_at=time.monotonic(),
                      reply_source=reference and reference["event"]["event_id"])
            if b:
                item["bindings"]={r["id"]:binding(r) for r in e.runs_for(SWING) if not r.get("review")}
                # Share a small result holder, never the prior item's own
                # predecessors. The B worker completes these in FIFO order.
                item["observation"]={"text":event["text"]}
                if not event.get("reply_to_id"):
                    item["candidates"]=e.book.candidates(event,received_seq=first)
                    item["earlier"]=tuple(prev["observation"] for prev in self.inflight.values()
                                           if prev["arm"] is arm and prev["event"]["peer_id"]==SWING)
            elif run:
                if run["state"]=="查单中":
                    item["limit"]=pending_limit(run)
                if (run.get("can_add") and run["leg"]==1 and run.get("order_id")
                        and run["state"] in ("查单中","等待成交","核对保护")):
                    item["add_plan"]=(run["event"]["event_id"],run["order_id"],dict(run["body"]))
            self.inflight[peer,mid]=item
            jobs.put_nowait(item)

    def pending_reductions(self,run):
        """Never submit a new plan ahead of an applicable queued control."""
        original=run["event"]
        if original["peer_id"]==SWING:
            with self.lock:
                return any(item["arm"] is self.engine.swing_arm and "error" not in item
                           and item["event"]["peer_id"]==SWING
                           and item["event"].get("reply_to_id") in (None,original["message_id"])
                           and item.get("interpretation",{}).get("kind") in
                               (None,"cancel_add","close_position","move_stop","breakeven_stop")
                           for item in self.inflight.values())
        with self.lock:
            for item in self.inflight.values():
                event=item["event"]
                if (item["arm"] is None or item["arm"] is not self.engine.armed
                        or item["version"]!=self.version or "error" in item
                        or ("result" in item and item["result"]["name"] not in tools.MANAGE)
                        or not (item["run_id"]==run["id"] or item["reply_source"]==original["event_id"])
                        or not authorized_followup(item["arm"],original,event)
                        or event.get("capture_epoch",self.engine.source.epoch)!=self.engine.source.epoch
                        or not 0<=time.time()-event["sent_at"]<=120):
                    continue
                if self.engine.unchanged(event):
                    return True
        return False

    def acquire_slot(self,item,peer):
        e=self.engine
        event=item["event"]
        while not e.stopping.is_set():
            with self.lock:
                require(item["version"]==self.version and self.ready(peer),"模型配置已变更")
                require(0<=time.time()-event["sent_at"]<=120 and e.unchanged(event),
                        "排队期间消息过期、已修改或撤回")
                require(event.get("capture_epoch",e.source.epoch)==e.source.epoch,"采集会话已变化")
                if peer==SWING or item["arm"] is not None:
                    e.permitted(item["arm"],event)
                if item.get("attempts"):
                    # Leave enough time for one full SDK request. Waiting for a
                    # rate slot cannot extend the original publication window.
                    require(time.time()-event["sent_at"]<=105,"模型重试剩余时间不足")
                    require(e.arm_for(peer) is item["received_arm"] and e.source.ready(peer)
                            and not e.source.paused.exists() and e.source.account_id==event["account_id"],
                            "模型重试前授权或采集状态变化")
                now=time.monotonic()
                while self.times and self.times[0][0]<=now-60:
                    self.times.popleft()
                if len(self.times)<20 and (not (e.armed and e.swing_arm)
                        or sum(p==peer for _,p in self.times)<15):
                    self.times.append((now,peer))
                    item.setdefault("started",now)
                    return self.client,self.model
                delay=self.times[0][0]+60-now
            # Do not drop a fresh message solely due to a short rate-limit peak.
            e.stopping.wait(min(1,max(.01,delay)))
        raise Blocked("服务停止，消息不再执行")

    def infer(self,item,peer):
        event=item["event"]
        item["attempts"]=[]
        for retry in (False,True):
            client,model=self.acquire_slot(item,peer)
            attempt={}
            item["attempts"].append(attempt)
            start=time.monotonic()
            try:
                if peer==SWING:
                    try:
                        item["interpretation"]=swing_ai.interpret(
                            client,model,event["text"],attempt=attempt,
                            disclaimer_plan=item["arm"]["rules"].get("disclaimer_plan",False),
                            recheck_terms=item.get("recheck_terms"))
                    except swing_ai.MissingMarkedRisk as exc:
                        attempt["status"]="缺少亏损比例（risk）"
                        if retry or time.time()-event["sent_at"]>105:
                            raise
                        # Share the existing two-call budget and recheck the live
                        # authorization, event version, capture epoch and rate limit.
                        item["recheck_terms"]=exc.terms
                        continue
                    item["observation"]["data"]=item["interpretation"]
                else:
                    item["result"]=tools.interpret(client,model,event["text"],item["context"],attempt=attempt)
                return
            except tools.ModelFailure as exc:
                delay=exc.retry_after
                if retry or delay is None or time.time()+delay-event["sent_at"]>105:
                    raise
            finally:
                attempt["ms"]=max(0,round((time.monotonic()-start)*1000))
            # No exchange code is reachable in this loop. Retry only after a
            # fresh authorization, message-version, epoch and rate-limit check.
            if self.engine.stopping.wait(delay):
                raise Blocked("服务停止，取消模型重试")

    def loop(self,peer,jobs):
        while not self.engine.stopping.is_set():
            try:
                item=jobs.get(timeout=.1)
            except queue.Empty:
                continue
            try:
                self.infer(item,peer)
            except Exception as exc:
                item["error"]=str(exc) if isinstance(exc,Blocked) else "模型调用失败"
                item["model_failure"]=isinstance(exc,tools.ModelFailure)
            finally:
                item["finished"]=time.monotonic()
                self.results.put(item)
                self.engine.store.wakeup.set()
                jobs.task_done()

    def bind_cancellation(self,item,run,action):
        """Only an exact same-session reply can cancel a newly identified plan."""
        ev=item["event"]
        original=run["event"]
        require(item.get("reply_source") and item["reply_source"]==original["event_id"]
                and ev.get("reply_to_id")==original["message_id"] and authorized_followup(item["arm"],original,ev)
                and run["id"]==self.engine.signal_id(original) and run["leg"]==1
                and not run.get("manual") and not run.get("review") and not run.get("cancel")
                and run.get("order_id") and self.engine.valid_run(run),"无法唯一核实原挂单，未执行撤单")
        if action=="cancel_add":
            require(run["can_add"] and run["state"] in ("查单中","等待成交","核对保护","持仓中"),
                    "原单已无可取消的补仓计划")
        else:
            require(action=="cancel_entry" and run["body"]["order_type"]=="Limit"
                    and run["state"] in ("查单中","等待成交"),"无法唯一核实原挂单，未执行撤单")
        item.update(run_id=run["id"],binding=binding(run))

    def verify(self, item):
        e = self.engine
        require(item["version"]==self.version and self.enabled and not e.account_problem,"工具配置或策略状态已改变")
        e.permitted(item["arm"],item["event"])
        run=e.runs.get(item.get('run_id'))
        if item["event"]["peer_id"]==SWING:
            result,target=e.swing_route(item["event"],item["arm"])
            require(result==item["result"] and run is target,"原波段计划已变化")
        elif item["event"]["peer_id"]==PEER:
            require(primary_target(e,item["event"]) is run,"A 群策略目标已变化")
            # If the original leg fills during inference, only revoke the
            # same unused local permission. Never rebind an exchange write.
            if (item.get("add_plan") and run and item["result"]["name"]=="cancel_add"
                    and run["leg"]==1 and run.get("can_add") and not run.get("cancel")
                    and run["state"] in ("等待成交","核对保护","持仓中")
                    and item["add_plan"]==(run["event"]["event_id"],run["order_id"],run["body"])
                    and item["binding"][-1] in (None,run.get("pz_link_id"))):
                item["binding"]=binding(run)
            if (item.get("limit") and run and item["result"]["name"]=="cancel_entry"
                    and run["state"]=="等待成交" and pending_limit(run)==item["limit"]):
                # Accept only the next revision, same strategy, same order,
                # same position link and zero fills. Cancelling the limit
                # additionally requires two fresh reads in prepare_tool.
                old=item["binding"]
                advanced=(old[0],old[1]+1,"等待成交",*old[3:])
                if advanced==binding(run):
                    item["binding"]=advanced
        require(item["binding"]==binding(run),"原策略已变化")
        if run:
            require(e.valid_run(run) and not run.get("review"),"原开仓消息已改变或策略待核对")
        return run

    def handle(self,item):
        e = self.engine
        event = item["event"]
        mid = event["message_id"]
        def log(*values):
            self.log(mid,*values,peer=event["peer_id"],item=item)
        if "error" in item:
            log("模型服务" if item.get("model_failure") else "AI","拦截",item['error'])
            return
        if item['version']!=self.version:
            log("AI","拦截","模型配置已变更")
            return
        if event["peer_id"]==SWING:
            # Only the engine thread records results and binds decisions in
            # FIFO order, so a preceding draft is visible before the full plan.
            try:
                with self.lock:
                    arm=item["arm"]
                    e.permitted(arm,event)
                    data=item["interpretation"]
                    e.book.remember(event,data)
                    kind=data["kind"]
                    if kind not in swing.ACTIONS | {"plan"}:
                        note="AI 解析，无交易操作"
                        if kind=="review":
                            note="模型选择待核对，没有生成可执行参数，未进入交易所检查"
                        elif kind=="draft":
                            note="只记录预告，等待独立的详细参数单"
                        log(swing.LABELS[kind],"仅分析",note)
                        return
                    result,target=e.swing_route(event,arm)
                    if target and not event.get("reply_to_id"):
                        # A concurrent opening cannot silently disappear on
                        # failed parsing, withdrawal or a very fast close.
                        earlier=[]
                        for previous in item["earlier"]:
                            note=previous.get("data")
                            if note and note["kind"]=="plan":
                                earlier.append(note)
                            elif not note or note["kind"]=="review":
                                coins=swing_ai.assets(swing_ai.clean(previous["text"]))
                                # A failed interpretation might be an opening with an
                                # unfamiliar name. Do not bind a following exit by elimination.
                                require(coins or not arm["rules"].get("ai_aliases"),
                                        "前序消息币种未核实，请回复原参数单")
                                require(data["symbol"] not in coins,"同币前序消息未能核实，请回复原参数单")
                        original=e.book.choose(event,data,item["candidates"],earlier=earlier)
                        require(original["id"]==target["id"]
                                and original["source"]["event_id"]==target["event"]["event_id"],
                                "原单候选在排队期间发生变化，请回复原参数单")
                    if (target and result["name"] in ("cancel_entry","cancel_add") and item.get("reply_source")
                            and target["id"] not in item["bindings"]):
                        self.bind_cancellation(item,target,result["name"])
                    elif target:
                        require(item["bindings"].get(target["id"])==binding(target),
                                "模型解析期间目标策略已变化")
                    item.update(result=result,run_id=target and target["id"],binding=binding(target))
            except Exception as exc:
                log("波段","待核对",e.tool_error(exc))
                return
        result = item["result"]
        if event["peer_id"]==PEER and item.get("reply_source") and result["name"] in ("cancel_entry","cancel_add"):
            try:
                target=primary_target(e,event)
                require(target,"原挂单尚未核实")
                self.bind_cancellation(item,target,result["name"])
            except Exception as exc:
                log("A 群","拦截",e.tool_error(exc))
                return
        action = result['action']
        detail = json.dumps(result['arguments'],ensure_ascii=False) + " " + result.get('risk','')
        if item["arm"] and result["name"] in tools.OPEN:
            detail=f"跟单 {item.get('follow_multiplier',1)}× · "+detail
        if (item['arm'] is None and not e.live and e.signal_rules
                and result['name'] in tools.OPEN):
            try:
                require(e.source.connected.is_set() and 0<=time.time()-event['sent_at']<=120
                        and e.unchanged(event),"消息过期、已修改或采集中断")
                estimate = e.estimate(result['fields'],e.signal_rules)
                require(item['version']==self.version and not e.live and e.unchanged(event)
                        and e.source.connected.is_set() and time.time()-event['sent_at']<=120,
                        "试算期间消息或连接状态改变")
                log(action,"只读试算",detail+" "+json.dumps(estimate,ensure_ascii=False))
            except Exception as exc:
                log(action,"试算跳过",e.tool_error(exc)+" · "+detail)
            return
        if result['name'] in ('review','ignore') or item['arm'] is None:
            log(action,"仅分析",detail)
            return
        try:
            e.execute_tool(item)
        except Exception as exc:
            log(action,"未完成" if e.account_problem or e.group_issue(event["peer_id"]) else "拦截",e.tool_error(exc)+" · "+detail)
            return
        if result["name"] in tools.OPEN:
            run=e.runs.get(e.signal_id(event))
            if run and run.get("reference_limit"):
                detail="不利偏离超过 0.5%，按参考价 "+run["body"]["price"]+" 转限价 · "+detail
            if run and run.get("submit_error_code") is not None:
                log(action,"查单中",run["detail"])
                return
            if run and not run.get("order_id"):
                log(action,"查单中","提交回执未知，按原委托号查询，禁止重发")
                return
            if event["peer_id"]==PEER and not actor(event):
                detail+=(" · 缺少发布者身份，跟进按本群明确授权核验" if item["arm"]["rules"].get("anonymous_followups")
                         else " · 缺少发布者身份，涉及该单的群内跟进将拦截")
        log(action,"已交执行器",detail+" · 请以订单回读及持仓为准")

    def pump(self,allow_entry=True):
        # Give the engine a chance to monitor an open position between actions.
        item,more=self.results.take(allow_entry)
        if item is None:
            return False
        item["handling"]=time.monotonic()
        try:
            self.handle(item)
        finally:
            ev=item["event"]
            with self.lock:
                self.inflight.pop((ev["peer_id"],ev["message_id"]),None)
        if more:
            self.engine.store.wakeup.set()
        return True
