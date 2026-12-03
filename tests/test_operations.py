"""Operating safeguards: the confirmed activation, the remote stop and the monthly approval.

DISABLED -> PENDING_ACTIVATION -> ACTIVE (-> HALTED). Only a confirmed ACTIVE record lets a
run call OCI. An unconfirmed activation expires and the server turns its own timer off.
"""

import contextlib
import io
import json
import os
import re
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
import micro_retry as micro  # noqa: E402
import oci_deploy as deploy  # noqa: E402
import oci_probe as probe  # noqa: E402
import oci_retry as retry  # noqa: E402
import test_oci_deploy as dry  # noqa: E402
import test_oci_retry as base  # noqa: E402
from test_activation import CODE, deployment, prepared, run, verified  # noqa: E402
from test_check_diagnostics import installed  # noqa: E402
from test_micro_retry import NOW as RUN_NOW, MicroCase  # noqa: E402
from test_oci_deploy_step_b import MICRO, NOW, FakeKey, FakeMicro, oci_fakes  # noqa: E402

CTL = (ROOT / "deploy/oci-retryctl").read_text()


def pending(now, minutes=10):
    return {"state": "PENDING", "requested_at": now.isoformat(),
            "expires_at": (now + timedelta(minutes=minutes)).isoformat(),
            "github_disabled_confirmed": True}


class RunStateTests(MicroCase):
    """What a timer tick does in each activation state (the shipped runner, fake OCI)."""

    def root(self, name):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), patch.object(retry, "utcnow", return_value=self.clock), \
                patch.object(retry, "open_request", side_effect=lambda r, timeout: self.sent.append(
                    json.loads(r.data)["text"]) or contextlib.nullcontext()):
            code = getattr(micro, micro.COMMANDS[name])(self.env, self.paths)
        return code, out.getvalue().strip()

    def test_pending_makes_no_oci_call_tick_after_tick(self):
        self.write("activation.json", pending(RUN_NOW))
        for after in (0, 3, 6):  # the connection was lost before the confirmation
            self.assertEqual(self.go(after=after), 0)
            self.assertEqual(self.made, 0)
            self.assertIn("PENDING_ACTIVATION", self.last_line())
        self.assertEqual(self.api.submitted, [])
        self.assertEqual(self.sent, [])

    def test_pending_survives_a_reboot_as_pending(self):
        """Nothing about the state lives in memory: a fresh process reads the same record."""
        self.write("activation.json", pending(RUN_NOW))
        self.assertEqual(micro.activation_record(self.paths, RUN_NOW)[0], "PENDING_ACTIVATION")
        self.assertIsNone(micro.activation(self.paths))
        enable = CTL.split("  enable)", 1)[1].split(";;", 1)[0]
        # the timer is only started for this boot while pending; a reboot leaves it off
        self.assertIn("systemctl start oci-retry.timer", enable)
        self.assertNotIn("systemctl enable", enable)

    def test_expired_pending_never_calls_oci_and_the_guard_turns_it_off(self):
        self.write("activation.json", pending(RUN_NOW))
        self.assertEqual(self.go(after=11), 0)
        self.assertEqual(self.made, 0)
        self.assertIn("PENDING_EXPIRED", self.last_line())
        self.assertEqual(len(self.sent), 1)             # one alert,
        self.go(after=20)
        self.assertEqual((self.made, len(self.sent)), (0, 1))  # not one per tick
        code, verdict = self.root("activation-guard")
        self.assertEqual((code, verdict), (0, "GUARD_DISABLE · PENDING_EXPIRED"))
        self.assertFalse((self.config / "activation.json").exists())
        self.assertTrue((self.config / "activation.json.rejected").exists())
        self.assertEqual(self.root("activation-state")[1], "ACTIVATION_STATE · DISABLED")
        self.assertEqual(self.root("activation-guard")[1], "GUARD_OK · DISABLED")  # repeatable
        guard = CTL.split("  guard)", 1)[1].split(";;", 1)[0]
        self.assertIn("systemctl disable --now oci-retry.timer", guard)
        self.assertIn('!= GUARD_OK*', guard)  # anything but a clear OK turns the timer off

    def test_guard_is_scheduled_after_the_pending_record_expires(self):
        enable = CTL.split("  enable)", 1)[1].split(";;", 1)[0]
        minutes = int(re.search(r"--on-active=(\d+)min", enable).group(1))
        self.assertGreater(minutes, micro.PENDING_MINUTES)
        self.assertLessEqual(timedelta(minutes=micro.PENDING_MINUTES), micro.PENDING_MAX)

    def test_guard_leaves_active_and_unexpired_pending_alone(self):
        self.assertEqual(self.root("activation-guard")[1], "GUARD_OK · ACTIVE")
        self.write("activation.json", pending(RUN_NOW))
        self.assertEqual(self.root("activation-guard")[1], "GUARD_OK · PENDING_ACTIVATION")
        self.assertTrue((self.config / "activation.json").exists())

    def test_duplicate_requests_change_nothing(self):
        before = (self.config / "activation.json").read_text()
        code, output = self.root("activation-pending")           # already ACTIVE
        self.assertEqual((code, output.split(" · ")[0]), (3, "ACTIVATION_REFUSED"))
        code, output = self.root("activation-confirm")
        self.assertEqual((code, output.split(" · ")[0]), (0, "ACTIVATION_ALREADY_ACTIVE"))
        self.assertEqual((self.config / "activation.json").read_text(), before)
        (self.config / "activation.json").unlink()
        self.assertEqual(self.root("activation-pending")[0], 0)   # DISABLED -> PENDING
        first = (self.config / "activation.json").read_text()
        self.assertEqual(self.root("activation-pending")[0], 3)   # a second request
        self.assertEqual((self.config / "activation.json").read_text(), first)
        self.assertEqual(self.root("activation-confirm")[1].split(" · ")[0], "ACTIVATION_CONFIRMED")
        self.assertEqual(micro.activation_record(self.paths, self.clock)[0], "ACTIVE")

    def test_confirm_after_expiry_is_refused(self):
        self.write("activation.json", pending(RUN_NOW - timedelta(minutes=11)))
        code, output = self.root("activation-confirm")
        self.assertEqual(code, 1)
        self.assertIn("PENDING_EXPIRED", output)
        self.assertEqual(self.go(), 0)
        self.assertEqual(self.made, 0)

    def test_damaged_or_odd_activation_record_never_runs(self):
        ok = json.loads((self.config / "activation.json").read_text())
        bad = ["{broken", "[]", "null", "", json.dumps({**ok, "state": "active"}),
               json.dumps({**ok, "github_disabled_confirmed": "yes"}),
               json.dumps({k: v for k, v in ok.items() if k != "confirmed_at"}),
               json.dumps({**ok, "activated_at": (RUN_NOW + timedelta(days=1)).isoformat()}),
               json.dumps({"activated_at": RUN_NOW.isoformat(), "github_disabled_confirmed": True}),
               json.dumps({**pending(RUN_NOW), "expires_at": (RUN_NOW + timedelta(days=30)).isoformat()}),
               json.dumps({**pending(RUN_NOW), "expires_at": "soon"}), "x" * 5000]
        for text in bad:
            (self.config / "activation.json").write_text(text)
            self.assertEqual(micro.activation_record(self.paths, RUN_NOW)[0], "ACTIVATION_INVALID", text[:40])
            self.assertEqual(self.go(), 1)
            self.assertEqual(self.made, 0)
        self.assertEqual(len(self.sent), 1)  # alerted once a day, not per tick
        self.assertEqual(self.root("activation-guard")[1], "GUARD_DISABLE · ACTIVATION_INVALID")

    def test_missing_or_damaged_state_file_never_runs(self):
        (self.state_dir / "state.json").write_text("{broken")
        self.assertEqual(self.go(), 1)
        self.assertEqual(self.made, 0)
        (self.state_dir / "state.json").unlink()
        self.assertEqual(self.go(), 1)
        self.assertEqual(self.made, 0)

    def test_records_are_written_atomically(self):
        (self.config / "activation.json").unlink()
        self.assertEqual(self.root("activation-pending")[0], 0)
        before = (self.config / "activation.json").read_text()
        with patch.object(os, "replace", side_effect=OSError("power lost")):
            with self.assertRaises(OSError):
                self.root("activation-confirm")
        self.assertEqual((self.config / "activation.json").read_text(), before)  # old or new, never half
        self.assertEqual(micro.activation_record(self.paths, self.clock)[0], "PENDING_ACTIVATION")

    def test_active_keeps_every_existing_limit(self):
        self.assertEqual(self.go(), 0)                      # ACTIVE: one bounded run
        self.assertEqual(self.api.submitted, ["PLAN", "APPLY"])
        self.assertEqual(self.sent, [])                     # plain capacity failure: no message
        self.api.errors["check_cost"] = retry.Halt("COST_LIMIT_REACHED")
        self.assertEqual(self.go(after=20), 1)              # cost limit: HALT, nothing submitted
        self.assertEqual(self.state()["halt"], "COST_LIMIT_REACHED")
        self.assertEqual(self.api.submitted, ["PLAN", "APPLY"])
        self.assertEqual(self.root("activation-state")[1], "ACTIVATION_STATE · HALTED")
        self.assertEqual(self.go(after=20), 0)              # halted: no further OCI call
        self.assertEqual(self.made, 0)
        self.assertEqual((micro.WAIT_SECONDS, micro.WORK_SECONDS), (11 * 60, 13 * 60))

    def test_disable_from_any_state_and_twice(self):
        for record in (None, pending(RUN_NOW), "{broken"):
            if isinstance(record, dict):
                self.write("activation.json", record)
            elif record:
                (self.config / "activation.json").write_text(record)
            for _ in range(2):
                code, output = self.root("activation-disable")
                self.assertEqual(code, 0)
                self.assertFalse((self.config / "activation.json").exists())
                self.assertEqual(self.root("activation-state")[1], "ACTIVATION_STATE · DISABLED")
            self.assertEqual(self.go(), 0)
            self.assertEqual(self.made, 0)
        self.assertEqual(json.loads((self.config / "disabled.json").read_text())["previous_state"],
                         "DISABLED")

    def test_status_shows_the_state(self):
        with patch.object(micro, "timer_state", return_value="active"):
            self.go("status")
        self.assertIn("활성화 상태 · ACTIVE", self.output.getvalue())


class ApprovalMonthTests(MicroCase):
    def test_approval_expires_at_the_utc_month_boundary(self):
        self.clock = datetime(2026, 11, 30, 23, 59, 30, tzinfo=timezone.utc)
        self.assertEqual(self.go(), 0)
        self.assertEqual(self.made, 1)                      # November: approved
        self.assertEqual(len(self.sent), 1)                 # and the reminder for December
        self.assertIn("2026-12 승인 등록 필요", self.sent[0])
        self.clock = datetime(2026, 12, 1, 0, 0, 30, tzinfo=timezone.utc)
        self.write("activation.json", json.loads((self.config / "activation.json").read_text()))
        self.assertEqual(self.go(), 0)                      # December 00:00 UTC = 09:00 KST
        self.assertEqual(self.made, 0)
        self.assertIn("APPROVAL_REQUIRED", self.last_line())
        self.assertEqual(len(self.sent), 2)
        self.assertIn("APPROVAL_REQUIRED · 2026-12 승인 없음", self.sent[1])
        self.go(after=20)
        self.assertEqual((self.made, len(self.sent)), (0, 2))  # no renewal, one alert a day
        self.approve("2026-11", "2026-12")
        self.go(after=20)
        self.assertEqual(self.made, 1)

    def test_only_this_and_next_utc_month_can_be_approved(self):
        def approve(*arguments):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), patch.object(retry, "utcnow", return_value=self.clock):
                return micro.command_approve(self.env, self.paths, list(arguments)), out.getvalue()
        self.assertEqual(approve("2026-12", "0", "0", "--reviewed")[0], 0)   # next month
        months = [item["month"] for item in json.loads((self.config / "approval.json").read_text())]
        self.assertEqual(months, ["2026-11", "2026-12"])                    # November kept
        for bad in (("2026-10", "0", "0", "--reviewed"), ("2027-01", "0", "0", "--reviewed"),
                    ("2026-13", "0", "0", "--reviewed"), ("2026-12", "-1", "0", "--reviewed"),
                    ("2026-12", "0", "0")):                                 # no explicit review
            self.assertEqual(approve(*bad)[0], 2, bad)
        self.assertEqual([item["month"] for item in json.loads(
            (self.config / "approval.json").read_text())], ["2026-11", "2026-12"])


class ActivationRunTests(unittest.TestCase):
    def ready(self, **kwargs):
        d, dep, fake, instance, waits = deployment("activate", **kwargs)
        dep.options = dict(dep.options, telegram_code=verified(fake))
        return d, dep, fake, instance, waits

    def confirms(self, fake):
        return sum("confirm-activation" in c for c in fake.commands)

    def test_connection_lost_before_the_confirmation_leaves_a_safe_server(self):
        d, dep, fake, instance, waits = self.ready()
        original = fake.run

        def run_(command, stdin=None, timeout=600):
            result = original(command, stdin, timeout)
            if "oci-retryctl enable --github-disabled" in command:
                fake.online = False                          # the session dies right here
            return result
        fake.run = run_
        self.assertIsNotNone(run(dep))
        self.assertEqual(self.confirms(fake), 0)
        fake.online = True
        self.assertEqual(fake.activation_state(), "PENDING_ACTIVATION")   # never ACTIVE
        fake.now = NOW + timedelta(minutes=12)                # nobody came back
        self.assertEqual(fake.activation_state(), "PENDING_EXPIRED")
        fake.run("sudo -n oci-retryctl guard")                # the server's own transient timer
        self.assertEqual((fake.timer_on, fake.activation_state()), (False, "DISABLED"))
        self.assertTrue(any("PENDING_EXPIRED" in m for m in fake.telegram_messages))

    def test_lost_confirmation_answer_is_checked_on_the_server_not_sent_again(self):
        d, dep, fake, instance, waits = self.ready()
        fake.confirm = "lost"                                 # applied, but the answer never arrived
        self.assertIsNone(run(dep), dry.text(d)[-1500:])
        self.assertEqual(self.confirms(fake), 1)
        self.assertIn("확정 응답 유실 → 서버 상태를 직접 확인", dry.text(d))
        self.assertEqual((fake.timer, fake.activation_state()), ("enabled", "ACTIVE"))
        self.assertNotIn("sudo -n oci-retryctl disable", fake.commands)

    def test_lost_confirmation_that_was_not_applied_is_rolled_back(self):
        d, dep, fake, instance, waits = self.ready()
        fake.confirm = "lost-unapplied"
        self.assertIn("활성화를 확정하지 못해 되돌렸습니다", str(run(dep)))
        self.assertEqual(self.confirms(fake), 1)              # never a second confirmation
        self.assertEqual((fake.timer_on, fake.activation_state()), (False, "DISABLED"))

    def test_lost_answer_and_unreachable_server_does_nothing_more(self):
        for applied in ("lost", "lost-unapplied"):
            d, dep, fake, instance, waits = self.ready()
            fake.confirm = applied
            fake.state_query_fails = True
            error = run(dep)
            self.assertIn("확정을 다시 보내지 않음", str(error))
            self.assertEqual(self.confirms(fake), 1)
            self.assertNotIn("sudo -n oci-retryctl disable", fake.commands)
            fake.state_query_fails = False
            fake.online = True
            fake.now = NOW + timedelta(minutes=12)
            fake.run("sudo -n oci-retryctl guard")            # what the server then does alone
            expected = ("ACTIVE", True) if applied == "lost" else ("DISABLED", False)
            self.assertEqual((fake.activation_state(), fake.timer_on), expected)

    def test_second_activation_request_changes_nothing(self):
        d, dep, fake, instance, waits = self.ready()
        fake.program("activation-pending")                    # an earlier run left it pending
        error = run(dep)
        self.assertIn("활성화 상태 DISABLED", str(error))
        self.assertNotIn("sudo -n oci-retryctl enable --github-disabled", fake.commands)
        self.assertEqual(fake.activation_state(), "PENDING_ACTIVATION")

    def test_host_hardening_runs_before_the_gates(self):
        d, dep, fake, instance, waits = self.ready()
        self.assertIsNone(run(dep), dry.text(d)[-1500:])
        report = dry.text(d)
        self.assertFalse(fake.rpcbind)
        self.assertIn("rpcbind.socket·service 비활성화 · 수신 종료 확인", report)
        self.assertIn("env 파일 · 600 root:root · 서비스 계정 직접 읽기 차단 · "
                      "TELEGRAM_BOT_TOKEN=<set> TELEGRAM_CHAT_ID=<set>", report)
        commands = fake.commands
        self.assertLess(commands.index("sudo -n systemctl disable --now rpcbind.socket rpcbind.service"),
                        commands.index("sudo -n oci-retryctl enable --github-disabled"))
        for command in commands:
            self.assertNotRegex(command, r"apt(-get)? (remove|purge)|iptables -[AIDF]|ufw ")

    def test_nfs_in_use_keeps_rpcbind_and_still_activates(self):
        d, dep, fake, instance, waits = self.ready()
        fake.nfs_mounts = 1
        self.assertIsNone(run(dep), dry.text(d)[-1500:])
        self.assertTrue(fake.rpcbind)
        self.assertIn("사용 중일 수 있어 rpcbind를 끄지 않음", dry.text(d))
        self.assertNotIn("sudo -n systemctl disable --now rpcbind.socket rpcbind.service", fake.commands)

    def test_open_port_or_loose_env_file_blocks_activation(self):
        for change, word in ((lambda f: setattr(f, "rpcbind_stops", False), "포트 111 정리"),
                             (lambda f: setattr(f, "env_mode", "644 root:root"), "env 파일 root 전용"),
                             (lambda f: setattr(f, "env_readable", True), "env 파일 root 전용")):
            d, dep, fake, instance, waits = self.ready()
            change(fake)
            self.assertIn(word, str(run(dep)))
            self.assertNotIn("sudo -n oci-retryctl enable --github-disabled", fake.commands)
            self.assertEqual(fake.activation_state(), "DISABLED")

    def test_receipt_code_is_never_in_the_report(self):
        d, dep, fake, instance, waits = self.ready()
        code = dep.options["telegram_code"]
        self.assertIsNone(run(dep))
        self.assertNotIn(code, dry.text(d))
        self.assertFalse(any(code in command for command in fake.commands))
        self.assertEqual(len(fake.telegram_messages), 1)      # the earlier test message only


def stop_run(fake=None, jobs=(), rm_error=None):
    import oci

    d, instance = installed()
    d.plan_kind = "deactivate"
    code, digest = d.dry_run()
    assert code == 0, dry.text(d)
    requests = d.requests()
    d.oci = NS(core=oci.core, identity=oci.identity, util=oci.util)
    d.rm.list_jobs.return_value = dry.page(*jobs)
    if rm_error:
        d.rm.list_jobs.side_effect = rm_error
    fake = fake or FakeMicro(resume=True, timer="enabled")
    fake.source = instance
    dep = deploy.Deployment(d, requests, digest, FakeKey(), remote=fake, sleep=lambda s: None,
                            clock=lambda: NOW)
    error = None
    try:
        code = dep.run(NOW)
    except deploy.Stop as stop:
        error, code = stop, 1
    return d, dep, fake, instance, code, error


class DeactivateTests(unittest.TestCase):
    def test_stops_an_active_micro_and_verifies_it(self):
        d, dep, fake, instance, code, error = stop_run()
        self.assertEqual((code, error), (0, None), dry.text(d)[-1500:])
        self.assertEqual((fake.timer_on, fake.activation_state()), (False, "DISABLED"))
        report = dry.text(d)
        self.assertIn("중단 검증 · 타이머 disabled/inactive · 재시도 서비스 inactive · 활성화 기록 없음", report)
        self.assertIn("원격 중단 · DISABLED 확인 · 새 Plan·Apply는 제출되지 않음", report)
        self.assertIn("4 같은 키로 새 접속 · 거부 확인", report)
        self.assertNotIn(deploy.KEY_METADATA, instance.metadata)
        for command in fake.commands:                         # nothing but the stop
            self.assertNotRegex(command, r"oci-retryctl (check|security|approve|telegram|enable|"
                                         r"confirm)|install\.sh")

    def test_repeating_it_is_safe(self):
        d, dep, fake, instance, code, error = stop_run()
        again = FakeMicro(resume=True)                        # already DISABLED
        d2, dep2, fake2, instance2, code2, error2 = stop_run(again)
        self.assertEqual((code2, error2), (0, None), dry.text(d2)[-1500:])
        self.assertEqual(fake2.activation_state(), "DISABLED")
        third = stop_run(fake2)                               # and once more on the same server
        self.assertEqual(third[4:], (0, None))

    def test_run_in_progress_is_let_finish_on_its_own(self):
        fake = FakeMicro(resume=True, timer="enabled")
        fake.service_state = "active"
        original = fake.run
        checks = []

        def run(command, stdin=None, timeout=600):
            if command == "systemctl is-active oci-retry.service":
                checks.append(1)
                if len(checks) >= 4:                  # the run ends by itself after 3 waits
                    fake.service_state = "inactive"
            return original(command, stdin, timeout)
        fake.run = run
        d, dep, fake, instance, code, error = stop_run(fake)
        self.assertEqual((code, error), (0, None), dry.text(d)[-1500:])
        self.assertNotIn("sudo -n oci-retryctl stop-now", fake.commands)
        self.assertIn("진행 중이던 실행 · 스스로 끝남 · 60초 기다림", dry.text(d))
        self.assertEqual(fake.activation_state(), "DISABLED")

    def test_run_in_progress_is_stopped_but_accepted_jobs_are_not_cancelled(self):
        fake = FakeMicro(resume=True, timer="enabled")
        fake.service_state = "active"
        jobs = [NS(operation="APPLY", lifecycle_state="IN_PROGRESS", time_created=NOW,
                   display_name="oci-micro-20261126T120000-apply"),
                NS(operation="PLAN", lifecycle_state="SUCCEEDED", time_created=NOW, display_name="x")]
        d, dep, fake, instance, code, error = stop_run(fake, jobs)
        self.assertEqual((code, error), (0, None), dry.text(d)[-1500:])
        self.assertIn("sudo -n oci-retryctl stop-now", fake.commands)
        report = dry.text(d)
        self.assertIn(f"{deploy.DEACTIVATE_WAIT_S}초 기다려도 끝나지 않아 종료 요청", report)
        self.assertIn("이미 OCI에 접수된 Job은 취소되지 않음", report)
        self.assertIn("진행 중인 OCI Job · 1건 · 타이머를 꺼도 취소되지 않고 OCI에서 끝까지 진행됩니다", report)
        self.assertIn("Job · APPLY · IN_PROGRESS", report)
        d.rm.cancel_job.assert_not_called()
        d.rm.create_job.assert_not_called()

    def test_telegram_outage_expired_approval_and_broken_check_do_not_block_it(self):
        fake = FakeMicro(resume=True, timer="enabled", check_failures=99, check_mode="python")
        fake.telegram_ok = False
        (fake.config / "approval.json").write_text("[]")      # no approval at all
        d, dep, fake, instance, code, error = stop_run(fake, rm_error=TimeoutError())
        self.assertEqual((code, error), (0, None), dry.text(d)[-1500:])
        self.assertEqual(fake.activation_state(), "DISABLED")
        self.assertIn("진행 중인 OCI Job · 미확인 · TimeoutError", dry.text(d))  # reported, not fatal

    def test_plan_needs_only_the_micro(self):
        d = dry.fake()
        oci_fakes(d, existing=True)
        d.plan_kind = "deactivate"
        # things that stop every other plan: cost, an A1 server, a job in progress, no IAM yet
        d.usage.request_summarized_usages.return_value.data = NS(items=[NS(
            computed_amount=3.0, sku_name="Paid", unit="x", currency="SGD", computed_quantity=1)])
        d.rm.list_jobs.return_value = dry.page(NS(id="j", operation="APPLY",
                                                  lifecycle_state="IN_PROGRESS", time_created=NOW))
        d.env["OCI_RETRY_ENABLED"] = "true"
        code, digest = d.dry_run()
        self.assertEqual(code, 0, dry.text(d))
        plan = d.requests()
        self.assertEqual(plan["mode"], "deactivate")
        self.assertNotIn("subnet_id", plan["instance"])
        self.assertIn("cancel an OCI job", plan["never"])
        self.assertIn("점검·Telegram·승인 상태와 무관", dry.text(d))
        d.usage.request_summarized_usages.assert_not_called()
        d.rm.get_stack.assert_not_called()
        empty = dry.fake()
        empty.plan_kind = "deactivate"
        self.assertEqual(empty.dry_run(), (1, None))           # no Micro: nothing to stop

    def test_failed_stop_is_reported_as_failed(self):
        fake = FakeMicro(resume=True, timer="enabled")
        original = fake.run

        def run_(command, stdin=None, timeout=600):
            if "oci-retryctl disable" in command:
                fake.commands.append(command)
                return 1, b"failed"
            return original(command, stdin, timeout)
        fake.run = run_
        d, dep, fake, instance, code, error = stop_run(fake)
        self.assertIn("원격 중단을 확인하지 못했습니다", str(error))
        self.assertNotIn(deploy.KEY_METADATA, instance.metadata)  # the key is still cleaned up

    def test_guard_admits_no_job_cancel_delete_or_iam(self):
        import oci

        d, instance = installed()
        d.plan_kind = "deactivate"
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
                      lambda: compute.instance_action(MICRO, "STOP"),
                      lambda: identity.delete_policy("p")):
            with self.assertRaises(probe.ReadOnlyViolation):
                write()
        sent.assert_not_called()


def approve_plan(month, now=NOW, hours=None, storage=50):
    d, instance = installed()
    d.now = now
    d.plan_kind, d.approve_month = "approve", month
    if hours:
        d.usage.request_summarized_usages.return_value.data = NS(items=[
            NS(computed_amount=0, sku_name="Ampere A1 OCPU", unit="OCPU HOURS", currency="SGD",
               computed_quantity=hours[0]),
            NS(computed_amount=0, sku_name="Ampere A1 Memory", unit="GB HOURS", currency="SGD",
               computed_quantity=hours[1])])
    d.storage.list_boot_volumes.return_value = dry.page(NS(size_in_gbs=storage,
                                                           lifecycle_state="AVAILABLE"))
    code, digest = d.dry_run()
    return d, instance, code, digest


class ApproveTests(unittest.TestCase):
    def test_this_month_uses_measured_usage_and_next_month_starts_at_zero(self):
        d, _, code, november = approve_plan("2026-11", hours=(7.2, 40.1))
        self.assertEqual(code, 0, dry.text(d))
        plan = d.requests()
        self.assertEqual((plan["approval"]["month"], plan["approval"]["ocpu_hours"],
                          plan["approval"]["gb_hours"]), ("2026-11", 8, 41))   # rounded up
        d, _, code, december = approve_plan("2026-12", hours=(7.2, 40.1))
        self.assertEqual(code, 0, dry.text(d))
        plan = d.requests()
        self.assertEqual((plan["approval"]["ocpu_hours"], plan["approval"]["gb_hours"]), (0, 0))
        self.assertNotIn("install", plan["steps"])
        self.assertEqual(plan["steps"][-3:], ["approve", "read_back", "revoke_key"])
        self.assertNotEqual(november, december)                # the approved hash names the month
        self.assertIn("2026-12 사용량 승인 기록(OCPU 0시간·GB 0시간)", dry.text(d))

    def test_past_far_or_malformed_months_are_refused(self):
        for month in ("2026-10", "2027-01", "2025-12", "2026-13", "2026-1", "12-2026", "", None,
                      "2026-12; rm -rf /"):
            d, _, code, digest = approve_plan(month)
            self.assertEqual((code, digest), (1, None), month)
            self.assertIn("받을 수 없습니다", dry.text(d))

    def test_month_boundary_follows_utc_across_the_year_end(self):
        self.assertEqual(deploy.approvable_months(datetime(2026, 11, 30, 23, 59, tzinfo=timezone.utc)),
                         ("2026-11", "2026-12"))
        self.assertEqual(deploy.approvable_months(datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)),
                         ("2026-12", "2027-01"))
        late = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)   # 2027-01-01 08:59 KST
        self.assertEqual(deploy.approvable_months(late), ("2026-12", "2027-01"))
        d, _, code, digest = approve_plan("2027-01", now=late)
        self.assertEqual(code, 0, dry.text(d))
        d, _, code, digest = approve_plan("2026-11", now=late)
        self.assertEqual(code, 1)

    def test_usage_or_storage_over_the_free_limit_is_refused(self):
        d, _, code, digest = approve_plan("2026-11", hours=(1500, 0))
        self.assertEqual(code, 1)
        self.assertIn("무료 한도 여유가 부족합니다", dry.text(d))
        d, _, code, digest = approve_plan("2026-12", storage=150)   # 150 + 100 > 200
        self.assertEqual(code, 1)
        d = installed()[0]
        d.plan_kind, d.approve_month = "approve", "2026-12"
        d.usage.request_summarized_usages.return_value.data = NS(items=[NS(
            computed_amount=0.5, sku_name="Paid", unit="x", currency="SGD", computed_quantity=1)])
        self.assertEqual(d.dry_run(), (1, None))                    # any cost stops it
        self.assertIn("이번 달 비용이 0이 아닙니다", dry.text(d))
        # the runner's rule is the server's rule
        from cost_guard import oci_headroom
        record = {"month": "2026-12", "oci_free_reviewed": True, "oci_ocpu_hours": 12, "oci_gb_hours": 72}
        first = datetime(2026, 12, 1, tzinfo=timezone.utc)
        self.assertTrue(oci_headroom(record, False, 50, first))
        self.assertTrue(deploy.month_headroom("2026-12", 12, 72, 50, NOW))
        self.assertFalse(deploy.month_headroom("2026-12", 13, 72, 50, NOW))

    def run_approve(self, month="2026-12", fake=None):
        import oci

        d, instance, code, digest = approve_plan(month)
        assert code == 0, dry.text(d)
        requests = d.requests()
        domains = d.oci.identity_domains.IdentityDomainsClient
        d.oci = NS(core=oci.core, identity=oci.identity, util=oci.util,
                   identity_domains=NS(models=oci.identity_domains.models,
                                       IdentityDomainsClient=domains))
        fake = fake or FakeMicro(check_failures=0, resume=True, timer="enabled")
        fake.source = instance
        dep = deploy.Deployment(d, requests, digest, FakeKey(), remote=fake, sleep=lambda s: None,
                                clock=lambda: NOW)
        return d, dep, fake, instance, run(dep)

    def test_records_the_month_keeps_the_other_and_touches_nothing_else(self):
        d, dep, fake, instance, error = self.run_approve()
        self.assertIsNone(error, dry.text(d)[-1500:])
        records = json.loads((fake.config / "approval.json").read_text())
        self.assertEqual([r["month"] for r in records], ["2026-11", "2026-12"])
        self.assertEqual(records[0], {"month": "2026-11", "oci_free_reviewed": True,
                                      "oci_ocpu_hours": 0, "oci_gb_hours": 0})
        self.assertIn("승인 기록 · 2026-12 · OCPU 0시간 · GB 0시간 · 기록 확인 · 기존 기록 보존", dry.text(d))
        self.assertIn("sudo -n oci-retryctl approve 2026-12 0 0 --reviewed", fake.commands)
        for command in fake.commands:
            self.assertNotRegex(command, r"install\.sh|oci-retryctl (enable|confirm|disable|telegram-set)")
        self.assertEqual(fake.activation_state(), "ACTIVE")    # an operating server stays as it is
        self.assertTrue(fake.revoked)

    def test_failed_check_or_unreadable_records_write_nothing(self):
        before = None
        fake = FakeMicro(check_failures=99, resume=True, check_mode="mode")
        before = (fake.config / "approval.json").read_text()
        d, dep, fake, instance, error = self.run_approve(fake=fake)
        self.assertIn("check FAIL", str(error))
        self.assertEqual((fake.config / "approval.json").read_text(), before)
        fake = FakeMicro(check_failures=0, resume=True)
        (fake.config / "approval.json").write_text("{broken")
        d, dep, fake, instance, error = self.run_approve(fake=fake)
        self.assertIn("기존 승인 기록을 읽지 못했습니다", str(error))
        self.assertFalse(any("oci-retryctl approve" in c for c in fake.commands))

    def test_entry_point_needs_the_month_for_approve_and_refuses_it_elsewhere(self):
        def main(text):
            with tempfile.NamedTemporaryFile("w", suffix="request") as handle:
                handle.write(text)
                handle.flush()
                with patch("builtins.print") as out, patch.object(
                        deploy, "run_apply", return_value=(0, [])) as run_apply:
                    code = deploy.main(["request", handle.name], env={})
            return code, " ".join(str(c.args[0]) for c in out.call_args_list if c.args), run_apply
        digest = "a" * 64
        for text in (f"mode=approve\nplan_sha256={digest}\n",
                     f"mode=approve\nplan_sha256={digest}\napprove_month=2026-1\n",
                     f"mode=verify\nplan_sha256={digest}\napprove_month=2026-12\n",
                     "mode=dry-run\nplan=verify\napprove_month=2026-12\n",
                     "mode=dry-run\nplan=approve\n"):
            code, output, run_apply = main(text)
            self.assertEqual(code, 2, text)
            run_apply.assert_not_called()
        code, output, run_apply = main(f"mode=approve\nplan_sha256={digest}\napprove_month=2026-12\n")
        self.assertEqual(run_apply.call_args.kwargs["options"]["approve_month"], "2026-12")
        for mode in ("approve", "deactivate"):
            self.assertEqual(main(f"mode={mode}\napprove_month=2026-12\n")[0], 2)  # hash required


class UnchangedGuardsTests(unittest.TestCase):
    def test_units_iam_and_schedule_are_untouched(self):
        import subprocess

        changed = subprocess.run(
            ["git", "diff", "--name-only", "d500dd1", "--", "deploy/*.service", "deploy/*.timer",
             "deploy/cloud-init.yaml", "deploy/install.sh", "deploy/oci-retry-keysync"],
            cwd=ROOT, capture_output=True, text=True)
        if changed.returncode == 0:
            self.assertEqual(changed.stdout.strip(), "")
        timer = (ROOT / "deploy/oci-retry.timer").read_text()
        self.assertIn("OnCalendar=*-*-* *:00/20:00", timer)
        statements = "\n".join(deploy.policy_statements("ocid1.ormstack.oc1..x"))
        self.assertNotRegex(statements, r"manage all-resources|INSTANCE_DELETE|to manage policies")
        self.assertEqual(len(deploy.policy_statements("x")), 11)


if __name__ == "__main__":
    unittest.main()
