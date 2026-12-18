"""Optional private EasiCoin feed. The only output is a hint to poll REST."""
import hashlib
import hmac
import json
import logging
import random
import re
import ssl
import threading
import time

URL = "wss://ws.easicoin.io/contract/private/v1"
TOPICS = ("contract.order", "contract.execution", "contract.position", "contract.wallet")
PING_INTERVAL = 15
ACK_TIMEOUT = 5
MAX_FRAME = 256 * 1024
MAX_PER_SECOND = 1024 * 1024
MAX_ROWS = 256
MAX_SYMBOLS = 64
MAX_SEEN = 1024

# Even debug logging in the transport would disclose private frames.
_LOG = logging.Logger("private-stream")
_LOG.disabled = True
_LOG.propagate = False


def _connector():
    # Use the pinned synchronous client. Its handshake fails on redirects.
    import websockets
    if getattr(websockets, "__version__", None) != "15.0.1":
        raise ImportError
    from websockets.sync.client import connect
    return connect


class InvalidFrame(Exception):
    pass


class Rejected(Exception):
    pass


class Overloaded(Exception):
    pass


def _ack(frame, op, conn_id=None):
    request = frame.get("request")
    if op == "auth":
        if frame.get("op") != op:
            raise InvalidFrame
    elif not isinstance(request, dict) or request.get("op") != op:
        raise InvalidFrame
    if frame.get("success") is not True:
        if op == "auth" and frame.get("success") is False:
            raise Rejected
        raise InvalidFrame
    cid = frame.get("conn_id")
    if not isinstance(cid, str) or not cid.strip() or (conn_id is not None and cid != conn_id):
        raise InvalidFrame
    if op == "subscribe" and request.get("args") != list(TOPICS):
        raise InvalidFrame
    if op == "ping" and frame.get("ret_msg") != "pong":
        raise InvalidFrame
    return cid


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).digest()


def _symbols(frame, seen):
    """Deduplicate within one connection. Keep only digests, never raw account data."""
    topic = frame.get("topic")
    rows = frame.get("data")
    if topic not in TOPICS or not isinstance(rows, list):
        raise InvalidFrame
    if len(rows) > MAX_ROWS:
        raise Overloaded
    result = set()
    for row in rows:
        if not isinstance(row, dict):
            raise InvalidFrame
        if topic == "contract.wallet":
            symbol = "*"
            token = row.get("coin")
        else:
            symbol = row.get("symbol")
            if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9]{1,24}USDT", symbol):
                raise InvalidFrame
            field = {"contract.execution": "execId", "contract.order": "orderId",
                     "contract.position": "pzLinkId"}[topic]
            token = row.get(field)
        # A missing position ID is allowed. Wake every owner of the symbol.
        if isinstance(token, str) and token:
            key = _digest([topic, symbol, token])
            value = key if topic == "contract.execution" else _digest(row)
            if seen.get(key) == value:
                continue
            if len(seen) >= MAX_SEEN and key not in seen:
                seen.pop(next(iter(seen)))
            seen[key] = value
        result.add(symbol)
    return result


class VenueStream:
    """One credential-bound reader. No order, balance or position is updated here."""
    def __init__(self, get_client, wakeup, *, enabled=False):
        self._client = get_client
        self._wakeup = wakeup
        self._enabled = enabled is True
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._worker = None
        self._pending = set()
        self._phase = "waiting" if self._enabled else "disabled"
        self._detail = "等待启动" if self._enabled else "未启用，使用 REST 轮询"
        self._reconnects = 0
        self._last_event = self._last_pong = None

    def status(self):
        with self._lock:
            def age(when):
                return None if when is None else round(time.monotonic() - when, 1)
            running = bool(self._worker and self._worker.is_alive())
            return dict(enabled=self._enabled, running=running, phase=self._phase, detail=self._detail,
                        connected=running and self._phase == "connected" and not self._stop.is_set(),
                        last_event_age=age(self._last_event), last_pong_age=age(self._last_pong),
                        reconnects=self._reconnects, pending=len(self._pending))

    def start(self):
        with self._lock:
            if self._enabled and self._worker is None and not self._stop.is_set():
                try:
                    connect = _connector()
                except ImportError:
                    self._phase, self._detail = "unavailable", "推送依赖缺失或版本不符，使用 REST 轮询"
                else:
                    self._worker = threading.Thread(target=self._loop, args=(connect,),
                                                    name="venue-stream", daemon=True)
                    self._worker.start()
        return self.status()

    def stop(self):
        self._stop.set()
        with self._lock:
            worker = self._worker
            self._pending.clear()
        if worker and worker is not threading.current_thread():
            worker.join(timeout=2)
        if self._enabled:
            self._state("stopped", "推送已停止")
        return self.status()

    def drain(self):
        with self._lock:
            hints, self._pending = self._pending, set()
            return hints

    def _state(self, phase, detail):
        with self._lock:
            if self._stop.is_set() and phase != "stopped":
                return
            was_connected = self._phase == "connected"
            self._phase, self._detail = phase, detail
            if phase == "connected":
                self._last_event = self._last_pong = None
            # Both sides of an unsynchronised interval require REST coverage.
            if was_connected != (phase == "connected") and not self._stop.is_set():
                self._pending = {"*"}
                self._wakeup.set()

    def _notify(self, symbols):
        if not symbols:
            return
        with self._lock:
            if self._stop.is_set():
                return
            self._last_event = time.monotonic()
            if "*" in self._pending:
                return
            empty = not self._pending
            if "*" in symbols:
                self._pending = {"*"}
            elif len(self._pending | symbols) > MAX_SYMBOLS:
                self._pending = {"*"}
                self._wakeup.set()
                raise Overloaded
            else:
                self._pending.update(symbols)
            if empty:
                self._wakeup.set()

    def _loop(self, connect):
        failures = refusals = 0
        previous = None
        while not self._stop.is_set():
            client = self._client()
            if client is not previous:
                failures = refusals = 0
                previous = client
            if not getattr(client, "key", None) or not getattr(client, "secret", None):
                self._state("waiting", "等待账户配置，使用 REST 轮询")
                self._stop.wait(1)
                continue
            if refusals >= 3:
                self._state("rejected", "推送鉴权失败，核对时钟与权限后重新连接账户，使用 REST 轮询")
                self._stop.wait(1)
                continue
            self._state("connecting", "正在核验推送连接，使用 REST 轮询")
            try:
                self._session(client, connect)
                continue  # Service stopped or credentials were replaced.
            except Rejected:
                refusals += 1
                detail = "推送鉴权失败"
            except Overloaded:
                detail = "推送过载"
            except InvalidFrame:
                detail = "推送回执或数据异常"
            except TimeoutError:
                detail = "推送连接或应答超时"
            except Exception:
                # Transport exceptions can contain request bodies or server text.
                detail = "推送连接中断"
            if self._stop.is_set():
                break
            with self._lock:
                if self._phase == "connected":
                    refusals = 0
                    if self._last_pong is not None:
                        failures = 0
                self._reconnects += 1
            self._state("retry", detail + "，使用 REST 轮询")
            delay = min(30, 2 ** min(failures, 5))
            failures += 1
            self._stop.wait(random.uniform(delay * .8, delay))

    def _session(self, client, connect):
        key, secret = client.key, client.secret

        def current():
            return (not self._stop.is_set() and self._client() is client
                    and client.key == key and client.secret == secret)

        with connect(URL, proxy=None, ssl=ssl.create_default_context(), compression=None,
                     open_timeout=6, close_timeout=1, ping_interval=None, max_queue=16,
                     max_size=MAX_FRAME, logger=_LOG) as ws:
            if not current():
                return
            expires = time.time_ns() // 1_000_000 + 1000
            signature = hmac.new(secret.encode(), f"GET/realtime{expires}".encode(), "sha256").hexdigest()
            ws.send(json.dumps(dict(op="auth", args=[key, expires, signature])))
            expected = "auth"
            conn_id = None
            deadline = time.monotonic() + ACK_TIMEOUT
            seen = {}
            window = time.monotonic()
            frames = volume = 0
            while current():
                now = time.monotonic()
                if now >= deadline:
                    if expected:
                        raise TimeoutError
                    ws.send('{"op":"ping"}')
                    expected = "ping"
                    next_ping = now + PING_INTERVAL
                    deadline = now + ACK_TIMEOUT
                try:
                    raw = ws.recv(timeout=min(.5, deadline - now))
                except TimeoutError:
                    continue
                if not current():
                    return
                now = time.monotonic()
                if expected and now >= deadline:
                    raise TimeoutError
                if now - window >= 1:
                    window, frames, volume = now, 0, 0
                frames += 1
                volume += len(raw)
                if frames > 256 or len(raw) > MAX_FRAME or volume > MAX_PER_SECOND:
                    raise Overloaded
                frame = json.loads(raw, parse_float=str)
                if not isinstance(frame, dict):
                    raise InvalidFrame
                if "topic" in frame:
                    if expected == "auth" or frame.get("conn_id", conn_id) != conn_id:
                        raise InvalidFrame
                    if expected != "subscribe":  # The subscription ack triggers a full poll.
                        self._notify(_symbols(frame, seen))
                    continue
                if not expected:
                    raise InvalidFrame
                conn_id = _ack(frame, expected, conn_id)
                if expected == "auth":
                    ws.send(json.dumps(dict(op="subscribe", args=TOPICS)))
                    expected = "subscribe"
                    deadline = now + ACK_TIMEOUT
                else:
                    if expected == "subscribe":
                        self._state("connected", "私有推送已连接，使用 REST 核实")
                        next_ping = now + PING_INTERVAL
                    else:
                        with self._lock:
                            self._last_pong = now
                    expected = None
                    deadline = next_ping
