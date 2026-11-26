import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from cost_guard import (approvals, carry_over, charge, oci_headroom, reminder_due, reserve,
                        roll, script_budgets, select_approval, settle, unrecorded)

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
APPROVAL = {"month": "2026-12", "github_minutes": 2000, "github_stop_usage": True,
            "oci_free_reviewed": True, "oci_ocpu_hours": 0, "oci_gb_hours": 0}


class CostTests(unittest.TestCase):
    def test_default_limit_is_1800(self):
        state = {"usage": {"month": "2026-12", "minutes": 1797}}
        self.assertEqual(reserve(state, APPROVAL, NOW), (True, 0))
        self.assertEqual(reserve(state, APPROVAL, NOW), (False, 0))

    def test_lower_account_headroom_applies(self):
        self.assertEqual(reserve({}, dict(APPROVAL, github_minutes=2), NOW), (False, 2))

    def test_month_rollover(self):
        state = {"usage": {"month": "2026-11", "minutes": 1800}, "halt": "SUCCESS"}
        self.assertEqual(reserve(state, APPROVAL, NOW), (True, 1797))
        self.assertEqual(state["usage"]["minutes"], 3)
        self.assertEqual(state["halt"], "SUCCESS")

    def test_missing_or_stale_account_verification(self):
        for bad in [{}, dict(APPROVAL, month="2026-11"), dict(APPROVAL, github_stop_usage=False)]:
            self.assertEqual(reserve({}, bad, NOW), (False, 0))

    def test_free_oci_shape_and_total_storage(self):
        self.assertTrue(oci_headroom(APPROVAL, False, 100, NOW))
        self.assertFalse(oci_headroom(APPROVAL, False, 101, NOW))
        self.assertFalse(oci_headroom(APPROVAL, True, 0, NOW))

    def test_prior_a1_usage_included(self):
        self.assertFalse(oci_headroom(dict(APPROVAL, oci_ocpu_hours=13), False, 0, NOW))
        self.assertFalse(oci_headroom(dict(APPROVAL, oci_gb_hours=73), False, 0, NOW))


class ApprovalSelectionTests(unittest.TestCase):
    def test_single_object_and_advance_list(self):
        upcoming = dict(APPROVAL, month="2027-01")
        self.assertEqual(select_approval(approvals(APPROVAL), NOW), APPROVAL)
        self.assertEqual(select_approval(approvals([upcoming, APPROVAL]), NOW), APPROVAL)
        self.assertEqual(select_approval(approvals([upcoming]), NOW), {})

    def test_ambiguous_or_malformed_approval_is_rejected(self):
        self.assertEqual(select_approval(approvals([APPROVAL, dict(APPROVAL)]), NOW), {})
        self.assertEqual(select_approval(approvals("2026-12"), NOW), {})
        self.assertEqual(select_approval(approvals([None, 3]), NOW), {})


class ReminderTests(unittest.TestCase):
    def test_only_last_three_utc_days(self):
        items = approvals(APPROVAL)
        self.assertIsNone(reminder_due(items, datetime(2026, 12, 28, 23, tzinfo=timezone.utc)))
        for day in (29, 30, 31):
            self.assertEqual(reminder_due(items, datetime(2026, 12, day, tzinfo=timezone.utc)),
                             "2027-01")

    def test_short_month_and_advance_approval(self):
        february = datetime(2027, 2, 26, tzinfo=timezone.utc)
        self.assertEqual(reminder_due([], february), "2027-03")
        self.assertIsNone(reminder_due([{"month": "2027-03"}], february))


class SettlementTests(unittest.TestCase):
    def reserved(self):
        state = {"usage": {"month": "2026-12", "minutes": 10}}
        self.assertTrue(reserve(state, APPROVAL, NOW)[0])
        return state

    def test_measured_runs_release_unused_reservation(self):
        for elapsed, billed in ((5, 1), (40, 1), (41, 2), (100, 2), (101, 3), (170, 3)):
            state = self.reserved()
            settle(state, "1000", 1000 + elapsed, False)
            self.assertEqual(state["usage"]["minutes"], 10 + billed, elapsed)

    def test_unmeasured_run_keeps_worst_case(self):
        for started in (None, "", "bad", "5000"):
            state = self.reserved()
            settle(state, started, 1000, False)
            self.assertEqual(state["usage"]["minutes"], 13)

    def test_stop_job_is_counted(self):
        state = self.reserved()
        settle(state, "1000", 1010, True)
        self.assertEqual(state["usage"]["minutes"], 12)


class BudgetTests(unittest.TestCase):
    def test_wait_budget_targets_one_minute_and_work_two(self):
        self.assertEqual(script_budgets("1000", 1010), (25, 85))
        self.assertEqual(script_budgets("1000", 1025), (10, 70))
        # Too late for the first minute: both budgets move to the two-minute target.
        self.assertEqual(script_budgets("1000", 1030), (65, 65))
        self.assertEqual(script_budgets("1000", 1090), (0, 0))
        self.assertEqual(script_budgets(None, 1000), (25, 75))

    def test_blocked_run_charge_includes_stop_job(self):
        state = {"usage": {"month": "2026-12", "minutes": 0}}
        self.assertEqual(charge(state, "1000", 1010, True), 2)
        self.assertEqual(charge(state, None, 1010, False), 3)
        self.assertEqual(state["usage"]["minutes"], 5)


class MonthBoundaryTests(unittest.TestCase):
    def test_run_crossing_midnight_is_carried_into_next_month(self):
        state = {"usage": {"month": "2026-11", "minutes": 100, "runs": ["1.1"]}}
        carry_over(state, NOW, 2)
        self.assertEqual(state["usage"]["carry"], {"month": "2026-12", "minutes": 2})
        ledger = roll(state, NOW)
        self.assertEqual((ledger["month"], ledger["minutes"], ledger["runs"]),
                         ("2026-12", 2, ["1.1"]))

    def test_same_month_end_carries_nothing(self):
        state = {"usage": {"month": "2026-12", "minutes": 1}}
        carry_over(state, NOW, 2)
        self.assertNotIn("carry", state["usage"])


class ReconcileTests(unittest.TestCase):
    def test_only_completed_unseen_runs_are_charged(self):
        ledger = {"month": "2026-12", "minutes": 0, "runs": ["5.1"]}
        runs = [{"id": 5, "run_attempt": 1, "status": "completed", "conclusion": "success"},
                {"id": 6, "run_attempt": 1, "status": "completed", "conclusion": "skipped"},
                {"id": 7, "run_attempt": 2, "status": "completed", "conclusion": "timed_out"},
                {"id": 8, "run_attempt": 1, "status": "queued", "conclusion": None},
                {"id": 9, "run_attempt": 1, "status": "completed", "conclusion": "failure"}]
        self.assertEqual(unrecorded(ledger, runs, "9.1"), ["7.2"])
        self.assertEqual(ledger["minutes"], 3)
        self.assertEqual(unrecorded(ledger, runs, "10.1"), ["9.1"])
        self.assertEqual(unrecorded(ledger, runs, "10.1"), [])
        self.assertEqual(ledger["minutes"], 6)
