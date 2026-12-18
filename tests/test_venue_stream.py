"""Offline REST cache and private WebSocket tests. No real keys or sockets."""
import hashlib
import hmac
import json
import ssl
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from safex_reader import venue_stream as stream
from safex_reader.easicoin import Blocked, Exchange, INSTRUMENT_LIMIT, INSTRUMENT_TTL, RemoteError


def spec(symbol="ETHUSDT", status="Trading", tick=".01"):
    return dict(list=[dict(symbol=symbol, status=status, contract_type="LinearPerpetual",
                           quote_coin="USDT", base_coin=symbol[:-4], price_filter=dict(tick_size=tick))])


class InstrumentCache(unittest.TestCase):
    def setUp(self):
        self.x = Exchange()
        self.x._request = Mock(return_value=spec())

    def test_symbol_ttl_deep_copy_and_fresh_preflight(self):
        x = self.x
        x._request.side_effect = [spec(), spec("BTCUSDT"), spec(tick=".02"), spec(tick=".03")]
        with patch("safex_reader.easicoin.time.monotonic", return_value=12) as clock:
            x.instrument("ETHUSDT")["price_filter"]["tick_size"] = "bad"
            self.assertEqual(x.instrument("BTCUSDT")["symbol"], "BTCUSDT")
            self.assertEqual(x.instrument("ETHUSDT")["price_filter"]["tick_size"], ".01")
            x.instrument("ETHUSDT")["price_filter"]["tick_size"] = "bad"
            self.assertEqual(x.instrument("ETHUSDT")["price_filter"]["tick_size"], ".01")
            self.assertEqual(x._request.call_count, 2)
            self.assertEqual(x.fresh_instrument("ETHUSDT")["price_filter"]["tick_size"], ".02")
            self.assertEqual(x.instrument("ETHUSDT")["price_filter"]["tick_size"], ".02")
            clock.return_value += INSTRUMENT_TTL
            self.assertEqual(x.instrument("ETHUSDT")["price_filter"]["tick_size"], ".03")
        self.assertEqual(x._request.call_count, 4)
        x._request.assert_called_with("instruments", {"symbol": "ETHUSDT"}, public=True)

    def test_suspension_or_failure_discards_previous_trading_status(self):
        x = self.x
        for problem in (spec(status="Suspended"), RemoteError("timeout")):
            x._request.side_effect = [spec(), problem, spec(status="Suspended")]
            x.fresh_instrument("ETHUSDT")
            with self.assertRaises((Blocked, RemoteError)):
                x.fresh_instrument("ETHUSDT")
            with self.assertRaises(Blocked):
                x.instrument("ETHUSDT")

    def test_capacity_and_dynamic_data(self):
        x = self.x
        x._request.side_effect = lambda path, params, **kw: spec(params["symbol"])
        for i in range(INSTRUMENT_LIMIT + 2):
            x.instrument(f"X{i}USDT")
        self.assertEqual(len(x._specs), INSTRUMENT_LIMIT)
        x._request.reset_mock()
        for _ in range(2):
            x.ticker("ETHUSDT")
            x.risk("ETHUSDT")
        self.assertEqual(x._request.call_count, 4)


AUTH = dict(op="auth", success=True, conn_id="offline")
SUB = dict(success=True, conn_id="offline", request=dict(op="subscribe", args=list(stream.TOPICS)))
PONG = dict(success=True, conn_id="offline", request=dict(op="ping", args=None), ret_msg="pong")
FILL = dict(topic="contract.execution", data=[dict(symbol="ETHUSDT", execId="e1", execQty=".003")])


class Frames:
    def __init__(self, *frames):
        self.frames = iter(frames)
        self.sent = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.closed = True

    def send(self, raw):
        self.sent.append(json.loads(raw))

    def recv(self, timeout):
        frame = next(self.frames, None)
        if callable(frame):
            frame = frame()
        if frame is None:
            raise EOFError
        return json.dumps(frame)


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.client = SimpleNamespace(key="fake-api-key", secret="fake-secret")
        self.wakeup = threading.Event()
        self.s = stream.VenueStream(lambda: self.client, self.wakeup, enabled=True)

    def run_session(self, *frames, error=EOFError):
        ws = Frames(*frames)
        connect = Mock(return_value=ws)
        with self.assertRaises(error):
            self.s._session(self.client, connect)
        self.assertTrue(ws.closed)
        return ws, connect

    def test_explicit_opt_in_and_missing_dependency(self):
        with patch.object(stream, "_connector", side_effect=ImportError) as loader:
            for flag in (None, False, 1, "true"):
                disabled = stream.VenueStream(Mock(), self.wakeup, enabled=flag)
                self.assertEqual(disabled.start()["phase"], "disabled")
                self.assertFalse(disabled.stop()["running"])
                self.assertEqual(disabled.drain(), set())
            loader.assert_not_called()
            self.assertEqual(self.s.start()["phase"], "unavailable")
            self.assertFalse(self.s.status()["connected"])
            self.s.stop()

    def test_endpoint_tls_signature_subscription_and_private_output(self):
        with patch.object(stream.time, "time_ns", return_value=1700000000000000000):
            ws, connect = self.run_session(AUTH, SUB, FILL)
        self.assertEqual(connect.call_args.args, ("wss://ws.easicoin.io/contract/private/v1",))
        options = connect.call_args.kwargs
        self.assertIsNone(options["proxy"])
        self.assertIsNone(options["compression"])
        self.assertTrue(options["logger"].disabled)
        self.assertTrue(options["ssl"].check_hostname)
        self.assertEqual(options["ssl"].verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(options["max_size"] and options["max_queue"])
        expected = hmac.new(b"fake-secret", b"GET/realtime1700000001000", hashlib.sha256).hexdigest()
        self.assertEqual(ws.sent, [dict(op="auth", args=["fake-api-key", 1700000001000, expected]),
                                   dict(op="subscribe", args=list(stream.TOPICS))])
        self.assertTrue(self.wakeup.is_set())
        self.assertEqual(self.s.drain(), {"*"})
        self.assertEqual(self.s.drain(), set())
        for value in ("fake-api-key", "fake-secret", expected, "ETHUSDT", "offline", "execId"):
            self.assertNotIn(value, json.dumps(self.s.status()))

    def test_optional_transport_rejects_redirect_before_authentication(self):
        try:
            connect = stream._connector()
        except ImportError:
            self.assertEqual(self.s.start()["phase"], "unavailable")
            return
        from websockets.exceptions import InvalidStatus
        # Exercise the real optional handshake, with every byte supplied in memory.
        sent = threading.Event()
        socket = Mock()
        socket.sendall.side_effect = lambda _: sent.set()
        reply = [b"HTTP/1.1 302 Found\r\nLocation: wss://redirect.invalid/\r\n"
                 b"Content-Length: 0\r\nConnection: close\r\n\r\n"]
        def receive(_):
            self.assertTrue(sent.wait(1))
            return reply.pop() if reply else b""
        socket.recv.side_effect = receive
        with patch("socket.create_connection", return_value=socket) as dial, \
             patch("ssl.SSLContext.wrap_socket", return_value=socket), self.assertRaises(InvalidStatus):
            self.s._session(self.client, connect)
        dial.assert_called_once()
        socket.sendall.assert_called_once()
        self.assertNotIn(self.client.key.encode(), socket.sendall.call_args.args[0])

    def test_control_frames_cannot_grant_readiness_without_positive_acks(self):
        bad = [([dict(AUTH, success=False)], stream.Rejected), ([FILL], stream.InvalidFrame),
               ([dict(AUTH, success=1)], stream.InvalidFrame), ([dict(AUTH, conn_id="")], stream.InvalidFrame),
               ([AUTH, dict(SUB, conn_id="different")], stream.InvalidFrame),
               ([AUTH, dict(SUB, request=dict(op="subscribe", args=["contract.order"]))], stream.InvalidFrame),
               ([AUTH, dict(SUB, request=dict(op="unsubscribe", args=list(stream.TOPICS)))], stream.InvalidFrame),
               ([AUTH, dict(SUB, success=False)], stream.InvalidFrame)]
        for frames, error in bad:
            with self.subTest(frames=frames):
                ws, _ = self.run_session(*frames, error=error)
                self.assertEqual(len(ws.sent), len(frames))
                self.assertFalse(self.wakeup.is_set())
                self.assertFalse(self.s.status()["connected"])
        self.run_session(AUTH, SUB, dict(FILL, conn_id="old"), error=stream.InvalidFrame)

    def test_multisymbol_notifications_dedup_and_wallet(self):
        seen = {}
        orders = dict(topic="contract.order", data=[
            dict(symbol="ETHUSDT", orderId="1", updateTime=1780000000000000000),
            dict(symbol="BTCUSDT", orderId="2")])
        self.assertEqual(stream._symbols(orders, seen), {"ETHUSDT", "BTCUSDT"})
        self.assertFalse(stream._symbols(orders, seen))
        orders["data"][0]["updateTime"] += 1
        self.assertEqual(stream._symbols(orders, seen), {"ETHUSDT"})
        self.assertEqual(stream._symbols(FILL, seen), {"ETHUSDT"})
        self.assertFalse(stream._symbols(FILL, seen))
        position = dict(topic="contract.position", data=[dict(symbol="ETHUSDT", size=".003", pzLinkId="p1")])
        self.assertEqual(stream._symbols(position, seen), {"ETHUSDT"})
        self.assertFalse(stream._symbols(position, seen))
        position["data"][0]["size"] = 0
        self.assertEqual(stream._symbols(position, seen), {"ETHUSDT"})
        wallet = dict(topic="contract.wallet", data=[dict(coin="USDT", availableBalance=0)])
        self.assertEqual(stream._symbols(wallet, seen), {"*"})
        self.s._notify({"ETHUSDT"})
        self.s._notify({"BTCUSDT"})
        self.assertEqual(self.s.drain(), {"ETHUSDT", "BTCUSDT"})
        self.s._notify({"ETHUSDT"})
        self.s._notify({"*"})
        self.assertEqual(self.s.drain(), {"*"})

    def test_heartbeat_uses_application_pong_and_deadline_even_with_data(self):
        clock = SimpleNamespace(now=0, time_ns=lambda: 1700000000000000000)
        clock.monotonic = lambda: clock.now
        def next_ping():
            clock.now += stream.PING_INTERVAL
            return FILL
        def too_late():
            clock.now += stream.ACK_TIMEOUT
            return FILL
        with patch.object(stream, "time", clock):
            ws, _ = self.run_session(AUTH, SUB, next_ping, PONG, next_ping, too_late, error=TimeoutError)
            self.assertEqual([m["op"] for m in ws.sent], ["auth", "subscribe", "ping", "ping"])
            self.assertIsNotNone(self.s.status()["last_pong_age"])
            self.run_session(AUTH, SUB, next_ping, dict(PONG, ret_msg="foreign"), error=stream.InvalidFrame)
            self.run_session(AUTH, SUB, next_ping, dict(PONG, conn_id="foreign"), error=stream.InvalidFrame)
            self.run_session(too_late, error=TimeoutError)

    def test_account_change_discards_late_fill(self):
        old = self.client
        def change():
            self.assertEqual(self.s.drain(), {"*"})
            self.client = SimpleNamespace(key="new-key", secret="new-secret")
            return FILL
        ws = Frames(AUTH, SUB, change)
        self.s._session(old, Mock(return_value=ws))
        self.assertTrue(ws.closed)
        self.assertFalse(self.s.drain())

    def test_overload_is_bounded_and_forces_full_poll(self):
        self.run_session(AUTH, SUB, dict(FILL, data=FILL["data"] * (stream.MAX_ROWS + 1)),
                         error=stream.Overloaded)
        self.assertEqual(self.s.drain(), {"*"})
        with self.assertRaises(stream.Overloaded):
            self.s._notify({f"T{i}USDT" for i in range(stream.MAX_SYMBOLS + 1)})
        self.assertEqual(self.s.drain(), {"*"})
        for malformed in [dict(topic="bad", data=[]), dict(FILL, data={}), dict(FILL, data=[{"symbol": None}])]:
            with self.assertRaises(stream.InvalidFrame):
                stream._symbols(malformed, {})

    def test_reconnect_reauthenticates_and_schedules_rest_for_gap(self):
        def drop():
            self.assertEqual(self.s.drain(), {"*"})
            self.wakeup.clear()
            raise OSError("fake-secret")
        def finish():
            self.assertEqual(self.s.drain(), {"*"})
            self.s._stop.set()
            return FILL
        first, second = Frames(AUTH, SUB, drop), Frames(AUTH, SUB, finish)
        def delay(seconds):
            self.assertLessEqual(seconds, 30)
            self.assertTrue(self.wakeup.is_set())
            self.assertEqual(self.s.drain(), {"*"})
            self.assertEqual(self.s.status()["phase"], "retry")
            self.assertNotIn("fake-secret", str(self.s.status()))
        with patch.object(self.s._stop, "wait", side_effect=delay), \
             patch.object(stream.time, "time_ns", side_effect=[1700000000000000000, 1700000001000000000]):
            self.s._loop(Mock(side_effect=[first, second]))
        self.assertTrue(first.closed and second.closed)
        self.assertEqual(self.s.status()["reconnects"], 1)
        self.assertNotEqual(first.sent[0]["args"][2], second.sent[0]["args"][2])

    def test_repeat_auth_rejection_suspends_without_disclosing_server_text(self):
        def wait(_):
            if self.s.status()["phase"] == "rejected":
                self.s._stop.set()
        connect = Mock(side_effect=lambda *_a, **_kw: Frames(dict(AUTH, success=False, ret_msg="fake-secret")))
        with patch.object(self.s._stop, "wait", side_effect=wait):
            self.s._loop(connect)
        self.assertEqual(connect.call_count, 3)
        self.assertNotIn("fake-secret", str(self.s.status()))

    def test_real_worker_lifecycle_with_offline_transport(self):
        entered = threading.Event()
        def idle():
            entered.set()
            self.s._stop.wait(1)
            return FILL
        ws = Frames(AUTH, SUB, idle)
        with patch.object(stream, "_connector", return_value=Mock(return_value=ws)):
            try:
                self.s.start()
                self.assertTrue(entered.wait(1))
                self.assertTrue(self.s.status()["connected"])
            finally:
                result = self.s.stop()
        self.assertFalse(result["running"] or result["connected"])
        self.assertFalse(self.s.drain())
        self.assertTrue(ws.closed)


if __name__ == "__main__":
    unittest.main()
