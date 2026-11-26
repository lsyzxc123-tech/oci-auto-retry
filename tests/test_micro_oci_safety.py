"""Shared OCI safety tests re-run against the AMD Micro runner, plus Micro-only limits.

The GitHub Actions suite (test_oci_retry) stays the source of the common scenarios; here the
same OrchestrationTests run with BoundedRetry, so every safety property is checked in both
operating modes.
"""

import sys
import time
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import micro_retry as micro  # noqa: E402
import oci_retry as retry  # noqa: E402
import test_oci_retry as base  # noqa: E402

TARGET = base.TARGET


class MicroOrchestrationTests(base.OrchestrationTests):
    """Every common orchestration scenario, with the Micro runner and its job prefix."""

    def setUp(self):
        super().setUp()
        self.runner = micro.BoundedRetry(self.store, self.api, TARGET, {}, time.monotonic() + 100)

    def test_micro_jobs_use_their_own_prefix(self):
        self.api.submit.side_effect = lambda operation, name, plan_id: base.job(
            operation, "ACCEPTED", name)
        self.runner.poll = lambda item: item
        self.runner.run()
        self.assertTrue(self.api.submit.call_args.args[1].startswith("oci-micro-"))


class RunLimitTests(unittest.TestCase):
    """Per run: at most one Plan and one Apply, even with a 15 minute budget."""

    def setUp(self):
        self.api = Mock(stack_id="stack")
        self.api.inspect.return_value = ([], False, [], [])
        self.api.jobs.return_value = []
        self.api.submit.side_effect = lambda operation, name, plan_id: base.job(
            operation, "ACCEPTED", name)
        self.api.failure.return_value = "CAPACITY_UNAVAILABLE"
        self.store = Mock(data={})
        now = time.monotonic()
        self.runner = micro.BoundedRetry(self.store, self.api, TARGET, {}, now + 600, now + 700)
        sleep = patch.object(retry.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def submits(self):
        return [call.args[0] for call in self.api.submit.call_args_list]

    def test_fresh_run_plans_and_applies_once_then_stops_on_capacity(self):
        self.api.job.side_effect = lambda job_id: base.job(
            "PLAN" if self.api.submit.call_args.args[0] == "PLAN" else "APPLY",
            "SUCCEEDED" if self.api.submit.call_args.args[0] == "PLAN" else "FAILED", job_id)
        self.assertEqual(self.runner.run(), "CAPACITY_UNAVAILABLE")
        self.assertEqual(self.submits(), ["PLAN", "APPLY"])
        self.assertNotIn("pending", self.store.data)  # nothing phantom left behind
        self.assertEqual(self.store.data["attempts"], 1)

    def test_prior_plan_allows_replan_but_not_a_second_apply(self):
        self.store.data["pending"] = {"name": "prior", "operation": "PLAN", "id": "prior",
                                      "time": retry.timestamp()}

        def job(job_id):
            if job_id == "prior":
                return base.job("PLAN", "SUCCEEDED", "prior")
            operation = [c.args[0] for c in self.api.submit.call_args_list
                         if c.args[1] == job_id][0]
            return base.job(operation, "SUCCEEDED" if operation == "PLAN" else "FAILED", job_id)

        self.api.job.side_effect = job
        self.api.submit.side_effect = lambda operation, name, plan_id: NS(
            id=name, operation=operation, lifecycle_state="ACCEPTED", display_name=name,
            stack_id="stack")
        self.assertEqual(self.runner.run(), "CAPACITY_REPLANNED")
        self.assertEqual(self.submits(), ["APPLY", "PLAN"])
        pending = self.store.data["pending"]
        self.assertEqual(pending["operation"], "PLAN")
        self.assertEqual(pending["id"], pending["name"])  # a real, identified job
        self.assertEqual(self.store.data["attempts"], 1)

    def test_limit_is_checked_before_the_write_ahead_record(self):
        self.runner.submitted.add("APPLY")
        saves = self.store.save.call_count
        with self.assertRaises(micro.RunLimit):
            self.runner.submit("APPLY", "plan")
        self.assertEqual(self.store.save.call_count, saves)
        self.assertNotIn("pending", self.store.data)
        self.api.submit.assert_not_called()


def foreign(name, created):
    return NS(id="x", operation="APPLY", lifecycle_state="SUCCEEDED", display_name=name,
              stack_id="stack", time_created=created)


class ModeInterlockTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock(stack_id="stack")
        self.api.inspect.return_value = ([], False, [], [])
        self.store = Mock(data={})
        self.now = retry.utcnow()

    def test_micro_halts_on_github_job_after_activation(self):
        runner = micro.BoundedRetry(self.store, self.api, TARGET, {}, time.monotonic() + 100,
                                    foreign_since=self.now - timedelta(hours=1))
        self.api.jobs.return_value = [foreign("oci-retry-abc", self.now)]
        with self.assertRaisesRegex(retry.Halt, "MODE_CONFLICT"):
            runner.run()
        self.api.submit.assert_not_called()

    def test_micro_ignores_github_history_before_activation(self):
        runner = micro.BoundedRetry(self.store, self.api, TARGET, {}, time.monotonic() + 100,
                                    foreign_since=self.now)
        self.api.jobs.return_value = [foreign("oci-retry-old", self.now - timedelta(days=3))]
        self.api.submit.side_effect = lambda operation, name, plan_id: base.job(
            operation, "ACCEPTED", name)
        runner.poll = lambda item: item
        self.assertEqual(runner.run(), "JOB_IN_PROGRESS")
        self.assertEqual(self.api.submit.call_args.args[0], "PLAN")

    def test_conflict_is_rechecked_right_before_apply(self):
        runner = micro.BoundedRetry(self.store, self.api, TARGET, {}, time.monotonic() + 100,
                                    foreign_since=self.now - timedelta(hours=1))
        self.store.data["pending"] = {"name": "ours", "operation": "PLAN", "id": "job-id",
                                      "time": retry.timestamp()}
        self.api.job.return_value = base.job("PLAN")
        self.api.jobs.side_effect = [[], [foreign("oci-retry-new", self.now)]]
        runner.poll = lambda item: item
        with self.assertRaisesRegex(retry.Halt, "MODE_CONFLICT"):
            runner.run()
        self.api.submit.assert_not_called()

    def test_github_runner_halts_on_recent_micro_job_only(self):
        runner = retry.Retry(self.store, self.api, TARGET, {}, time.monotonic() + 100)
        runner.foreign_prefix = retry.MICRO_PREFIX
        runner.foreign_since = self.now - retry.FOREIGN_WINDOW
        self.api.jobs.return_value = [foreign("oci-micro-1", self.now - timedelta(hours=2))]
        with self.assertRaisesRegex(retry.Halt, "MODE_CONFLICT"):
            runner.run()
        self.api.jobs.return_value = [foreign("oci-micro-1", self.now - timedelta(hours=25))]
        self.api.submit.side_effect = lambda operation, name, plan_id: base.job(
            operation, "ACCEPTED", name)
        runner.poll = lambda item: item
        self.assertEqual(runner.run(), "JOB_IN_PROGRESS")
        self.assertTrue(self.api.submit.call_args.args[1].startswith("oci-retry-"))

    def test_github_entry_point_enables_the_interlock(self):
        case = base.EntryPointTests("test_success_is_persistent")
        case.setUp()
        with patch.object(retry, "GitHubState", return_value=case.store), \
                patch.object(retry, "OCI"), patch.object(retry, "Retry") as runner, \
                patch("sys.stdout"):
            runner.return_value.run.return_value = "JOB_IN_PROGRESS"
            retry.main(case.env)
        self.assertEqual(runner.return_value.foreign_prefix, "oci-micro-")
        self.assertLess(retry.utcnow() - runner.return_value.foreign_since,
                        retry.FOREIGN_WINDOW + timedelta(minutes=1))

    def test_mode_conflict_is_terminal_and_explained(self):
        self.assertIn("MODE_CONFLICT", retry.TERMINAL)
        self.assertIn("MODE_CONFLICT", retry.REASONS)


class InstancePrincipalTests(unittest.TestCase):
    ENV = {"OCI_AUTH": "instance_principal", "OCI_STACK_ID": "ocid1.ormstack.oc1..x"}

    def fake_oci(self, **signer):
        oci = Mock()
        oci.auth.signers.InstancePrincipalsSecurityTokenSigner.return_value = NS(
            **{"region": retry.REGION, "tenancy_id": "ocid1.tenancy.oc1..t", **signer})
        return oci

    def test_config_comes_from_the_signer_without_any_key(self):
        config, signer = retry.auth_config(self.fake_oci(), self.ENV)
        self.assertEqual(config, {"region": retry.REGION, "tenancy": "ocid1.tenancy.oc1..t",
                                  "log_requests": False})
        self.assertNotIn("key_content", config)

    def test_unreachable_metadata_is_retryable_not_fatal(self):
        oci = Mock()
        oci.auth.signers.InstancePrincipalsSecurityTokenSigner.side_effect = OSError("imds")
        with self.assertRaises(retry.AuthUnavailable):
            retry.auth_config(oci, self.ENV)

    def test_wrong_region_or_tenancy_halts(self):
        with self.assertRaisesRegex(retry.Halt, "PLAN_VALIDATION_FAILED"):
            retry.auth_config(self.fake_oci(region="ap-tokyo-1"), self.ENV)
        with self.assertRaisesRegex(retry.Halt, "AUTH_ERROR"):
            retry.auth_config(self.fake_oci(tenancy_id=None), self.ENV)
        with self.assertRaisesRegex(retry.Halt, "AUTH_ERROR"):
            retry.auth_config(self.fake_oci(), {"OCI_AUTH": "instance_principal"})

    def test_github_secrets_path_is_unchanged(self):
        with self.assertRaisesRegex(retry.Halt, "AUTH_ERROR"):
            retry.auth_config(Mock(), {"OCI_STACK_ID": "x"})

    def test_real_sdk_clients_accept_the_instance_principal_signer(self):
        import oci

        class Offline(oci.auth.signers.InstancePrincipalsSecurityTokenSigner):
            """The real signer type, without contacting the metadata service."""

            def __init__(self, **kwargs):
                self.region, self.tenancy_id = retry.REGION, "ocid1.tenancy.oc1..t"

        with patch.object(oci.auth.signers, "InstancePrincipalsSecurityTokenSigner", Offline), \
                patch("oci.base_client.BaseClient.call_api") as network:
            api = retry.OCI(self.ENV, read_only=True)
        network.assert_not_called()
        self.assertEqual((api.tenancy, api.stack_id),
                         ("ocid1.tenancy.oc1..t", "ocid1.ormstack.oc1..x"))
        self.assertIsInstance(api.rm.base_client.signer, Offline)


class RateLimited(Exception):
    status = 429


class BackoffTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.sleeps = []
        self.proxy = micro.Backoff(self.client, time.monotonic() + 1000, self.sleeps.append)

    def test_read_retried_twice_then_succeeds(self):
        self.client.get_job.side_effect = [RateLimited(), RateLimited(), "ok"]
        self.assertEqual(self.proxy.get_job("id"), "ok")
        self.assertEqual(len(self.sleeps), 2)
        self.assertTrue(5 <= self.sleeps[0] <= 6.25 and 20 <= self.sleeps[1] <= 25)

    def test_read_gives_up_after_bounded_retries(self):
        self.client.list_jobs.side_effect = RateLimited()
        with self.assertRaises(RateLimited):
            self.proxy.list_jobs()
        self.assertEqual(self.client.list_jobs.call_count, 3)

    def test_job_creation_is_never_retried(self):
        self.client.create_job.side_effect = RateLimited()
        with self.assertRaises(RateLimited):
            self.proxy.create_job("request")
        self.assertEqual((self.client.create_job.call_count, self.sleeps), (1, []))

    def test_other_errors_are_not_retried(self):
        self.client.get_stack.side_effect = base.FakeServiceError(404, "NotAuthorizedOrNotFound")
        with self.assertRaises(base.FakeServiceError):
            self.proxy.get_stack("id")
        self.assertEqual(self.sleeps, [])

    def test_backoff_never_passes_the_deadline(self):
        proxy = micro.Backoff(self.client, time.monotonic() + 3, self.sleeps.append)
        self.client.get_job.side_effect = RateLimited()
        with self.assertRaises(RateLimited):
            proxy.get_job("id")
        self.assertEqual(self.sleeps, [])

    def test_attributes_pass_through(self):
        self.client.base_client = "base"
        self.assertEqual(self.proxy.base_client, "base")

    def test_make_api_wraps_every_client(self):
        api = NS(rm=Mock(), identity=Mock(), compute=Mock(), storage=Mock(), network=Mock())
        with patch.object(retry, "OCI", return_value=api) as factory:
            wrapped = micro.make_api({"OCI_AUTH": "instance_principal"}, time.monotonic())
        factory.assert_called_once_with({"OCI_AUTH": "instance_principal"})
        for name in ("rm", "identity", "compute", "storage", "network"):
            self.assertIsInstance(getattr(wrapped, name), micro.Backoff)


class ProviderAddressTests(unittest.TestCase):
    """Saved stacks without required_providers use the legacy hashicorp/oci address."""

    def test_both_oci_provider_addresses_are_accepted_and_nothing_else(self):
        for provider, ok in (("registry.terraform.io/oracle/oci", True),
                             ("registry.terraform.io/hashicorp/oci", True),
                             ("registry.terraform.io/evil/oci", False),
                             ("registry.terraform.io/hashicorp/aws", False), (None, False)):
            with self.subTest(provider=provider):
                plan = base.plan()
                plan["resource_changes"][0]["provider_name"] = provider
                if ok:
                    retry.validate_plan(plan, TARGET)
                else:
                    with self.assertRaisesRegex(retry.Halt, "PLAN_VALIDATION_FAILED"):
                        retry.validate_plan(plan, TARGET)


class ComputedFieldTests(unittest.TestCase):
    """Unknown computed fields pass only when the Plan's configuration leaves them unset."""

    def plan(self, unknown, extra=None, vnic_extra=None):
        import test_oci_deploy as shapes

        plan = shapes.with_configuration(base.plan(), extra, vnic_extra)
        plan["resource_changes"][0]["change"]["after_unknown"] = unknown
        return plan

    def blocked(self, plan):
        with self.assertRaisesRegex(retry.Halt, "PLAN_VALIDATION_FAILED"):
            retry.validate_plan(plan, TARGET)

    def test_unset_computed_fields_may_be_unknown(self):
        import test_oci_deploy as shapes

        retry.validate_plan(self.plan(shapes.REAL_UNKNOWN), TARGET)

    def test_a_set_but_unknown_field_is_blocked(self):
        reference = {"references": ["oci_core_capacity_reservation.x.id"]}
        self.blocked(self.plan({"capacity_reservation_id": True},
                               {"capacity_reservation_id": reference}))
        self.blocked(self.plan({"create_vnic_details": [{"vlan_id": True}]},
                               vnic_extra={"vlan_id": {"references": ["oci_core_vlan.x.id"]}}))
        self.blocked(self.plan({"source_details": [{"kms_key_id": True}]},
                               {"source_details": [{"kms_key_id": reference}]}))

    def test_required_fields_must_be_known_even_if_unset(self):
        for unknown in ({"display_name": True}, {"metadata": True},
                        {"shape_config": [{"ocpus": True}]},
                        {"source_details": [{"boot_volume_size_in_gbs": True}]},
                        {"create_vnic_details": [{"subnet_id": True}]}):
            with self.subTest(unknown=unknown):
                self.blocked(self.plan(unknown))

    def test_missing_configuration_fails_closed(self):
        plan = self.plan({"capacity_reservation_id": True})
        del plan["configuration"]
        self.blocked(plan)
        plan = self.plan({"capacity_reservation_id": True})
        plan["configuration"]["root_module"]["resources"][0]["address"] = "oci_core_instance.other"
        self.blocked(plan)

    def test_indexed_address_matches_its_configuration(self):
        plan = self.plan({"capacity_reservation_id": True})
        target = dict(TARGET, address=TARGET["address"] + "[0]")
        plan["resource_changes"][0]["address"] = target["address"]
        retry.validate_plan(plan, target)


class FreeTierTests(unittest.TestCase):
    """The Micro's own boot volume counts against the 200 GB Always Free block storage."""

    APPROVAL = {"month": "2026-12", "oci_free_reviewed": True, "oci_ocpu_hours": 0,
                "oci_gb_hours": 0}

    def test_micro_boot_volume_leaves_room_for_the_arm_server(self):
        from cost_guard import oci_headroom
        now = retry.datetime(2026, 12, 1, tzinfo=retry.timezone.utc)
        self.assertTrue(oci_headroom(self.APPROVAL, False, 47, now))   # 47 + 100 <= 200
        self.assertTrue(oci_headroom(self.APPROVAL, False, 100, now))
        self.assertFalse(oci_headroom(self.APPROVAL, False, 101, now))  # e.g. Micro 47 + 54
        self.assertFalse(oci_headroom(dict(self.APPROVAL, oci_free_reviewed=False), False, 0, now))

    def test_micro_approval_needs_no_github_fields(self):
        from cost_guard import oci_approved
        now = retry.datetime(2026, 12, 5, tzinfo=retry.timezone.utc)
        self.assertTrue(oci_approved(self.APPROVAL, now))
        self.assertFalse(oci_approved(dict(self.APPROVAL, month="2026-11"), now))
        self.assertFalse(oci_approved(dict(self.APPROVAL, oci_gb_hours=-1), now))
        self.assertFalse(oci_approved(dict(self.APPROVAL, oci_ocpu_hours="0"), now))


if __name__ == "__main__":
    unittest.main()
