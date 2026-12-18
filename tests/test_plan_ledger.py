"""Synthetic conditional orders and a temporary ledger, with no exchange access."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import test_strategy_steps
from safex_reader.easicoin import Blocked
from safex_reader.engine import verify_protection
from safex_reader.ledger import triggered_plan, verify_add_order


class PlanLedger(unittest.TestCase):
    def setUp(self):
        case=test_strategy_steps.StepTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.p=case.portfolio
        self.p.check_protection=verify_protection
        entry=dict(symbol="ETHUSDT",position_idx=1,side="Buy",order_type="Market",qty="1",
                   take_profit="2100",stop_loss="1960",tp_trigger_by="LastPrice",
                   sl_trigger_by="LastPrice",order_link_id="entry-link")
        body=dict(entry,order_type="Limit",price="1980",qty="0.5",time_in_force="GoodTillCancel",
                  trigger_by="LastPrice",trigger_price="1980",stop_order_type="Stop",
                  pz_link_id="P1",order_link_id="add-link")
        self.plan=dict(body=body,order_id="add",status="Untriggered")
        self.run_data=dict(id="strategy",leg=1,pz_link_id="P1",body=entry,order_id="entry",
                           filled="1",leverage=200,add_plan=self.plan)
        self.row=dict(body,order_id="add",order_status="Untriggered",trigger_direction=2,
                      cum_exec_qty="0",leaves_qty="0.50",reduce_only=False)
        position=dict(symbol="ETHUSDT",position_idx=1,side="Buy",size="1",leverage="200",
                      margin_mode="Cross",is_separate_mode=True,pz_link_id="P1",
                      position_status="Normal",liq_price="100")
        self.children=[dict(symbol="ETHUSDT",position_idx=1,side="Sell",qty="1",
                            pz_link_id="P1",order_id=kind,stop_order_type=kind,reduce_only=True,
                            trigger_by="LastPrice",trigger_price=price,order_status="Untriggered")
                       for kind,price in (("TakeProfit","2100"),("StopLoss","1960"))]
        self.client=self.p.client=SimpleNamespace(
            positions=Mock(return_value=[position]),active=Mock(return_value=self.children+[self.row]),
            linked_order=Mock(return_value=self.row),order=Mock(return_value=self.row),
            fills=Mock(return_value=[]))

    def test_add_intent_receipt_trigger_and_second_leg_share_ownership(self):
        p,r=self.p,self.run_data
        r["add_plan"]=dict(self.plan,order_id=None)
        p.save(r,"持仓中","计划意图")
        def claims(kind):
            return dict(p.db.execute("SELECT token,role FROM owners WHERE kind=?",(kind,)))
        self.assertEqual(claims("link"),{"entry-link":"entry","add-link":"add"})
        self.assertEqual(claims("order"),{"entry":"entry"})
        r["add_plan"]=self.plan
        p.save(r,"持仓中","计划已受理")
        self.assertEqual(claims("order"),{"entry":"entry","add":"add"})
        r["add_plan"]=dict(self.plan,parent_id="add",order_id="triggered")
        p.save(r,"持仓中","计划已触发")
        r.update(leg=2,body=r.pop("add_plan")["body"],order_id="triggered")
        p.save(r,"核对保护","计划已成交")
        self.assertEqual(claims("order"),{"entry":"entry","add":"add","triggered":"add"})
        self.assertEqual(claims("link"),{"entry-link":"entry","add-link":"add"})
        with self.assertRaisesRegex(Blocked,"归属冲突"):
            p.save(dict(self.run_data,id="other",version=0,pz_link_id="P2"),"提交中","冲突")

    def test_plan_cannot_adopt_the_entry_or_a_protection_order(self):
        for changes in (dict(order_id="entry"),dict(body=dict(self.plan["body"],order_link_id="entry-link"))):
            with self.subTest(changes=changes),self.assertRaisesRegex(Blocked,"归属冲突"):
                self.p.save(dict(self.run_data,add_plan=dict(self.plan,**changes)),"持仓中","冲突")
        with self.assertRaisesRegex(Blocked,"原分仓"):
            self.p.save(dict(self.run_data,pz_link_id="P2"),"持仓中","冲突")
        self.p.save(self.run_data,"持仓中","已登记")
        with self.assertRaisesRegex(Blocked,"归属冲突"):
            self.p.register_children(self.run_data,[dict(self.children[0],order_id="add")])

    def test_step_keeps_local_plan_label_and_redacts_response(self):
        self.p.save(self.run_data,"持仓中","补仓回执未知，仅查原编号，禁止重挂 · private data")
        step=self.p.recent_steps(1)[0]
        self.assertEqual((step["leg"],step["order_id"],step["detail"]),(1,"entry","补仓回执未知"))

    def test_identity_and_trigger_must_match_even_before_receipt(self):
        r=self.run_data
        self.assertIs(verify_add_order(r,self.row),self.row)
        for key,value in dict(order_id="other",order_link_id="other",symbol="BTCUSDT",side="Sell",
                              position_idx=True,pz_link_id="P2",reduce_only=True,qty=".51",order_type="Market",
                              trigger_direction=1,stop_order_type="StopLoss",trigger_by="MarkPrice",
                              trigger_price="1981",price="1981",stop_loss="0",take_profit="2000",
                              time_in_force="ImmediateOrCancel",tp_trigger_by="MarkPrice").items():
            with self.subTest(key=key),self.assertRaises(Blocked):
                verify_add_order(r,dict(self.row,**{key:value}))
        self.plan["order_id"]=None
        for key in ("order_id","order_link_id","pz_link_id","stop_order_type","trigger_by",
                    "trigger_price","cum_exec_qty","reduce_only"):
            row=dict(self.row)
            del row[key]
            with self.subTest(key=key),self.assertRaises(Blocked):
                verify_add_order(r,row)

    def test_optional_history_echoes_and_short_conditional_market(self):
        row=dict(self.row,order_status="Filled",cum_exec_qty=".50",leaves_qty="0")
        for key in ("trigger_by","trigger_direction","trigger_price","stop_order_type","price",
                    "sl_trigger_by","tp_trigger_by","take_profit","stop_loss","time_in_force"):
            del row[key]
        self.assertIs(verify_add_order(self.run_data,row),row)
        with self.assertRaises(Blocked):
            verify_add_order(self.run_data,dict(row,trigger_price="2000"))
        entry=dict(self.run_data["body"],side="Sell",position_idx=2,take_profit="1900",stop_loss="2050")
        body=dict(entry,pz_link_id="P1",order_link_id="add-link",stop_order_type="Stop",
                  trigger_price="2020",trigger_by="LastPrice")
        run=dict(self.run_data,body=entry,add_plan=dict(self.plan,body=body))
        row=dict(body,order_status="Untriggered",trigger_direction="1",order_id="add",
                 reduce_only=False,cum_exec_qty="0")
        self.assertIs(verify_add_order(run,row),row)
        with self.assertRaises(Blocked):
            verify_add_order(run,dict(row,trigger_direction=2))

    def test_triggered_child_needs_proven_parent_and_consistent_ordinary_order(self):
        row=dict(self.row,order_id="child",_plan_parent_id="add",order_status="New",
                 trigger_by="",stop_order_type="UNKNOWN",trigger_price="0",trigger_direction="UNKNOWN")
        with self.assertRaises(Blocked):
            verify_add_order(self.run_data,row)
        plan=triggered_plan(self.plan,row)
        self.assertEqual((plan["parent_id"],plan["order_id"]),("add","child"))
        r=dict(self.run_data,add_plan=plan)
        self.assertIs(verify_add_order(r,row),row)
        with self.assertRaises(Blocked):
            triggered_plan(plan,dict(row,order_id="another-child"))
        with self.assertRaises(Blocked):
            triggered_plan(self.plan,dict(row,_plan_parent_id="foreign"))
        for changes in (dict(trigger_by="MarkPrice"),dict(stop_order_type="StopLoss"),
                        dict(trigger_price="1981"),dict(order_status="Untriggered")):
            with self.subTest(changes=changes),self.assertRaises(Blocked):
                verify_add_order(r,dict(row,**changes))
        self.client.positions.return_value=[]
        self.client.active.return_value=[]
        self.client.planned_order=Mock(return_value=dict(row,order_status="Cancelled"))
        self.p.verify_flat(self.run_data)
        self.client.fills.assert_called_once_with("ETHUSDT","child")
        self.assertEqual(self.plan["order_id"],"add")

    def test_status_and_cumulative_fill_must_agree(self):
        for status,filled,left in (("Untriggered",".1",".4"),("Untriggered","0",".4"),
                                   ("PartiallyFilled","0",".5"),("PartiallyFilled",".1",".5"),
                                   ("Filled",".4","0"),("PendingCancel",".6","0"),
                                   ("Rejected",".1","0"),("Deactivated",".1","0"),("Unknown","0","0")):
            with self.subTest(status=status),self.assertRaises(Blocked):
                verify_add_order(self.run_data,dict(self.row,order_status=status,
                                                     cum_exec_qty=filled,leaves_qty=left))
        self.plan["max_exec_qty"]=".1"
        with self.assertRaisesRegex(Blocked,"回退"):
            verify_add_order(self.run_data,dict(self.row,order_status="Cancelled"))
        row=dict(self.row,order_status="Cancelled",cum_exec_qty=".2",leaves_qty="0")
        self.assertIs(verify_add_order(self.run_data,row),row)

    def test_only_own_plan_is_separated_from_protection(self):
        p,r=self.p,self.run_data
        p.save(r,"持仓中","已登记")
        self.client.active.return_value.append(dict(self.row,pz_link_id="P2",order_id="foreign",
                                                   order_link_id="foreign-link"))
        self.assertEqual(p.snapshot(r)[1],self.children+[self.row])
        with self.assertRaises(Blocked):
            p.holding(r)
        self.assertEqual(p.holding(r,allow_plan=True)[1],self.children)
        self.row["order_status"]="New"
        self.assertEqual(p.holding(r,allow_plan=True)[1],self.children)
        self.client.active.return_value[-1]["pz_link_id"]="P1"
        with self.assertRaisesRegex(Blocked,"其他挂单"):
            p.holding(r,allow_plan=True)
        self.client.active.return_value=[self.row,self.children[0]]
        with self.assertRaisesRegex(Blocked,"止损覆盖"):
            p.holding(r,allow_plan=True)

    def test_missing_split_requires_linked_evidence_and_original_id(self):
        self.plan["order_id"]=None
        missing=dict(self.row,pz_link_id="")
        self.client.active.return_value=self.children+[missing]
        plans=[]
        self.assertEqual(self.p.snapshot(self.run_data,plan_rows=plans)[1],self.children)
        self.assertEqual(plans,[self.row])
        self.client.linked_order.assert_called_once_with("ETHUSDT",missing)
        self.client.linked_order.return_value=dict(self.row,pz_link_id="P2")
        with self.assertRaises(Blocked):
            self.p.snapshot(self.run_data,plan_rows=[],observe=[])

    def test_holding_rejects_missing_duplicate_cancelled_or_executing_plan(self):
        with self.assertRaises(Blocked):
            self.p.holding(dict(self.run_data,add_plan=dict(self.plan,cancel_at=123)),allow_plan=True)
        for rows in ([],[self.row,self.row],[dict(self.row,order_status="PendingCancel")],
                     [dict(self.row,order_status="Active")],[dict(self.row,order_status="Deactivated")],
                     [dict(self.row,order_status="PartiallyFilled",cum_exec_qty=".1",leaves_qty=".4")],
                     [dict(self.row,order_link_id="other")],[dict(self.row,order_id="other")]):
            self.client.active.return_value=self.children+rows
            with self.subTest(rows=rows),self.assertRaises(Blocked):
                self.p.holding(self.run_data,allow_plan=True)

    def test_flat_requires_confirmed_terminal_and_no_residuals(self):
        p,r=self.p,self.run_data
        p.save(r,"持仓中","已登记")
        self.client.positions.return_value=[]
        self.client.active.return_value=[]
        self.client.planned_order=Mock()
        for row in (None,self.row,dict(self.row,order_status="Active"),dict(self.row,order_status="PendingCancel")):
            self.client.planned_order.return_value=row
            with self.subTest(row=row),self.assertRaises(Blocked):
                p.verify_flat(r)
        self.client.planned_order.return_value=dict(self.row,order_status="Deactivated",leaves_qty="0")
        p.verify_flat(r)
        with self.assertRaises(Blocked):
            p.verify_flat(dict(r,add_plan=dict(self.plan,status="Filled")))
        self.client.order.assert_not_called()
        self.client.active.return_value=[self.row]
        with self.assertRaises(Blocked):
            p.verify_flat(r)
        r.pop("add_plan")
        self.client.active.return_value=[dict(self.row,order_id="child",pz_link_id="")]
        with self.assertRaises(Blocked):
            p.verify_flat(r)

    def test_flat_compares_history_with_fill_records(self):
        self.client.positions.return_value=[]
        self.client.active.return_value=[]
        self.client.order.return_value=dict(self.row,order_status="Cancelled",cum_exec_qty=".2",leaves_qty="0")
        with self.assertRaisesRegex(Blocked,"成交明细"):
            self.p.verify_flat(self.run_data)
        self.client.fills.return_value=[dict(self.row,exec_type="Trade",exec_id="trade1",exec_qty=".2")]
        self.p.verify_flat(self.run_data)
        self.client.order.return_value["cum_exec_qty"]="0"
        with self.assertRaisesRegex(Blocked,"成交明细"):
            self.p.verify_flat(self.run_data)
