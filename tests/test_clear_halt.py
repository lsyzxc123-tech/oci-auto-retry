"""mode=clear-halt and the policy comparison used after the policy was corrected by hand.

clear-halt releases a PERMISSION_ERROR halt and nothing else: no other reason, not while the
retry runs or a Stack job is in progress, and the records and the pending request stay as
they are. It never starts a run.
"""

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import micro_retry as micro  # noqa: E402
import oci_deploy as deploy  # noqa: E402
import oci_retry as retry  # noqa: E402
import test_oci_deploy as dry  # noqa: E402
from test_check_diagnostics import installed  # noqa: E402
from test_oci_deploy_step_b import MICRO, NOW, FakeKey  # noqa: E402
from test_update_mode import LiveMicro, records  # noqa: E402

KEYSYNC = (ROOT / deploy.KEYSYNC_FILE).read_text()
PENDING = {"name": "oci-micro-9cb19560", "operation": "PLAN", "time": "2026-11-27T05:01:15+00:00"}
FLAT = ("Allow dynamic-group oci-retry-micro to manage orm-jobs in tenancy where all "
        "{{target.stack.id = '{stack}', target.job.operation = '{operation}'}}")


def flat_form(stack):
    """The twelve statements registered on 2026-11-27 17:08 KST: one flat statement per
    operation with the stack condition. OCI refused CreateJob under it."""
    planned = deploy.policy_statements(stack)
    return planned[:7] + [FLAT.format(stack=stack, operation=op) for op in ("PLAN", "APPLY")] \
        + planned[8:]


class HaltedMicro(LiveMicro):
    """An ACTIVE Micro whose state file carries a halt, with the real clear-halt command."""

    def __init__(self, halt="PERMISSION_ERROR", pending=PENDING, **options):
        super().__init__(**options)
        self.keysync = KEYSYNC
        self.release = self.new_release
        state = {"version": 1, "runs": 31, "last": halt or "JOB_IN_PROGRESS"}
        if halt:
            state.update(halt=halt, halted_at="2026-11-27T05:01:15+00:00")
        if pending:
            state["pending"] = dict(pending)
        (self.state_dir / "state.json").write_text(json.dumps(state))
        self.clear_result = None

    def state(self):
        try:
            return json.loads((self.state_dir / "state.json").read_text())
        except ValueError:
            return {}

    def run(self, command, stdin=None, timeout=600):
        if self.online and "oci-retryctl clear-halt" in command:
            self.commands.append(command)
            if self.clear_result is not None:
                return self.clear_result
            paths = micro.Paths({"OCI_RETRY_CONFIG_DIR": str(self.config),
                                 "OCI_RETRY_STATE_DIR": str(self.state_dir)})
            import contextlib
            import io
            out = io.StringIO()
            with contextlib.redirect_stdout(out), patch.object(retry, "utcnow", return_value=self.now):
                code = micro.command_clear_halt({}, paths, command.split("clear-halt", 1)[1].split())
            return code, out.getvalue().encode()
        if self.online and "oci-retryctl activation-state" in command:
            self.commands.append(command)
            kind = "HALTED" if self.state().get("halt") else self.activation_state()
            return 0, f"ACTIVATION_STATE · {kind}\n".encode()
        return super().run(command, stdin, timeout)


def clear_run(fake=None, jobs=(), clock=NOW):
    import oci

    d, instance = installed()
    d.plan_kind = "clear-halt"
    code, digest = d.dry_run()
    assert code == 0, dry.text(d)
    requests = d.requests()
    d.oci = NS(core=oci.core, identity=oci.identity, util=oci.util)
    d.rm.list_jobs.return_value = dry.page(*jobs)
    fake = fake or HaltedMicro()
    fake.source = instance
    waits = []
    dep = deploy.Deployment(d, requests, digest, FakeKey(), remote=fake, sleep=waits.append,
                            clock=lambda: clock)
    error = None
    try:
        code = dep.run(NOW)
    except (deploy.Stop, deploy.RemoteError) as stop:
        error, code = stop, 1
    return NS(d=d, fake=fake, instance=instance, code=code, error=error, waits=waits,
              report=dry.text(d))


def cleared(fake):
    return [c for c in fake.commands if "oci-retryctl clear-halt" in c]


class PlanTests(unittest.TestCase):
    def test_plan_needs_only_the_micro_and_names_its_limits(self):
        d = dry.fake()
        from test_oci_deploy_step_b import oci_fakes
        oci_fakes(d, existing=True)
        d.plan_kind = "clear-halt"
        code, digest = d.dry_run()
        self.assertEqual(code, 0, dry.text(d))
        plan = d.requests()
        self.assertEqual((plan["mode"], plan["clear_halt"]["only_reason"]),
                         ("clear-halt", "PERMISSION_ERROR"))
        self.assertIn("server:oci-retryctl clear-halt --yes", plan["writes"])
        self.assertNotIn("--force", json.dumps(plan))
        for word in ("release any other halt", "start a run", "submit a Plan or an Apply",
                     "change IAM"):
            self.assertIn(word, plan["never"])
        self.assertIn("pending record", plan["clear_halt"]["kept"])
        d.usage.request_summarized_usages.assert_not_called()
        hashes = set()
        for kind in ("clear-halt", "deactivate", "diagnose"):
            other, _ = installed()
            other.plan_kind = kind
            hashes.add(other.dry_run()[1])
        self.assertEqual(len(hashes), 3)

    def test_guard_admits_only_the_key_and_the_console_capture(self):
        import oci

        d, instance = installed()
        d.plan_kind = "clear-halt"
        d.dry_run()
        allowed = deploy.step_b_allowlist(oci, d.requests(), FakeKey().public, {MICRO})
        self.assertEqual(set(allowed), {"update_instance", "capture_console_history",
                                        "delete_console_history"})

    def test_no_existing_mode_releases_a_halt(self):
        """Why this mode exists: disable removes only the activation record."""
        ctl = (ROOT / "deploy/oci-retryctl").read_text()
        disable = ctl.split("  disable)", 1)[1].split(";;", 1)[0]
        self.assertNotIn("clear-halt", disable)
        source = (ROOT / "scripts/micro_retry.py").read_text()
        body = source.split("def command_activation_disable", 1)[1].split("\ndef ", 1)[0]
        self.assertNotIn("halt", body)


class ClearHaltTests(unittest.TestCase):
    def test_permission_halt_is_released_and_everything_else_is_kept(self):
        fake = HaltedMicro()
        before = records(fake)
        run = clear_run(fake)
        self.assertEqual((run.code, run.error), (0, None), run.report[-2500:])
        state = fake.state()
        self.assertNotIn("halt", state)
        self.assertEqual(state["pending"], PENDING)            # the pending request is untouched
        self.assertEqual(state["runs"], 31)
        self.assertEqual(state["halt_history"][-1]["halt"], "PERMISSION_ERROR")
        self.assertEqual(records(fake), before)                # approvals, target, activation, env
        self.assertEqual((fake.activation_state(), fake.timer_on, fake.release),
                         ("ACTIVE", True, fake.new_release))
        self.assertEqual(cleared(fake), ["sudo -n oci-retryctl clear-halt --yes"])
        for command in fake.commands:
            self.assertNotRegex(command, r"oci-retryctl (enable|disable|confirm-activation|stop-now|"
                                         r"approve|telegram-|check)|systemctl (start|stop|restart) "
                                         r"oci-retry\.(timer|service)|install\.sh|--force")
        for line in ("해제 전 · 활성화 상태 HALTED · 타이머 enabled/active · 재시도 서비스 inactive · "
                     "HALT PERMISSION_ERROR · 대기 요청 PLAN · Job ID 없음",
                     "해제 직전 · 재시도 서비스 inactive · 진행 중 Stack Job 0건",
                     "HALT PERMISSION_ERROR 해제 · 대기 요청 PLAN 유지",
                     "해제 후 · 활성화 상태 ACTIVE · 타이머 enabled/active · HALT 없음",
                     "HALT 해제 · 완료", "4 같은 키로 새 접속 · 거부 확인"):
            self.assertIn(line, run.report)
        self.assertNotIn(deploy.KEY_METADATA, run.instance.metadata)
        run.d.rm.create_job.assert_not_called()

    def test_any_other_halt_reason_is_refused(self):
        for reason in ("SUCCESS", "PLAN_VALIDATION_FAILED", "SUBMIT_INVALID", "UNKNOWN_ERROR",
                       "MODE_CONFLICT", "AUTH_ERROR", "QUOTA_ERROR", "ALREADY_EXISTS", None):
            fake = HaltedMicro(halt=reason)
            state = (fake.state_dir / "state.json").read_bytes()
            run = clear_run(fake)
            self.assertIn("PERMISSION_ERROR일 때만 해제", str(run.error), reason)
            self.assertEqual(cleared(fake), [])
            self.assertEqual((fake.state_dir / "state.json").read_bytes(), state)
            self.assertTrue(fake.revoked)

    def test_running_retry_or_job_in_progress_means_nothing_is_released(self):
        busy = HaltedMicro()
        busy.service_state = "activating"
        job = NS(id="j", operation="APPLY", display_name="oci-micro-1", time_created=NOW,
                 lifecycle_state="IN_PROGRESS")
        for run in (clear_run(busy), clear_run(HaltedMicro(), jobs=[job])):
            self.assertIn("아무것도 바꾸지 않음", str(run.error))
            self.assertEqual(cleared(run.fake), [])
            self.assertEqual(run.fake.state()["halt"], "PERMISSION_ERROR")

    def test_unreadable_state_or_job_list_means_nothing_is_released(self):
        fake = HaltedMicro()
        (fake.state_dir / "state.json").write_text("not json")
        run = clear_run(fake)
        self.assertIn("해제 전 상태를 모두 읽지 못했습니다", str(run.error))
        self.assertEqual(cleared(fake), [])
        d, instance = installed()
        fake = HaltedMicro()
        with patch.object(deploy.Deployment, "jobs_in_progress", side_effect=TimeoutError()):
            with self.assertRaises(TimeoutError):
                clear_run(fake)
        self.assertEqual(cleared(fake), [])
        self.assertEqual(fake.state()["halt"], "PERMISSION_ERROR")

    def test_wrong_keysync_stops_before_anything_is_read_or_released(self):
        fake = HaltedMicro()
        fake.keysync = "old"
        run = clear_run(fake)
        self.assertIn("키 만료 장치를 확인하지 못했습니다", str(run.error))
        self.assertEqual(cleared(fake), [])
        self.assertFalse(any("install -m" in c for c in fake.commands))

    def test_refused_or_unconfirmed_release_is_reported_as_failed(self):
        fake = HaltedMicro()
        fake.clear_result = (1, "실행 중입니다. 끝난 뒤 다시 시도하세요.\n".encode())
        run = clear_run(fake)
        self.assertIn("HALT 해제를 확인하지 못했습니다", str(run.error))
        self.assertEqual(fake.state()["halt"], "PERMISSION_ERROR")
        self.assertNotIn("HALT 해제 · 완료", run.report)
        self.assertEqual(len(cleared(fake)), 1)                # never sent a second time

    def test_changed_pending_or_record_after_release_is_a_failure(self):
        fake = HaltedMicro()
        original = fake.run

        def run_(command, stdin=None, timeout=600):
            answer = original(command, stdin, timeout)
            if "oci-retryctl clear-halt" in command:
                state = fake.state()
                state.pop("pending")
                (fake.state_dir / "state.json").write_text(json.dumps(state))
            return answer
        fake.run = run_
        run = clear_run(fake)
        self.assertIn("pending", str(run.error))

    def test_not_released_just_before_a_timer_tick(self):
        from datetime import datetime, timezone

        near = datetime(2026, 11, 27, 6, 58, 30, tzinfo=timezone.utc)
        run = clear_run(clock=near)
        self.assertEqual((run.code, run.error), (0, None), run.report[-1500:])
        self.assertIn(90 + deploy.BOUNDARY_SETTLE_S, run.waits)

    def test_next_tick_after_release_follows_the_existing_pending_rules(self):
        """The released Micro does not resubmit at once: the unseen Plan request waits out its
        30 minutes first (the shipped runner, fake OCI)."""
        from test_micro_retry import MicroCase, NOW as RUN_NOW

        class Case(MicroCase):
            def runTest(self):
                pass
        case = Case()
        case.setUp()
        self.addCleanup(case.doCleanups)
        pending = {"name": "oci-micro-refused", "operation": "PLAN", "time": RUN_NOW.isoformat()}
        (case.state_dir / "state.json").write_text(json.dumps(
            {"version": 1, "halt": "PERMISSION_ERROR", "pending": pending}))
        self.assertEqual(case.go(), 0)
        self.assertIn("STOPPED", case.last_line())
        self.assertEqual(case.go("clear-halt", after=1), 2)    # needs --yes: nothing happens
        with patch.object(sys, "argv", ["x"]):
            code = micro.command_clear_halt(case.env, case.paths, ["--yes"])
        self.assertEqual(code, 0)
        self.assertEqual(case.state()["pending"], pending)
        self.assertEqual(case.go(after=19), 0)                 # 20 minutes old: still waiting
        self.assertEqual((case.api.submitted, case.state()["pending"]), ([], pending))
        self.assertEqual(case.go(after=20), 0)                 # 40 minutes: released, not resent
        self.assertEqual(case.api.submitted, [])
        self.assertNotIn("pending", case.state())
        self.assertEqual(case.go(after=20), 0)                 # the tick after that plans once
        self.assertEqual(case.api.submitted.count("PLAN"), 1)


class PolicyComparisonTests(unittest.TestCase):
    STACK = "ocid1.ormstack.oc1.ap-osaka-1.aaaaaaaafixturestackid"

    def test_plan_is_eleven_statements_with_the_documented_job_statement(self):
        planned = deploy.policy_statements(self.STACK)
        self.assertEqual(len(planned), 11)
        self.assertEqual(planned[7],
                         "Allow dynamic-group oci-retry-micro to manage orm-jobs in tenancy where any "
                         "{target.job.operation = 'PLAN', target.job.operation = 'APPLY'}")
        self.assertNotIn(self.STACK, planned[7])

    def test_registered_policy_is_compared_statement_by_statement(self):
        planned = deploy.policy_statements(self.STACK)
        self.assertEqual(deploy.policy_diff(planned, self.STACK), ([], []))
        self.assertEqual(deploy.policy_diff(list(reversed(planned)), self.STACK), ([], []))
        missing, extra = deploy.policy_diff(flat_form(self.STACK), self.STACK)
        self.assertEqual((missing, len(extra)), ([planned[7]], 2))
        typo = [s.replace("'APPLY'", "'APLLY'") for s in planned]
        missing, extra = deploy.policy_diff(typo, self.STACK)
        self.assertEqual((len(missing), len(extra)), (1, 1))
        self.assertIn("APLLY", extra[0])
        spacing = [s.replace("= 'PLAN'", "='PLAN'") for s in planned]
        self.assertEqual(len(deploy.policy_diff(spacing, self.STACK)[0]), 1)   # reported, not guessed

    def inspect(self, statements):
        d, instance = installed()
        d.identity.list_policies.return_value = dry.page(NS(
            name=deploy.POLICY_NAME, statements=statements, lifecycle_state="ACTIVE", time_created=NOW))
        with patch.object(deploy, "network_exposure", lambda *a, **k: None):
            try:
                deploy.inspect(d)
            except Exception:
                pass
        return dry.text(d)

    def test_inspect_reports_what_differs_with_identifiers_masked(self):
        planned = deploy.policy_statements(dry.STACK)
        self.assertIn("문장 11개(계획 11개) · 계획과 같음", self.inspect(planned))
        report = self.inspect(flat_form(dry.STACK))
        self.assertIn("문장 12개(계획 11개) · 계획과 다름", report)
        self.assertEqual(report.count("계획에 있는데 등록되지 않은 문장"), 1)
        self.assertEqual(report.count("등록됐는데 계획에 없는 문장"), 2)
        self.assertNotIn(dry.STACK, report)
        duplicate = planned + [planned[0]]
        self.assertIn("문장 12개(계획 11개) · 계획과 다름", self.inspect(duplicate))

    def test_difference_is_located_without_showing_the_ocid(self):
        plan = FLAT.format(stack=self.STACK, operation="PLAN")   # a statement that carries an OCID
        secret = self.STACK.split(".")[-1]

        def lines(registered):
            strict, meaning, text = deploy.statement_difference(plan, registered)
            self.assertNotIn(secret, "\n".join(text))
            return strict, meaning, "\n".join(text)
        self.assertEqual(lines(plan)[:2], (True, True))
        strict, meaning, text = lines(plan.replace("stack.id = '", "stack.id =\u00a0'"))
        self.assertEqual((strict, meaning), (False, True))     # a no-break space, same meaning
        self.assertIn("OCID 밖", text)
        self.assertIn("U+00A0 NO-BREAK SPACE", text)
        self.assertIn("계획 일반 공백(U+0020)", text)
        self.assertIn("같은 값", text)
        strict, meaning, text = lines(plan + " ")
        self.assertEqual((strict, meaning), (False, True))
        self.assertIn("줄 앞·끝 공백 · 끝에 있음", text)
        strict, meaning, text = lines(plan.replace("stack.id = '", "stack.id =  '"))
        self.assertEqual((strict, meaning), (False, True))     # two spaces
        other = plan.replace("fixturestackid", "fixturestackiD")
        strict, meaning, text = lines(other)
        self.assertEqual((strict, meaning), (False, False))
        self.assertIn("OCID 안", text)
        self.assertIn("다른 값 · 대소문자만 다름", text)
        self.assertIn("글자는 표시하지 않음", text)
        shorter = plan.replace("fixturestackid", "fixturestacki")
        self.assertIn(f"길이 계획 {len(self.STACK)}자 / 등록 {len(self.STACK) - 1}자", lines(shorter)[2])
        strict, meaning, text = lines(plan.replace("'PLAN'", "\u2018PLAN\u2019"))
        self.assertEqual((strict, meaning), (False, False))    # curly quotes change the meaning
        self.assertIn("U+2018 LEFT SINGLE QUOTATION MARK", text)
        self.assertEqual(lines(plan.replace("id = '", "id ='"))[:2], (False, False))  # a missing space

    def test_inspect_gives_both_verdicts_and_separates_fact_from_estimate(self):
        planned = deploy.policy_statements(dry.STACK)
        spaced = [s.replace("operation = 'PLAN'", "operation =\u00a0'PLAN'") for s in planned]
        report = self.inspect(spaced)
        self.assertIn("계획과 다름", report)
        self.assertIn("판정(확인된 사실) · 엄격 비교 불일치 1문장 · 의미 비교 모두 일치", report)
        self.assertIn("판정(추정) · 공백 차이뿐이라 OCI 동작에는 영향이 없을 가능성이 높음", report)
        self.assertEqual(report.count("U+00A0 NO-BREAK SPACE"), 2)
        self.assertNotIn(dry.STACK, report)
        wrong = [s.replace("'APPLY'", "'APLLY'") for s in planned]
        report = self.inspect(wrong)
        self.assertIn("의미 비교 불일치 있음", report)
        self.assertIn("판정(추정) · 문장의 뜻이 계획과 다를 수 있음 · 수정 필요", report)
        self.assertNotIn("판정", self.inspect(planned))

    def test_plans_that_need_the_policy_stop_while_it_differs(self):
        planned = deploy.policy_statements(dry.STACK)
        for statements, expected in ((flat_form(dry.STACK), 1), (list(reversed(planned)), 0)):
            d, _ = installed()
            d.identity.list_policies.return_value = dry.page(NS(
                name=deploy.POLICY_NAME, statements=statements))
            d.plan_kind = "verify"
            self.assertEqual(d.dry_run()[0], expected, dry.text(d)[-600:])


if __name__ == "__main__":
    unittest.main()
