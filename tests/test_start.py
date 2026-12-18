"""Exercise the startup command against an offline management API."""
import io
from pathlib import Path
import runpy
import unittest
from unittest.mock import Mock, patch


main = runpy.run_path(str(Path(__file__).resolve().parents[1] / "script/start.py"))["main"]


class StartCommand(unittest.TestCase):
    def setUp(self):
        self.engine = dict(armed=False, problem="", current=None, configured=True,
                           signal_rules=dict(symbols=["ETHUSDT"], leverage=200, percent=None))
        self.status = dict(engine=self.engine,
                           source=dict(connected=True, account="test", peer="group", group="mock"),
                           ai=dict(enabled=True, configured=True, running=True, automatic=True))

    def invoke(self, api):
        with patch("runpy.run_path", return_value={"api": api}), patch("sys.argv", ["start.py"]), \
                patch("sys.stdin", io.StringIO()), patch("sys.stdout", io.StringIO()), \
                patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
            main()

    def test_noninteractive_start_and_readback(self):
        api = Mock(side_effect=[self.status, {"result": "ok"}, {"result": "ok"},
                                {"engine": {"armed": True}}])
        self.invoke(api)
        self.assertEqual([c.args[0] for c in api.call_args_list], ["/status", "/account", "/arm", "/status"])
        self.assertEqual(api.call_args_list[2].args[1], dict(
            mode="ai_auto", account="test", peer="group", symbols="ETHUSDT", leverage=200,
            sizing="signal", max_strategies="unlimited", trust_group=True, confirm="确认实盘跟单"))

    def test_review_only_does_not_block_authorization(self):
        self.engine.update(runs=[dict(peer="group",review=True,state="人工核对")])
        self.engine["signal_rules"]["max_strategies"]=2
        api=Mock(side_effect=[self.status,{"result":"ok"},{"result":"ok"},{"engine":{"armed":True}}])
        self.invoke(api)
        self.assertEqual(api.call_args_list[2].args[1]["max_strategies"],2)

    def test_group_auth_fault_or_pending_order_blocks_authorization(self):
        self.engine["runs"]=[dict(peer="group",state="查单中")]
        for fault in ("","授权失效"):
            self.engine["group_problems"]={"group":fault}
            self.engine["runs"][0]["review"]=bool(fault)
            api=Mock(return_value=self.status)
            with self.assertRaises(SystemExit):
                self.invoke(api)
            api.assert_called_once_with("/status")

    def test_already_armed_is_idempotent(self):
        self.engine["armed"] = True
        api = Mock(return_value=self.status)
        self.invoke(api)
        api.assert_called_once_with("/status")

    def test_pending_restart_keeps_previous_rules(self):
        self.engine["resume_pending"] = True
        api = Mock(return_value=self.status)
        with self.assertRaisesRegex(SystemExit, "等待自动恢复"):
            self.invoke(api)
        api.assert_called_once_with("/status")

    def test_balance_failure_does_not_arm(self):
        api = Mock(side_effect=[self.status, SystemExit("balance failed")])
        with self.assertRaisesRegex(SystemExit, "balance failed"):
            self.invoke(api)
        self.assertEqual([c.args[0] for c in api.call_args_list], ["/status", "/account"])

    def test_ambiguous_result_does_not_retry(self):
        api = Mock(side_effect=[self.status, {"result": "ok"}, TimeoutError()])
        with self.assertRaisesRegex(SystemExit, "无法确认授权结果"):
            self.invoke(api)
        self.assertEqual([c.args[0] for c in api.call_args_list], ["/status", "/account", "/arm"])
