"""Attach to an already-running, normally logged-in client on a prepared device."""
from __future__ import annotations

import threading
import time


from .store import EventError, decimal_id, peer_id




class BridgeError(RuntimeError):
    pass


RPC_DIAGNOSTICS = frozenset({"rpc_duplicate_result", "rpc_unknown_reference",
                             "rpc_conflicting_result"})


class Capture:
    def __init__(self, store, peers, *, initial_limit=100, stop=None):
        self.store = store
        self.peers = frozenset(peer_id(p) for p in peers)
        if not self.peers:
            raise EventError("至少选择一个目标群")
        self.initial_limit = initial_limit
        if isinstance(initial_limit, bool) or not isinstance(initial_limit, int) or not 1 <= initial_limit <= 10000:
            raise EventError("首次历史条数必须为 1–10000")
        self.account = None
        self.stream = None
        self.last_sequence = 0
        self.failed = threading.Event()
        self.events_received = 0
        self.lock = threading.RLock()
        self.stop = stop

    def bind(self, metadata):
        self.account = decimal_id(metadata["account_id"])
        self.stream = metadata["stream_id"]
        self.store.note("attached", {**metadata, "selected_peers": sorted(self.peers),
                                     "trading_ready":False})

    def fail(self, status, detail=None):
        self.store.note(status, detail or {})
        self.failed.set()

    def message(self, message, data=None):
        with self.lock:
            if self.failed.is_set() or (self.stop is not None and self.stop.is_set()):
                return
            try:
                if message.get("type") != "send":
                    self.fail("agent_error", {"type":message.get("type")})
                    return
                value = message.get("payload", {})
                if not self.stream or value.get("stream_id") != self.stream:
                    self.fail("stream_mismatch"); return
                kind = value.get("type")
                if kind == "health":
                    self.fail("source_gap", {"reason":value.get("status")}); return
                if kind == "diagnostic" and value.get("status") in RPC_DIAGNOSTICS:
                    self.store.note(value["status"], {})
                    return
                if kind not in ("event", "unscoped_delete"):
                    self.fail("unknown_bridge_message"); return
                seq = value.get("seq")
                if isinstance(seq,bool) or not isinstance(seq,int) or seq != self.last_sequence + 1:
                    self.fail("ipc_sequence_gap", {"last":self.last_sequence,"received":seq}); return
                self.last_sequence = seq
                if kind == "event":
                    if value["event"].get("capture_origin") != "live":
                        raise EventError("实时回调不能伪装成历史来源")
                    event = value["event"]
                    if self.store.append(event, account=self.account, peers=self.peers, verified_live=True):
                        self.events_received += 1
                        if (event.get("event_kind") == "message_upsert" and event.get("change_hint") == "new"
                                and not (event.get("sender_id") or event.get("publisher_id"))):
                            detail = {"peer_id": event["peer_id"], "message_id": event["message_id"]}
                            for key in ("post", "broadcast", "megagroup"):
                                if type(value.get(key)) is bool:
                                    detail[key] = value[key]
                            self.store.note("live_actor_missing", detail)
                elif decimal_id(value["account_id"]) == self.account:
                    for mid in value["message_ids"]:
                        self.store.resolve_unscoped_delete(mid,account=self.account,peers=self.peers)
                else:
                    raise EventError("撤回事件账号不匹配")
            except Exception as error:
                self.fail("capture_error", {"type":type(error).__name__})

    def backfill(self, rpc, p, *, max_pages=1000):
        minimum = self.store.high_water(self.account,p)
        offset = 0
        anchor = minimum
        imported = 0
        inspected = 0
        self.store.note("backfill_started", {"account_id":self.account,"peer_id":p,"after":str(minimum)})
        for _ in range(max_pages):
            if self.stop is not None and self.stop.is_set():
                raise BridgeError("补收已停止，保留原补收游标")
            limit = min(100,self.initial_limit-inspected) if minimum == 0 else 100
            if limit <= 0:
                break
            page = rpc.history(p,offset,minimum,limit)
            if (not isinstance(page, dict) or not isinstance(page.get("events"), list)
                or isinstance(page.get("raw_count"), bool) or not isinstance(page.get("raw_count"), int)
                or not 0 <= page["raw_count"] <= limit or len(page["events"]) > page["raw_count"]):
                raise BridgeError("历史分页格式无效，保留原补收游标")
            if self.failed.is_set():
                raise BridgeError("采集流异常，保留原补收游标")
            for event in page["events"]:
                if event.get("capture_origin") != "history" or event.get("peer_id") != p:
                    raise BridgeError("历史消息来源或群 ID 不匹配")
                mid = int(decimal_id(event["message_id"]))
                if offset and mid >= offset:
                    raise BridgeError("历史分页包含越界消息，保留原补收游标")
                if mid <= minimum:
                    continue
                if self.store.append(event,account=self.account,peers=self.peers):
                    imported += 1
                anchor = max(anchor,mid)
            inspected += page["raw_count"]
            if page["raw_count"] < limit:
                break
            oldest = page["oldest_id"]
            if isinstance(oldest,bool) or not isinstance(oldest,int) or oldest <= 0 or (offset and oldest >= offset):
                raise BridgeError("历史分页未前进，保留原补收游标")
            offset = oldest
        else:
            raise BridgeError("补收超过分页上限，保留原游标并停止")
        self.store.complete_backfill(self.account,p,str(anchor))
        self.store.note("new_message_backfill_complete", {"account_id":self.account,"peer_id":p,
            "after":str(minimum),"through":str(anchor),"saved":imported,
            "initial_snapshot":minimum == 0,"initial_limit":self.initial_limit,
            "missed_edits_and_deletes_verified":False,"trading_ready":False})
        return imported


def capture_loop(store, peers, *, profile, account_index=0, device_id=None,
                 initial_limit=100, reconnect_seconds=5, stop=None, bridge_factory,
                 report=None, selected=None):
    stop = stop or threading.Event()
    while not stop.is_set():
        bridge = None
        delay = reconnect_seconds
        capture = Capture(store,peers,initial_limit=initial_limit,stop=stop)
        try:
            bridge = bridge_factory(profile=profile,account_index=account_index,device_id=device_id,
                on_message=capture.message,on_detached=capture.fail)
            capture.bind(bridge.meta)
            groups = {g["peer_id"] for g in bridge.groups()}
            if selected is not None:
                capture.peers = capture.peers.intersection(groups)
                selected(capture.peers)
            if not capture.peers or not capture.peers.issubset(groups):
                raise BridgeError("目标群不在此账号的群列表中")
            # Install the live hook BEFORE history requests. History alone misses this race.
            bridge.rpc.watch(sorted(capture.peers))
            for peer in sorted(capture.peers):
                capture.backfill(bridge.rpc,peer)
            store.note("live_readonly", {"account_id":capture.account,"trading_ready":False})
            if report:
                report("已连接账号 " + capture.account + "，正在只读采集所选群。")
            last_backfill = time.monotonic()
            ahead_since = None
            while not stop.wait(0.25) and not capture.failed.is_set():
                state = bridge.rpc.ping()
                if state["stream_id"] != capture.stream or state["seq"] < capture.last_sequence:
                    raise BridgeError("客户端会话已改变")
                # A lost final IPC event has no later event to reveal the gap.
                # Allow callbacks a brief delivery window before reconnecting.
                if state["seq"] > capture.last_sequence:
                    ahead_since = ahead_since or time.monotonic()
                    if time.monotonic() - ahead_since >= 3:
                        raise BridgeError("客户端事件未完整送达，重新连接补收")
                else:
                    ahead_since = None
                if time.monotonic()-last_backfill >= 30:
                    for peer in sorted(capture.peers):
                        capture.backfill(bridge.rpc,peer)
                    last_backfill = time.monotonic()
            if report and not stop.is_set():
                report("SafeW 消息流中断，准备重连")
        except (BridgeError,ValueError) as error:
            if stop.is_set():break
            store.note("disconnected", {"reason":str(error),"trading_ready":False})
            if report:
                report(str(error))
            if not report or getattr(error,"terminal",False):
                raise
            delay=max(delay,getattr(error,"retry_after",0))
            if delay>reconnect_seconds and report:
                report("服务端限制请求，等待 "+str(delay)+" 秒后重连")
        except Exception as error:
            if stop.is_set():break
            store.note("disconnected", {"reason":type(error).__name__,"trading_ready":False})
            if report:
                report("连接异常：" + type(error).__name__)

        finally:
            if bridge:
                bridge.close()
            store.note("event_gap_unverified", {"missed_edits_and_deletes_verified":False,"trading_ready":False})
        if not stop.is_set():
            stop.wait(delay)
