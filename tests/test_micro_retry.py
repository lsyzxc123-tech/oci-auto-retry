"""AMD Micro runner end to end: real LocalState files, a fake OCI API, mocked Telegram.

No test reaches OCI, the instance metadata service or Telegram.
"""

import contextlib
import io
import json
import signal
import subprocess
import sys
import tempfile
import textwrap
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import micro_retry as micro  # noqa: E402
import oci_retry as retry  # noqa: E402
import test_oci_retry as base  # noqa: E402

TOKEN = "123456:SECRETTOKENMARKER"
NOW = datetime(2026, 11, 26, 6, 0, tzinfo=timezone.utc)
SERVER = {"name": "arm", "region": retry.REGION, "ocpus": 2, "ram_gb": 12, "boot_gb": 100,
          "ip": "203.0.113.7", "state": "RUNNING", "created_at": NOW.isoformat(),
          "confirmed_at": NOW.isoformat()}


class FakeOCI:
    """Resource Manager and inventory behaviour for the bounded runner."""

    stack_id = "stack"

    def __init__(self, apply_result="capacity"):
        self.apply_result = apply_result
        self.submitted = []
        self.records = {}
        self.instances = []
        self.extra_jobs = []
        self.errors = {}

    def raise_for(self, name):
        error = self.errors.get(name)
        if error:
            raise error

    def inspect(self, target):
        self.raise_for("inspect")
        return list(self.instances), bool(self.instances), [], []

    def jobs(self):
        self.raise_for("jobs")
        return list(self.records.values()) + list(self.extra_jobs)

    def job(self, job_id):
        record = self.records[job_id]
        if record.operation == "PLAN":
            record.lifecycle_state = "SUCCEEDED"
        elif self.apply_result == "capacity":
            record.lifecycle_state = "FAILED"
        else:
            record.lifecycle_state = "SUCCEEDED"
            self.instances = [NS(lifecycle_state="RUNNING")]
        return record

    def prepare(self, operation, name, plan_id=None):
        self.raise_for("prepare")

    def submit(self, operation, name, plan_id=None):
        self.raise_for("submit")
        self.submitted.append(operation)
        record = NS(id=name, operation=operation, lifecycle_state="ACCEPTED", display_name=name,
                    stack_id="stack", time_created=retry.utcnow())
        self.records[name] = record
        return record

    def check_cost(self, *args):
        self.raise_for("check_cost")

    def reviewed_archive(self, *args):
        pass

    def validate(self, *args):
        pass

    def failure(self, job_id):
        return "CAPACITY_UNAVAILABLE"

    def inspect_instance(self, instance, target):
        return dict(SERVER)


class MicroCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.config, self.state_dir, self.runtime = root / "etc", root / "state", root / "run"
        for directory in (self.config, self.state_dir, self.runtime):
            directory.mkdir()
        self.env = {"OCI_RETRY_CONFIG_DIR": str(self.config),
                    "OCI_RETRY_STATE_DIR": str(self.state_dir),
                    "OCI_RETRY_RUNTIME_DIR": str(self.runtime),
                    "OCI_STACK_ID": "ocid1.ormstack.oc1.ap-osaka-1.fixture",
                    "TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_CHAT_ID": "42"}
        self.paths = micro.Paths(self.env)
        self.write("target.json", base.TARGET)
        self.approve("2026-11")
        self.write("activation.json", {
            "state": "ACTIVE", "requested_at": (NOW - timedelta(hours=1, minutes=1)).isoformat(),
            "activated_at": (NOW - timedelta(hours=1)).isoformat(),
            "confirmed_at": (NOW - timedelta(hours=1)).isoformat(),
            "github_disabled_confirmed": True})
        (self.state_dir / "state.json").write_text('{"version": 1}\n')
        self.api = FakeOCI()
        self.sent = []
        self.output = io.StringIO()
        self.clock = NOW
        sleep = patch.object(retry.time, "sleep")
        self.slept = sleep.start()
        self.addCleanup(sleep.stop)
        # The quick in-run resend after an Apply 429 has its own tests (QuickResendTests); the
        # others keep testing the path a run takes when no quick resend is possible.
        quick = patch.object(micro, "QUICK_RESENDS", 0)
        quick.start()
        self.addCleanup(quick.stop)

    def write(self, name, data):
        (self.config / name).write_text(json.dumps(data))

    def approve(self, *months):
        self.write("approval.json", [{"month": month, "oci_free_reviewed": True,
                                      "oci_ocpu_hours": 0, "oci_gb_hours": 0} for month in months])

    def state(self):
        return json.loads((self.state_dir / "state.json").read_text())

    def go(self, command="run", after=0, api=None, factory=None):
        self.clock = self.clock + timedelta(minutes=after)

        def send(request, timeout):
            if "api.telegram.org" in request.full_url:
                self.sent.append(json.loads(request.data)["text"])
                return contextlib.nullcontext()
            raise AssertionError("unexpected network request")

        make = factory or (lambda oci_env, deadline: api or self.api)
        with patch.object(retry, "utcnow", return_value=self.clock), \
                patch.object(retry, "open_request", side_effect=send), \
                patch.object(micro, "make_api", side_effect=make) as made, \
                contextlib.redirect_stdout(self.output):
            code = micro.main([command], self.env)
        self.made = made.call_count
        return code

    def last_line(self):
        return self.output.getvalue().strip().splitlines()[-1]


class CycleTests(MicroCase):
    def test_capacity_run_does_one_plan_and_one_apply(self):
        self.assertEqual(self.go(), 0)
        self.assertEqual(self.api.submitted, ["PLAN", "APPLY"])
        state = self.state()
        self.assertEqual(state["last"], "CAPACITY_UNAVAILABLE")
        self.assertEqual((state["runs"], state["attempts"]), (1, 1))
        self.assertNotIn("pending", state)
        self.assertNotIn("halt", state)
        self.assertTrue(all(name.startswith("oci-micro-") for name in self.api.records))
        self.assertEqual(self.sent, [])

    def test_success_records_halt_and_later_runs_never_touch_oci(self):
        self.api.apply_result = "success"
        self.assertEqual(self.go(), 0)
        state = self.state()
        self.assertEqual((state["halt"], state["server"]["ip"]), ("SUCCESS", "203.0.113.7"))
        self.assertIn("SUCCESS", self.sent[-1])
        self.assertIn("203.0.113.7", self.sent[-1])
        self.assertIn("oci-retryctl disable", self.sent[-1])
        for minutes in (20, 20, 60 * 24 * 40):  # also across a month change
            self.assertEqual(self.go(after=minutes), 0)
            self.assertEqual(self.made, 0)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("result=STOPPED", self.last_line())

    def test_fatal_error_halts_once_with_alert(self):
        self.api.errors["check_cost"] = retry.Halt("PLAN_VALIDATION_FAILED")
        self.assertEqual(self.go(), 1)
        self.assertEqual(self.state()["halt"], "PLAN_VALIDATION_FAILED")
        self.assertEqual(self.go(after=20), 0)
        self.assertEqual((self.made, len(self.sent)), (0, 1))

    def test_free_volume_limit_halts_before_any_job(self):
        self.api.errors["check_cost"] = retry.Halt("COST_LIMIT_REACHED")
        self.assertEqual(self.go(), 1)
        self.assertEqual(self.state()["halt"], "COST_LIMIT_REACHED")
        self.assertEqual(self.api.submitted, [])


class GuardTests(MicroCase):
    def test_not_activated_makes_no_oci_call(self):
        (self.config / "activation.json").unlink()
        self.assertEqual(self.go(), 0)
        self.assertEqual(self.made, 0)
        self.assertIn("NOT_ACTIVATED", self.last_line())
        self.write("activation.json", {"activated_at": NOW.isoformat()})  # unconfirmed
        self.go()
        self.assertEqual(self.made, 0)

    def test_invalid_config_makes_no_oci_call(self):
        self.write("target.json", {})
        self.assertEqual(self.go(), 1)
        self.assertEqual(self.made, 0)
        self.env["OCI_STACK_ID"] = "not-a-stack"
        self.write("target.json", base.TARGET)
        self.assertEqual(self.go(after=20), 1)
        self.assertEqual(len(self.sent), 1)  # alert once per day

    def test_missing_monthly_approval_waits_without_oci(self):
        self.approve("2026-10")
        for minutes in (0, 20, 20):
            self.assertEqual(self.go(after=minutes), 0)
            self.assertEqual(self.made, 0)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("approve 2026-11", self.sent[0])
        self.assertEqual(self.state()["last"], "APPROVAL_REQUIRED")
        self.assertNotIn("runs", self.state())
        self.go(after=60 * 24)
        self.assertEqual(len(self.sent), 2)  # next day

    def test_month_end_reminder_once_per_day_and_not_when_approved(self):
        self.clock = datetime(2026, 11, 29, 1, tzinfo=timezone.utc)
        self.go()
        self.go(after=20)
        reminders = [text for text in self.sent if "2026-12 승인 등록 필요" in text]
        self.assertEqual(len(reminders), 1)
        self.assertIn("2026-12-01 09:00:00 KST", reminders[0])
        self.approve("2026-11", "2026-12")
        self.go(after=60 * 24)
        self.assertEqual(len([t for t in self.sent if "승인 등록 필요" in t]), 1)

    def test_low_disk_makes_no_oci_call(self):
        with patch.object(micro, "free_mb", return_value=10):
            self.assertEqual(self.go(), 1)
            self.go(after=20)
        self.assertEqual(self.made, 0)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("DISK_LOW", self.sent[0])


class StateFileTests(MicroCase):
    def test_corrupt_state_is_preserved_and_blocks_oci(self):
        path = self.state_dir / "state.json"
        path.write_text('{"version": 1, "pending": {"name"')
        before = path.read_bytes()
        self.assertEqual(self.go(), 1)
        self.assertEqual(self.go(after=20), 1)
        self.assertEqual(self.made, 0)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("STATE_CORRUPT", self.sent[0])

    def test_missing_state_is_not_recreated(self):
        (self.state_dir / "state.json").unlink()
        self.assertEqual(self.go(), 1)
        self.assertFalse((self.state_dir / "state.json").exists())
        self.assertEqual(self.made, 0)

    def test_write_ahead_failure_submits_nothing(self):
        import local_state

        real = local_state.write_atomic
        calls = []

        def flaky(path, payload, mode=0o600):
            calls.append(path)
            if Path(path).name == "state.json" and len(calls) > 1:
                raise OSError(28, "No space left on device")
            return real(path, payload, mode)

        with patch.object(local_state, "write_atomic", side_effect=flaky):
            self.assertEqual(self.go(), 1)
        self.assertEqual(self.api.submitted, [])
        self.assertEqual(self.state()["runs"], 1)  # only the pre-OCI record was written
        self.assertNotIn("pending", self.state())
        self.assertIn("STATE_UNWRITABLE", self.sent[-1])

    def test_unwritable_first_record_blocks_oci(self):
        with patch.object(micro.LocalState, "save", side_effect=micro.StateError("STATE_UNWRITABLE")):
            self.assertEqual(self.go(), 1)
        self.assertEqual(self.made, 0)


class RecoveryTests(MicroCase):
    def test_forced_kill_after_write_ahead_is_reconciled_by_name(self):
        """SIGKILL during Apply submission (or a reboot) leaves a request that is never resent."""
        self.api.records["PLAN-1"] = NS(id="PLAN-1", operation="PLAN", lifecycle_state="SUCCEEDED",
                                        display_name="PLAN-1", stack_id="stack")
        self.approve("2026-11", retry.utcnow().strftime("%Y-%m"))  # the child runs on the real clock
        state = {"version": 1, "pending": {"name": "PLAN-1", "operation": "PLAN", "id": "PLAN-1",
                                           "time": retry.utcnow().isoformat()}}
        (self.state_dir / "state.json").write_text(json.dumps(state))
        script = textwrap.dedent(f"""
            import json, os, signal, sys
            sys.path.insert(0, {str(SCRIPTS)!r})
            import micro_retry as micro, oci_retry as retry
            from types import SimpleNamespace as NS
            class Api:
                stack_id = "stack"
                def inspect(self, target): return [], False, [], []
                def jobs(self): return []
                def job(self, job_id):
                    return NS(id=job_id, operation="PLAN", lifecycle_state="SUCCEEDED",
                              display_name="PLAN-1", stack_id="stack")
                def reviewed_archive(self, *a): pass
                def validate(self, *a): pass
                def check_cost(self, *a): pass
                def prepare(self, *a): pass
                def submit(self, operation, name, plan_id=None):
                    os.kill(os.getpid(), signal.SIGKILL)
            micro.make_api = lambda env, deadline: Api()
            micro.main(["run"], json.loads(sys.argv[1]))
        """)
        proc = subprocess.run([sys.executable, "-I", "-c", script, json.dumps(self.env)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, -signal.SIGKILL)
        pending = self.state()["pending"]
        self.assertEqual((pending["operation"], pending["plan_id"]), ("APPLY", "PLAN-1"))
        self.assertNotIn("id", pending)
        self.assertNotIn(TOKEN, proc.stdout + proc.stderr)

        # After restart the Apply is found by its recorded name and is never submitted again.
        name = pending["name"]
        self.api.records[name] = NS(id=name, operation="APPLY", lifecycle_state="IN_PROGRESS",
                                    display_name=name, stack_id="stack")
        self.api.job = lambda job_id: self.api.records[job_id]  # Apply still running
        with patch.object(micro, "WAIT_SECONDS", 0):
            self.assertEqual(self.go(after=20), 0)
        self.assertEqual(self.api.submitted, [])
        self.assertEqual(self.state()["pending"]["id"], name)
        self.assertEqual(self.state()["last"], "JOB_IN_PROGRESS")

    def test_unclear_apply_never_resubmitted_and_escalates_after_a_day(self):
        self.api.errors["submit"] = TimeoutError("sensitive-marker")
        self.api.records["PLAN-1"] = NS(id="PLAN-1", operation="PLAN", lifecycle_state="SUCCEEDED",
                                        display_name="PLAN-1", stack_id="stack")
        state = {"version": 1, "pending": {"name": "PLAN-1", "operation": "PLAN", "id": "PLAN-1",
                                           "time": NOW.isoformat()}}
        (self.state_dir / "state.json").write_text(json.dumps(state))
        self.api.records.pop("PLAN-1")  # the listing no longer shows anything of ours
        self.api.job = lambda job_id: NS(id=job_id, operation="PLAN", lifecycle_state="SUCCEEDED",
                                         display_name="PLAN-1", stack_id="stack")
        self.assertEqual(self.go(), 0)
        self.assertEqual(self.state()["last"], "JOB_IN_PROGRESS")
        self.assertEqual(self.state()["pending"]["operation"], "APPLY")
        self.api.errors.pop("submit")
        self.go(after=20)
        self.assertEqual(self.api.submitted, [])
        self.assertNotIn("halt", self.state())
        self.assertEqual(self.go(after=60 * 25), 1)
        self.assertEqual(self.state()["halt"], "UNKNOWN_ERROR")
        self.assertEqual(self.api.submitted, [])

    def test_concurrent_process_is_skipped(self):
        script = textwrap.dedent(f"""
            import sys, time
            sys.path.insert(0, {str(SCRIPTS)!r})
            from local_state import Lock
            with Lock({str(self.state_dir)!r}):
                print("locked", flush=True)
                time.sleep(60)
        """)
        proc = subprocess.Popen([sys.executable, "-I", "-c", script], stdout=subprocess.PIPE,
                                text=True)
        self.addCleanup(proc.kill)
        self.assertEqual(proc.stdout.readline().strip(), "locked")
        self.assertEqual(self.go(), 0)
        self.assertEqual(self.made, 0)
        self.assertIn("LOCKED", self.last_line())
        proc.kill()
        proc.wait()
        self.assertEqual(self.go(), 0)
        self.assertEqual(self.made, 1)


class ErrorTests(MicroCase):
    def test_instance_principal_unavailable_twice_then_halts(self):
        def unavailable(oci_env, deadline):
            raise retry.AuthUnavailable

        for _ in range(2):
            self.assertEqual(self.go(after=20, factory=unavailable), 0)
            self.assertNotIn("halt", self.state())
        self.assertEqual(self.state()["auth_unavailable"], 2)
        self.assertEqual(self.go(after=20, factory=unavailable), 1)
        self.assertEqual(self.state()["halt"], "AUTH_ERROR")
        self.assertEqual(len(self.sent), 1)

    def test_auth_unavailable_counter_resets_after_success(self):
        def unavailable(oci_env, deadline):
            raise retry.AuthUnavailable

        self.go(factory=unavailable)
        self.go(after=20)
        self.assertNotIn("auth_unavailable", self.state())

    def test_api_auth_and_iam_failures_halt(self):
        for status, code, result in ((401, "NotAuthenticated", "AUTH_ERROR"),
                                     (404, "NotAuthorizedOrNotFound", "PERMISSION_ERROR")):
            with self.subTest(result=result):
                (self.state_dir / "state.json").write_text('{"version": 1}')
                self.api.errors["inspect"] = base.FakeServiceError(status, code)
                self.assertEqual(self.go(), 1)
                self.assertEqual(self.state()["halt"], result)
                self.assertEqual(self.api.submitted, [])

    def test_rate_limit_cools_down_and_resets(self):
        error = base.FakeServiceError(429, "TooManyRequests")
        self.api.errors["inspect"] = error
        self.assertEqual(self.go(), 0)
        limit = self.state()["rate_limit"]
        self.assertEqual(limit["strikes"], 1)
        self.assertEqual(self.go(after=10), 0)  # inside the 20 minute cooldown
        self.assertEqual(self.made, 0)
        self.assertIn("COOLDOWN", self.last_line())
        self.go(after=11)
        self.go(after=41)
        self.assertEqual(self.state()["rate_limit"]["strikes"], 3)
        self.assertEqual(len([t for t in self.sent if "RATE_LIMITED" in t]), 1)
        self.assertNotIn("halt", self.state())
        self.api.errors.pop("inspect")
        self.go(after=81)
        self.assertNotIn("rate_limit", self.state())
        self.assertEqual(self.api.submitted, ["PLAN", "APPLY"])

    def test_transient_read_errors_retry_and_alert_once(self):
        self.api.errors["jobs"] = TimeoutError("sensitive-marker")
        for _ in range(4):
            self.assertEqual(self.go(after=20), 0)
        state = self.state()
        self.assertEqual((state["last"], state["transient_streak"]), ("TRANSIENT_ERROR", 4))
        self.assertNotIn("halt", state)
        self.assertEqual(len(self.sent), 1)
        self.api.errors.pop("jobs")
        self.go(after=20)
        self.assertNotIn("transient_streak", self.state())

    def test_unknown_error_halts(self):
        self.api.errors["inspect"] = RuntimeError("sensitive-marker")
        self.assertEqual(self.go(), 1)
        self.assertEqual(self.state()["halt"], "UNKNOWN_ERROR")

    def test_github_job_after_activation_is_a_mode_conflict(self):
        self.api.extra_jobs = [NS(id="g", operation="PLAN", lifecycle_state="SUCCEEDED",
                                  display_name="oci-retry-1234", stack_id="stack",
                                  time_created=NOW - timedelta(minutes=5))]
        self.assertEqual(self.go(), 1)
        self.assertEqual(self.state()["halt"], "MODE_CONFLICT")
        self.assertEqual(self.api.submitted, [])
        self.assertIn("MODE_CONFLICT", self.sent[-1])


class RecordingOCI(FakeOCI):
    """Notes the name of every request that is sent, including the refused ones."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.sent_names = []
        self.refuse = []
        self.refuse_by = {}
        self.applied_plans = []
        self.validations = []
        self.validated = 1
        self.invalid = False
        self.apply_failures = []

    def submit(self, operation, name, plan_id=None):
        self.sent_names.append((operation, name))
        if operation == "APPLY":
            self.applied_plans.append(plan_id)
        queue = self.refuse_by.get(operation) or self.refuse
        if queue:
            raise queue.pop(0)
        return super().submit(operation, name, plan_id)

    def validate(self, job_id, *args):
        self.validations.append(job_id)
        if self.invalid:
            raise retry.Halt("PLAN_VALIDATION_FAILED")
        return self.validated

    def failure_detail(self, job_id):
        """What the log of a failed Apply says: scripted results first, then capacity."""
        if self.apply_failures:
            return self.apply_failures.pop(0)
        return "CAPACITY_UNAVAILABLE", "500-InternalError, Out of host capacity."

    def sent(self, operation):
        return [name for op, name in self.sent_names if op == operation]


def throttle():
    return base.FakeServiceError(429, "TooManyRequests")


class ThrottledPlanTests(MicroCase):
    """A Plan request answered with 429 is sent again at a later scheduled run, as the same
    request. Nothing else about unclear submissions changes."""

    def setUp(self):
        super().setUp()
        self.api = RecordingOCI()

    def test_throttled_plan_is_kept_and_sent_again_at_the_next_run_under_the_same_name(self):
        self.api.refuse = [throttle()]
        self.assertEqual(self.go(), 0)
        self.assertIn("result=SUBMIT_THROTTLED", self.last_line())
        state = self.state()
        first = state["pending"]["name"]
        self.assertEqual((state["pending"]["operation"], state["pending"]["throttled"]), ("PLAN", 1))
        self.assertNotIn("until", state["submit_throttle"])
        self.assertNotIn("halt", state)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.api.sent_names, [("PLAN", first)])     # no resend inside the run

        self.assertEqual(self.go(after=20), 0)
        self.assertEqual([op for op, _ in self.api.sent_names], ["PLAN", "PLAN", "APPLY"])
        self.assertEqual(self.api.sent_names[1], ("PLAN", first))     # same name = same token
        self.assertEqual(self.api.submitted, ["PLAN", "APPLY"])
        state = self.state()
        self.assertNotIn("submit_throttle", state)
        self.assertEqual(state["last"], "CAPACITY_UNAVAILABLE")

    def test_resend_is_the_runs_only_plan_request(self):
        self.api.refuse = [throttle()]
        self.go()
        self.go(after=20)
        plans = [name for op, name in self.api.sent_names[1:] if op == "PLAN"]
        self.assertEqual(len(plans), 1)

    def test_consecutive_throttles_skip_no_run_until_the_brake_and_alert_twice(self):
        self.api.refuse = [throttle() for _ in range(7)]
        self.go()                                   # 1st
        for strikes in range(2, 6):                 # 2nd to 5th: every scheduled run sends
            self.assertEqual(self.go(after=20), 0)
            self.assertEqual(self.made, 1)
            self.assertEqual(self.state()["submit_throttle"], {"strikes": strikes})
        alerts = [text for text in self.sent if "SUBMIT_THROTTLED" in text]
        self.assertEqual(len(alerts), 1)            # at the 3rd, no wait
        self.assertIn("3회 연속 · 다음 예약 실행에서 다시 보냅니다", alerts[0])
        self.go(after=20)                           # 6th: the brake, 50 minutes
        state = self.state()
        self.assertEqual(state["submit_throttle"]["strikes"], 6)
        self.assertIn("until", state["submit_throttle"])
        alerts = [text for text in self.sent if "SUBMIT_THROTTLED" in text]
        self.assertEqual(len(alerts), 2)
        self.assertIn("6회 연속 · 재시도 간격을 늘렸습니다", alerts[1])
        for _ in range(2):                          # two runs skipped
            self.go(after=20)
            self.assertEqual(self.made, 0)
            self.assertIn("COOLDOWN", self.last_line())
        self.go(after=20)                           # 7th, still capped at the brake
        self.assertEqual(self.made, 1)
        self.assertEqual(self.state()["submit_throttle"]["strikes"], 7)
        names = {name for _, name in self.api.sent_names}
        self.assertEqual(len(names), 1)             # always the same request
        self.assertEqual(len(self.api.sent_names), 7)
        self.assertNotIn("halt", self.state())

    def test_job_that_did_appear_is_adopted_and_not_sent_again(self):
        self.api.refuse = [throttle()]
        self.go()
        name = self.state()["pending"]["name"]
        self.api.records[name] = NS(id=name, operation="PLAN", lifecycle_state="ACCEPTED",
                                    display_name=name, stack_id="stack",
                                    time_created=retry.utcnow())
        self.go(after=20)
        self.assertEqual(self.api.sent_names.count(("PLAN", name)), 1)
        self.assertEqual([op for op, _ in self.api.sent_names][:2], ["PLAN", "APPLY"])

    def test_old_throttled_request_is_released_not_sent_again(self):
        self.api.refuse = [throttle()]
        self.go()
        state = self.state()
        state["pending"]["time"] = (NOW - timedelta(hours=3)).isoformat()
        state.pop("submit_throttle")
        (self.state_dir / "state.json").write_text(json.dumps(state))
        self.go(after=20)
        self.assertEqual(len(self.api.sent_names), 1)
        self.assertNotIn("pending", self.state())

    def test_other_unclear_plan_errors_keep_the_thirty_minute_rule(self):
        for error in (base.FakeServiceError(503, "ServiceUnavailable"), TimeoutError("x")):
            with self.subTest(error=type(error).__name__):
                (self.state_dir / "state.json").write_text('{"version": 1}')
                self.api = RecordingOCI()
                self.clock = NOW
                self.api.refuse = [error]
                self.assertEqual(self.go(), 0)
                self.assertIn("result=JOB_IN_PROGRESS", self.last_line())
                self.assertNotIn("throttled", self.state()["pending"])
                self.go(after=20)
                self.assertEqual(len(self.api.sent_names), 1)       # waited, nothing sent
                self.assertIn("pending", self.state())
                self.go(after=20)                                   # 40 minutes: released
                self.assertNotIn("pending", self.state())
                self.assertEqual(len(self.api.sent_names), 1)


class ThrottledApplyTests(MicroCase):
    """An Apply request answered with 429 is sent again at a later scheduled run, as the same
    request for the same Plan, and only while that Plan is still the right one to apply."""

    def setUp(self):
        super().setUp()
        self.api = RecordingOCI()
        self.api.refuse_by = {"APPLY": [throttle()]}

    def applies(self):
        return [name for op, name in self.api.sent_names if op == "APPLY"]

    def plans(self):
        return [name for op, name in self.api.sent_names if op == "PLAN"]

    def test_throttled_apply_is_kept_and_sent_again_for_the_same_plan(self):
        self.assertEqual(self.go(), 0)
        self.assertIn("result=SUBMIT_THROTTLED", self.last_line())
        pending = self.state()["pending"]
        plan, = self.plans()
        self.assertEqual((pending["operation"], pending["throttled"], pending["plan_id"]),
                         ("APPLY", 1, plan))
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.applies()), 1)                 # no resend inside the run

        self.assertEqual(self.go(after=20), 0)
        first, second = self.applies()[:2]
        self.assertEqual(first, second)                           # same name = same token
        self.assertEqual(self.api.applied_plans[:2], [plan, plan])
        self.assertEqual(self.api.sent_names[:3],
                         [("PLAN", plan), ("APPLY", first), ("APPLY", first)])
        self.assertEqual(self.api.validations.count(plan), 2)     # validated again before it
        self.assertNotIn("submit_throttle", self.state())
        text = self.output.getvalue()
        self.assertEqual(text.count(f"apply_submitted plan=…{plan[-6:]} plan_id_match=yes"), 1)

    def test_resend_is_the_runs_only_apply_request(self):
        self.go()
        before = len(self.applies())
        self.go(after=20)
        self.assertEqual(len(self.applies()) - before, 1)

    def test_existing_instance_means_no_resend(self):
        self.go()
        self.api.instances = [NS(lifecycle_state="RUNNING")]
        self.go(after=20)
        self.assertEqual(len(self.applies()), 1)
        self.assertEqual(self.state()["halt"], "SUCCESS")

    def test_job_in_progress_means_no_resend(self):
        self.go()
        self.api.extra_jobs = [NS(id="x", operation="PLAN", lifecycle_state="IN_PROGRESS",
                                  display_name="manual", stack_id="stack",
                                  time_created=retry.utcnow())]
        self.go(after=20)
        self.assertEqual(len(self.applies()), 1)
        self.assertEqual(self.state()["pending"]["operation"], "APPLY")

    def test_newer_job_on_the_stack_releases_the_request_and_starts_from_a_new_plan(self):
        self.go()
        self.api.extra_jobs = [NS(id="later", operation="PLAN", lifecycle_state="SUCCEEDED",
                                  display_name="manual-plan", stack_id="stack",
                                  time_created=NOW + timedelta(minutes=10))]
        self.go(after=20)
        self.assertEqual(len(self.applies()), 1)
        self.assertNotIn("pending", self.state())
        self.go(after=20)
        self.assertEqual(len(self.plans()), 2)                     # a new Plan, then its Apply
        self.assertNotEqual(self.applies()[1], self.applies()[0])
        self.assertEqual(self.api.applied_plans[1], self.plans()[1])

    def test_plan_older_than_two_hours_is_not_applied(self):
        self.go()
        state = self.state()
        state.pop("submit_throttle", None)
        (self.state_dir / "state.json").write_text(json.dumps(state))
        self.go(after=121)
        self.assertEqual(len(self.applies()), 1)
        self.assertNotIn("pending", self.state())

    def test_plan_that_is_not_this_programs_succeeded_plan_is_not_applied(self):
        for change in ({"lifecycle_state": "FAILED"}, {"display_name": "someone-else"},
                       {"stack_id": "other"}, {"operation": "APPLY"}):
            with self.subTest(change=change):
                (self.state_dir / "state.json").write_text('{"version": 1}')
                self.api = RecordingOCI()
                self.api.refuse_by = {"APPLY": [throttle()]}
                self.clock = NOW
                self.go()
                plan, = self.plans()
                for key, value in change.items():
                    setattr(self.api.records[plan], key, value)
                self.go(after=20)
                self.assertEqual(self.applies().count(self.applies()[0]), 1)

    def test_apply_that_did_appear_is_adopted_and_not_sent_again(self):
        self.go()
        name = self.state()["pending"]["name"]
        self.api.records[name] = NS(id=name, operation="APPLY", lifecycle_state="ACCEPTED",
                                    display_name=name, stack_id="stack",
                                    time_created=retry.utcnow())
        self.go(after=20)
        self.assertEqual(self.applies().count(name), 1)

    def test_consecutive_apply_throttles_skip_no_run_and_alert_once(self):
        self.api.refuse_by = {"APPLY": [throttle() for _ in range(3)]}
        self.go()
        for strikes in (2, 3):
            self.go(after=20)
            self.assertEqual(self.made, 1)          # no run skipped
            self.assertEqual(self.state()["submit_throttle"]["strikes"], strikes)
        self.assertEqual(len([text for text in self.sent if "SUBMIT_THROTTLED" in text]), 1)
        self.assertEqual(len(set(self.applies())), 1)
        self.assertEqual(len(self.plans()), 1)
        self.assertNotIn("halt", self.state())

    def test_other_unclear_apply_errors_are_never_sent_again(self):
        for error in (base.FakeServiceError(503, "ServiceUnavailable"), TimeoutError("x")):
            with self.subTest(error=type(error).__name__):
                (self.state_dir / "state.json").write_text('{"version": 1}')
                self.api = RecordingOCI()
                self.api.refuse_by = {"APPLY": [error]}
                self.clock = NOW
                self.assertEqual(self.go(), 0)
                self.assertIn("result=JOB_IN_PROGRESS", self.last_line())
                self.assertNotIn("throttled", self.state()["pending"])
                for _ in range(4):
                    self.go(after=20)
                self.assertEqual(len(self.applies()), 1)
                self.assertEqual(self.state()["pending"]["operation"], "APPLY")
                self.assertEqual(len(self.plans()), 1)

    def test_unmarked_apply_request_from_an_older_release_keeps_the_old_rule(self):
        self.go()
        state = self.state()
        state["pending"].pop("throttled")
        state.pop("submit_throttle", None)
        (self.state_dir / "state.json").write_text(json.dumps(state))
        for _ in range(3):
            self.go(after=20)
        self.assertEqual(len(self.applies()), 1)
        self.assertEqual(self.state()["pending"]["operation"], "APPLY")


class QuickResendTests(MicroCase):
    """An Apply request refused with 429 is sent once more in the same run, 150-240 seconds
    later, as the same request (same name = same retry token), after every check again."""

    def setUp(self):
        super().setUp()
        quick = patch.object(micro, "QUICK_RESENDS", 1)
        quick.start()
        self.addCleanup(quick.stop)
        self.api = RecordingOCI()
        self.api.refuse_by = {"APPLY": [throttle()]}

    def applies(self):
        return [name for op, name in self.api.sent_names if op == "APPLY"]

    def pauses(self):
        return [call.args[0] for call in self.slept.call_args_list if call.args[0] >= 60]

    def day(self):
        return self.state()["daily"][(NOW + timedelta(hours=9)).strftime("%Y-%m-%d")]

    def test_refused_apply_is_sent_once_more_in_the_same_run_after_a_pause(self):
        self.assertEqual(self.go(), 0)
        plan = self.api.sent_names[0][1]
        first, second = self.applies()
        self.assertEqual(first, second)                          # same name = same token
        self.assertEqual(self.api.applied_plans, [plan, plan])
        self.assertEqual(self.api.validations.count(plan), 2)    # validated again before it
        pause, = self.pauses()
        self.assertTrue(micro.QUICK_PAUSE[0] <= pause <= micro.QUICK_PAUSE[1])
        state = self.state()
        self.assertEqual(state["last"], "CAPACITY_UNAVAILABLE")
        self.assertNotIn("pending", state)
        self.assertNotIn("submit_throttle", state)
        self.assertEqual((self.day()["quick"], self.day()["rate"], self.day()["applies"]), (1, 1, 2))
        self.assertIn("quick_resend operation=APPLY", self.output.getvalue())
        self.assertEqual(self.sent, [])

    def test_only_one_quick_resend_then_the_next_scheduled_run_sends_it(self):
        self.api.refuse_by = {"APPLY": [throttle(), throttle()]}
        self.go()
        self.assertIn("result=SUBMIT_THROTTLED", self.last_line())
        self.assertEqual(len(self.applies()), 2)
        pending = self.state()["pending"]
        self.assertEqual((pending["operation"], pending["throttled"]), ("APPLY", 2))
        self.assertEqual(self.state()["submit_throttle"], {"strikes": 1})
        self.go(after=20)                                        # no skipped run
        self.assertEqual(self.made, 1)
        self.assertEqual(len(set(self.applies())), 1)
        self.assertEqual(len(self.applies()), 3)
        self.assertEqual(self.state()["last"], "CAPACITY_REPLANNED")   # no Plan sent yet this run

    def test_a_refused_plan_is_not_sent_again_inside_the_run(self):
        self.api.refuse_by = {"PLAN": [throttle()]}
        self.go()
        self.assertEqual([op for op, _ in self.api.sent_names], ["PLAN"])
        self.assertEqual(self.pauses(), [])
        self.assertIn("result=SUBMIT_THROTTLED", self.last_line())

    def test_no_resend_when_the_pause_does_not_fit_in_the_run(self):
        with patch.object(micro, "WAIT_SECONDS", 100):
            self.go()
        self.assertEqual(len(self.applies()), 1)
        self.assertEqual(self.pauses(), [])
        self.assertIn("quick_resend skipped=time", self.output.getvalue())
        self.assertIn("result=SUBMIT_THROTTLED", self.last_line())

    def test_newer_job_during_the_pause_releases_the_request_instead(self):
        def pause(seconds):
            if seconds >= 60:
                self.api.extra_jobs = [NS(id="later", operation="PLAN", lifecycle_state="SUCCEEDED",
                                          display_name="manual-plan", stack_id="stack",
                                          time_created=NOW + timedelta(minutes=1))]
        self.slept.side_effect = pause
        self.go()
        self.assertEqual(len(self.applies()), 1)
        self.assertNotIn("pending", self.state())
        self.assertIn("action=release", self.output.getvalue())

    def test_instance_seen_during_the_pause_ends_with_success_and_no_resend(self):
        def pause(seconds):
            if seconds >= 60:
                self.api.instances = [NS(lifecycle_state="RUNNING")]
        self.slept.side_effect = pause
        self.go()
        self.assertEqual(len(self.applies()), 1)
        self.assertEqual(self.state()["halt"], "SUCCESS")

    def test_job_that_appeared_during_the_pause_is_adopted_not_sent_again(self):
        def pause(seconds):
            if seconds >= 60:
                name = self.state_pending_name()
                self.api.records[name] = NS(id=name, operation="APPLY", lifecycle_state="ACCEPTED",
                                            display_name=name, stack_id="stack",
                                            time_created=retry.utcnow())
        self.state_pending_name = lambda: self.applies()[0]
        self.slept.side_effect = pause
        self.go()
        self.assertEqual(len(self.applies()), 1)
        self.assertEqual(self.state()["last"], "CAPACITY_UNAVAILABLE")


STALE = ("UNKNOWN_ERROR", retry.first_error_line(
    "Error: Saved plan is stale for ocid1.ormjob.oc1.ap-osaka-1.secretjobid at 10.0.0.9\n"))


class PlanReuseTests(MicroCase):
    """A validated Plan is applied again while capacity is short: at most three Apply requests
    within sixty minutes, every check repeated each time, and never more than one per run."""

    def setUp(self):
        super().setUp()
        self.api = RecordingOCI()
        self.env["OCI_RETRY_PLAN_REUSE"] = "1"      # off by default since OCI refused it

    def per_run(self, runs, after=20):
        """The requests each of `runs` runs sent, as lists of operations."""
        sent = []
        for _ in range(runs):
            before = len(self.api.sent_names)
            self.go(after=after)
            sent.append([op for op, _ in self.api.sent_names[before:]])
        return sent

    def test_one_plan_is_applied_three_times_then_a_new_plan_is_made(self):
        sent = self.per_run(5)
        self.assertEqual(sent, [["PLAN", "APPLY"], ["APPLY"], ["APPLY", "PLAN"], ["APPLY"],
                                ["APPLY"]])
        first, second = self.api.sent("PLAN")
        self.assertEqual(self.api.applied_plans, [first, first, first, second, second])
        self.assertEqual(len(set(self.api.sent("APPLY"))), 5)       # a new request each time
        text = self.output.getvalue()
        self.assertIn(f"plan_reuse use=2/3 age_min=20 plan=…{first[-6:]}", text)
        self.assertIn(f"plan_reuse use=3/3 age_min=40 plan=…{first[-6:]}", text)
        self.assertNotIn("plan_reuse use=1/3", text)
        self.assertEqual(text.count("plan_id_match=yes"), 5)
        self.assertNotIn("plan_id_match=no", text)
        self.assertNotIn("halt", self.state())
        self.assertEqual(self.sent, [])

    def test_every_reuse_validates_the_plan_again(self):
        self.per_run(3)
        plan, _next = self.api.sent("PLAN")
        self.assertEqual(self.api.validations.count(plan), 3)
        self.assertEqual(self.output.getvalue().count(f"plan_validated creates=1 plan=…{plan[-6:]}"), 3)

    def test_never_more_than_one_apply_per_run(self):
        for sent in self.per_run(9):
            self.assertLessEqual(sent.count("APPLY"), 1)
            self.assertLessEqual(sent.count("PLAN"), 1)

    def test_plan_older_than_sixty_minutes_is_not_applied_again(self):
        self.go()
        self.assertEqual(self.per_run(1, after=61), [["PLAN", "APPLY"]])
        self.assertEqual(len(set(self.api.applied_plans)), 2)

    def test_switched_off_it_behaves_as_before(self):
        self.env["OCI_RETRY_PLAN_REUSE"] = "0"
        self.assertEqual(self.per_run(4), [["PLAN", "APPLY"]] * 4)
        state = self.state()
        self.assertNotIn("plan", state)
        self.assertNotIn("reuses", state)
        self.assertEqual(self.api.applied_plans, self.api.sent("PLAN"))
        text = self.output.getvalue()
        self.assertNotIn("plan_reuse", text)
        self.assertEqual({line.split(" | ")[0].split()[0] for line in text.splitlines()
                          if line.startswith("result=")}, {"result=CAPACITY_UNAVAILABLE"})
        with patch.object(micro, "timer_state", return_value="active"):
            self.go("status")
        self.assertIn("Plan 재사용 · 꺼짐(설정 OCI_RETRY_PLAN_REUSE)", self.output.getvalue())

    def test_switching_it_off_drops_a_kept_plan(self):
        self.go()
        self.assertIn("plan", self.state())
        self.env["OCI_RETRY_PLAN_REUSE"] = "off"
        self.assertEqual(self.per_run(1), [["PLAN", "APPLY"]])
        self.assertNotIn("plan", self.state())

    def test_another_job_after_the_plan_means_a_new_plan(self):
        self.go()
        self.api.extra_jobs = [NS(id="manual", operation="PLAN", lifecycle_state="SUCCEEDED",
                                  display_name="manual-plan", stack_id="stack",
                                  time_created=NOW + timedelta(minutes=5))]
        self.assertEqual(self.per_run(1), [["PLAN", "APPLY"]])
        self.assertEqual(len(set(self.api.applied_plans)), 2)

    def test_plan_that_changed_or_is_not_ours_is_not_applied_again(self):
        for change in ({"lifecycle_state": "FAILED"}, {"display_name": "someone-else"},
                       {"stack_id": "other"}):
            with self.subTest(change=change):
                (self.state_dir / "state.json").write_text('{"version": 1}')
                self.api = RecordingOCI()
                self.clock = NOW
                self.go()
                plan, = self.api.sent("PLAN")
                for key, value in change.items():
                    setattr(self.api.records[plan], key, value)
                self.go(after=20)
                self.assertEqual(self.api.applied_plans.count(plan), 1)

    def test_existing_instance_means_no_apply(self):
        self.go()
        self.api.instances = [NS(lifecycle_state="RUNNING")]
        self.assertEqual(self.per_run(1), [[]])
        self.assertEqual(self.state()["halt"], "SUCCESS")

    def test_changed_target_halts_before_anything_is_applied(self):
        self.go()
        state = self.state()
        state["binding"] = "0" * 64
        (self.state_dir / "state.json").write_text(json.dumps(state))
        self.assertEqual(self.per_run(1), [[]])
        self.assertIn("halt", self.state())

    def test_plan_that_no_longer_validates_halts_reused_or_not(self):
        self.go()
        self.api.invalid = True
        self.assertEqual(self.per_run(1), [[]])
        self.assertEqual(self.state()["halt"], "PLAN_VALIDATION_FAILED")

    def test_failed_reuse_drops_the_plan_and_starts_again_without_halting(self):
        self.go()
        self.api.apply_failures = [STALE]
        self.assertEqual(self.go(after=20), 0)
        self.assertIn("result=REUSE_FAILED", self.last_line())
        state = self.state()
        self.assertNotIn("halt", state)
        self.assertNotIn("plan", state)
        self.assertNotIn("pending", state)
        self.assertEqual(state["reuse"]["failures"], 1)
        self.assertNotIn("off", state["reuse"])
        message, = self.sent
        self.assertIn("REUSE_FAILED · 다시 쓴 Plan의 Apply 실패 · Saved plan is stale for …tjobid at "
                      "10.0.x.x", message)
        line = next(l for l in self.output.getvalue().splitlines() if l.startswith("reuse_failed"))
        self.assertIn("use=2/3", line)
        self.assertIn("failures=1 off=no error=Saved plan is stale", line)
        for leak in ("secretjobid", "10.0.0.9", "ocid1."):
            self.assertNotIn(leak, line + message)
        self.assertEqual(self.per_run(1), [["PLAN", "APPLY"]])        # a new Plan, as usual
        self.assertEqual(len(self.sent), 1)

    def test_same_failure_on_a_new_plan_still_halts(self):
        self.api.apply_failures = [STALE]
        self.assertEqual(self.go(), 1)
        self.assertEqual(self.state()["halt"], "UNKNOWN_ERROR")
        self.assertIn("UNKNOWN_ERROR", self.sent[-1])

    def test_permission_and_quota_failures_halt_even_on_a_reused_plan(self):
        for category in ("PERMISSION_ERROR", "AUTH_ERROR", "QUOTA_ERROR"):
            with self.subTest(category=category):
                (self.state_dir / "state.json").write_text('{"version": 1}')
                self.api = RecordingOCI()
                self.clock = NOW
                self.go()
                self.api.apply_failures = [(category, "x")]
                self.assertEqual(self.go(after=20), 1)
                self.assertEqual(self.state()["halt"], category)

    def test_two_failed_reuses_in_a_row_turn_it_off_and_the_retry_goes_on(self):
        self.go()
        self.api.apply_failures = [STALE]
        self.go(after=20)                           # failed reuse 1
        self.go(after=20)                           # new Plan + Apply
        self.api.apply_failures = [STALE]
        self.go(after=20)                           # failed reuse 2: off
        state = self.state()
        self.assertEqual(state["reuse"]["failures"], 2)
        self.assertIn("off", state["reuse"])
        self.assertIn("연속 2회라 Plan 재사용을 껐습니다", self.sent[-1])
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.per_run(3), [["PLAN", "APPLY"]] * 3)    # the old way, still running
        self.assertNotIn("halt", self.state())
        with patch.object(micro, "timer_state", return_value="active"):
            self.go("heartbeat")
        text = self.sent[-1]
        self.assertIn("Plan 재사용 · 꺼짐(재사용 실패 2회 연속", text)
        self.assertIn("Plan 재사용 2(실패 2)", text)

    def test_reuse_that_works_clears_the_failure_count(self):
        self.go()
        self.api.apply_failures = [STALE]
        self.go(after=20)
        self.go(after=20)                           # new Plan + Apply
        self.go(after=20)                           # reuse reaches capacity: it worked
        self.assertNotIn("failures", self.state()["reuse"])
        self.api.apply_failures = [STALE]
        self.go(after=20)
        self.assertNotIn("off", self.state()["reuse"])

    def test_operator_turns_it_back_on(self):
        state = {"version": 1, "runs": 5, "halt": "UNKNOWN_ERROR",
                 "reuse": {"configured": True, "failures": 2, "off": NOW.isoformat()}}
        (self.state_dir / "state.json").write_text(json.dumps(state))
        self.assertEqual(self.go("plan-reuse-on"), 2)
        self.assertEqual(micro.main(["plan-reuse-on", "--yes"], self.env), 0)
        after = self.state()
        self.assertNotIn("off", after["reuse"])
        self.assertNotIn("failures", after["reuse"])
        self.assertEqual((after["runs"], after["halt"]), (5, "UNKNOWN_ERROR"))   # nothing else

    def test_throttled_apply_of_a_reused_plan_is_sent_again_for_that_plan(self):
        self.go()
        plan, = self.api.sent("PLAN")
        self.api.refuse_by = {"APPLY": [throttle()]}
        self.go(after=20)                           # reuse, Apply refused
        self.assertEqual(self.state()["pending"]["throttled"], 1)
        refused = self.api.sent("APPLY")[-1]
        self.assertEqual(self.per_run(1), [["APPLY"]])
        self.assertEqual(self.api.sent("APPLY")[-1], refused)
        self.assertEqual(self.api.applied_plans, [plan, plan, plan])
        self.assertEqual(self.state()["plan"]["uses"], 2)             # the refused one was not a use

    def test_apply_refused_at_submission_for_a_reused_plan_starts_again_without_halting(self):
        for status, code in ((400, "InvalidParameter"), (409, "Conflict")):
            with self.subTest(status=status):
                (self.state_dir / "state.json").write_text('{"version": 1}')
                self.api = RecordingOCI()
                self.clock = NOW
                self.sent.clear()
                self.go()
                self.api.refuse_by = {"APPLY": [base.FakeServiceError(status, code)]}
                self.assertEqual(self.go(after=20), 0)
                self.assertIn("result=REUSE_FAILED", self.last_line())
                state = self.state()
                self.assertNotIn("halt", state)
                self.assertNotIn("pending", state)            # not left as an unclear request
                self.assertNotIn("plan", state)
                self.assertEqual(state["reuse"]["failures"], 1)
                self.assertEqual(state["reuse"]["last_error"], f"접수 거절 HTTP {status} {code}")
                message, = self.sent
                self.assertIn(f"REUSE_FAILED · 다시 쓴 Plan의 Apply 실패 · 접수 거절 HTTP {status}",
                              message)
                text = self.output.getvalue()
                self.assertIn(f"apply_rejected status={status} code={code}", text)
                self.assertIn("reuse_failed use=2/3", text)
                self.assertEqual(self.per_run(1), [["PLAN", "APPLY"]])    # a new Plan next run
                self.assertNotIn("halt", self.state())

    def test_two_refused_reuses_in_a_row_turn_it_off(self):
        self.go()
        self.api.refuse_by = {"APPLY": [base.FakeServiceError(400, "InvalidParameter")]}
        self.go(after=20)                           # refused reuse 1
        self.go(after=20)                           # new Plan + Apply
        self.api.refuse_by = {"APPLY": [base.FakeServiceError(400, "InvalidParameter")]}
        self.go(after=20)                           # refused reuse 2: off
        self.assertIn("off", self.state()["reuse"])
        self.assertEqual(self.per_run(2), [["PLAN", "APPLY"]] * 2)
        self.assertNotIn("halt", self.state())

    def test_refusal_is_not_trusted_when_the_job_list_shows_that_name(self):
        self.go()
        self.api.refuse_by = {"APPLY": [base.FakeServiceError(409, "Conflict")]}
        listed = self.api.jobs

        def jobs():
            found = listed()
            if len(self.api.sent("APPLY")) == 2:
                found.append(NS(id="late", operation="APPLY", lifecycle_state="FAILED",
                                display_name=self.api.sent("APPLY")[-1], stack_id="stack",
                                time_created=self.clock))
            return found

        self.api.jobs = jobs
        self.assertEqual(self.go(after=20), 0)
        self.assertNotIn("REUSE_FAILED", self.last_line())
        state = self.state()
        self.assertEqual(state["pending"]["operation"], "APPLY")      # kept, as before
        self.assertNotIn("id", state["pending"])
        self.assertNotIn("apply_rejected", self.output.getvalue())

    def test_refused_apply_for_a_new_plan_keeps_the_old_rule(self):
        self.api.refuse_by = {"APPLY": [base.FakeServiceError(400, "InvalidParameter")]}
        self.assertEqual(self.go(), 0)
        state = self.state()
        self.assertEqual(state["pending"]["operation"], "APPLY")
        self.assertEqual(state["pending"]["error"], "400")
        self.assertNotIn("reuse_failed", state)
        self.assertNotIn("REUSE_FAILED", self.last_line())
        self.assertNotIn("apply_rejected", self.output.getvalue())

    def test_other_submission_errors_of_a_reused_plan_keep_the_old_rules(self):
        for error, halt in ((base.FakeServiceError(404, "NotAuthorizedOrNotFound"), "PERMISSION_ERROR"),
                            (base.FakeServiceError(403, "NotAuthorized"), "PERMISSION_ERROR"),
                            (base.FakeServiceError(401, "NotAuthenticated"), "AUTH_ERROR"),
                            (base.FakeServiceError(500, "InternalServerError"), None),
                            (TimeoutError(), None)):
            with self.subTest(error=type(error).__name__, status=getattr(error, "status", None)):
                (self.state_dir / "state.json").write_text('{"version": 1}')
                self.api = RecordingOCI()
                self.clock = NOW
                self.go()
                self.api.refuse_by = {"APPLY": [error]}
                self.go(after=20)
                state = self.state()
                self.assertNotIn("reuse_failed", state)
                if halt:
                    self.assertEqual(state["halt"], halt)
                else:
                    self.assertNotIn("halt", state)
                    self.assertEqual(state["pending"]["operation"], "APPLY")

    def test_daily_summary_shows_reuses_hours_and_skipped_runs(self):
        self.per_run(3)
        day = (NOW + timedelta(hours=9)).strftime("%Y-%m-%d")
        row = self.state()["daily"][day]
        self.assertEqual((row["plans"], row["applies"], row["reuses"], row["reuse_failed"]),
                         (2, 3, 2, 0))
        self.assertEqual(row["hours"], {"15": 2, "16": 1})
        with patch.object(micro, "timer_state", return_value="active"):
            self.go("heartbeat")
        text = self.sent[-1]
        self.assertIn("건너뜀 0 · 즉시 재신청 0 · Plan 재사용 2(실패 0)", text)
        self.assertIn(f"시간대별 Apply {day[5:]} · 15시 2 16시 1", text)
        self.assertIn("Plan 재사용 · 켜짐", text)


class ThrottleCountTests(MicroCase):
    """Consecutive refusals are counted only while nothing gets through."""

    def setUp(self):
        super().setUp()
        self.env["OCI_RETRY_PLAN_REUSE"] = "0"      # the release this sequence was recorded on
        self.api = RecordingOCI()

    def results(self):
        return [line.split()[0].split("=")[1] for line in self.output.getvalue().splitlines()
                if line.startswith("result=")]

    def test_run_that_got_a_job_accepted_starts_the_count_again_at_one(self):
        self.api.refuse_by = {"APPLY": [throttle()]}
        self.go()                                   # Plan accepted, Apply refused
        self.assertEqual(self.state()["submit_throttle"], {"strikes": 1})
        self.api.refuse_by = {"PLAN": [throttle()]}
        self.go(after=20)                           # Apply resent and accepted, new Plan refused
        self.assertEqual(self.state()["submit_throttle"], {"strikes": 1})
        self.assertEqual(self.sent, [])

    def test_same_request_refused_again_and_again_waits_only_at_the_brake(self):
        self.api.refuse = [throttle() for _ in range(6)]
        self.go()
        for _ in range(4):
            self.go(after=20)
            self.assertEqual(self.made, 1)
        self.assertNotIn("until", self.state()["submit_throttle"])
        self.go(after=20)
        self.assertEqual(self.state()["submit_throttle"]["strikes"], 6)
        self.go(after=20)
        self.assertEqual(self.made, 0)
        self.assertEqual(len([text for text in self.sent if "SUBMIT_THROTTLED" in text]), 2)

    def test_recorded_sequence_of_2026_11_28_no_longer_skips_runs(self):
        """16:00 to 20:20 KST as the server logged it. Each entry is what OCI answered in one
        executed run: A = accepted, x = refused with 429. Under the old count four runs were
        skipped (17:00, 19:00, 19:40, 20:00). The runs that were skipped then are played here
        as fully accepted, which is an assumption: what OCI would have answered is unknown."""
        logged = ["Ax", "AA", "x", "Ax", "AA", "x", "AA", "x", "Ax", "Ax", "AA"]
        #          15:40 16:00 16:20 16:40 17:20 17:40 18:00 18:20 18:40 19:20 20:20
        skipped = 0
        for answers in logged:
            queue = [throttle() if answer == "x" else None for answer in answers]

            def submit(api, operation, name, plan_id=None, queue=queue):
                api.sent_names.append((operation, name))
                error = queue.pop(0) if queue else None
                if error is not None:
                    raise error
                return FakeOCI.submit(api, operation, name, plan_id)
            with patch.object(RecordingOCI, "submit", submit):
                self.go(after=20)
                while self.made == 0:               # a run skipped by a wait
                    skipped += 1
                    self.go(after=20)
            self.assertLessEqual(self.state().get("submit_throttle", {}).get("strikes", 0), 1)
        self.assertEqual(skipped, 0)
        self.assertEqual([text for text in self.sent if "SUBMIT_THROTTLED" in text], [])
        self.assertNotIn("COOLDOWN", self.results())


class ResendLogTests(MicroCase):
    def setUp(self):
        super().setUp()
        self.env["OCI_RETRY_PLAN_REUSE"] = "0"
        self.api = RecordingOCI()

    def lines(self):
        return [l for l in self.output.getvalue().splitlines() if l.startswith("resend ")]

    def test_resend_says_what_was_sent_again_and_that_it_was_not_in_the_list(self):
        self.api.refuse = [throttle()]
        self.go()
        self.assertEqual(self.lines(), [])
        name = self.state()["pending"]["name"]
        self.go(after=20)
        self.assertEqual(self.lines(),
                         [f"resend operation=PLAN name=…{name[-6:]} found_in_list=no action=send"])
        self.assertNotIn(name, "\n".join(self.lines()))

    def test_apply_resend_and_release_are_logged(self):
        self.api.refuse_by = {"APPLY": [throttle()]}
        self.go()
        name = self.state()["pending"]["name"]
        self.go(after=20)
        self.assertIn(f"resend operation=APPLY name=…{name[-6:]} found_in_list=no action=send",
                      self.lines())
        (self.state_dir / "state.json").write_text('{"version": 1}')
        self.api = RecordingOCI()
        self.api.refuse_by = {"APPLY": [throttle()]}
        self.output.truncate(0)
        self.clock = NOW
        self.go()
        name = self.state()["pending"]["name"]
        self.go(after=121)                          # the Plan is too old by then
        self.assertEqual(self.lines(),
                         [f"resend operation=APPLY name=…{name[-6:]} found_in_list=no action=release"])

    def test_request_found_in_the_list_is_adopted_and_said_so(self):
        self.api.refuse = [throttle()]
        self.go()
        name = self.state()["pending"]["name"]
        self.api.records[name] = NS(id=name, operation="PLAN", lifecycle_state="ACCEPTED",
                                    display_name=name, stack_id="stack",
                                    time_created=retry.utcnow())
        self.go(after=20)
        self.assertEqual(self.lines(),
                         [f"resend operation=PLAN name=…{name[-6:]} found_in_list=yes action=adopt"])


class StallTestCommandTests(MicroCase):
    def setUp(self):
        super().setUp()
        (self.config / "env").write_text(f"TELEGRAM_BOT_TOKEN={TOKEN}\nTELEGRAM_CHAT_ID=42\n")
        self.api = RecordingOCI()

    def test_test_message_is_sent_and_nothing_is_changed(self):
        self.api.refuse_by = {"APPLY": [base.FakeServiceError(503, "ServiceUnavailable")]}
        self.go()
        before = (self.state_dir / "state.json").read_bytes()
        files = sorted(p.name for p in self.runtime.iterdir())
        self.assertEqual(self.go("stall-test", after=30), 0)
        self.assertEqual((self.state_dir / "state.json").read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.runtime.iterdir()), files)
        self.assertEqual(self.made, 0)
        message = self.sent[-1]
        self.assertIn("[시험 · 실제 멈춤 아님] STALLED", message)
        self.assertIn("대기 요청 APPLY (2026-11-26T06:00 UTC) · 오류 503", message)
        self.assertIn("STALL_TEST_SENT", self.last_line())
        self.assertNotIn(TOKEN, self.output.getvalue())

    def test_real_alert_still_comes_after_a_test(self):
        self.api.refuse_by = {"APPLY": [base.FakeServiceError(503, "ServiceUnavailable")]}
        self.go()
        self.go("stall-test", after=10)
        for _ in range(4):
            self.go(after=20)
        real = [text for text in self.sent if "STALLED" in text and "[시험" not in text]
        self.assertEqual(len(real), 1)

    def test_without_telegram_settings_it_says_so(self):
        (self.config / "env").write_text("OCI_STACK_ID=x\n")
        self.assertEqual(self.go("stall-test"), 1)
        self.assertIn("TELEGRAM_NOT_CONFIGURED", self.last_line())

    def test_a_throttled_apply_request_keeps_the_three_hour_limit(self):
        """A 429-refused Apply request is sent again by later runs, so it is not a standstill
        after one hour; with 429 waits it would pass that mark on its own."""
        self.api.refuse_by = {"APPLY": [throttle() for _ in range(5)]}
        self.go()
        for _ in range(4):
            self.go(after=20)                       # 1h20m, still the same refused request
        self.assertTrue(self.state()["pending"]["throttled"])
        self.assertEqual([t for t in self.sent if "STALLED" in t], [])

    def test_three_hours_stay_the_limit_without_an_unseen_apply_request(self):
        self.api.errors["jobs"] = TimeoutError("x")
        for _ in range(6):
            self.go(after=20)                       # activation was one hour before NOW: 3h00m
        self.assertEqual([t for t in self.sent if "STALLED" in t], [])
        self.go(after=20)
        message, = [t for t in self.sent if "STALLED" in t]
        self.assertIn("3시간 넘게", message)


class ReuseOff:
    """Runs a whole test class with the Plan reuse switched off in the env file: everything the
    release before it did must still hold, request for request."""

    def setUp(self):
        super().setUp()
        self.env["OCI_RETRY_PLAN_REUSE"] = "0"

    def tearDown(self):
        state = self.state_dir / "state.json"
        if state.exists():
            try:
                self.assertNotIn("plan", json.loads(state.read_text()))
            except ValueError:
                pass
        super().tearDown()


class CycleTestsReuseOff(ReuseOff, CycleTests):
    pass


class GuardTestsReuseOff(ReuseOff, GuardTests):
    pass


class RecoveryTestsReuseOff(ReuseOff, RecoveryTests):
    pass


class ErrorTestsReuseOff(ReuseOff, ErrorTests):
    pass


class ThrottledPlanTestsReuseOff(ReuseOff, ThrottledPlanTests):
    pass


class ThrottledApplyTestsReuseOff(ReuseOff, ThrottledApplyTests):
    pass


class QuietStandstillTests(MicroCase):
    """ACTIVE, every run ends normally, and yet no Plan request goes out for hours."""

    def setUp(self):
        super().setUp()
        self.api = RecordingOCI()

    def stalled(self):
        return [text for text in self.sent if "STALLED" in text]

    def test_one_message_after_three_hours_without_a_plan_request_and_none_after(self):
        self.api.refuse_by = {"APPLY": [base.FakeServiceError(503, "ServiceUnavailable")]}
        self.go()                                    # Plan sent, Apply unclear: waits from here
        for _ in range(3):
            self.go(after=20)                        # up to 1h00m
        self.assertEqual(self.stalled(), [])
        self.go(after=20)                            # 1h20m: an unseen Apply request is the
        message, = self.stalled()                    # record that blocks, so one hour is enough
        self.assertIn("Plan 제출이 1시간 넘게 없습니다(80분째)", message)
        self.assertIn("대기 요청 APPLY (2026-11-26T06:00 UTC) · 오류 503", message)
        for _ in range(6):
            self.go(after=20)
        self.assertEqual(len(self.stalled()), 1)     # the same standstill is not repeated
        self.assertNotIn("halt", self.state())

    def test_plan_request_going_out_again_resets_it(self):
        self.api.refuse_by = {"APPLY": [base.FakeServiceError(503, "ServiceUnavailable")]}
        self.go()
        for _ in range(10):
            self.go(after=20)
        self.assertIn("stall_alerted", self.state())
        state = self.state()
        state.pop("pending")
        (self.state_dir / "state.json").write_text(json.dumps(state))
        self.go(after=20)
        state = self.state()
        self.assertNotIn("stall_alerted", state)
        self.assertEqual(state["last_plan_at"], self.clock.isoformat())
        self.assertEqual(len(self.stalled()), 1)

    def test_steady_capacity_retries_never_count_as_a_standstill(self):
        for _ in range(15):
            self.go(after=20)
        self.assertEqual(self.sent, [])

    def test_time_is_counted_from_the_activation_when_no_plan_was_ever_sent(self):
        self.api.errors["jobs"] = TimeoutError("x")   # every run fails before any request
        for _ in range(5):
            self.go(after=20)                         # activation was one hour before NOW
        self.assertEqual(self.stalled(), [])
        for _ in range(3):
            self.go(after=20)
        self.assertEqual(len(self.stalled()), 1)
        self.assertIn("대기 요청 없음", self.stalled()[0])

    def test_pending_record_names_the_kind_of_error_for_plan_and_apply(self):
        for operation in ("PLAN", "APPLY"):
            for error, kind in ((throttle(), "429"),
                                (base.FakeServiceError(503, "ServiceUnavailable"), "503"),
                                (TimeoutError("secret"), "TimeoutError")):
                with self.subTest(operation=operation, kind=kind):
                    (self.state_dir / "state.json").write_text('{"version": 1}')
                    self.api = RecordingOCI()
                    self.api.refuse_by = {operation: [error]}
                    self.clock = NOW
                    self.go()
                    pending = self.state()["pending"]
                    self.assertEqual((pending["operation"], pending["error"]), (operation, kind))
        with patch.object(micro, "timer_state", return_value="active"):
            self.go("status")
        self.assertIn("대기 요청 · APPLY (2026-11-26T06:00 UTC) · 오류 TimeoutError",
                      self.output.getvalue())


class RunLogAndSummaryTests(MicroCase):
    def setUp(self):
        super().setUp()
        self.api = RecordingOCI()

    def test_run_log_says_what_was_validated_and_which_plan_was_applied(self):
        self.go()
        text = self.output.getvalue()
        plan = next(name for op, name in self.api.sent_names if op == "PLAN")
        self.assertIn(f"plan_validated creates=1 plan=…{plan[-6:]}", text)
        self.assertIn(f"apply_submitted plan=…{plan[-6:]} plan_id_match=yes", text)
        self.assertNotIn(plan, text)
        self.assertLess(text.index("plan_validated"), text.index("apply_submitted"))

    def test_capacity_shortage_sends_no_message(self):
        for _ in range(7):
            self.go(after=20)
            self.assertIn(self.state()["last"], micro.CAPACITY_RESULTS)
        self.assertEqual(self.sent, [])

    def test_success_sends_one_message(self):
        self.api.apply_result = "success"
        self.go()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("SUCCESS · ARM 서버 확보", self.sent[0])

    def test_daily_summary_counts_real_requests_by_kst_day(self):
        self.env["OCI_RETRY_PLAN_REUSE"] = "0"       # one Plan per Apply, as before
        self.api.refuse = [throttle()]
        self.go()                 # 429
        self.go(after=20)         # Plan + Apply, capacity
        self.go(after=20)         # Plan + Apply, capacity
        day = (NOW + timedelta(hours=9)).strftime("%Y-%m-%d")
        row = self.state()["daily"][day]
        self.assertEqual((row["runs"], row["plans"], row["applies"], row["capacity"], row["rate"],
                          row["last"]), (3, 3, 2, 2, 1, "CAPACITY_UNAVAILABLE"))
        with patch.object(micro, "timer_state", return_value="active"):
            self.go("heartbeat")
        text = self.sent[-1]
        self.assertIn(f"요약 {day}(KST) · 실행 3회 · Plan 제출 3 · Apply 제출 2 · 용량 부족 2 · "
                      "429 1(연속 최대 1) · 건너뜀 0 · 즉시 재신청 0 · Plan 재사용 0(실패 0) · "
                      "마지막 결과 CAPACITY_UNAVAILABLE", text)
        self.assertIn(f"시간대별 Apply {day[5:]} · 15시 2", text)
        self.assertEqual(len(self.sent), 1)

    def test_summary_keeps_the_longest_run_of_consecutive_429s(self):
        self.api.refuse = [throttle(), throttle()]
        self.go()                 # 429
        self.go(after=20)         # 429 again; no run is skipped any more
        self.go(after=20)         # sent, capacity
        self.go(after=20)         # sent, capacity
        day = (NOW + timedelta(hours=9)).strftime("%Y-%m-%d")
        row = self.state()["daily"][day]
        self.assertEqual((row["rate"], row["rate_streak"]), (2, 2))
        self.assertEqual(self.state()["rate_run"], 0)

    def test_submit_error_logs_request_number_and_wait_headers_without_identifiers(self):
        error = throttle()
        error.request_id = "ABC123/DEF456/0789"
        error.headers = {"Retry-After": "30", "opc-request-id": "ABC123/DEF456/0789",
                         "Authorization": "Signature keyId=SECRETMARKER",
                         "x-ratelimit-reset": "ocid1.user.oc1..leak"}
        error.message = "ocid1.ormstack.oc1..messageleak"
        self.api.refuse = [error]
        self.go()
        line = next(l for l in self.output.getvalue().splitlines() if l.startswith("submit_error"))
        self.assertIn("status=429 code=TooManyRequests", line)
        self.assertIn("request_id=ABC123/DEF456/0789", line)
        self.assertIn("retry-after=30", line)
        self.assertIn("x-ratelimit-reset=-", line)
        for leak in ("SECRETMARKER", "ocid1.", "Authorization", "Signature"):
            self.assertNotIn(leak, line)

    def test_submit_error_without_headers_says_so(self):
        self.api.refuse = [base.FakeServiceError(503, "ServiceUnavailable")]
        self.go()
        line = next(l for l in self.output.getvalue().splitlines() if l.startswith("submit_error"))
        self.assertIn("request_id=- wait_headers=none", line)

    def test_only_two_days_of_summary_are_kept(self):
        for _ in range(3):
            self.go(after=24 * 60)
        self.assertEqual(len(self.state()["daily"]), 2)


class TelegramTests(MicroCase):
    def test_delivery_failure_never_changes_the_result(self):
        self.api.apply_result = "success"
        with patch.object(retry, "utcnow", return_value=NOW), \
                patch.object(retry, "open_request", side_effect=OSError(TOKEN)), \
                patch.object(micro, "make_api", return_value=self.api), \
                contextlib.redirect_stdout(self.output):
            self.assertEqual(micro.main(["run"], self.env), 0)
        state = self.state()
        self.assertEqual((state["halt"], state["notify_failures"]), ("SUCCESS", 1))
        self.assertNotIn(TOKEN, self.output.getvalue())

    def test_no_secret_or_raw_error_in_output(self):
        stderr = io.StringIO()
        self.api.errors["inspect"] = RuntimeError("sensitive-marker " + TOKEN)
        with contextlib.redirect_stderr(stderr):
            self.go()
            self.go("status")
            self.go("heartbeat")
        text = self.output.getvalue() + stderr.getvalue() + "\n".join(self.sent)
        self.assertNotIn(TOKEN, text)
        self.assertNotIn("sensitive-marker", text)
        self.assertNotIn("SECRETTOKEN", (self.state_dir / "state.json").read_text())

    def test_top_level_errors_print_only_the_type(self):
        with patch.object(micro, "command_run", side_effect=ValueError(TOKEN)), \
                contextlib.redirect_stdout(self.output):
            self.assertEqual(micro.main(["run"], self.env), 1)
        self.assertEqual(self.output.getvalue().strip(), "UNKNOWN_ERROR · ValueError")

    def test_no_telegram_configured_is_silent(self):
        self.env.pop("TELEGRAM_BOT_TOKEN")
        self.api.apply_result = "success"
        self.go()
        self.assertEqual(self.sent, [])
        self.assertNotIn("notify_failures", self.state())


class HeartbeatTests(MicroCase):
    def beat(self, timer="active", after=0):
        with patch.object(micro, "timer_state", return_value=timer):
            return self.go("heartbeat", after=after)

    def test_heartbeat_reports_halt_without_touching_state_or_oci(self):
        self.api.apply_result = "success"
        self.go()
        before = (self.state_dir / "state.json").read_bytes()
        self.assertEqual(self.beat(), 0)
        self.assertEqual(self.made, 0)
        self.assertEqual((self.state_dir / "state.json").read_bytes(), before)
        text = self.sent[-1]
        self.assertIn("생존 알림", text)
        self.assertIn("HALT SUCCESS", text)
        self.assertIn("oci-retryctl disable", text)
        self.assertIn("203.0.113.7", text)

    def test_stale_runs_are_flagged(self):
        uptime = patch.object(micro, "uptime_hours", return_value=48.0)
        uptime.start()
        self.addCleanup(uptime.stop)
        self.go()
        self.beat(after=30)
        self.assertNotIn("실행 기록이 없습니다", self.sent[-1])
        self.beat(after=120)
        self.assertIn("실행 기록이 없습니다", self.sent[-1])
        self.beat(timer="inactive", after=1)
        self.assertNotIn("실행 기록이 없습니다", self.sent[-1])
        self.assertIn("비활성", self.sent[-1])

    def test_early_exits_still_count_as_timer_activity(self):
        uptime = patch.object(micro, "uptime_hours", return_value=48.0)
        uptime.start()
        self.addCleanup(uptime.stop)
        self.approve("2026-10")  # every run exits before OCI with APPROVAL_REQUIRED
        for _ in range(8):
            self.go(after=20)
        self.beat(after=5)
        self.assertNotIn("실행 기록이 없습니다", self.sent[-1])
        self.assertIn("2026-11 미등록", self.sent[-1])

    def test_no_stale_warning_right_after_reboot(self):
        (self.state_dir / "state.json").write_text('{"version": 1}')
        with patch.object(micro, "uptime_hours", return_value=0.2):
            self.beat(after=600)
        self.assertNotIn("실행 기록이 없습니다", self.sent[-1])

    def test_heartbeat_with_corrupt_state_still_reports(self):
        (self.state_dir / "state.json").write_text("{")
        self.assertEqual(self.beat(), 0)
        self.assertIn("STATE_CORRUPT", self.sent[-1])

    def test_heartbeat_failure_exits_nonzero(self):
        with patch.object(micro, "timer_state", return_value="active"), \
                patch.object(retry, "open_request", side_effect=OSError()), \
                contextlib.redirect_stdout(self.output):
            self.assertEqual(micro.main(["heartbeat"], self.env), 1)

    def test_heartbeat_shows_next_month_approval_status(self):
        self.clock = datetime(2026, 11, 29, tzinfo=timezone.utc)
        self.beat()
        self.assertIn("2026-12 미등록", self.sent[-1])
        self.approve("2026-11", "2026-12")
        self.beat()
        self.assertIn("2026-12 등록", self.sent[-1])


class CheckTests(MicroCase):
    METADATA = {"shape": micro.MICRO_SHAPE, "canonicalRegionName": retry.REGION,
                "id": "ocid1.instance.oc1.ap-osaka-1.micro"}

    def check(self, api, metadata=None):
        api.reviewed_archive = lambda target: None
        with patch.object(retry, "OCI", return_value=api) as factory, \
                patch.object(micro, "HOST_PROBES", ()), \
                patch.object(micro, "instance_metadata", return_value=metadata or self.METADATA):
            code = self.go("check")
        self.factory = factory
        return code

    def test_check_is_read_only(self):
        before = (self.state_dir / "state.json").read_bytes()
        api = base.read_only_api()
        self.assertEqual(self.check(api), 0, self.output.getvalue())
        api.rm.create_job.assert_not_called()
        self.assertEqual((self.state_dir / "state.json").read_bytes(), before)
        self.assertEqual(self.sent, [])
        self.factory.assert_called_once()
        env, = self.factory.call_args.args
        self.assertEqual(env["OCI_AUTH"], "instance_principal")
        self.assertEqual(self.factory.call_args.kwargs, {"read_only": True})
        text = self.output.getvalue()
        self.assertIn("CHECK_PASSED", text)
        self.assertEqual(env["OCI_AUTH_BOUNDED"], "1")
        self.assertNotIn("ocid1.instance.oc1.ap-osaka-1.micro", text)  # masked

    def test_check_flags_wrong_host_and_github_jobs_after_activation(self):
        api = base.read_only_api()
        api.rm.list_jobs.return_value = NS(data=[NS(
            display_name="oci-retry-1", lifecycle_state="SUCCEEDED", operation="PLAN",
            time_created=NOW)], next_page=None)
        self.assertEqual(self.check(api, dict(self.METADATA, shape="VM.Standard.E4.Flex")), 1)
        text = self.output.getvalue()
        self.assertIn("실패 · 자동화 서버 Shape", text)
        self.assertIn("MODE_CONFLICT", text)
        self.assertIn("CHECK_FAILED", text)

    def stacks(self, *states):
        api = base.read_only_api()
        api.rm.list_stacks.return_value = NS(data=[
            NS(id=f"ocid1.ormstack.oc1..s{i}", lifecycle_state=state)
            for i, state in enumerate(states)], next_page=None)
        return api

    def test_check_warns_when_there_is_more_than_one_stack(self):
        self.assertEqual(self.check(self.stacks("ACTIVE", "ACTIVE", "DELETED")), 0)
        text = self.output.getvalue()
        self.assertIn("정보 · Stack 수(정책이 Stack을 한정하지 않음) · 경고 · 2개", text)
        self.assertIn("CHECK_PASSED", text)

    def test_check_with_one_stack_has_no_warning(self):
        self.assertEqual(self.check(self.stacks("ACTIVE")), 0)
        text = self.output.getvalue()
        self.assertIn("Stack 수(정책이 Stack을 한정하지 않음) · 1개", text)
        self.assertNotIn("경고 · ", text)

    def test_unreadable_stack_list_is_unread_and_does_not_fail_the_check(self):
        api = base.read_only_api()
        api.rm.list_stacks.side_effect = base.FakeServiceError(404, "NotAuthorizedOrNotFound")
        self.assertEqual(self.check(api), 0)
        self.assertIn("Stack 수(정책이 Stack을 한정하지 않음) · 확인 불가", self.output.getvalue())

    def test_check_reports_iam_gaps_without_halting(self):
        api = base.read_only_api()
        api.rm.get_stack.side_effect = base.FakeServiceError(404, "NotAuthorizedOrNotFound")
        self.assertEqual(self.check(api), 1)
        self.assertIn("PERMISSION_ERROR", self.output.getvalue())
        self.assertNotIn("halt", self.state())

    def test_check_survives_missing_metadata_and_auth(self):
        with patch.object(retry, "OCI", side_effect=retry.AuthUnavailable), \
                patch.object(micro, "HOST_PROBES", ()), \
                patch.object(micro, "instance_metadata", side_effect=OSError()):
            self.assertEqual(self.go("check"), 1)
        text = self.output.getvalue()
        self.assertIn("AUTH_UNAVAILABLE", text)
        self.assertIn("인스턴스 메타데이터 · 조회 실패 · NETWORK_ERROR(OSError)", text)


class OperatorCommandTests(MicroCase):
    def test_validate_config(self):
        self.assertEqual(self.go("validate-config"), 0)
        self.approve("2026-10")
        self.assertEqual(self.go("validate-config"), 1)
        self.assertIn("2026-11 승인", self.output.getvalue())

    def test_approve_writes_this_or_next_month_only(self):
        self.write("approval.json", [])
        with patch.object(retry, "utcnow", return_value=NOW), \
                contextlib.redirect_stdout(self.output):
            self.assertEqual(micro.main(["approve", "2026-11", "13", "80", "--reviewed"],
                                        self.env), 0)
            self.assertEqual(micro.main(["approve", "2026-12", "0", "0", "--reviewed"],
                                        self.env), 0)
            self.assertEqual(micro.main(["approve", "2026-11", "14", "84", "--reviewed"],
                                        self.env), 0)
            self.assertEqual(micro.main(["approve", "2027-01", "0", "0", "--reviewed"],
                                        self.env), 2)
            self.assertEqual(micro.main(["approve", "2026-11", "-1", "0", "--reviewed"],
                                        self.env), 2)
            self.assertEqual(micro.main(["approve", "2026-11", "0", "0"], self.env), 2)
        data = json.loads((self.config / "approval.json").read_text())
        self.assertEqual([(i["month"], i["oci_ocpu_hours"]) for i in data],
                         [("2026-11", 14), ("2026-12", 0)])
        self.assertTrue(all(i["oci_free_reviewed"] is True for i in data))
        self.assertEqual((self.config / "approval.json").stat().st_mode & 0o777, 0o640)

    def test_clear_halt_requires_confirmation_and_force_for_success(self):
        state = {"version": 1, "halt": "SUCCESS", "pending": {"operation": "APPLY"}}
        (self.state_dir / "state.json").write_text(json.dumps(state))
        self.assertEqual(self.go("clear-halt"), 2)
        with contextlib.redirect_stdout(self.output):
            self.assertEqual(micro.main(["clear-halt", "--yes"], self.env), 1)
            self.assertEqual(self.state()["halt"], "SUCCESS")
            self.assertEqual(micro.main(["clear-halt", "--yes", "--force"], self.env), 0)
        state = self.state()
        self.assertNotIn("halt", state)
        self.assertEqual(state["pending"], {"operation": "APPLY"})
        self.assertEqual(state["halt_history"][0]["halt"], "SUCCESS")

    def test_status_prints_without_network(self):
        with patch.object(micro, "timer_state", return_value="inactive"):
            self.assertEqual(self.go("status"), 0)
        self.assertEqual(self.sent, [])
        self.assertIn("운영 · 비활성", self.output.getvalue())

    def test_unknown_command(self):
        self.assertEqual(self.go("destroy"), 2)
        self.assertEqual(self.made, 0)


class ProbeStackTests(MicroCase):
    def probe(self, outcome):
        api = base.read_only_api()
        if isinstance(outcome, Exception):
            api.rm.get_stack.side_effect = outcome
        with patch.object(retry, "OCI", return_value=api) as factory, \
                contextlib.redirect_stdout(self.output):
            code = micro.main(["probe-stack", "ocid1.ormstack.oc1.ap-osaka-1.other"], self.env)
        self.assertEqual(factory.call_args.kwargs, {"read_only": True})
        api.rm.create_job.assert_not_called()
        return code

    def test_denied_other_stack_means_scoped_policy(self):
        self.assertEqual(self.probe(base.FakeServiceError(404, "NotAuthorizedOrNotFound")), 0)
        self.assertIn("Stack 범위 제한이 동작합니다", self.output.getvalue())

    def test_readable_other_stack_is_reported(self):
        self.assertEqual(self.probe(None), 1)
        self.assertIn("target.stack.id", self.output.getvalue())

    def test_rejects_the_target_stack_and_bad_input(self):
        with contextlib.redirect_stdout(self.output):
            self.assertEqual(micro.main(["probe-stack", self.env["OCI_STACK_ID"]], self.env), 2)
            self.assertEqual(micro.main(["probe-stack", "x"], self.env), 2)


class MemoryTests(unittest.TestCase):
    def test_full_run_peak_memory_stays_far_below_the_unit_limit(self):
        """Peak RSS of a mocked run with the real SDK imported and clients constructed."""
        script = textwrap.dedent(f"""
            import resource, sys
            sys.path.insert(0, {str(SCRIPTS)!r})
            import oci, oci_retry as retry
            from unittest.mock import patch
            class Offline(oci.auth.signers.InstancePrincipalsSecurityTokenSigner):
                def __init__(self, **kwargs):
                    self.region, self.tenancy_id = retry.REGION, "ocid1.tenancy.oc1..t"
            with patch.object(oci.auth.signers, "InstancePrincipalsSecurityTokenSigner", Offline):
                retry.OCI({{"OCI_AUTH": "instance_principal", "OCI_STACK_ID": "x"}})
            print(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024)
        """)
        out = subprocess.run([sys.executable, "-I", "-c", script], capture_output=True, text=True,
                             timeout=120, check=True).stdout
        peak = int(out.strip().splitlines()[-1])
        self.assertLess(peak, 250, peak)  # MemoryMax=400M in oci-retry.service


if __name__ == "__main__":
    unittest.main()


class ThrottleDiagnosticsTests(MicroCase):
    """12-08: every 429 leaves a bounded, secret-free record, and the run notes its own calls."""

    def setUp(self):
        super().setUp()
        quick = patch.object(micro, "QUICK_RESENDS", 0)
        quick.start()
        self.addCleanup(quick.stop)
        self.api = RecordingOCI()
        self.api.refuse_by = {"APPLY": [throttle()]}

    def test_a_429_is_recorded_with_context(self):
        self.assertEqual(self.go(), 0)
        entry, = self.state()["throttle_log"]
        for key in ("at", "op", "stack", "code", "message", "trace", "active_jobs",
                    "since_last_job_end_s", "calls", "sdk_retries", "read_retries",
                    "small_pause", "quick_resend"):
            self.assertIn(key, entry)
        self.assertEqual((entry["op"], entry["stack"], entry["sdk_retries"]), ("APPLY", "2/12", 0))
        self.assertEqual(set(entry["calls"]), {"1m", "5m", "15m", "60m"})
        self.assertNotIn("ocid1.", json.dumps(entry))

    def test_log_is_bounded(self):
        with patch.object(micro, "THROTTLE_LOG_KEPT", 1):
            self.go()
            self.api = RecordingOCI()
            self.api.refuse_by = {"APPLY": [throttle()]}
            self.go()
        self.assertLessEqual(len(self.state()["throttle_log"]), 1)

    def test_call_windows_count_only_recent_calls(self):
        micro.PRIOR_CALLS[:] = [1000 - 30, 1000 - 400, 1000 - 4000]
        micro.CALLS[:] = [1000 - 5.0]
        try:
            self.assertEqual(micro.calls_in_windows(now=1000),
                             {"1m": 2, "5m": 2, "15m": 3, "60m": 3})
        finally:
            micro.PRIOR_CALLS.clear()
            micro.CALLS.clear()

    def test_summary_shows_accepted_requests_and_throttle_log_command_prints(self):
        self.go()
        self.assertIn("정상 접수", "\n".join(micro.status_lines(self.env, self.paths, NOW)))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(micro.command_throttle_log(self.env, self.paths), 0)
        self.assertIn("APPLY", out.getvalue())
        self.assertIn("활성Job=", out.getvalue())
