"""Personal session. Only confirmed groups can reach the signal queue."""
import json
import os
import re
import tempfile
import threading
import time

from .bridge import capture_loop
from .direct import DirectBridge
from .protocol import ProtocolError
from .qr import QRLogin
from .session import load_session
from .store import peer_id


# Only offline tests can use the synthetic identifiers. Capture requires both
# SAFEW_GROUP_A and SAFEW_GROUP_B, e.g. channel:<decimal id>, set outside Git.
def _group_ids():
    first, second = os.getenv("SAFEW_GROUP_A"), os.getenv("SAFEW_GROUP_B")
    if first is None and second is None:
        return "channel:9007199254740981", "channel:9007199254740982", False
    if not first or not second or first == second:
        raise ValueError("请配置两个不同的 SAFEW_GROUP_A 和 SAFEW_GROUP_B")
    return peer_id(first), peer_id(second), True


PEER, SWING, GROUPS_CONFIGURED = _group_ids()
TITLE = "A 群"
GROUPS = {PEER: TITLE, SWING: "B 群"}


def private_write(path, value):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(value, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class Source(QRLogin):
    def __init__(self, directory, store):
        self.store = store
        store.capture_epoch = 1
        self.client_config = directory / "client-config.json"
        self.session_file = directory / "session.json"
        self.paused = directory / "capture-paused"
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.thread = None
        self.qr = self.account = None
        self.expires = self.qr_version = self.retry_at = 0
        self.phase = "idle"
        self.message = "等待导入客户端配置"
        self.connected = threading.Event()
        self.active_peers = None
        self.disabled_file = directory / "disabled-peers.json"
        self.disabled = frozenset(json.loads(self.disabled_file.read_text()) if self.disabled_file.exists() else ())

    @property
    def epoch(self):
        return self.store.capture_epoch

    def ready(self, peer):
        return (peer in GROUPS and peer not in self.disabled and self.connected.is_set()
                and (self.active_peers is None or peer in self.active_peers))

    def select(self, peer, enabled):
        with self.lock:
            if peer not in GROUPS or type(enabled) is not bool:
                raise ProtocolError("群聊设置无效")
            if self.thread and self.thread.is_alive():
                raise ProtocolError("请先暂停采集，再切换订阅并重新连接")
            disabled = self.disabled - {peer} if enabled else self.disabled | {peer}
            if set(GROUPS) <= disabled:
                raise ProtocolError("至少保留一个群，停止全部请暂停采集")
            private_write(self.disabled_file, sorted(disabled))
            self.disabled = disabled

    def set(self, phase, message, **values):
        with self.lock:
            self.phase, self.message = phase, message
            for key, value in values.items():
                setattr(self, key, value)
            online = phase == "capturing" and not self.stop.is_set()
            if online != self.connected.is_set():
                self.store.capture_epoch += 1
            if online:
                self.connected.set()
            else:
                self.connected.clear()

    def start(self, config=None):
        if not GROUPS_CONFIGURED:
            raise ProtocolError("采集前请设置 SAFEW_GROUP_A 和 SAFEW_GROUP_B")
        with self.lock:
            if self.thread and self.thread.is_alive():
                raise ProtocolError("连接任务运行中，请先停止或稍后重试")
            if self.retry_at > time.time():
                raise ProtocolError("请等待服务端限制时间结束")
            if config is not None:
                if self.session_file.exists():
                    raise ProtocolError("已有会话，无需重新导入")
                if (not isinstance(config, dict) or type(config.get("api_id")) is not int
                        or not 0 < config["api_id"] < 2**31 or not isinstance(config.get("api_hash"), str)
                        or not re.fullmatch("[a-fA-F0-9]{32}", config["api_hash"])):
                    raise ProtocolError("请选择原项目的 client-config.json")
                private_write(self.client_config, {k: config[k] for k in ("api_id", "api_hash")})
            if not (self.session_file.is_file() or self.client_config.is_file()):
                raise ProtocolError("请先导入客户端配置")
            self.paused.unlink(missing_ok=True)
            self.stop.clear()
            self.set("connecting", "正在连接 SafeW")
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()

    def halt(self):
        with self.lock:
            private_write(self.paused, True)
            self.stop.set()
            self.set("paused", "已暂停采集", qr=None)

    def _run(self):
        try:
            if not self.session_file.exists():
                self._login()
            if self.stop.is_set():
                return
            saved = load_session(self.session_file)
            self.set("checking", "正在核对账号与群 ID", account={"account_id": saved.account_id}, qr=None)

            def connect(**kwargs):
                bridge = DirectBridge(session_path=self.session_file, **kwargs)
                if bridge.meta["account_id"] != saved.account_id:
                    bridge.close()
                    raise ProtocolError("登录账号已改变")
                return bridge

            def report(message):
                if message.startswith("已连接账号 "):
                    self.set("capturing", "正在接收目标群新消息")
                else:
                    self.set("reconnecting", message)
            def selected(peers):
                with self.lock:
                    self.active_peers = frozenset(peers)

            capture_loop(self.store, set(GROUPS) - self.disabled, selected=selected, profile={}, bridge_factory=connect, stop=self.stop,
                         initial_limit=300, report=report, reconnect_seconds=10)
        except Exception as exc:
            self.retry_at = time.time() + getattr(exc, "retry_after", 0)
            detail = str(exc) if isinstance(exc, ProtocolError) else type(exc).__name__
            self.set("error", "连接失败，可重试 · " + detail[:120], qr=None)
        finally:
            self.connected.clear()
            if self.stop.is_set():
                self.set("paused", "已暂停采集", qr=None)

    def status(self):
        with self.lock:
            return dict(phase=self.phase, message=self.message, group=TITLE, peer=PEER,
                        account=self.account_id, connected=self.connected.is_set(),
                        groups=[dict(peer=p, title=t, enabled=p not in self.disabled,
                                     connected=self.ready(p)) for p,t in GROUPS.items()],
                        configured=self.client_config.exists(), session=self.session_file.exists(),
                        qr=self.qr_version if self.qr and self.expires > time.time() else 0)

    @property
    def account_id(self):
        return self.account["account_id"] if self.account else None
