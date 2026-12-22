"""Single-writer trading loop. Persist intent before any exchange write."""
import hashlib
import json
import re
import threading
import time
from decimal import Decimal as D

from .easicoin import (DEFAULT_LEVERAGE, Exchange, ExchangeError, Blocked, RemoteError, dec, number, positive, plan, require,
                       check_mode, position_link, policy, check_signal_limits, UNLIMITED, validate_multiplier)
from .source import PEER, SWING, GROUPS, private_write
from .ledger import Portfolio, migrate, group, verify_pending
from .entry_limits import check_entry, live_exposure, protection_qty
from .groups import Groups
from .multipliers import multiplier_session, multiplier_status, with_multiplier
from . import diagnostics, swing, swing_policy
from .targets import Targets
from .planned_adds import PlannedAdds, ADD_TYPE
from .trial import Trial
from .assistant import Assistant
from .tool_actions import ToolActions


def reason(exc):
    return str(exc) if isinstance(exc, (Blocked, RemoteError)) else "检查失败 · " + type(exc).__name__


def identity(signal):
    data = [signal[k] for k in ('account_id', 'peer_id', 'message_id')]
    return hashlib.sha256('|'.join(data).encode()).hexdigest()[:28]


def fingerprint(fields):
    """Stable 24-hour price signature, separate from the permanent message ID."""
    keys = ('contract_candidate', 'direction', 'entry_type', 'reference_entry',
            'add_entry', 'take_profit', 'stop_loss')
    content = [fields[k] for k in keys]
    for i in range(3, 7):
        if content[i] is not None:
            content[i] = dec(number(content[i]).normalize())
    return hashlib.sha256(json.dumps(content).encode()).hexdigest()


def verify_protection(run, positions, orders):
    """Require active TP and SL coverage, including each partial TP/SL after adding."""
    check_mode(positions)
    link = position_link(run.get('pz_link_id'))
    body = run['body']
    size = positive(run['filled'])
    idx = body['position_idx']
    nonzero = [p for p in positions if number(p['size']) != 0]
    require(len(nonzero) == 1, "没有唯一持仓")
    p = nonzero[0]
    require(p['symbol'] == body['symbol'] and p['position_idx'] == idx and p['side'] == body['side']
            and number(p['size']) == size and p.get('pz_link_id') == link
            and number(p['leverage']) == run['leverage'] and p['position_status'] == "Normal",
            "分仓编号、方向、杠杆、数量或状态有变化")
    sl = positive(body['stop_loss'])
    liq = number(p['liq_price'])
    require((0 <= liq < sl if idx == 1 else liq > sl), "止损价未在强平价之前")
    coverage={}
    seen=set()
    for order in orders:
        kind=order.get("stop_order_type")
        role={'TakeProfit':'tp','PartialTakeProfit':'tp','StopLoss':'sl','PartialStopLoss':'sl'}.get(kind)
        require(role and order.get("order_id") and order['order_id'] not in seen
                and order.get('pz_link_id')==link and order['symbol']==body['symbol']
                and order['position_idx']==idx and order['side']==('Sell' if idx==1 else 'Buy')
                and order['reduce_only'] is True and order['order_status']=='Untriggered'
                and order['trigger_by']=='LastPrice',"存在其他挂单或保护单不匹配")
        seen.add(order['order_id'])
        key=role,positive(order['trigger_price'])
        coverage[key]=coverage.get(key,D(0))+protection_qty(order)
    near=number(run.get("split_qty","0"))
    expected={("sl",sl):size,("tp",positive(body['take_profit'])):size-near}
    if near:
        expected[("tp",positive(run["first_tp"]))]=near
    if coverage!=expected:
        mismatches=[]
        for role,label in (("sl","止损"),("tp","止盈")):
            prices=sorted(price for r,price in set(coverage)|set(expected) if r==role)
            for price in prices:
                actual=coverage.get((role,price),D(0))
                wanted=expected.get((role,price),D(0))
                if actual!=wanted:
                    mismatches.append(f"{label}覆盖不符 · {dec(price)} 应有 {dec(wanted)} 币，查到 {dec(actual)} 币")
        raise Blocked("，".join(mismatches))
    return p


class Engine(Portfolio,Groups,Targets,PlannedAdds,ToolActions,Trial):
    fingerprint = staticmethod(fingerprint)
    tool_error = staticmethod(reason)
    check_protection = staticmethod(verify_protection)
    signal_id = staticmethod(identity)

    def __init__(self, directory, source):
        self.source = source
        self.store = source.store
        self.db = self.store.db
        self.guard = threading.RLock()
        self.stopping = threading.Event()
        self.stop_epoch = 0
        self.revoking = {g:threading.Event() for g in GROUPS}
        self.revoked_adds = set()
        self.deferred_controls = {}
        self.last_protection = {}
        self.probe_lock = threading.Lock()
        self.stream = None
        self.trial_job = None
        self.credential = directory / "easicoin.json"
        self.client = None
        self.balance = None
        self.armed = None
        self.pending_resume = None
        self.resume_note = ""
        self.resume_retry = 0
        self.heartbeat = None
        self.recovery = {}
        self.restored_at = None
        self.account_problem = ""
        self.group_faults = {}
        rules_path = directory / "signal-rules.json"
        self.signal_rules = (policy(json.loads(rules_path.read_text()),allow_signal_size=True)
                             if rules_path.exists() else None)
        if self.credential.exists():
            self.client = Exchange(**json.loads(self.credential.read_text()))
        with self.store.lock, self.db:
            self.db.executescript("""
              CREATE TABLE IF NOT EXISTS decisions (
                id TEXT PRIMARY KEY, fingerprint TEXT, ts INTEGER, mid TEXT,
                symbol TEXT, status TEXT, detail TEXT);
              CREATE INDEX IF NOT EXISTS same_signal ON decisions(fingerprint, ts);
              CREATE TABLE IF NOT EXISTS current_run (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT);
              CREATE TABLE IF NOT EXISTS live_state (
                id INTEGER PRIMARY KEY CHECK(id=1), authorization TEXT, problem TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS writes (
                seq INTEGER PRIMARY KEY, ts INTEGER, id TEXT, action TEXT, payload TEXT);
            """)
            self.cursor = self.maxseq()
            self.runs = migrate(self.db)
            live = self.db.execute("SELECT authorization,problem FROM live_state WHERE id=1").fetchone()
            self.account_problem = live["problem"] if live else ""
            legacy = not self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='group_faults'").fetchone()
            self.db.execute("CREATE TABLE IF NOT EXISTS group_faults(peer TEXT PRIMARY KEY, detail TEXT NOT NULL)")
            self.group_faults = dict(self.db.execute("SELECT peer,detail FROM group_faults"))
            if legacy and self.legacy_order_alert():
                # The same fault was stored twice by the pre-isolation engine. Keep
                # the durable strategy alert and revoke stale restart permissions.
                self.db.execute("UPDATE live_state SET authorization=NULL,problem='' WHERE id=1")
                self.db.execute("UPDATE group_state SET authorization=NULL")
                self.account_problem=""
                live=None
        # A persisted arm grants new signals only after fresh account verification.
        # Retain a recovery candidate only for previously managed, stable positions.
        orphaned=set()
        for old in self.runs.values():
            if old.get("review"):
                continue
            if not old.get("event",{}).get("account_id"):
                orphaned.add(group(old))  # unscoped pre-ledger state
            elif (not old.get("manual") and old["state"]=="持仓中" and old.get("pz_link_id")
                    and old.get("order_id") and old.get("ai_plan") and old.get("original_rules")
                    and not any(old.get(k) for k in ("management_stopped","intent","exit_body","install_targets","protecting_half"))):
                self.recovery[old["id"]]=dict(old)
            old.setdefault("prior_state",old["state"])
            old.update(review=True,can_add=False,state="人工核对",
                       detail="重启时原仓单未核实，禁止重放委托")
        if self.account_problem or self.group_issue(PEER) or PEER in orphaned or self.source.paused.exists():
            self.persist_live(None)
        elif live and live['authorization'] is not None:
            self.pending_resume = live['authorization']
            self.resume_note = "等待 SafeW 连接和 AI 就绪"
        self.load_groups(directory,orphaned)
        for rid,r in list(self.recovery.items()):
            if (self.pending_resume if group(r)==PEER else self.swing_pending):
                self.runs[rid].update(recovery_pending=True,detail="重启后等待逐仓核实持仓与保护")
            else:
                self.recovery.pop(rid)
                if (not r.get("can_add") or (r.get("add_plan") or {}).get("cancel_at")) and self.resume_withdrawal(r):
                    continue
                # Retain explicit discontinuity across any future fresh authorization.
                self.save(dict(self.runs[rid]),"人工核对","无连续授权，未自动恢复原分仓")
        # Manual handoff needs the exact pre-shutdown revision.
        self.ai = Assistant(directory,self)
        self.worker = threading.Thread(target=self.loop, daemon=True, name="signal-engine")

    def legacy_order_alert(self):
        if self.account_problem!="自动交易已暂停，请立即核对交易所仓位、挂单和保护 · 订单列表格式异常":
            return False
        flagged=[r for r in self.runs.values() if r.get("review")]
        return (len(flagged)==1 and group(flagged[0])==PEER and flagged[0].get("version")==1
                and flagged[0].get("pz_link_id") and flagged[0].get("state")=="人工核对"
                and flagged[0].get("detail")==self.account_problem)

    @property
    def problem(self):
        """Compatibility summary for callers that only display one error."""
        with self.guard:
            return (self.account_problem or self.group_issue(PEER) or self.group_issue(SWING)
                    or next((r.get("detail") or "策略待核对" for r in self.runs.values() if r.get("review")),""))

    @problem.setter
    def problem(self,value):
        self.account_problem=value

    def group_issue(self,peer):
        """Group authorization faults only. Individual reviews live on their runs."""
        with self.guard:
            return self.group_faults.get(peer,"")

    def check_new_risk(self,peer,*,target=None):
        with self.guard:
            require(peer in GROUPS and not self.account_problem,"账户核验未通过，暂停新增风险")
            require(not self.group_issue(peer),"本群授权核验未通过")
            if target is not None:
                # Only an addition has an existing target. A sibling's alert
                # must not change the trading permissions of this strategy.
                current=self.runs.get(target["id"])
                require(current and group(current)==peer and current["version"]==target.get("version")
                        and current["state"]=="持仓中" and current.get("can_add")
                        and not current.get("manual") and not current.get("review")
                        and current.get("pz_link_id") and current["pz_link_id"]==target.get("pz_link_id"),
                        "补仓目标已变化、已停补或待核对")

    def maxseq(self):
        with self.store.lock:
            return self.db.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]

    def step_status(self):
        steps=self.recent_steps()
        for step in steps:
            if step["done"] and step["state"]=="已结束":
                row=self.db.execute("""SELECT json_extract(value,'$.trade_fees'),
                            json_extract(value,'$.budget_plan.loss_usdt')
                        FROM strategy_runs WHERE id=? AND active=0""",(step["run_id"],)).fetchone()
                if row and row[0] is not None:
                    step.update(trade_fees=row[0],budget=row[1])
        return steps

    def status(self):
        with self.guard, self.store.lock:
            logs = [dict(r) for r in self.db.execute(
                "SELECT ts,mid,symbol,status,detail,peer FROM decisions ORDER BY rowid DESC LIMIT 20")]
            return dict(stream=self.stream.status() if self.stream else None,configured=bool(self.client), heartbeat_age=self.heartbeat_age(), recovery_count=len(self.recovery), balance=self.balance, signal_rules=self.signal_rules,
                        fixed_loss_supported=True, add_mode=self.armed and self.armed.get("add_mode"),
                        entry_defaults=dict(position_mode="Separate",margin_mode="Cross",leverage=DEFAULT_LEVERAGE),
                        auto_resume=self.armed is not None or self.pending_resume is not None,
                        resume_pending=self.pending_resume is not None, resume_note=self.resume_note,
                        restored_at=self.restored_at,
                        armed=self.armed is not None, rules=self.armed and self.armed['rules'],
                        steps=self.step_status(), problem=self.account_problem, current=self.run and diagnostics.public_run(self.run), logs=logs,
                        group_problems={peer:self.group_issue(peer) for peer in GROUPS},
                        group_faults=dict(self.group_faults),
                        runs=[diagnostics.display(r,self.arm_for(group(r)),self.last_protection.get(r["id"]))
                              for r in self.runs.values()],
                        any_live=self.live, b_pending=bool(self.swing_pending), **multiplier_status(self.armed))

    def connect(self, key, secret):
        with self.guard:
            if key or secret:
                require(not self.live and not self.runs and not self.trial_job and self.pending_resume is None and not self.swing_pending,
                        "更换交易账户前必须停止授权并核清全部策略")
            if not (key or secret):
                require(self.client, "请先填写密钥")
                client = self.client
            else:
                require(all(isinstance(v, str) and re.fullmatch(r'[!-~]{6,256}', v) for v in (key,secret)),
                        "密钥不完整或含空格")
                client = Exchange(key, secret)
            self.balance = None
            total, available = client.wallet()
            if key:
                private_write(self.credential, {"key":key, "secret":secret})
            self.client = client
            self.balance = dict(total=dec(total), available=dec(available), ts=int(time.time()))

    def check(self, symbol):
        with self.guard:
            require(not self.live and not self.runs and self.client, "请先连接账户，并在空闲状态检查")
            require(re.fullmatch("[A-Z][A-Z0-9]{0,19}USDT", symbol), "请填写一个 USDT 合约")
            return self.client.check(symbol)

    def check_rules(self, rules):
        saved = self.signal_rules
        if saved:
            ceiling=saved.get("max_strategies",UNLIMITED)
            cap=rules.get("max_strategies",UNLIMITED)
            if ceiling!=UNLIMITED:
                require(cap!=UNLIMITED and cap<=ceiling,"A 群并发超出服务器上限")
            require(set(rules['symbols']) <= set(saved['symbols']),"合约超出服务器允许名单")
            require(rules['leverage'] <= saved['leverage'],"杠杆超过服务器上限")
            if 'loss_usdt' in saved:
                require('loss_usdt' in rules and positive(rules['loss_usdt']) <= positive(saved['loss_usdt']),
                        "必须按止损金额计算且预算不能超过服务器上限")
            if saved['percent'] is not None and 'loss_usdt' not in rules:
                require(rules['percent'] is not None and positive(rules['percent'])<=positive(saved['percent']),
                        "仓位超过服务器上限")

    def authorization(self, rules, account, follow_multiplier=1):
        """Bind restart consent to the account, group and exact rules, without storing credentials."""
        require(self.client and self.client.key and account, "无法核实实盘授权的账户")
        grant=dict(version=1, account=account, peer=PEER, rules=rules, server_rules=self.signal_rules, add_mode=ADD_TYPE,
                   leverage=DEFAULT_LEVERAGE, key_id=hashlib.sha256(self.client.key.encode()).hexdigest())
        return with_multiplier(grant,follow_multiplier)

    def persist_live(self, authorization):
        with self.store.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO live_state(id,authorization,problem) VALUES(1,?,?)",
                            (json.dumps(authorization) if authorization is not None else None,self.account_problem))

    def resume_rules(self, pending):
        saved = json.loads(pending)
        rules = saved['rules']
        # A pre-upgrade authorization with no count explicitly meant one.
        # Never expand an old live grant on restart. The missing server ceiling
        # itself imposed no such restriction.
        rules.setdefault("max_strategies",1)
        if isinstance(saved.get("server_rules"),dict):
            saved["server_rules"].setdefault("max_strategies",UNLIMITED)
        # Round-trip the saved values through the same policy parser as /arm.
        raw = dict(rules, symbols=','.join(rules['symbols']))
        if 'loss_usdt' in rules:
            raw['sizing'] = 'fixed_loss'
        elif rules['percent'] is None:
            raw['sizing'] = 'signal'
        checked = policy(raw, allow_signal_size=True)
        expected=self.authorization(checked,self.source.account_id,saved.get("follow_multiplier",1))
        if "add_mode" not in saved:
            # Legacy grants never left an add working while the server was down.
            expected.pop("add_mode")
        require(saved == expected,
                "账号、群、交易所密钥或交易规则有变化，已取消自动恢复")
        self.check_rules(checked)
        return checked

    def resume_if_ready(self):
        with self.guard:
            pending = self.pending_resume
            if pending is None or self.stopping.is_set() or self.armed or self.account_problem or self.group_issue(PEER):
                return
            if self.source.paused.exists():
                self.disarm(PEER)
                return
            if not self.ai.enabled or not self.ai.client:
                self.fail_group(PEER,"AI 配置不可用，已取消 A 群自动恢复")
                return
            if not self.source.ready(PEER) or not self.ai.ready(PEER):
                self.resume_note = "等待 SafeW 连接和 AI 就绪"
                return
            if time.monotonic() < self.resume_retry:
                return
            try:
                rules = self.resume_rules(pending)
            except Exception as exc:
                self.fail_group(PEER,"A 群实盘授权核对失败 · "+reason(exc))
                return
            client = self.client
            self.resume_note = "正在重新验证合约账户余额"
        # Never hold the stop lock across an exchange request.
        try:
            total, available = client.wallet()
        except Exception as exc:
            with self.guard:
                if self.pending_resume is not pending or self.stopping.is_set():
                    return
                if isinstance(exc,RemoteError) and not isinstance(exc,ExchangeError):
                    self.resume_retry = time.monotonic()+15
                    self.resume_note = "无法读取账户余额，15 秒后重试"
                else:
                    self.fail_group(PEER,"A 群恢复时账户核验失败 · "+reason(exc))
            return
        with self.guard:
            if self.pending_resume is not pending or self.stopping.is_set():
                return
            if not self.source.ready(PEER) or not self.ai.ready(PEER):
                return
            try:
                require(self.client is client, "核对期间授权信息改变")
                self.balance = dict(total=dec(total), available=dec(available), ts=int(time.time()))
                self.arm(rules, restoring=True)
            except Exception as exc:
                if self.pending_resume is pending:
                    self.fail_group(PEER,"A 群恢复核验失败 · "+reason(exc))

    def arm(self, rules, *, restoring=False, follow_multiplier=1):
        with self.guard:
            require(restoring == (self.pending_resume is not None), "正在自动恢复，请先停止跟单")
            add_mode=ADD_TYPE
            if restoring:
                require(validate_multiplier(follow_multiplier)==1 and rules==self.resume_rules(self.pending_resume),
                        "A 群恢复授权不一致")
                saved=json.loads(self.pending_resume)
                follow_multiplier=saved.get("follow_multiplier",1)
                add_mode=saved.get("add_mode")
            multiplier=multiplier_session(follow_multiplier)
            self.check_rules(rules)
            require(DEFAULT_LEVERAGE <= rules['leverage'], "默认杠杆超过跟单上限")
            if rules['percent'] is None and 'loss_usdt' not in rules:
                require(self.signal_rules and self.ai.enabled,"按信号仓位需要服务器规则并启用 AI")
            self.check_new_risk(PEER)
            require(not self.armed and not self.trial_job,"A 群已开启或存在待处理测试")
            self.check_held(PEER,rules)
            require(not self.stopping.is_set(), "服务正在停止")
            require(self.client and self.balance and self.source.ready(PEER), "请先验证余额并连接群聊")
            require(self.worker.is_alive(), "执行线程未启动")
            require(self.ai.ready(PEER), "请先配置并启用 AI，确认分析线程正常")
            account = self.source.account_id
            if not restoring:
                self.persist_live(self.authorization(rules,account,follow_multiplier))
            # A restored session must never inherit a previous signal cursor or timestamp.
            self.armed = dict(since=time.time(), cursor=self.maxseq(), rules=rules, account=account,
                              add_mode=add_mode, **multiplier,
                              key_id=hashlib.sha256(self.client.key.encode()).hexdigest())
            self.pending_resume = None
            self.resume_note = ""
            self.restored_at = int(self.armed['since']) if restoring else None
            self.store.wakeup.set()

    def save(self,run,state,detail,*,done=False):
        # A fill read may have been in flight at /stop. A stale copy must
        # never resurrect the old add plan after a new authorization.
        with self.guard:
            rid=run["id"]
            if rid in self.revoked_adds:
                run["can_add"]=False
            diagnostics.mark_progress(run,state,time.time())
            # Capture the exact receive boundary while committing terminal
            # state. Queued B commands still saw the old candidate set.
            with self.store.lock:
                if done:
                    run["ended_after_seq"]=self.maxseq()
                updated=super().save(run,state,detail,done=done)
            if done or run.get("review"):
                self.deferred_controls.pop(rid,None)
            if done:
                self.revoked_adds.discard(rid)
                self.last_protection.pop(rid,None)
            return updated

    def disarm(self,peer=None,*,stop_manual=True):
        groups=tuple(GROUPS) if peer is None else (peer,)
        for g in groups:
            self.revoking[g].set()
        try:
            self._disarm(peer,stop_manual=stop_manual)
        finally:
            for g in groups:
                self.revoking[g].clear()

    def _disarm(self,peer,*,stop_manual):
        with self.guard:
            self.cancel_recovery(peer)
            for r in list(self.runs.values()):
                if ((peer is None or group(r)==peer) and not r.get("manual")
                        and not r.get("review") and r.get("can_add")):
                    self.revoked_adds.add(r["id"])
                if ((peer is None or group(r)==peer) and not r.get("review") and not r.get("manual")
                        and r.get("can_add") and r.get("state")=="持仓中"):
                    self.save(dict(r,can_add=False),r["state"],"已停止补仓，保留已有保护")
            # Only B and the test ticket use this epoch. A has its own arm identity.
            if peer in (None,SWING):
                self.stop_epoch+=1
            if stop_manual and peer in (None,SWING):
                for r in list(self.runs.values()):
                    if r.get("manual") and not r.get("management_stopped"):
                        self.save(dict(r,management_stopped=True,review=True),"人工核对","已停止单笔保护管理，现有仓单仍在交易所")
            if peer in (None,SWING):
                self.swing_arm=None
                self.swing_pending=None
                self.swing_retry=0
                self.swing_resume_note=""
                self.persist_swing(None)
            if peer==SWING:
                self.store.wakeup.set()
                return
            self.armed = None
            self.pending_resume = None
            self.resume_note = ""
            self.restored_at = None
            self.persist_live(None)
            self.store.wakeup.set()

    def shutdown(self):
        """End only the in-memory session on process exit. /stop revokes restart consent."""
        self.stopping.set()
        with self.guard:
            self.armed = self.swing_arm = None
            self.store.wakeup.set()

    def audit(self, run, action, payload):
        with self.store.lock, self.db:
            self.db.execute("INSERT INTO writes(ts,id,action,payload) VALUES(?,?,?,?)",
                            (int(time.time()),run['id'],action,json.dumps(payload)))

    def fail_group(self,peer,detail):
        with self.guard,self.store.lock,self.db:
            require(peer in GROUPS,"无效告警来源")
            self.db.execute("INSERT OR REPLACE INTO group_faults VALUES(?,?)",(peer,detail))
            self.group_faults[peer]=detail
            self.disarm(peer,stop_manual=False)

    def fail(self,detail,run_id=None):
        with self.guard:
            if run_id is not None:
                run=self.runs.get(run_id)
                if not run:
                    return
                if not run.get("review"):
                    self.save(dict(run,can_add=False,review=True,prior_state=run["state"]),
                              "人工核对",detail)
                return
            self.account_problem=detail
            self.disarm()
            for r in list(self.runs.values()):
                if not r.get("review"):
                    self.save(dict(r,review=True,can_add=False,prior_state=r["state"]),"人工核对",detail)

    def resolve(self,run_id=None,peer=None):
        with self.guard:
            require(not self.trial_job,"单笔委托尚待确认")
            if (peer is None and not run_id and not self.runs and not self.account_problem
                    and not self.live and len(self.group_faults)==1):
                peer=next(iter(self.group_faults))
            if peer is not None:
                require(not run_id and peer in self.group_faults and not self.arm_for(peer)
                        and not any(not r.get("review") for r in self.runs_for(peer)),
                        "请先核对本群策略和授权状态")
                with self.store.lock,self.db:
                    self.db.execute("DELETE FROM group_faults WHERE peer=?",(peer,))
                self.group_faults.pop(peer,None)
                return
            if run_id:
                require(run_id in self.runs,"当前没有待核对告警")
                rows=[self.runs[run_id]]
            else:
                require(not self.live and self.problem,"请先停止实盘再核对账户")
                rows=list(self.runs.values())
            require(all(r.get('review') and not r.get("recovery_pending") for r in rows),"必须逐笔核对未结策略")
            for r in rows:
                self.verify_flat(r)
                self.save(dict(r),"已解除","用户核对，目标策略没有余仓和残留委托",done=True)
            if not run_id and not self.runs:
                self.account_problem=""
                self.persist_live(None)

    def unchanged(self, event):
        with self.store.lock:
            row = self.db.execute("""SELECT count(*),max(event_id) FROM events
                 WHERE account_id=? AND peer_id=? AND message_id=?""",
                 (event['account_id'], event['peer_id'], event['message_id'])).fetchone()
            return row[0] == 1 and row[1] == event['event_id']

    def permitted(self, arm, event, *, adding=False):
        require(arm and arm is self.arm_for(event["peer_id"]) and self.source.ready(event["peer_id"]) and not self.stopping.is_set(),
                "跟单已关闭或采集中断")
        require(not self.revoking[event["peer_id"]].is_set(), "本群正在停止跟单")
        require(not self.source.paused.exists(), "采集已暂停，停止执行新指令")
        require(self.client and self.client.key and
                arm.get("key_id")==hashlib.sha256(self.client.key.encode()).hexdigest(),
                "交易账户凭据与本群授权不符")
        require(self.ai.ready(event["peer_id"]), "AI 未就绪，停止执行新指令")
        require(arm["account"] == event["account_id"] == self.source.account_id and event['peer_id'] in GROUPS,
                "消息来源不符")
        if not adding:
            require(event.get("capture_epoch",self.source.epoch)==self.source.epoch,
                    "采集会话已变化，断线前的指令失效")
            require(arm['since'] < event['sent_at'] <= time.time() and time.time()-event['sent_at'] <= 120,
                    "开启前或超过 120 秒的信号")
        require(self.unchanged(event), "消息已编辑、撤回或发生冲突")

    def record(self, event, fields, status, detail, fp=None):
        with self.store.lock, self.db:
            return self.db.execute("INSERT OR IGNORE INTO decisions(id,fingerprint,ts,mid,symbol,status,detail,peer) VALUES(?,?,?,?,?,?,?,?)",
                (identity(event), fp, int(time.time()), event['message_id'],
                 fields['contract_candidate'] if fields else '',status,detail,event['peer_id'])).rowcount

    def accept(self, seq, event):
        peer=event.get("peer_id")
        if (peer not in GROUPS or event.get("account_id")!=self.source.account_id
                or event.get("capture_origin")!="live"):
            return
        detail=None
        if event.get("capture_epoch",self.source.epoch)!=self.source.epoch:
            detail="采集会话已变化，断线前的指令失效"
        elif event.get("event_kind")!="message_upsert":
            detail="非新消息或撤回事件"
        elif event.get("edited_at") or event.get("change_hint")!="new":
            detail="消息非首次发布或有编辑"
        elif event.get("indirect"):
            detail="非直接发布的消息"
        elif event.get("reply_to_peer_id",peer)!=peer:
            detail="引用了其他群的消息"
        if detail:
            self.ai.log(event.get("message_id","-"),"接收","跳过",detail,peer,item={"event":event})
            return
        self.ai.submit(seq, event)

    def check_duplicate(self,f):
        peer=SWING if f.get('swing') else PEER
        self.check_new_risk(peer)
        with self.store.lock:
            # Older versions reserved the signature during preflight. Ignore
            # only proven pre-submit failures, never an uncertain exchange write.
            prior=self.db.execute("""SELECT peer,mid,status FROM decisions d
                WHERE fingerprint=? AND ts>=?
                AND (COALESCE(status,'') NOT IN ('检查中','拦截')
                     OR EXISTS (SELECT 1 FROM writes w WHERE w.id=d.id))
                ORDER BY (peer=?) DESC, ts DESC LIMIT 1""",
                (fingerprint(f),int(time.time())-86400,peer)).fetchone()
        if prior:
            reference=f" · 原{'A' if prior[0]==PEER else 'B'}群 #{prior[1]}，状态 {prior[2]}"
            require(prior[0]!=peer,"24 小时内重复开仓信号"+reference)
            require(self.swing_rules and self.swing_rules['allow_mirror'],"跨群重复信号，需人工核对"+reference)
        active=[r for r in self.runs_for(peer) if not r.get("review") or r.get("recovery_pending")]
        if self.swing_arm:
            total=self.swing_arm["rules"]["max_total"]
            require(total==UNLIMITED or sum(not r.get("review") or bool(r.get("recovery_pending")) for r in self.runs.values())<total,
                    "已达账户策略上限")
        if peer==PEER:
            cap=(self.armed or {}).get("rules",{}).get("max_strategies",UNLIMITED)
            require(cap==UNLIMITED or len(active)<cap,"已达 A 群并发策略上限")
            label=f.get("strategy_label")
            if label and not (self.armed or {}).get("rules",{}).get("reuse_labels"):
                for r in active:
                    old=r["fields"]
                    if old.get("strategy_label")!=label:
                        continue
                    # The visible label is a routing hint. A genuinely distinct
                    # entry can coexist, but a bare target revision is ambiguous.
                    same=(old["contract_candidate"]==f["contract_candidate"] and
                          old["direction"]==f["direction"] and
                          number(old["reference_entry"])==number(f["reference_entry"]))
                    require(not same,"A 群已有相同策略编号和入场参数，无法排除更新旧单")
        else:
            cap=self.swing_rules["max_group"]
            require(cap==UNLIMITED or len(active)<cap,"B 群并发超限")
            per_symbol=self.swing_rules["max_symbol"]
            if per_symbol!=UNLIMITED:
                require(sum(r["body"]["symbol"]==f["contract_candidate"] for r in active)<per_symbol,
                        "B 群单合约并发超限")

    def enter_signal(self,event,f,arm,ai_plan,sources=()):
        require(ai_plan and ai_plan.get("body"),"缺少已核验的 AI 开仓计划")
        self.check_duplicate(f)
        # Consume the message ID even if the final quote fails. Reserve its
        # price signature only at the durable submit boundary in open_leg.
        require(self.record(event,f,"检查中","正在核对账户及行情"),"重复消息已被处理")
        run=dict(id=identity(event),event=swing.source(event),sources=sources,
                 fields=f,ai_plan=ai_plan,original_rules=arm["rules"],filled="0",leg=1,
                 follow_multiplier=validate_multiplier(ai_plan.get("follow_multiplier",1)),
                 can_add=bool(f["add_entry"]) and 'loss_usdt' not in arm['rules'] and arm.get("add_mode")==ADD_TYPE)
        if run["can_add"]:
            run["add_mode"]=ADD_TYPE
        try:
            self.permitted(arm,event)
            self.open_leg(arm,run)
        except Exception as exc:
            if run["id"] in self.runs:
                self.fail("提交状态需核对 · "+reason(exc),run["id"])
            else:
                self.save(dict(run,body=ai_plan["body"]),"拦截",reason(exc),done=True)
            raise

    def prepare(self, f, rules, *, run=None, qty_cap=None, estimate_cap=None, keep_reference_limit=False,
                follow_multiplier=1):
        follow_multiplier=validate_multiplier(follow_multiplier)
        symbol=f["contract_candidate"]
        if not f.get("swing"):
            self.check_rules(rules)
            check_signal_limits(f,rules)
        self.check_new_risk(SWING if f.get("swing") else PEER,target=run)
        x=self.client
        require(x is not None,"未连接交易所，无法试算")
        instrument=getattr(x,"fresh_instrument",x.instrument) if qty_cap is not None else x.instrument
        info=instrument(symbol)
        risks=x.risk(symbol)
        wallet=x.wallet()
        # A single-strategy preview keeps its original no-position-query path.
        multi=bool(f.get("swing") or self.swing_arm or run or self.runs or
                   (self.armed and rules.get("max_strategies",UNLIMITED)!=1))
        positions=x.positions(symbol) if multi else None
        ticker=x.ticker(symbol)
        if f.get("swing"):
            arm=self.swing_arm
            # This opt-in is attached to an actual B session, never to a signal,
            # an account-wide default, an older grant or a simulated preview.
            active=arm if run is None and arm and arm["rules"] is rules else {}
            checked=swing_policy.with_leverage(f,rules,positions,run=run,limits=info["leverage_filter"],
                                                conservative_margin=active.get("conservative_margin") is True,
                                                estimate_at_max=active.get("estimate_at_max") is True)
            order=swing_policy.size(f,checked,wallet,info,risks,ticker,run=run,qty_cap=qty_cap,
                                    planned=ADD_TYPE if run else None,
                                    keep_reference_limit=keep_reference_limit,
                                    estimate_cap=estimate_cap,follow_multiplier=follow_multiplier)
        else:
            order=plan(f,rules,wallet,info,risks,ticker,adding=bool(run),planned=ADD_TYPE if run else None,
                       budget=run and run["margin"],qty_cap=qty_cap,estimate_cap=estimate_cap,
                       follow_multiplier=follow_multiplier)
        if 'loss_usdt' in rules and self.signal_rules and self.signal_rules['percent'] is not None:
            require(positive(order['notional'])*100<=positive(wallet[0])*positive(self.signal_rules['percent'])*order['leverage'],
                    "按止损金额计算的保证金超过服务器上限")
        cap=self.swing_arm and self.swing_arm["rules"].get("total_loss")
        symbols={r["body"]["symbol"] for r in self.runs.values()} if cap else ()
        check_entry(x,order,positions,ticker,risks,wallet[1],add_price=f.get("add_entry"),
                    adding=bool(run),total_loss=cap,other_symbols=symbols)
        return order

    def estimate(self, fields, rules, *, follow_multiplier=1):
        """Read-only quote. No live strategy or exchange write."""
        require(not self.live and not self.account_problem, "实盘运行或账户有待核对项，暂停试算")
        order = self.prepare(fields,rules,follow_multiplier=follow_multiplier)
        result = dict(跟单倍率=follow_multiplier,基础首仓币数=order['base_qty'],
                      首仓币数=order['body']['qty'],每笔保证金USDT=order['margin'],
                      账户设置假定=f"分仓＋全仓 {order['leverage']} 倍，"+("已核对交易所合约敞口" if "existing" in order else "首仓前不查询持仓"),
                      预计维持保证金USDT=order['maintenance_estimate'])
        if 'loss_usdt' in rules:
            result.update(止损预算USDT=order['loss_usdt'], 预计止损损失USDT=order['stop_loss_estimate'],
                          补仓="不补仓")
        else:
            result.update(预计补仓币数=order['add_qty'], 预计止损损失USDT含计划补仓=order['stop_loss_estimate'])
        return result

    def open_leg(self, arm, run):
        x, f = self.client, run['fields']
        event, adding = run['event'], run['leg']==2
        epoch=self.source.epoch
        with self.guard:
            # A concurrently enabled account loss ceiling requires a fresh preflight.
            risk_cap=self.swing_arm and self.swing_arm["rules"].get("total_loss")
            risk_arm=self.swing_arm
        # An add follows the final submitted first-leg plan, not an earlier
        # quote that may have allowed more coins.
        initial = run.get("budget_plan") or run["ai_plan"]
        multiplier=validate_multiplier(initial.get("follow_multiplier",1))
        require(multiplier==validate_multiplier(run.get("follow_multiplier",1)), "策略跟单倍率与原计划不符")
        qty_cap = initial['add_qty'] if adding else initial['body']['qty']
        estimate_cap=positive(initial["stop_loss_estimate"])
        if adding and not f.get("swing"):
            estimate_cap=positive(qty_cap)*abs(positive(f["add_entry"])-positive(f["stop_loss"]))
        order = self.prepare(f, arm["rules"], run=run if adding else None,
                             qty_cap=qty_cap,estimate_cap=estimate_cap,follow_multiplier=multiplier,
                             keep_reference_limit=not adding and initial.get("reference_limit") is True)
        require(order["follow_multiplier"]==multiplier,"复查时跟单倍率发生变化")
        fixed_loss = 'loss_usdt' in arm['rules'] or f.get("swing")
        budget_key = 'loss_usdt' if fixed_loss else 'margin'
        same_budget=number(order[budget_key])==number(initial[budget_key])
        if adding and f.get("swing"):
            same_budget=positive(order["loss_usdt"])<=positive(initial["loss_usdt"])
        expected_lev=initial["leverage"]
        if expected_lev is None:
            require(f.get("swing") and initial.get("margin_leverage"),"缺少首仓保证金估算记录")
            if adding:
                # The initial estimate was never a commitment to a leverage.
                # From the first fill onward only this split's verified value applies.
                expected_lev=positive(run.get("leverage"))
            elif order["leverage"] is not None:
                # A real setting may have appeared during the two reads.
                expected_lev=order["leverage"]
            elif not initial.get("estimate_at_max"):
                require(order.get("margin_leverage")==initial["margin_leverage"],"复查时合约最低杠杆发生变化")
        if not adding:
            # An estimate may move between tiers after a partial fill on
            # another position. Both quotes independently checked the wallet.
            require(bool(initial.get("estimate_at_max"))==bool(order.get("estimate_at_max")),
                    "复查时保证金估算方式发生变化")
        require(order['leverage']==expected_lev,"复查时杠杆已变化或无法核实，未提交委托")
        require(same_budget,"复查时预算发生变化")
        require(positive(order["stop_loss_estimate"])<=estimate_cap,"复查时预计止损损失超过原计划")
        if adding:
            require(positive(order['body']['qty'])<=positive(qty_cap),"超过计划补仓数量")
        else:
            expected = initial['body']
            expected_add=initial["add_qty"]
            if expected['order_type']=='Market':
                qty = order['body']['qty']
                require(positive(qty)<=positive(qty_cap),"超过计划首仓数量")
                expected = dict(expected,qty=qty)
                if order.get("reference_limit") is True:
                    # The second quote can cross the threshold. Only this one
                    # transition is allowed; compare every other field as usual.
                    require(f.get("swing") and f.get("disclaimer_plan") is True
                            and arm["rules"].get("disclaimer_plan") is True
                            and f["entry_type"]=="MARKET","未授权按参考价转限价")
                    expected.update(order_type="Limit",time_in_force="GoodTillCancel",
                                    price=dec(positive(f["reference_entry"])))
                if f.get("swing") and expected_add is not None:
                    require(positive(expected_add)==positive(qty_cap),"原补仓数量与首仓不符")
                    expected_add=qty
            require(order['body']==expected and order['add_qty']==expected_add,
                    "复查时数量或委托参数已变化")
        body = order['body']
        symbol = body['symbol']
        if adding:
            # A protection failure is a strategy fault. It must not be reported
            # as a harmless missed trigger while leaving the strategy enabled.
            try:
                position,children=self.holding(run)
                if f.get("swing"):
                    swing_policy.verify_add(run,order,position)
                run['prior_children']=[o['order_id'] for o in children]
                body["pz_link_id"] = position_link(run['pz_link_id'])
            except swing_policy.CostChanged:
                raise
            except Blocked as exc:
                raise RemoteError("补仓前保护复查失败，请核对交易所") from exc
            # The market can cross the second price during the protection reads.
            latest = x.ticker(symbol)
            last = positive(latest["last_price"])
            level = positive(body["price"] if f.get("dual_entry") else body["trigger_price"])
            target = positive(order.get("first_tp") or body["take_profit"])
            require(latest.get("symbol")==symbol and
                    (level < last < target if body["side"]=="Buy" else target < last < level),
                    "提交前行情已触及补仓价或止盈价，禁止追单")
            if f.get("dual_entry"):
                bid,ask=positive(latest.get("bid_price")),positive(latest.get("ask_price"))
                require(bid<=ask and (level<ask<target if body["side"]=="Buy" else target<bid<level),
                        "第二档限价已可成交或报价异常，禁止追单")
        body["order_link_id"] = "sw" + run["id"] + str(run["leg"])
        if not adding:
            run["budget_plan"]=order
        run = dict(run, **order, baseline=run['filled'], cancel=False, order_id=None,
                   submitted=time.time(),started=run.get('started',time.time()), misses=0)
        for key in ("submit_error_code","readback_filled","max_exec_qty"):
            run.pop(key,None)
        with self.guard:
            self.permitted(arm,event,adding=adding)
            require(self.client is x and self.source.epoch==epoch, "交易账户或采集会话已变化")
            require(risk_cap==(self.swing_arm and self.swing_arm["rules"].get("total_loss"))
                    and (not risk_cap or risk_arm is self.swing_arm)
                    and (adding or not self.swing_arm or "existing" in order),
                    "复查时账户风险限制发生变化，未提交委托")
            require(not adding or run["id"] not in self.revoked_adds,"原授权的补仓已停止")
            if adding:
                self.check_new_risk(group(run),target=run)
            else:
                # A different message may have finished its quote first.
                # Serialize the final duplicate check and signature reservation.
                self.check_duplicate(f)
            if f.get("swing"):
                if order.get("estimate_at_max"):
                    require(not adding and arm.get("estimate_at_max") is True and order.get("margin_leverage")
                            and order.get("entry_leverage_cap") and order.get("margin_required"),
                            "未授权或未完成首仓最高倍数估算")
                elif order["leverage"] is None:
                    require(not adding and arm.get("conservative_margin") is True
                            and order.get("margin_leverage") and order.get("entry_leverage_cap"),
                            "未授权或未完成首仓保守估算")
                self.verify_sources(arm,run.get("sources",[]),fresh=not adding)
                if not adding:
                    checked,_=self.swing_route(event,arm)
                    require(checked["fields"]==f and checked["sources"]==run["sources"],"开仓证据发生变化")
                    run["first_loss"]=order["leg_loss"]
            if adding:
                if self.awaiting_control(run) or self.pending_protection():
                    return
                self.submit_plan(run,order)
                return
            self.save(run,"提交中","已保存委托意图")
            self.audit(run,"创建订单",body)
            if not adding:
                with self.store.lock,self.db:
                    saved=self.db.execute("UPDATE decisions SET fingerprint=? WHERE id=? AND fingerprint IS NULL",
                                          (fingerprint(f),run["id"]))
                    require(saved.rowcount==1,"无法登记首仓去重记录，取消提交")
            try:
                run["order_id"], receipt_link = x.create(body)
            except ExchangeError as exc:
                run["submit_error_code"]=exc.code
                self.save(run,"查单中",f"{exc}，仅按原委托号核实，不重发")
                return
            except RemoteError:
                # Do not repeat POST, even if we lost the whole acknowledgement.
                self.save(run,"查单中","提交结果未知，仅按唯一编号查单")
                return
            if receipt_link:
                require(receipt_link not in run.get("existing",[]),"分仓回执指向只读旧仓")
                run['pz_link_id'] = position_link(receipt_link)
            self.save(run,"查单中","已收到订单编号，等待交易所回读")

    def observe_coverage(self,run,positions,orders):
        obs=diagnostics.coverage(run,positions,orders)
        with self.guard:
            if run["id"] not in self.runs:
                return
            old=self.last_protection.get(run["id"],{})
            if obs.get("shortfall"):
                obs["gap_since"]=old.get("gap_since",obs["ts"])
            if old.get("gap_since") and obs.get("valid") and not obs["shortfall"]:
                obs["last_gap_s"]=max(0,obs["ts"]-old["gap_since"])
            elif "last_gap_s" in old:
                obs["last_gap_s"]=old["last_gap_s"]
            self.last_protection[run["id"]]=obs

    def awaiting_control(self,run):
        # Check again after network reads. A newly received cancellation may
        # still be in the journal, waiting for the next process_batch().
        if self.ai.pending_reductions(run):
            return True
        with self.store.lock:
            return bool(self.db.execute("""SELECT 1 FROM events WHERE seq>? AND peer_id=?
                 AND account_id=? AND origin='live' LIMIT 1""",
                 (self.cursor,group(run),run["event"]["account_id"])).fetchone())

    def tick(self,current=None):
        if current is None:
            require(len(self.runs)==1,"必须指定策略")
            current=self.run
        if current.get("review"):
            return
        run = dict(current)
        x, body = self.client, run['body']
        symbol, link = body['symbol'], body['order_link_id']
        arm = self.arm_for(group(run))
        # A brief message or AI outage freezes new risk, not pre-authorized protection.
        valid = self.management_authorized(run)
        can_increase = valid and self.ai.ready(group(run)) and self.source.ready(group(run))
        if run["state"]=="平仓中":
            self.check_exit(run)
            return
        if not valid or not self.ai.ready(group(run)) or run["id"] in self.revoked_adds:
            run["can_add"] = False
        if run.get("add_plan"):
            if self.monitor_plan(run,valid):
                return
            body=run["body"]
        if run['state'] in ("查单中","等待成交","撤单中"):
            row = x.order(symbol,link)
            code=run.get("submit_error_code")
            error=f"EasiCoin 错误码 {code} · " if code is not None else ""
            if not row:
                require(time.time()-run['submitted'] < 12, error+"订单回读超时，禁止重发")
                note=error+"等待交易所同步订单"
                if run.get("detail")!=note:
                    self.save(run,run['state'],note)
                return
            try:
                verify_pending(run,row)
                run['order_id'] = row['order_id']
                if row.get('pz_link_id'):
                    run['pz_link_id'] = position_link(row['pz_link_id'])
                state = row['order_status']
                qty = number(row["cum_exec_qty"])
                baseline=number(run["baseline"])
                seen=max(number(run.get("max_exec_qty",0)),number(run.get("readback_filled",baseline))-baseline)
                require(0 <= qty <= positive(body["qty"]), "成交数量异常")
                require(qty>=seen,"累计成交数量回退，禁止判为未成交")
                require((state!="Filled" or qty==positive(body["qty"])) and
                        (state!="Rejected" or not qty) and (state!="PartiallyFilled" or qty),
                        "成交状态与数量不符")
            except Blocked as exc:
                try:
                    traded=self.order_fills(run,run.get("order_id"))
                except (Blocked,RemoteError) as problem:
                    raise Blocked(str(exc)+"，成交明细仍待核实") from problem
                detail="，按原单查到成交 "+dec(traded)+" 币" if traded is not None else ""
                raise Blocked(str(exc)+detail) from exc
            if qty:
                run["max_exec_qty"]=dec(qty)
                run["readback_filled"]=dec(baseline+qty)
            if state in ("New","Created","PartiallyFilled","PendingCancel"):
                if state == "PendingCancel" and not run['cancel']:
                    # The exchange has already received a cancellation. Wait for its final status.
                    run.update(cancel=True, can_add=False, cancel_at=time.time())
                expired = body['order_type']=="Market" and time.time()-run['submitted'] > 8
                if body['order_type']=="Limit" and not qty and valid and not run["cancel"]:
                    market = positive(x.ticker(symbol)['last_price'])
                    bounds = sorted([positive(body['take_profit']),positive(body['stop_loss'])])
                    expired = not bounds[0] < market < bounds[1]
                if run['cancel']:
                    require(time.time()-run["cancel_at"] < 12, "撤单超时，请在交易所核对余量")
                elif qty or not valid or expired:
                    run.update(cancel=True, can_add=False, cancel_at=time.time())
                    self.save(run,"撤单中","撤销未成交余量，保留已成交部分的保护")
                    self.audit(run,"撤销未成交余量",{"order_link_id":link})
                    x.cancel(symbol,link)
                    return
                stage="撤单中" if run["cancel"] else "等待成交"
                note="已成交 "+dec(qty)+" 币"
                # Unchanged polling must not invalidate a pending AI cancellation.
                if current["state"]!=stage or current.get("detail")!=note or current!=run:
                    self.save(run,stage,note)
                return
            require(state in ('Filled','Rejected','Cancelled'), "未知订单状态")
            if state != 'Filled':
                run['can_add'] = False
            if not qty:
                self.confirm_unfilled(run)
            run.pop("readback_filled",None)
            run["filled"] = dec(number(run["baseline"]) + qty)
            if not number(run["filled"]):
                self.save(run,"未成交",error+state,done=True)
                return
            if qty and not run.get('pz_link_id'):
                self.save(run,run["state"],"已见成交，回查目标分仓")
                run['pz_link_id'] = position_link(x.linked_order(symbol,row).get('pz_link_id'))
                require(run['pz_link_id'] not in run.get("existing",[]),"分仓已有其他归属")
            if group(run)==SWING and qty:
                run["install_targets"]=True
                run["last_fill"]=dec(qty)
            run.update(state="核对保护", misses=0)
            self.save(run,"核对保护","核对实际仓位和交易所止盈止损")
        try:
            book=None
            first_max_fill=(run.get("estimate_at_max") and run["leg"]==1 and run["state"]=="核对保护"
                            and run.get("install_targets") and not run.get("intent"))
            if group(run)==SWING and (run["leverage"] is None or first_max_fill):
                require(run["state"]=="核对保护" and run["leg"]==1 and run.get("install_targets")
                        and not run.get("manual") and run.get("margin_leverage") and not run.get("intent"),
                        "原分仓尚未核实杠杆")
                # Limit entries can sit for hours. Refresh public bounds before
                # reading the live split and its protective orders together.
                specs=getattr(x,"fresh_instrument",x.instrument)(symbol)
                tiers=x.risk(symbol)
                # Use these same two responses for exact ownership and for
                # same-symbol exposure, including changes since a limit order.
                book=x.positions(symbol),x.active(symbol)
            unknown=[] if run["state"]=="持仓中" else None
            planned=[] if run.get("add_plan") else None
            positions,orders=self.snapshot(run,observe=unknown,plan_rows=planned,book=book)
            self.observe_coverage(run,positions,orders)
            if book is not None:
                require(len(positions)==1,"成交后未查到唯一的新分仓")
                mark=positions[0].get("mark_price")
                if mark in (None,""):
                    ticker=x.ticker(symbol)
                    require(ticker.get("symbol")==symbol,"成交后标记价格合约不符")
                    mark=ticker.get("mark_price")
                _,gross=live_exposure(symbol,*book,positive(mark))
                actual=swing_policy.filled_leverage(run,positions[0],specs,tiers,gross)
                require(run["leverage"] in (None,actual),"实际持仓杠杆与已知设置不符，请核对本分仓")
                # No adoption from a partial, unprotected or foreign position.
                self.check_protection(dict(run,leverage=actual),positions,orders)
                run.update(leverage=actual,leverage_source="首仓成交后按本分仓核实")
            if planned is not None and self.check_pending_position(run,positions,orders,planned):
                return
            if unknown:
                note="本仓原保护已核实，同向另有保护单归属待核，暂不执行交易写入"
                if run.get("detail")!=note or current["can_add"]!=run["can_add"]:
                    self.save(dict(run,unresolved_child=True),"持仓中",note)
                return
            if run.pop("unresolved_child",False):
                self.save(run,"持仓中","同向保护单归属已确认，恢复本仓核对")
        except (Blocked,RemoteError) as exc:
            # Child orders and their history records are published asynchronously.
            # Retrying here never repeats a write.
            if group(run)!=SWING or run["state"] not in ("核对保护","调整保护") or run.get("misses",0)>=3:
                raise
            run["misses"]=run.get("misses",0)+1
            self.save(run,run["state"],"等待仓单同步 · "+reason(exc))
            return
        for pos in positions:
            require(positive(pos.get("leverage"))==run["leverage"],"实际持仓杠杆与预期不符，请立即核对")
        if not positions and not orders and run['state'] in ("持仓中","确认结束"):
            self.finish_flat(run)
            return
        try:
            if group(run)==SWING:
                if self.monitor_targets(run,positions,orders,valid):
                    return
            self.check_protection(run,positions,orders)
            self.register_children(run,orders)
        except Blocked as exc:
            if run["state"]!="核对保护" or run['misses']>=3 or run.get("intent"):
                raise
            run['misses']+=1
            self.save(run,"核对保护",str(exc))
            return
        prior=self.runs[run["id"]]
        if prior["state"]!="持仓中" or prior["can_add"]!=run["can_add"]:
            self.save(run,"持仓中","已核实止盈止损覆盖 "+run['filled']+" 币")
        # Submit once, after the previous transition confirmed full protection.
        if can_increase and current["state"]=="持仓中" and run["id"] not in self.revoked_adds:
            self.schedule_add(run,arm)

    def process_batch(self):
        with self.store.lock:
            rows = self.db.execute("SELECT seq,payload FROM events WHERE seq>? ORDER BY seq LIMIT 100",
                                   (self.cursor,)).fetchall()
        for row in rows:
            self.cursor = row['seq']
            self.accept(row["seq"],json.loads(row['payload']))
        return len(rows)==100

    def supervise(self, item, retries):
        rid=item["id"]
        revision=item["version"]
        with self.guard:
            current=self.runs.get(rid)
            if not current or current.get("review") or current["version"]!=revision:
                retries.pop(rid,None)
                return
        try:
            self.tick(item)
        except Exception as exc:
            # A fill can be published before its children disappear from activity.
            # Retry a bounded number of reads only. A durable intent increments the
            # revision before any write, so an ambiguous write can never be retried.
            with self.guard:
                current=self.runs.get(rid)
                if (isinstance(exc,(Blocked,RemoteError)) and current and group(item)==SWING
                        and current["version"]==revision and current["state"]=="持仓中"
                        and not current.get("review") and not current.get("intent")
                        and retries.get(rid,0)<3):
                    retries[rid]=retries.get(rid,0)+1
                    return
                if (current and not current.get("review") and current["version"]!=revision
                        and current.get("detail")=="已停止补仓，保留已有保护"):
                    return
                if current and not current.get("review"):
                    note="策略暂停，请核对仓位、挂单和保护"
                    if current.get("add_plan"):
                        note="补仓计划可能仍在交易所，立即核对并处理残单，禁止重复挂单"
                    stage=(current.get("intent") or {}).get("stage")
                    if stage=="resize":
                        note="止盈缩量结果未知，止盈可能只覆盖半仓，请核实交易所，禁止重发"
                    elif stage=="create":
                        note="分档止盈创建结果未知，止盈可能只覆盖半仓，请核对止盈和止损，禁止重发"
                    elif stage=="breakeven":
                        note="保本止损调整结果未知，请核对余仓保护，禁止重发"
                    self.fail(note+" · "+reason(exc),rid)
        retries.pop(rid,None)

    def heartbeat_age(self):
        return round(time.monotonic()-self.heartbeat,1) if self.heartbeat is not None else None

    @staticmethod
    def needs_protection(run):
        return not run.get("review") and (run.get("intent") or run.get("install_targets") or
                run.get("protecting_half") or run["state"] in ("调整保护","核对保护","核对减仓","调整止损"))

    def pending_protection(self):
        with self.guard:
            return any(self.needs_protection(r) for r in self.runs.values())

    def loop(self):
        retries={}
        due={}
        last_poll={}
        while not self.stopping.is_set():
            self.heartbeat=time.monotonic()
            queue=[]
            handled=False
            try:
                self.store.wakeup.clear()
                if self.pending_resume is not None:
                    self.resume_if_ready()
                if self.swing_pending:
                    self.resume_swing()
                if self.recovery and not self.pending_protection():
                    self.reconcile_one()
                if self.trial_job and not self.pending_protection():
                    self.process_trial()
                pending=self.process_batch()
                # A verified cancellation must take precedence over a price
                # trigger. Inference keeps running while a split is in flight.
                handled=self.ai.pump(allow_entry=False)
                hints=self.stream.drain() if self.stream else set()
                now=time.monotonic()
                with self.guard:
                    queue=[] if self.account_problem else [r for r in self.runs.values() if not r.get("review")]
                    due={r["id"]:due.get(r["id"],0) for r in queue}
                    last_poll={rid:t for rid,t in last_poll.items() if rid in due}
                    # Private stream is only a hint to re-read the exchange.
                    # Don't accelerate an automatic A price trigger on a hint.
                    if hints:
                        for r in queue:
                            if r.get("can_add") and not r.get("add_plan"):
                                continue
                            if "*" in hints or r["body"]["symbol"] in hints:
                                rid=r["id"]
                                due[rid]=min(due[rid],max(now,last_poll.get(rid,0)+.35))
                def priority(r):
                    urgent=self.needs_protection(r)
                    receipt=r["state"] in ("撤单中","平仓中","查单中") or bool(r.get("add_plan") and not r.get("can_add"))
                    return (0 if urgent else 1 if receipt else 2,due[r["id"]])
                item=min((r for r in queue if now>=due[r["id"]]),key=priority,default=None)
                if item and not self.stopping.is_set():
                    rid=item["id"]
                    self.supervise(item,retries)
                    with self.guard:
                        current=self.runs.get(rid)
                        last_poll[rid]=time.monotonic()
                        due[rid]=last_poll[rid]+(.25 if current and self.needs_protection(current) else 1)
                if not handled and not self.pending_protection() and not self.stopping.is_set():
                    handled=self.ai.pump()
                if pending:
                    continue
            except Exception as exc:
                self.fail("自动交易已暂停，请立即核对交易所仓位、挂单和保护 · "+reason(exc))
            self.store.wakeup.wait(.25 if queue or self.recovery or handled or not self.ai.results.empty()
                                   or self.pending_protection() else 2)
