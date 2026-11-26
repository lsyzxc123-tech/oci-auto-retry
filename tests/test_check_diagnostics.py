"""The read-only check's diagnostics, the corrected key cleanup and the check-only plan.

The resume stopped at `oci-retryctl check` with no output at all: every result was printed at
the end, the SDK's instance-principal retries could outlast the unit's time limit, and the
deployment did not record how each attempt ended. These tests pin the fixes.
"""

import io
import sys
import threading
import time
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import deploy_diagnose as dx  # noqa: E402
import micro_retry as micro  # noqa: E402
import oci_deploy as deploy  # noqa: E402
import oci_probe as probe  # noqa: E402
import oci_retry as retry  # noqa: E402
import test_oci_deploy as dry  # noqa: E402
import test_oci_retry as base  # noqa: E402
from test_micro_retry import MicroCase  # noqa: E402
from test_oci_deploy_step_b import MICRO, NOW, FakeKey, FakeMicro, oci_fakes  # noqa: E402
from test_resume import resume_run  # noqa: E402

METADATA = {"shape": micro.MICRO_SHAPE, "canonicalRegionName": retry.REGION,
            "id": "ocid1.instance.oc1.ap-osaka-1.anvwmicro0000001"}


class FakeError(Exception):
    def __init__(self, status=None, code=None):
        super().__init__("https://secret.example/path?token=abc")
        self.status, self.code = status, code


class RequestException(Exception):
    pass


class ConnectTimeout(RequestException):
    pass


class FailureKindTests(unittest.TestCase):
    def test_auth_network_permission_and_server_are_told_apart(self):
        kind = retry.failure_kind
        self.assertEqual(kind(FakeError(401, "NotAuthenticated")), "AUTH(HTTP 401 NotAuthenticated)")
        self.assertEqual(kind(FakeError(404, "NotAuthorizedOrNotFound")),
                         "PERMISSION(HTTP 404 NotAuthorizedOrNotFound)")
        self.assertEqual(kind(FakeError(429, "TooManyRequests")), "RATE_LIMIT(HTTP 429)")
        self.assertEqual(kind(FakeError(503, "ServiceUnavailable")), "OCI_SERVER(HTTP 503)")
        self.assertEqual(kind(ConnectTimeout("x")), "NETWORK_TIMEOUT(ConnectTimeout)")
        self.assertEqual(kind(RequestException("x")), "NETWORK_ERROR(RequestException)")
        self.assertEqual(kind(ConnectionResetError()), "NETWORK_ERROR(ConnectionResetError)")
        self.assertEqual(kind(TimeoutError()), "NETWORK_TIMEOUT(TimeoutError)")
        self.assertEqual(kind(MemoryError()), "OUT_OF_MEMORY")
        self.assertEqual(kind(ValueError("secret")), "UNEXPECTED(ValueError)")
        self.assertEqual(kind(retry.AuthUnavailable("NETWORK_TIMEOUT(ConnectTimeout)")),
                         "AUTH_INIT(NETWORK_TIMEOUT(ConnectTimeout))")
        self.assertEqual(kind(retry.Halt("PLAN_VALIDATION_FAILED")), "PLAN_VALIDATION_FAILED")

    def test_no_message_text_ever_appears(self):
        for error in (FakeError(401, "NotAuthenticated"), FakeError(), ConnectTimeout("secret.example")):
            self.assertNotIn("secret", retry.failure_kind(error))


class BoundedSignerTests(unittest.TestCase):
    def signer(self, env, side_effect=None):
        import oci

        made = Mock(return_value=NS(region=retry.REGION, tenancy_id="ocid1.tenancy.oc1..aaaa"),
                    side_effect=side_effect)
        with patch.object(oci.auth.signers, "InstancePrincipalsSecurityTokenSigner", made):
            return made, retry.instance_principal_config(oci, env)

    def test_check_uses_short_retries_and_the_run_keeps_the_sdk_defaults(self):
        made, _ = self.signer({"OCI_STACK_ID": "s", "OCI_AUTH_BOUNDED": "1"})
        options = made.call_args.kwargs
        self.assertEqual(set(options), {"log_requests", "retry_strategy",
                                        "federation_client_retry_strategy"})
        text = str(vars(options["retry_strategy"].checker_container)) if hasattr(
            options["retry_strategy"], "checker_container") else ""
        self.assertIsNotNone(options["retry_strategy"])
        self.assertIs(options["retry_strategy"], options["federation_client_retry_strategy"])
        made, _ = self.signer({"OCI_STACK_ID": "s"})
        self.assertEqual(set(made.call_args.kwargs), {"log_requests"})  # unchanged for `run`
        del text

    def test_failed_initialisation_says_where_it_broke(self):
        with self.assertRaises(retry.AuthUnavailable) as caught:
            self.signer({"OCI_STACK_ID": "s", "OCI_AUTH_BOUNDED": "1"}, side_effect=ConnectTimeout("x"))
        self.assertEqual(caught.exception.args, ("NETWORK_TIMEOUT(ConnectTimeout)",))
        with self.assertRaises(retry.AuthUnavailable) as caught:
            self.signer({"OCI_STACK_ID": "s"}, side_effect=FakeError(401, "NotAuthenticated"))
        self.assertEqual(caught.exception.args, ("AUTH(HTTP 401 NotAuthenticated)",))


class CheckLogTests(unittest.TestCase):
    def test_start_is_printed_before_the_step_runs_and_end_has_the_duration(self):
        lines, now = [], [0.0]
        log = micro.CheckLog(out=lines.append, clock=lambda: now[0])

        def slow():
            self.assertEqual(lines, ["[+   0.0s] 시작 · 느린 단계"])  # already printed
            now[0] += 12.5
            return "ok"
        self.assertEqual(log.run("느린 단계", slow), ("ok", None))
        self.assertEqual(lines[1], "[+  12.5s] 종료 · 느린 단계 · 12.5s · 완료")
        value, failure = log.run("실패 단계", lambda: (_ for _ in ()).throw(ConnectTimeout("x")))
        self.assertEqual((value, failure), (None, "NETWORK_TIMEOUT(ConnectTimeout)"))
        self.assertIn("종료 · 실패 단계 · 0.0s · 실패 · NETWORK_TIMEOUT(ConnectTimeout)", lines[-1])
        self.assertEqual([step[0] for step in log.steps], ["느린 단계", "실패 단계"])

    def test_default_output_is_flushed(self):
        with patch("builtins.print") as out:
            micro.CheckLog().out("x")
        self.assertEqual(out.call_args.kwargs, {"flush": True})

    def test_ocids_are_masked(self):
        self.assertEqual(micro.masked("id ocid1.instance.oc1.ap-osaka-1.anvwmicro0000001 x"),
                         "id …000001 x")


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.lines, self.items = [], []
        self.log = micro.CheckLog(out=self.lines.append)

    def test_memory_report_reads_host_and_cgroup_and_flags_shortage(self):
        text, ok = micro.memory_report()
        self.assertRegex(text, r"가용 \d+ MB / 전체 \d+ MB · 스왑 여유 \d+ MB")
        self.assertTrue(ok)
        text, ok = micro.memory_report(low_mb=10 ** 9)
        self.assertFalse(ok)
        self.assertIn("메모리 부족", text)
        micro.probe_memory(self.log, self.items, retry.REGION)
        self.assertEqual(self.items[0][0], "메모리")

    def test_oom_kill_in_the_units_cgroup_is_reported(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            group = Path(tmp)
            (group / "memory.current").write_text("367001600\n")
            (group / "memory.max").write_text("419430400\n")
            (group / "memory.events").write_text("low 0\nhigh 0\nmax 41\noom 1\noom_kill 1\n")
            with patch.object(micro, "cgroup_dir", return_value=group):
                text, ok = micro.memory_report()
        self.assertIn("이 서비스 350 MB / 한도 400 MB · OOM 종료 1회 · 메모리 부족", text)
        self.assertFalse(ok)

    def test_identity_endpoint_blocked_for_the_service_account(self):
        with patch.object(retry, "open_request", side_effect=ConnectionResetError()):
            micro.probe_identity(self.log, self.items, retry.REGION)
        self.assertEqual(self.items, [("메타데이터 인증서 접근", "NETWORK_ERROR(ConnectionResetError)", False)])
        self.items.clear()
        body = io.BytesIO(b"-----BEGIN CERTIFICATE-----\nMIIsecret\n")
        with patch.object(retry, "open_request", return_value=NS(
                __enter__=lambda self=None: body, __exit__=lambda *a: False)) as opened:
            opened.return_value = Mock(__enter__=Mock(return_value=body), __exit__=Mock(return_value=False))
            micro.probe_identity(self.log, self.items, retry.REGION)
        self.assertEqual(self.items, [("메타데이터 인증서 접근", "38 bytes", True)])
        self.assertNotIn("MIIsecret", "\n".join(self.lines))  # the certificate is never printed

    def test_dns_and_tcp_failures_are_separate_items(self):
        def resolve(host, timeout=5):
            if host.startswith("auth."):
                raise TimeoutError("dns")
            return ["192.0.2.1"]

        def connect(host, timeout=5):
            if host.startswith("iaas."):
                raise ConnectionRefusedError()
            return True
        with patch.object(micro, "resolve", resolve), patch.object(micro, "connect", connect):
            micro.probe_network(self.log, self.items, retry.REGION)
        got = {name: (value, ok) for name, value, ok in self.items}
        region = retry.REGION
        self.assertEqual(got[f"DNS · auth.{region}.oraclecloud.com"], ("NETWORK_TIMEOUT(TimeoutError)", False))
        self.assertNotIn(f"TCP 443 · auth.{region}.oraclecloud.com", got)
        self.assertEqual(got[f"TCP 443 · resourcemanager.{region}.oraclecloud.com"], ("PASS", True))
        self.assertEqual(got[f"TCP 443 · iaas.{region}.oraclecloud.com"],
                         ("NETWORK_ERROR(ConnectionRefusedError)", False))

    def test_dns_lookup_cannot_hang(self):
        import socket

        with patch.object(socket, "getaddrinfo", side_effect=lambda *a: time.sleep(5)):
            started = time.monotonic()
            with self.assertRaises(TimeoutError):
                micro.resolve("example.invalid", timeout=0.2)
        self.assertLess(time.monotonic() - started, 2)


class CheckCommandTests(MicroCase):
    def run_check(self, api=None, probes=(), factory=None, limit=None):
        api = api or base.read_only_api()
        api.reviewed_archive = lambda target: None
        factory = factory or Mock(return_value=api)
        extra = {} if limit is None else {"limit": limit}
        with patch.object(retry, "OCI", factory), patch.object(micro, "HOST_PROBES", probes), \
                patch.object(micro, "instance_metadata", return_value=METADATA), \
                patch("builtins.print", lambda *a, **k: self.output.write(" ".join(map(str, a)) + "\n")):
            code = micro.command_check(self.env, self.paths, **extra)
        return code, self.output.getvalue()

    def test_every_step_reports_start_end_and_duration(self):
        code, text = self.run_check()
        self.assertEqual(code, 0, text)
        for name in ("로컬 설정·상태", "인스턴스 메타데이터", "OCI 인증 정보와 서명 키",
                     "Stack·홈 리전·AD·구획·인스턴스 조회"):
            self.assertRegex(text, rf"\[\+ +\d+\.\ds\] 시작 · {name}\n")
            self.assertRegex(text, rf"\[\+ +\d+\.\ds\] 종료 · {name} · \d+\.\ds · ")
        self.assertLess(text.index("시작 · OCI 인증 정보와 서명 키"), text.index("### 결과"))
        self.assertIn("가장 오래 걸린 단계", text)
        self.assertIn("전체 소요", text)
        self.assertTrue(text.rstrip().endswith("CHECK_PASSED"))
        self.assertNotIn("ocid1.instance", text)

    def test_auth_failure_names_the_cause(self):
        factory = Mock(side_effect=retry.AuthUnavailable("AUTH(HTTP 401 NotAuthenticated)"))
        code, text = self.run_check(factory=factory)
        self.assertEqual(code, 1)
        self.assertIn("실패 · OCI 인증 정보와 서명 키 · AUTH_UNAVAILABLE · "
                      "AUTH_INIT(AUTH(HTTP 401 NotAuthenticated))", text)
        factory = Mock(side_effect=retry.AuthUnavailable("NETWORK_TIMEOUT(ConnectTimeout)"))
        self.output.truncate(0)
        code, text = self.run_check(factory=factory)
        self.assertIn("AUTH_INIT(NETWORK_TIMEOUT(ConnectTimeout))", text)

    def test_iam_not_propagated_is_a_permission_failure_not_a_network_one(self):
        api = base.read_only_api()
        api.rm.get_stack.side_effect = base.FakeServiceError(404, "NotAuthorizedOrNotFound")
        code, text = self.run_check(api)
        self.assertEqual(code, 1)
        self.assertIn("PERMISSION_ERROR · PERMISSION(HTTP 404 NotAuthorizedOrNotFound)", text)

    def test_whole_check_stops_at_the_time_limit_and_names_the_stuck_step(self):
        def stuck(log, items, region):
            log.begin("멈춘 단계")
            threading.Event().wait(30)  # time.sleep is patched in MicroCase
        started = time.monotonic()
        code, text = self.run_check(probes=(stuck,), limit=1)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(code, 1)
        self.assertIn("시간 제한 1초 초과 · 진행 중이던 단계 · 멈춘 단계", text)
        self.assertIn("실패 · 전체 실행 시간 · TIME_LIMIT · 멈춘 단계 · 멈춘 단계", text)
        self.assertTrue(text.rstrip().endswith("CHECK_FAILED"))
        self.assertIn("통과 · 상태 파일", text)  # what was done before is still reported

    def test_time_limit_passes_through_the_shared_step_handler(self):
        api = base.read_only_api()
        api.rm.get_stack.side_effect = lambda *a, **k: threading.Event().wait(30)
        code, text = self.run_check(api, limit=1)
        self.assertEqual(code, 1)
        self.assertIn("TIME_LIMIT · 멈춘 단계 · Stack·홈 리전·AD·구획·인스턴스 조회", text)
        api.rm.create_job.assert_not_called()

    def test_limit_is_below_the_units_own_timeout(self):
        unit = (ROOT / "deploy/oci-retry-check.service").read_text()
        self.assertIn("TimeoutStartSec=5min", unit)
        self.assertLess(micro.CHECK_LIMIT_SECONDS, 300)


class CleanupVerdictTests(unittest.TestCase):
    """Each cleanup item is judged on its own evidence."""

    def finish(self, micro_fake, **kwargs):
        d, requests, dep, micro_fake, instance = resume_run(micro=micro_fake, **kwargs)
        with patch.object(deploy.Deploy, "billing", lambda self: None):
            code = dep.run(NOW)
        return d, dep, micro_fake, instance, code, dry.text(d)

    def test_all_confirmed(self):
        d, dep, fake, instance, code, report = self.finish(FakeMicro(check_failures=0, resume=True))
        self.assertEqual(code, 0, report)
        for line in ("1 메타데이터 키 제거 · 확인(OCI API로 다시 읽음)",
                     "2 서버 키 파일의 일회용 키 · 확인(마지막 SSH 세션 안에서 0개 확인)",
                     "3 마지막 SSH 세션 · 종료",
                     "4 같은 키로 새 접속 · 거부 확인(sshd가 키를 거부)"):
            self.assertIn(line, report)
        # removal and count happen in one session; the reconnect comes after it
        last = [c for c in fake.commands if "ONE_TIME_KEYS=" in c or c == "true"]
        self.assertEqual([("ONE_TIME_KEYS=" in c) for c in last[-2:]], [True, False])
        self.assertEqual(dep.failures, [])

    def test_no_server_evidence_is_not_a_pass_even_when_the_login_is_refused(self):
        fake = FakeMicro(check_failures=0, resume=True)
        fake.keysync_broken = True  # the count never comes back
        d, dep, fake, instance, code, report = self.finish(fake)
        self.assertEqual(code, 1)
        self.assertIn("2 서버 키 파일의 일회용 키 · 미확인", report)
        self.assertIn("4 같은 키로 새 접속 · 거부 확인", report)
        self.assertIn("일회용 키 회수를 모두 확인하지 못했습니다", report)

    def test_key_still_working_is_a_failure(self):
        fake = FakeMicro(check_failures=0, resume=True)
        original = fake.run

        def run(command, stdin=None, timeout=600):
            if "ONE_TIME_KEYS=" in command:
                fake.commands.append(command)
                return 0, b"ONE_TIME_KEYS=1\n"  # the server still lists the key
            return original(command, stdin, timeout)
        fake.run = run
        d, dep, fake, instance, code, report = self.finish(fake)
        self.assertEqual(code, 1)
        self.assertIn("2 서버 키 파일의 일회용 키 · 실패", report)
        self.assertIn("4 같은 키로 새 접속 · 실패 · 아직 접속됨", report)
        self.assertEqual(sum("ONE_TIME_KEYS=" in c for c in fake.commands), 3)  # bounded retries

    def test_metadata_not_cleared_asks_for_manual_revocation(self):
        fake = FakeMicro(check_failures=0, resume=True)
        d, requests, dep, fake, instance = resume_run(micro=fake)
        dep.clear_metadata_key = lambda instance_id: False
        with patch.object(deploy.Deploy, "billing", lambda self: None):
            self.assertEqual(dep.run(NOW), 1)
        report = dry.text(d)
        self.assertIn("1 메타데이터 키 제거 · 실패", report)
        self.assertIn("mode=revoke-key로 회수 필요", report)

    def test_failed_check_logs_every_attempt(self):
        fake = FakeMicro(check_failures=99, resume=True)
        d, requests, dep, fake, instance = resume_run(micro=fake)
        with self.assertRaises(deploy.Stop):
            dep.run(NOW)
        report = dry.text(d)
        for attempt in (1, 2, 3):
            self.assertIn(f"check 실행 {attempt}/3 · exit 1", report)
            self.assertIn(f"check 실행 {attempt} 출력", report)
        self.assertIn("CHECK_FAILED", report)


def installed():
    """Our Micro with its dynamic group and policy already registered."""
    d = dry.fake()
    instance = oci_fakes(d, existing=True)
    d.identity.list_policies.return_value = dry.page(NS(
        name=deploy.POLICY_NAME, statements=deploy.policy_statements(dry.STACK)))
    d.oci.identity_domains.IdentityDomainsClient.return_value.list_dynamic_resource_groups \
        .return_value.data = NS(resources=[NS(matching_rule=f"ALL {{instance.id = '{MICRO}'}}")])
    d.plan_kind = "verify"
    return d, instance


class VerifyPlanTests(unittest.TestCase):
    def prepared(self):
        import oci

        d, instance = installed()
        code, digest = d.dry_run()
        self.assertEqual(code, 0, dry.text(d))
        domains = d.oci.identity_domains.IdentityDomainsClient
        d.oci = NS(core=oci.core, identity=oci.identity, util=oci.util,
                   identity_domains=NS(models=oci.identity_domains.models,
                                       IdentityDomainsClient=domains))
        return d, d.requests(), digest, instance

    def test_plan_is_check_only_and_has_its_own_hash(self):
        d, requests, digest, _ = self.prepared()
        self.assertEqual(requests["mode"], "verify")
        for absent in ("launch_instance", "recover", "dynamic_group", "policy"):
            self.assertNotIn(absent, requests)
        self.assertEqual(set(requests["micro_config"]), {"release"})
        self.assertIn("verify · 기존 Micro", dry.text(d))
        self.assertIn("재부팅·IAM 쓰기·LaunchInstance 없음", dry.text(d))
        resume, _ = installed()
        resume.plan_kind = None
        self.assertNotEqual(resume.dry_run()[1], digest)

    def test_needs_an_installed_micro_with_its_iam(self):
        d = dry.fake()
        d.plan_kind = "verify"
        self.assertEqual(d.dry_run(), (1, None))
        self.assertIn("verify 계획은 설치된 Micro와 등록된 Dynamic Group·Policy가 있어야", dry.text(d))
        d = dry.fake()
        oci_fakes(d, existing=True)  # Micro but no IAM yet
        d.plan_kind = "verify"
        self.assertEqual(d.dry_run(), (1, None))

    def test_allowlist_has_no_launch_reboot_or_iam_write(self):
        import oci

        d, requests, digest, _ = self.prepared()
        key = FakeKey().public
        allowed = deploy.step_b_allowlist(oci, requests, key, {MICRO})
        self.assertEqual(set(allowed), {"update_instance", "capture_console_history",
                                        "delete_console_history"})
        sent = Mock(return_value=NS(data=NS(id="ok")))
        patcher = patch.object(oci.base_client.BaseClient, "call_api",
                               lambda client, *a, **k: sent(*a, **k))
        patcher.start()
        self.addCleanup(patcher.stop)
        deploy.write_guard(oci, allowed)
        signer = Mock(spec=oci.auth.signers.SecurityTokenSigner)
        options = {"signer": signer, "retry_strategy": oci.retry.NoneRetryStrategy()}
        compute = oci.core.ComputeClient({"region": retry.REGION}, **options)
        identity = oci.identity.IdentityClient({"region": retry.REGION}, **options)
        for write in (
                lambda: compute.instance_action(MICRO, "SOFTRESET"),
                lambda: compute.launch_instance(oci.core.models.LaunchInstanceDetails(shape="x")),
                lambda: compute.terminate_instance(MICRO),
                lambda: identity.create_policy(oci.identity.models.CreatePolicyDetails(
                    compartment_id=dry.TENANCY, name=deploy.POLICY_NAME, description="d",
                    statements=deploy.policy_statements(dry.STACK))),
                lambda: identity.delete_policy("p")):
            with self.assertRaises(probe.ReadOnlyViolation):
                write()
        sent.assert_not_called()

    def test_run_updates_the_program_and_checks_without_touching_settings_or_iam(self):
        d, requests, digest, instance = self.prepared()
        fake = FakeMicro(check_failures=0, resume=True)
        fake.source = instance
        dep = deploy.Deployment(d, requests, digest, FakeKey(), remote=fake,
                                sleep=lambda seconds: None, clock=lambda: NOW)
        with patch.object(deploy.Deploy, "billing", lambda self: None):
            self.assertEqual(dep.run(NOW), 0, dry.text(d))
        diagnostics = {command for _, command, _ in dx.DIAGNOSTICS}
        commands = "\n".join(c for c in fake.commands if c not in diagnostics)
        self.assertIn("deploy/install.sh", commands)
        self.assertIn("oci-retryctl check", commands)
        self.assertIn("oci-retryctl security", commands)
        for absent in ("/etc/oci-retry/env", "target.json", "oci-retryctl approve",
                       "cloud-init status", "dpkg", "unattended-upgrades"):
            self.assertNotIn(absent, commands)
        self.assertEqual(fake.files, {})
        d.compute.instance_action.assert_not_called()
        d.compute.launch_instance.assert_not_called()
        d.identity.create_policy.assert_not_called()
        d.oci.identity_domains.IdentityDomainsClient.return_value.create_dynamic_resource_group \
            .assert_not_called()
        self.assertTrue(fake.revoked)
        self.assertNotIn(deploy.KEY_METADATA, instance.metadata)

    def test_blocked_console_never_reboots_in_verify(self):
        d, requests, digest, instance = self.prepared()
        instance.time_created = NOW - timedelta(hours=3)
        d.console.contents[:] = [b"Cloud-init v. 25.1 running 'modules:final' at x\n"]
        fake = FakeMicro(resume=True)
        fake.source = instance
        dep = deploy.Deployment(d, requests, digest, FakeKey(), remote=fake,
                                sleep=lambda seconds: None, clock=lambda: NOW)
        with self.assertRaises(deploy.Stop):
            dep.run(NOW)
        d.compute.instance_action.assert_not_called()
        self.assertEqual(d.compute.capture_console_history.call_count,
                         len(requests["console"]["waits_s"]))

    def test_request_mode_must_match_the_plan(self):
        import oci

        d, _ = installed()
        _, digest = d.dry_run()
        fresh, _ = installed()
        fresh.plan_kind = None
        with patch.object(deploy, "Deploy", return_value=fresh), \
                patch.object(retry, "auth_config", return_value=({}, None)), \
                patch.object(deploy, "write_guard"), \
                patch.object(deploy, "OneTimeKey", return_value=FakeKey()) as keys, \
                patch.object(deploy.Deployment, "run", return_value=0) as run:
            code, lines = deploy.run_apply(oci, {}, NOW, digest, "", mode="verify")
        self.assertEqual(code, 0, "\n".join(lines))  # run_apply selects the verify plan itself
        run.assert_called_once()
        other, _ = installed()
        with patch.object(deploy, "Deploy", return_value=other), \
                patch.object(retry, "auth_config", return_value=({}, None)), \
                patch.object(deploy, "write_guard"), \
                patch.object(deploy.Deployment, "run", return_value=0) as run:
            code, lines = deploy.run_apply(oci, {}, NOW, digest, "", mode="resume")
        self.assertEqual(code, 1)
        run.assert_not_called()

    def test_dry_run_request_selects_the_plan(self):
        import tempfile

        with tempfile.NamedTemporaryFile("w", suffix="request") as handle:
            handle.write("mode=dry-run\nplan=verify\napproved=free text is ignored\n")
            handle.flush()
            self.assertEqual(deploy.read_request(handle.name), {"mode": "dry-run", "plan": "verify"})


if __name__ == "__main__":
    unittest.main()
