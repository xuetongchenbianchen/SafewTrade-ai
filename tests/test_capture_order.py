"""Offline regression tests for capture ordering and read-only RPC correlation."""
import json
import sqlite3
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from safex_reader.bridge import Capture
from safex_reader.direct import DirectBridge, normalize
from safex_reader.encrypted import MSG_CONTAINER, RPC_RESULT, ReadOnlyRPC
from safex_reader.protocol import ProtocolError, blob
from safex_reader.schema import Schema
from safex_reader.store import Store


PEER = "channel:10"
HISTORY = dict(account_id="1", peer_id=PEER, message_id="15", sender_id="user:20",
               event_kind="message_upsert", capture_origin="history", change_hint="snapshot",
               text="Synthetic", sent_at=1710000000)


class CaptureOrderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "messages.db")
        self.addCleanup(self.store.close)
        self.capture = Capture(self.store, [PEER])
        self.capture.bind(dict(account_id="1", stream_id="test"))

    def history(self, **changes):
        return self.store.append(dict(HISTORY, **changes), account="1", peers=[PEER])

    def live(self, seq, stream="test", **changes):
        event = dict(HISTORY, capture_origin="live", change_hint="new")
        event.update(changes)
        self.capture.message(dict(type="send", payload=dict(
            type="event", seq=seq, stream_id=stream, event=event)))

    def rows(self):
        return [(row["seq"], json.loads(row["payload"])) for row in
                self.store.db.execute("SELECT seq,payload FROM events ORDER BY seq")]

    def test_snapshot_then_verified_new_queues_once_after_consumer_cursor(self):
        self.history(first_observed_seq=9999)
        self.store.complete_backfill("1", PEER, "15")
        [(cursor, old)] = self.rows()
        self.assertNotIn("first_observed_seq", old)
        self.assertFalse(self.history(capture_origin="live", change_hint="new", verified_live=True))
        self.store.wakeup.clear()
        self.live(1, first_observed_seq=9999)
        self.assertTrue(self.store.wakeup.is_set())
        [(seq, event)] = self.rows()
        self.assertGreater(seq, cursor)
        self.assertEqual(event["first_observed_seq"], cursor)
        self.assertEqual(event["history_observed_at_ms"], old["observed_at_ms"])
        self.assertEqual(event["event_id"], old["event_id"])
        self.assertEqual((event["capture_origin"], event["change_hint"]), ("live", "new"))
        projection = self.store.db.execute("SELECT payload FROM current_messages").fetchone()
        self.assertEqual(json.loads(projection[0]), event)
        self.store.wakeup.clear()
        self.live(2)
        self.assertFalse(self.history())
        self.assertFalse(self.store.wakeup.is_set())
        self.assertEqual(self.rows(), [(seq, event)])
        self.assertEqual(self.capture.events_received, 1)
        self.assertEqual(self.store.high_water("1", PEER), 15)

    def test_live_before_snapshot_does_not_requeue(self):
        self.live(1)
        before = self.rows()
        self.assertFalse(self.history())
        self.live(2)
        self.assertEqual(self.rows(), before)

    def test_conflicting_revisions_tombstones_and_edits_prevent_promotion(self):
        for i, changes in enumerate([dict(change_hint="edit"),
                                     dict(change_hint="edit", edited_at=1710000001, text="edited"),
                                     dict(event_kind="message_delete", change_hint="delete"),
                                     dict(sender_id="user:99", change_hint="edit")]):
            mid = str(100 + i)
            self.history(message_id=mid)
            self.live(2*i+1, message_id=mid, **changes)
            before = self.rows()
            self.assertEqual(len(before), 2*(i+1))
            self.live(2*i+2, message_id=mid)
            self.assertEqual(self.rows(), before)

    def test_new_cannot_promote_indirect_cross_reply_or_edited_snapshot(self):
        for seq, changes in enumerate([dict(indirect=True), dict(reply_to_peer_id="channel:22"),
                                       dict(edited_at=1710000001)], 1):
            self.history(message_id=str(seq), **changes)
            before = self.rows()
            self.live(seq, message_id=str(seq), **changes)
            self.assertEqual(self.rows(), before)

    def test_stream_gap_seals_stream_against_late_callbacks(self):
        self.history()
        before = self.rows()
        self.live(2)
        self.live(1)
        self.assertTrue(self.capture.failed.is_set())
        self.assertEqual(self.rows(), before)

    def test_invalid_stream_account_or_peer_cannot_promote(self):
        self.history()
        before = self.rows()
        for changes in (dict(stream="other"), dict(account_id="2"), dict(peer_id="channel:11")):
            self.capture = Capture(self.store, [PEER])
            self.capture.bind(dict(account_id="1", stream_id="test"))
            self.live(1, **changes)
            self.assertTrue(self.capture.failed.is_set())
            self.assertEqual(self.rows(), before)

    def test_projection_failure_rolls_back_snapshot_promotion(self):
        self.history()
        before = self.rows()
        self.store.db.execute("""CREATE TRIGGER fail_projection BEFORE INSERT ON current_messages
            BEGIN SELECT RAISE(ABORT, 'test failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.append(dict(HISTORY, capture_origin="live", change_hint="new"),
                              account="1", peers=[PEER], verified_live=True)
        self.assertEqual(self.rows(), before)

    def test_missing_actor_records_flags_without_claiming_broadcast_identity(self):
        bridge = DirectBridge.__new__(DirectBridge)
        bridge.sequence, bridge.stream, bridge.selected = 0, "test", {PEER}
        bridge.session = SimpleNamespace(account_id="1")
        bridge.entities = {PEER: dict(broadcast=True, megagroup=False)}
        bridge.callback = self.capture.message
        bridge.diagnostic("rpc_duplicate_result")
        self.assertFalse(self.capture.failed.is_set())
        self.assertEqual(self.capture.last_sequence, 0)
        bridge.process_update(dict(_="updateNewChannelMessage", message=dict(
            _="message", id=15, date=1710000000, peer_id=dict(_="peerChannel", channel_id=10),
            post=False, post_author="display alias", message="sensitive text")))
        [(_, event)] = self.rows()
        self.assertIsNone(event["sender_id"])
        self.assertNotIn("publisher_id", event)
        latest, previous = self.store.status()["recent_health"][:2]
        self.assertEqual(previous["status"], "rpc_duplicate_result")
        self.assertEqual(latest["status"], "live_actor_missing")
        self.assertEqual(json.loads(latest["detail"]), dict(
            peer_id=PEER, message_id="15", broadcast=True, megagroup=False, post=False))

    def test_channel_post_and_optional_from_id_for_both_wire_layouts(self):
        schema = Schema()
        for constructor in (0xA66C7EFC, 0x2357BF25):
            for post, sender in ((True, False), (True, True), (False, False)):
                raw = struct.pack("<II", constructor, (post << 14) | (sender << 8))
                if constructor == 0x2357BF25:
                    raw += struct.pack("<I", 0)
                raw += struct.pack("<i", 15)
                if sender:
                    raw += struct.pack("<Iq", 0x59511722, 20)
                raw += struct.pack("<Iqi", 0xA2A5371E, 10, 1710000000) + blob(b"test")
                event = normalize(schema.decode(raw, expected="Message"), "1")
                self.assertEqual(event.get("publisher_id"), PEER if post and not sender else None)
                self.assertEqual(event.get("sender_id"), "user:20" if sender else None)


class ReplyTests(unittest.TestCase):
    def setUp(self):
        self.diagnostics = []
        self.rpc = ReadOnlyRPC(Mock(), Mock(), SimpleNamespace(auth_key=b"a"*256, server_salt=b"s"*8),
                               on_diagnostic=self.diagnostics.append)
        # Existing cipher tests cover envelope authentication and replay. Feed
        # already decoded envelopes here, with deterministic request IDs.
        self.rpc.cipher.encode = Mock(side_effect=[(4, b"one"), (8, b"two")])
        self.rpc.cipher.decode = Mock()

    @staticmethod
    def result(ref, payload=b"abcd"):
        return struct.pack("<IQ", RPC_RESULT, ref) + payload

    def poll(self, body):
        self.rpc.cipher.decode.return_value = (25, 0, body)
        with patch("safex_reader.encrypted.select.select", return_value=([1], [], [])):
            self.rpc.poll()

    def test_equivalent_late_success_during_poll_and_next_request(self):
        self.rpc.cipher.decode.return_value = (21, 0, self.result(4))
        self.assertEqual(self.rpc.config(123), b"abcd")
        self.poll(self.result(4))
        self.rpc.cipher.decode.side_effect = [(29, 0, self.result(4)), (33, 0, self.result(8, b"next"))]
        self.assertEqual(self.rpc.updates_state(), b"next")
        self.assertEqual(self.diagnostics, ["rpc_duplicate_result"] * 2)

    def test_unknown_conflict_and_late_salt_are_rejected(self):
        self.rpc.cipher.decode.return_value = (21, 0, self.result(4))
        self.rpc.config(123)
        for body in (self.result(8), self.result(4, b"diff"), struct.pack("<IQIIQ", 0xEDAB447B, 4, 1, 48, 0)):
            with self.assertRaises(ProtocolError):
                self.poll(body)
        self.assertEqual(self.diagnostics, ["rpc_unknown_reference", "rpc_conflicting_result",
                                            "rpc_unknown_reference"])

    def test_unknown_reference_after_expected_result_in_container_is_rejected(self):
        body = struct.pack("<II", MSG_CONTAINER, 2)
        for mid, ref in ((5, 4), (9, 8)):
            result = self.result(ref)
            body += struct.pack("<QII", mid, 0, len(result)) + result
        self.rpc.cipher.decode.return_value = (17, 0, body)
        with self.assertRaises(ProtocolError):
            self.rpc.config(123)
        self.assertFalse(self.rpc._completed)
        self.assertEqual(self.diagnostics, ["rpc_unknown_reference"])
