"""mode=release-pending: the one-use removal of an Apply request OCI never accepted.

It works only on a DISABLED Micro, only for a pending APPLY record without a job id, and only
after OCI itself shows no job of that name, no job in progress and no A1 instance. Nothing but
the pending record may change, and it can release no halt and no other kind of record.
"""

import contextlib
import io
import json
import sys
import tempfile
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
from test_oci_deploy_step_b import NOW, FakeKey  # noqa: E402
from test_update_mode import LiveMicro, records  # noqa: E402

KEYSYNC = (ROOT / deploy.KEYSYNC_FILE).read_text()
NAME = "oci-micro-6f581825-d6d8-4a8c-8412-26a1a93b80f3"
PLAN = "ocid1.ormjob.oc1.ap-osaka-1.fixtureplanaafiha"
PENDING = {"name": NAME, "operation": "APPLY", "plan_id": PLAN,
           "time": "2026-11-27T17:20:47.304858+00:00"}
STATE = {"version": 1, "runs": 51, "attempts": 7, "plans": 2, "last": "JOB_IN_PROGRESS",
         "binding": "b" * 64, "halt_history": [{"halt": "PERMISSION_ERROR", "cleared_at": "x"}]}


class StuckMicro(LiveMicro):
    """A Micro holding a pending request, with the real release-pending command behind it."""

    def __init__(self, active=False, pending=PENDING, extra=None, **options):
        super().__init__(active=active, **options)
        self.keysync = KEYSYNC
        self.release = self.new_release
        if not active:
            (self.config / "activation.json").unlink(missing_ok=True)
        state = dict(STATE, **(extra or {}))
        if pending:
            state["pending"] = dict(pending)
        (self.state_dir / "state.json").write_text(json.dumps(state))
        self.tamper = None

    def state(self):
        try:
            return json.loads((self.state_dir / "state.json").read_text())
        except ValueError:
            return {}

    def run(self, command, stdin=None, timeout=600):
        if self.online and "oci-retryctl release-pending" in command:
            self.commands.append(command)
            paths = micro.Paths({"OCI_RETRY_CONFIG_DIR": str(self.config),
                                 "OCI_RETRY_STATE_DIR": str(self.state_dir)})
            out = io.StringIO()
            with contextlib.redirect_stdout(out), patch.object(retry, "utcnow", return_value=NOW):
                code = micro.command_release_pending(
                    {}, paths, command.split("release-pending", 1)[1].split())
            if self.tamper:
                self.tamper(self)
            return code, out.getvalue().encode()
        return super().run(command, stdin, timeout)


def job(name, state="FAILED", operation="APPLY"):
    return NS(id="ocid1.ormjob.oc1..x", display_name=name, lifecycle_state=state,
              operation=operation, time_created=NOW)


def release_run(fake=None, jobs=(), arm=0):
    import oci

    d, instance = installed()
    d.plan_kind = deploy.RELEASE_PENDING
    code, digest = d.dry_run()
    assert code == 0, dry.text(d)
    requests = d.requests()
    d.oci = NS(core=oci.core, identity=oci.identity, util=oci.util)
    d.rm.list_jobs.return_value = dry.page(*jobs)
    listed = d.compute.list_instances.return_value
    extra = [NS(id=f"ocid1.instance.oc1..arm{i}", shape=retry.SHAPE, lifecycle_state="RUNNING",
                display_name="ai-media-group") for i in range(arm)]
    d.compute.list_instances.return_value = dry.page(*list(listed.data), *extra)
    fake = fake or StuckMicro()
    fake.source = instance
    dep = deploy.Deployment(d, requests, digest, FakeKey(), remote=fake, sleep=lambda s: None,
                            clock=lambda: NOW)
    error = None
    try:
        code = dep.run(NOW)
    except (deploy.Stop, deploy.RemoteError) as stop:
        error, code = stop, 1
    return NS(d=d, fake=fake, code=code, error=error, report=dry.text(d))


def released(fake):
    return [c for c in fake.commands if "oci-retryctl release-pending" in c]


class PlanTests(unittest.TestCase):
    def plan(self, kind):
        d, _ = installed()
        d.plan_kind = kind
        code, digest = d.dry_run()
        self.assertEqual(code, 0, dry.text(d))
        return d.requests(), digest, dry.text(d)

    def test_plan_names_its_conditions_and_what_it_can_never_do(self):
        plan, digest, text = self.plan(deploy.RELEASE_PENDING)
        self.assertEqual(plan["mode"], "release-pending")
        rules = plan["release_pending"]
        self.assertEqual((rules["activation_state_must_be"], rules["oci_jobs_named_like_it_must_be"],
                          rules["stack_jobs_in_progress_must_be"], rules["a1_instances_must_be"],
                          rules["one_use"]), ("DISABLED", 0, 0, 0, True))
        for never in ("release a halt", "submit a Plan or an Apply", "enable the timer",
                      "change IAM", "start a run"):
            self.assertIn(never, plan["never"])
        self.assertEqual([w for w in plan["writes"] if w.startswith("server:oci-retryctl")],
                         ["server:oci-retryctl release-pending --yes --name <checked name>"])
        self.assertIn("release-pending · 기존 Micro", text)
        self.assertNotEqual(digest, self.plan("clear-halt")[1])
        self.assertNotEqual(digest, self.plan("deactivate")[1])


class ReleaseTests(unittest.TestCase):
    def test_releases_only_the_pending_record_and_leaves_a_trail(self):
        fake = StuckMicro(extra={"halt": None})
        before_records = records(fake)
        r = release_run(fake)
        self.assertEqual((r.code, r.error), (0, None), r.report)
        self.assertEqual(released(fake), [f"sudo -n oci-retryctl release-pending --yes --name {NAME}"])
        state = fake.state()
        self.assertNotIn("pending", state)
        trail, = state["pending_released"]
        self.assertEqual((trail["operation"], trail["time"], trail["plan"]),
                         ("APPLY", PENDING["time"], "…aafiha"))
        self.assertEqual(trail["released_at"], NOW.isoformat())
        for key in ("runs", "attempts", "plans", "last", "binding", "halt_history"):
            self.assertEqual(state[key], STATE[key], key)
        self.assertEqual(records(fake), before_records)
        self.assertEqual(fake.activation_state(), "DISABLED")
        self.assertIn("대기 요청 해제 · 완료", r.report)
        self.assertIn("그 이름의 Job 0건 · 진행 중 Stack Job 0건 · A1 인스턴스 0개", r.report)
        self.assertNotIn(PLAN, r.report)
        self.assertFalse([c for c in fake.commands if "enable" in c.split("oci-retryctl")[-1]
                          and "oci-retryctl" in c and "is-enabled" not in c])

    def test_error_kind_of_the_request_is_carried_into_the_trail(self):
        fake = StuckMicro(pending=dict(PENDING, error="429", throttled=1))
        self.assertEqual(release_run(fake).code, 0)
        self.assertEqual(fake.state()["pending_released"][-1]["error"], "429")

    def test_second_use_finds_nothing_to_release(self):
        fake = StuckMicro()
        self.assertEqual(release_run(fake).code, 0)
        fake.commands.clear()
        r = release_run(fake)
        self.assertEqual(r.code, 1)
        self.assertEqual(released(fake), [])
        self.assertEqual(len(fake.state()["pending_released"]), 1)

    def test_refused_unless_the_micro_is_disabled(self):
        fake = StuckMicro(active=True)
        r = release_run(fake)
        self.assertEqual(r.code, 1)
        self.assertIn("DISABLED", str(r.error))
        self.assertEqual(released(fake), [])
        self.assertEqual(fake.state()["pending"], PENDING)

    def test_refused_for_anything_but_an_apply_request_without_a_job_id(self):
        for pending in (None, dict(PENDING, id="ocid1.ormjob.x"), dict(PENDING, operation="DESTROY"),
                        dict(PENDING, external=True), dict(PENDING, name="oci-retry-1234"),
                        dict(PENDING, name=NAME + " --force")):
            with self.subTest(pending=pending):
                fake = StuckMicro(pending=pending)
                r = release_run(fake)
                self.assertEqual(r.code, 1)
                self.assertEqual(released(fake), [])
                self.assertEqual(fake.state().get("pending"), pending)

    def test_refused_when_oci_shows_the_job_a_running_job_or_an_a1_instance(self):
        for jobs, arm in (((job(NAME),), 0), ((job("other", state="IN_PROGRESS"),), 0),
                          ((job("other", state="ACCEPTED", operation="PLAN"),), 0), ((), 1)):
            with self.subTest(jobs=[j.display_name for j in jobs], arm=arm):
                fake = StuckMicro()
                r = release_run(fake, jobs=jobs, arm=arm)
                self.assertEqual(r.code, 1)
                self.assertEqual(released(fake), [])
                self.assertEqual(fake.state()["pending"], PENDING)

    def test_plan_request_with_a_finished_job_is_released(self):
        """2026-12-03: deactivate stopped a run after its Plan job succeeded; the Plan record
        held activation back. A Plan creates nothing."""
        pending = {"name": NAME, "operation": "PLAN", "id": "ocid1.ormjob.oc1.ap-osaka-1.planxyz",
                   "time": PENDING["time"]}
        fake = StuckMicro(pending=pending)
        r = release_run(fake, jobs=(job(NAME, "SUCCEEDED", "PLAN"),))
        self.assertEqual((r.code, r.error), (0, None), r.report)
        self.assertNotIn("pending", fake.state())
        self.assertEqual(fake.state()["pending_released"][-1]["operation"], "PLAN")
        self.assertIn("완료 · PLAN 대기 요청 1건 해제", r.report)

    def test_plan_request_whose_job_still_runs_is_not_released(self):
        pending = {"name": NAME, "operation": "PLAN", "id": "ocid1.ormjob.oc1.ap-osaka-1.planxyz",
                   "time": PENDING["time"]}
        for jobs, arm in (((job(NAME, "IN_PROGRESS", "PLAN"),), 0),
                          ((job(NAME, "SUCCEEDED", "PLAN"),), 1)):
            with self.subTest(arm=arm):
                fake = StuckMicro(pending=pending)
                r = release_run(fake, jobs=jobs, arm=arm)
                self.assertEqual(r.code, 1)
                self.assertEqual(fake.state()["pending"], pending)

    def test_other_finished_jobs_do_not_block_it(self):
        fake = StuckMicro()
        r = release_run(fake, jobs=(job("oci-micro-other"), job("plan-x", "SUCCEEDED", "PLAN")))
        self.assertEqual(r.code, 0, r.report)

    def test_unreadable_state_means_nothing_is_released(self):
        fake = StuckMicro()
        (fake.state_dir / "state.json").write_text("{not json")
        r = release_run(fake)
        self.assertEqual(r.code, 1)
        self.assertEqual(released(fake), [])

    def test_halt_is_never_released(self):
        fake = StuckMicro(extra={"halt": "UNKNOWN_ERROR", "halted_at": "2026-11-28T17:20:47+00:00"})
        r = release_run(fake)
        state = fake.state()
        self.assertEqual((state["halt"], state["halted_at"]),
                         ("UNKNOWN_ERROR", "2026-11-28T17:20:47+00:00"))
        self.assertEqual(r.code, 0, r.report)
        self.assertNotIn("pending", state)

    def test_any_other_change_on_the_server_is_a_failure(self):
        def more_runs(fake):
            state = fake.state()
            state["runs"] += 1
            (fake.state_dir / "state.json").write_text(json.dumps(state))

        def new_record(fake):
            (fake.config / "approval.json").write_text('[{"month": "2027-01"}]')
        for tamper in (more_runs, new_record):
            with self.subTest(tamper=tamper.__name__):
                fake = StuckMicro()
                fake.tamper = tamper
                r = release_run(fake)
                self.assertEqual(r.code, 1)
                self.assertIn("확인하지 못했습니다", str(r.error))


class CommandTests(unittest.TestCase):
    """The server command on its own, without the deployment tool around it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.config, self.state_dir = root / "etc", root / "state"
        self.config.mkdir()
        self.state_dir.mkdir()
        self.paths = micro.Paths({"OCI_RETRY_CONFIG_DIR": str(self.config),
                                  "OCI_RETRY_STATE_DIR": str(self.state_dir)})
        self.write(dict(STATE, pending=PENDING, halt="UNKNOWN_ERROR"))

    def write(self, state):
        (self.state_dir / "state.json").write_text(json.dumps(state))

    def state(self):
        return json.loads((self.state_dir / "state.json").read_text())

    def call(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), patch.object(retry, "utcnow", return_value=NOW):
            code = micro.command_release_pending({}, self.paths, list(args))
        return code, out.getvalue()

    def test_needs_yes_and_the_exact_name(self):
        for args in ((), ("--yes",), ("--name", NAME), ("--yes", "--name")):
            self.assertEqual(self.call(*args)[0], 2)
        self.assertEqual(self.call("--yes", "--name", "oci-micro-wrong")[0], 1)
        self.assertEqual(self.state()["pending"], PENDING)

    def test_refuses_while_an_activation_record_exists(self):
        for record in ({"state": "ACTIVE", "github_disabled_confirmed": True,
                        "requested_at": NOW.isoformat(), "activated_at": NOW.isoformat(),
                        "confirmed_at": NOW.isoformat()}, {"broken": True}):
            (self.config / "activation.json").write_text(json.dumps(record))
            code, text = self.call("--yes", "--name", NAME)
            self.assertEqual(code, 1)
            self.assertIn("DISABLED일 때만", text)
            self.assertEqual(self.state()["pending"], PENDING)

    def test_releases_a_plan_request_with_or_without_a_job_id(self):
        for extra in ({}, {"id": "ocid1.ormjob.oc1.ap-osaka-1.planxyz"}):
            self.write(dict(STATE, pending=dict(PENDING, operation="PLAN", **extra)))
            code, text = self.call("--yes", "--name", NAME)
            self.assertEqual(code, 0, text)
            self.assertNotIn("pending", self.state())
            self.assertIn("대기 요청 PLAN 해제", text)

    def test_refuses_an_accepted_apply_or_an_external_request(self):
        for pending in (dict(PENDING, id="ocid1.ormjob.x"), dict(PENDING, external=True),
                        dict(PENDING, operation="PLAN", external=True)):
            self.write(dict(STATE, pending=pending))
            self.assertEqual(self.call("--yes", "--name", NAME)[0], 1)
            self.assertEqual(self.state()["pending"], pending)

    def test_release_keeps_halt_counters_and_history(self):
        code, text = self.call("--yes", "--name", NAME)
        self.assertEqual(code, 0, text)
        state = self.state()
        self.assertEqual(state["halt"], "UNKNOWN_ERROR")
        self.assertEqual((state["runs"], state["attempts"], state["plans"]), (51, 7, 2))
        self.assertEqual(state["halt_history"], STATE["halt_history"])
        self.assertIn("Plan …aafiha", text)
        self.assertNotIn(PLAN, text)
        self.assertEqual(self.call("--yes", "--name", NAME)[0], 1)   # nothing left

    def test_ctl_and_workflow_know_the_command(self):
        ctl = (ROOT / "deploy" / "oci-retryctl").read_text()
        self.assertIn('  release-pending)\n    as_service release-pending "$@"', ctl)
        self.assertIn("mode=release-pending", (ROOT / ".github/workflows/oci-deploy.yml").read_text())
        self.assertIn(deploy.RELEASE_PENDING, deploy.MICRO_ONLY_MODES)


if __name__ == "__main__":
    unittest.main()
