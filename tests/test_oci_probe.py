"""Read-only probe: the write guard, masking, and an end-to-end run against fake clients."""

import contextlib
import io
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import oci_probe as probe  # noqa: E402
import oci_retry as retry  # noqa: E402
import test_oci_retry as base  # noqa: E402

NOW = datetime(2026, 11, 26, 6, tzinfo=timezone.utc)
TENANCY = "ocid1.tenancy.oc1..aaaaaaaatenancy123456"
AD = "AbCd:AP-OSAKA-1-AD-1"


def page(*items):
    return NS(data=list(items), next_page=None)


class GuardTests(unittest.TestCase):
    def setUp(self):
        import oci

        self.oci = oci
        sent = Mock(return_value=NS(data="ok"))
        self.sent = sent

        def call_api(client, *args, **kwargs):  # a plain function, like the real SDK method
            return sent(*args, **kwargs)

        patcher = patch.object(oci.base_client.BaseClient, "call_api", call_api)
        patcher.start()
        self.addCleanup(patcher.stop)
        probe.install_guard(oci)
        signer = Mock(spec=oci.auth.signers.SecurityTokenSigner)
        self.config = {"region": retry.REGION}
        self.kwargs = {"signer": signer, "retry_strategy": oci.retry.NoneRetryStrategy()}

    def test_reads_pass_through(self):
        compute = self.oci.core.ComputeClient(self.config, **self.kwargs)
        compute.get_instance("ocid1.instance.oc1..x")
        self.assertEqual(self.sent.call_args.kwargs["method"], "GET")

    def test_every_write_is_refused_before_sending(self):
        models = self.oci.core.models
        compute = self.oci.core.ComputeClient(self.config, **self.kwargs)
        identity = self.oci.identity.IdentityClient(self.config, **self.kwargs)
        rm = self.oci.resource_manager.ResourceManagerClient(self.config, **self.kwargs)
        writes = [
            lambda: compute.launch_instance(models.LaunchInstanceDetails()),
            lambda: compute.terminate_instance("ocid1.instance.oc1..x"),
            lambda: compute.instance_action("ocid1.instance.oc1..x", "STOP"),
            lambda: identity.create_policy(self.oci.identity.models.CreatePolicyDetails()),
            lambda: identity.delete_policy("ocid1.policy.oc1..x"),
            lambda: rm.create_job(self.oci.resource_manager.models.CreateJobDetails()),
            lambda: rm.update_stack("ocid1.ormstack.oc1..x",
                                    self.oci.resource_manager.models.UpdateStackDetails()),
        ]
        for write in writes:
            with self.assertRaises(probe.ReadOnlyViolation):
                write()
        self.sent.assert_not_called()

    def test_only_the_usage_query_post_is_allowed(self):
        usage = self.oci.usage_api.UsageapiClient(self.config, **self.kwargs)
        usage.request_summarized_usages(
            self.oci.usage_api.models.RequestSummarizedUsagesDetails(
                tenant_id=TENANCY, time_usage_started=NOW, time_usage_ended=NOW,
                granularity="MONTHLY"))
        self.assertEqual(self.sent.call_args.kwargs["operation_name"], "request_summarized_usages")

    def test_a_lookalike_attribute_does_not_count_as_installed(self):
        fake = Mock()  # Mock attributes are truthy but not True
        with patch.object(self.oci.base_client.BaseClient, "call_api", fake):
            self.assertFalse(probe.guard_active(self.oci))
            probe.install_guard(self.oci)
            self.assertTrue(probe.guard_active(self.oci))

    def test_guard_is_installed_once(self):
        wrapped = self.oci.base_client.BaseClient.call_api
        probe.install_guard(self.oci)
        self.assertIs(self.oci.base_client.BaseClient.call_api, wrapped)


class MaskTests(unittest.TestCase):
    def test_masking(self):
        self.assertEqual(probe.mask("ocid1.subnet.oc1.ap-osaka-1.aaaabbbbcc123456"), "…123456")
        self.assertEqual(probe.mask("203.0.113.7"), "203.0.x.x")
        self.assertEqual(probe.mask("name"), "name")


MAIN_TF = """
resource "oci_core_vcn" "main" { cidr_block = "10.0.0.0/16" }
resource "oci_core_instance" "arm" {
  display_name = "ai-media-arm"
  shape        = "VM.Standard.A1.Flex"
  metadata = { ssh_authorized_keys = var.ssh_public_key }
}
"""


def stack_zip(text=MAIN_TF):
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("main.tf", text)
    return buffer.getvalue()


def fake_probe(**overrides):
    p = object.__new__(probe.Probe)
    p.oci = Mock()
    p.env = {"OCI_USER": "ocid1.user.oc1..u", "OCI_STACK_ID": "ocid1.ormstack.oc1..s",
             "OCI_TARGET": '{"subnet": "ocid1.subnet.oc1.ap-osaka-1.sub123456"}'}
    p.now, p.tenancy, p.config, p.options = NOW, TENANCY, {}, {}
    p.report, p.facts = probe.Report(), {}
    p.identity, p.compute, p.storage, p.network = Mock(), Mock(), Mock(), Mock()
    p.limits, p.quotas, p.rm, p.usage = Mock(), Mock(), Mock(), Mock()
    i, c, s, n = p.identity, p.compute, p.storage, p.network
    i.get_tenancy.return_value.data = NS(home_region_key="KIX")
    i.list_region_subscriptions.return_value = page(NS(region_name=retry.REGION, is_home_region=True))
    i.list_availability_domains.return_value = page(NS(name=AD))
    i.list_compartments.return_value = page()
    i.list_user_group_memberships.return_value = page(NS(group_id="g"))
    i.get_group.return_value.data = NS(name="Administrators")
    i.list_domains.return_value = page(NS(display_name="Default", type="FREE",
                                          lifecycle_state="ACTIVE", url="https://idcs"))
    p.oci.identity_domains.IdentityDomainsClient.return_value.list_dynamic_resource_groups \
        .return_value.data = NS(resources=[NS(display_name="other")])
    i.list_policies.return_value = page(NS(name="Tenant Admin Policy",
                                           statements=["ALLOW GROUP Administrators to manage all-resources IN TENANCY"]))
    p.limits.get_resource_availability.return_value.data = NS(used=0, available=2)
    p.quotas.list_quotas.return_value = page()
    c.list_shapes.return_value = page(NS(shape=probe.MICRO_SHAPE), NS(shape=probe.A1_SHAPE))
    c.list_images.return_value.data = [
        NS(display_name="Canonical-Ubuntu-24.04-Minimal-2026.10.01-0", id="ocid1.image.oc1.ap-osaka-1.img123456")]
    c.list_instances.return_value = page()
    s.list_boot_volumes.return_value = page()
    s.list_volumes.return_value = page()
    s.list_boot_volume_backups.return_value = page()
    s.list_volume_backups.return_value = page()
    n.list_vcns.return_value = page(NS(id="ocid1.vcn.oc1.ap-osaka-1.vcn123456", display_name="vcn",
                                       compartment_id=TENANCY, cidr_block="10.0.0.0/16"))
    n.list_subnets.return_value = page(NS(
        id="ocid1.subnet.oc1.ap-osaka-1.sub123456", display_name="public", cidr_block="10.0.0.0/24",
        lifecycle_state="AVAILABLE", prohibit_public_ip_on_vnic=False, security_list_ids=["sl"],
        route_table_id="rt"))
    n.get_route_table.return_value.data = NS(route_rules=[NS(
        destination="0.0.0.0/0", network_entity_id="ocid1.internetgateway.oc1.ap-osaka-1.igw")])
    n.list_public_ips.return_value = page()
    n.get_subnet.return_value.data = NS(display_name="public", cidr_block="10.0.0.0/24",
                                        prohibit_public_ip_on_vnic=False, security_list_ids=["sl"])
    n.get_security_list.return_value.data = NS(ingress_security_rules=[NS(
        source="0.0.0.0/0", protocol="6", tcp_options=NS(destination_port_range=NS(min=22, max=22)))])
    p.rm.get_stack.return_value.data = NS(
        id="ocid1.ormstack.oc1..s", display_name=retry.STACK, lifecycle_state="ACTIVE",
        compartment_id="ocid1.compartment.oc1..cmp123456",
        variables={"ssh_public_key": "ssh-ed25519 AAAAfixture", "region": "ap-osaka-1",
                   "db_password": "sensitive-marker"})
    p.rm.get_stack_tf_config.return_value = NS(data=stack_zip())
    p.rm.list_jobs.return_value = page(NS(display_name="oci-retry-1", lifecycle_state="SUCCEEDED",
                                          time_created=NOW))
    p.usage.request_summarized_usages.return_value.data = NS(items=[
        NS(computed_amount=0, currency="KRW", sku_name="Ampere A1 Compute",
           computed_quantity=0, unit="OCPU Hours")])
    for name, value in overrides.items():
        setattr(p, name, value)
    return p


class QuotaAndRmLimitTests(unittest.TestCase):
    def test_rm_concurrent_job_limit_and_quota_are_listed(self):
        self.assertIn(("resource-manager", "concurrent-job-count", False), probe.LIMITS)
        p = fake_probe()
        p.quotas.list_quotas.return_value = page(NS(name="q1", lifecycle_state="ACTIVE"))
        text = p.run().text()
        self.assertIn("resource-manager/concurrent-job-count", text)
        self.assertIn("구획 quota 정책 수 · 1", text)


class QuotaUnavailableTests(unittest.TestCase):
    def test_unavailable_quota_api_is_not_a_probe_failure(self):
        p = fake_probe()
        p.quotas.list_quotas.side_effect = FakeStatus(404, "NotAuthorizedOrNotFound")
        text = p.run().text()
        self.assertIn("구획 quota 정책 · 확인 불가", text)
        self.assertIn("확인 실패 항목 수 · 0", text)


class FakeStatus(Exception):
    def __init__(self, status, code):
        self.status, self.code = status, code


class ProbeRunTests(unittest.TestCase):
    def verdict(self, text):
        return text.split("### 판정", 1)[1]

    def test_clean_tenancy_passes_every_check(self):
        text = fake_probe().run().text()
        verdict = self.verdict(text)
        self.assertNotIn("아니오", verdict)
        self.assertNotIn("확인 불가", verdict)
        self.assertIn("150 / 200 GB", text)
        self.assertIn("SSH 22 전체 공개(0.0.0.0/0) · 예", text)
        self.assertIn("…123456", text)
        self.assertNotRegex(text, r"ocid1\.[a-z]+\.oc1\.[^ ]*[a-z0-9]{6}")

    def test_subnet_inventory_finds_the_micro_candidate(self):
        text = fake_probe().run().text()
        self.assertIn("vcn / public (…123456) · 10.0.0.0/24 · 공인 IP 허용 · 인터넷 경로 있음", text)
        self.assertIn("Micro 배치 가능한 공개 Subnet 있음 · 예", self.verdict(text))

    def test_private_subnet_is_not_a_candidate(self):
        p = fake_probe()
        p.network.get_route_table.return_value.data = NS(route_rules=[])
        verdict = self.verdict(p.run().text())
        self.assertIn("Micro 배치 가능한 공개 Subnet 있음 · 아니오", verdict)

    def failed_jobs(self, log=None, error=None):
        jobs = [NS(id=f"ocid1.ormjob.oc1..job{i}", display_name=f"oci-micro-{i}", operation=op,
                   lifecycle_state=state, time_created=NOW)
                for i, (op, state) in enumerate((("APPLY", "FAILED"), ("PLAN", "SUCCEEDED"),
                                                 ("APPLY", "FAILED"), ("APPLY", "FAILED")))]
        p = fake_probe()
        p.rm.list_jobs.return_value = page(*jobs)
        if error is not None:
            p.rm.get_job_logs_content.side_effect = error
        else:
            p.rm.get_job_logs_content.return_value = NS(data=log.encode())
        return p

    def test_failed_job_shows_category_and_masked_first_error_line(self):
        log = ("\x1b[31mError: 500-InternalError, Out of host capacity.\x1b[0m for "
               "ocid1.instance.oc1.ap-osaka-1.abcdefsecretsuffix at 10.0.0.25\nnext line\n")
        p = self.failed_jobs(log)
        text = p.run().text()
        self.assertIn("CAPACITY_UNAVAILABLE · 500-InternalError, Out of host capacity.", text)
        self.assertIn("…suffix", text)
        self.assertIn("10.0.x.x", text)
        self.assertNotIn("abcdefsecret", text)
        self.assertNotIn("10.0.0.25", text)
        self.assertNotIn("next line", text)
        self.assertEqual(text.count("- 실패 사유 · "), probe.FAILED_JOBS_READ)
        self.assertEqual(p.rm.get_job_logs_content.call_count, probe.FAILED_JOBS_READ)

    def test_failed_job_line_is_cut_and_other_errors_are_named(self):
        p = self.failed_jobs("Error: 404-NotAuthorizedOrNotFound " + "x" * 500 + "\n")
        text = p.run().text()
        line = next(l for l in text.splitlines() if l.startswith("- 실패 사유 · "))
        self.assertIn("PERMISSION_ERROR", line)
        self.assertLess(len(line), 330)
        self.assertTrue(line.endswith("…"))

    def test_unreadable_job_log_is_reported_as_unread_without_failing_the_probe(self):
        p = self.failed_jobs(error=RuntimeError("secret-marker"))
        text = p.run().text()
        self.assertIn("사유 미확인(로그 읽기 실패", text)
        self.assertNotIn("secret-marker", text)
        self.assertIn("확인 실패 항목 수 · 0", text)

    def test_no_failed_job_reads_no_log(self):
        p = fake_probe()
        p.run()
        p.rm.get_job_logs_content.assert_not_called()

    STATE = {"version": 4, "serial": 17, "lineage": "0f3c9a1e-77aa-4b1c-9d2e-5a6b7c8d9e0f",
             "outputs": {"secret_output": {"value": "state-secret-marker"}},
             "resources": [{"type": "oci_core_subnet", "instances": [
                 {"attributes": {"id": "ocid1.subnet.oc1.ap-osaka-1.statesecretsubnet"}}]}]}

    def with_state(self, payload=None, error=None):
        p = fake_probe()
        if error is not None:
            p.rm.get_stack_tf_state.side_effect = error
        else:
            p.rm.get_stack_tf_state.return_value = NS(data=payload)
        return p

    def test_state_line_shows_only_the_serial_and_the_end_of_the_lineage(self):
        import json as jsonlib
        p = self.with_state(jsonlib.dumps(self.STATE).encode())
        report = p.run()
        text = report.text()
        self.assertIn("- Stack 상태 파일 · 일련번호 17 · 계보 …8d9e0f", text)
        for leak in ("state-secret-marker", "statesecretsubnet", "0f3c9a1e", "secret_output",
                     "5a6b7c"):
            self.assertNotIn(leak, text)
            self.assertNotIn(leak, repr(p.facts))
            self.assertNotIn(leak, repr(vars(report)))
        p.rm.get_stack_tf_state.assert_called_once()
        self.assertIn("확인 실패 항목 수 · 0", text)

    def test_state_is_not_kept_on_the_probe_or_written_anywhere(self):
        import json as jsonlib
        import tempfile
        payload = jsonlib.dumps(self.STATE).encode()
        p = self.with_state(payload)
        with tempfile.TemporaryDirectory() as work, patch("os.getcwd", return_value=work), \
                patch("builtins.open", side_effect=AssertionError("probe opened a file")) as opened:
            p.run()
            self.assertEqual(list(Path(work).iterdir()), [])
        opened.assert_not_called()
        held = [name for name, value in vars(p).items()
                if "state-secret-marker" in repr(value) and name != "rm"]
        self.assertEqual(held, [])

    def test_missing_or_unreadable_state_is_said_so_and_does_not_fail_the_probe(self):
        from test_oci_retry import FakeServiceError
        for error, shown in ((FakeServiceError(404, "NotAuthorizedOrNotFound"), "상태 없음"),
                             (FakeServiceError(403, "NotAuthorized"), "읽기 불가("),
                             (TimeoutError("state-secret-marker"), "읽기 불가(TimeoutError)")):
            with self.subTest(shown=shown):
                text = self.with_state(error=error).run().text()
                self.assertIn(f"- Stack 상태 파일 · {shown}", text)
                self.assertNotIn("state-secret-marker", text)
                self.assertIn("확인 실패 항목 수 · 0", text)

    def test_state_in_an_unexpected_shape_is_unreadable_not_printed(self):
        for payload in (b"state-secret-marker not json", b'{"serial": "state-secret-marker"}',
                        b'{"serial": 3, "lineage": ["state-secret-marker"]}',
                        b'{"serial": true, "lineage": "x"}'):
            with self.subTest(payload=payload[:20]):
                text = self.with_state(payload).run().text()
                self.assertIn("- Stack 상태 파일 · 읽기 불가(", text)
                self.assertNotIn("state-secret-marker", text)

    def test_state_read_is_a_get_the_guard_lets_through(self):
        self.assertTrue("get_stack_tf_state".startswith("get_"))
        source = (ROOT / "scripts" / "oci_probe.py").read_text()
        self.assertEqual(source.count("get_stack_tf_state("), 1)
        self.assertNotIn("update_stack", source)

    def test_target_draft_prints_names_and_hashes_only(self):
        import hashlib

        text = fake_probe().run().text()
        self.assertIn("Stack 변수 이름 · db_password, region, ssh_public_key", text)
        self.assertNotIn("sensitive-marker", text)
        self.assertNotIn("AAAAfixture", text)
        self.assertIn(hashlib.sha256(b"ssh-ed25519 AAAAfixture").hexdigest(), text)
        self.assertIn(f"config_sha256 · {retry.archived_digest(stack_zip())}", text)
        self.assertIn("oci_core_instance.arm · 정확한 값은 배포 드라이런의 Plan 기준", text)
        self.assertNotIn("ai-media-arm", text)
        self.assertIn("리소스 oci_core_vcn · main", text)
        self.assertNotIn("검토 필요 구문", text)

    def test_risky_terraform_is_flagged(self):
        p = fake_probe()
        p.rm.get_stack_tf_config.return_value = NS(data=stack_zip(
            MAIN_TF + 'resource "null_resource" "x" { provisioner "local-exec" { command = "x" } }'))
        text = p.run().text()
        self.assertIn("검토 필요 구문 · provisioner", text)
        self.assertIn("검토 필요 구문 · local-exec", text)

    def test_existing_usage_is_reflected(self):
        p = fake_probe()
        p.compute.list_instances.return_value = page(NS(
            display_name="arm", shape=probe.A1_SHAPE, lifecycle_state="RUNNING",
            availability_domain=AD, shape_config=NS(ocpus=2, memory_in_gbs=12)))
        p.storage.list_boot_volumes.return_value = page(NS(size_in_gbs=100, lifecycle_state="AVAILABLE"))
        p.limits.get_resource_availability.return_value.data = NS(used=2, available=0)
        text = p.run().text()
        verdict = self.verdict(text)
        self.assertIn("E2.1.Micro 한도 여유 · 아니오", verdict)
        self.assertIn("기존 A1 인스턴스 없음 · 아니오", verdict)
        self.assertIn("250 / 200 GB", text)

    def test_own_micro_boot_volume_is_counted_once(self):
        p = fake_probe()
        p.compute.list_instances.return_value = page(NS(
            display_name=probe.MICRO_NAME, shape=probe.MICRO_SHAPE, lifecycle_state="RUNNING",
            availability_domain=AD, shape_config=NS(ocpus=1, memory_in_gbs=1)))
        p.storage.list_boot_volumes.return_value = page(NS(size_in_gbs=50, lifecycle_state="AVAILABLE"))
        text = p.run().text()
        self.assertIn("ARM 100 GB 추가 후(oci-retry-micro 50 GB는 현재 합계에 포함) · 150 / 200 GB", text)
        self.assertNotIn("200 / 200 GB", text)

    def test_failures_are_codes_not_messages(self):
        p = fake_probe()
        p.identity.list_policies.side_effect = base.FakeServiceError(404, "NotAuthorizedOrNotFound")
        p.usage.request_summarized_usages.side_effect = RuntimeError("sensitive-marker")
        text = p.run().text()
        self.assertIn("루트 Policy 목록 · 확인 실패 · PERMISSION_ERROR", text)
        self.assertIn("비용 · 확인 실패 · UNKNOWN_ERROR", text)
        self.assertNotIn("sensitive-marker", text)
        self.assertIn("이번 달 비용 0 · 확인 불가", self.verdict(text))

    def test_failed_inventory_never_claims_headroom(self):
        p = fake_probe()
        p.compute.list_instances.side_effect = TimeoutError()
        p.storage.list_volumes.side_effect = TimeoutError()
        verdict = self.verdict(p.run().text())
        self.assertIn("무료 스토리지 200 GB 안(Micro+ARM 추가 후) · 확인 불가", verdict)
        self.assertIn("기존 A1 인스턴스 없음 · 확인 불가", verdict)

    def test_main_exits_nonzero_when_any_read_failed(self):
        p = fake_probe()
        p.rm.get_stack.side_effect = TimeoutError()
        with patch.object(probe, "Probe", return_value=p), \
                patch.object(retry, "auth_config", return_value=({"tenancy": TENANCY}, None)), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(probe.main({}), 1)

    def test_main_without_secrets_prints_no_values(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(probe.main({"OCI_PRIVATE_KEY": "sensitive-marker"}), 1)
        self.assertIn("AUTH_ERROR", out.getvalue())
        self.assertNotIn("sensitive-marker", out.getvalue())


class WorkflowTests(unittest.TestCase):
    def test_probe_runs_only_on_request_file_change_with_read_permissions(self):
        import yaml

        flow = yaml.load((ROOT / ".github/workflows/oci-probe.yml").read_text(),
                         Loader=yaml.BaseLoader)
        self.assertEqual(set(flow["on"]), {"push"})
        self.assertEqual(flow["on"]["push"]["paths"], [".github/oci-probe/request"])
        self.assertEqual(flow["on"]["push"]["branches"], ["ccr-cbbe6fa3-q0s5xt"])
        self.assertEqual(flow["permissions"], {"contents": "read"})
        job = flow["jobs"]["probe"]
        self.assertEqual(job["timeout-minutes"], "4")
        run = job["steps"][-1]
        self.assertEqual(run["run"], "python -I -B scripts/oci_probe.py")
        self.assertNotIn("TELEGRAM_BOT_TOKEN", run["env"])
        self.assertNotIn("GH_TOKEN", run["env"])


if __name__ == "__main__":
    unittest.main()


class CredentialDiagnosisTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import hashlib

        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption()).decode()
        cls.encrypted = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(b"passphrase")).decode()
        der = key.public_key().public_bytes(serialization.Encoding.DER,
                                            serialization.PublicFormat.SubjectPublicKeyInfo)
        digest = hashlib.md5(der).hexdigest()
        cls.fingerprint = ":".join(digest[i:i + 2] for i in range(0, 32, 2))

    def env(self, **changes):
        base_env = {"OCI_USER": "ocid1.user.oc1..aaaauser", "OCI_TENANCY": "ocid1.tenancy.oc1..aaaat",
                    "OCI_FINGERPRINT": self.fingerprint, "OCI_REGION": retry.REGION,
                    "OCI_PRIVATE_KEY": self.pem, "OCI_STACK_ID": "ocid1.ormstack.oc1.ap-osaka-1.s"}
        base_env.update(changes)
        return base_env

    def failing(self, env):
        return [name for name, ok in probe.credential_diagnosis(env) if not ok]

    def test_valid_secrets_pass_and_really_authenticate(self):
        import oci

        self.assertEqual(self.failing(self.env()), [])
        retry.auth_config(oci, self.env())  # the same values satisfy the real SDK signer

    def test_common_paste_mistakes_are_pinpointed(self):
        cases = {
            "OCI_USER 앞뒤 공백·줄바꿈 없음": self.env(OCI_USER="ocid1.user.oc1..aaaauser\n"),
            "개인 키에 문자 그대로의 \\n 없음": self.env(OCI_PRIVATE_KEY=self.pem.replace("\n", "\\n")),
            "개인 키 지문 = OCI_FINGERPRINT": self.env(OCI_FINGERPRINT="00:" * 15 + "00"),
            "개인 키 암호 없음(ENCRYPTED 아님)": self.env(OCI_PRIVATE_KEY=self.encrypted),
            "OCI_TENANCY 형식(ocid1.tenancy.oc1..)": self.env(OCI_TENANCY="ocid1.user.oc1..x"),
            "OCI_REGION = ap-osaka-1": self.env(OCI_REGION="ap-tokyo-1"),
        }
        for expected, env in cases.items():
            with self.subTest(expected=expected):
                self.assertIn(expected, self.failing(env))

    def test_main_prints_diagnosis_without_values(self):
        env = self.env(OCI_PRIVATE_KEY=self.pem.replace("\n", "\\n"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(probe.main(env), 1)
        text = out.getvalue()
        self.assertIn("인증 정보 형식 진단", text)
        self.assertIn("개인 키에 문자 그대로의 \\n 없음 · 아니오", text)
        for value in (self.fingerprint, "aaaauser", "aaaat", self.pem.splitlines()[1][:20]):
            self.assertNotIn(value, text)
