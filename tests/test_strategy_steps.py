"""Exercise the strategy audit trail using a local database and no exchange."""
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest

from safex_reader.easicoin import Blocked
from safex_reader.ledger import Portfolio, migrate
from safex_reader.source import PEER, SWING
from safex_reader.store import Store


class StepTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = self.portfolio = Portfolio()
        p.guard = threading.RLock()
        p.store = Store(Path(tmp.name) / "ledger.db")
        self.addCleanup(p.store.close)
        p.db = p.store.db
        p.db.executescript("""
            CREATE TABLE current_run(id INTEGER PRIMARY KEY,value TEXT);
            CREATE TABLE decisions(id TEXT PRIMARY KEY,status TEXT,detail TEXT,peer TEXT);
            CREATE TABLE writes(seq INTEGER PRIMARY KEY,ts INTEGER,id TEXT,action TEXT,payload TEXT);
        """)
        p.runs = migrate(p.db)

    @staticmethod
    def run_data(rid="a", peer=PEER):
        return dict(id=rid, event=dict(peer_id=peer, message_id="7", text="private message"),
                    body=dict(order_link_id="link-"+rid, symbol="BTCUSDT", secret="private key"),
                    leg=1, filled="0")

    def test_readback_through_protection_and_closed_position(self):
        p = self.portfolio
        run = self.run_data()
        before = time.time_ns() // 1_000_000
        p.save(run, "提交中", "已保存委托意图")
        run.update(order_id="o1", pz_link_id="p1")
        p.save(run, "查单中", "已收到订单编号，等待交易所回读")
        run.update(readback_filled="0.0020")
        p.save(run, "撤单中", "撤销未成交余量")
        run.update(filled="0.0021")
        p.save(run, "核对保护", "核对实际仓位和交易所止盈止损")
        p.save(run, "持仓中", "已核实止盈止损覆盖 0.0021 币")
        p.save(run, "已结束", "已核对本仓归零", done=True)
        self.assertFalse(p.runs)
        rows = p.recent_steps()
        self.assertEqual([row["version"] for row in rows], [6, 5, 4, 3, 2, 1])
        self.assertEqual(rows[3]["filled"], "0.0020")
        self.assertEqual(rows[2]["filled"], "0.0021")
        self.assertEqual(rows[1]["detail"], "已核实止盈止损覆盖")
        self.assertIs(rows[0]["done"], True)
        self.assertIs(rows[1]["done"], False)
        self.assertEqual((rows[0]["order_id"], rows[0]["pz_link_id"]), ("o1", "p1"))
        self.assertGreaterEqual(rows[-1]["ts_ms"], before)
        self.assertLessEqual(rows[0]["ts_ms"], time.time_ns() // 1_000_000)
        self.assertEqual(p.recent_steps(2), rows[:2])
        self.assertEqual(p.recent_steps(0), [])
        for value in (-1, True, 201):
            with self.assertRaises(Blocked):
                p.recent_steps(value)
        migrate(p.db)
        self.assertEqual(p.recent_steps(), rows)

    def test_same_message_number_across_groups_numeric_code_only(self):
        p = self.portfolio
        run = self.run_data()
        run.update(submit_error_code=14120085)
        p.save(run, "查单中", "private response, api_key=secret")
        p.save(self.run_data("b", SWING), "人工核对",
               "private response EasiCoin 错误码 123456，Access-Sign: secret")
        rows = p.recent_steps()
        self.assertEqual([(r["run_id"], r["peer"], r["mid"], r["error_code"]) for r in rows],
                         [("b", SWING, "7", 123456), ("a", PEER, "7", 14120085)])
        self.assertNotRegex(json.dumps(rows), "private|secret|Access-Sign|api_key")
        self.assertEqual(p.db.execute("SELECT count(*) FROM writes").fetchone()[0], 0)

    def test_version_and_transaction_failures_leave_no_partial_step(self):
        p = self.portfolio
        run = self.run_data()
        p.save(run, "提交中", "ok")
        stale = dict(run)
        p.save(run, "查单中", "ok")
        before = p.recent_steps()
        with self.assertRaises(Blocked):
            p.save(stale, "持仓中", "stale")
        p.db.execute("""CREATE TRIGGER reject_writes BEFORE INSERT ON writes
                        BEGIN SELECT RAISE(ABORT, 'test error'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            p.save(dict(run, intent={"stage": "resize"}), "调整保护", "ok")
        self.assertEqual(p.recent_steps(), before)
        self.assertEqual(p.runs["a"]["version"], 2)
        self.assertEqual(p.db.execute("SELECT rev FROM strategy_runs").fetchone()[0], 2)

    def test_audit_failure_rolls_back_strategy_and_owner_claims(self):
        p = self.portfolio
        p.db.execute("""CREATE TRIGGER reject_step BEFORE INSERT ON strategy_steps
                        BEGIN SELECT RAISE(ABORT, 'test error'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            p.save(self.run_data(), "提交中", "ok")
        self.assertFalse(p.runs)
        self.assertFalse(p.recent_steps())
        for table in ("strategy_runs", "owners"):
            self.assertEqual(p.db.execute("SELECT count(*) FROM " + table).fetchone()[0], 0)
