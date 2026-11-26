import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from cost_guard import oci_headroom, reserve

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
