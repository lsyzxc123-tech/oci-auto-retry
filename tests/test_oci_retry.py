import contextlib
import copy
import hashlib
import io
import json
import sys
import tempfile
import time
import unittest
import unittest.mock
import zipfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import oci_retry as retry

KEY = "ssh-ed25519 fixture"
TARGET = {"name": "arm", "address": "oci_core_instance.arm", "compartment": "compartment",
          "ad": "sample:AP-OSAKA-1-AD-1", "image": "ocid1.image.oc1.ap-osaka-1.fixture",
          "subnet": "ocid1.subnet.oc1.ap-osaka-1.fixture", "config_sha256": "a" * 64,
          "ssh_sha256": hashlib.sha256(KEY.encode()).hexdigest()}
ENV = dict.fromkeys(retry.SECRETS, "sensitive-marker")
ENV["OCI_REGION"] = retry.REGION


def plan():
    instance = {"address": TARGET["address"], "type": "oci_core_instance", "mode": "managed",
                "provider_name": "registry.terraform.io/oracle/oci",
                "change": {"actions": ["create"], "before": None, "after": {
                    "display_name": TARGET["name"], "compartment_id": TARGET["compartment"],
                    "availability_domain": TARGET["ad"], "shape": retry.SHAPE,
                    "shape_config": [{"ocpus": 2, "memory_in_gbs": 12}],
                    "source_details": [{"source_type": "image", "source_id": TARGET["image"],
                                        "boot_volume_size_in_gbs": "100"}],
                    "create_vnic_details": [{"subnet_id": TARGET["subnet"], "assign_public_ip": True}],
                    "metadata": {"ssh_authorized_keys": KEY}}}}
    resources = [{"type": kind, "mode": "managed", "values": {"id": TARGET["subnet"]}}
                 for kind in retry.NETWORK_TYPES]
    return {"format_version": "1.2", "resource_changes": [instance],
            "prior_state": {"values": {"root_module": {"resources": resources}}}}


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.plan = plan()
        self.change = self.plan["resource_changes"][0]["change"]
        self.after = self.change["after"]

    def blocked(self):
        with self.assertRaisesRegex(retry.Halt, "PLAN_VALIDATION_FAILED"):
            retry.validate_plan(self.plan, TARGET)

    def test_valid_plan(self):
        retry.validate_plan(self.plan, TARGET)

    def test_update_blocked(self):
        self.plan["resource_changes"].append({"change": {"actions": ["update"]}})
        self.blocked()

    def test_delete_blocked(self):
        self.plan["resource_changes"].append({"change": {"actions": ["delete"]}})
        self.blocked()

    def test_unexpected_create_blocked(self):
        self.plan["resource_changes"].append(copy.deepcopy(self.plan["resource_changes"][0]))
        self.blocked()

    def test_cpu_ram_blocked(self):
        for field, bad in [("ocpus", 4), ("memory_in_gbs", 24)]:
            with self.subTest(field=field):
                self.after["shape_config"][0][field] = bad
                self.blocked()
                self.after["shape_config"][0].update(ocpus=2, memory_in_gbs=12)

    def test_boot_size_blocked(self):
        self.after["source_details"][0]["boot_volume_size_in_gbs"] = 200
        self.blocked()

    def test_paid_storage_blocked(self):
        self.after["source_details"][0]["boot_volume_vpus_per_gb"] = 20
        self.blocked()

    def test_paid_capacity_reservation_blocked(self):
        self.after["capacity_reservation_id"] = "new"
        self.blocked()

    def test_cost_setting_unknown_blocked(self):
        self.change["after_unknown"] = {"capacity_reservation_id": True}
        self.blocked()

    def test_drift_blocked(self):
        self.plan["resource_drift"] = [{"address": "network"}]
        self.blocked()

    def test_different_image_blocked(self):
        self.after["source_details"][0]["source_id"] = "different"
        self.blocked()

    def test_changed_ssh_key_blocked(self):
        self.after["metadata"]["ssh_authorized_keys"] = "different"
        self.blocked()

    def test_changed_subnet_blocked(self):
        self.after["create_vnic_details"][0]["subnet_id"] = "different"
        self.blocked()

    def test_archive_hash_ignores_zip_metadata_but_not_file_contents(self):
        def archive(content, year):
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as zipped:
                zipped.writestr(zipfile.ZipInfo("main.tf", (year, 1, 1, 0, 0, 0)), content)
            return retry.archived_digest(buffer.getvalue())

        self.assertEqual(archive("same", 2025), archive("same", 2026))
        self.assertNotEqual(archive("same", 2025), archive("changed", 2025))


class AuthenticationTests(unittest.TestCase):
    def test_authenticated_stack_read_and_inventory(self):
        api = object.__new__(retry.OCI)
        api.stack_id, api.tenancy = "stack", "tenancy"
        api.rm, api.identity, api.compute = Mock(), Mock(), Mock()
        api.rm.get_stack.return_value.data = NS(id="stack", display_name=retry.STACK,
                                               lifecycle_state="ACTIVE", compartment_id="compartment")
        api.identity.list_region_subscriptions.return_value = NS(data=[
            NS(is_home_region=True, region_name=retry.REGION, status="READY")], next_page=None)
        api.identity.list_availability_domains.return_value = NS(data=[NS(name=TARGET["ad"])],
                                                                 next_page=None)
        api.identity.list_compartments.return_value = NS(data=[
            NS(id="compartment", lifecycle_state="ACTIVE")], next_page=None)
        api.compute.list_instances.return_value = NS(data=[], next_page=None)
        self.assertEqual(api.inspect(TARGET)[0], [])
        api.rm.get_stack.assert_called_once_with("stack")
        self.assertEqual(api.compute.list_instances.call_count, 2)

    def test_valid_local_signer_constructs_clients(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
        values = dict(ENV, OCI_PRIVATE_KEY=pem, OCI_USER="ocid1.user.oc1..fixture",
                      OCI_TENANCY="ocid1.tenancy.oc1..fixture", OCI_FINGERPRINT="ab:" * 15 + "ab")
        with patch("oci.base_client.BaseClient.call_api") as network:
            api = retry.OCI(values)
            network.assert_not_called()
            self.assertEqual(api.stack_id, ENV["OCI_STACK_ID"])

    def test_sdk_apply_request_defines_exact_plan_and_retry_token(self):
        import oci

        adapter = object.__new__(retry.OCI)
        adapter.stack_id, adapter.oci = "stack", oci
        signer = Mock(spec=oci.auth.signers.SecurityTokenSigner)
        adapter.rm = oci.resource_manager.ResourceManagerClient(
            {"region": retry.REGION}, signer=signer,
            retry_strategy=oci.retry.NoneRetryStrategy())
        with patch.object(adapter.rm.base_client, "call_api", return_value=NS(data="job")) as call:
            self.assertEqual(adapter.submit("APPLY", "request-uuid", "plan-id"), "job")
        kwargs = call.call_args.kwargs
        self.assertEqual(kwargs["header_params"]["opc-retry-token"], "request-uuid")
        details = kwargs["body"].job_operation_details
        self.assertEqual(details.execution_plan_strategy, "FROM_PLAN_JOB_ID")
        self.assertEqual(details.execution_plan_job_id, "plan-id")

    def test_sdk_plan_request_defines_plan_operation(self):
        import oci

        adapter = object.__new__(retry.OCI)
        adapter.stack_id, adapter.oci, adapter.rm = "stack", oci, Mock()
        adapter.submit("PLAN", "request-uuid")
        request = adapter.rm.create_job.call_args.args[0]
        self.assertEqual(request.job_operation_details.operation, "PLAN")

    def test_missing_secret(self):
        with self.assertRaisesRegex(retry.Halt, "AUTH_ERROR"):
            retry.auth_config(Mock(), {})

    def test_invalid_key(self):
        import oci

        with self.assertRaisesRegex(retry.Halt, "AUTH_ERROR"):
            retry.auth_config(oci, ENV)

    def test_stack_mismatch(self):
        api = object.__new__(retry.OCI)
        api.stack_id, api.rm = "stack", Mock()
        api.rm.get_stack.return_value.data = NS(id="stack", display_name="wrong")
        with self.assertRaisesRegex(retry.Halt, "PLAN_VALIDATION_FAILED"):
            api.inspect(TARGET)

    def test_region_mismatch(self):
        with self.assertRaisesRegex(retry.Halt, "PLAN_VALIDATION_FAILED"):
            retry.auth_config(Mock(), dict(ENV, OCI_REGION="ap-tokyo-1"))


def job(operation="APPLY", state="SUCCEEDED", name="ours"):
    return NS(id="job-id", operation=operation, lifecycle_state=state, display_name=name,
              stack_id="stack")


class OrchestrationTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock(stack_id="stack")
        self.api.inspect.return_value = ([], False, [], [])
        self.api.jobs.return_value = []
        self.store = Mock(data={})
        self.runner = retry.Retry(self.store, self.api, TARGET, {}, time.monotonic() + 100)

    def pending(self, operation="APPLY", job_id="job-id"):
        self.store.data["pending"] = {"name": "ours", "operation": operation,
                                      "id": job_id, "time": retry.timestamp()}

    def test_running_instance_prevents_create(self):
        self.api.inspect.return_value = ([NS(lifecycle_state="RUNNING")], True, [], [])
        self.assertEqual(self.runner.run(), "SUCCESS")
        self.api.submit.assert_not_called()

    def test_external_apply_prevents_create(self):
        self.api.jobs.return_value = [job(state="IN_PROGRESS", name="other")]
        self.assertEqual(self.runner.run(), "JOB_IN_PROGRESS")
        self.assertTrue(self.store.data["pending"]["external"])
        self.api.submit.assert_not_called()

    def test_provisioning_instance_prevents_create(self):
        self.api.inspect.return_value = ([NS(lifecycle_state="PROVISIONING")], True, [], [])
        self.assertEqual(self.runner.run(), "INSTANCE_PROVISIONING")
        self.api.submit.assert_not_called()

    def test_missing_previously_observed_server_still_prevents_create(self):
        self.api.inspect.return_value = ([NS(lifecycle_state="PROVISIONING")], True, [], [])
        self.assertEqual(self.runner.run(), "INSTANCE_PROVISIONING")
        self.api.inspect.return_value = ([], False, [], [])
        self.assertEqual(self.runner.run(), "INSTANCE_PROVISIONING")
        self.api.submit.assert_not_called()

    def test_capacity_releases_owned_apply_record(self):
        self.pending()
        self.api.job.return_value = job(state="FAILED")
        self.api.failure.return_value = "CAPACITY_UNAVAILABLE"
        self.assertEqual(self.runner.run(), "CAPACITY_UNAVAILABLE")
        self.assertNotIn("pending", self.store.data)
        self.api.submit.assert_not_called()

    def test_generic_500_failure_stops(self):
        self.pending()
        self.api.job.return_value = job(state="FAILED")
        self.api.failure.return_value = retry.job_failure("Error: 500-InternalError")
        with self.assertRaisesRegex(retry.Halt, "UNKNOWN_ERROR"):
            self.runner.run()

    def test_job_log_requires_actual_capacity_error(self):
        self.assertEqual(retry.job_failure("Error: 500-InternalError, Out of host capacity."),
                         "CAPACITY_UNAVAILABLE")
        self.assertEqual(retry.job_failure("Out of host capacity can happen\nError: 500"),
                         "UNKNOWN_ERROR")
        self.assertEqual(retry.job_failure("Error: Out of host capacity\nError: other"),
                         "UNKNOWN_ERROR")

    def test_permission_error_stops(self):
        self.api.submit.side_effect = FakeServiceError(403, "Forbidden")
        with self.assertRaisesRegex(retry.Halt, "PERMISSION_ERROR"):
            self.runner.submit("APPLY", "plan")

    def test_quota_error_stops(self):
        self.api.submit.side_effect = FakeServiceError(400, "LimitExceeded")
        with self.assertRaisesRegex(retry.Halt, "QUOTA_ERROR"):
            self.runner.submit("APPLY", "plan")

    def test_apply_timeout_is_write_ahead_and_never_resubmitted(self):
        def timeout(operation, name, plan_id):
            self.store.save.assert_called()
            self.assertEqual(self.store.data["pending"]["name"], name)
            raise TimeoutError("sensitive-marker")

        self.api.submit.side_effect = timeout
        with self.assertRaises(retry.Ambiguous):
            self.runner.submit("APPLY", "plan")
        self.assertEqual(self.runner.run(), "JOB_IN_PROGRESS")
        self.api.submit.assert_called_once()

    def test_ambiguous_apply_reconciles_by_name(self):
        self.pending(job_id=None)
        self.api.jobs.return_value = [job(state="IN_PROGRESS")]
        self.runner.available = Mock(return_value=False)
        self.assertEqual(self.runner.run(), "JOB_IN_PROGRESS")
        self.assertEqual(self.store.data["pending"]["id"], "job-id")
        self.api.submit.assert_not_called()

    def test_plan_id_is_passed_only_after_validation(self):
        self.pending("PLAN")
        self.api.job.return_value = job("PLAN")
        self.api.submit.return_value = job(state="ACCEPTED")

        def apply(operation, name, plan_id):
            self.api.validate.assert_called_once_with("job-id", TARGET, retry.TIERS[0])
            self.assertEqual((operation, plan_id), ("APPLY", "job-id"))
            return job(state="ACCEPTED", name=name)

        self.api.submit.side_effect = apply
        self.runner.poll = lambda item: item
        self.assertEqual(self.runner.run(), "JOB_IN_PROGRESS")

    def test_reject_bad_plan_before_submit(self):
        self.pending("PLAN")
        self.api.job.return_value = job("PLAN")
        self.api.validate.side_effect = retry.Halt("PLAN_VALIDATION_FAILED")
        with self.assertRaisesRegex(retry.Halt, "PLAN_VALIDATION_FAILED"):
            self.runner.run()
        self.api.submit.assert_not_called()

    def test_success_with_missing_public_ip(self):
        api = object.__new__(retry.OCI)
        api.stack_id, api.rm, api.compute, api.storage, api.network = (
            "stack", Mock(), Mock(), Mock(), Mock())
        terraform_state = {"version": 4, "resources": [
            {"mode": "managed", "type": "oci_core_instance", "name": "arm",
             "instances": [{"attributes": {"id": "instance"}}]}]}
        api.rm.get_stack_tf_state.return_value.data = json.dumps(terraform_state)
        api.compute.list_boot_volume_attachments.return_value = NS(
            data=[NS(lifecycle_state="ATTACHED", boot_volume_id="boot")], next_page=None)
        api.storage.get_boot_volume.return_value.data = NS(size_in_gbs=100)
        api.compute.list_vnic_attachments.return_value = NS(
            data=[NS(lifecycle_state="ATTACHED", vnic_id="vnic")], next_page=None)
        api.network.get_vnic.return_value.data = NS(is_primary=True, subnet_id=TARGET["subnet"],
                                                   public_ip=None)
        instance = NS(id="instance", compartment_id=TARGET["compartment"],
                      availability_domain=TARGET["ad"], image_id=TARGET["image"],
                      shape=retry.SHAPE, shape_config=NS(ocpus=2, memory_in_gbs=12),
                      display_name="arm", time_created=retry.utcnow())
        server = api.inspect_instance(instance, TARGET)
        self.assertEqual(server["state"], "RUNNING")
        self.assertIsNone(server["ip"])

    def test_public_ip_address_is_never_recorded(self):
        api = object.__new__(retry.OCI)
        api.stack_id, api.rm, api.compute, api.storage, api.network = (
            "stack", Mock(), Mock(), Mock(), Mock())
        terraform_state = {"version": 4, "resources": [
            {"mode": "managed", "type": "oci_core_instance", "name": "arm",
             "instances": [{"attributes": {"id": "instance"}}]}]}
        api.rm.get_stack_tf_state.return_value.data = json.dumps(terraform_state)
        api.compute.list_boot_volume_attachments.return_value = NS(
            data=[NS(lifecycle_state="ATTACHED", boot_volume_id="boot")], next_page=None)
        api.storage.get_boot_volume.return_value.data = NS(size_in_gbs=100)
        api.compute.list_vnic_attachments.return_value = NS(
            data=[NS(lifecycle_state="ATTACHED", vnic_id="vnic")], next_page=None)
        api.network.get_vnic.return_value.data = NS(is_primary=True, subnet_id=TARGET["subnet"],
                                                   public_ip="203.0.113.7")
        instance = NS(id="instance", compartment_id=TARGET["compartment"],
                      availability_domain=TARGET["ad"], image_id=TARGET["image"],
                      shape=retry.SHAPE, shape_config=NS(ocpus=2, memory_in_gbs=12),
                      display_name="arm", time_created=retry.utcnow())
        server = api.inspect_instance(instance, TARGET)
        self.assertNotIn("203.0.113.7", json.dumps(server))
        self.assertEqual(server["ip"], "할당됨")


class TierTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock(stack_id="stack")
        self.api.inspect.return_value = ([], False, [], [])
        self.api.jobs.return_value = []
        self.store = Mock(data={})
        self.runner = retry.Retry(self.store, self.api, TARGET, {}, time.monotonic() + 100)

    def test_priority_order(self):
        self.assertEqual(retry.TIERS, ((2, 12), (2, 8), (1, 6), (1, 4)))

    def test_first_attempt_uses_top_tier_and_sets_stack_variables(self):
        self.api.submit.side_effect = lambda op, name, plan_id=None: job(op, "ACCEPTED", name)
        self.runner.poll = lambda item: item
        self.runner.run()
        self.api.set_tier.assert_called_once_with((2, 12))
        self.assertEqual(self.store.data["pending"]["tier"], [2, 12])

    def test_capacity_failure_moves_to_next_tier_and_wraps(self):
        for expected in (1, 2, 3, 0):
            self.store.data["pending"] = {"name": "ours", "operation": "APPLY", "id": "job-id",
                                          "time": retry.timestamp()}
            self.api.job.return_value = job(state="FAILED")
            self.api.failure.return_value = "CAPACITY_UNAVAILABLE"
            self.assertEqual(self.runner.run(), "CAPACITY_UNAVAILABLE")
            self.assertEqual(self.store.data["tier_index"], expected)

    def test_next_run_plans_the_next_tier(self):
        self.store.data["tier_index"] = 2
        self.api.submit.side_effect = lambda op, name, plan_id=None: job(op, "ACCEPTED", name)
        self.runner.poll = lambda item: item
        self.runner.run()
        self.api.set_tier.assert_called_once_with((1, 6))
        self.api.check_cost.assert_called_with(TARGET, {}, self.api.inspect.return_value,
                                               unittest.mock.ANY, (1, 6))

    def test_validation_uses_the_planned_tier(self):
        self.store.data["pending"] = {"name": "ours", "operation": "PLAN", "id": "job-id",
                                      "time": retry.timestamp(), "tier": [1, 4]}
        self.api.job.return_value = job("PLAN")
        self.api.submit.side_effect = lambda op, name, plan_id=None: job(op, "ACCEPTED", name)
        self.runner.poll = lambda item: item
        self.runner.run()
        self.api.validate.assert_called_once_with("job-id", TARGET, (1, 4))
        self.assertEqual(self.store.data["pending"]["tier"], [1, 4])

    def test_unknown_tier_in_state_halts(self):
        self.store.data["pending"] = {"name": "ours", "operation": "PLAN", "id": "job-id",
                                      "time": retry.timestamp(), "tier": [4, 24]}
        self.api.job.return_value = job("PLAN")
        self.runner.poll = lambda item: item
        with self.assertRaises(retry.Halt):
            self.runner.run()
        self.api.submit.assert_not_called()

    def test_other_a1_instance_blocks_every_tier(self):
        from cost_guard import oci_headroom
        approval = {"month": "2026-12", "oci_free_reviewed": True, "oci_ocpu_hours": 0,
                    "oci_gb_hours": 0}
        now = retry.datetime(2026, 12, 1, tzinfo=retry.timezone.utc)
        for tier in retry.TIERS:
            self.assertTrue(oci_headroom(approval, False, 100, now, *tier))
            self.assertFalse(oci_headroom(approval, True, 100, now, *tier))

    def test_over_free_limit_never_allowed(self):
        from cost_guard import oci_headroom
        approval = {"month": "2026-12", "oci_free_reviewed": True, "oci_ocpu_hours": 0,
                    "oci_gb_hours": 0}
        now = retry.datetime(2026, 12, 1, tzinfo=retry.timezone.utc)
        for tier in ((3, 12), (2, 13), (4, 24), (0, 0)):
            self.assertFalse(oci_headroom(approval, False, 0, now, *tier))

    def test_plan_for_each_tier_valid_and_mismatch_blocked(self):
        for tier in retry.TIERS:
            p = plan()
            p["resource_changes"][0]["change"]["after"]["shape_config"] = [
                {"ocpus": tier[0], "memory_in_gbs": tier[1]}]
            retry.validate_plan(p, TARGET, tier)
            with self.assertRaises(retry.Halt):
                retry.validate_plan(p, TARGET, (2, 12) if tier != (2, 12) else (1, 4))

    def test_plan_with_oversize_blocked_even_if_requested(self):
        p = plan()
        p["resource_changes"][0]["change"]["after"]["shape_config"] = [
            {"ocpus": 4, "memory_in_gbs": 24}]
        with self.assertRaises(retry.Halt):
            retry.validate_plan(p, TARGET, (4, 24))

    def test_fixed_fault_domain_blocked(self):
        p = plan()
        p["resource_changes"][0]["change"]["after"]["fault_domain"] = "FAULT-DOMAIN-1"
        with self.assertRaises(retry.Halt):
            retry.validate_plan(p, TARGET)

    def test_set_tier_requires_declared_variables_and_only_changes_them(self):
        import oci
        api = object.__new__(retry.OCI)
        api.stack_id, api.oci, api.rm = "stack", oci, Mock()
        api.rm.get_stack.return_value.data = NS(variables={"other": "x"})
        with self.assertRaises(retry.Halt):
            api.set_tier((2, 8))
        api.rm.update_stack.assert_not_called()
        api.rm.get_stack.side_effect = [
            NS(data=NS(variables={"other": "x", retry.VAR_OCPUS: "2", retry.VAR_MEMORY: "12"})),
            NS(data=NS(variables={"other": "x", retry.VAR_OCPUS: "2", retry.VAR_MEMORY: "8"}))]
        api.set_tier((2, 8))
        details = api.rm.update_stack.call_args.args[1]
        self.assertEqual(details.variables, {"other": "x", retry.VAR_OCPUS: "2",
                                             retry.VAR_MEMORY: "8"})
        api.rm.update_stack.reset_mock()
        api.rm.get_stack.side_effect = None
        api.rm.get_stack.return_value.data = NS(variables={
            retry.VAR_OCPUS: "2", retry.VAR_MEMORY: "8"})
        api.set_tier((2, 8))
        api.rm.update_stack.assert_not_called()

    def test_any_tier_instance_accepted_as_success(self):
        api = object.__new__(retry.OCI)
        api.stack_id, api.rm, api.compute, api.storage, api.network = (
            "stack", Mock(), Mock(), Mock(), Mock())
        state = {"version": 4, "resources": [
            {"mode": "managed", "type": "oci_core_instance", "name": "arm",
             "instances": [{"attributes": {"id": "instance"}}]}]}
        api.rm.get_stack_tf_state.return_value.data = json.dumps(state)
        api.compute.list_boot_volume_attachments.return_value = NS(
            data=[NS(lifecycle_state="ATTACHED", boot_volume_id="boot")], next_page=None)
        api.storage.get_boot_volume.return_value.data = NS(size_in_gbs=100)
        api.compute.list_vnic_attachments.return_value = NS(
            data=[NS(lifecycle_state="ATTACHED", vnic_id="vnic")], next_page=None)
        api.network.get_vnic.return_value.data = NS(is_primary=True, subnet_id=TARGET["subnet"],
                                                   public_ip=None)
        def inst(o, m):
            return NS(id="instance", compartment_id=TARGET["compartment"],
                      availability_domain=TARGET["ad"], image_id=TARGET["image"],
                      shape=retry.SHAPE, shape_config=NS(ocpus=o, memory_in_gbs=m),
                      display_name="arm", time_created=retry.utcnow(),
                      fault_domain="FAULT-DOMAIN-2")
        server = api.inspect_instance(inst(1, 6), TARGET)
        self.assertEqual((server["ocpus"], server["ram_gb"], server["fault_domain"]),
                         (1, 6, "FAULT-DOMAIN-2"))
        with self.assertRaisesRegex(retry.Halt, "ALREADY_EXISTS"):
            api.inspect_instance(inst(3, 12), TARGET)


class CapacityTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock(stack_id="stack")
        self.store = Mock(data={})

    def runner(self, approval):
        return retry.Retry(self.store, self.api, TARGET, approval, time.monotonic() + 100)

    def test_off_by_default_never_calls_report(self):
        self.assertEqual(self.runner({}).current_tier(), (2, 12))
        self.api.capacity.assert_not_called()

    def test_picks_highest_priority_available(self):
        self.api.capacity.return_value = {(1, 6): 2, (1, 4): 3}
        self.assertEqual(self.runner({"capacity_report": True}).current_tier(), (1, 6))
        self.assertEqual(self.store.data["capacity_report"], "OK")

    def test_unsupported_falls_back_to_rotation(self):
        self.api.capacity.return_value = None
        self.store.data["tier_index"] = 2
        self.assertEqual(self.runner({"capacity_report": True}).current_tier(), (1, 6))
        self.assertEqual(self.store.data["capacity_report"], "UNAVAILABLE")

    def test_nothing_available_keeps_rotation(self):
        self.api.capacity.return_value = {}
        self.store.data["tier_index"] = 1
        self.assertEqual(self.runner({"capacity_report": True}).current_tier(), (2, 8))

    def test_report_failure_is_swallowed(self):
        import oci
        api = object.__new__(retry.OCI)
        api.oci, api.tenancy, api.compute = oci, "tenancy", Mock()
        api.compute.create_compute_capacity_report.side_effect = FakeServiceError(404, "x")
        self.assertIsNone(api.capacity(TARGET))

    def test_report_parsing_and_request_shape(self):
        import oci
        api = object.__new__(retry.OCI)
        api.oci, api.tenancy, api.compute = oci, "tenancy", Mock()
        cfg = lambda o, m: NS(ocpus=o, memory_in_gbs=m)
        api.compute.create_compute_capacity_report.return_value.data = NS(shape_availabilities=[
            NS(instance_shape_config=cfg(2, 12), availability_status="OUT_OF_HOST_CAPACITY", available_count=0),
            NS(instance_shape_config=cfg(1, 4), availability_status="AVAILABLE", available_count=1),
            NS(instance_shape_config=cfg(4, 24), availability_status="AVAILABLE", available_count=9)])
        self.assertEqual(api.capacity(TARGET), {(1, 4): 1})
        details = api.compute.create_compute_capacity_report.call_args.args[0]
        self.assertEqual(details.compartment_id, "tenancy")
        self.assertEqual(len(details.shape_availabilities), 4)

    def test_apply_blocked_if_stack_variables_changed_after_plan(self):
        self.api.inspect.return_value = ([], False, [], [])
        self.api.jobs.return_value = []
        self.store.data["pending"] = {"name": "ours", "operation": "PLAN", "id": "job-id",
                                      "time": retry.timestamp(), "tier": [2, 12]}
        self.api.job.return_value = job("PLAN")
        self.api.require_stack_tier.side_effect = retry.Halt("PLAN_VALIDATION_FAILED")
        r = self.runner({})
        r.poll = lambda item: item
        with self.assertRaises(retry.Halt):
            r.run()
        self.api.submit.assert_not_called()

    def test_set_tier_read_back_detects_mismatch(self):
        import oci
        api = object.__new__(retry.OCI)
        api.stack_id, api.oci, api.rm = "stack", oci, Mock()
        api.rm.get_stack.return_value.data = NS(variables={retry.VAR_OCPUS: "2",
                                                           retry.VAR_MEMORY: "12"})
        with self.assertRaises(retry.Halt):  # update 후에도 값이 안 바뀌면 중단
            api.set_tier((2, 8))


class EtagTests(unittest.TestCase):
    def test_update_sends_if_match_and_conflict_stops(self):
        import oci
        api = object.__new__(retry.OCI)
        api.stack_id, api.oci, api.rm = "stack", oci, Mock()
        current = NS(variables={retry.VAR_OCPUS: "2", retry.VAR_MEMORY: "12"})
        after = NS(variables={retry.VAR_OCPUS: "2", retry.VAR_MEMORY: "8"})
        api.rm.get_stack.side_effect = [NS(data=current, headers={"etag": "abc"}), NS(data=after)]
        api.set_tier((2, 8))
        self.assertEqual(api.rm.update_stack.call_args.kwargs, {"if_match": "abc"})
        api.rm.get_stack.side_effect = [NS(data=current, headers={"etag": "abc"})]
        api.rm.update_stack.side_effect = FakeServiceError(412, "NoEtagMatch")
        with self.assertRaises(FakeServiceError):
            api.set_tier((2, 8))


class FakeServiceError(Exception):
    def __init__(self, status, code):
        self.status = status
        self.code = code


class EntryPointTests(unittest.TestCase):
    def setUp(self):
        self.store = Mock(data={})
        self.env = dict(ENV, OCI_TARGET=json.dumps(TARGET), MONTHLY_APPROVAL=json.dumps({
            "month": retry.utcnow().strftime("%Y-%m"), "github_minutes": 1800,
            "github_stop_usage": True}))
        self.output = io.StringIO()

    def run_main(self, outcome):
        with patch.object(retry, "GitHubState", return_value=self.store), \
                patch.object(retry, "OCI") as oci, patch.object(retry, "Retry") as job_runner, \
                contextlib.redirect_stdout(self.output):
            if isinstance(outcome, Exception):
                job_runner.return_value.run.side_effect = outcome
            else:
                job_runner.return_value.run.return_value = outcome
            code = retry.main(self.env)
        return code, oci.call_count

    def test_success_is_persistent(self):
        self.assertEqual(self.run_main("SUCCESS"), (0, 1))
        self.assertEqual(self.store.data["halt"], "SUCCESS")
        self.assertEqual(self.run_main("SUCCESS"), (0, 0))

    def test_fatal_error_is_persistent(self):
        self.assertEqual(self.run_main(retry.Halt("PLAN_VALIDATION_FAILED")), (1, 1))
        self.assertEqual(self.store.data["halt"], "PLAN_VALIDATION_FAILED")
        self.assertEqual(self.run_main("SUCCESS"), (0, 0))

    def test_unverified_account_billing_blocks_before_oci(self):
        self.env.pop("MONTHLY_APPROVAL")
        self.assertEqual(self.run_main("SUCCESS"), (0, 0))
        self.assertIn("COST_LIMIT_REACHED", self.output.getvalue())

    def test_transient_read_with_pending_job_preserves_the_receipt(self):
        self.store.data["pending"] = {"id": "job"}
        self.assertEqual(self.run_main(TimeoutError("hidden")), (0, 1))
        self.assertEqual(self.store.data["pending"], {"id": "job"})
        self.assertNotIn("halt", self.store.data)

    def test_no_secret_or_raw_error_in_summary_or_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / "summary"
            self.env["GITHUB_STEP_SUMMARY"] = str(summary)
            self.assertEqual(self.run_main(RuntimeError("sensitive-marker")), (1, 1))
            self.assertNotIn("sensitive-marker", self.output.getvalue() + summary.read_text())

    def test_optional_telegram_absent(self):
        with patch.object(retry, "open_request") as send:
            self.assertEqual(self.run_main("SUCCESS"), (0, 1))
            send.assert_not_called()

    def test_alert_failure_preserves_success(self):
        self.env.update(TELEGRAM_BOT_TOKEN="123:fixture", TELEGRAM_CHAT_ID="fixture")
        with patch.object(retry, "open_request", side_effect=TimeoutError("sensitive-marker")):
            self.assertEqual(self.run_main("SUCCESS"), (0, 1))
            self.assertEqual(self.run_main("SUCCESS"), (0, 0))
        self.assertNotIn("sensitive-marker", self.output.getvalue())


class WorkflowTests(unittest.TestCase):
    def test_cron_concurrency_permissions_and_default_gate(self):
        import yaml

        path = Path(__file__).resolve().parents[1] / ".github/workflows/oci-auto-retry.yml"
        workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(workflow["on"]["schedule"], [{"cron": "17 * * * *"}])
        self.assertIn("workflow_dispatch", workflow["on"])
        self.assertEqual(workflow["concurrency"], {
            "group": "oci-auto-retry-production", "cancel-in-progress": "false"})
        job_config = workflow["jobs"]["retry"]
        self.assertIn("vars.OCI_RETRY_ENABLED == 'true'", job_config["if"])
        self.assertIn("refs/heads/main", job_config["if"])
        self.assertEqual(job_config["permissions"], {"contents": "write"})
        self.assertEqual(job_config["timeout-minutes"], "2")
        self.assertEqual(workflow["permissions"], {})
