import contextlib
import copy
import hashlib
import io
import json
import re
import sys
import tempfile
import time
import unittest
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
        # Without time for the same-run re-plan, the record is released and nothing submitted.
        self.runner.deadline = self.runner.work_deadline = time.monotonic() + 10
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
            self.api.validate.assert_called_once_with("job-id", TARGET)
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

    def capacity_then(self):
        self.pending()
        self.api.job.return_value = job(state="FAILED")
        self.api.failure.return_value = "CAPACITY_UNAVAILABLE"
        self.api.submit.side_effect = lambda operation, name, plan_id: job(
            operation, "ACCEPTED", name)
        self.runner.poll = lambda item: item

    def test_capacity_failure_submits_one_new_plan_in_same_run(self):
        self.capacity_then()
        self.assertEqual(self.runner.run(), "CAPACITY_REPLANNED")
        self.assertEqual([c.args[0] for c in self.api.submit.call_args_list], ["PLAN"])
        self.assertIsNone(self.api.submit.call_args.args[2])
        # Every pre-submit check ran again for the new Plan.
        self.assertEqual(self.api.inspect.call_count, 2)
        self.assertEqual(self.api.jobs.call_count, 2)
        self.api.check_cost.assert_called_once()
        self.api.reviewed_archive.assert_called_once_with(TARGET)
        self.api.validate.assert_not_called()
        self.assertEqual(self.store.data["pending"]["operation"], "PLAN")

    def test_replan_is_bounded_to_one_extra_pass(self):
        self.capacity_then()
        self.runner.poll = lambda item: job(item.operation,
                                            "SUCCEEDED" if item.operation == "PLAN" else "FAILED",
                                            item.display_name)
        self.assertEqual(self.runner.run(), "CAPACITY_UNAVAILABLE")
        # PLAN then its validated APPLY; the second capacity failure does not loop again.
        self.assertEqual([c.args[0] for c in self.api.submit.call_args_list], ["PLAN", "APPLY"])
        self.api.validate.assert_called_once()
        self.assertNotIn("pending", self.store.data)

    def test_replan_stops_when_instance_appeared(self):
        self.capacity_then()
        self.api.inspect.side_effect = [([], False, [], []),
                                        ([NS(lifecycle_state="RUNNING")], True, [], [])]
        self.api.inspect_instance.return_value = {"name": "arm"}
        self.assertEqual(self.runner.run(), "SUCCESS")
        self.api.submit.assert_not_called()

    def test_replan_waits_for_active_job(self):
        self.capacity_then()
        self.api.jobs.side_effect = [[], [job("PLAN", "IN_PROGRESS", "other")]]
        self.assertEqual(self.runner.run(), "CAPACITY_UNAVAILABLE")
        self.api.submit.assert_not_called()

    def test_replan_halts_on_non_capacity_error(self):
        self.capacity_then()
        self.api.check_cost.side_effect = retry.Halt("COST_LIMIT_REACHED")
        with self.assertRaisesRegex(retry.Halt, "COST_LIMIT_REACHED"):
            self.runner.run()
        self.api.submit.assert_not_called()

    def test_replan_without_time_leaves_next_run_to_plan(self):
        self.capacity_then()
        self.runner.deadline = self.runner.work_deadline = time.monotonic() + 20
        self.assertEqual(self.runner.run(), "CAPACITY_UNAVAILABLE")
        self.api.submit.assert_not_called()

    def test_ambiguous_new_plan_is_never_resubmitted(self):
        self.capacity_then()
        self.api.submit.side_effect = TimeoutError("sensitive-marker")
        with self.assertRaises(retry.Ambiguous):
            self.runner.run()
        written = self.store.data["pending"]
        self.assertEqual(written["operation"], "PLAN")
        self.api.jobs.side_effect = None
        self.api.jobs.return_value = []
        # Next workflow run: the job is not listed yet, so it only waits.
        self.assertEqual(self.runner.run(), "JOB_IN_PROGRESS")
        self.api.submit.assert_called_once()
        self.assertEqual(self.store.data["pending"], written)

    def test_waiting_is_short_but_validated_work_may_extend(self):
        self.pending("PLAN")
        self.api.job.return_value = job("PLAN")
        self.api.submit.side_effect = lambda operation, name, plan_id: job(
            operation, "ACCEPTED", name)
        now = time.monotonic()
        runner = retry.Retry(self.store, self.api, TARGET, {}, now + 5, now + 100)
        with patch.object(retry.time, "sleep") as sleep:
            self.assertEqual(runner.run(), "JOB_IN_PROGRESS")
        self.assertEqual(self.api.submit.call_args.args[0], "APPLY")
        sleep.assert_not_called()

    def test_binding_is_saved_once(self):
        self.api.jobs.return_value = [job("PLAN", "IN_PROGRESS", "other")]
        self.runner.run()
        self.runner.run()
        self.assertEqual(self.store.save.call_count, 1)

    def test_unseen_plan_request_is_released_after_30_minutes(self):
        self.pending("PLAN", job_id=None)
        self.store.data["pending"]["time"] = (retry.utcnow() - retry.timedelta(minutes=31)).isoformat()
        self.assertEqual(self.runner.run(), "JOB_IN_PROGRESS")
        self.assertNotIn("pending", self.store.data)
        self.api.submit.assert_not_called()

    def test_unseen_apply_request_is_never_released_and_escalates(self):
        self.pending("APPLY", job_id=None)
        self.store.data["pending"]["time"] = (retry.utcnow() - retry.timedelta(hours=2)).isoformat()
        self.assertEqual(self.runner.run(), "JOB_IN_PROGRESS")
        self.assertIn("pending", self.store.data)
        self.store.data["pending"]["time"] = (retry.utcnow() - retry.timedelta(hours=25)).isoformat()
        with self.assertRaisesRegex(retry.Halt, "UNKNOWN_ERROR"):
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


class ScheduleAndReminderTests(unittest.TestCase):
    run_main = EntryPointTests.run_main

    def setUp(self):
        EntryPointTests.setUp(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.outputs = Path(self.tmp.name) / "outputs"
        self.env["GITHUB_OUTPUT"] = str(self.outputs)

    def stop_requested(self):
        requested = self.outputs.exists() and "stop=true" in self.outputs.read_text()
        self.outputs.unlink(missing_ok=True)
        return requested

    def at(self, moment):
        self.env["MONTHLY_APPROVAL"] = json.dumps({
            "month": moment.strftime("%Y-%m"), "github_minutes": 1800, "github_stop_usage": True})
        return patch.object(retry, "utcnow", return_value=moment)

    def test_success_and_recorded_stops_disable_schedule(self):
        self.run_main("SUCCESS")
        self.assertTrue(self.stop_requested())
        self.run_main("SUCCESS")  # STOPPED: re-request in case the previous disable failed.
        self.assertTrue(self.stop_requested())

    def test_fatal_error_disables_schedule(self):
        self.run_main(retry.Halt("PLAN_VALIDATION_FAILED"))
        self.assertTrue(self.stop_requested())

    def test_retryable_results_keep_schedule(self):
        for outcome in ("JOB_IN_PROGRESS", "CAPACITY_UNAVAILABLE", "INSTANCE_PROVISIONING"):
            self.run_main(outcome)
            self.assertFalse(self.stop_requested(), outcome)
        self.store.data["pending"] = {"id": "job"}
        self.run_main(TimeoutError())
        self.assertFalse(self.stop_requested())

    def test_unread_state_never_disables_schedule(self):
        with patch.object(retry, "GitHubState", side_effect=TimeoutError()), \
                contextlib.redirect_stdout(self.output):
            retry.main(self.env)
        self.assertFalse(self.stop_requested())

    def test_lost_final_save_does_not_disable_schedule(self):
        self.store.save.side_effect = [None, TimeoutError()]
        self.run_main("SUCCESS")
        self.assertFalse(self.stop_requested())

    def test_cost_gate_disables_schedule_and_alerts(self):
        self.env.pop("MONTHLY_APPROVAL")
        self.env.update(TELEGRAM_BOT_TOKEN="123:fixture", TELEGRAM_CHAT_ID="fixture")
        with patch.object(retry, "open_request") as send:
            self.assertEqual(self.run_main("SUCCESS"), (0, 0))
        self.assertTrue(self.stop_requested())
        self.assertIn("COST_LIMIT_REACHED", json.loads(send.call_args[0][0].data)["text"])

    def test_measured_run_releases_reservation(self):
        self.env["JOB_STARTED_AT"] = str(int(time.time()) - 20)
        self.run_main("JOB_IN_PROGRESS")
        self.assertEqual(self.store.data["usage"]["minutes"], 1)

    def test_month_end_reminder_once_per_day(self):
        self.env.update(TELEGRAM_BOT_TOKEN="123:fixture", TELEGRAM_CHAT_ID="fixture")
        moment = retry.datetime(2026, 11, 29, 3, tzinfo=retry.timezone.utc)
        with self.at(moment), patch.object(retry, "open_request") as send:
            self.run_main("JOB_IN_PROGRESS")
            self.run_main("JOB_IN_PROGRESS")
        self.assertEqual(send.call_count, 1)
        text = json.loads(send.call_args[0][0].data)["text"]
        self.assertIn("2026-12 OCI_MONTHLY_APPROVAL", text)
        self.assertIn("2026-12-01 00:00:00 UTC / 2026-12-01 09:00:00 KST", text)
        self.assertEqual(self.store.data["approval_reminder"], "2026-11-29")
        with self.at(moment + retry.timedelta(days=1)), patch.object(retry, "open_request") as send:
            self.run_main("JOB_IN_PROGRESS")
        self.assertEqual(send.call_count, 1)

    def test_no_reminder_when_next_month_is_approved_or_mid_month(self):
        self.env.update(TELEGRAM_BOT_TOKEN="123:fixture", TELEGRAM_CHAT_ID="fixture")
        moment = retry.datetime(2026, 11, 29, tzinfo=retry.timezone.utc)
        with self.at(moment), patch.object(retry, "open_request") as send:
            current = json.loads(self.env["MONTHLY_APPROVAL"])
            self.env["MONTHLY_APPROVAL"] = json.dumps([current, dict(current, month="2026-12")])
            self.run_main("JOB_IN_PROGRESS")
        with self.at(moment.replace(day=27)), patch.object(retry, "open_request") as send2:
            self.run_main("JOB_IN_PROGRESS")
        send.assert_not_called()
        send2.assert_not_called()

    def test_reminder_is_shown_in_summary_without_telegram(self):
        summary = Path(self.tmp.name) / "summary"
        self.env["GITHUB_STEP_SUMMARY"] = str(summary)
        with self.at(retry.datetime(2026, 11, 30, tzinfo=retry.timezone.utc)):
            self.run_main("JOB_IN_PROGRESS")
        self.assertIn("다음 달 승인 · 2026-12 미등록", summary.read_text())

    def test_next_slot(self):
        moment = retry.datetime(2026, 11, 26, 10, 37, tzinfo=retry.timezone.utc)
        self.assertEqual(retry.next_slot(moment, True).minute, 57)
        self.assertEqual(retry.next_slot(moment, False).hour, 11)
        late = moment.replace(minute=58)
        self.assertEqual((retry.next_slot(late, True).hour, retry.next_slot(late, True).minute),
                         (11, 17))


class LedgerAndStopTests(unittest.TestCase):
    run_main = EntryPointTests.run_main

    def setUp(self):
        EntryPointTests.setUp(self)
        self.store.runs_since.return_value = []
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.outputs = Path(self.tmp.name) / "outputs"
        self.env.update(GITHUB_OUTPUT=str(self.outputs), GITHUB_RUN_ID="100",
                        GITHUB_RUN_ATTEMPT="1", GITHUB_EVENT_NAME="schedule",
                        TELEGRAM_BOT_TOKEN="123:fixture", TELEGRAM_CHAT_ID="fixture")
        self.clock = retry.datetime(2026, 11, 26, 4, 17, tzinfo=retry.timezone.utc)
        self.sent = []

    def stop_output(self):
        text = self.outputs.read_text() if self.outputs.exists() else ""
        self.outputs.unlink(missing_ok=True)
        return text

    def approve(self, *months, minutes=1800):
        self.env["MONTHLY_APPROVAL"] = json.dumps([
            {"month": month, "github_minutes": minutes, "github_stop_usage": True}
            for month in months])

    def go(self, outcome="JOB_IN_PROGRESS", phase="all", after=0, run_id=None, elapsed=10):
        moment = self.clock + retry.timedelta(minutes=after)
        if run_id:
            self.env["GITHUB_RUN_ID"] = run_id
        self.env["JOB_STARTED_AT"] = str(int(time.time()) - elapsed)

        def send(request, timeout):
            self.sent.append(json.loads(request.data)["text"])
            return contextlib.nullcontext()

        with patch.object(retry, "utcnow", return_value=moment), \
                patch.object(retry, "GitHubState", return_value=self.store), \
                patch.object(retry, "OCI") as oci, patch.object(retry, "Retry") as runner, \
                patch.object(retry, "open_request", side_effect=send), \
                contextlib.redirect_stdout(self.output):
            runner.return_value.run.return_value = outcome
            if isinstance(outcome, Exception):
                runner.return_value.run.side_effect = outcome
            code = retry.main(self.env, phase)
        return code, oci.call_count

    def usage(self):
        return self.store.data["usage"]["minutes"]

    def test_default_is_hourly_and_fast_mode_is_opt_in(self):
        moment = retry.datetime(2026, 11, 26, 4, 18, tzinfo=retry.timezone.utc)
        for value, minute in ((None, 17), ("false", 17), ("TRUE", 17), ("1", 17), ("true", 37)):
            env = {} if value is None else {"OCI_RETRY_FAST": value}
            self.assertEqual(retry.next_slot(moment, retry.fast_mode(env)).minute, minute, value)

    def test_stop_job_minute_is_in_the_ledger(self):
        self.approve("2026-11")
        self.go("SUCCESS")
        self.assertIn("stop=true", self.stop_output())
        self.assertEqual(self.usage(), 2)  # one measured minute plus the stop-schedule job

    def test_success_prevents_any_later_oci_work(self):
        self.approve("2026-11")
        self.go("SUCCESS")
        self.stop_output()
        for manual in ("schedule", "workflow_dispatch"):
            self.env["GITHUB_EVENT_NAME"] = manual
            self.assertEqual(self.go("SUCCESS", after=60), (0, 0))
            self.assertIn("stop=true", self.stop_output())
        self.assertEqual(self.store.data["halt"], "SUCCESS")

    def test_stopped_and_blocked_runs_are_charged(self):
        self.approve("2026-11")
        self.store.data.update(halt="PLAN_VALIDATION_FAILED")
        self.assertEqual(self.go(), (0, 0))
        self.assertEqual(self.usage(), 2)
        self.store.data.pop("halt")
        self.env.pop("MONTHLY_APPROVAL")
        self.assertEqual(self.go(after=60), (0, 0))
        self.assertEqual(self.usage(), 4)

    def test_cost_limit_blocks_oci_and_counts_the_run(self):
        self.approve("2026-11")
        self.store.data["usage"] = {"month": "2026-11", "minutes": 1798}
        self.assertEqual(self.go(), (0, 0))
        self.assertIn("stop=true", self.stop_output())
        self.assertEqual(self.usage(), 1800)
        self.assertIn("이번 달 분 예산 소진", self.sent[-1])
        self.assertIn("2026-12 승인 미등록", self.sent[-1])

    def test_cost_stop_message_is_sent_once(self):
        self.env.pop("MONTHLY_APPROVAL")
        self.go()
        self.go(after=5)
        self.assertEqual(sum("COST_LIMIT_REACHED" in text for text in self.sent), 1)

    def test_disable_failure_keeps_apply_blocked_and_alerts_once(self):
        self.approve("2026-11")
        self.go("SUCCESS")
        self.stop_output()
        for minutes in (60, 120):
            self.assertEqual(self.go("SUCCESS", after=minutes), (0, 0))
            self.assertIn("stop=true", self.stop_output())
        alerts = [text for text in self.sent if "적용되지 않았습니다" in text]
        self.assertEqual(len(alerts), 1)

    def test_queued_run_right_after_disable_is_not_an_alert(self):
        self.approve("2026-11")
        self.go("SUCCESS")
        self.go("SUCCESS", after=5)
        self.assertFalse(any("적용되지 않았습니다" in text for text in self.sent))

    def test_state_write_failure_never_reaches_oci(self):
        self.approve("2026-11")
        self.store.save.side_effect = TimeoutError()
        code, oci = self.go()
        self.assertEqual((code, oci), (1, 0))
        self.assertNotIn("stop=true", self.stop_output())
        self.assertNotIn("halt", self.store.data)
        self.assertEqual(self.store.save.call_count, 1)  # no second write after the failure
        self.assertEqual(self.sent, [])

    def test_cancelled_or_timed_out_run_keeps_its_full_reservation(self):
        self.approve("2026-11")
        self.assertEqual(self.go(phase="gate"), (0, 0))
        self.assertIn("proceed=true", self.stop_output())
        self.assertEqual(self.usage(), 3)  # the run step never finished
        self.go(after=60, run_id="101")
        self.assertEqual(self.usage(), 3 + 1)
        self.assertNotIn("open", self.store.data["usage"])

    def test_gate_and_run_phases_settle_once(self):
        self.approve("2026-11")
        self.go(phase="gate")
        self.assertEqual(self.go(phase="run"), (0, 1))
        self.assertEqual(self.usage(), 1)

    def test_run_phase_without_reservation_never_reaches_oci(self):
        self.approve("2026-11")
        self.store.data["usage"] = {"month": "2026-11", "minutes": 0}
        self.assertEqual(self.go(phase="run"), (1, 0))
        self.assertNotIn("halt", self.store.data)

    def test_unrecorded_failed_runs_are_charged_once(self):
        self.approve("2026-11")
        self.store.runs_since.return_value = [
            {"id": 90, "run_attempt": 1, "status": "completed", "conclusion": "failure"},
            {"id": 91, "run_attempt": 1, "status": "completed", "conclusion": "skipped"},
            {"id": 92, "run_attempt": 1, "status": "completed", "conclusion": "cancelled"},
            {"id": 100, "run_attempt": 1, "status": "in_progress", "conclusion": None}]
        self.go()
        self.assertEqual(self.usage(), 3 + 3 + 1)
        self.go(after=60, run_id="101")
        self.assertEqual(self.usage(), 3 + 3 + 1 + 1)
        since = self.store.runs_since.call_args.args[0]
        self.assertEqual(since, "2026-11-26T02:17:00Z")

    def test_month_change_resets_budget_but_not_halt(self):
        self.approve("2026-11", "2026-12")
        self.store.data["usage"] = {"month": "2026-11", "minutes": 1800}
        self.clock = retry.datetime(2026, 12, 1, 0, 17, tzinfo=retry.timezone.utc)
        self.assertEqual(self.go(), (0, 1))
        self.assertEqual(self.store.data["usage"]["month"], "2026-12")
        self.assertEqual(self.usage(), 1)
        self.store.data["halt"] = "PLAN_VALIDATION_FAILED"
        self.assertEqual(self.go(after=60), (0, 0))

    def test_month_end_without_next_approval_blocks_and_explains(self):
        self.approve("2026-11")
        self.clock = retry.datetime(2026, 12, 1, 0, 17, tzinfo=retry.timezone.utc)
        self.assertEqual(self.go(), (0, 0))
        self.assertIn("stop=true", self.stop_output())
        self.assertIn("2026-12 OCI_MONTHLY_APPROVAL을 등록한 뒤", self.sent[-1])

    def test_month_change_between_gate_and_run_blocks_oci(self):
        self.approve("2026-11")
        self.clock = retry.datetime(2026, 11, 30, 23, 59, 50, tzinfo=retry.timezone.utc)
        self.go(phase="gate")
        self.clock = retry.datetime(2026, 12, 1, 0, 0, 5, tzinfo=retry.timezone.utc)
        self.assertEqual(self.go(phase="run"), (0, 0))
        self.assertEqual(self.store.data["last"], "COST_LIMIT_REACHED")
        # The run ended in December: its minutes are carried into December's ledger too.
        self.assertEqual(self.store.data["usage"]["carry"], {"month": "2026-12", "minutes": 2})

    def test_reenable_after_new_month_clears_the_stop_request(self):
        self.approve("2026-11")
        self.store.data["usage"] = {"month": "2026-11", "minutes": 1800}
        self.go()
        self.assertIn("stop_requested", self.store.data)
        self.approve("2026-11", "2026-12")
        self.clock = retry.datetime(2026, 12, 1, 0, 17, tzinfo=retry.timezone.utc)
        self.assertEqual(self.go(), (0, 1))
        self.assertNotIn("stop_requested", self.store.data)

    def test_check_mode_needs_no_approval_and_never_halts_or_stops(self):
        self.env.pop("MONTHLY_APPROVAL")
        self.env["OCI_RETRY_MODE"] = "check"
        self.store.data["halt"] = "SUCCESS"
        with patch.object(retry, "Check") as check:
            check.return_value.run.return_value = "CHECK_FAILED"
            check.return_value.items = [("x", "AUTH_ERROR", False)]
            code, _ = self.go()
        self.assertEqual(code, 1)
        self.assertEqual(self.store.data["halt"], "SUCCESS")
        self.assertNotIn("stop=true", self.stop_output())
        self.assertEqual(self.store.data["last_check"]["result"], "CHECK_FAILED")
        self.assertEqual(self.usage(), 1)


class FakeGitHub:
    """Contents and workflow-run API shapes, enough to drive the real GitHubState."""

    def __init__(self, runs=()):
        self.content, self.sha, self.runs, self.calls = {"version": 1}, "sha-0", list(runs), []

    def __call__(self, request, timeout):
        import base64

        method, url = request.get_method(), request.full_url
        self.calls.append((method, url))
        if "/contents/state.json" in url and method == "GET":
            self.assertion(url.endswith("?ref=" + retry.STATE_BRANCH))
            body = {"sha": self.sha, "content": base64.b64encode(
                json.dumps(self.content).encode()).decode()}
        elif "/contents/state.json" in url and method == "PUT":
            data = json.loads(request.data)
            self.assertion(data["sha"] == self.sha and data["branch"] == retry.STATE_BRANCH)
            self.content = json.loads(base64.b64decode(data["content"]))
            self.sha = f"sha-{len(self.calls)}"
            body = {"content": {"sha": self.sha}}
        elif "/actions/workflows/oci-auto-retry.yml/runs?" in url:
            body = {"workflow_runs": self.runs}
        else:
            raise AssertionError(url)
        return io.BytesIO(json.dumps(body).encode())

    @staticmethod
    def assertion(condition):
        if not condition:
            raise AssertionError("unexpected GitHub request")


class GitHubRoundTripTests(unittest.TestCase):
    def test_gate_and_run_through_github_api_shapes(self):
        github = FakeGitHub(runs=[{"id": 7, "run_attempt": 1, "status": "completed",
                                   "conclusion": "failure", "created_at": "x", "extra": "dropped"}])
        with tempfile.TemporaryDirectory() as tmp:
            outputs = Path(tmp) / "outputs"
            env = dict(ENV, GITHUB_REPOSITORY="lsyzxc123-tech/oci-auto-retry", GH_TOKEN="token",
                       GITHUB_RUN_ID="8", GITHUB_RUN_ATTEMPT="1", GITHUB_OUTPUT=str(outputs),
                       OCI_TARGET=json.dumps(TARGET), JOB_STARTED_AT=str(int(time.time()) - 5),
                       MONTHLY_APPROVAL=json.dumps({"month": retry.utcnow().strftime("%Y-%m"),
                                                    "github_minutes": 1800,
                                                    "github_stop_usage": True}))
            with patch.object(retry, "open_request", side_effect=github), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(retry.main(env, "gate"), 0)
                self.assertEqual(github.content["usage"]["open"], "8.1")
                self.assertEqual(github.content["usage"]["minutes"], 3 + 3)
                with patch.object(retry, "OCI"), patch.object(retry, "Retry") as runner:
                    runner.return_value.run.return_value = "JOB_IN_PROGRESS"
                    self.assertEqual(retry.main(env, "run"), 0)
            self.assertEqual(outputs.read_text(), "proceed=true\n")
        usage = github.content["usage"]
        self.assertNotIn("open", usage)
        self.assertEqual((usage["minutes"], usage["runs"]), (3 + 1, ["7.1", "8.1"]))
        runs_url = [url for _, url in github.calls if "/runs?" in url][0]
        self.assertIn("created=%3E%3D", runs_url)
        self.assertIn("per_page=100", runs_url)
        self.assertEqual([method for method, _ in github.calls],
                         ["GET", "GET", "PUT", "GET", "PUT"])


def read_only_api():
    api = object.__new__(retry.OCI)
    api.read_only, api.stack_id, api.tenancy = True, "stack", "tenancy"
    api.oci = Mock()
    api.rm, api.identity, api.compute, api.storage, api.network = (
        Mock(), Mock(), Mock(), Mock(), Mock())
    empty = NS(data=[], next_page=None)
    api.rm.get_stack.return_value.data = NS(id="stack", display_name=retry.STACK,
                                           lifecycle_state="ACTIVE", compartment_id="compartment")
    api.identity.list_region_subscriptions.return_value = NS(data=[
        NS(is_home_region=True, region_name=retry.REGION, status="READY")], next_page=None)
    api.identity.list_availability_domains.return_value = NS(data=[NS(name=TARGET["ad"])],
                                                             next_page=None)
    api.identity.list_compartments.return_value = NS(data=[
        NS(id="compartment", lifecycle_state="ACTIVE")], next_page=None)
    api.compute.list_instances.return_value = empty
    api.storage.list_volumes.return_value = empty
    api.storage.list_boot_volumes.return_value = empty
    api.rm.list_jobs.return_value = empty
    api.network.get_subnet.return_value.data = NS(lifecycle_state="AVAILABLE",
                                                 prohibit_public_ip_on_vnic=False)
    api.compute.get_image.return_value.data = NS(
        lifecycle_state="AVAILABLE", compartment_id=None,
        display_name="Canonical-Ubuntu-24.04-Minimal-aarch64-2026.10.01-0")
    return api


class ReadOnlyCheckTests(unittest.TestCase):
    def run_check(self, api, approval=None):
        env = dict(ENV, OCI_TARGET=json.dumps(TARGET))
        api.reviewed_archive = Mock()
        with patch.object(retry, "OCI", return_value=api) as factory:
            check = retry.Check(env, approval or {}, retry.utcnow())
            result = check.run()
        factory.assert_called_once_with(env, read_only=True)
        return result, check.items

    def test_check_passes_without_creating_any_job(self):
        api = read_only_api()
        result, items = self.run_check(api)
        self.assertEqual(result, "CHECK_PASSED", items)
        api.rm.create_job.assert_not_called()
        self.assertIn(("진행 중 Stack Job", "0건", None), items)

    def test_check_reports_failures_without_raising(self):
        api = read_only_api()
        api.rm.get_stack.side_effect = FakeServiceError(401, "NotAuthenticated")
        result, items = self.run_check(api)
        self.assertEqual(result, "CHECK_FAILED")
        self.assertIn(("Stack·홈 리전·AD·구획·인스턴스 조회", "AUTH_ERROR", False), items)
        api.rm.create_job.assert_not_called()

    def test_read_only_client_refuses_to_submit(self):
        api = read_only_api()
        with self.assertRaisesRegex(retry.Halt, "UNKNOWN_ERROR"):
            api.submit("APPLY", "name", "plan")
        api.rm.create_job.assert_not_called()


def evaluate(expression, context):
    """Evaluate the subset of GitHub expression syntax this workflow uses."""
    body = expression.strip()
    assert body.startswith("${{") and body.endswith("}}"), body
    parts = re.split(r"('[^']*')", body[3:-2])
    for index in range(0, len(parts), 2):
        part = re.sub(r"always\(\)", "True", parts[index])
        part = re.sub(r"\b[a-z_]+(?:\.[A-Za-z_][\w]*)+",
                      lambda match: repr(context.get(match.group(0), "")), part)
        parts[index] = part.replace("&&", " and ").replace("||", " or ")
    return eval("".join(parts), {"__builtins__": {}})


class ScheduleExpressionTests(unittest.TestCase):
    def setUp(self):
        import yaml

        path = Path(__file__).resolve().parents[1] / ".github/workflows/oci-auto-retry.yml"
        self.workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)

    def runs(self, **context):
        base = {"github.ref": "refs/heads/main", "vars.OCI_RETRY_ENABLED": "true",
                "github.event_name": "schedule", "github.event.schedule": "17 * * * *"}
        base.update({key.replace("__", "."): value for key, value in context.items()})
        return bool(evaluate(self.workflow["jobs"]["retry"]["if"], base))

    def test_hourly_slot_runs_by_default(self):
        self.assertTrue(self.runs())

    def test_extra_slots_get_no_runner_unless_fast_is_true(self):
        extra = {"github__event__schedule": "37,57 * * * *"}
        self.assertFalse(self.runs(**extra))
        self.assertFalse(self.runs(**extra, vars__OCI_RETRY_FAST="false"))
        self.assertFalse(self.runs(**extra, vars__OCI_RETRY_FAST="TRUE"))
        self.assertTrue(self.runs(**extra, vars__OCI_RETRY_FAST="true"))

    def test_disabled_automation_runs_only_manual_check(self):
        self.assertFalse(self.runs(vars__OCI_RETRY_ENABLED=""))
        self.assertFalse(self.runs(vars__OCI_RETRY_ENABLED="false"))
        manual = {"github__event_name": "workflow_dispatch", "vars__OCI_RETRY_ENABLED": ""}
        self.assertTrue(self.runs(**manual, inputs__mode="check"))
        self.assertFalse(self.runs(**manual, inputs__mode="apply"))

    def test_only_main(self):
        self.assertFalse(self.runs(github__ref="refs/heads/other"))

    def test_mode_defaults(self):
        mode = self.workflow["jobs"]["retry"]["env"]["OCI_RETRY_MODE"]
        self.assertEqual(evaluate(mode, {"github.event_name": "schedule"}), "apply")
        self.assertEqual(evaluate(mode, {"github.event_name": "workflow_dispatch",
                                         "inputs.mode": "check"}), "check")
        dispatch = self.workflow["on"]["workflow_dispatch"]["inputs"]["mode"]
        self.assertEqual(dispatch["default"], "check")

    def test_stop_job_needs_an_explicit_stop(self):
        condition = self.workflow["jobs"]["stop-schedule"]["if"]
        self.assertFalse(evaluate(condition, {"needs.retry.outputs.stop": ""}))
        self.assertTrue(evaluate(condition, {"needs.retry.outputs.stop": "true"}))

    def test_sdk_steps_run_only_after_the_gate(self):
        steps = self.workflow["jobs"]["retry"]["steps"]
        names = [step.get("id") or step.get("name") or step.get("uses") for step in steps]
        self.assertLess(names.index("gate"), names.index("python"))
        for step in steps[names.index("gate") + 1:]:
            self.assertIn("steps.gate.outputs.proceed == 'true'", step["if"])
        cache = [step for step in steps if step.get("uses", "").startswith("actions/cache@")]
        self.assertEqual(len(cache), 1)
        self.assertIn("hashFiles('requirements.txt')", cache[0]["with"]["key"])


class WorkflowTests(unittest.TestCase):
    def test_cron_concurrency_permissions_and_default_gate(self):
        import yaml

        path = Path(__file__).resolve().parents[1] / ".github/workflows/oci-auto-retry.yml"
        workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(workflow["on"]["schedule"],
                         [{"cron": "17 * * * *"}, {"cron": "37,57 * * * *"}])
        self.assertIn("workflow_dispatch", workflow["on"])
        self.assertEqual(workflow["concurrency"], {
            "group": "oci-auto-retry-production", "cancel-in-progress": "false"})
        job_config = workflow["jobs"]["retry"]
        self.assertIn("vars.OCI_RETRY_ENABLED == 'true'", job_config["if"])
        self.assertIn("refs/heads/main", job_config["if"])
        self.assertEqual(job_config["permissions"], {"contents": "write", "actions": "read"})
        self.assertEqual(job_config["timeout-minutes"], "2")
        self.assertEqual(workflow["permissions"], {})
        self.assertIn("github.event.schedule == '17 * * * *'", job_config["if"])
        self.assertIn("vars.OCI_RETRY_FAST == 'true'", job_config["if"])
        self.assertEqual(job_config["outputs"], {
            "stop": "${{ steps.gate.outputs.stop || steps.retry.outputs.stop }}"})
        stop = workflow["jobs"]["stop-schedule"]
        self.assertEqual(stop["needs"], "retry")
        self.assertIn("needs.retry.outputs.stop == 'true'", stop["if"])
        self.assertEqual(stop["permissions"], {"actions": "write"})
        self.assertEqual(stop["timeout-minutes"], "1")
        self.assertIn("/actions/workflows/oci-auto-retry.yml/disable", stop["steps"][0]["run"])
        self.assertIn("JOB_STARTED_AT", job_config["steps"][0]["run"])
