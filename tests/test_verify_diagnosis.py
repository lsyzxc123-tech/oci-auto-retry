"""Why a passing check looked like a failure, and what the deployment does about a failing one.

`oci-retryctl check` asked systemd for the unit's InvocationID after the run. A oneshot unit
that succeeds and is referenced by nothing is unloaded at once, the id is empty, the helper
returned 1 and `set -e` ended the script: exit 1, no output. A failing check kept its id and
printed. So every silent exit 1 was a check that had passed.
"""

import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import deploy_diagnose as dx  # noqa: E402
import oci_deploy as deploy  # noqa: E402
import test_oci_deploy as dry  # noqa: E402
from test_oci_deploy_step_b import (DIAGNOSTIC_TEXT, MICRO, NOW, FakeMicro)  # noqa: E402
from test_resume import resume_run  # noqa: E402

CTL = (ROOT / "deploy/oci-retryctl").read_text()
RUN_UNIT = CTL.split("# BEGIN run_unit\n", 1)[1].split("# END run_unit", 1)[0]
OLD_HELPER = '''show_unit_output() {
  local id
  id="$(systemctl show -p InvocationID --value "$1")"
  [[ -n "$id" ]] && journalctl --no-pager -o cat "_SYSTEMD_INVOCATION_ID=$id"
}
rc=0
systemctl start oci-retry-check.service || rc=$?
show_unit_output oci-retry-check.service
exit "$rc"
'''
NEW_CALLER = '''rc=0
run_unit oci-retry-check.service || rc=$?
exit "$rc"
'''


class CtlHarness(unittest.TestCase):
    """The helper from the shipped script, run by bash with a fake systemctl and journalctl."""

    def run_script(self, body, start_exit, unloaded, journal="## 읽기 전용 점검\nCHECK_PASSED"):
        tmp = tempfile.mkdtemp(prefix="oci-retry-ctl-")
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", tmp]))
        bin_dir = Path(tmp) / "bin"
        bin_dir.mkdir()
        (bin_dir / "systemctl").write_text(f"""#!/bin/bash
case "$1" in
  start) echo "$@" >> {tmp}/calls; [ {start_exit} -eq 0 ] || echo "Job for $2 failed." >&2; exit {start_exit} ;;
  show) [ {int(unloaded)} -eq 1 ] && echo "" || echo "0123456789abcdef0123456789abcdef" ;;
esac
""")
        (bin_dir / "journalctl").write_text(f"""#!/bin/bash
echo "journalctl $*" >> {tmp}/calls
case " $* " in
  *" --show-cursor "*) echo "-- cursor: s=abc;i=1" ;;
  *" --sync "*) ;;
  *) cat {tmp}/journal ;;
esac
""")
        (Path(tmp) / "journal").write_text(journal + "\n")
        for name in ("systemctl", "journalctl"):
            os.chmod(bin_dir / name, 0o755)
        done = subprocess.run(["bash", "-c", "set -euo pipefail\n" + body], capture_output=True,
                              text=True, env={"PATH": f"{bin_dir}:/usr/bin:/bin"})
        calls = (Path(tmp) / "calls").read_text() if (Path(tmp) / "calls").exists() else ""
        return done.returncode, done.stdout + done.stderr, calls

    def test_old_helper_turned_a_passing_check_into_a_silent_exit_1(self):
        code, output, _ = self.run_script(OLD_HELPER, start_exit=0, unloaded=True)
        self.assertEqual((code, output), (1, ""))  # exactly what the two runs showed
        code, output, _ = self.run_script(OLD_HELPER, start_exit=1, unloaded=False,
                                          journal="CHECK_FAILED")
        self.assertEqual(code, 1)
        self.assertIn("CHECK_FAILED", output)  # a real failure did print
        self.assertIn("Job for oci-retry-check.service failed", output)

    def test_passing_check_prints_its_output_and_exits_0(self):
        code, output, calls = self.run_script(RUN_UNIT + NEW_CALLER, start_exit=0, unloaded=True)
        self.assertEqual(code, 0, output)
        self.assertIn("CHECK_PASSED", output)
        self.assertIn("UNIT_RESULT · oci-retry-check.service · exit 0", output)
        # the journal position is taken before the start and read by unit afterwards
        order = [line.split()[0] + (" cursor" if "--show-cursor" in line else
                                    " read" if "--after-cursor=s=abc;i=1" in line else "")
                 for line in calls.splitlines()]
        self.assertEqual(order[0], "journalctl cursor")
        self.assertEqual(order[1], "start")
        self.assertEqual(order[-1], "journalctl read")
        self.assertIn("-u oci-retry-check.service", calls.splitlines()[-1])
        self.assertNotIn("show -p InvocationID", CTL)

    def test_failing_check_keeps_its_exit_code_and_output(self):
        code, output, _ = self.run_script(RUN_UNIT + NEW_CALLER, start_exit=1, unloaded=False,
                                          journal="- 실패 · x\nCHECK_FAILED")
        self.assertEqual(code, 1)
        self.assertIn("CHECK_FAILED", output)
        self.assertIn("UNIT_RESULT · oci-retry-check.service · exit 1", output)

    def test_both_oneshot_commands_use_the_helper(self):
        self.assertEqual(len(re.findall(r"^\s+run_unit oci-retry-(check|heartbeat)\.service \|\| rc=\$\?$",
                                        CTL, re.M)), 2)
        self.assertNotIn("show_unit_output", CTL)


class ScrubTests(unittest.TestCase):
    def test_nothing_sensitive_survives(self):
        clean = dx.scrub(DIAGNOSTIC_TEXT)
        for secret in (MICRO, "10.0.0.25", "161.33.44.55", "AAHsecretsecret", "123456789:",
                       "supersecretvalue", "987654321", "abcdefghijklmnopqrstuvwxyz0123456789",
                       "eyJhbGciOiJSUzI1NiJ9", "MIIEvQIBADANBg", "MIIDcertificatebody",
                       "AAAAC3NzaC1lZDI1NTE5", "c2Vzc2lvbi10b2tlbi1zZXNzaW9u"):
            self.assertNotIn(secret, clean, secret)
        self.assertNotIn("BEGIN PRIVATE KEY", clean)

    def test_useful_facts_stay_readable(self):
        clean = dx.scrub(DIAGNOSTIC_TEXT)
        for kept in ("Result=success", "ExecMainStatus=0", "InvocationID=", "…000001", "10.0.x.x",
                     "TELEGRAM_BOT_TOKEN=<토큰가림>", "TELEGRAM_CHAT_ID=<가림>", "01ff9a37258c",
                     "e9b29aed383c3ace0d5c04cbe9cab6ebfaf0a8ff6470ca4fd69bf075c49c7645",
                     "/opt/oci-retry/venv/lib/python3.12/site-packages/oci/auth/signers/"
                     "instance_principals.py"):
            self.assertIn(kept, clean, kept)

    def test_bytes_are_accepted_and_long_output_is_cut_from_the_front(self):
        self.assertEqual(dx.scrub(b"a\xffb"), "a�b")
        self.assertEqual(len(dx.scrub("x" * 30 + " " + "y" * 30, limit=20)), 20)
        self.assertEqual(dx.scrub(""), "")

    def test_unterminated_key_block_is_removed_to_the_end(self):
        self.assertEqual(dx.scrub("before\n-----BEGIN RSA PRIVATE KEY-----\nMIIabc\nmore"),
                         "before\n<PEM블록가림>")


class DiagnosticCommandTests(unittest.TestCase):
    def test_every_requested_fact_is_collected(self):
        text = "\n".join(command for _, command, _ in dx.DIAGNOSTICS)
        for needed in ("systemctl status oci-retry-check.service", "-p Result", "-p ExecMainCode",
                       "-p ExecMainStatus", "journalctl -u oci-retry-check.service",
                       "systemctl cat oci-retry-check.service", "test -x /opt/oci-retry/venv/bin/python",
                       "runuser -u oci-retry", "import oci, micro_retry", "-p ProtectSystem",
                       "-p SystemCallFilter", "-p MemoryMax", "journalctl -k", "oom"):
            self.assertIn(needed, text, needed)

    def test_commands_only_read(self):
        write = re.compile(r"(?<![\w-])(rm|mv|cp|tee|chmod|chown|install|truncate|dd|kill|pkill|reboot|"
                           r"shutdown|useradd|usermod|pip|apt|apt-get|dpkg)(?![\w-])|"
                           r"systemctl (start|stop|restart|reload|enable|disable|mask|unmask|edit|"
                           r"set-property|daemon-reload|reset-failed|kill|isolate)|"
                           r"journalctl [^|;]*(--vacuum|--rotate|--flush)|>\s*/(?!dev/null)|>>")
        for label, command, timeout in dx.DIAGNOSTICS + (("result", dx.RESULT_COMMAND, 30),):
            with self.subTest(label=label):
                self.assertIsNone(write.search(command), command)
                self.assertLessEqual(timeout, 90)
        # the environment file's values are never read into the output
        env = next(c for label, c, _ in dx.DIAGNOSTICS if "환경 파일" in label)
        self.assertIn("<set>", env)
        self.assertNotIn("cat /etc/oci-retry/env", "\n".join(c for _, c, _ in dx.DIAGNOSTICS))

    def test_shell_syntax_of_every_command(self):
        for label, command, _ in dx.DIAGNOSTICS:
            with self.subTest(label=label):
                subprocess.run(["bash", "-n", "-c", command], check=True)

    def test_no_sandbox_or_limit_is_changed_by_this_work(self):
        unit = (ROOT / "deploy/oci-retry-check.service").read_text()
        for kept in ("User=oci-retry", "MemoryMax=400M", "ProtectSystem=strict", "NoNewPrivileges=yes",
                     "SystemCallFilter=@system-service", "CapabilityBoundingSet=\n",
                     "TimeoutStartSec=5min"):
            self.assertIn(kept, unit)

    def test_parse_show(self):
        self.assertEqual(dx.parse_show(b"Result=exit-code\nExecMainStatus=203\nInvocationID=\njunk\n"),
                         {"Result": "exit-code", "ExecMainStatus": "203", "InvocationID": ""})


FAILED = "\nUNIT_RESULT · oci-retry-check.service · exit 1\n"


class ClassifyTests(unittest.TestCase):
    def kind(self, code, text, **unit):
        return dx.classify_check(code, text, unit)

    def test_pass_needs_both_exit_0_and_the_result_line(self):
        self.assertEqual(self.kind(0, "CHECK_PASSED"), "PASS")
        self.assertEqual(self.kind(1, "CHECK_PASSED"), "UNKNOWN")
        self.assertEqual(self.kind(0, ""), "UNKNOWN")

    def test_only_iam_propagation_and_network_are_retryable(self):
        retryable = {kind for kind, (retry, _) in dx.KINDS.items() if retry}
        self.assertEqual(retryable, {"IAM_PROPAGATION", "NETWORK"})
        self.assertEqual(set(dx.RETRY_WAITS), retryable)
        self.assertEqual(dx.MAX_CHECK_RUNS, 3)
        for waits in dx.RETRY_WAITS.values():
            self.assertEqual(len(waits), dx.MAX_CHECK_RUNS - 1)

    def test_check_items(self):
        iam = "- 실패 · Stack 조회 · PERMISSION_ERROR · PERMISSION(HTTP 404 NotAuthorizedOrNotFound)\n"
        net = "- 실패 · TCP 443 · iaas · NETWORK_ERROR(ConnectionRefusedError)\n"
        self.assertEqual(self.kind(1, iam + "CHECK_FAILED" + FAILED), "IAM_PROPAGATION")
        self.assertEqual(self.kind(1, net + "CHECK_FAILED" + FAILED), "NETWORK")
        self.assertEqual(self.kind(1, iam + net + "CHECK_FAILED"), "IAM_PROPAGATION")
        for other, expected in (
                ("- 실패 · 활성화 이후 GitHub Job · MODE_CONFLICT\n", "CHECK_FAILED"),
                ("- 실패 · 자동화 서버 Shape · VM.Standard.E4.Flex\n", "CHECK_FAILED"),
                ("- 실패 · OCI 인증 · AUTH_UNAVAILABLE · AUTH_INIT(AUTH(HTTP 401 NotAuthenticated))\n",
                 "CHECK_FAILED"),
                ("- 실패 · 전체 실행 시간 · TIME_LIMIT · 멈춘 단계 · x\n", "CHECK_FAILED"),
                ("- 실패 · 설정 · target.json·OCI_STACK_ID · CONFIG_INVALID\n", "FILE_PERMISSION"),
                ("- 실패 · 상태 파일 · STATE_CORRUPT\n", "FILE_PERMISSION"),
                ("- 실패 · 메모리 · 가용 12 MB · 메모리 부족\n", "OUT_OF_MEMORY")):
            # one non-retryable item stops, even next to a retryable one
            self.assertEqual(self.kind(1, iam + other + "CHECK_FAILED"), expected, other)
            self.assertFalse(dx.KINDS[expected][0])
        self.assertEqual(self.kind(1, "- 실패 · 인증 · AUTH_UNAVAILABLE · "
                                      "AUTH_INIT(NETWORK_TIMEOUT(ConnectTimeout))\nCHECK_FAILED"), "NETWORK")

    def test_start_and_program_failures_stop_at_once(self):
        job = "Job for oci-retry-check.service failed because the control process exited.\n"
        cases = (
            (self.kind(1, job, Result="exit-code", ExecMainStatus="203"), "EXEC_PATH"),
            (self.kind(1, "sudo: oci-retryctl: command not found\n"), "EXEC_PATH"),
            (self.kind(1, job, Result="exit-code", ExecMainStatus="226"), "SERVICE_FAILURE"),
            (self.kind(1, job, Result="exit-code", ExecMainStatus="217"), "SERVICE_FAILURE"),
            (self.kind(1, job, Result="timeout", ExecMainStatus="15"), "SERVICE_FAILURE"),
            (self.kind(1, job, Result="signal", ExecMainStatus="9"), "SERVICE_FAILURE"),
            (self.kind(1, job, Result="exit-code", ExecMainStatus="1"), "SERVICE_FAILURE"),
            (self.kind(1, job, Result="oom-kill", ExecMainStatus="9"), "OUT_OF_MEMORY"),
            (self.kind(1, "Traceback (most recent call last):\nModuleNotFoundError: No module named 'oci'\n"
                       + job, Result="exit-code", ExecMainStatus="1"), "PYTHON_INIT"),
            (self.kind(1, "UNKNOWN_ERROR · ValueError\n" + job, Result="exit-code", ExecMainStatus="1"),
             "PYTHON_INIT"),
            (self.kind(1, "UNKNOWN_ERROR · PermissionError\n" + job, Result="exit-code",
                       ExecMainStatus="1"), "FILE_PERMISSION"),
            (self.kind(1, "오류: 설치되지 않았습니다: sudo ./deploy/install.sh\n"), "FILE_PERMISSION"),
            (self.kind(1, "", Result="success", ExecMainStatus="0"), "UNKNOWN"),
            (self.kind(124, ""), "UNKNOWN"),
        )
        for got, expected in cases:
            self.assertEqual(got, expected)
            self.assertFalse(dx.KINDS[expected][0], expected)
        self.assertEqual(self.kind(255, ""), "NETWORK")  # SSH to the Micro failed


class RetryPolicyTests(unittest.TestCase):
    def outcome(self, mode, failures=99):
        fake = FakeMicro(check_failures=failures, resume=True, check_mode=mode)
        d, requests, dep, fake, instance = resume_run(micro=fake)
        waits = []
        dep.sleep = waits.append
        error = None
        try:
            with patch.object(deploy.Deploy, "billing", lambda self: None):
                dep.run(NOW)
        except deploy.Stop as stop:
            error = stop
        runs = sum("oci-retryctl check" in c for c in fake.commands)
        return runs, [w for w in waits if w in (30, 60, 90, 180)], dry.text(d), error, fake, dep

    def test_non_retryable_failures_run_the_check_once(self):
        for mode, kind in (("exec", "EXEC_PATH"), ("namespace", "SERVICE_FAILURE"),
                           ("python", "PYTHON_INIT"), ("files", "FILE_PERMISSION"),
                           ("config", "FILE_PERMISSION"), ("oom", "OUT_OF_MEMORY"),
                           ("timeout", "SERVICE_FAILURE"), ("mode", "CHECK_FAILED"),
                           ("silent", "UNKNOWN")):
            with self.subTest(mode=mode):
                runs, waits, report, error, fake, dep = self.outcome(mode)
                self.assertEqual((runs, waits), (1, []), report[-1500:])
                self.assertIn("check 실행 1/3 · exit 1", report)
                self.assertIn(kind, report)
                self.assertIn("check 재시도 · 하지 않음", report)
                self.assertIn("check FAIL", str(error))

    def test_iam_propagation_is_retried_with_longer_waits_up_to_three_runs(self):
        runs, waits, report, error, fake, dep = self.outcome("iam")
        self.assertEqual((runs, waits), (3, [90, 180]))
        self.assertIn("한도 3회 도달", report)
        self.assertIsNotNone(error)
        runs, waits, report, error, fake, dep = self.outcome("iam", failures=2)
        self.assertEqual((runs, waits, error), (3, [90, 180], None))
        self.assertIn("- check · PASS", report)

    def test_network_failure_is_retried_with_short_waits(self):
        runs, waits, report, error, fake, dep = self.outcome("network", failures=1)
        self.assertEqual((runs, waits, error), (2, [30], None))

    def test_the_a1_retry_policy_is_untouched(self):
        import micro_retry

        self.assertEqual((micro_retry.BACKOFF_DELAYS, micro_retry.COOLDOWN_MINUTES,
                          micro_retry.WAIT_SECONDS, micro_retry.WORK_SECONDS),
                         ((5, 20), (30, 60, 120, 180), 11 * 60, 13 * 60))


class IndependentStepsTests(unittest.TestCase):
    def run_with(self, **options):
        fake = FakeMicro(resume=True, **options)
        d, requests, dep, fake, instance = resume_run(micro=fake)
        error = None
        try:
            with patch.object(deploy.Deploy, "billing", lambda self: None):
                dep.run(NOW)
        except deploy.Stop as stop:
            error = stop
        return dry.text(d), error, fake, dep, instance

    def test_failed_check_still_gets_diagnostics_security_and_status(self):
        report, error, fake, dep, instance = self.run_with(check_failures=99, check_mode="silent")
        self.assertEqual(dep.results, {"check": "FAIL", "security": "PASS", "status": "PASS"})
        self.assertIn("check FAIL · security PASS · status PASS", str(error))
        order = [next(i for i, c in enumerate(fake.commands) if needle in c)
                 for needle in ("oci-retryctl check", "systemctl status oci-retry-check.service",
                                "oci-retryctl security", "oci-retryctl status")]
        self.assertEqual(order, sorted(order))
        for label, _, _ in dx.DIAGNOSTICS:
            self.assertIn(f"진단 · {label}", report)
        self.assertIn("- check · FAIL · UNKNOWN · 원인 불명", report)
        # cleanup still ran and was verified
        self.assertIn("4 같은 키로 새 접속 · 거부 확인", report)
        self.assertNotIn(deploy.KEY_METADATA, instance.metadata)

    def test_diagnostics_are_collected_on_success_too_and_are_masked(self):
        report, error, fake, dep, instance = self.run_with(check_failures=0)
        self.assertIsNone(error, report[-2000:])
        self.assertEqual(dep.results, {"check": "PASS", "security": "PASS", "status": "PASS"})
        self.assertIn("진단 · systemctl show(결과)", report)
        for secret in ("161.33.44.55", "supersecretvalue", "MIIEvQIBADANBg", "AAHsecretsecret",
                       "eyJhbGciOiJSUzI1NiJ9", "ocid1.instance"):
            self.assertNotIn(secret, report, secret)

    def test_each_failure_is_reported_on_its_own(self):
        report, error, fake, dep, instance = self.run_with(check_failures=0, imds="가능 · 노출")
        self.assertEqual(dep.results, {"check": "PASS", "security": "FAIL", "status": "PASS"})
        report, error, fake, dep, instance = self.run_with(check_failures=0, timer="enabled")
        # an active retry timer is caught by the configuration step before the checks in resume
        self.assertIn("재시도 타이머가 켜져", str(error))

    def test_status_reports_the_operating_state(self):
        fake = FakeMicro(resume=True, check_failures=0, timer="enabled")
        d, requests, dep, fake, instance = resume_run(micro=fake)
        fake.source = instance
        fake("203.0.113.50", dep.key)
        self.assertEqual((dep.run_status(fake), dep.activation_state), ("PASS", "ACTIVE"))
        fake.program("activation-disable")
        fake.timer = "disabled"
        self.assertEqual((dep.run_status(fake), dep.activation_state), ("PASS", "DISABLED"))
        (fake.config / "activation.json").write_text("{broken")
        self.assertEqual((dep.run_status(fake), dep.activation_state), ("FAIL", "ACTIVATION_INVALID"))
        fake.online = False
        self.assertEqual(dep.run_status(fake), "NOT_RUN")
        self.assertEqual(dep.run_security(fake), "NOT_RUN")

    def test_lost_connection_marks_the_rest_not_run(self):
        fake = FakeMicro(resume=True, check_failures=0)
        d, requests, dep, fake, instance = resume_run(micro=fake)
        original = fake.run

        def run(command, stdin=None, timeout=600):
            if "oci-retryctl check" in command:
                fake.online = False
            return original(command, stdin, timeout)
        fake.run = run
        with self.assertRaises(deploy.Stop) as caught:
            dep.run(NOW)
        self.assertEqual(dep.results["security"], "NOT_RUN")
        self.assertEqual(dep.results["status"], "NOT_RUN")
        self.assertIn("security NOT_RUN", str(caught.exception))
        self.assertNotIn("PASS", str(caught.exception))

    def test_a_crashing_step_does_not_skip_the_others(self):
        fake = FakeMicro(resume=True, check_failures=0)
        d, requests, dep, fake, instance = resume_run(micro=fake)
        dep.run_check = lambda remote: (_ for _ in ()).throw(RuntimeError("boom"))
        with self.assertRaises(deploy.Stop):
            dep.run(NOW)
        self.assertEqual(dep.results, {"check": "FAIL(RuntimeError)", "security": "PASS",
                                       "status": "PASS"})


class PlanTests(unittest.TestCase):
    def test_diagnosis_module_and_policy_are_in_the_plan_hash(self):
        self.assertIn("scripts/deploy_diagnose.py", deploy.CODE_FILES)
        from test_check_diagnostics import installed

        d, _ = installed()
        _, digest = d.dry_run()
        plan = d.requests()
        self.assertIn("diagnose", plan["steps"])
        self.assertEqual(plan["check_runs"], {"max": 3, "retry_waits_s": dx.RETRY_WAITS})
        other, _ = installed()
        with patch.object(dx, "MAX_CHECK_RUNS", 4):
            self.assertNotEqual(other.dry_run()[1], digest)


if __name__ == "__main__":
    unittest.main()
