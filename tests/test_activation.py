"""Telegram setup with a receipt code, and the activation-only plan.

Activation turns the 20 minute retry timer on. It happens only after every gate has passed,
it starts no Plan or Apply itself, and it is undone when the result cannot be confirmed.
"""

import contextlib
import io
import json
import re
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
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
from test_check_diagnostics import installed  # noqa: E402
from test_oci_deploy_step_b import MICRO, NOW, FakeKey, FakeMicro  # noqa: E402

TOKEN = "123456789:AAH" + "s" * 32
CHAT = "987654321"
CODE = re.compile(r"확인 코드 (\d{6})")


class TelegramCommandTests(unittest.TestCase):
    """The shipped commands against a temporary /etc/oci-retry."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Path(self.tmp.name)
        (self.config / "env").write_text(
            "# keep me\nOCI_STACK_ID=ocid1.ormstack.oc1.ap-osaka-1.keep\nTELEGRAM_BOT_TOKEN=\n"
            "TELEGRAM_CHAT_ID=\nOCI_RETRY_MIN_FREE_MB=50\n")
        self.paths = micro.Paths({"OCI_RETRY_CONFIG_DIR": str(self.config)})
        self.messages, self.deliver = [], True

    def call(self, name, stdin=None):
        def capture(request, timeout):
            if not self.deliver:
                raise OSError("down")
            self.messages.append(json.loads(request.data))
            return contextlib.nullcontext()
        out = io.StringIO()
        function = getattr(micro, micro.COMMANDS[name])
        arguments = ({}, self.paths) + ((io.StringIO(stdin),) if stdin is not None else ())
        with contextlib.redirect_stdout(out), patch.object(retry, "open_request", capture):
            code = function(*arguments)
        return code, out.getvalue()

    def configured(self):
        self.assertEqual(self.call("telegram-set", f"{TOKEN}\n{CHAT}\n")[0], 0)

    def test_set_writes_only_the_two_values_and_prints_neither(self):
        code, output = self.call("telegram-set", f"{TOKEN}\n{CHAT}\n")
        self.assertEqual(code, 0)
        self.assertNotIn(TOKEN, output)
        self.assertNotIn(CHAT, output)
        text = (self.config / "env").read_text()
        self.assertEqual(text, "# keep me\nOCI_STACK_ID=ocid1.ormstack.oc1.ap-osaka-1.keep\n"
                               f"OCI_RETRY_MIN_FREE_MB=50\nTELEGRAM_BOT_TOKEN={TOKEN}\n"
                               f"TELEGRAM_CHAT_ID={CHAT}\n")
        self.assertEqual(stat.S_IMODE((self.config / "env").stat().st_mode), 0o600)

    def test_set_refuses_malformed_input_and_changes_nothing(self):
        before = (self.config / "env").read_text()
        for bad in ("", TOKEN, f"{TOKEN}\n{CHAT}\nextra\n", f"not-a-token\n{CHAT}\n",
                    f"{TOKEN}\nchat\n", f"{TOKEN} x\n{CHAT}\n", f"{TOKEN}\n{CHAT};rm -rf /\n"):
            code, output = self.call("telegram-set", bad)
            self.assertEqual(code, 2, bad)
            self.assertNotIn(TOKEN, output)
        self.assertEqual((self.config / "env").read_text(), before)

    def test_test_message_carries_a_code_that_is_stored_only_as_a_hash(self):
        self.assertEqual(self.call("telegram-test")[1].strip(), "TELEGRAM_NOT_CONFIGURED")
        self.configured()
        code, output = self.call("telegram-test")
        self.assertEqual(code, 0, output)
        self.assertEqual(len(self.messages), 1)
        self.assertEqual(self.messages[0]["chat_id"], CHAT)
        sent = CODE.search(self.messages[0]["text"]).group(1)
        self.assertNotIn(sent, output)
        record = (self.config / "telegram-test.json").read_text()
        self.assertNotIn(sent, record)
        self.assertEqual(stat.S_IMODE((self.config / "telegram-test.json").stat().st_mode), 0o600)
        self.assertEqual(self.call("telegram-status")[1].split(" · ")[0], "TELEGRAM_NOT_VERIFIED")

    def test_failed_delivery_leaves_no_record(self):
        self.configured()
        self.deliver = False
        code, output = self.call("telegram-test")
        self.assertEqual((code, output.splitlines()[-1].split(" · ")[0]), (1, "TELEGRAM_TEST_FAILED"))
        self.assertFalse((self.config / "telegram-test.json").exists())

    def test_only_the_received_code_verifies(self):
        self.configured()
        self.assertEqual(self.call("telegram-verify", "123456\n")[1].split(" · ")[0],
                         "TELEGRAM_TEST_MISSING")
        self.call("telegram-test")
        sent = CODE.search(self.messages[0]["text"]).group(1)
        wrong = f"{(int(sent) + 1) % 10 ** 6:06d}"
        code, output = self.call("telegram-verify", wrong + "\n")
        self.assertEqual((code, output.strip()), (1, "TELEGRAM_CODE_MISMATCH · 1/3"))
        code, output = self.call("telegram-verify", sent + "\n")
        self.assertEqual(code, 0, output)
        self.assertTrue(output.startswith("TELEGRAM_VERIFIED · "))
        self.assertEqual(self.call("telegram-status")[0], 0)
        self.assertFalse((self.config / "telegram-test.json").exists())  # one use only

    def test_three_wrong_codes_need_a_new_test(self):
        self.configured()
        self.call("telegram-test")
        sent = CODE.search(self.messages[0]["text"]).group(1)
        wrong = f"{(int(sent) + 1) % 10 ** 6:06d}"
        for _ in range(3):
            self.assertEqual(self.call("telegram-verify", wrong + "\n")[0], 1)
        code, output = self.call("telegram-verify", sent + "\n")
        self.assertEqual((code, output.split(" · ")[0]), (1, "TELEGRAM_TEST_EXPIRED"))
        self.assertEqual(self.call("telegram-status")[0], 1)

    def test_changing_the_settings_voids_the_verification(self):
        self.configured()
        self.call("telegram-test")
        sent = CODE.search(self.messages[0]["text"]).group(1)
        self.assertEqual(self.call("telegram-verify", sent + "\n")[0], 0)
        self.assertEqual(self.call("telegram-set", f"{TOKEN[:-1]}t\n{CHAT}\n")[0], 0)
        self.assertEqual(self.call("telegram-status")[1].split(" · ")[0], "TELEGRAM_NOT_VERIFIED")

    def test_formats_match_between_server_and_runner(self):
        self.assertEqual(micro.TOKEN_RE.pattern, deploy.TOKEN_RE.pattern)
        self.assertEqual(micro.CHAT_RE.pattern, deploy.CHAT_RE.pattern)

    def test_ctl_runs_them_as_root_without_arguments_for_values(self):
        ctl = (ROOT / "deploy/oci-retryctl").read_text()
        block = ctl.split("telegram-set|telegram-test|telegram-verify|telegram-status|stall-test)", 1)[1] \
            .split(";;", 1)[0]
        self.assertIn('env -i PATH="$SAFE_PATH" "$PY" -I -B "$APP" "$command"', block)
        self.assertNotIn("$@", block)  # nothing from the command line reaches the program


def prepared(kind):
    import oci

    d, instance = installed()
    d.plan_kind = kind
    code, digest = d.dry_run()
    assert code == 0, dry.text(d)
    domains = d.oci.identity_domains.IdentityDomainsClient
    d.oci = NS(core=oci.core, identity=oci.identity, util=oci.util,
               identity_domains=NS(models=oci.identity_domains.models, IdentityDomainsClient=domains))
    return d, d.requests(), digest, instance


def deployment(kind, fake=None, options=None, clock=None):
    d, requests, digest, instance = prepared(kind)
    fake = fake or FakeMicro(check_failures=0, resume=True)
    fake.source = instance
    waits = []
    dep = deploy.Deployment(d, requests, digest, FakeKey(), remote=fake, sleep=waits.append,
                            clock=clock or (lambda: NOW + timedelta(minutes=5)), options=options)
    return d, dep, fake, instance, waits


def run(dep):
    error = None
    try:
        with patch.object(deploy.Deploy, "billing", lambda self: None):
            dep.run(NOW)
    except deploy.Stop as stop:
        error = stop
    return error


def verified(fake):
    """A Micro whose Telegram test has been sent; returns the code the user would read."""
    fake.telegram("telegram-set", f"{TOKEN}\n{CHAT}\n".encode())
    fake.telegram("telegram-test", None)
    return CODE.search(fake.telegram_messages[-1]).group(1)


class PlanTests(unittest.TestCase):
    def test_three_plans_three_hashes_same_narrow_allowlist(self):
        import oci

        digests, allowlists = {}, {}
        for kind in ("verify", "telegram-test", "activate"):
            d, requests, digest, _ = prepared(kind)
            self.assertEqual(requests["mode"], kind)
            for absent in ("launch_instance", "recover", "dynamic_group", "policy"):
                self.assertNotIn(absent, requests)
            digests[kind] = digest
            allowlists[kind] = set(deploy.step_b_allowlist(oci, requests, FakeKey().public, {MICRO}))
        self.assertEqual(len(set(digests.values())), 3)
        for allowed in allowlists.values():
            self.assertEqual(allowed, {"update_instance", "capture_console_history",
                                       "delete_console_history"})

    def test_activation_plan_states_what_it_does(self):
        d, requests, digest, _ = prepared("activate")
        activation = requests["activation"]
        self.assertFalse(activation["starts_plan_or_apply"])
        self.assertEqual(activation["rollback"], "oci-retryctl disable")
        self.assertEqual(len(activation["gates"]), 16)
        self.assertEqual(requests["steps"][-8:], [
            "host_hardening", "gates", "telegram_verify", "enable_pending", "check_pending",
            "confirm", "check_active", "revoke_key"])
        self.assertFalse(activation["pending_calls_oci"])
        self.assertTrue(activation["confirm_is_sent_once"])
        self.assertEqual(activation["states"], ["DISABLED", "PENDING_ACTIVATION", "ACTIVE", "HALTED"])
        self.assertIn("activate · 기존 Micro", dry.text(d))
        self.assertIn("이 실행은 Plan·Apply를 시작하지 않음", dry.text(d))

    def test_plans_need_an_installed_micro_and_refuse_unknown_kinds(self):
        for kind in ("telegram-test", "activate"):
            d = dry.fake()
            d.plan_kind = kind
            self.assertEqual(d.dry_run(), (1, None))
        d, _ = installed()
        d.plan_kind = "anything"
        self.assertEqual(d.dry_run(), (1, None))
        self.assertIn("알 수 없는 계획", dry.text(d))

    def test_no_write_to_oci_beyond_key_and_console(self):
        import oci

        d, requests, digest, _ = prepared("activate")
        sent = Mock(return_value=NS(data=NS(id="ok")))
        patcher = patch.object(oci.base_client.BaseClient, "call_api",
                               lambda client, *a, **k: sent(*a, **k))
        patcher.start()
        self.addCleanup(patcher.stop)
        deploy.write_guard(oci, deploy.step_b_allowlist(oci, requests, FakeKey().public, {MICRO}))
        signer = Mock(spec=oci.auth.signers.SecurityTokenSigner)
        options = {"signer": signer, "retry_strategy": oci.retry.NoneRetryStrategy()}
        compute = oci.core.ComputeClient({"region": retry.REGION}, **options)
        rm = oci.resource_manager.ResourceManagerClient({"region": retry.REGION}, **options)
        for write in (
                lambda: rm.create_job(oci.resource_manager.models.CreateJobDetails(stack_id="s")),
                lambda: compute.instance_action(MICRO, "SOFTRESET"),
                lambda: compute.launch_instance(oci.core.models.LaunchInstanceDetails(shape="x")),
                lambda: compute.terminate_instance(MICRO)):
            with self.assertRaises(probe.ReadOnlyViolation):
                write()
        sent.assert_not_called()


class TelegramTestRunTests(unittest.TestCase):
    OPTIONS = {"telegram_token": TOKEN, "telegram_chat": CHAT}

    def test_values_travel_only_on_stdin_and_one_message_is_sent(self):
        d, dep, fake, instance, waits = deployment("telegram-test", options=self.OPTIONS)
        seen = []
        original = fake.run

        def run_(command, stdin=None, timeout=600):
            seen.append((command, stdin))
            return original(command, stdin, timeout)
        fake.run = run_
        self.assertIsNone(run(dep), dry.text(d)[-1500:])
        report = dry.text(d)
        for secret in (TOKEN, CHAT):
            self.assertNotIn(secret, report)
            self.assertFalse(any(secret in command for command, _ in seen))
        stdin = dict(seen)["sudo -n oci-retryctl telegram-set"]
        self.assertEqual(stdin, f"{TOKEN}\n{CHAT}\n".encode())
        self.assertEqual(len(fake.telegram_messages), 1)
        self.assertNotIn(CODE.search(fake.telegram_messages[0]).group(1), report)
        self.assertIn("시험 메시지 1건 전송", report)
        self.assertIn(f"TELEGRAM_BOT_TOKEN={TOKEN}", (fake.config / "env").read_text())
        order = [command for command, _ in seen if "oci-retryctl" in command]
        self.assertLess(order.index("sudo -n oci-retryctl check"),
                        order.index("sudo -n oci-retryctl telegram-set"))
        self.assertTrue(fake.revoked)
        self.assertNotIn(deploy.KEY_METADATA, instance.metadata)
        self.assertEqual(fake.timer, "disabled")  # never activates

    def test_missing_or_malformed_secrets_stop_before_anything_is_sent(self):
        for options in ({}, {"telegram_token": "set", "telegram_chat": "set"},
                        {"telegram_token": TOKEN, "telegram_chat": ""}):
            d, dep, fake, instance, waits = deployment("telegram-test", options=options)
            error = run(dep)
            self.assertIn("GitHub Secret", str(error))
            self.assertFalse(any("telegram" in c for c in fake.commands))
            self.assertEqual(fake.telegram_messages, [])

    def test_failed_check_or_delivery_stops(self):
        fake = FakeMicro(check_failures=99, resume=True, check_mode="silent")
        d, dep, fake, instance, waits = deployment("telegram-test", fake, self.OPTIONS)
        self.assertIn("check FAIL", str(run(dep)))
        self.assertFalse(any("telegram" in c for c in fake.commands))
        d, dep, fake, instance, waits = deployment("telegram-test", options=self.OPTIONS)
        fake.telegram_ok = False
        self.assertIn("시험 메시지 전송을 확인하지 못했습니다", str(run(dep)))


class ActivationTests(unittest.TestCase):
    def ready(self, **kwargs):
        d, dep, fake, instance, waits = deployment("activate", **kwargs)
        code = verified(fake)
        dep.options = dict(dep.options, telegram_code=code)
        return d, dep, fake, instance, waits

    def test_all_gates_pass_then_the_timer_is_enabled_once(self):
        d, dep, fake, instance, waits = self.ready()
        self.assertIsNone(run(dep), dry.text(d)[-2500:])
        report = dry.text(d)
        self.assertEqual(report.count("- 조건 · "), 16)
        self.assertNotIn("미충족", report)
        commands = [c for c in fake.commands if "oci-retryctl" in c or "oci-retry." in c]
        enable = "sudo -n oci-retryctl enable --github-disabled"
        confirm = "sudo -n oci-retryctl confirm-activation"
        self.assertEqual((commands.count(enable), commands.count(confirm)), (1, 1))
        self.assertLess(commands.index(enable), commands.index(confirm))
        self.assertEqual(fake.activation_state(), "ACTIVE")
        self.assertIn("미확정 상태 · 상태 PENDING_ACTIVATION · 타이머 active", report)
        self.assertIn("확정 후 상태 · 상태 ACTIVE · 타이머 enabled/active", report)
        for earlier in ("sudo -n oci-retryctl check", "sudo -n oci-retryctl security",
                        "sudo -n oci-retryctl status", "sudo -n oci-retryctl telegram-verify",
                        "sudo -n oci-retryctl telegram-status"):
            self.assertLess(commands.index(earlier), commands.index(enable), earlier)
        self.assertEqual(fake.timer, "enabled")
        self.assertIn("자동 재시도 · ACTIVE 확정 · 첫 실행은 다음 :00/:20/:40(UTC) 경계", report)
        # this run never starts the retry service or a retry itself
        for command in fake.commands:
            self.assertNotRegex(command, r"start oci-retry\.service|micro_retry\.py run|"
                                         r"oci-retryctl (heartbeat|clear-halt|approve)")
        self.assertNotIn("sudo -n oci-retryctl disable", fake.commands)
        self.assertTrue(fake.revoked)
        self.assertNotIn(deploy.KEY_METADATA, instance.metadata)
        self.assertIn("4 같은 키로 새 접속 · 거부 확인", report)

    def blocked(self, change, word, **kwargs):
        d, dep, fake, instance, waits = self.ready(**kwargs)
        change(d, dep, fake)
        error = run(dep)
        self.assertIsNotNone(error, word)
        self.assertIn(word, str(error) + dry.text(d))
        self.assertNotIn("sudo -n oci-retryctl enable --github-disabled", fake.commands)
        self.assertEqual(fake.timer, "disabled")
        self.assertTrue(fake.revoked)  # the key is cleaned up whatever the gates said
        return dry.text(d)

    def line(self, old, new=None):
        def change(d, dep, fake):
            fake.check_lines = [new if l == old else l for l in fake.check_lines if new or l != old]
        return change

    def test_each_check_gate_blocks_activation(self):
        self.blocked(self.line("- 정보 · 진행 중 Stack Job · 0건", "- 정보 · 진행 중 Stack Job · 1건"),
                     "진행 중 Resource Manager Job 0건")
        self.blocked(self.line("- 정보 · A1 인스턴스 존재 · 아니오", "- 정보 · A1 인스턴스 존재 · 예"),
                     "기존 A1·같은 이름 인스턴스 없음")
        self.blocked(self.line("- 정보 · 같은 이름 인스턴스 · 0개", "- 정보 · 같은 이름 인스턴스 · 1개"),
                     "기존 A1·같은 이름 인스턴스 없음")
        self.blocked(self.line("- 정보 · 승인 · 2026-11 · 등록", "- 정보 · 승인 · 2026-11 · 미등록"),
                     "2026-11 운영 승인 유효")
        self.blocked(self.line("- 통과 · 이번 달 승인 기준 OCI 무료 한도"), "2026-11 운영 승인 유효")
        self.blocked(self.line("- 정보 · 상태 · HALT · 없음", "- 정보 · 상태 · HALT · SUCCESS"),
                     "HALT·대기 요청 없음")
        self.blocked(self.line("- 정보 · 상태 · 대기 요청 · 없음", "- 정보 · 상태 · 대기 요청 · APPLY"),
                     "HALT·대기 요청 없음")
        self.blocked(self.line("- 정보 · 활성화 기록 · 없음",
                               "- 정보 · 활성화 기록 · 2026-11-26 12:00:00 UTC"), "아직 활성화되지 않음")

    def test_failed_check_security_or_status_blocks_activation(self):
        self.blocked(lambda d, dep, fake: None, "check FAIL",
                     fake=FakeMicro(check_failures=99, resume=True, check_mode="mode"))
        self.blocked(lambda d, dep, fake: None, "security FAIL",
                     fake=FakeMicro(check_failures=0, resume=True, imds="가능 · 노출"))

        # already ACTIVE: status reads fine, but activation needs DISABLED
        d, dep, fake, instance, waits = self.ready(
            fake=FakeMicro(check_failures=0, resume=True, timer="enabled"))
        error = run(dep)
        self.assertIn("활성화 상태 DISABLED", str(error))
        self.assertNotIn("sudo -n oci-retryctl enable --github-disabled", fake.commands)
        self.assertEqual(fake.activation_state(), "ACTIVE")  # left exactly as it was

    def test_github_retry_cost_and_key_expiry_gates(self):
        def github(d, dep, fake):
            d.env["OCI_RETRY_ENABLED"] = "true"
        self.blocked(github, "GitHub 기반 재시도 꺼짐")

        def cost(d, dep, fake):
            d.facts.pop("a1_hours")
        self.blocked(cost, "OCI 비용·무료 한도")

        def expiry(d, dep, fake):
            original = dep.harden

            def harden(remote):
                original(remote)
                dep.hardened = False
            dep.harden = harden
        self.blocked(expiry, "일회용 SSH 키 서버 만료")

    def test_telegram_must_be_verified_with_the_received_code(self):
        def wrong(d, dep, fake):
            dep.options["telegram_code"] = f"{(int(dep.options['telegram_code']) + 1) % 10 ** 6:06d}"
        report = self.blocked(wrong, "Telegram 수신 확인")
        self.assertIn("TELEGRAM_CODE_MISMATCH", report)

        def none(d, dep, fake):
            dep.options["telegram_code"] = ""
        self.blocked(none, "Telegram 수신 확인")
        d, dep, fake, instance, waits = deployment("activate")  # Telegram never set up
        self.assertIn("Telegram 수신 확인", str(run(dep)))
        self.assertEqual(fake.timer, "disabled")

    def test_already_verified_telegram_needs_no_code_again(self):
        d, dep, fake, instance, waits = self.ready()
        fake.telegram("telegram-verify", (dep.options["telegram_code"] + "\n").encode())
        dep.options["telegram_code"] = ""
        self.assertIsNone(run(dep), dry.text(d)[-1500:])
        self.assertEqual(fake.timer, "enabled")

    def test_pending_that_cannot_be_confirmed_is_rolled_back(self):
        d, dep, fake, instance, waits = self.ready()
        fake.enable_works = False  # the command returns but nothing is pending
        error = run(dep)
        self.assertIn("미확정 활성화를 확인하지 못해 되돌렸습니다", str(error))
        self.assertIn("sudo -n oci-retryctl disable", fake.commands)
        self.assertNotIn("sudo -n oci-retryctl confirm-activation", fake.commands)
        self.assertEqual((fake.timer_on, fake.activation_state()), (False, "DISABLED"))
        d, dep, fake, instance, waits = self.ready()
        fake.service_state = "activating"  # a retry run started while pending
        self.assertIsNotNone(run(dep))
        self.assertEqual((fake.timer_on, fake.activation_state()), (False, "DISABLED"))
        d, dep, fake, instance, waits = self.ready()
        fake.confirm = "fail"
        self.assertIn("활성화를 확정하지 못해 되돌렸습니다", str(run(dep)))
        self.assertEqual((fake.timer_on, fake.activation_state()), (False, "DISABLED"))

    def test_key_that_still_logs_in_after_activation_undoes_it(self):
        d, dep, fake, instance, waits = self.ready()
        original = fake.run

        def run_(command, stdin=None, timeout=600):
            if "ONE_TIME_KEYS=" in command:
                fake.commands.append(command)
                return 0, b"ONE_TIME_KEYS=1\n"
            return original(command, stdin, timeout)
        fake.run = run_
        with patch.object(deploy.Deploy, "billing", lambda self: None):
            self.assertEqual(dep.run(NOW), 1)
        self.assertIn("활성화 되돌림 · 일회용 키가 아직 접속됨", dry.text(d))
        self.assertEqual((fake.timer_on, fake.activation_state()), (False, "DISABLED"))

    def test_never_enabled_close_to_a_timer_boundary(self):
        at = datetime(2026, 11, 27, 3, 18, 30, tzinfo=timezone.utc)  # 90 s before :20
        d, dep, fake, instance, waits = self.ready(clock=lambda: at)
        self.assertIsNone(run(dep), dry.text(d)[-1500:])
        self.assertIn(90 + deploy.BOUNDARY_SETTLE_S, waits)
        self.assertIn("타이머 경계", dry.text(d))
        moment = datetime(2026, 11, 27, 3, 0, 0, tzinfo=timezone.utc)
        for seconds, expected in ((0, 0), (600, 0), (1019, 0), (1021, 179 + 75), (1199, 1 + 75)):
            self.assertEqual(deploy.boundary_wait(moment + timedelta(seconds=seconds)), expected)
        timer = (ROOT / "deploy/oci-retry.timer").read_text()
        self.assertIn("OnCalendar=*-*-* *:00/20:00", timer)   # the schedule the guard assumes
        self.assertIn("RandomizedDelaySec=60", timer)
        self.assertIn("Persistent=false", timer)              # enabling never fires a missed run
        self.assertGreaterEqual(deploy.BOUNDARY_SETTLE_S, 60)


class GateTests(unittest.TestCase):
    def test_gates_read_exact_result_lines(self):
        from test_oci_deploy_step_b import PASSING_CHECK_LINES

        gates = dx.check_gates("\n".join(PASSING_CHECK_LINES), "2026-11")
        self.assertEqual([ok for _, ok, _ in gates], [True] * 5)
        gates = dx.check_gates("\n".join(PASSING_CHECK_LINES), "2026-12")  # month changed
        self.assertEqual([name for name, ok, _ in gates if not ok], ["2026-12 운영 승인 유효"])
        self.assertEqual([ok for _, ok, _ in dx.check_gates("", "2026-11")], [False] * 5)
        self.assertEqual(len(dx.GATE_NAMES), 16)


class EntryPointTests(unittest.TestCase):
    def main(self, request, env=None):
        with tempfile.NamedTemporaryFile("w", suffix="request") as handle:
            handle.write(request)
            handle.flush()
            with patch("builtins.print") as out, patch.object(deploy, "run_apply",
                                                               return_value=(0, [])) as run_apply:
                code = deploy.main(["request", handle.name], env=env or {})
        return code, " ".join(str(c.args[0]) for c in out.call_args_list if c.args), run_apply

    def test_new_modes_need_an_approved_hash(self):
        for mode in ("telegram-test", "activate"):
            code, text, run_apply = self.main(f"mode={mode}\n")
            self.assertEqual(code, 2)
            self.assertIn("plan_sha256이 필요합니다", text)
            run_apply.assert_not_called()

    def test_receipt_code_comes_from_the_secret_never_from_the_request_file(self):
        digest = "a" * 64
        code, text, run_apply = self.main(f"mode=activate\nplan_sha256={digest}\ntelegram_code=123456\n")
        self.assertEqual(code, 2)
        self.assertIn("요청 파일에 적지 않습니다", text)
        run_apply.assert_not_called()
        code, text, run_apply = self.main(f"mode=activate\nplan_sha256={digest}\n",
                                          env={"OCI_DEPLOY_TELEGRAM_CODE": "123456"})
        self.assertEqual(run_apply.call_args.kwargs["options"]["telegram_code"], "123456")
        self.assertNotIn("123456", text)
        for bad in ("12345", "1234567", "12345a", " 123456"):
            code, text, run_apply = self.main(f"mode=activate\nplan_sha256={digest}\n",
                                              env={"OCI_DEPLOY_TELEGRAM_CODE": bad})
            self.assertEqual(run_apply.call_args.kwargs["options"]["telegram_code"], "")


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        import yaml

        self.steps = yaml.safe_load((ROOT / ".github/workflows/oci-deploy.yml").read_text())[
            "jobs"]["deploy"]["steps"]

    def test_telegram_values_reach_only_the_telegram_test_step(self):
        with_values = [s for s in self.steps if "OCI_DEPLOY_TELEGRAM_BOT_TOKEN" in (s.get("env") or {})]
        self.assertEqual(len(with_values), 1)
        step = with_values[0]
        self.assertIn("steps.request.outputs.mode == 'telegram-test'", step["if"])
        self.assertEqual(step["env"]["OCI_DEPLOY_TELEGRAM_BOT_TOKEN"], "${{ secrets.TELEGRAM_BOT_TOKEN }}")
        general = next(s for s in self.steps if str(s.get("name", "")).startswith("Deployment request"))
        self.assertIn("steps.request.outputs.mode != 'telegram-test'", general["if"])
        self.assertIn("steps.request.outputs.mode != 'activate'", general["if"])
        with_code = [s for s in self.steps if "OCI_DEPLOY_TELEGRAM_CODE" in (s.get("env") or {})]
        self.assertEqual(len(with_code), 1)
        self.assertIn("steps.request.outputs.mode == 'activate'", with_code[0]["if"])
        self.assertEqual(with_code[0]["env"]["OCI_DEPLOY_TELEGRAM_CODE"], "${{ secrets.TELEGRAM_CODE }}")
        self.assertNotIn("OCI_DEPLOY_TELEGRAM_BOT_TOKEN", with_code[0]["env"])
        self.assertNotIn("OCI_DEPLOY_TELEGRAM_CODE", step["env"])
        for value in general["env"].values():
            self.assertNotIn(value, ("${{ secrets.TELEGRAM_BOT_TOKEN }}",
                                     "${{ secrets.TELEGRAM_CHAT_ID }}"))
        self.assertEqual(general["env"]["TELEGRAM_BOT_TOKEN"],
                         "${{ secrets.TELEGRAM_BOT_TOKEN != '' && 'set' || '' }}")
        self.assertEqual(general["run"], step["run"])

    def test_mode_is_read_from_the_request_file_only(self):
        import subprocess

        reader = next(s for s in self.steps if s.get("id") == "request")
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / ".github/oci-deploy").mkdir(parents=True)
            for text, expected in (("mode=telegram-test\nplan_sha256=x\n", "telegram-test"),
                                   ("approved=x\n", "dry-run"), ("mode=activate \n", "activate"),
                                   ("mode=telegram-test;echo\n", "dry-run")):
                (Path(tmp) / ".github/oci-deploy/request").write_text(text)
                out = Path(tmp) / "out"
                out.write_text("")
                subprocess.run(["bash", "-e", "-c", reader["run"]], cwd=tmp, check=True,
                               env={"GITHUB_OUTPUT": str(out), "PATH": "/usr/bin:/bin"})
                self.assertEqual(out.read_text().strip(), f"mode={expected}", text)


class NetworkExposureTests(unittest.TestCase):
    def rule(self, protocol, source="0.0.0.0/0", low=None, high=None):
        ports = NS(destination_port_range=NS(min=low, max=high)) if low else None
        return NS(protocol=protocol, source=source, tcp_options=ports if protocol == "6" else None,
                  udp_options=ports if protocol == "17" else None)

    def test_rule_matching(self):
        allows = deploy.rule_allows
        self.assertTrue(allows(self.rule("all"), 111, "6"))
        self.assertTrue(allows(self.rule("6"), 111, "6"))            # no port range: every port
        self.assertTrue(allows(self.rule("6", low=100, high=200), 111, "6"))
        self.assertFalse(allows(self.rule("6", low=22, high=22), 111, "6"))
        self.assertFalse(allows(self.rule("6", low=111, high=111), 111, "17"))
        self.assertTrue(allows(self.rule("17", low=111, high=111), 111, "17"))
        self.assertFalse(allows(self.rule("1"), 111, "6"))           # ICMP

    def exposure(self, rules, nsg_rules=(), ipv6=None):
        d = dry.fake()
        instance = NS(id=MICRO, compartment_id=dry.TENANCY)
        d.compute.list_vnic_attachments.return_value = dry.page(NS(lifecycle_state="ATTACHED",
                                                                   vnic_id="v"))
        d.network.get_vnic.return_value = NS(data=NS(subnet_id="s", nsg_ids=["n"] if nsg_rules else [],
                                                     ipv6_addresses=[]))
        d.network.get_subnet.return_value = NS(data=NS(security_list_ids=["l"], ipv6_cidr_block=ipv6,
                                                       ipv6_cidr_blocks=[]))
        d.network.get_security_list.return_value = NS(data=NS(ingress_security_rules=list(rules)))
        d.network.list_network_security_group_security_rules.return_value = dry.page(*nsg_rules)
        deploy.network_exposure(d, instance)
        return dry.text(d)

    def test_ssh_only_security_list_blocks_111(self):
        report = self.exposure([self.rule("6", low=22, high=22), self.rule("1")])
        self.assertIn("TCP 111 허용 소스 · 없음(OCI 규칙에서 차단)", report)
        self.assertIn("UDP 111 허용 소스 · 없음(OCI 규칙에서 차단)", report)
        self.assertIn("IPv6 · Subnet IPv6 CIDR 0개 · VNIC IPv6 주소 0개 · IPv6 경로 없음", report)

    def test_open_rules_are_reported_with_masked_sources(self):
        report = self.exposure([self.rule("all", source="10.0.0.0/16")],
                               nsg_rules=[self.rule("17", low=111, high=111)], ipv6="2603:c021::/56")
        self.assertIn("TCP 111 허용 소스 · 10.0.x.x/16", report)
        self.assertIn("UDP 111 허용 소스 · 0.0.x.x/0, 10.0.x.x/16", report)
        self.assertIn("Subnet IPv6 CIDR 1개", report)
        d = dry.fake()
        for name in ("update_security_list", "add_network_security_group_security_rules"):
            getattr(d.network, name).assert_not_called()


class MaskingFixTests(unittest.TestCase):
    def test_unit_settings_and_presence_markers_stay_readable(self):
        text = dx.scrub("PrivateTmp=yes\nPrivateDevices=yes\nTELEGRAM_BOT_TOKEN=<set>\n"
                        f"TELEGRAM_CHAT_ID=<empty>\nTELEGRAM_BOT_TOKEN={TOKEN}\nOCI_PRIVATE_KEY=abc\n")
        self.assertEqual(text.splitlines(), ["PrivateTmp=yes", "PrivateDevices=yes",
                                             "TELEGRAM_BOT_TOKEN=<set>", "TELEGRAM_CHAT_ID=<empty>",
                                             "TELEGRAM_BOT_TOKEN=<토큰가림>", "OCI_PRIVATE_KEY=<가림>"])

    def test_status_words_survive(self):
        for line in ("TELEGRAM_VERIFIED · 2026-11-27 03:00:00 UTC / 2026-11-27 12:00:00 KST",
                     "TELEGRAM_TEST_SENT · x", "TELEGRAM_CODE_MISMATCH · 1/3"):
            self.assertEqual(dx.scrub(line), line)


if __name__ == "__main__":
    unittest.main()
