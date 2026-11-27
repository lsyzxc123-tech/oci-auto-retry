"""AMD Micro deployment: dry-run checks, request rendering, stop conditions and Step B pieces.

No test reaches OCI: the Deploy object is built around Mock clients, and SDK guard tests patch
BaseClient.call_api.
"""

import base64
import contextlib
import copy
import io
import json
import re
import subprocess
import sys
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import oci_deploy as deploy  # noqa: E402
import oci_probe as probe  # noqa: E402
import oci_retry as retry  # noqa: E402
import test_oci_retry as base  # noqa: E402

NOW = datetime(2026, 11, 26, 8, tzinfo=timezone.utc)
TENANCY = "ocid1.tenancy.oc1..aaaaaaaatenancy0001"
STACK = "ocid1.ormstack.oc1.ap-osaka-1.amaaaaaastack0001"
VCN = "ocid1.vcn.oc1.ap-osaka-1.amaaaaaavcn00001"
IGW = "ocid1.internetgateway.oc1.ap-osaka-1.aaaaaaaigw0001"
SUBNET = base.TARGET["subnet"]
IMAGE = "ocid1.image.oc1.ap-osaka-1.aaaaaaaamicroimage01"
AD = base.TARGET["ad"]
KEY = "ssh-ed25519 " + "A" * 68 + " one-time"


def page(*items):
    return NS(data=list(items), next_page=None)


def collection(*items):
    """OSP Gateway and Tenant Manager list APIs return SubscriptionCollection, not a list."""
    return NS(data=NS(items=list(items)), next_page=None)


def org_subscription(payment_model, promotion, tier=None):
    """(summary for the list call, detail for get_subscription)."""
    summary = NS(id="ocid1.organizationssubscription.oc1..aaaasub0001", payment_model=payment_model,
                 lifecycle_state="ACTIVE")
    detail = NS(id=summary.id, payment_model=payment_model, subscription_tier=tier,
                lifecycle_state="ACTIVE", promotion=promotion)
    return summary, detail


def set_orgs(d, payment_model, promotion, tier=None):
    summary, detail = org_subscription(payment_model, promotion, tier)
    d.orgs.list_subscriptions.return_value = collection(summary)
    d.orgs.get_subscription.return_value = NS(data=detail)


def stack_zip(text='resource "oci_core_instance" "arm" {}'):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("main.tf", text)
    return buffer.getvalue()


def tf_state(extra=()):
    resources = [{"mode": "managed", "type": kind, "name": "generated",
                  "instances": [{"attributes": {"id": ident}}]}
                 for kind, ident in (("oci_core_vcn", VCN), ("oci_core_subnet", SUBNET),
                                     ("oci_core_internet_gateway", IGW),
                                     ("oci_core_default_route_table", "ocid1.routetable.oc1..rt"))]
    return json.dumps({"version": 4, "resources": resources + list(extra)}).encode()


def fake(**changes):
    d = object.__new__(deploy.Deploy)
    d.oci = Mock()
    d.env = {"OCI_STACK_ID": STACK, "TELEGRAM_BOT_TOKEN": "set", "TELEGRAM_CHAT_ID": "set"}
    d.now, d.config, d.tenancy, d.options = NOW, {"tenancy": TENANCY}, TENANCY, {}
    d.stack_id, d.lines, d.stops, d.facts = STACK, [], [], {}
    for name in ("identity", "compute", "storage", "network", "limits", "rm", "usage",
                 "orgs", "osp", "invoices"):
        setattr(d, name, Mock())
    d.invoices.list_invoices.return_value = collection()
    d.osp.list_subscriptions.return_value = collection(NS(
        plan_type="PAYG", upgrade_state="UPGRADED", account_type="PERSONAL"))
    set_orgs(d, "PAYG", [NS(status="EXPIRED", time_expired=NOW - timedelta(days=10))])
    d.usage.request_summarized_usages.return_value.data = NS(items=[])
    d.identity.list_availability_domains.return_value = page(NS(name=AD))
    d.identity.list_compartments.return_value = page()
    d.limits.get_resource_availability.return_value.data = NS(used=0, available=2)
    d.compute.list_instances.return_value = page()
    d.storage.list_boot_volumes.return_value = page()
    d.storage.list_volumes.return_value = page()
    d.compute.list_images.return_value.data = [NS(
        display_name="Canonical-Ubuntu-24.04-Minimal-2026.11.05-0", id=IMAGE,
        lifecycle_state="AVAILABLE", compartment_id=None)]
    d.rm.get_stack.return_value.data = NS(display_name=retry.STACK, lifecycle_state="ACTIVE")
    d.rm.get_stack_tf_state.return_value = NS(data=tf_state())
    d.network.get_subnet.return_value.data = NS(
        id=SUBNET, vcn_id=VCN, lifecycle_state="AVAILABLE", prohibit_public_ip_on_vnic=False,
        route_table_id="rt", display_name="ai-media-subnet", cidr_block="10.0.0.0/24")
    d.network.get_route_table.return_value.data = NS(route_rules=[NS(
        destination="0.0.0.0/0", network_entity_id=IGW)])
    d.rm.list_jobs.return_value = page(
        NS(id="plan-job", operation="PLAN", lifecycle_state="SUCCEEDED", time_created=NOW),
        NS(id="apply-job", operation="APPLY", lifecycle_state="FAILED", time_created=NOW))
    d.rm.get_stack_tf_config.return_value = NS(data=stack_zip())
    d.rm.get_job_tf_config.return_value = NS(data=stack_zip())
    d.rm.get_job_tf_plan.return_value = NS(data=json.dumps(base.plan()).encode())
    d.rm.get_job_logs_content.return_value = NS(data=b"Error: 500-InternalError, Out of host capacity.")
    d.identity.list_policies.return_value = page()
    d.identity.list_domains.return_value = page(NS(display_name="Default", url="https://idcs-x"))
    d.oci.identity_domains.IdentityDomainsClient.return_value.list_dynamic_resource_groups \
        .return_value.data = NS(resources=[])
    for path, value in changes.items():
        obj = d
        *parts, last = path.split("__")
        for part in parts:
            obj = getattr(obj, part)
        setattr(obj, last, value)
    return d


def fake_run():
    d = fake()
    d.dry_run()
    return d


def text(d):
    return "\n".join(d.lines)


class DryRunTests(unittest.TestCase):
    def run_ok(self, d=None):
        d = d or fake()
        code, digest = d.dry_run()
        self.assertEqual((code, d.stops), (0, []), text(d))
        return d, digest

    def test_clean_tenancy_produces_the_exact_plan(self):
        d, digest = self.run_ok()
        r = d.requests()
        launch = r["launch_instance"]
        self.assertEqual(launch["shape"], "VM.Standard.E2.1.Micro")
        self.assertEqual(launch["source_details"], {
            "source_type": "image", "image_id": IMAGE, "boot_volume_size_in_gbs": 50,
            "boot_volume_vpus_per_gb": 10})
        self.assertEqual(launch["create_vnic_details"]["subnet_id"], SUBNET)
        self.assertTrue(launch["create_vnic_details"]["assign_public_ip"])
        self.assertEqual(launch["instance_options"], {"are_legacy_imds_endpoints_disabled": True})
        self.assertEqual(launch["availability_domain"], AD)
        self.assertEqual(launch["compartment_id"], TENANCY)
        self.assertEqual(launch["freeform_tags"], deploy.TAGS)
        self.assertEqual(base64.b64decode(launch["metadata"]["user_data"]),
                         (ROOT / "deploy/cloud-init.yaml").read_bytes())
        self.assertEqual(r["micro_config"]["target"]["subnet"], SUBNET)
        self.assertEqual(digest, deploy.plan_hash(r))
        self.assertIn(f"plan_sha256 · {digest}", text(d))
        self.assertIn("최근 실패한 Apply", text(d))
        self.assertIn("CAPACITY_UNAVAILABLE", text(d))

    def test_report_masks_every_ocid_and_hides_user_data(self):
        d, _ = self.run_ok()
        report = text(d)
        self.assertNotRegex(report, r"ocid1\.[a-z]+\.oc1\.[a-z0-9-]*\.[a-z0-9]{7,}")
        self.assertIn("<base64 ", report)
        self.assertNotIn(deploy.user_data()[:40], report)

    def test_policy_has_no_delete_or_broad_rights(self):
        statements = deploy.policy_statements(STACK)
        joined = " ".join(statements).lower()
        for forbidden in ("all-resources", "delete", "manage instance-family", "manage volume",
                          "manage virtual-network", "manage orm-stacks", "use instances"):
            self.assertNotIn(forbidden, joined)
        manage = [s for s in statements if " manage " in s]
        self.assertEqual(len(manage), 3)
        self.assertTrue(all(" where " in s for s in manage))
        jobs = [s for s in manage if " orm-jobs " in s]
        self.assertEqual(len(jobs), 2)          # one flat statement per operation, same stack
        self.assertTrue(all(f"target.stack.id = '{STACK}'" in s for s in jobs))
        self.assertEqual([s.rsplit("target.job.operation = ", 1)[1] for s in jobs],
                         ["'PLAN'}", "'APPLY'}"])
        for statement in statements:            # no condition block inside another one
            self.assertLessEqual(statement.count("{"), 1, statement)
        self.assertNotIn("destroy", joined)
        for verb in ("use vnics", "use subnets"):
            line = next(s for s in statements if verb in s)
            self.assertIn("request.permission", line)

    def test_plan_hash_is_stable_and_binds_the_inputs(self):
        _, first = self.run_ok()
        _, second = self.run_ok()
        self.assertEqual(first, second)
        changed = fake()
        changed.compute.list_images.return_value.data[0].id = IMAGE + "x"
        _, third = self.run_ok(changed)
        self.assertNotEqual(first, third)

    def test_free_tier_with_trial_credits_proceeds_on_always_free_only(self):
        d = fake()
        d.osp.list_subscriptions.return_value = collection(NS(
            plan_type="FREE_TIER", upgrade_state="PROMO", account_type="PERSONAL"))
        set_orgs(d, "FREE_TRIAL", [NS(status="ACTIVE", time_expired=NOW + timedelta(days=20))],
                 tier="FREE_TIER")
        d, _ = self.run_ok(d)
        self.assertTrue(d.facts["trial_active"])
        self.assertIn("크레딧에 의존하지 않습니다", text(d))

    def test_a1_hours_become_the_approval_values(self):
        d = fake()
        d.usage.request_summarized_usages.side_effect = lambda details: NS(data=NS(items=[
            NS(computed_amount=0, sku_name="Compute - Ampere A1 - OCPU", unit="OCPU Hours",
               computed_quantity=12.2),
            NS(computed_amount=0, sku_name="Compute - Ampere A1 - Memory", unit="GB Hours",
               computed_quantity=70.1)]))
        d, _ = self.run_ok(d)
        self.assertEqual(d.facts["a1_hours"], {"cpu": 13, "gb": 71})

    def test_resume_reuses_our_micro_without_double_counting_storage(self):
        micro = NS(id="ocid1.instance.oc1.ap-osaka-1.amaaaamicro0001", display_name=deploy.MICRO_NAME,
                   shape=deploy.MICRO_SHAPE, lifecycle_state="RUNNING", freeform_tags=dict(deploy.TAGS))
        d = fake()
        d.compute.list_instances.return_value = page(micro)
        d.storage.list_boot_volumes.return_value = page(NS(size_in_gbs=50, lifecycle_state="AVAILABLE"))
        d.limits.get_resource_availability.return_value.data = NS(used=1, available=1)
        d.oci.identity_domains.IdentityDomainsClient.return_value.list_dynamic_resource_groups \
            .return_value.data = NS(resources=[NS(matching_rule=f"ALL {{instance.id = '{micro.id}'}}")])
        d, _ = self.run_ok(d)
        self.assertIn("= 150 / 200 GB", text(d))
        self.assertEqual(d.facts["existing_micro"], [micro])


class StopTests(unittest.TestCase):
    """Every unclear or paid outcome stops before any plan hash is issued."""

    def assert_stops(self, d, words):
        code, digest = d.dry_run()
        self.assertEqual((code, digest), (1, None), text(d))
        self.assertTrue(any(words in reason for reason in d.stops), (words, d.stops))

    def test_cost_not_zero(self):
        d = fake()
        d.usage.request_summarized_usages.return_value.data = NS(items=[
            NS(computed_amount=1.5, sku_name="Block Volume", unit="GB", computed_quantity=1)])
        self.assert_stops(d, "비용이 0이 아닙니다")

    def test_issued_invoices_are_read_directly(self):
        d = fake()
        d.invoices.list_invoices.return_value = collection(
            NS(invoice_amount=3.5, invoice_amount_due=0), NS(invoice_amount=1.0, invoice_amount_due=1.0))
        self.assert_stops(d, "미납 청구서")
        self.assertIn("발행된 청구서 · 2건 · 청구 합계 4.50 · 미납 1.00", text(d))
        d = fake()
        d.invoices.list_invoices.side_effect = TimeoutError()
        self.assertEqual(d.dry_run()[0], 0)  # reported as not confirmed, never as zero
        self.assertIn("발행된 청구서 · 조회 실패 TimeoutError · 청구서로는 확인하지 못함", text(d))
        self.assertIn("발행된 청구서 · 0건 · 청구 합계 0.00 · 미납 0.00", text(fake_run()))

    def test_billing_unreadable(self):
        d = fake()
        d.usage.request_summarized_usages.side_effect = base.FakeServiceError(404, "NotAuthorizedOrNotFound")
        self.assert_stops(d, "PERMISSION_ERROR")

    def test_account_type_unknown_or_conflicting(self):
        d = fake()
        d.osp.list_subscriptions.side_effect = TimeoutError()
        d.orgs.list_subscriptions.side_effect = TimeoutError()
        self.assert_stops(d, "OSP 구독 · 조회 실패")
        self.assertEqual(len(d.stops), 2, d.stops)  # no knock-on stops from later sections
        d = fake()
        d.osp.list_subscriptions.return_value = collection(NS(plan_type="FREE_TIER",
                                                              upgrade_state=None,
                                                              account_type="PERSONAL"))
        self.assert_stops(d, "서로 다릅니다")
        d = fake()
        d.osp.list_subscriptions.return_value = collection()
        set_orgs(d, "SOMETHING_NEW", [])
        self.assert_stops(d, "판정할 수 없습니다")
        d = fake()
        d.orgs.get_subscription.side_effect = base.FakeServiceError(404, "NotAuthorizedOrNotFound")
        self.assert_stops(d, "조직 구독 상세")

    def test_plain_list_shape_would_have_been_caught(self):
        """Regression: these APIs return a collection; iterating it directly raised TypeError."""
        d = fake()
        self.assertEqual(d.dry_run()[0], 0, text(d))
        d = fake()
        d.osp.list_subscriptions.return_value = NS(data=NS(), next_page=None)  # no items
        self.assert_stops(d, "OSP 구독 · 조회 실패")

    def test_github_retry_enabled(self):
        d = fake()
        d.env["OCI_RETRY_ENABLED"] = "true"
        self.assert_stops(d, "GitHub 자동 재시도")

    def test_micro_limits_and_duplicates(self):
        d = fake()
        d.limits.get_resource_availability.return_value.data = NS(used=2, available=0)
        self.assert_stops(d, "한도 여유")
        twins = [NS(id=f"i{n}", display_name=deploy.MICRO_NAME, shape=deploy.MICRO_SHAPE,
                    lifecycle_state="RUNNING", freeform_tags=dict(deploy.TAGS)) for n in (1, 2)]
        d = fake()
        d.compute.list_instances.return_value = page(*twins)
        self.assert_stops(d, "2개 이상")
        d = fake()
        d.compute.list_instances.return_value = page(NS(
            id="x", display_name=deploy.MICRO_NAME, shape="VM.Standard.E4.Flex",
            lifecycle_state="RUNNING", freeform_tags={}))
        self.assert_stops(d, "같은 이름의 다른 인스턴스")

    def test_existing_a1_or_storage_over_free_limit(self):
        d = fake()
        d.compute.list_instances.return_value = page(NS(
            id="a1", display_name="other", shape=retry.SHAPE, lifecycle_state="RUNNING",
            freeform_tags={}))
        self.assert_stops(d, "A1 인스턴스가 이미")
        d = fake()
        d.storage.list_volumes.return_value = page(NS(size_in_gbs=51, lifecycle_state="AVAILABLE"))
        self.assert_stops(d, "200 GB를 넘습니다")

    def test_extra_compartment(self):
        d = fake()
        d.identity.list_compartments.return_value = page(NS(lifecycle_state="ACTIVE"))
        self.assert_stops(d, "루트 외 구획")

    def test_image_missing_or_custom(self):
        d = fake()
        d.compute.list_images.return_value.data = [NS(
            display_name="Canonical-Ubuntu-24.04-Minimal-2026.11.05-0", id=IMAGE,
            lifecycle_state="AVAILABLE", compartment_id="ocid1.compartment.oc1..custom")]
        self.assert_stops(d, "플랫폼 이미지가 없습니다")

    def test_state_network_must_be_exact(self):
        extra = {"mode": "managed", "type": "oci_core_subnet", "name": "second",
                 "instances": [{"attributes": {"id": "ocid1.subnet.oc1.ap-osaka-1.other"}}]}
        d = fake()
        d.rm.get_stack_tf_state.return_value = NS(data=tf_state([extra]))
        self.assert_stops(d, "oci_core_subnet가 상태에 정확히 1개가 아닙니다")
        instance = {"mode": "managed", "type": "oci_core_instance", "name": "arm",
                    "instances": [{"attributes": {"id": "i"}}]}
        d = fake()
        d.rm.get_stack_tf_state.return_value = NS(data=tf_state([instance]))
        self.assert_stops(d, "인스턴스가 이미 있습니다")

    def test_subnet_must_be_public_with_the_state_gateway(self):
        d = fake()
        d.network.get_subnet.return_value.data.prohibit_public_ip_on_vnic = True
        self.assert_stops(d, "공개 Subnet이 아닙니다")
        d = fake()
        d.network.get_route_table.return_value.data = NS(route_rules=[NS(
            destination="0.0.0.0/0", network_entity_id="ocid1.internetgateway.oc1..other")])
        self.assert_stops(d, "Internet Gateway")
        d = fake()
        d.network.get_subnet.return_value.data.vcn_id = "ocid1.vcn.oc1..other"
        self.assert_stops(d, "VCN에 속하지 않습니다")

    def test_arm_target_must_stay_2_12_100(self):
        for field, value in (("ocpus", 4), ("memory_in_gbs", 24)):
            plan = base.plan()
            plan["resource_changes"][0]["change"]["after"]["shape_config"][0][field] = value
            d = fake()
            d.rm.get_job_tf_plan.return_value = NS(data=json.dumps(plan).encode())
            self.assert_stops(d, "2 OCPU / 12 GB / 100 GB")
        plan = base.plan()
        plan["resource_changes"][0]["change"]["after"]["source_details"][0][
            "boot_volume_size_in_gbs"] = "200"
        d = fake()
        d.rm.get_job_tf_plan.return_value = NS(data=json.dumps(plan).encode())
        self.assert_stops(d, "2 OCPU / 12 GB / 100 GB")

    def test_plan_must_match_current_config_and_state_subnet(self):
        d = fake()
        d.rm.get_job_tf_config.return_value = NS(data=stack_zip("changed"))
        self.assert_stops(d, "구성이 바뀌었습니다")
        d = fake()
        d.rm.get_stack_tf_state.return_value = NS(data=tf_state())
        d.network.get_subnet.return_value.data.id = "ocid1.subnet.oc1.ap-osaka-1.elsewhere"
        self.assert_stops(d, "Plan의 Subnet")

    def test_active_job_or_no_successful_plan(self):
        d = fake()
        d.rm.list_jobs.return_value = page(NS(id="j", operation="PLAN", lifecycle_state="IN_PROGRESS",
                                              time_created=NOW))
        self.assert_stops(d, "진행 중인 Stack Job")

    def test_conflicting_iam_names(self):
        d = fake()
        d.identity.list_policies.return_value = page(NS(name=deploy.POLICY_NAME, statements=["x"]))
        self.assert_stops(d, "Policy 내용")
        d = fake()
        d.oci.identity_domains.IdentityDomainsClient.return_value.list_dynamic_resource_groups \
            .return_value.data = NS(resources=[NS(matching_rule="ALL {instance.compartment.id = 'x'}")])
        self.assert_stops(d, "Dynamic Group 규칙")

    def test_user_data_over_limit(self):
        with patch.object(deploy, "USER_DATA_LIMIT", 100):
            self.assert_stops(fake(), "user-data 한도")


class StepBTests(unittest.TestCase):
    def ready(self, **changes):
        import oci

        d = fake(**changes)
        code, _ = d.dry_run()
        self.assertEqual(code, 0, text(d))
        d.oci = oci  # real request models, Mock clients
        return d, deploy.StepB(d, d.requests(), KEY, sleep=lambda seconds: None)

    def test_new_instance_is_launched_once_with_a_retry_token(self):
        d, b = self.ready()
        d.compute.launch_instance.return_value.data = NS(id="new")
        self.assertEqual(b.ensure_instance("token-1"), ("new", True))
        details = d.compute.launch_instance.call_args.args[0]
        self.assertEqual(d.compute.launch_instance.call_args.kwargs, {"opc_retry_token": "token-1"})
        self.assertEqual(details.metadata["ssh_authorized_keys"], KEY)

    def test_existing_instance_is_reused_not_relaunched(self):
        micro = NS(id="ocid1.instance.oc1.ap-osaka-1.amaaaamicro0001", display_name=deploy.MICRO_NAME,
                   shape=deploy.MICRO_SHAPE, lifecycle_state="RUNNING", freeform_tags=dict(deploy.TAGS))
        d, b = self.ready()
        d.facts["existing_micro"] = [micro]
        # The apply plan (made without a Micro) refuses instead of reusing or launching.
        with self.assertRaisesRegex(deploy.Stop, "resume"):
            b.ensure_instance("token")
        # The resume plan reuses exactly the instance it names, and only that one.
        d.facts.update(target=d.facts["target"])
        resume = d.requests()
        self.assertEqual((resume["mode"], resume["instance"]["id"]), ("resume", micro.id))
        step = deploy.StepB(d, resume, KEY)
        self.assertEqual(step.ensure_instance("token"), (micro.id, False))
        d.facts["existing_micro"] = [NS(**{**vars(micro), "id": "ocid1.instance.oc1..other"})]
        with self.assertRaisesRegex(deploy.Stop, "계획과 다릅니다"):
            step.ensure_instance("token")
        d.facts["existing_micro"] = []
        with self.assertRaisesRegex(deploy.Stop, "신규 생성 없음"):
            step.ensure_instance("token")
        d.compute.launch_instance.assert_not_called()

    def test_wait_and_verify(self):
        d, b = self.ready()
        states = iter(["PROVISIONING", "STARTING", "RUNNING"])
        instance = NS(id="i", shape=deploy.MICRO_SHAPE, availability_domain=AD, compartment_id=TENANCY,
                      display_name=deploy.MICRO_NAME, freeform_tags=dict(deploy.TAGS))
        d.compute.get_instance.side_effect = lambda i: NS(data=NS(**dict(vars(instance),
                                                                       lifecycle_state=next(states))))
        running = b.wait_running("i")
        d.compute.list_boot_volume_attachments.return_value = page(NS(lifecycle_state="ATTACHED",
                                                                      boot_volume_id="bv"))
        d.storage.get_boot_volume.return_value.data = NS(size_in_gbs=50, vpus_per_gb=10)
        d.compute.list_vnic_attachments.return_value = page(NS(lifecycle_state="ATTACHED", vnic_id="v"))
        d.network.get_vnic.return_value.data = NS(subnet_id=SUBNET, public_ip="203.0.113.9")
        self.assertEqual(b.verify_instance(running), "203.0.113.9")
        d.storage.get_boot_volume.return_value.data = NS(size_in_gbs=47, vpus_per_gb=10)
        with self.assertRaisesRegex(deploy.Stop, "47 GB"):
            b.verify_instance(running)
        d.compute.get_instance.side_effect = None
        d.compute.get_instance.return_value.data = NS(lifecycle_state="TERMINATED")
        with self.assertRaisesRegex(deploy.Stop, "TERMINATED"):
            b.wait_running("i")

    def test_access_keys_go_through_custom_metadata_only(self):
        d, b = self.ready()
        instance = NS(id="i", metadata={"ssh_authorized_keys": KEY, "user_data": "u"})
        b.set_access_keys(instance, ["ssh-ed25519 " + "B" * 68])
        sent = d.compute.update_instance.call_args.args[1].metadata
        self.assertEqual(sent["ssh_authorized_keys"], KEY)  # unchanged, as OCI requires
        self.assertEqual(sent[deploy.KEY_METADATA], "ssh-ed25519 " + "B" * 68)
        b.set_access_keys(NS(id="i", metadata=sent), [])
        self.assertNotIn(deploy.KEY_METADATA, d.compute.update_instance.call_args.args[1].metadata)

    def test_iam_is_created_once_and_never_overwritten(self):
        d, b = self.ready()
        client = Mock()
        self.assertTrue(b.ensure_dynamic_group("i1", client))
        group = client.create_dynamic_resource_group.call_args.kwargs["dynamic_resource_group"]
        self.assertEqual(group.matching_rule, "ALL {instance.id = 'i1'}")
        d.facts["existing_group"] = [NS(matching_rule="ALL {instance.id = 'i1'}")]
        self.assertFalse(b.ensure_dynamic_group("i1", client))
        with self.assertRaisesRegex(deploy.Stop, "규칙"):
            b.ensure_dynamic_group("other", client)
        self.assertTrue(b.ensure_policy())
        sent = d.identity.create_policy.call_args.args[0]
        self.assertEqual(sent.statements, deploy.policy_statements(STACK))
        d.facts["existing_policy"] = [NS()]
        self.assertFalse(b.ensure_policy())


class WriteGuardTests(unittest.TestCase):
    """The Step B allowlist checked against real SDK request construction."""

    def setUp(self):
        import oci

        self.oci = oci
        sent = self.sent = Mock(return_value=NS(data=NS(id="ok")))

        def call_api(client, *args, **kwargs):
            return sent(*args, **kwargs)

        patcher = patch.object(oci.base_client.BaseClient, "call_api", call_api)
        patcher.start()
        self.addCleanup(patcher.stop)
        d = fake()
        self.assertEqual(d.dry_run()[0], 0)
        self.d, self.requests = d, d.requests()
        deploy.write_guard(oci, deploy.step_b_allowlist(oci, self.requests, KEY, {"micro-1"}))
        signer = Mock(spec=oci.auth.signers.SecurityTokenSigner)
        kw = {"signer": signer, "retry_strategy": oci.retry.NoneRetryStrategy()}
        self.compute = oci.core.ComputeClient({"region": retry.REGION}, **kw)
        self.identity = oci.identity.IdentityClient({"region": retry.REGION}, **kw)
        real = object.__new__(deploy.Deploy)
        real.__dict__.update(d.__dict__)
        real.oci, real.compute, real.identity = oci, self.compute, self.identity
        self.step = deploy.StepB(real, self.requests, KEY)

    def test_planned_launch_passes(self):
        self.step.ensure_instance("token")
        self.assertEqual(self.sent.call_args.kwargs["operation_name"], "launch_instance")

    def test_unexpected_launch_fields_are_refused(self):
        details = self.oci.core.models.LaunchInstanceDetails(
            shape=deploy.MICRO_SHAPE, capacity_reservation_id="ocid1.capacityreservation.oc1..x")
        with self.assertRaises(probe.ReadOnlyViolation):
            self.compute.launch_instance(details)
        self.sent.assert_not_called()

    def test_altered_launch_is_refused(self):
        for key, value in (("boot_volume_size_in_gbs", 100), ("boot_volume_vpus_per_gb", 20),
                           ("image_id", "ocid1.image.oc1.ap-osaka-1.other")):
            altered = copy.deepcopy(self.requests)
            altered["launch_instance"]["source_details"][key] = value
            step = deploy.StepB(self.step.d, altered, KEY)
            with self.assertRaises(probe.ReadOnlyViolation):
                step.ensure_instance("token")
        self.sent.assert_not_called()

    def test_deletes_and_other_changes_are_refused(self):
        writes = [lambda: self.compute.terminate_instance("micro-1"),
                  lambda: self.compute.instance_action("micro-1", "STOP"),
                  lambda: self.identity.delete_policy("p"),
                  lambda: self.compute.update_instance("someone-else", self.oci.core.models
                                                      .UpdateInstanceDetails(metadata={})),
                  lambda: self.compute.update_instance("micro-1", self.oci.core.models
                                                      .UpdateInstanceDetails(shape="VM.Standard.E4.Flex")),
                  lambda: self.identity.create_policy(self.oci.identity.models.CreatePolicyDetails(
                      compartment_id=TENANCY, name=deploy.POLICY_NAME, description="d",
                      statements=["Allow dynamic-group oci-retry-micro to manage all-resources in tenancy"]))]
        for write in writes:
            with self.assertRaises(probe.ReadOnlyViolation):
                write()
        self.sent.assert_not_called()

    def test_planned_policy_and_key_update_pass(self):
        self.step.ensure_policy()
        self.step.set_access_keys(NS(id="micro-1", metadata={"ssh_authorized_keys": KEY}), [KEY])
        self.assertEqual([c.kwargs["operation_name"] for c in self.sent.call_args_list],
                         ["create_policy", "update_instance"])


class EntryPointTests(unittest.TestCase):
    def test_apply_needs_a_request_with_an_approved_hash(self):
        import tempfile

        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(out), \
                patch.object(retry, "auth_config") as auth:
            request = Path(tmp) / "request"
            self.assertEqual(deploy.main(["apply"], {}), 2)  # not a command
            request.write_text("mode=apply\n")
            self.assertEqual(deploy.main(["request", str(request)], {}), 2)
            request.write_text("mode=apply\nplan_sha256=abc\n")
            self.assertEqual(deploy.main(["request", str(request)], {}), 2)
            request.write_text("mode=destroy\n")
            self.assertEqual(deploy.main(["request", str(request)], {}), 2)
        auth.assert_not_called()
        self.assertIn("승인한 plan_sha256이 필요합니다", out.getvalue())

    def test_request_without_mode_is_a_dry_run(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            request = Path(tmp) / "request"
            request.write_text("dry-run requested 2026-11-26T09:56:05Z\n")
            self.assertEqual(deploy.read_request(request), {"mode": "dry-run"})
            request.write_text("mode=apply\nplan_sha256=" + "a" * 64 + "\nnote = x y\n")
            self.assertEqual(deploy.read_request(request)["plan_sha256"], "a" * 64)
            self.assertEqual(deploy.read_request(Path(tmp) / "missing"), {"mode": "dry-run"})

    def test_missing_secrets(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(deploy.main(["dry-run"], {}), 1)
        self.assertIn("AUTH_ERROR", out.getvalue())

    def test_release_id_matches_install_sh(self):
        files = " ".join(deploy.APP_FILES)
        out = subprocess.run(f"sha256sum {files} | sha256sum | cut -c1-12", shell=True, cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(deploy.release_id(), out)
        installer = (ROOT / "deploy/install.sh").read_text()
        for name in deploy.APP_FILES:
            self.assertIn(name, installer)


class CloudInitTests(unittest.TestCase):
    def setUp(self):
        import yaml

        self.data = yaml.safe_load((ROOT / "deploy/cloud-init.yaml").read_text())
        self.files = {f["path"]: f for f in self.data["write_files"]}

    def test_user_data_fits_and_has_no_secrets(self):
        self.assertLess(len(deploy.user_data()), deploy.USER_DATA_LIMIT)
        raw = (ROOT / "deploy/cloud-init.yaml").read_text()
        self.assertNotRegex(raw, r"ocid1\.|BEGIN [A-Z ]*PRIVATE KEY|\d{6,}:[A-Za-z0-9_-]{20,}")

    def test_recovery_units_are_enabled_and_retry_timer_is_not(self):
        commands = [" ".join(c) for c in self.data["runcmd"]]
        self.assertIn("systemctl enable --now oci-retry-keysync.timer", commands)
        self.assertIn("systemctl enable --now oci-retry-imds-guard.service", commands)
        self.assertIn("systemctl start --no-block oci-retry-hostkeys.service", commands)
        self.assertFalse(any(re.search(r"oci-retry\.(timer|service)\b", c) for c in commands))
        self.assertEqual(self.files["/etc/ssh/sshd_config.d/61-oci-retry-keys.conf"]["content"].strip(),
                         "AuthorizedKeysFile .ssh/authorized_keys /etc/ssh/oci-retry-keys/%u")

    def test_runcmd_cannot_wait_on_cloud_final(self):
        """Step B-2: a unit ordered After=cloud-final.service, started synchronously from
        runcmd (which runs inside cloud-final), blocked cloud-init for good."""
        units = {path: f["content"] for path, f in self.files.items()
                 if path.startswith("/etc/systemd/system/")}
        for path, content in units.items():
            ordering = " ".join(line for line in content.splitlines()
                                if line.startswith(("After=", "Requires=", "BindsTo=")))
            self.assertNotIn("cloud-final", ordering, path)
        for command in self.data["runcmd"]:
            if command[:2] in (["systemctl", "start"], ["systemctl", "restart"],
                               ["systemctl", "try-restart"]) or "--now" in command:
                # The metadata guard stays synchronous on purpose (active before anything else);
                # its unit has no ordering on cloud-final, checked above.
                if any(str(c).endswith(".service") for c in command) \
                        and "oci-retry-imds-guard.service" not in command:
                    self.assertIn("--no-block", command, command)
        self.assertNotIn(["systemctl", "restart", "systemd-journald"], self.data["runcmd"])

    def keysync(self):
        namespace = {"__name__": "keysync"}
        exec(self.files["/usr/local/sbin/oci-retry-keysync"]["content"], namespace)
        return namespace["main"]

    def sync(self, metadata, dest, fail=False):
        def opener(request, timeout):
            self.assertEqual(request.headers["Authorization"], "Bearer Oracle")
            if fail:
                raise OSError("imds down")
            return contextlib.nullcontext(io.BytesIO(json.dumps(metadata).encode()))
        return self.keysync()(dest=str(dest), opener=opener)

    def test_keysync_installs_validates_and_revokes(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "keys" / "ubuntu"
            good = ["ssh-ed25519 " + "C" * 68 + " phone", "ecdsa-sha2-nistp256 " + "D" * 140]
            bad = ["command=\"x\" ssh-ed25519 " + "E" * 68, "ssh-dss AAAA", "", "x" * 30]
            self.assertEqual(self.sync({deploy.KEY_METADATA: "\n".join(good + bad)}, dest), 0)
            self.assertEqual(dest.read_text().splitlines(), good)
            self.assertEqual(dest.stat().st_mode & 0o777, 0o644)
            self.assertEqual(self.sync({}, dest, fail=True), 1)  # outage keeps current keys
            self.assertEqual(dest.read_text().splitlines(), good)
            many = ["ssh-ed25519 " + chr(65 + n) * 68 for n in range(7)]
            self.sync({deploy.KEY_METADATA: "\n".join(many)}, dest)
            self.assertEqual(len(dest.read_text().splitlines()), 5)
            self.sync({"ssh_authorized_keys": KEY}, dest)  # key removed from metadata
            self.assertEqual(dest.read_text(), "")

    def test_imds_guard_script(self):
        script = self.files["/usr/local/sbin/oci-retry-imds-guard"]["content"]
        subprocess.run(["bash", "-n"], input=script, text=True, check=True)
        self.assertIn("--uid-owner 0 -j RETURN", script)
        self.assertIn("--uid-owner oci-retry -j RETURN", script)
        self.assertIn("-d 169.254.169.254/32 -p tcp --dport 80", script)
        self.assertNotIn("udp", script)
        installer = (ROOT / "deploy/install.sh").read_text()
        self.assertIn("try-restart oci-retry-imds-guard.service", installer)


class WorkflowTests(unittest.TestCase):
    def test_deploy_workflow_is_gated_by_the_request_file(self):
        import yaml

        flow = yaml.load((ROOT / ".github/workflows/oci-deploy.yml").read_text(),
                         Loader=yaml.BaseLoader)
        self.assertEqual(set(flow["on"]), {"push"})
        self.assertEqual(flow["on"]["push"]["paths"], [".github/oci-deploy/request"])
        self.assertEqual(flow["permissions"], {"contents": "read"})
        job = flow["jobs"]["deploy"]
        self.assertEqual(set(flow["jobs"]), {"deploy"})
        self.assertEqual(job["timeout-minutes"], "90")
        run = job["steps"][-1]
        self.assertEqual(run["run"],
                         "python -I -B scripts/oci_deploy.py request .github/oci-deploy/request")
        uses = [step["uses"] for step in job["steps"] if "uses" in step]
        self.assertTrue(all(re.fullmatch(r"actions/[\w-]+@[0-9a-f]{40}", u) for u in uses), uses)
        self.assertNotIn("secrets.TELEGRAM_BOT_TOKEN }}", run["env"]["TELEGRAM_BOT_TOKEN"])
        self.assertIn("'set'", run["env"]["TELEGRAM_BOT_TOKEN"])
        for name in ("OCI_DEPLOY_STEP", "OCI_DEPLOY_APPROVED_PLAN"):
            self.assertNotIn(name, run["env"])

    def test_no_workflow_has_a_schedule_except_the_existing_backup(self):
        import yaml

        for path in (ROOT / ".github/workflows").glob("*.yml"):
            flow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
            if path.name != "oci-auto-retry.yml":
                self.assertNotIn("schedule", flow["on"], path.name)


if __name__ == "__main__":
    unittest.main()


# The unknown ("known after apply") fields observed in the Stack's real saved Plan.
REAL_UNKNOWN = dict(dict.fromkeys(
    ("extended_metadata", "capacity_reservation_id", "dedicated_vm_host_id", "compute_cluster_id",
     "instance_configuration_id", "launch_volume_attachments", "licensing_configs", "boot_volume_id",
     "id", "public_ip", "private_ip", "state", "time_created"), True),
    create_vnic_details=[{"vlan_id": True, "private_ip": True, "vnic_id": True}],
    source_details=[{"boot_volume_id": True}], shape_config=[{"gpus": True}])


def with_configuration(plan, extra=None, vnic_extra=None):
    """Add the configuration section Terraform writes: only attributes the .tf sets."""
    vnic = {"subnet_id": {"references": ["oci_core_subnet.generated.id"]},
            "assign_public_ip": {"constant_value": True}}
    vnic.update(vnic_extra or {})
    expressions = {"display_name": {"constant_value": "arm"}, "shape": {"constant_value": retry.SHAPE},
                   "compartment_id": {"references": ["var.compartment_ocid"]},
                   "availability_domain": {"constant_value": AD},
                   "metadata": {"constant_value": {"ssh_authorized_keys": base.KEY}},
                   "shape_config": [{"ocpus": {"constant_value": 2},
                                     "memory_in_gbs": {"constant_value": 12}}],
                   "source_details": [{"source_type": {"constant_value": "image"},
                                       "source_id": {"constant_value": base.TARGET["image"]},
                                       "boot_volume_size_in_gbs": {"constant_value": "100"}}],
                   "create_vnic_details": [vnic]}
    expressions.update(extra or {})
    plan["configuration"] = {"root_module": {"resources": [{
        "address": base.TARGET["address"], "mode": "managed", "type": "oci_core_instance",
        "name": "arm", "expressions": expressions}]}}
    return plan


class DiagnosisTests(unittest.TestCase):
    def details(self, plan):
        d = fake()
        d.rm.get_job_tf_plan.return_value = NS(data=json.dumps(plan).encode())
        code, _ = d.dry_run()
        self.assertEqual(code, 1)
        report = text(d)
        self.assertNotIn(base.KEY, report)
        self.assertNotRegex(report, r"ocid1\.[a-z]+\.oc1\.[a-z0-9-]*\.[a-z0-9]{7,}")
        return [line for line in report.splitlines() if "Plan 진단" in line and "실패" in line]

    def test_pinpoints_common_saved_stack_differences(self):
        plan = base.plan()
        after = plan["resource_changes"][0]["change"]["after"]
        del after["source_details"][0]["boot_volume_size_in_gbs"]
        after["metadata"]["user_data"] = "x"
        plan["resource_drift"] = [{"address": "oci_core_default_route_table.x"}]
        failed = self.details(plan)
        self.assertTrue(any("부트 100 GB · 실패 · None" in line for line in failed), failed)
        self.assertTrue(any("ssh_authorized_keys, user_data" in line for line in failed), failed)
        self.assertTrue(any("resource_drift 없음 · 실패 · 1건" in line for line in failed), failed)
        self.assertEqual(len(failed), 3, failed)

    def test_names_unknown_nested_fields(self):
        plan = base.plan()
        plan["resource_changes"][0]["change"]["after_unknown"] = {
            "source_details": [{"kms_key_id": True, "boot_volume_id": True}],
            "create_vnic_details": [{"vlan_id": True, "private_ip": True}]}
        failed = self.details(plan)  # no configuration section: unknowns cannot be explained
        self.assertTrue(any("Plan configuration 있음 · 실패" in l for l in failed), failed)
        self.assertTrue(any("설정된 계산 필드 미정: kms_key_id" in l for l in failed), failed)
        self.assertTrue(any("설정된 계산 필드 미정: vlan_id" in l for l in failed), failed)
        self.assertEqual(len(failed), 3, failed)

    def test_real_stack_shape_passes_when_computed_fields_are_unset(self):
        """Mirrors the Stack's saved Plan: computed fields unknown, none set in configuration."""
        plan = with_configuration(base.plan())
        plan["resource_changes"][0]["change"]["after_unknown"] = REAL_UNKNOWN
        d = fake()
        d.rm.get_job_tf_plan.return_value = NS(data=json.dumps(plan).encode())
        self.assertEqual(d.dry_run()[0], 0, text(d))

    def test_reports_other_changes_by_type_and_action(self):
        plan = base.plan()
        plan["resource_changes"].append({"type": "oci_core_vcn", "mode": "managed",
                                         "change": {"actions": ["update"]}})
        failed = self.details(plan)
        self.assertTrue(any("oci_core_vcn:update" in line for line in failed), failed)

    def test_error_detail_never_includes_the_message(self):
        error = base.FakeServiceError(400, "InvalidParameter")
        error.message = "sensitive-marker"
        self.assertEqual(deploy.error_detail(error), "HTTP 400 InvalidParameter")
        self.assertEqual(deploy.error_detail(TimeoutError("sensitive-marker")), "TimeoutError")
        d = fake()
        d.osp.list_subscriptions.side_effect = error
        d.dry_run()
        self.assertIn("OSP 구독 · 조회 실패 UNKNOWN_ERROR (HTTP 400 InvalidParameter)", text(d))
        self.assertNotIn("sensitive-marker", text(d))
