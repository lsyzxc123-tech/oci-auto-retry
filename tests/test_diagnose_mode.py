"""mode=diagnose: why the scheduled retry runs do what they do, read from the Micro.

It installs nothing, starts no unit and changes no record. The one-time key is the only thing
it adds to the server and it is removed again.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import deploy_diagnose as dx  # noqa: E402
import oci_deploy as deploy  # noqa: E402
import oci_probe as probe  # noqa: E402
import oci_retry as retry  # noqa: E402
import test_oci_deploy as dry  # noqa: E402
import test_oci_retry as base  # noqa: E402
from test_check_diagnostics import installed  # noqa: E402
from test_oci_deploy_step_b import MICRO, NOW, FakeKey, FakeMicro, oci_fakes  # noqa: E402

KEYSYNC = (ROOT / deploy.KEYSYNC_FILE).read_text()
COMMANDS = [command for _, command, *_ in dx.RETRY_DIAGNOSTICS]
# Anything that would start, stop or change something on the server.
CHANGING = re.compile(
    r"systemctl\s+(start|stop|restart|try-restart|reload|enable|disable|daemon-reload|kill|"
    r"reset-failed|mask|unmask|edit|set-property)\b"
    r"|oci-retryctl\s+(?!status\b)\w"
    r"|systemd-run|install\.sh|\binstall\s+-|\btee\b|\bsed\s+-i|\brm\s|\bmv\s|\bcp\s|\bchmod\b|"
    r"\bchown\b|\btouch\b|\btruncate\b|(?<![-\w])p?kill\b|\breboot\b|\bshutdown\b|\bapt(-get)?\s|"
    r"\bcurl\b|\bwget\b|\bdd\s|\bmkdir\b|\bln\s"
    r"|(?<![2&])>(?![&=])")


def changing(command):
    """The awk markers <empty> and <set> are text, not redirections."""
    return CHANGING.search(command.replace('"<empty>"', "").replace('"<set>"', ""))


JOURNAL = ("2026-11-26T18:20:41+0000 host oci-retry[911]: result=ACTIVATION_INVALID attempts=0 "
           "pending=- | 활성화 기록을 읽을 수 없습니다\n"
           "TELEGRAM_BOT_TOKEN=123456789:AAExampleExampleExampleExampleExample\n"
           "stack ocid1.ormstack.oc1.ap-osaka-1.aaaaaaaasecretstackidvalue from 10.0.0.25\n")


def active_micro(**options):
    fake = FakeMicro(resume=True, timer="enabled", **options)
    fake.keysync = KEYSYNC                # the approved keysync is what earlier runs installed
    return fake


def diagnose_run(fake=None, jobs=(), rm_error=None, answers=None):
    import oci

    d, instance = installed()
    d.plan_kind = "diagnose"
    code, digest = d.dry_run()
    assert code == 0, dry.text(d)
    requests = d.requests()
    d.oci = NS(core=oci.core, identity=oci.identity, util=oci.util)
    d.rm.list_jobs.return_value = dry.page(*jobs)
    if rm_error:
        d.rm.list_jobs.side_effect = rm_error
    fake = fake or active_micro()
    fake.source = instance
    original = fake.run
    digests = deploy.code_digests()
    installed_code = "/opt/oci-retry/releases/abc\n" + "".join(
        f"{digests[name]}  {path}\n" for path, name in dx.SERVER_CODE)
    answers = {"sha256sum /opt": (0, installed_code.encode()), **(answers or {})}

    def run(command, stdin=None, timeout=600):
        for needle, answer in answers.items():
            if needle in command:
                fake.commands.append(command)
                return answer
        return original(command, stdin, timeout)
    fake.run = run
    dep = deploy.Deployment(d, requests, digest, FakeKey(), remote=fake, sleep=lambda s: None,
                            clock=lambda: NOW)
    error = None
    try:
        code = dep.run(NOW)
    except deploy.Stop as stop:
        error, code = stop, 1
    return d, dep, fake, instance, code, error


class PlanTests(unittest.TestCase):
    def test_plan_needs_only_the_micro_and_reads_nothing_else(self):
        d = dry.fake()
        oci_fakes(d, existing=True)
        d.plan_kind = "diagnose"
        # what stops the other plans: cost, a job in progress (a scheduled run), no IAM read
        d.usage.request_summarized_usages.return_value.data = NS(items=[NS(
            computed_amount=3.0, sku_name="Paid", unit="x", currency="SGD", computed_quantity=1)])
        d.rm.list_jobs.return_value = dry.page(NS(id="j", operation="APPLY",
                                                  lifecycle_state="IN_PROGRESS", time_created=NOW))
        code, digest = d.dry_run()
        self.assertEqual(code, 0, dry.text(d))
        plan = d.requests()
        self.assertEqual(plan["mode"], "diagnose")
        self.assertNotIn("subnet_id", plan["instance"])
        self.assertNotIn("micro_config", plan)                 # no release: nothing is installed
        self.assertEqual(plan["writes"], ["update_instance:oci-retry-ssh-keys",
                                          "console capture+delete",
                                          "server:removal of this run's one-time key"])
        for word in ("install or update the program", "submit a Plan or an Apply", "reboot",
                     "change IAM", "change a setting, a record or the activation state"):
            self.assertIn(word, plan["never"])
        self.assertEqual(len(plan["diagnostics"]), len(dx.RETRY_DIAGNOSTICS) + 1)
        self.assertIn("프로그램 갱신·unit 시작·설정·상태 변경 없음", dry.text(d))
        d.usage.request_summarized_usages.assert_not_called()
        d.rm.get_stack.assert_not_called()
        d.rm.list_jobs.assert_not_called()
        empty = dry.fake()
        empty.plan_kind = "diagnose"
        self.assertEqual(empty.dry_run(), (1, None))

    def test_hash_is_its_own_and_covers_the_diagnostic_commands(self):
        hashes = {}
        for kind in ("diagnose", "deactivate", "verify"):
            d, _ = installed()
            d.plan_kind = kind
            code, hashes[kind] = d.dry_run()
            self.assertEqual(code, 0, dry.text(d))
        self.assertEqual(len(set(hashes.values())), 3)
        d, _ = installed()
        d.plan_kind = "diagnose"
        self.assertIn("scripts/deploy_diagnose.py", d.gather()["code"])
        with patch.object(dx, "RETRY_DIAGNOSTICS", dx.RETRY_DIAGNOSTICS[:-1]):
            d2, _ = installed()
            d2.plan_kind = "diagnose"
            self.assertNotEqual(d2.dry_run()[1], hashes["diagnose"])

    def test_a_hash_is_required_and_other_plans_cannot_be_run_as_diagnose(self):
        def main(text):
            with tempfile.NamedTemporaryFile("w", suffix=".request") as handle:
                handle.write(text)
                handle.flush()
                with patch("builtins.print"), patch.object(
                        deploy, "run_apply", return_value=(0, [])) as run_apply:
                    return deploy.main(["request", handle.name], env={}), run_apply
        code, run_apply = main("mode=diagnose\n")
        self.assertEqual(code, 2)
        run_apply.assert_not_called()
        code, run_apply = main("mode=diagnose\nplan_sha256=" + "a" * 64 + "\n")
        self.assertEqual(run_apply.call_args.kwargs["mode"], "diagnose")
        self.assertIn("diagnose", deploy.MICRO_ONLY_MODES)
        self.assertNotIn("diagnose", deploy.CHECK_ONLY_MODES)

    def test_guard_admits_only_the_key_and_the_console_capture(self):
        import oci

        d, instance = installed()
        d.plan_kind = "diagnose"
        d.dry_run()
        allowed = deploy.step_b_allowlist(oci, d.requests(), FakeKey().public, {MICRO})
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
        rm = oci.resource_manager.ResourceManagerClient({"region": retry.REGION}, **options)
        compute = oci.core.ComputeClient({"region": retry.REGION}, **options)
        identity = oci.identity.IdentityClient({"region": retry.REGION}, **options)
        for write in (lambda: rm.cancel_job("ocid1.ormjob.oc1..x"),
                      lambda: rm.create_job(oci.resource_manager.models.CreateJobDetails(stack_id="s")),
                      lambda: compute.terminate_instance(MICRO),
                      lambda: compute.instance_action(MICRO, "SOFTRESET"),
                      lambda: identity.delete_policy("p")):
            with self.assertRaises(probe.ReadOnlyViolation):
                write()
        sent.assert_not_called()


class CommandTests(unittest.TestCase):
    def test_every_server_command_only_reads(self):
        for label, command, timeout, limit, stdin in dx.RETRY_DIAGNOSTICS:
            self.assertIsNone(changing(command), f"{label}: {command}")
            self.assertLessEqual(timeout, 90)
        self.assertIsNone(CHANGING.search(dx.CODE_COMMAND))
        self.assertTrue(CHANGING.search("sudo -n systemctl start oci-retry.service"))
        self.assertTrue(CHANGING.search("sudo -n oci-retryctl check"))
        self.assertTrue(CHANGING.search("echo x > /etc/oci-retry/activation.json"))
        self.assertIsNone(CHANGING.search("sudo -n oci-retryctl status; true"))

    def test_required_items_are_all_collected(self):
        text = "\n".join(COMMANDS)
        for needle in ("list-timers", "LastTriggerUSec", "NextElapseUSecRealtime",
                       "ExecMainStatus", f"journalctl -u {dx.RETRY_UNIT}",
                       "cat /etc/oci-retry/activation.json", "stat -c",
                       "cat /etc/oci-retry/approval.json", "runuser -u oci-retry",
                       "cat /var/lib/oci-retry/state.json", "lslocks", "ProtectSystem",
                       "systemctl cat oci-retry.service", "alerts.json", "heartbeat.json",
                       "result=[A-Z_0-9]*", "oci-retry-check.service", "oom", "denied"):
            self.assertIn(needle, text)
        gates = dx.GATE_PROBE
        for needle in ("activation_record", "load_approvals", "oci_approved", "LocalState.read",
                       "validate_target", "free_mb", "rate_limit"):
            self.assertIn(needle, gates)

    def test_gate_probe_takes_no_lock_calls_no_oci_and_writes_nothing(self):
        for word in ("Lock(", "LocalState(", ".save(", "write", "unlink", "open(", "OCI(",
                     "make_api", "notify(", "send(", "command_run", "locked_run", "execute("):
            self.assertNotIn(word, dx.GATE_PROBE)

    def probe(self, change=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        config, state, runtime = root / "etc", root / "state", root / "run"
        for directory in (config, state, runtime):
            directory.mkdir()
        now = retry.utcnow()
        (config / "target.json").write_text(json.dumps(base.TARGET))
        (config / "approval.json").write_text(json.dumps([
            {"month": now.strftime("%Y-%m"), "oci_free_reviewed": True, "oci_ocpu_hours": 0,
             "oci_gb_hours": 0}]))
        stamp = (now - timedelta(minutes=30)).isoformat()
        (config / "activation.json").write_text(json.dumps({
            "state": "ACTIVE", "requested_at": stamp, "activated_at": stamp,
            "confirmed_at": stamp, "github_disabled_confirmed": True}))
        (state / "state.json").write_text('{"version": 1, "runs": 2, "last": "TRANSIENT_ERROR"}\n')
        if change:
            change(config, state)
        before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
        script = dx.GATE_PROBE.replace("/opt/oci-retry/current/scripts", str(ROOT / "scripts"))
        done = subprocess.run(
            [sys.executable, "-I", "-B", "-"], input=script.encode(), capture_output=True,
            env={"PATH": os.environ["PATH"], "OCI_RETRY_CONFIG_DIR": str(config),
                 "OCI_RETRY_STATE_DIR": str(state), "OCI_RETRY_RUNTIME_DIR": str(runtime)})
        after = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
        self.assertEqual(before, after)                        # no lock file, no write at all
        self.assertEqual(done.returncode, 0, done.stderr.decode())
        return done.stdout.decode()

    def test_gate_probe_reports_what_a_scheduled_run_would_see(self):
        out = self.probe()
        self.assertIn("GATE 1 state file = readable halt=- paused=False runs=2 attempts=0 "
                      "pending=- last=TRANSIENT_ERROR", out)
        self.assertIn("GATE 2 activation record = ACTIVE", out)
        self.assertIn("GATE 3 target.json = valid", out)
        self.assertIn("GATE 5 429 cooldown = none", out)
        self.assertRegex(out, r"GATE 6 month approval = records=20\d\d-\d\d month=20\d\d-\d\d "
                              r"approved=True")
        self.assertIn("GATE 7 state directory writable = True", out)

    def test_gate_probe_names_the_gate_that_stops_a_run(self):
        out = self.probe(lambda config, state: (config / "activation.json").write_text("{"))
        self.assertIn("GATE 2 activation record = ACTIVATION_INVALID", out)
        out = self.probe(lambda config, state: (config / "approval.json").write_text("[]"))
        self.assertIn("records=none", out)
        self.assertIn("approved=False", out)
        out = self.probe(lambda config, state: (state / "state.json").write_text(
            '{"version": 1, "halt": "PLAN_VALIDATION_FAILED"}'))
        self.assertIn("halt=PLAN_VALIDATION_FAILED", out)
        out = self.probe(lambda config, state: (state / "state.json").write_text("not json"))
        self.assertRegex(out, r"GATE 1 state file = ERROR StateError STATE_\w+")
        out = self.probe(lambda config, state: (config / "target.json").unlink())
        self.assertIn("GATE 3 target.json = ERROR FileNotFoundError", out)

    def test_installed_code_is_compared_with_the_repository(self):
        digests = deploy.code_digests()
        lines = [f"{digests[name]}  {path}" for path, name in dx.SERVER_CODE]
        text = "/opt/oci-retry/releases/abc\n" + "\n".join(lines) + "\n"
        self.assertTrue(all(same for _, same in dx.code_matches(text, digests)))
        changed = text.replace(digests["scripts/micro_retry.py"], "0" * 64)
        result = dict(dx.code_matches(changed, digests))
        self.assertIs(result["scripts/micro_retry.py"], False)
        self.assertIs(result["scripts/oci_retry.py"], True)
        missing = dict(dx.code_matches("sha256sum: x: No such file or directory\n", digests))
        self.assertTrue(all(value is None for value in missing.values()))


class RunTests(unittest.TestCase):
    def test_reads_everything_and_changes_nothing_on_an_active_micro(self):
        fake = active_micro()
        record = (fake.config / "activation.json").read_bytes()
        state = (fake.state_dir / "state.json").read_bytes()
        approval = (fake.config / "approval.json").read_bytes()
        d, dep, fake, instance, code, error = diagnose_run(fake)
        self.assertEqual((code, error), (0, None), dry.text(d)[-2500:])
        self.assertEqual((fake.config / "activation.json").read_bytes(), record)
        self.assertEqual((fake.state_dir / "state.json").read_bytes(), state)
        self.assertEqual((fake.config / "approval.json").read_bytes(), approval)
        self.assertEqual((fake.timer_on, fake.activation_state()), (True, "ACTIVE"))
        self.assertEqual(fake.keysync, KEYSYNC)                # not reinstalled
        for command in COMMANDS + [dx.CODE_COMMAND]:
            self.assertIn(command, fake.commands)
        cleanup = [c for c in fake.commands if "ONE_TIME_KEYS=" in c]
        for command in fake.commands:
            if command in cleanup:
                continue                                      # the approved key removal only
            self.assertIsNone(changing(command), command)
            self.assertNotIn("install", command)
        report = dry.text(d)
        self.assertIn("서버 자체 만료 · 설치된 keysync 승인 코드와 같음 · 타이머 enabled · "
                      "이번 키 만료 시각 적용됨 · 설치·시작 없음", report)
        self.assertIn(f"진단 수집 · {len(COMMANDS)}/{len(COMMANDS)}항목", report)
        self.assertIn("서버 코드와 저장소 코드 · micro_retry.py 같음 · oci_retry.py 같음", report)
        self.assertNotIn("다름", report.split("서버 코드와 저장소 코드", 1)[1].splitlines()[0])
        probe_calls = [c for c in fake.commands if c.endswith("echo GATE_PROBE_EXIT=$?")]
        self.assertEqual(len(probe_calls), 1)
        self.assertIn("4 같은 키로 새 접속 · 거부 확인", report)
        self.assertNotIn(deploy.KEY_METADATA, instance.metadata)
        self.assertTrue(fake.revoked)
        d.rm.create_job.assert_not_called()
        d.rm.cancel_job.assert_not_called()

    def test_overlapping_a_scheduled_run_changes_nothing(self):
        fake = active_micro()
        fake.service_state = "activating"                      # a tick is running right now
        jobs = [NS(operation="PLAN", lifecycle_state="IN_PROGRESS", time_created=NOW,
                   display_name="oci-micro-1111"),
                NS(operation="APPLY", lifecycle_state="FAILED", time_created=NOW,
                   display_name="oci-micro-0000"),
                NS(operation="PLAN", lifecycle_state="SUCCEEDED", time_created=NOW,
                   display_name="manual")]
        d, dep, fake, instance, code, error = diagnose_run(fake, jobs)
        self.assertEqual((code, error), (0, None), dry.text(d)[-2500:])
        self.assertEqual(fake.service_state, "activating")
        self.assertFalse(any("stop-now" in c or "oci-retryctl disable" in c for c in fake.commands))
        self.assertIn("Stack Job · 전체 3건 · 진행 중 1건 · Micro가 제출한 Plan 1건 · Apply 1건",
                      dry.text(d))
        self.assertEqual(fake.activation_state(), "ACTIVE")

    def test_secrets_in_server_output_never_reach_the_report(self):
        answers = {f"journalctl -u {dx.RETRY_UNIT} --no-pager -o short-iso": (0, JOURNAL.encode())}
        d, dep, fake, instance, code, error = diagnose_run(answers=answers)
        self.assertEqual((code, error), (0, None), dry.text(d)[-2500:])
        report = dry.text(d)
        self.assertIn("result=ACTIVATION_INVALID", report)     # the evidence stays readable
        for secret in ("AAExampleExample", "aaaaaaaasecretstackidvalue", "10.0.0.25"):
            self.assertNotIn(secret, report)

    def test_other_keysync_stops_before_any_diagnosis_and_installs_nothing(self):
        fake = FakeMicro(resume=True, timer="enabled")         # the keysync is not the approved one
        d, dep, fake, instance, code, error = diagnose_run(fake)
        self.assertIn("키 만료 장치를 확인하지 못했습니다", str(error))
        self.assertFalse(any(command in fake.commands for command in COMMANDS))
        self.assertFalse(any("install -m" in command for command in fake.commands))
        self.assertNotEqual(fake.keysync, KEYSYNC)
        self.assertNotIn(deploy.KEY_METADATA, instance.metadata)   # the key is still taken back
        self.assertEqual(fake.activation_state(), "ACTIVE")

    def test_uncollected_item_is_reported_and_the_rest_still_run(self):
        answers = {"lslocks": (124, b""), "sha256sum /opt": (255, b"")}
        d, dep, fake, instance, code, error = diagnose_run(answers=answers)
        self.assertEqual((code, error), (1, None))
        report = dry.text(d)
        self.assertIn("진단 수집 실패 · 파일 잠금·실행 중 프로세스 · exit 124", report)
        self.assertIn("진단 수집 실패 · 서버 코드 지문 · exit 255", report)
        self.assertIn(f"진단 수집 · {len(COMMANDS) - 1}/{len(COMMANDS)}항목", report)
        self.assertIn(COMMANDS[-1], fake.commands)
        self.assertTrue(fake.revoked)

    def test_unreadable_job_list_is_reported_not_fatal(self):
        d, dep, fake, instance, code, error = diagnose_run(rm_error=TimeoutError())
        self.assertEqual((code, error), (0, None))
        self.assertIn("Stack Job · 미확인 · TimeoutError", dry.text(d))

    def test_no_billing_or_program_update_step_runs(self):
        d, dep, fake, instance, code, error = diagnose_run()
        report = dry.text(d)
        self.assertNotIn("단계 · 6 설치", report)
        self.assertNotIn("단계 · 9 점검", report)
        self.assertFalse(any("tar -xzf" in c or "install.sh" in c for c in fake.commands))


if __name__ == "__main__":
    unittest.main()
