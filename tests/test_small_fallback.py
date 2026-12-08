"""1 OCPU / 6 GB fallback: its own stack, its own state file, the same safety checks.

No test reaches OCI or Telegram: fake APIs per stack, mocked network.
"""

import hashlib
import io
import json
import sys
import unittest
import zipfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import micro_retry as micro  # noqa: E402
import oci_retry as retry  # noqa: E402
import test_micro_retry as mr  # noqa: E402
import test_oci_retry as base  # noqa: E402

SMALL_ID = "ocid1.ormstack.oc1.ap-osaka-1.small"


def small_plan():
    target = micro.small_target(base.TARGET)
    plan = base.plan()
    after = plan["resource_changes"][0]["change"]["after"]
    plan["resource_changes"][0]["address"] = target["address"]
    after["display_name"] = target["name"]
    after["shape_config"] = [{"ocpus": 1, "memory_in_gbs": 6}]
    after["source_details"][0]["source_id"] = "ocid1.image.oc1.ap-osaka-1.newer"
    data = [{"type": "oci_core_subnets", "mode": "data", "values": {}}]
    plan["prior_state"] = {"values": {"root_module": {"resources": data}}}
    return target, plan


class SmallPlanTests(unittest.TestCase):
    def test_pinned_main_tf_is_the_file_in_the_repository(self):
        text = (ROOT / "deploy" / "small-stack" / "main.tf").read_bytes()
        self.assertEqual(hashlib.sha256(text).hexdigest(), micro.SMALL_MAIN_TF_SHA256)
        self.assertIn(b'display_name        = "ai-media-a1-small"', text)
        self.assertIn(b"ocpus         = 1", text)
        self.assertIn(b"memory_in_gbs = 6", text)

    def test_small_plan_passes_and_the_main_size_does_not(self):
        target, plan = small_plan()
        self.assertEqual(retry.validate_plan(plan, target), 1)
        self.assertEqual(retry.plan_image(plan), "ocid1.image.oc1.ap-osaka-1.newer")
        plan["resource_changes"][0]["change"]["after"]["shape_config"] = [
            {"ocpus": 2, "memory_in_gbs": 12}]
        with self.assertRaises(retry.Halt):
            retry.validate_plan(plan, target)

    def test_main_target_still_refuses_one_by_six(self):
        plan = base.plan()
        plan["resource_changes"][0]["change"]["after"]["shape_config"] = [
            {"ocpus": 1, "memory_in_gbs": 6}]
        with self.assertRaises(retry.Halt):
            retry.validate_plan(plan, base.TARGET)

    def test_small_plan_refuses_anything_it_would_manage_besides_the_instance(self):
        target, plan = small_plan()
        plan["prior_state"]["values"]["root_module"]["resources"].append(
            {"type": "oci_core_vcn", "mode": "managed", "values": {"id": "x"}})
        with self.assertRaises(retry.Halt):
            retry.validate_plan(plan, target)

    def test_small_plan_checks_subnet_key_compartment_and_boot_size(self):
        for path, value in ((("create_vnic_details", 0, "subnet_id"), "ocid1.subnet.oc1.ap-osaka-1.x"),
                            (("metadata", "ssh_authorized_keys"), "ssh-ed25519 other"),
                            (("compartment_id",), "other"),
                            (("source_details", 0, "boot_volume_size_in_gbs"), "200"),
                            (("source_details", 0, "source_id"), "ocid1.image.oc1.us-ashburn-1.x")):
            with self.subTest(path=path):
                target, plan = small_plan()
                node = plan["resource_changes"][0]["change"]["after"]
                for key in path[:-1]:
                    node = node[key]
                node[path[-1]] = value
                with self.assertRaises(retry.Halt):
                    retry.validate_plan(plan, target)

    def test_single_main_tf_accepts_only_that_one_file(self):
        def archive(files):
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as handle:
                for name, data in files.items():
                    handle.writestr(name, data)
            return buffer.getvalue()
        body = b"resource {}"
        digest = hashlib.sha256(body).hexdigest()
        self.assertEqual(retry.single_main_tf(archive({"main.tf": body})), digest)
        self.assertEqual(retry.single_main_tf(archive({"small-stack/main.tf": body})), digest)
        for files in ({"main.tf": body, "extra.tf": b""}, {"other.tf": body},
                      {"../main.tf": body}):
            with self.subTest(files=list(files)), self.assertRaises(retry.Halt):
                retry.single_main_tf(archive(files))

    def test_headroom_counts_the_small_size(self):
        from cost_guard import oci_headroom
        approval = {"month": "2026-11", "oci_free_reviewed": True,
                    "oci_ocpu_hours": 0, "oci_gb_hours": 0}
        self.assertTrue(oci_headroom(approval, False, 50, mr.NOW, 1, 6))
        self.assertFalse(oci_headroom(approval, True, 50, mr.NOW, 1, 6))


class StacksRM:
    def __init__(self, stacks):
        self.stacks = stacks
        self.lookups = 0

    def get_stack(self, stack_id):
        return NS(data=NS(compartment_id="comp"))

    def list_stacks(self, compartment_id, display_name):
        self.lookups += 1
        return [stack for stack in self.stacks if stack.display_name == display_name]


class MainOCI(mr.RecordingOCI):
    def __init__(self, stacks, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.rm = StacksRM(stacks)

    def pages(self, method, *args, **kwargs):
        return iter(method(*args, **kwargs))


class SmallOCI(mr.RecordingOCI):
    def inspect_instance(self, instance, target):
        return dict(mr.SERVER, name=target["name"], ocpus=1, ram_gb=6)


class FallbackTests(mr.MicroCase):
    def setUp(self):
        super().setUp()
        self.stacks = [NS(id=SMALL_ID, display_name=retry.SMALL_STACK, lifecycle_state="ACTIVE")]
        self.main = MainOCI(self.stacks)
        self.small = SmallOCI()
        self.targets = []

    def factory(self, oci_env, deadline):
        return self.small if oci_env["OCI_STACK_ID"] == SMALL_ID else self.main

    def run_once(self, after=0):
        with patch.object(micro.core.Retry, "run", autospec=True,
                          side_effect=self.record(micro.core.Retry.run)):
            return self.go(after=after, factory=self.factory)

    def record(self, original):
        def run(runner):
            self.targets.append(runner.target)
            return original(runner)
        return run

    def small_state(self):
        return json.loads((self.state_dir / "small" / "state.json").read_text())

    def day(self):
        return self.state()["daily"][(mr.NOW + timedelta(hours=9)).strftime("%Y-%m-%d")]

    def test_capacity_on_two_by_twelve_goes_on_to_one_by_six_in_the_same_run(self):
        self.assertEqual(self.run_once(), 0)
        self.assertEqual([op for op, _ in self.main.sent_names], ["PLAN", "APPLY"])
        self.assertEqual([op for op, _ in self.small.sent_names], ["PLAN", "APPLY"])
        self.assertEqual([t.get("small", False) for t in self.targets], [False, True])
        small = self.targets[1]
        self.assertEqual((small["name"], small["address"], small["subnet"], small["ssh_sha256"]),
                         (micro.SMALL_NAME, micro.SMALL_ADDRESS, base.TARGET["subnet"],
                          base.TARGET["ssh_sha256"]))
        self.assertEqual(self.small_state()["last"], "CAPACITY_UNAVAILABLE")
        self.assertNotIn("halt", self.state())
        self.assertEqual((self.day()["small_applies"], self.day()["small_capacity"]), (1, 1))
        self.assertIn("small result=CAPACITY_UNAVAILABLE", self.output.getvalue())
        self.assertEqual(self.sent, [])

    def test_one_by_six_success_ends_the_whole_retry(self):
        self.small.apply_result = "success"
        self.run_once()
        state = self.state()
        self.assertEqual(state["halt"], "SUCCESS")
        self.assertEqual((state["server"]["ocpus"], state["server"]["ram_gb"]), (1, 6))
        self.assertIn("SUCCESS", self.sent[-1])
        self.assertIn("1 OCPU / 6 GB", self.sent[-1])
        self.run_once(after=20)
        self.assertEqual(self.made, 0)

    def test_no_stack_no_fallback(self):
        self.stacks.clear()
        self.run_once()
        self.assertEqual(self.small.sent_names, [])
        self.assertFalse((self.state_dir / "small").exists())
        self.assertIn("small_lookup found=0", self.output.getvalue())

    def test_two_stacks_of_that_name_mean_no_fallback(self):
        self.stacks.append(NS(id=SMALL_ID + "2", display_name=retry.SMALL_STACK,
                              lifecycle_state="ACTIVE"))
        self.run_once()
        self.assertEqual(self.small.sent_names, [])

    def test_switch_off_in_the_env_file(self):
        self.env["OCI_RETRY_SMALL"] = "0"
        self.run_once()
        self.assertEqual(self.small.sent_names, [])
        self.assertEqual(self.main.rm.lookups, 0)

    def test_one_by_six_waits_before_its_requests(self):
        self.run_once()
        pauses = [c.args[0] for c in self.slept.call_args_list
                  if micro.SMALL_PAUSE[0] <= c.args[0] <= micro.SMALL_PAUSE[1]]
        self.assertEqual(len(pauses), 1)
        self.assertIn("small pause=", self.output.getvalue())

    def test_pause_is_skipped_when_it_does_not_fit_but_the_pass_still_runs(self):
        with patch.object(micro, "SMALL_PAUSE", (10 * 60, 10 * 60)):
            self.run_once()
        self.assertIn("small pause skipped=time", self.output.getvalue())
        self.assertEqual([op for op, _ in self.small.sent_names], ["PLAN", "APPLY"])

    def test_no_fallback_when_two_by_twelve_did_not_end_with_capacity(self):
        self.main.refuse_by = {"APPLY": [mr.throttle()]}
        self.run_once()
        self.assertEqual(self.small.sent_names, [])

    def test_no_fallback_without_enough_time_left(self):
        with patch.object(micro, "WAIT_SECONDS", micro.SMALL_MIN_SECONDS - 1):
            self.run_once()
        self.assertEqual(self.small.sent_names, [])

    def test_unclear_one_by_six_apply_holds_every_two_by_twelve_request_back(self):
        self.small.refuse_by = {"APPLY": [TimeoutError("x")]}
        self.run_once()
        self.assertEqual(self.small_state()["pending"]["operation"], "APPLY")
        before = len(self.main.sent_names)
        self.run_once(after=20)
        self.assertEqual(len(self.main.sent_names), before)       # nothing for 2/12
        self.assertIn("result=SMALL_IN_PROGRESS", self.last_line())
        self.assertEqual(len(self.small.sent("APPLY")), 1)        # never sent again

    def test_one_by_six_apply_refused_with_429_does_not_hold_two_by_twelve_back(self):
        """2026-12-04 03-08 KST: a 429-refused 1/6 Apply kept 2/12 out of every run."""
        self.small.refuse_by = {"APPLY": [mr.throttle()]}
        self.run_once()                                            # run 1: small Apply 429
        self.assertTrue(self.small_state()["pending"]["throttled"])
        self.small.refuse_by = {}
        self.run_once(after=20)                                    # run 2: 2/12 goes, 1/6 rests
        self.assertEqual(len(self.main.sent("APPLY")), 2)
        self.assertNotIn("SMALL_IN_PROGRESS", self.output.getvalue())
        self.assertIn("small skipped=every", self.output.getvalue())
        self.assertEqual(len(self.small.sent("APPLY")), 1)
        self.run_once(after=20)                                    # run 3: 1/6 still rests
        self.run_once(after=20)                                    # run 4: 1/6 resent first
        self.assertTrue(self.targets[-2].get("small"))
        self.assertEqual(self.small.sent("APPLY")[0], self.small.sent("APPLY")[1])

    def test_a_new_one_by_six_pass_starts_every_third_run_only(self):
        for minutes in (0, 20, 20, 20):
            self.run_once(after=minutes)
        self.assertEqual(len(self.main.sent("APPLY")), 4)          # 2/12 every run
        self.assertEqual(len(self.small.sent("PLAN")), 2)          # runs 1 and 4 (and the
        self.assertEqual(self.output.getvalue().count("small skipped=every"), 2)  # replans)

    def test_fallback_halt_turns_only_the_fallback_off_and_alerts_once(self):
        self.small.invalid = True
        self.run_once()
        state = self.state()
        self.assertEqual(state["small_off"]["code"], "PLAN_VALIDATION_FAILED")
        self.assertNotIn("halt", state)
        self.assertEqual(len([t for t in self.sent if "SMALL_OFF" in t]), 1)
        self.run_once(after=20)
        self.assertEqual(len(self.small.sent("PLAN")), 1)
        self.assertEqual(len(self.main.sent("APPLY")), 2)          # 2/12 goes on
        self.assertEqual(len([t for t in self.sent if "SMALL_OFF" in t]), 1)

    def test_missing_fallback_file_after_it_was_made_stops_every_request(self):
        self.run_once()
        (self.state_dir / "small" / "state.json").unlink()
        before = len(self.main.sent_names)
        self.assertEqual(self.run_once(after=20), 1)
        self.assertEqual(len(self.main.sent_names), before)
        self.assertIn("STATE_MISSING", self.sent[-1])

    def test_summary_shows_one_by_six_applies(self):
        self.run_once()
        with patch.object(micro, "timer_state", return_value="active"):
            self.go("heartbeat")
        self.assertIn("1/6 시도 1 · 1/6 Plan 제출 1 · 1/6 Apply 제출 1 · 1/6 429 0 · "
                      "1/6 용량 부족 1", self.sent[-1])


if __name__ == "__main__":
    unittest.main()
