import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from safex_reader.bridge import BridgeError, Capture, capture_loop
from safex_reader.store import EventError, Store, canonical_event, decimal_id

ACCOUNT = "9007199254740993"
PEER = "channel:9007199254740995"


def message(mid=1, **changes):
    event = dict(account_id=ACCOUNT, peer_id=PEER, message_id=str(mid),
                 event_kind="message_upsert", capture_origin="history", change_hint="snapshot",
                 text="BTC 做多\n止损：60000", sender_id="user:9007199254740997",
                 sent_at=1700000000 + mid, edited_at=0, reply_to_id=None, media_type=None)
    event.update(changes)
    return event


def metadata(stream="test-stream"):
    return dict(account_id=ACCOUNT, stream_id=stream, execution_enabled=False)


class History:
    def __init__(self, messages, fail_at=None, interleave=None):
        self.messages = messages
        self.calls = []
        self.fail_at = fail_at
        self.interleave = interleave

    def history(self, peer, offset, minimum, limit):
        self.calls.append((offset, minimum, limit))
        if self.interleave:
            self.interleave(len(self.calls))
        if len(self.calls) == self.fail_at:
            raise BridgeError("test connection loss")
        rows = sorted((m for m in self.messages if int(m["message_id"]) > minimum
                       and (not offset or int(m["message_id"]) < offset)),
                      key=lambda m: -int(m["message_id"]))[:limit]
        return dict(events=rows, raw_count=len(rows),
                    oldest_id=min((int(m["message_id"]) for m in rows), default=0))


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "private/messages.db")

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def append(self, event, peers=(PEER,)):
        return self.store.append(event, account=ACCOUNT, peers=peers)

    def current(self, peer=PEER, mid=1):
        row = self.store.db.execute("SELECT payload,deleted FROM current_messages WHERE peer_id=? AND message_id=?",
                                    (peer, str(mid))).fetchone()
        return (json.loads(row[0]), row[1]) if row else None

    def capture(self, **kwargs):
        result = Capture(self.store, [PEER], **kwargs)
        result.bind(metadata())
        return result

    def test_64bit_ids_round_trip_and_reject_lossy_inputs(self):
        event = canonical_event(message())
        self.assertEqual(event["account_id"], ACCOUNT)
        self.assertEqual(event["peer_id"], PEER)
        self.assertEqual(event["sender_id"], "user:9007199254740997")
        for value in (float(ACCOUNT), True, "01", "-1", str(2**63), "1.0", None):
            with self.subTest(value=value), self.assertRaises(EventError):
                decimal_id(value)

    def test_live_history_overlap_deduplicates_semantic_event(self):
        self.assertTrue(self.append(message()))
        self.assertFalse(self.append(message(capture_origin="live", change_hint="new")))
        self.assertEqual(self.store.status()["event_count"], 1)
        self.assertEqual(self.store.high_water(ACCOUNT, PEER), 0)

    def test_scopes_cannot_mix_accounts_or_unselected_groups(self):
        for event in (message(account_id="2"), message(peer_id="channel:2")):
            with self.assertRaises(EventError):
                self.append(event)
        self.assertEqual(self.store.status()["event_count"], 0)

    def test_edit_projection_and_stale_history(self):
        self.append(message())
        self.append(message(text="edited", edited_at=1800000000, capture_origin="live"))
        self.append(message(text="stale"))
        self.assertEqual(self.current()[0]["text"], "edited")

    def test_same_second_conflict_is_not_silently_resolved(self):
        self.append(message())
        self.append(message(text="different text"))
        self.assertNotEqual(self.current()[0]["text"], "different text")
        self.assertEqual(self.store.status()["recent_health"][0]["status"], "ambiguous_revision")

    def test_delete_tombstone_survives_delayed_history(self):
        self.append(message(event_kind="message_delete", capture_origin="live"))
        self.append(message())
        self.assertEqual(self.current()[1], 1)
        with self.assertRaises(EventError):
            self.append(message(event_kind="message_delete", capture_origin="history"))

    def test_event_and_projection_commit_atomically(self):
        self.store.db.execute("CREATE TRIGGER fail_projection BEFORE INSERT ON current_messages BEGIN SELECT RAISE(ABORT, 'test failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.append(message())
        self.assertEqual(self.store.status()["event_count"], 0)

    def test_checkpoint_needs_saved_message_and_live_does_not_advance(self):
        with self.assertRaises(EventError):
            self.store.complete_backfill(ACCOUNT, PEER, "9")
        self.append(message(9, capture_origin="live"))
        self.assertEqual(self.store.high_water(ACCOUNT, PEER), 0)
        self.store.complete_backfill(ACCOUNT, PEER, "9")
        self.store.complete_backfill(ACCOUNT, PEER, "0")
        self.assertEqual(self.store.high_water(ACCOUNT, PEER), 9)

    def test_failed_page_retries_whole_gap_despite_newer_live_arrival(self):
        self.append(message(1))
        self.store.complete_backfill(ACCOUNT, PEER, "1")
        capture = self.capture()
        events = [message(i) for i in range(2, 252)]
        source = History(events, fail_at=2,
                         interleave=lambda n: self.append(message(300, capture_origin="live")) if n == 1 else None)
        with self.assertRaises(BridgeError):
            capture.backfill(source, PEER)
        self.assertEqual(self.store.high_water(ACCOUNT, PEER), 1)
        # Simulate process restart: persisted partial page is deduplicated.
        self.store.close()
        self.store = Store(Path(self.temp.name) / "private/messages.db")
        source = History(events + [message(300)])
        self.capture().backfill(source, PEER)
        self.assertEqual(self.store.high_water(ACCOUNT, PEER), 300)
        self.assertEqual(self.store.status()["event_count"], 252)
        self.assertEqual(source.calls[0][1], 1)

    def test_initial_snapshot_bound_and_later_reconnect_all_new(self):
        source = History([message(i) for i in range(1, 251)])
        self.capture(initial_limit=3).backfill(source, PEER)
        self.assertEqual(self.store.status()["event_count"], 3)
        self.assertEqual(self.store.high_water(ACCOUNT, PEER), 250)
        self.capture(initial_limit=3).backfill(History([message(i) for i in range(251, 502)]), PEER)
        self.assertEqual(self.store.status()["event_count"], 254)
        self.assertEqual(self.store.high_water(ACCOUNT, PEER), 501)

    def test_bad_pagination_preserves_checkpoint(self):
        class Repeated:
            def history(self, *args):
                return dict(events=[message(i) for i in range(200, 300)], raw_count=100, oldest_id=200)
        with self.assertRaises(BridgeError):
            self.capture(initial_limit=300).backfill(Repeated(), PEER)
        self.assertEqual(self.store.high_water(ACCOUNT, PEER), 0)

    def test_backfill_limit_preserves_checkpoint(self):
        with self.assertRaises(BridgeError):
            self.capture(initial_limit=200).backfill(History([message(i) for i in range(1, 301)]), PEER, max_pages=1)
        self.assertEqual(self.store.high_water(ACCOUNT, PEER), 0)

    def test_unknown_chat_delete_does_not_delete_channel_same_id(self):
        self.append(message())
        self.assertFalse(self.store.resolve_unscoped_delete("1", account=ACCOUNT, peers=[PEER]))
        self.assertEqual(self.current()[1], 0)

    def test_chat_delete_resolves_known_scope_only(self):
        self.append(message(peer_id="chat:10"), peers=["chat:10"])
        self.assertTrue(self.store.resolve_unscoped_delete("1", account=ACCOUNT, peers=["chat:10"]))
        self.assertEqual(self.current(peer="chat:10")[1], 1)

    def test_ambiguous_unscoped_delete_does_not_guess(self):
        for peer in ("chat:10", "chat:11"):
            self.append(message(peer_id=peer), peers=[peer])
        self.assertFalse(self.store.resolve_unscoped_delete("1", account=ACCOUNT, peers=["chat:10", "chat:11"]))
        self.assertEqual(self.current(peer="chat:10")[1], 0)

    def test_live_callback_and_sequence_gap(self):
        capture = self.capture()
        def packet(seq, **changes):
            payload = dict(type="event", stream_id="test-stream", seq=seq,
                           event=message(seq, capture_origin="live"))
            payload.update(changes)
            return dict(type="send", payload=payload)
        capture.message(packet(1))
        self.assertEqual(capture.events_received, 1)
        capture.message(packet(3))
        self.assertTrue(capture.failed.is_set())
        self.assertEqual(self.store.status()["event_count"], 1)

    def test_stream_mismatch_and_forged_origin_are_failures(self):
        for payload in (dict(type="event", stream_id="other", seq=1, event=message()),
                        dict(type="event", stream_id="test-stream", seq=1, event=message())):
            capture = self.capture()
            capture.message(dict(type="send", payload=payload))
            self.assertTrue(capture.failed.is_set())
        self.assertEqual(self.store.status()["event_count"], 0)

    def test_source_gap_during_history_never_advances_checkpoint(self):
        capture = self.capture()
        source = History([message()], interleave=lambda _: capture.message(dict(type="send", payload={
            "type":"health", "status":"server_update_gap", "stream_id":"test-stream"})))
        with self.assertRaises(BridgeError):
            capture.backfill(source, PEER)
        self.assertEqual(self.store.high_water(ACCOUNT, PEER), 0)

    def test_export_filters_no_overwrite_and_private_permissions(self):
        self.append(message())
        self.append(message(peer_id="chat:5"), peers=["chat:5"])
        target = Path(self.temp.name) / "export.txt"
        self.assertEqual(self.store.export(target, account=ACCOUNT, peer=PEER), 1)
        exported = json.loads(target.read_text())
        self.assertEqual(exported["peer_id"], PEER)
        self.assertFalse(exported["execution_enabled"])
        with self.assertRaises(EventError):
            self.store.export(target)
        if os.name != "nt":
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)

    def test_gap_closure_never_claims_trading_ready(self):
        self.capture().backfill(History([message()]), PEER)
        status = self.store.status()
        self.assertFalse(status["trading_ready"])
        detail = json.loads(status["recent_health"][0]["detail"])
        self.assertFalse(detail["missed_edits_and_deletes_verified"])

    def test_initial_connect_failure_is_visible(self):
        def broken(**kwargs):
            raise BridgeError("no device")
        with self.assertRaisesRegex(BridgeError, "no device"):
            capture_loop(self.store, [PEER], profile={}, bridge_factory=broken)

    def test_live_hook_installed_before_history_and_closes(self):
        stop = threading.Event()
        calls = []
        class Fake:
            meta = metadata()
            rpc = None
            def __init__(self, **kwargs): self.rpc = self
            def groups(self): return [{"peer_id": PEER}]
            def watch(self, peers): calls.append("watch")
            def history(self, *args):
                calls.append("history"); stop.set()
                return {"events":[message()], "raw_count":1, "oldest_id":1}
            def close(self): calls.append("close")
        capture_loop(self.store, [PEER], profile={}, bridge_factory=Fake, stop=stop)
        self.assertEqual(calls, ["watch", "history", "close"])
