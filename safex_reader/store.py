"""Durable, account-scoped message events and explicit capture health."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path


class EventError(ValueError):
    pass


def decimal_id(value, *, zero=False):
    # Reject floats: JavaScript numbers cannot represent every 64-bit peer ID.
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise EventError("ID 必须是十进制字符串或整数")
    value = str(value)
    if not re.fullmatch(r"0|[1-9][0-9]*", value):
        raise EventError("ID 格式无效")
    number = int(value)
    if number > 2**63 - 1 or (number == 0 and not zero):
        raise EventError("ID 超出有效范围")
    return value


def peer_id(value):
    if not isinstance(value, str) or ":" not in value:
        raise EventError("群 ID 格式应为 channel:123 或 chat:123")
    kind, number = value.split(":", 1)
    if kind not in ("channel", "chat"):
        raise EventError("仅支持群或频道消息")
    return kind + ":" + decimal_id(number)


def actor_id(value):
    if value is None:
        return None
    if not isinstance(value, str) or ":" not in value:
        raise EventError("发送者 ID 格式无效")
    kind, number = value.split(":", 1)
    if kind not in ("user", "chat", "channel"):
        raise EventError("发送者类型无效")
    return kind + ":" + decimal_id(number)


def canonical_event(raw):
    if not isinstance(raw, dict):
        raise EventError("消息事件必须为对象")
    kind = raw.get("event_kind")
    if kind not in ("message_upsert", "message_delete"):
        raise EventError("不支持的消息事件类型")
    origin = raw.get("capture_origin")
    if origin not in ("live", "history"):
        raise EventError("消息来源必须为 live 或 history")
    if kind == "message_delete" and origin != "live":
        raise EventError("历史列表中缺少消息不能证明撤回")
    event = {
        "account_id": decimal_id(raw.get("account_id")),
        "peer_id": peer_id(raw.get("peer_id")),
        "message_id": decimal_id(raw.get("message_id")),
        "event_kind": kind,
    }
    if kind == "message_upsert":
        text = raw.get("text")
        if not isinstance(text, str) or len(text.encode("utf-8")) > 1024 * 1024:
            raise EventError("消息正文缺失或过长")
        event["text"] = text
        if raw.get("indirect"): event["indirect"] = True
        event["sender_id"] = actor_id(raw.get("sender_id"))
        if raw.get("publisher_id") is not None:
            publisher=peer_id(raw["publisher_id"])
            if publisher!=event["peer_id"] or not publisher.startswith("channel:") or event["sender_id"] is not None:
                raise EventError("频道发布身份与消息来源不一致")
            event["publisher_id"]=publisher
        for name in ("sent_at", "edited_at"):
            value = raw.get(name, 0)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise EventError(name + " 必须为非负整数秒")
            event[name] = value
        if not event["sent_at"]:
            raise EventError("消息缺少发送时间")
        event["reply_to_id"] = (decimal_id(raw["reply_to_id"])
                                if raw.get("reply_to_id") is not None else None)
        if raw.get("reply_to_peer_id") is not None:
            event["reply_to_peer_id"] = actor_id(raw["reply_to_peer_id"])
        media = raw.get("media_type")
        if media is not None and (not isinstance(media, str) or len(media) > 200):
            raise EventError("附件类型格式无效")
        event["media_type"] = media
        # Even without edit_date an explicit edit must invalidate an in-flight
        # order, including when the text was changed back to its original value.
        if raw.get("change_hint") == "edit" and not event["edited_at"]:
            event["unversioned_edit"] = True
    encoded = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    event["event_id"] = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    event["capture_origin"] = origin
    hint = raw.get("change_hint", "snapshot")
    if hint not in ("new", "edit", "snapshot", "delete"):
        raise EventError("消息变更标记无效")
    event["change_hint"] = hint
    event["observed_at_ms"] = int(time.time() * 1000)
    event["execution_enabled"] = False
    return event


class Store:
    def __init__(self, path):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise EventError("数据库路径不能为符号链接")
        fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        os.chmod(self.path, 0o600)
        self.lock = threading.RLock()
        self.wakeup = threading.Event()
        self.capture_epoch = 0
        self.db = sqlite3.connect(str(self.path), timeout=10, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS events (
          seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE,
          account_id TEXT NOT NULL, peer_id TEXT NOT NULL, message_id TEXT NOT NULL,
          event_kind TEXT NOT NULL, origin TEXT NOT NULL, payload TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS message_lookup
          ON events(account_id, message_id, peer_id);
        CREATE TABLE IF NOT EXISTS current_messages (
          account_id TEXT NOT NULL, peer_id TEXT NOT NULL, message_id TEXT NOT NULL,
          revision_time INTEGER NOT NULL, deleted INTEGER NOT NULL,
          event_id TEXT NOT NULL, payload TEXT NOT NULL,
          PRIMARY KEY(account_id, peer_id, message_id));
        CREATE TABLE IF NOT EXISTS checkpoints (
          account_id TEXT NOT NULL, peer_id TEXT NOT NULL, high_message_id TEXT NOT NULL,
          PRIMARY KEY(account_id, peer_id));
        CREATE TABLE IF NOT EXISTS health (
          seq INTEGER PRIMARY KEY AUTOINCREMENT, observed_at_ms INTEGER NOT NULL,
          status TEXT NOT NULL, detail TEXT NOT NULL);
        """)

    def note(self, status, detail):
        with self.lock, self.db:
            self.db.execute("INSERT INTO health(observed_at_ms,status,detail) VALUES(?,?,?)",
                            (int(time.time() * 1000), status,
                             json.dumps(detail, ensure_ascii=False, sort_keys=True)))

    def high_water(self, account, peer):
        with self.lock:
            row = self.db.execute("SELECT high_message_id FROM checkpoints WHERE account_id=? AND peer_id=?",
                                  (decimal_id(account), peer_id(peer))).fetchone()
            return int(row[0]) if row else 0

    def _promote_snapshot(self, event, key):
        """Only a validated new-message callback may requeue an identical snapshot.

        The caller holds a write transaction. Keep one semantic event for
        unchanged(), retaining the original cursor for authorization checks.
        """
        if (event["capture_origin"] != "live" or event["change_hint"] != "new"
                or event["event_kind"] != "message_upsert" or event["edited_at"]
                or event.get("indirect") or event.get("reply_to_peer_id", key[1]) != key[1]):
            return False
        row = self.db.execute("""
            SELECT e.seq,e.payload FROM events e JOIN current_messages m
              ON (e.account_id,e.peer_id,e.message_id,e.event_id)
               = (m.account_id,m.peer_id,m.message_id,m.event_id)
            WHERE e.event_id=? AND e.origin='history' AND m.deleted=0
              AND NOT EXISTS (SELECT 1 FROM events
                WHERE account_id=? AND peer_id=? AND message_id=? AND event_id<>?)
            """, (event["event_id"], *key, event["event_id"])).fetchone()
        if row is None:
            return False
        original = json.loads(row["payload"])
        if original["change_hint"] != "snapshot":
            return False
        event["first_observed_seq"] = row["seq"]
        event["history_observed_at_ms"] = original["observed_at_ms"]
        # AUTOINCREMENT never reuses a committed seq, even if a consumer has
        # already advanced past the old snapshot. The projection commits with it.
        self.db.execute("""INSERT OR REPLACE INTO events
            (event_id,account_id,peer_id,message_id,event_kind,origin,payload)
            VALUES(?,?,?,?,?,?,?)""",
            (event["event_id"], *key, event["event_kind"], "live",
             json.dumps(event, ensure_ascii=False, sort_keys=True)))
        return True

    def append(self, raw, *, account, peers, verified_live=False):
        epoch = self.capture_epoch
        event = canonical_event(raw)
        if event["capture_origin"]=="live" and epoch:
            # Never trust a generation supplied in a chat payload. The generation
            # must not change the semantic event ID used to deduplicate history.
            event["capture_epoch"]=epoch
        if event["account_id"] != decimal_id(account) or event["peer_id"] not in peers:
            raise EventError("拒绝其他账号或未选择群的消息")
        payload = json.dumps(event, ensure_ascii=False, sort_keys=True)
        key = (event["account_id"], event["peer_id"], event["message_id"])
        with self.lock, self.db:
            inserted = self.db.execute("INSERT OR IGNORE INTO events(event_id,account_id,peer_id,message_id,event_kind,origin,payload) VALUES(?,?,?,?,?,?,?)",
                (event["event_id"], *key, event["event_kind"], event["capture_origin"], payload)).rowcount
            if not inserted:
                if not verified_live or not self._promote_snapshot(event, key):
                    return False
                payload = json.dumps(event, ensure_ascii=False, sort_keys=True)
            old = self.db.execute("SELECT * FROM current_messages WHERE account_id=? AND peer_id=? AND message_id=?", key).fetchone()
            deleted = event["event_kind"] == "message_delete"
            revision = event.get("edited_at") or event.get("sent_at", 0)
            # A delayed history snapshot must never resurrect a known deletion.
            replace = (not inserted or deleted or old is None
                       or (not old["deleted"] and revision > old["revision_time"]))
            if old and not deleted and not old["deleted"] and revision == old["revision_time"] and old["event_id"] != event["event_id"]:
                self.db.execute("INSERT INTO health(observed_at_ms,status,detail) VALUES(?,?,?)",
                    (event["observed_at_ms"], "ambiguous_revision", json.dumps(dict(zip(("account_id","peer_id","message_id"),key)))))
            if replace:
                self.db.execute("INSERT OR REPLACE INTO current_messages VALUES(?,?,?,?,?,?,?)",
                                (*key, revision, int(deleted), event["event_id"], payload))
        self.wakeup.set()
        return True

    def complete_backfill(self, account, peer, message_id):
        """Advance only after ALL pages were durably saved, never on live arrivals."""
        account, peer = decimal_id(account), peer_id(peer)
        cursor = decimal_id(message_id, zero=True)
        with self.lock, self.db:
            if int(cursor) and not self.db.execute(
                "SELECT 1 FROM events WHERE account_id=? AND peer_id=? AND message_id=? AND event_kind='message_upsert'",
                (account,peer,cursor)).fetchone():
                raise EventError("补收游标必须对应已保存消息")
            old = self.db.execute("SELECT high_message_id FROM checkpoints WHERE account_id=? AND peer_id=?", (account,peer)).fetchone()
            high = max(int(old[0]) if old else 0, int(cursor))
            self.db.execute("INSERT OR REPLACE INTO checkpoints VALUES(?,?,?)", (account,peer,str(high)))

    def resolve_unscoped_delete(self, message_id, *, account, peers):
        with self.lock:
            rows = self.db.execute("SELECT DISTINCT peer_id FROM current_messages WHERE account_id=? AND message_id=? AND peer_id LIKE 'chat:%'",
                                   (decimal_id(account), decimal_id(message_id))).fetchall()
        found = [row[0] for row in rows]
        if len(found) != 1 or found[0] not in peers:
            self.note("unresolved_delete", {"account_id": account, "message_id": str(message_id)})
            return False
        return self.append({"event_kind":"message_delete", "capture_origin":"live",
                            "account_id":account,"peer_id":found[0],"message_id":str(message_id)},
                           account=account, peers=peers)

    def export(self, output, *, account=None, peer=None):
        target = Path(output).expanduser()
        if target.exists():
            raise EventError("导出文件已存在，请使用新的文件名")
        query = "SELECT payload FROM events WHERE 1=1"
        params = []
        if account:
            query += " AND account_id=?"; params.append(decimal_id(account))
        if peer:
            query += " AND peer_id=?"; params.append(peer_id(peer))
        query += " ORDER BY seq"
        count = 0
        with self.lock, target.open("x", encoding="utf-8") as stream:
            os.chmod(target, 0o600)
            for row in self.db.execute(query, params):
                stream.write(row[0] + "\n"); count += 1
        return count

    def status(self):
        with self.lock:
            rows = self.db.execute("SELECT status,detail,observed_at_ms FROM health ORDER BY seq DESC LIMIT 8").fetchall()
            return {"event_count":self.db.execute("SELECT count(*) FROM events").fetchone()[0],
                    "execution_enabled":False, "trading_ready":False,
                    "recent_health":[dict(row) for row in rows]}

    def close(self):
        with self.lock:
            self.db.close()
