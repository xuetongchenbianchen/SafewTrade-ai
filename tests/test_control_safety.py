"""Cross-thread safety checks with synthetic events, clocks and exchange replies."""
import threading
import time
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import test_ai
import test_easi
import test_runtime_isolation
import test_swing as f
from safex_reader import engine, targets
from safex_reader.source import PEER, SWING


class ControlSafety(unittest.TestCase):
    def setUp(self):
        t=self.t=test_runtime_isolation.RuntimeIsolation()
        self.addCleanup(t.doCleanups)
        t.setUp()
        self.m,self.e,self.x=t.m,t.e,t.x

    def test_disconnected_during_model_no_order_after_reconnect(self):
        self.m.arm()
        def flap(**kwargs):
            self.e.source.set("reconnecting","disconnected")
            self.e.source.set("capturing","new stream")
            return f.model(**kwargs)
        self.e.ai.client.responses.create.side_effect=flap
        self.m.feed(1,f.BPLAN)
        self.assertFalse(self.x.orders)
        self.assertIn("会话",self.e.ai.status()["logs"][0]["detail"])

    def test_disconnect_after_receipt_before_queue(self):
        self.m.arm()
        self.e.store.append(f.event(1,f.BPLAN),account="11",peers=[SWING])
        self.e.source.set("reconnecting","gap")
        self.e.source.set("capturing","ready")
        self.e.process_batch()
        self.e.ai.jobs.join()
        self.e.ai.pump()
        self.e.ai.client.responses.create.assert_not_called()
        self.assertFalse(self.x.orders)

    def test_stop_during_final_add_read(self):
        m,e,x=self.m,self.e,self.x
        m.arm(loss_cap="9")
        m.feed(1,f.SINGLE.replace("损带","1980附近补头仓一倍\n损带"))
        m.advance(n=1)
        quote=x.instrument
        paused,released,stopped=[threading.Event() for _ in range(3)]
        def delay(symbol):
            paused.set()
            if not released.wait(4):
                raise AssertionError("quote never released")
            return quote(symbol)
        def stop():
            m.app.action("/stop",dict(peer=SWING))
            stopped.set()
        x.instrument=delay
        worker=threading.Thread(target=e.tick)
        worker.start()
        self.addCleanup(worker.join,4)
        self.addCleanup(released.set)
        self.assertTrue(paused.wait(3))
        stopper=threading.Thread(target=stop)
        stopper.start()
        try:
            self.assertTrue(stopped.wait(1))
        finally:
            released.set()
            worker.join(4)
            stopper.join(4)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(x.orders),1)
        self.assertFalse(e.run["can_add"])

    def test_stop_during_first_fill_cannot_restore_old_add(self):
        self.t.start_a()
        m,e,x=self.m,self.e,self.x
        m.feed(1,f.LONG,PEER)
        order=x.order
        def stop(*args):
            m.app.action("/stop",dict(peer=PEER))
            return order(*args)
        x.order=stop
        e.tick()
        self.assertFalse(e.armed)
        self.assertFalse(e.run["can_add"])
        self.t.start_a()
        x.price="1980"
        e.tick()
        self.assertEqual(len(x.orders),1)

    def test_new_account_limit_during_last_preflight(self):
        self.t.start_a()
        self.e.configure_swing(dict(f.CFG,total_loss="1"))
        active=self.x.active
        polls=[]
        def activate(symbol):
            polls.append(symbol)
            if len(polls)==2:
                self.e.arm_swing()
            return active(symbol)
        self.x.active=activate
        self.m.feed(1,f.LONG,PEER)
        self.assertTrue(self.e.swing_arm)
        self.assertFalse(self.x.orders)
        self.assertIn("风险限制",self.e.ai.status()["logs"][0]["detail"])


class AddControl(unittest.TestCase):
    def setUp(self):
        self.t=t=test_ai.AIEngine()
        self.addCleanup(t.doCleanups)
        t.setUp()
        self.addCleanup(t.tearDown)

    def test_stop_add_preserves_pending_entry(self):
        t=self.t
        t.feed(test_easi.SHORT)
        t.e.tick()
        t.feed("策略2取消补仓",test_ai.call("cancel_add",strategy="2"),reply_to_id="1")
        self.assertEqual(t.e.run["state"],"等待成交")
        self.assertFalse(t.e.run["can_add"])
        t.x.fill()
        t.x.price="2020"
        t.e.tick()
        t.x.price="2030"
        t.e.tick()
        self.assertEqual(len(t.x.orders),1)

    def test_same_batch_reply_stops_add_only(self):
        t=self.t
        t.feed(test_easi.SHORT,defer=True)
        t.feed("策略2取消补仓",test_ai.call("cancel_add",strategy="2"),reply_to_id="1",defer=True)
        t.ai.pump()
        self.assertTrue(t.e.run["can_add"])
        t.ai.pump()
        self.assertFalse(t.e.run["can_add"],t.ai.status())
        self.assertEqual(t.e.run["state"],"查单中")
        self.assertFalse(t.x.cancels)

    def test_pending_stop_add_survives_first_fill(self):
        t=self.t
        t.feed(test_easi.SHORT)
        t.e.tick()
        t.feed("策略2取消补仓",test_ai.call("cancel_add",strategy="2"),reply_to_id="1",defer=True)
        t.x.fill()
        t.x.price="2030"
        t.e.tick()
        self.assertEqual(len(t.x.orders),1)
        self.assertEqual(t.e.run["state"],"持仓中")
        t.ai.pump()
        self.assertFalse(t.e.run["can_add"],t.ai.status())
        t.e.tick()
        self.assertEqual(len(t.x.orders),1)

    def test_stop_add_beats_price_trigger(self):
        t=self.t
        t.position()
        t.feed("策略1取消补仓",test_ai.call("cancel_add",strategy="1"),defer=True)
        t.x.price="1980"
        t.e.store.wakeup.wait=lambda timeout:t.e.stopping.set()
        t.e.loop()
        self.assertEqual(len(t.x.orders),1)
        self.assertFalse(t.e.run["can_add"])


class Scheduling(unittest.TestCase):
    def test_protection_before_other_group_new_entry(self):
        for latency in (.1,.5,.9,1.,1.5,2.):
            with self.subTest(latency=latency):
                self.simulate(latency)

    def test_mixed_symbols_and_two_positions_per_group(self):
        for latency in (.1,.5,.9,1.,1.5,2.):
            with self.subTest(latency=latency):
                self.simulate(latency,multi=True)

    def simulate(self,latency,multi=False):
        t=test_runtime_isolation.RuntimeIsolation()
        t.setUp()
        self.addCleanup(t.doCleanups)
        m,e,x=t.m,t.e,t.x
        t.start_a()
        m.arm(leverage="ETHUSDT=200,BTCUSDT=200")
        if multi:
            x.price="48050"
            m.feed(1,f.BTC.replace("48450附近多","48050市价多"))
            m.advance()
            x.price="2000"
            m.feed(2,f.LONG.replace("策略1","策略2").replace("2100","2130"),PEER)
            m.advance(list(e.runs)[-1],n=1)
            self.assertEqual(len(x.orders),2,e.ai.status()["logs"])
            self.assertTrue(all(r["state"]=="持仓中" for r in e.runs.values()))
        m.feed(3,f.BPLAN)
        rid=list(e.runs)[-1]
        pz=e.runs[rid]["pz_link_id"]
        self.assertEqual(pz,"P3" if multi else "P1")
        baseline={o["order_id"]:dict(o) for o in x.stops if o["pz_link_id"]!=pz}
        expected=4 if multi else 2
        t.append(f.event(4,f.LONG,PEER))
        e.ai.jobs.join()
        self.assertEqual(e.ai.results.queue[0]["result"]["name"],"open_market")
        clock=[0.0]
        epoch=time.time()
        start=time.monotonic()
        timer=SimpleNamespace(monotonic=lambda:start+clock[0],time=lambda:epoch+clock[0])
        calls=[]
        def instrument(fn,name):
            def invoke(*args,**kwargs):
                # Venue.seed calls partial_tp twice internally for A. Neither is a service request.
                if name=="partial_tp" and args[2]!=pz:
                    return fn(*args,**kwargs)
                clock[0]+=latency
                calls.append((name,clock[0]))
                return fn(*args,**kwargs)
            return invoke
        for method in ("order","positions","active","ticker","wallet","risk","instrument","create","resize_tp","partial_tp"):
            setattr(x,method,instrument(getattr(x,method),method))
        def wait(delay):
            clock[0]+=delay
            b=e.runs[rid]
            if b.get("review") or (b["state"]=="持仓中" and len(x.orders)==expected) or clock[0]>105:
                e.stopping.set()
        with patch.object(engine,'time',timer),patch.object(targets,'time',timer),patch.object(e.store.wakeup,'wait',side_effect=wait):
            e.loop()
        b=e.runs[rid]
        def amount(kind):
            return sum(Decimal(o["qty"]) for o in x.stops if o["pz_link_id"]==pz and o["stop_order_type"].endswith(kind))
        self.assertEqual(b["state"],"持仓中",b["detail"])
        self.assertEqual(amount("TakeProfit"),Decimal("0.30"))
        self.assertEqual(amount("StopLoss"),Decimal("0.30"))
        self.assertEqual(len(x.orders),expected)
        self.assertEqual({o["order_id"]:o for o in x.stops if o["order_id"] in baseline},baseline)
        self.assertFalse(any(r.get("review") for r in e.runs.values()))
        names=[name for name,_ in calls]
        self.assertEqual(names.count("partial_tp"),1)
        self.assertLess(names.index("partial_tp"),names.index("create"))
