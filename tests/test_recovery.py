"""Restart tests use a real temporary store and a simulated account. No live traffic."""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from safex_reader.easicoin import Blocked, ExchangeError, RemoteError, policy
from safex_reader.server import App
from safex_reader.source import PEER
from test_easi import Fake, SYMBOL


class RestartTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.profile = dict(symbols=SYMBOL, leverage=200, sizing='signal')
        (self.folder/'signal-rules.json').write_text(json.dumps(self.profile))
        self.rules = policy(self.profile, allow_signal_size=True)
        self.app = None
        self.addCleanup(self.close)
        self.boot()

    def close(self):
        if self.app:
            self.app.store.close()
            self.app = None

    def boot(self, *, crash=False, connected=True, account="100", real_threads=False):
        if self.app and not crash:
            self.e.shutdown()
        self.close()
        self.app = App(self.folder)
        self.e = self.app.engine
        self.x = self.e.client = Fake()
        self.x.wallet = Mock(wraps=self.x.wallet)
        self.app.source.account = dict(account_id=account)
        if connected:
            self.app.source.connected.set()
        self.e.ai.client = Mock()
        self.e.ai.enabled = True
        if not real_threads:
            self.e.worker.is_alive = Mock(return_value=True)
            self.e.ai.worker.is_alive = Mock(return_value=True)

    def authorize(self, rules=None):
        self.e.connect('', '')
        self.e.arm(rules or self.rules)

    def test_pre_upgrade_grant_keeps_one_and_new_grant_has_no_count_ceiling(self):
        self.authorize()
        grant=json.loads(self.e.db.execute("SELECT authorization FROM live_state").fetchone()[0])
        self.assertEqual(self.e.resume_rules(json.dumps(grant))["max_strategies"],"unlimited")
        del grant["rules"]["max_strategies"]
        del grant["server_rules"]["max_strategies"]
        self.assertEqual(self.e.resume_rules(json.dumps(grant))["max_strategies"],1)

    def test_new_install_does_not_arm_just_because_rules_exist(self):
        self.e.resume_if_ready()
        self.assertFalse(self.e.status()['auto_resume'])
        self.assertFalse(self.e.armed)
        self.x.wallet.assert_not_called()

    def test_restart_restores_exact_policy_only_after_connection_and_fresh_wallet(self):
        limited = policy(dict(self.profile, sizing="fixed_loss", loss_usdt="7.50"))
        self.authorize(limited)
        self.boot(connected=False)
        self.e.resume_if_ready()
        self.assertTrue(self.e.status()['resume_pending'])
        self.assertIsNone(self.e.armed)
        self.x.wallet.assert_not_called()
        self.app.source.connected.set()
        self.e.resume_if_ready()
        self.e.resume_if_ready()
        self.x.wallet.assert_called_once()
        self.assertEqual(self.e.armed['rules'],limited)
        self.assertTrue(self.e.status()['restored_at'])
        self.assertFalse(self.e.status()['resume_pending'])
        self.assertNotIn(self.x.key, self.e.db.execute('SELECT authorization FROM live_state').fetchone()[0])
        self.assertFalse(self.x.orders)

    def test_crash_recovers_in_real_worker_and_ignores_downtime_signals(self):
        self.authorize()
        self.boot(crash=True,connected=False,real_threads=True)
        self.app.store.append(dict(account_id='100',peer_id=PEER,event_kind='message_upsert',
            message_id='3',capture_origin='live',change_hint='new',sent_at=int(time.time())-3,
            text='ETH 2000市价多 止盈2040 止损1980 仓位1% 杠杆200倍'),account='100',peers=[PEER])
        self.app.source.connected.set()
        self.app.start()
        try:
            limit = time.monotonic()+4
            while not self.e.armed and not self.e.problem and time.monotonic()<limit:
                time.sleep(.02)
            self.assertTrue(self.e.armed)
            self.assertEqual(self.e.armed['cursor'],self.e.maxseq())
            self.assertEqual(self.e.armed['rules'],self.rules)
            self.assertFalse(self.x.orders)
        finally:
            self.app.close()
            self.app = None

    def test_manual_stop_and_pause_clear_both_current_and_pending_authorization(self):
        for action in ('/stop','/pause'):
            for pending in (False, True):
                self.authorize()
                if pending:
                    self.boot()
                self.app.action(action,{})
                self.app.source.paused.unlink(missing_ok=True)
                self.boot()
                self.e.resume_if_ready()
                self.assertFalse(self.e.status()['auto_resume'])
                self.assertIsNone(self.e.armed)

    def test_stop_during_balance_request_cannot_be_undone(self):
        self.authorize()
        self.boot()
        started, release = threading.Event(), threading.Event()
        def delayed():
            started.set()
            release.wait(3)
            return Fake.wallet(self.x)
        self.x.wallet.side_effect = delayed
        task = threading.Thread(target=self.e.resume_if_ready)
        task.start()
        self.assertTrue(started.wait(2))
        self.app.action('/stop',{})
        release.set()
        task.join(4)
        self.assertFalse(task.is_alive())
        self.assertIsNone(self.e.armed)
        self.boot()
        self.assertFalse(self.e.status()['auto_resume'])

    def test_alert_survives_reboots_and_resolve_never_rearms(self):
        self.authorize()
        self.e.fail('需核对交易所')
        self.boot()
        self.assertEqual(self.e.problem,'需核对交易所')
        self.assertFalse(self.e.status()['auto_resume'])
        self.e.resolve()
        self.boot()
        self.e.resume_if_ready()
        self.assertFalse(self.e.problem)
        self.assertIsNone(self.e.armed)

    def test_unfinished_strategy_invalidates_restart_consent(self):
        self.authorize()
        self.e.save(dict(id='test',body=dict(symbol=SYMBOL,position_idx=1)),'提交中','待核对')
        self.boot(crash=True)
        self.assertTrue(self.e.problem)
        self.assertFalse(self.e.status()['auto_resume'])
        self.e.resolve()
        self.boot()
        self.assertFalse(self.e.status()['auto_resume'])
        self.assertIsNone(self.e.armed)

    def test_different_account_key_or_rules_require_new_authorization(self):
        for change in ('source','key','policy','ai'):
            self.authorize()
            self.boot(account='101' if change=='source' else '100')
            if change=='key':
                self.x.key = 'different'
            if change=='policy':
                self.e.signal_rules = dict(self.rules,leverage=150)
            if change=='ai':
                self.e.ai.enabled = False
            self.e.resume_if_ready()
            self.x.wallet.assert_not_called()
            self.assertTrue(self.e.problem)
            self.assertIsNone(self.e.armed)
            self.assertFalse(self.e.status()['auto_resume'])
            self.e.resolve()
            self.boot()

    def test_transient_read_error_retries_but_rejected_credentials_stop(self):
        self.authorize()
        self.boot()
        self.x.wallet.side_effect = [RemoteError("offline"),Fake.wallet(self.x)]
        self.e.resume_if_ready()
        self.assertIsNone(self.e.armed)
        self.assertTrue(self.e.status()['resume_pending'])
        with self.assertRaises(Blocked):
            self.e.arm(self.rules)
        self.e.resume_if_ready()
        self.x.wallet.assert_called_once()
        self.e.resume_retry = 0
        self.e.resume_if_ready()
        self.assertTrue(self.e.armed)
        self.boot()
        self.x.wallet.side_effect = ExchangeError(12345)
        self.e.resume_if_ready()
        self.assertTrue(self.e.problem)
        self.assertFalse(self.e.status()['auto_resume'])
        self.assertFalse(self.x.orders)

    def test_corrupt_authorization_never_falls_back_to_server_rules(self):
        self.authorize()
        with self.e.db:
            self.e.db.execute("UPDATE live_state SET authorization='broken' WHERE id=1")
        self.boot()
        self.e.resume_if_ready()
        self.assertTrue(self.e.problem)
        self.assertIsNone(self.e.armed)
        self.x.wallet.assert_not_called()
        self.boot()
        self.assertTrue(self.e.problem)
        self.assertFalse(self.e.status()['auto_resume'])
