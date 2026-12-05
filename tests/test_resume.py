"""Resume on the existing Micro: no launch, bounded console, one conditional soft reset,
key registration through keysync, and key cleanup on success and on every failure."""

import sys
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import deploy_remote as remote  # noqa: E402
import oci_deploy as deploy  # noqa: E402
import oci_probe as probe  # noqa: E402
import oci_retry as retry  # noqa: E402
import test_oci_deploy as dry  # noqa: E402
from test_oci_deploy_step_b import (CONSOLE, MICRO, NOW, FakeKey, FakeMicro,  # noqa: E402
                                    oci_fakes, prepared)

# What Step B-2 left on the console: final stage started, never finished, no host keys.
BLOCKED = (b"Cloud-init v. 25.1 running 'modules:final' at Thu, 26 Nov 2026 10:48:30 +0000\n"
           b"[  256.38] cloud-init[1516]: Setting up liberror-perl (0.17029-2) ...\n"
           b"[  OK  ] Finished oci-retry-keysync.service - Sync recovery SSH keys.\n")


def resume_run(contents=(CONSOLE,), micro=None, age=timedelta(hours=1), stored=0):
    d, requests, digest, instance = prepared(existing=True)
    instance.time_created = NOW - age
    d.console.contents[:] = list(contents)
    for n in range(stored):
        d.console.stored[f"ocid1.consolehistory.oc1..old{n}"] = b""
    micro = micro or FakeMicro(check_failures=0, resume=True)
    micro.source = instance
    dep = deploy.Deployment(d, requests, digest, FakeKey(), remote=micro,
                            sleep=lambda seconds: None, clock=lambda: NOW)
    return d, requests, dep, micro, instance


class ResumeFlowTests(unittest.TestCase):
    def run_ok(self, *args, **kwargs):
        d, requests, dep, micro, instance = resume_run(*args, **kwargs)
        with patch.object(deploy.Deploy, "billing", lambda self: None):
            code = dep.run(NOW)
        return d, requests, dep, micro, instance, code

    def test_blocked_cloud_init_gets_exactly_one_soft_reset(self):
        d, requests, dep, micro, instance, code = self.run_ok([BLOCKED, CONSOLE])
        self.assertEqual(code, 0, dry.text(d))
        d.compute.instance_action.assert_called_once_with(MICRO, "SOFTRESET")
        d.compute.launch_instance.assert_not_called()
        self.assertEqual(d.compute.capture_console_history.call_count, 2)
        self.assertEqual(d.console.deleted, set(d.console.stored))
        self.assertIn("소프트 재부팅 1회", dry.text(d))

    def test_still_blocked_after_the_reset_stops_without_a_second_one(self):
        d, requests, dep, micro, instance = resume_run([BLOCKED])
        with self.assertRaisesRegex(deploy.Stop, "검증 없이 접속하지 않음"):
            dep.run(NOW)
        d.compute.instance_action.assert_called_once()
        self.assertEqual(d.compute.capture_console_history.call_count,
                         len(requests["console"]["waits_s"]))
        self.assertEqual(micro.commands, [])  # never connected without verified host keys

    def test_young_instance_is_not_rebooted(self):
        d, requests, dep, micro, instance = resume_run([BLOCKED, CONSOLE], age=timedelta(minutes=5))
        with patch.object(deploy.Deploy, "billing", lambda self: None):
            self.assertEqual(dep.run(NOW), 0, dry.text(d))
        d.compute.instance_action.assert_not_called()

    def test_console_near_its_cap_is_not_captured(self):
        d, requests, dep, micro, instance = resume_run(stored=9)
        with self.assertRaisesRegex(deploy.Stop, "캡처 여유가 없습니다"):
            dep.run(NOW)
        d.compute.capture_console_history.assert_not_called()
        d.compute.delete_console_history.assert_not_called()  # others' histories untouched
        self.assertNotIn(deploy.KEY_METADATA, instance.metadata)  # key cleared on the way out

    def test_new_key_is_registered_through_keysync_only(self):
        d, requests, dep, micro, instance, code = self.run_ok()
        self.assertEqual(code, 0, dry.text(d))
        sent = [c.args[1].metadata for c in d.compute.update_instance.call_args_list]
        self.assertEqual(sent[0][deploy.KEY_METADATA], dep.key.public)
        self.assertEqual((sent[0]["ssh_authorized_keys"], sent[0]["user_data"]), ("x", "u"))
        self.assertNotIn(deploy.KEY_METADATA, sent[-1])
        stat = next(i for i, c in enumerate(micro.commands) if c.startswith("stat -c"))
        install = next(i for i, c in enumerate(micro.commands) if "install.sh" in c)
        self.assertLess(stat, install)  # access verified before anything is installed

    def test_disabled_keysync_timer_or_loose_key_file_mode_stops(self):
        for micro in (FakeMicro(resume=True, keysync_timer="disabled"),
                      FakeMicro(resume=True, key_mode="ubuntu:ubuntu 755\nubuntu:ubuntu 666\n")):
            with self.subTest():
                d, requests, dep, micro, instance = resume_run(micro=micro)
                with self.assertRaises(deploy.Stop):
                    dep.run(NOW)
                self.assertFalse(any("install.sh" in c for c in micro.commands))
                self.assertNotIn(deploy.KEY_METADATA, instance.metadata)
                self.assertTrue(micro.revoked)
                self.assertEqual(micro.commands[-1], "true")

    def test_failure_before_ssh_still_clears_the_key(self):
        d, requests, dep, micro, instance = resume_run([b"nothing yet"], age=timedelta(minutes=5))
        with self.assertRaises(deploy.Stop):
            dep.run(NOW)
        self.assertNotIn(deploy.KEY_METADATA, instance.metadata)
        self.assertIn("미확인 · SSH 연결 전 종료 · 메타데이터에서 제거했으므로", dry.text(d))
        self.assertEqual(d.console.deleted, set(d.console.stored))

    def test_failure_after_ssh_revokes_on_the_micro_too(self):
        d, requests, dep, micro, instance = resume_run(
            micro=FakeMicro(resume=True, fail=["install.sh"]))
        with self.assertRaises(remote.RemoteError):
            dep.run(NOW)
        self.assertTrue(micro.revoked and micro.stale == 0)
        self.assertNotIn(deploy.KEY_METADATA, instance.metadata)
        self.assertIn("4 같은 키로 새 접속 · 거부 확인(sshd가 키를 거부)", dry.text(d))
        d.identity.create_policy.assert_not_called()


class InterruptionTests(unittest.TestCase):
    def test_time_limit_stops_and_still_cleans_up(self):
        d, requests, dep, micro, instance = resume_run()
        dep.TIME_LIMIT = -1
        with self.assertRaisesRegex(deploy.Stop, "실행 시간 한도"):
            dep.run(NOW)
        self.assertIn("정리(정상·비정상 종료 공통)", dry.text(d))
        d.compute.update_instance.assert_not_called()  # stopped before the key was sent

    def test_cancelled_job_still_clears_the_key(self):
        micro = FakeMicro(resume=True)

        def cancelled(limit=900, interval=15):
            raise SystemExit("signal 15")  # what the SIGTERM handler raises
        micro.wait_ready = cancelled
        d, requests, dep, micro, instance = resume_run(micro=micro)
        with self.assertRaises(SystemExit):
            dep.run(NOW)
        self.assertNotIn(deploy.KEY_METADATA, instance.metadata)
        self.assertEqual(d.console.deleted, set(d.console.stored))


class ResumeGuardTests(unittest.TestCase):
    """The resume allowlist against real SDK request construction."""

    def setUp(self):
        import oci

        self.oci = oci
        self.sent = sent = Mock(return_value=NS(data=NS(id="ok")))
        patcher = patch.object(oci.base_client.BaseClient, "call_api",
                               lambda client, *a, **k: sent(*a, **k))
        patcher.start()
        self.addCleanup(patcher.stop)
        _, self.requests, _, _ = prepared(existing=True)
        self.key = FakeKey().public
        deploy.write_guard(oci, deploy.step_b_allowlist(oci, self.requests, self.key, {MICRO}))
        signer = Mock(spec=oci.auth.signers.SecurityTokenSigner)
        self.compute = oci.core.ComputeClient({"region": retry.REGION}, signer=signer,
                                              retry_strategy=oci.retry.NoneRetryStrategy())

    def metadata(self, value):
        return self.oci.core.models.UpdateInstanceDetails(metadata={
            "ssh_authorized_keys": "x", "user_data": "u", deploy.KEY_METADATA: value})

    def test_launch_is_not_even_in_the_allowlist(self):
        allowed = deploy.step_b_allowlist(self.oci, self.requests, self.key, {MICRO})
        self.assertNotIn("launch_instance", allowed)
        with self.assertRaises(probe.ReadOnlyViolation):
            self.compute.launch_instance(self.oci.core.models.LaunchInstanceDetails(
                shape=deploy.MICRO_SHAPE, display_name=deploy.MICRO_NAME))
        self.sent.assert_not_called()

    def test_one_soft_reset_of_our_micro_only(self):
        for action in ("STOP", "TERMINATE", "RESET"):
            with self.assertRaises(probe.ReadOnlyViolation):
                self.compute.instance_action(MICRO, action)
        with self.assertRaises(probe.ReadOnlyViolation):
            self.compute.instance_action("ocid1.instance.oc1..other", "SOFTRESET")
        self.compute.instance_action(MICRO, "SOFTRESET")
        with self.assertRaises(probe.ReadOnlyViolation):
            self.compute.instance_action(MICRO, "SOFTRESET")  # second reset refused
        self.assertEqual(len(self.sent.call_args_list), 1)
        with self.assertRaises(probe.ReadOnlyViolation):
            self.compute.terminate_instance(MICRO)

    def test_only_this_runs_key_can_be_registered(self):
        self.compute.update_instance(MICRO, self.metadata(self.key))
        for value in ("ssh-ed25519 " + "Z" * 68 + " someone", self.key + "\nssh-ed25519 " + "Z" * 68):
            with self.assertRaises(probe.ReadOnlyViolation):
                self.compute.update_instance(MICRO, self.metadata(value))
        self.assertEqual(len(self.sent.call_args_list), 1)


def with_micro():
    """A fresh fake tenancy that already has our Micro (no dry-run run on it yet)."""
    d = dry.fake()
    oci_fakes(d, existing=True)
    return d


class ResumeGateTests(unittest.TestCase):
    def run_apply(self, mode, d, approved):
        import oci

        with patch.object(deploy, "Deploy", return_value=d), \
                patch.object(retry, "auth_config", return_value=({}, None)), \
                patch.object(deploy, "write_guard") as guard, \
                patch.object(deploy, "OneTimeKey", return_value=FakeKey()) as keys, \
                patch.object(deploy.Deployment, "run", return_value=0) as run:
            code, lines = deploy.run_apply(oci, {}, NOW, approved, "", mode=mode)
        return code, "\n".join(lines), guard, keys, run

    def test_resume_hash_gets_the_resume_allowlist(self):
        _, digest = with_micro().dry_run()
        code, text, guard, keys, run = self.run_apply("resume", with_micro(), digest)
        self.assertEqual(code, 0, text)
        allowed = guard.call_args_list[1].args[1]
        self.assertNotIn("launch_instance", allowed)
        self.assertIn("instance_action", allowed)
        self.assertEqual(guard.call_args_list[-1].args[1], {})  # writes closed again at the end
        self.assertIn("5 러너의 일회용 개인 키", text)

    def test_mode_must_match_the_state(self):
        _, digest = with_micro().dry_run()
        code, text, guard, keys, run = self.run_apply("apply", with_micro(), digest)
        self.assertEqual(code, 1)
        self.assertIn("계획은 resume입니다(요청 apply)", text)
        run.assert_not_called()
        keys.assert_not_called()
        d = dry.fake()
        code, text, guard, keys, run = self.run_apply("resume", d, "0" * 64)
        self.assertIn("계획은 apply입니다(요청 resume)", text)
        run.assert_not_called()

    def test_resume_needs_an_approved_hash(self):
        with patch("builtins.print") as out, \
                patch.object(deploy, "read_request", return_value={"mode": "resume"}):
            self.assertEqual(deploy.main(["request", "x"], env={}), 2)
        self.assertIn("resume에는 승인한 plan_sha256이 필요합니다", out.call_args.args[0])


class StreamingTests(unittest.TestCase):
    def test_lines_are_printed_as_they_are_written(self):
        d = dry.fake()
        seen = []
        d.out = seen.append
        d.section("단계 · 1 인스턴스")
        d.row("인스턴스", "기존 재사용")
        self.assertRegex(seen[0], r"^\[\d\d:\d\d:\d\d\] ### 단계 · 1 인스턴스$")
        self.assertRegex(seen[1], r"^\[\d\d:\d\d:\d\d\] - 인스턴스 · 기존 재사용$")
        self.assertEqual(d.lines[-1], "- 인스턴스 · 기존 재사용")  # summary keeps no time stamp


if __name__ == "__main__":
    unittest.main()
