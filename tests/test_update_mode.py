"""mode=update: a program update on a Micro whose retry may be ACTIVE.

The installation may only start while the retry is idle and no Stack job is in progress, the
approval and activation records and the timer must come through unchanged, and a failed update
ends with the previous release restored under the run lock or, failing that, the retry stopped.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import deploy_diagnose as dx  # noqa: E402
import oci_deploy as deploy  # noqa: E402
import test_oci_deploy as dry  # noqa: E402
from test_check_diagnostics import installed  # noqa: E402
from test_oci_deploy_step_b import MICRO, NOW, FakeKey, FakeMicro  # noqa: E402

OLD_RELEASE, VENV = "0123456789ab", "ba9876543210"
PENDING = {"name": "oci-micro-9ce5fc54", "operation": "PLAN", "time": "2026-11-26T23:20:16+00:00"}


class LiveMicro(FakeMicro):
    """FakeMicro plus what an update reads: the release links, the kept records, the state
    file, the installed code's fingerprints and the lock-holding restore command."""

    def __init__(self, active=True, **options):
        super().__init__(resume=True, check_failures=0, timer="enabled" if active else "disabled",
                         **options)
        self.release, self.venv = OLD_RELEASE, VENV
        self.new_release = deploy.release_id()
        self.outside_same = True          # oci-retryctl and the units already equal the repository
        self.lock_busy = 0                # how many restore attempts find the run lock held
        self.install_changes = None       # e.g. a record the installation must not have touched
        self.lose_connection_after_install = False
        (self.config / "target.json").write_text('{"name": "fixture"}')
        (self.state_dir / "state.json").write_text(json.dumps({"version": 1, "runs": 16,
                                                              "pending": PENDING}))

    def digest(self, path):
        name = path.rsplit("/", 1)[-1]
        return hashlib.sha256((self.config / name).read_bytes()).hexdigest()

    def run(self, command, stdin=None, timeout=600):
        if not self.online:
            return 255, b""
        if command == f"readlink -f {deploy.PREFIX}/current {deploy.PREFIX}/venv":
            self.commands.append(command)
            return 0, (f"{deploy.PREFIX}/releases/{self.release}\n"
                       f"{deploy.PREFIX}/venvs/{self.venv}\n").encode()
        if command.startswith("sudo -n sha256sum " + deploy.KEPT_RECORDS[0]):
            self.commands.append(command)
            return 0, "".join(f"{self.digest(path)}  {path}\n" for path in deploy.KEPT_RECORDS
                              if (self.config / path.rsplit('/', 1)[-1]).exists()).encode()
        if command == "sudo -n stat -c '%a %U:%G %s' /etc/oci-retry/env":
            self.commands.append(command)
            return 0, f"{self.env_mode} {(self.config / 'env').stat().st_size}\n".encode()
        if command == "sudo -n cat /var/lib/oci-retry/state.json":
            self.commands.append(command)
            return 0, (self.state_dir / "state.json").read_bytes()
        if command == dx.CODE_COMMAND:
            self.commands.append(command)
            digests = deploy.code_digests()
            current = self.release == self.new_release
            return 0, "".join(
                f"{digests[name] if (current if name.startswith('scripts/') else self.outside_same) else '0' * 64}"
                f"  {path}\n" for path, name in dx.SERVER_CODE).encode()
        if command.startswith(f"sudo -n flock -n {deploy.RUN_LOCK} sh -c"):
            self.commands.append(command)
            if self.lock_busy:
                self.lock_busy -= 1
                return 1, b""
            self.release = re.search(r"releases/([0-9a-f]{12})", command).group(1)
            self.venv = re.search(r"venvs/([0-9a-f]{12})", command).group(1)
            return 0, b""
        code, out = super().run(command, stdin, timeout)
        if command.startswith("sudo -n bash ") and "deploy/install.sh" in command and code == 0:
            self.release = self.new_release
            if self.install_changes:
                self.install_changes(self)
            if self.lose_connection_after_install:
                self.online = False
        return code, out


def update_run(fake=None, jobs=(), clock=NOW):
    import oci

    d, instance = installed()
    d.plan_kind = "update"
    code, digest = d.dry_run()
    assert code == 0, dry.text(d)
    requests = d.requests()
    domains = d.oci.identity_domains.IdentityDomainsClient
    d.oci = NS(core=oci.core, identity=oci.identity, util=oci.util, usage_api=oci.usage_api,
               identity_domains=NS(models=oci.identity_domains.models, IdentityDomainsClient=domains))
    d.rm.list_jobs.return_value = dry.page(*jobs)
    fake = fake or LiveMicro()
    fake.source = instance
    waits = []
    dep = deploy.Deployment(d, requests, digest, FakeKey(), remote=fake, sleep=waits.append,
                            clock=lambda: clock)
    error = None
    try:
        code = dep.run(NOW)
    except (deploy.Stop, deploy.RemoteError) as stop:
        error, code = stop, 1
    return NS(d=d, dep=dep, fake=fake, instance=instance, code=code, error=error, waits=waits,
              report=dry.text(d))


def records(fake):
    return {name: (fake.config / name).read_bytes()
            for name in ("activation.json", "approval.json", "target.json", "env")
            if (fake.config / name).exists()}


def installs(fake):
    return [c for c in fake.commands if c.startswith("sudo -n bash ") and "deploy/install.sh" in c]


CHANGES_ACTIVATION = re.compile(r"oci-retryctl (enable|disable|confirm-activation|stop-now|approve|"
                                r"telegram-|guard|clear-halt)|systemctl (start|stop|restart|enable|"
                                r"disable) oci-retry\.(timer|service)")


class PlanTests(unittest.TestCase):
    def test_plan_names_the_guarantees_and_has_its_own_hash(self):
        hashes = {}
        for kind in ("update", "verify"):
            d, _ = installed()
            d.plan_kind = kind
            code, hashes[kind] = d.dry_run()
            self.assertEqual(code, 0, dry.text(d))
        self.assertNotEqual(hashes["update"], hashes["verify"])
        d, _ = installed()
        d.plan_kind = "update"
        plan = d.gather()
        steps = plan["steps"]
        for earlier, later in (("retry_idle", "install"), ("no_stack_job_in_progress", "install"),
                               ("install", "check"), ("status", "records_and_timer_unchanged"),
                               ("installed_code_matches", "revoke_key")):
            self.assertLess(steps.index(earlier), steps.index(later))
        update = plan["update"]
        self.assertEqual((update["run_lock"], update["retry_service_must_be"],
                          update["stack_jobs_in_progress_must_be"]),
                         ("/var/lib/oci-retry/lock", "inactive or failed (stopped)", 0))
        self.assertFalse(update["starts_plan_or_apply"] or update["forces_a_run"])
        self.assertIn("/etc/oci-retry/activation.json", update["kept_records"])
        self.assertIn("/etc/oci-retry/approval.json", update["kept_records"])
        self.assertTrue(any("previous release restored" in w for w in plan["writes"]))
        self.assertIn("update", deploy.CHECK_ONLY_MODES)       # full pre-check: cost, jobs, IAM

    def test_job_in_progress_stops_the_plan_before_any_connection(self):
        d, _ = installed()
        d.plan_kind = "update"
        d.rm.list_jobs.return_value = dry.page(NS(id="j", operation="APPLY", display_name="x",
                                                  lifecycle_state="IN_PROGRESS", time_created=NOW))
        self.assertEqual(d.dry_run(), (1, None))
        self.assertIn("진행 중인 Stack Job이 있습니다", dry.text(d))


class UpdateTests(unittest.TestCase):
    def test_active_micro_is_updated_and_left_exactly_as_active_as_before(self):
        fake = LiveMicro()
        before, state = records(fake), (fake.state_dir / "state.json").read_bytes()
        run = update_run(fake)
        self.assertEqual((run.code, run.error), (0, None), run.report[-2500:])
        self.assertEqual(records(fake), before)                # approvals, activation, target, env
        self.assertEqual((fake.state_dir / "state.json").read_bytes(), state)   # pending untouched
        self.assertEqual((fake.activation_state(), fake.timer_on), ("ACTIVE", True))
        self.assertEqual(fake.release, fake.new_release)
        self.assertEqual(len(installs(fake)), 1)
        for command in fake.commands:
            self.assertIsNone(CHANGES_ACTIVATION.search(command), command)
            self.assertNotIn("flock", command)                 # nothing had to be restored
        for line in ("갱신 전 · 활성화 상태 ACTIVE · 타이머 enabled/active · 재시도 서비스 inactive · "
                     "HALT 없음 · 대기 요청 PLAN · Job ID 없음 · 2026-11-26T23:20 UTC",
                     "대기 요청 처리 · 기록을 고치지 않음",
                     "갱신 직전 · 재시도 서비스 inactive · 진행 중 Stack Job 0건",
                     "check · PASS", "status · PASS · 활성화 상태 ACTIVE",
                     "승인·활성화·대상 기록 변경 없음 · 서버 코드 저장소와 같음",
                     "프로그램 갱신 · 완료 · 활성화 상태와 타이머 그대로",
                     "4 같은 키로 새 접속 · 거부 확인"):
            self.assertIn(line, run.report)
        self.assertNotIn(deploy.KEY_METADATA, run.instance.metadata)
        run.d.rm.create_job.assert_not_called()
        # the order: the state is read, then the installation, then the checks
        order = [fake.commands.index(next(c for c in fake.commands if needle in c))
                 for needle in ("cat /var/lib/oci-retry/state.json", "deploy/install.sh",
                                "oci-retryctl check")]
        self.assertEqual(order, sorted(order))

    def test_disabled_micro_is_updated_and_stays_disabled(self):
        run = update_run(LiveMicro(active=False))
        self.assertEqual((run.code, run.error), (0, None), run.report[-2500:])
        self.assertEqual((run.fake.activation_state(), run.fake.timer_on), ("DISABLED", False))
        self.assertIn("갱신 전 · 활성화 상태 DISABLED · 타이머 disabled/inactive", run.report)

    def test_running_retry_or_job_in_progress_means_nothing_is_installed(self):
        busy = LiveMicro()
        busy.service_state = "activating"
        job = NS(id="j", operation="PLAN", display_name="oci-micro-1", time_created=NOW,
                 lifecycle_state="IN_PROGRESS")
        for run in (update_run(busy), update_run(LiveMicro(), jobs=[job])):
            self.assertIn("아무것도 바꾸지 않음", str(run.error))
            self.assertEqual(installs(run.fake), [])
            self.assertEqual((run.fake.release, run.fake.activation_state()), (OLD_RELEASE, "ACTIVE"))
            self.assertIn("이전 버전 · 그대로임", run.report) if "갱신 실패 처리" in run.report else None
            self.assertFalse(any("oci-retryctl disable" in c for c in run.fake.commands))
            self.assertTrue(run.fake.revoked)

    def test_retry_unit_left_failed_by_a_stopped_run_does_not_block_the_update(self):
        """2026-12-03: deactivate stopped a run in progress and the unit stayed "failed"."""
        stopped = LiveMicro(active=False)
        stopped.service_state = "failed"
        run = update_run(stopped)
        self.assertEqual((run.code, run.error), (0, None), run.report[-2500:])
        self.assertIn("갱신 직전 · 재시도 서비스 failed · 진행 중 Stack Job 0건", run.report)
        self.assertEqual(len(installs(stopped)), 1)
        self.assertEqual(stopped.activation_state(), "DISABLED")

    def test_unreadable_state_means_nothing_is_installed(self):
        fake = LiveMicro()
        (fake.state_dir / "state.json").write_text("not json")
        run = update_run(fake)
        self.assertIn("갱신 전 상태를 모두 읽지 못했습니다", str(run.error))
        self.assertEqual(installs(fake), [])

    def test_installation_is_not_started_just_before_a_timer_tick(self):
        near = datetime(2026, 11, 26, 12, 18, 30, tzinfo=timezone.utc)   # 90 s before :20
        run = update_run(clock=near)
        self.assertEqual((run.code, run.error), (0, None), run.report[-1500:])
        self.assertIn(90 + deploy.BOUNDARY_SETTLE_S, run.waits)
        self.assertIn("타이머 경계(:00/:20/:40 UTC) 직전에는 시작하지 않음(보조 장치)", run.report)
        calm = update_run()
        self.assertNotIn("보조 장치", calm.report)

    def test_failed_installation_leaves_the_previous_release_and_the_activation(self):
        fake = LiveMicro(fail=["install.sh"])
        before = records(fake)
        run = update_run(fake)
        self.assertIsNotNone(run.error)
        self.assertEqual((fake.release, fake.activation_state(), fake.timer_on),
                         (OLD_RELEASE, "ACTIVE", True))
        self.assertEqual(records(fake), before)
        self.assertIn("이전 버전 · 그대로임(프로그램이 바뀌기 전에 중단됨)", run.report)
        self.assertIn("프로그램 갱신 실패 · 이전 버전으로 복구됨 · 활성화 상태 유지", run.report)
        self.assertFalse(any("oci-retryctl disable" in c for c in fake.commands))
        self.assertTrue(fake.revoked)

    def test_failed_check_after_installation_restores_the_previous_release_under_the_lock(self):
        fake = LiveMicro()
        fake.check_failures, fake.check_mode = 99, "python"
        run = update_run(fake)
        self.assertIn("필수 검증을 모두 통과하지 못했습니다", str(run.error))
        self.assertEqual((fake.release, fake.venv), (OLD_RELEASE, VENV))
        self.assertEqual((fake.activation_state(), fake.timer_on), ("ACTIVE", True))
        restore = [c for c in fake.commands if "flock" in c]
        self.assertEqual(restore, [deploy.Deployment.restore_script(OLD_RELEASE, VENV)])
        self.assertIn("이전 버전 복구 · 확인 · 실행 잠금을 쥔 채 전환", run.report)
        self.assertFalse(any("oci-retryctl disable" in c for c in fake.commands))
        self.assertEqual(run.code, 1)

    def test_changed_record_or_timer_after_installation_is_a_failure(self):
        def drop_december(fake):
            (fake.config / "approval.json").write_text("[]")

        def timer_off(fake):
            fake.timer = "disabled"
        for change, word in ((drop_december, "records"), (timer_off, "enabled")):
            fake = LiveMicro()
            fake.install_changes = change
            run = update_run(fake)
            self.assertIn("갱신 후 상태가 갱신 전과 다르거나 확인되지 않습니다", str(run.error))
            self.assertIn(word, str(run.error))
            self.assertEqual(fake.release, OLD_RELEASE)

    def test_held_lock_is_waited_for_and_a_restore_that_cannot_be_confirmed_stops_the_retry(self):
        waited = LiveMicro()
        waited.check_failures, waited.check_mode, waited.lock_busy = 99, "python", 2
        run = update_run(waited)
        self.assertEqual((waited.release, waited.activation_state()), (OLD_RELEASE, "ACTIVE"))
        self.assertEqual(len([c for c in waited.commands if "flock" in c]), 3)
        stuck = LiveMicro()
        stuck.check_failures, stuck.check_mode, stuck.lock_busy = 99, "python", 9
        run = update_run(stuck)
        self.assertEqual(len([c for c in stuck.commands if "flock" in c]), 3)   # bounded
        self.assertIn("sudo -n oci-retryctl disable", stuck.commands)
        self.assertEqual((stuck.activation_state(), stuck.timer_on), ("DISABLED", False))
        self.assertIn("프로그램 갱신 실패 · 자동 재시도를 껐음(재활성화 필요)", run.report)

    def test_update_that_changes_files_outside_the_release_is_stopped_not_half_restored(self):
        fake = LiveMicro()
        fake.outside_same = False             # oci-retryctl or a unit differs: a link cannot undo it
        fake.check_failures, fake.check_mode = 99, "python"
        run = update_run(fake)
        self.assertFalse(any("flock" in c for c in fake.commands))
        self.assertIn("sudo -n oci-retryctl disable", fake.commands)
        self.assertEqual(fake.activation_state(), "DISABLED")
        self.assertIn("이전 버전 복구 · 불가", run.report)

    def test_lost_connection_after_installation_is_reported_as_unconfirmed(self):
        fake = LiveMicro()
        fake.lose_connection_after_install = True
        run = update_run(fake)
        self.assertEqual(run.code, 1)
        self.assertNotIn("프로그램 갱신 · 완료", run.report)
        self.assertIn("확인 필요", run.report)

    def test_guard_admits_only_the_key_and_the_console_capture(self):
        import oci

        d, instance = installed()
        d.plan_kind = "update"
        d.dry_run()
        allowed = deploy.step_b_allowlist(oci, d.requests(), FakeKey().public, {MICRO})
        self.assertEqual(set(allowed), {"update_instance", "capture_console_history",
                                        "delete_console_history"})


class RestoreCommandTests(unittest.TestCase):
    """The restore command itself, run by a real shell with the real flock."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.prefix = Path(tmp.name) / "opt"
        for kind, names in (("releases", ("aaaaaaaaaaaa", "bbbbbbbbbbbb")), ("venvs", ("cccccccccccc",
                                                                                      "dddddddddddd"))):
            for name in names:
                (self.prefix / kind / name).mkdir(parents=True)
        os.symlink("releases/bbbbbbbbbbbb", self.prefix / "current")    # the new release is live
        os.symlink("venvs/dddddddddddd", self.prefix / "venv")
        self.lock = Path(tmp.name) / "lock"
        self.lock.touch()
        script = deploy.Deployment.restore_script("aaaaaaaaaaaa", "cccccccccccc",
                                                  prefix=str(self.prefix), lock=str(self.lock))
        self.assertTrue(script.startswith("sudo -n flock -n "))
        self.script = script.removeprefix("sudo -n ")

    def links(self):
        return os.readlink(self.prefix / "current"), os.readlink(self.prefix / "venv")

    def test_switches_both_links_back(self):
        done = subprocess.run(["bash", "-c", self.script], capture_output=True)
        self.assertEqual(done.returncode, 0, done.stderr.decode())
        self.assertEqual(self.links(), ("releases/aaaaaaaaaaaa", "venvs/cccccccccccc"))
        self.assertEqual(sorted(p.name for p in self.prefix.iterdir()),
                         ["current", "releases", "venv", "venvs"])       # no temporary link left

    def test_changes_nothing_while_a_run_holds_the_lock(self):
        """The lock is the one the runner takes (fcntl.flock on the same file)."""
        import local_state

        with local_state.Lock(self.lock.parent):
            done = subprocess.run(["bash", "-c", self.script], capture_output=True)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(self.links(), ("releases/bbbbbbbbbbbb", "venvs/dddddddddddd"))

    def test_runner_skips_itself_while_the_installer_holds_the_lock(self):
        """The other direction, as install.sh does it: flock from the shell, the runner's own
        Lock class then reports Busy instead of running."""
        import local_state

        holder = subprocess.Popen(["flock", "-n", str(self.lock), "sh", "-c", "echo held; sleep 5"],
                                  stdout=subprocess.PIPE)
        try:
            self.assertEqual(holder.stdout.readline().strip(), b"held")
            with self.assertRaises(local_state.Busy):
                with local_state.Lock(self.lock.parent):
                    pass
        finally:
            holder.kill()
            holder.wait()
            holder.stdout.close()

    def test_install_script_takes_that_lock_before_it_touches_the_program(self):
        text = (ROOT / "deploy/install.sh").read_text()
        lock = text.index('flock -n 9 || die')
        self.assertIn('exec 9<>"$STATE/lock"', text[:lock])
        self.assertLess(lock, text.index('is-active --quiet oci-retry.service'))
        for later in ('mv -T "$stage" "$release"', 'mv -Tf "$PREFIX/.current.new" "$PREFIX/current"',
                      'mv -Tf "$PREFIX/.venv.new" "$PREFIX/venv"'):
            self.assertLess(lock, text.index(later))
        self.assertEqual(deploy.RUN_LOCK, "/var/lib/oci-retry/lock")


if __name__ == "__main__":
    unittest.main()
