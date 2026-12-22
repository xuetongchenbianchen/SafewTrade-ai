"""Loopback console and service lifecycle."""
import base64
import fcntl
import hmac
import json
import os
from pathlib import Path
import secrets
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .source import Source, PEER, SWING, GROUPS
from . import diagnostics, swing, swing_ai, swing_policy
from .store import Store
from .venue_stream import VenueStream
from .engine import Engine, reason
from .ai_tools import parse_signal, local_reason, breakeven_args, BREAKEVEN_NOTE, NAMES
from .easicoin import Blocked, RemoteError, dec, positive, policy, require, validate_multiplier
from .protocol import ProtocolError

ROOT = Path(__file__).resolve().parent.parent
DATA = Path("/var/lib/safew-easi")
HOST = "127.0.0.1"
PORT = 18746
CONFIRM = "确认实盘跟单"


class App:
    def __init__(self, data):
        self.store = Store(data / "messages.db")
        self.source = Source(data, self.store)
        self.engine = Engine(data, self.source)
        try:
            cfg=json.loads((data / "venue-stream.json").read_text())
        except (OSError,ValueError):
            cfg={}
        enabled=isinstance(cfg,dict) and cfg.get("enabled") is True
        self.engine.stream=VenueStream(lambda:self.engine.client,self.store.wakeup,enabled=enabled)
        self.actions = threading.Lock()
        token = data / "panel-token"
        if not token.exists():
            with open(os.open(token,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),"w") as out:
                out.write(secrets.token_urlsafe(32))
        self.token = token.read_text().strip()
        require(len(self.token)>=40, "面板凭据异常")

    def start(self):
        self.engine.ai.worker.start()
        self.engine.worker.start()
        self.engine.stream.start()
        if self.source.session_file.exists() and not self.source.paused.exists():
            self.source.start()

    def status(self):
        source = self.source.status()
        messages=[]
        for peer in GROUPS:
            with self.store.lock:
                rows=self.store.db.execute("""SELECT m.payload,n.value FROM current_messages m
                     LEFT JOIN swing_notes n ON n.event_id=m.event_id WHERE m.account_id=?
                     AND m.peer_id=? AND m.deleted=0 AND json_extract(m.payload,'$.text')<>''
                     ORDER BY CAST(m.message_id AS INTEGER) DESC LIMIT 30""",(source["account"],peer)).fetchall()
            for row in rows:
                ev=json.loads(row[0])
                text=ev['text']
                if peer==SWING:
                    valid=False
                    kind=json.loads(row[1])["kind"] if row[1] else "unread"
                    if not swing_ai.eligible(text):
                        kind="filtered"
                    intent=swing.LABELS[kind]
                    if kind=="filtered":
                        text="已过滤"
                else:
                    valid=len(text)<=16000 and parse_signal(text)['extraction_complete']
                    intent=NAMES['breakeven_stop'] if breakeven_args(text) else None
                identity=("间接来源" if ev.get("indirect") else "个人发布者" if ev.get("sender_id")
                          else "频道发帖" if ev.get("publisher_id") else "缺少发布者")
                messages.append(dict(peer=peer,identity=identity,mid=ev['message_id'],text=text[:1500],ts=ev['sent_at'],
                                     author=swing.actor(ev) if peer==SWING and not ev.get("indirect") else None,
                                     intent=intent,origin=ev['capture_origin'],valid=valid,edited=bool(ev["edited_at"])))
        return dict(source=source,messages=messages,engine=self.engine.status(),ai=self.engine.ai.status(),
                    swing=self.engine.dashboard(source["account"]),ts=int(time.time()))

    def action(self, path, args):
        e, s = self.engine, self.source
        if path in ('/preview','/ai-preview','/swing-preview','/swing-ai-preview','/arm','/swing-arm'):
            multiplier=validate_multiplier(args.get("follow_multiplier",1))
            # A text-only preview still inherits all server rules.
            args={k:v for k,v in args.items() if k!="follow_multiplier"}
        if path=='/readiness':
            return diagnostics.probe(e,args.get('symbol'))
        if path=='/stop':
            require(args.get("peer") in (None,PEER,SWING),"未知群")
            e.disarm(args.get("peer"))
            return "已禁止新开仓和新挂补仓单，取消自动恢复。原计划单撤销确认前仍可能成交，请核对交易所余单和持仓"
        if path == '/pause':
            e.disarm()
            s.halt()
            return "已暂停采集和新开仓"
        if path=='/resume-protection':
            return e.resume_protection(args)
        if path=='/swing-preview':
            eligible=swing_ai.eligible(args['text'])
            marked=isinstance(args['text'],str) and swing_ai.has_plan_marker(args['text'])
            direct=eligible and marked and bool((e.swing_rules or {}).get("disclaimer_plan"))
            return json.dumps(dict(跟单倍率=multiplier,可发送=eligible,命中开仓标记=marked,按当前规则直接提取开仓参数=direct,
                                   说明="仅在本地检查外发条件和开仓标记，不会发送消息或下单。"),
                              ensure_ascii=False,indent=2)
        if path=='/swing-ai-preview':
            require(args.get("consent") is True and e.ai.ready(),"请确认单次调用模型")
            data=swing_ai.interpret(e.ai.client,e.ai.model,args["text"],
                                    disclaimer_plan=(e.swing_rules or {}).get("disclaimer_plan",False))
            if data["kind"]=="plan":
                data.update(跟单倍率=multiplier,整单计划定损比例=dec(positive(data["risk"])*multiplier)+"%")
                if (e.swing_rules or {}).get("loss_cap") or (e.swing_rules or {}).get("total_loss"):
                    data.update(预算说明="此比例尚未计入已设的单笔或账户风险上限")
                if data.get("disclaimer_plan") and data["method"]!="LIMIT":
                    data.update(价格规则="市价不利偏离超过 0.5% 时按原参考价挂限价单")
                if data.get("ai_alias") and not (e.swing_rules or {}).get("ai_aliases"):
                    data.update(按当前规则="跳过，未授权按 AI 识别的中文币名开仓")
                elif data["method"] is None:
                    method=swing_policy.entry_method(dict(data,origin="ai"),e.swing_rules or {})
                    data.update(按当前规则="市价开仓" if method=="MARKET" else "跳过，未匹配市价规则")
                first,final=swing_policy.exit_prices(data["targets"])
                if first is None:
                    data.update(止盈方式="单档全平")
                else:
                    data.update(减半止盈=first)
                data.update(最终止盈=final)
            return json.dumps(data,ensure_ascii=False,indent=2)
        if path == '/ai-preview':
            require(args.get("peer",PEER)==PEER,"请使用 B 群演练")
            return e.ai.preview(args["text"],follow_multiplier=multiplier)
        with self.actions:
            if path=='/follow-multiplier':
                require(args.get("confirm")=="确认调整跟单倍率","请确认调整跟单倍率")
                e.set_follow_multiplier(args.get("peer"),args.get("account"),args.get("follow_multiplier"),
                                        args.get("expected_multiplier"),args.get("multiplier_revision"))
                group="A" if args["peer"]==PEER else "B"
                return f"{group} 群新信号已切换至 {args['follow_multiplier']} 倍，已接收的信号及原补仓计划保持不变"
            if path=='/listen':
                require(not e.live and not e.swing_pending and not e.pending_resume,"请先停止跟单")
                s.select(args.get("peer"),args.get("enabled"))
                return "订阅已保存，重新连接生效"
            if path=='/swing-config':
                e.configure_swing(args)
                return "波段规则已保存，未授权交易"
            if path=='/swing-arm':
                require(args.get("confirm")==CONFIRM and args.get("account")==s.account_id
                        and args.get("peer")==SWING and args.get("consent") is True
                        and args.get("rules")==e.swing_rules and args.get("trust_group") is True
                        and args.get("message_scope")=="publisher_text_v3",
                        "请核对 B 群、AI 外发授权及最新规则")
                require(not (e.swing_rules or {}).get("manual_add") or args.get("add_mode")=="Limit",
                        "补仓已改为提前挂计划限价单，请刷新页面核对规则")
                e.arm_swing(conservative_margin=args.get("conservative_margin",False),
                            estimate_at_max=args.get("estimate_at_max",False),follow_multiplier=multiplier)
                return f"B 群实盘已开启，跟单倍率 {multiplier} 倍"
            if path == '/ai-config':
                return e.ai.configure(args)
            if path == '/login':
                s.start(args.get("config"))
                return "正在连接 SafeW"
            if path == '/account':
                e.connect(args.get("key",""), args.get("secret",""))
                return "合约账户余额读取成功"
            if path == '/check':
                symbol = args["symbol"].strip().upper()
                return json.dumps(e.check(symbol), ensure_ascii=False, indent=2)
            if path in ('/arm','/preview') and e.signal_rules and 'max_strategies' not in args:
                # Inherit the configured ceiling when an older client omits the
                # field. A plain text preview must still use all server rules.
                if path=='/arm' or set(args)!={'text'}:
                    args=dict(args,max_strategies=e.signal_rules['max_strategies'])
            if path == '/preview':
                protection = breakeven_args(args["text"])
                if protection:
                    return json.dumps(dict(跟进意图=NAMES['breakeven_stop'],策略=protection['strategy'] or "原文未指定",
                                           说明=BREAKEVEN_NOTE),ensure_ascii=False,indent=2)
                p = parse_signal(args["text"])
                require(p["extraction_complete"],p["issues"][0] if p['issues'] else "缺少开仓字段")
                f = p['fields']
                result = dict(合约=f['contract_candidate'],方向=f['direction'],首仓类型=f['entry_type'],
                              参考价=f['reference_entry'],补仓=f['add_entry'],止盈=f['take_profit'],
                              止损=f['stop_loss'],跟单倍率=multiplier,原文每笔仓位比例=f['position_percent_each_as_written']+"%",
                              原文杠杆=f['leverage_as_written'],开仓说明=local_reason(f))
                inherit=e.signal_rules and set(args)=={'text'}
                fixed=(e.signal_rules.get("loss_usdt") if inherit else args.get('sizing')=='fixed_loss')
                if fixed:
                    result['原文仓位比例（不参与计算）'] = result.pop('原文每笔仓位比例')
                    result['补仓'] = '不补仓'
                else:
                    result['每笔保证金比例']=dec(positive(f['position_percent_each_as_written'])*multiplier)+"%"
                if e.client and not e.live:
                    try:
                        rules = e.signal_rules if inherit else policy(args,allow_signal_size=bool(e.signal_rules))
                        result.update(e.estimate(f,rules,follow_multiplier=multiplier))
                    except Exception as exc:
                        result['无法下单原因'] = reason(exc)
                else:
                    result['说明'] = "仅解析，未核对账户与行情"
                return json.dumps(result,ensure_ascii=False,indent=2)
            if path == '/arm':
                require(args.get("confirm")==CONFIRM and args.get("peer")==PEER
                        and args.get("account")==s.account_id and args.get("trust_group") is True,
                        "请确认目标群、身份风险和实盘授权")
                require(args.get("mode") == "ai_auto","执行模式已变化，请刷新页面")
                require('flat_confirmation' not in args, "首仓核验方式已更新，请刷新控制台")
                e.arm(policy(args,allow_signal_size=bool(e.signal_rules and e.ai.enabled)),follow_multiplier=multiplier)
                return f"A 群实盘已开启，跟单倍率 {multiplier} 倍，服务重启后将按本次授权自动恢复"
            if path == '/resolve':
                require(args.get('confirm')=='已核对交易所', '请先核对交易所')
                e.resolve(args.get("run_id"),args.get("peer"))
                return "已解除对应告警，其他策略和授权保持不变"
        raise Blocked("未知操作")

    def close(self):
        self.engine.shutdown()
        self.store.wakeup.set()
        self.source.stop.set()
        self.engine.stream.stop()
        self.engine.worker.join(timeout=10)
        self.engine.ai.worker.join(timeout=2)
        if self.source.thread:
            self.source.thread.join(timeout=4)


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def send(self, status, data, mime="application/json"):
        body = data if isinstance(data,bytes) else json.dumps(data,ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type",mime+"; charset=utf-8")
        self.send_header("Content-Length",str(len(body)))
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Referrer-Policy","no-referrer")
        self.send_header("X-Frame-Options","DENY")
        self.send_header("Content-Security-Policy",
            "default-src 'none'; connect-src 'self'; img-src data:; style-src 'self'; script-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)

    def allowed(self,auth=True):
        host = HOST+":"+str(self.server.server_port)
        if self.headers.get("Host") != host or self.headers.get('Origin','http://'+host) != 'http://'+host:
            return False
        return not auth or hmac.compare_digest(self.headers.get("Authorization","").encode(),
                                                ("Bearer "+self.server.app.token).encode())

    def do_GET(self):
        if not self.allowed(False):
            return self.send(403,{})
        if self.path == '/health':
            e = self.server.app.engine
            age=e.heartbeat_age()
            healthy=e.worker.is_alive() and e.ai.worker.is_alive() and age is not None and age<90
            return self.send(200 if healthy else 503,dict(service="safew-easi",healthy=healthy,
                                                          engine_heartbeat_age=age))
        resources = {'/':('index.html','text/html'),'/app.js':('app.js','application/javascript'),
                     '/style.css':('style.css','text/css')}
        if self.path in resources:
            name,mime = resources[self.path]
            return self.send(200,(ROOT / 'panel' / name).read_bytes(),mime)
        if not self.allowed():
            return self.send(401,{})
        if self.path == "/status":
            return self.send(200,self.server.app.status())
        if self.path == "/qr":
            s = self.server.app.source
            with s.lock:
                if s.qr and s.expires>time.time():
                    return self.send(200,{"svg":base64.b64encode(s.qr).decode()})
        self.send(404,{})

    def do_POST(self):
        if not self.allowed():
            return self.send(403,{})
        try:
            n = int(self.headers.get('Content-Length',0))
            require(0<n<=65536 and self.headers.get('Content-Type')=='application/json', "无效请求")
            args = json.loads(self.rfile.read(n))
            require(isinstance(args,dict), "请求格式无效")
            result = self.server.app.action(self.path, args)
        except (Blocked,ProtocolError,RemoteError) as exc:
            return self.send(400,{"error":str(exc)})
        except Exception as exc:
            return self.send(400,{"error":"请求失败，请检查输入 · "+type(exc).__name__})
        self.send(200,{"result":result})


def main():
    os.umask(0o077)
    with (DATA / "instance.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with ThreadingHTTPServer((HOST,PORT),Handler) as server:
            app = server.app = App(DATA)
            app.start()
            def stop(*args):
                app.engine.shutdown()
                threading.Thread(target=server.shutdown,daemon=True).start()
            signal.signal(signal.SIGTERM,stop)
            signal.signal(signal.SIGINT,stop)
            try:
                server.serve_forever()
            finally:
                app.close()


if __name__=="__main__":
    main()
