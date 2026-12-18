"""Restart against the same temporary ledger and an independent simulated exchange."""
import unittest
from decimal import Decimal as D
from unittest.mock import patch

import test_planned_adds as plans
import test_runtime_isolation as runtime
from safex_reader.source import SWING


class PlanRestart(unittest.TestCase):
    def setUp(self):
        self.t = plans.PlannedAdds()
        self.addCleanup(self.t.doCleanups)
        self.t.setUp()
        self.x = self.t.x

    def restart(self):
        before = list(self.x.writes), list(self.x.mutations)
        e = runtime.RuntimeIsolation.restart(self.t)
        e.resume_if_ready()
        e.resume_swing()
        for _ in range(len(e.runs)):
            e.reconcile_one()
        self.assertFalse(e.recovery, e.status()["group_problems"])
        self.assertEqual((self.x.writes, self.x.mutations), before)
        return e

    def holding(self, e, rid, *, leg=1, plan=False):
        for _ in range(6):
            e.tick(e.runs[rid])
        run = e.runs[rid]
        self.assertEqual((run["state"], run["leg"]), ("持仓中", leg), run["detail"])
        self.assertFalse(run.get("review"))
        self.assertEqual(bool(run.get("add_plan")), plan)
        e.holding(run, allow_plan=plan)
        return run

    def test_untriggered_plans_restore_both_groups_without_new_orders(self):
        a = self.t.start()
        a_link = self.t.planned(a)
        b = self.t.start(SWING, plans.B_LONG)
        b_link = self.t.planned(b, quantity="0.20")
        before = self.x.active("ETHUSDT")
        e = self.restart()
        for rid, link in ((a, a_link), (b, b_link)):
            run = self.holding(e, rid, plan=True)
            pending = run["add_plan"]
            self.assertEqual(pending["body"]["order_link_id"], link)
            self.assertEqual(pending["order_id"], self.x.plans[link]["order_id"])
            self.assertEqual(run["pz_link_id"], self.x.plans[link]["pz_link_id"])
            self.assertEqual(pending["status"], "Untriggered")
        self.assertEqual(self.x.active("ETHUSDT"), before)
        self.assertEqual(len(self.x.writes), 4)

    def test_limit_activated_while_down_still_waits_for_actual_fill(self):
        rid = self.t.start()
        link = self.t.planned(rid)
        self.t.e.shutdown()
        self.x.price = "1980"
        self.x.activate(link)
        e = self.restart()
        run = self.holding(e, rid, plan=True)
        self.assertEqual(run["add_plan"]["status"], "New")
        self.assertEqual(run["add_plan"]["parent_id"], self.x.parents[link]["order_id"])
        self.assertEqual(run["add_plan"]["order_id"], self.x.plans[link]["order_id"])
        self.assertEqual(D(run["filled"]), D(1))
        self.x.execute(link)
        run = self.holding(e, rid, leg=2)
        self.assertEqual((run["pz_link_id"], D(run["filled"])), ("P1", D("2.01")))
        self.assertEqual(len(self.x.writes), 2)

    def test_swing_activated_and_filled_while_down_rechecks_split_protection(self):
        rid = self.t.start(SWING, plans.B_LONG)
        link = self.t.planned(rid, quantity="0.20")
        self.t.e.shutdown()
        self.x.activate(link)
        self.x.execute(link)
        e = self.restart()
        run = self.holding(e, rid, leg=2)
        self.assertEqual(run["pz_link_id"], "P1")
        self.assertEqual(run["order_id"], self.x.plans[link]["order_id"])
        self.assertEqual(D(run["verified_entry"]), D(1990))
        self.assertEqual((D(run["filled"]), D(run["split_qty"])), (D("0.40"), D("0.20")))
        owned = {r[0] for r in e.db.execute(
            "SELECT token FROM owners WHERE run_id=? AND kind='order' AND role='add'", (rid,))}
        self.assertEqual(owned, {self.x.parents[link]["order_id"], run["order_id"]})
        self.assertEqual(len(self.x.writes), 2)

    def test_completed_child_before_restart_preserves_second_leg_and_protection(self):
        rid = self.t.start(SWING, plans.B_LONG)
        link = self.t.planned(rid, quantity="0.20")
        self.x.activate(link)
        self.x.execute(link)
        self.t.m.advance(n=6)
        self.assertEqual(self.t.e.run["leg"], 2)
        before = self.x.active("ETHUSDT")
        run = self.holding(self.restart(), rid, leg=2)
        self.assertEqual(run["last_add"]["body"]["order_link_id"], link)
        self.assertEqual(run["order_id"], self.x.plans[link]["order_id"])
        self.assertEqual(self.x.active("ETHUSDT"), before)
        self.assertEqual(len(self.x.writes), 2)

    def unknown(self):
        self.x.lose_receipt = True
        rid = self.t.start()
        for _ in range(5):
            self.t.e.tick()
            if self.t.e.run.get("add_plan"):
                break
        pending = self.t.e.run["add_plan"]
        self.assertEqual(pending["status"], "Unknown")
        self.assertIsNone(pending["order_id"])
        link = pending["body"]["order_link_id"]
        return rid, link, self.x.plans.pop(link)

    def test_lost_receipt_and_lagging_readback_recover_by_original_link(self):
        rid, link, row = self.unknown()
        e = self.restart()
        e.tick()
        self.assertIsNone(e.run["add_plan"]["order_id"])
        self.x.plans[link] = row
        run = self.holding(e, rid, plan=True)
        self.assertEqual(run["add_plan"]["order_id"], row["order_id"])
        self.assertEqual(run["add_plan"]["body"]["order_link_id"], link)
        self.assertEqual(len(self.x.writes), 2)

    def test_missing_receipt_and_no_order_after_deadline_never_resubmits(self):
        _, link, _ = self.unknown()
        e = self.restart()
        with patch("safex_reader.planned_adds.time") as clock:
            clock.time.return_value = e.run["add_plan"]["submitted"] + 30
            e.supervise(e.run, {})
            e.supervise(e.run, {})
        self.assertTrue(e.run["review"])
        self.assertEqual(e.run["add_plan"]["body"]["order_link_id"], link)
        self.assertEqual(len(self.x.writes), 2)

    def test_never_schedule_a_previously_unsent_plan_after_restart(self):
        a = self.t.start()
        self.t.m.advance(a, n=1)
        b = self.t.start(SWING, plans.B_LONG)
        for _ in range(5):
            self.t.m.advance(b, n=1)
            if self.t.e.runs[b]["state"] == "持仓中":
                break
        for run in self.t.e.runs.values():
            self.assertEqual(run["state"], "持仓中")
            self.assertTrue(run["can_add"])
            self.assertFalse(run.get("add_plan"))
        e = self.restart()
        for price in ("2000", "1980"):
            self.x.price = price
            for rid in (a, b):
                self.assertFalse(self.holding(e, rid)["can_add"])
        self.assertEqual(len(self.x.writes), 2)

    def test_child_ownership_conflict_while_down_cannot_change_position(self):
        rid = self.t.start()
        link = self.t.planned(rid)
        self.t.e.shutdown()
        self.x.activate(link)
        self.x.plans[link]["pz_link_id"] = "other-split"
        e = self.restart()
        e.tick()
        self.assertTrue(e.runs[rid]["review"])
        self.assertEqual(e.runs[rid]["pz_link_id"], "P1")
        self.assertEqual(len(self.x.writes), 2)

    def assert_owner_conflict(self, rid, order_id):
        e = self.restart()
        self.assertTrue(e.runs[rid]["review"])
        self.assertFalse(e.account_problem)
        owner = e.db.execute("SELECT run_id FROM owners WHERE kind='order' AND token=?",
                             (order_id,)).fetchone()
        self.assertEqual(owner[0], "other")
        self.assertEqual(len(self.x.writes), 2)

    def test_conflicting_stop_owner_quarantines_only_its_strategy(self):
        rid = self.t.start()
        link = self.t.planned(rid)
        oid = self.x.plans[link]["order_id"]
        with self.t.e.db:
            self.t.e.db.execute("UPDATE owners SET run_id='other' WHERE kind='order' AND token=?", (oid,))
        self.assert_owner_conflict(rid, oid)

    def test_triggered_child_already_owned_elsewhere_cannot_be_adopted(self):
        rid = self.t.start()
        link = self.t.planned(rid)
        self.t.e.shutdown()
        self.x.activate(link)
        oid = self.x.plans[link]["order_id"]
        with self.t.e.db:
            self.t.e.db.execute("INSERT INTO owners(kind,token,run_id,role) VALUES('order',?,'other','add')",
                                (oid,))
        self.assert_owner_conflict(rid, oid)

    def test_completed_child_cannot_recover_under_different_parent(self):
        rid = self.t.start()
        link = self.t.planned(rid)
        self.x.activate(link)
        self.x.execute(link)
        self.t.m.advance()
        original = self.t.e.run["last_add"]["parent_id"]
        self.t.e.shutdown()
        self.x.parents[link]["order_id"] = "different-parent"
        e = self.restart()
        self.assertTrue(e.runs[rid]["review"])
        self.assertEqual(e.runs[rid]["last_add"]["parent_id"], original)
        self.assertEqual(len(self.x.writes), 2)
