"""Step B end to end against fakes: launch, verified SSH, install, IAM, checks, key revocation,
interruption and resume. No OCI request and no SSH connection leaves this process.
"""

import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import deploy_remote as remote  # noqa: E402
import oci_deploy as deploy  # noqa: E402
import oci_retry as retry  # noqa: E402
import test_oci_deploy as dry  # noqa: E402

NOW = datetime(2026, 11, 26, 12, tzinfo=timezone.utc)
MICRO = "ocid1.instance.oc1.ap-osaka-1.anvwmicro0000001"
IP = "203.0.113.50"
HOST_ED = "AAAAC3NzaC1lZDI1NTE5AAAAI" + "H" * 43
HOST_EC = "AAAAE2VjZHNhLXNoYTItbmlzdHAyNTYAAAAI" + "E" * 100
CONSOLE = ("[  12.0] cloud-init[812]: boot noise\n" + remote.BEGIN + "\n"
           f"ssh-ed25519 {HOST_ED}\necdsa-sha2-nistp256 {HOST_EC}\n" + remote.END + "\n").encode()


class FakeKey:
    def __init__(self):
        self.public = "ssh-ed25519 " + "K" * 68 + " oci-retry-onetime-1"
        self.comment = "oci-retry-onetime-1"
        self.pinned = None
        self.known_hosts = Path("/nonexistent/known_hosts")
        self.path = Path("/nonexistent/id")

    def pin(self, host, keys):
        if not keys:
            raise remote.RemoteError("no keys")
        self.pinned = (host, keys)

    def close(self):
        self.closed = True


class FakeMicro:
    """Answers remote commands like a fresh Micro would. Records everything."""

    def __init__(self, fail=None, check_failures=1, timer="disabled", imds="차단됨 또는 응답 없음",
                 cloud_init=0):
        self.commands, self.files, self.fail = [], {}, set(fail or ())
        self.check_failures, self.timer, self.imds, self.cloud_init = check_failures, timer, imds, cloud_init
        self.revoked = False
        self.src = {}

    def __call__(self, host, key, sleep=None):
        self.host, self.key = host, key
        return self

    def wait_ready(self, limit=900, interval=15):
        self.commands.append("wait_ready")

    def run(self, command, stdin=None, timeout=600):
        self.commands.append(command)
        if command == "true":
            return (255, b"") if self.revoked else (0, b"")
        for word in self.fail:
            if word in command:
                return 1, b"failed"
        if command.startswith("cloud-init status"):
            return self.cloud_init, b"status: done\n"
        if "tar -xzf" in command:
            with tarfile.open(fileobj=io.BytesIO(stdin), mode="r:gz") as archive:
                for member in archive.getmembers():
                    self.src[member.name] = archive.extractfile(member).read()
            return 0, b""
        if "sha256sum" in command:
            names = command.split("sha256sum ", 1)[1].split()
            return 0, "".join(f"{hashlib.sha256(self.src[n]).hexdigest()}  {n}\n"
                              for n in names).encode()
        if "install -m" in command:
            self.files[command.split()[-1]] = stdin.decode()
            return 0, b""
        if "is-enabled oci-retry.timer" in command:
            return (0 if self.timer == "enabled" else 1), f"{self.timer}\n".encode()
        if "test -e /etc/oci-retry/activation.json" in command:
            return 1, b""
        if "oci-retryctl check" in command:
            if self.check_failures:
                self.check_failures -= 1
                return 1, b"- \xec\x8b\xa4\xed\x8c\xa8 \xc2\xb7 PERMISSION_ERROR\nCHECK_FAILED\n"
            return 0, f"- 정보 · 자동화 서버 OCID · {MICRO}\nCHECK_PASSED\n".encode()
        if "oci-retryctl security" in command:
            return 0, f"## 다른 로컬 사용자의 인스턴스 메타데이터 접근(nobody)\n{self.imds}\n##\n".encode()
        if "oci-retryctl validate" in command:
            return 0, b"CONFIG_OK\n"
        if command.startswith("sed -i"):
            self.revoked = True
            return 0, b""
        return 0, b"ok\n"

    def check(self, command, stdin=None, timeout=600, ok=(0,)):
        code, output = self.run(command, stdin, timeout)
        if code not in ok:
            raise remote.RemoteError(f"exit {code}")
        return code, output


def oci_fakes(d, existing=None):
    """Compute/storage/network answers for launch, wait, verify and console capture."""
    instance = NS(id=MICRO, lifecycle_state="RUNNING", shape=deploy.MICRO_SHAPE,
                  availability_domain=dry.AD, compartment_id=dry.TENANCY,
                  display_name=deploy.MICRO_NAME, freeform_tags=dict(deploy.TAGS),
                  metadata={"ssh_authorized_keys": "x", "user_data": "u"})
    if existing:
        d.compute.list_instances.return_value = dry.page(instance)
        d.storage.list_boot_volumes.return_value = dry.page(NS(size_in_gbs=50, lifecycle_state="AVAILABLE"))
        d.limits.get_resource_availability.return_value.data = NS(used=1, available=1)
        d.oci_existing = instance
    d.compute.launch_instance.return_value = NS(data=NS(id=MICRO))
    d.compute.get_instance.return_value = NS(data=instance)
    d.compute.list_boot_volume_attachments.return_value = dry.page(NS(lifecycle_state="ATTACHED",
                                                                      boot_volume_id="bv"))
    d.storage.get_boot_volume.return_value = NS(data=NS(size_in_gbs=50, vpus_per_gb=10))
    d.compute.list_vnic_attachments.return_value = dry.page(NS(lifecycle_state="ATTACHED", vnic_id="v"))
    d.network.get_vnic.return_value = NS(data=NS(subnet_id=dry.SUBNET, public_ip=IP))
    d.compute.capture_console_history.return_value = NS(data=NS(id="h", lifecycle_state="REQUESTED"))
    d.compute.get_console_history.return_value = NS(data=NS(lifecycle_state="SUCCEEDED"))
    d.compute.get_console_history_content.return_value = NS(data=CONSOLE)
    return instance


def prepared(existing=False):
    import oci

    d = dry.fake()
    instance = oci_fakes(d, existing)
    code, digest = d.dry_run()
    assert code == 0, dry.text(d)
    # Step B builds real SDK request models; the clients stay fakes.
    domains = d.oci.identity_domains.IdentityDomainsClient
    d.oci = NS(core=oci.core, identity=oci.identity, util=oci.util,
               identity_domains=NS(models=oci.identity_domains.models, IdentityDomainsClient=domains))
    return d, d.requests(), digest, instance


class StepBRunTests(unittest.TestCase):
    def deployment(self, d, requests, digest, micro, key=None):
        dep = deploy.Deployment(d, requests, digest, key or FakeKey(), remote=micro,
                                sleep=lambda seconds: None)
        dep.CONSOLE_INTERVAL = 0
        return dep

    def test_fresh_deployment_in_order(self):
        d, requests, digest, _ = prepared()
        micro = FakeMicro()
        dep = self.deployment(d, requests, digest, micro)
        with patch.object(deploy.Deploy, "billing", lambda self: self.row("비용", "0.00")):
            self.assertEqual(dep.run(NOW), 0, dry.text(d))
        # one launch, with the retry token derived from the approved plan
        d.compute.launch_instance.assert_called_once()
        self.assertEqual(d.compute.launch_instance.call_args.kwargs,
                         {"opc_retry_token": "oci-retry-micro-" + digest[:32]})
        # host keys pinned from the console before any SSH
        self.assertEqual(dep.key.pinned, (IP, [("ssh-ed25519", HOST_ED),
                                               ("ecdsa-sha2-nistp256", HOST_EC)]))
        self.assertEqual(micro.commands[0], "wait_ready")
        order = [c for c in micro.commands if c.split()[0] in ("cloud-init", "sudo", "rm")]
        self.assertTrue(order[0].startswith("cloud-init status --wait"))
        self.assertIn("deploy/install.sh", next(c for c in order if "install.sh" in c))
        # code on the Micro is exactly the approved code
        for name in deploy.INSTALL_FILES:
            self.assertEqual(hashlib.sha256(micro.src[name]).hexdigest(), requests["code"][name])
        target = json.loads(micro.files["/etc/oci-retry/target.json"])
        self.assertEqual(target, requests["micro_config"]["target"])
        env = micro.files["/etc/oci-retry/env"]
        self.assertEqual(env, f"OCI_STACK_ID={dry.STACK}\nTELEGRAM_BOT_TOKEN=\nTELEGRAM_CHAT_ID=\n")
        self.assertIn("sudo -n oci-retryctl approve 2026-11 0 0 --reviewed", micro.commands)
        # IAM after install, check retried until it passes, key revoked last
        d.oci.identity_domains.IdentityDomainsClient.return_value.create_dynamic_resource_group \
            .assert_called_once()
        d.identity.create_policy.assert_called_once()
        self.assertEqual(sum("oci-retryctl check" in c for c in micro.commands), 2)
        self.assertTrue(micro.commands[-1] == "true" and micro.revoked)
        self.assertIn("일회용 키 회수 · 완료", dry.text(d))
        self.assertNotRegex(dry.text(d), r"ocid1\.[a-z]+\.oc1\.[a-z0-9-]*\.[a-z0-9]{7,}")
        self.assertNotIn(IP, dry.text(d))
        d.compute.update_instance.assert_not_called()  # fresh path uses ssh_authorized_keys

    def test_resume_reuses_the_instance_and_delivers_the_key_by_metadata(self):
        d, requests, digest, instance = prepared(existing=True)
        micro = FakeMicro(check_failures=0)
        dep = self.deployment(d, requests, digest, micro)
        with patch.object(deploy.Deploy, "billing", lambda self: None):
            self.assertEqual(dep.run(NOW), 0, dry.text(d))
        d.compute.launch_instance.assert_not_called()
        sent = [c.args[1].metadata for c in d.compute.update_instance.call_args_list]
        self.assertEqual(sent[0][deploy.KEY_METADATA], dep.key.public)
        self.assertNotIn(deploy.KEY_METADATA, sent[1])  # cleared again at the end
        self.assertEqual(sent[0]["ssh_authorized_keys"], "x")  # unchanged, as OCI requires
        self.assertIn("sudo -n systemctl start oci-retry-keysync.service", micro.commands)
        self.assertIn("기존 인스턴스 재사용", dry.text(d))

    def test_interrupted_install_resumes_without_a_second_micro(self):
        d, requests, digest, _ = prepared()
        micro = FakeMicro(fail=["install.sh"])
        dep = self.deployment(d, requests, digest, micro)
        with self.assertRaises(remote.RemoteError):
            dep.run(NOW)
        self.assertTrue(micro.revoked)  # key still revoked on failure
        d.compute.launch_instance.assert_called_once()
        d.identity.create_policy.assert_not_called()  # IAM only after a good install
        # Second run: the instance now exists, so it is found and reused.
        d2, requests2, digest2, _ = prepared(existing=True)
        self.assertEqual(digest2, digest)
        dep2 = self.deployment(d2, requests2, digest2, FakeMicro(check_failures=0))
        with patch.object(deploy.Deploy, "billing", lambda self: None):
            self.assertEqual(dep2.run(NOW), 0, dry.text(d2))
        d2.compute.launch_instance.assert_not_called()

    def test_no_ssh_without_verified_host_keys(self):
        d, requests, digest, _ = prepared()
        d.compute.get_console_history_content.return_value = NS(data=b"no keys printed yet")
        micro = FakeMicro()
        dep = self.deployment(d, requests, digest, micro)
        dep.CONSOLE_ATTEMPTS = 2
        with self.assertRaisesRegex(deploy.Stop, "검증 없이 접속하지 않음"):
            dep.run(NOW)
        self.assertEqual(micro.commands, [])
        self.assertEqual(d.compute.capture_console_history.call_count, 2)

    def test_cloud_init_error_timer_enabled_and_failed_check_stop(self):
        for micro, message in ((FakeMicro(cloud_init=1), "exit 1"),
                               (FakeMicro(timer="enabled"), "재시도 타이머가 켜져"),
                               (FakeMicro(check_failures=99), "읽기 전용 점검")):
            with self.subTest(message=message):
                d, requests, digest, _ = prepared()
                dep = self.deployment(d, requests, digest, micro)
                dep.CHECK_LIMIT = 0
                with self.assertRaisesRegex(Exception, message):
                    dep.run(NOW)
                self.assertTrue(micro.revoked)

    def test_unblocked_metadata_is_reported_as_a_failure(self):
        d, requests, digest, _ = prepared()
        dep = self.deployment(d, requests, digest, FakeMicro(imds="가능 · 노출"))
        with patch.object(deploy.Deploy, "billing", lambda self: None):
            self.assertEqual(dep.run(NOW), 1)
        self.assertIn("메타데이터 접근이 차단되지 않았습니다", dry.text(d))

    def test_approval_is_only_recorded_for_the_approved_month(self):
        d, requests, digest, _ = prepared()
        micro = FakeMicro(check_failures=0)
        dep = self.deployment(d, requests, digest, micro)
        with patch.object(deploy.Deploy, "billing", lambda self: None):
            dep.run(datetime(2026, 12, 1, 1, tzinfo=timezone.utc))
        self.assertFalse(any("oci-retryctl approve" in c for c in micro.commands))
        self.assertIn("2026-12은 승인 대상이 아니어서", dry.text(d))

    def test_tampered_upload_is_refused(self):
        d, requests, digest, _ = prepared()
        micro = FakeMicro()
        original = micro.run

        def tamper(command, stdin=None, timeout=600):
            code, output = original(command, stdin, timeout)
            if "tar -xzf" in command:
                micro.src["deploy/install.sh"] += b"\n# changed in transit\n"
            return code, output

        micro.run = tamper
        dep = self.deployment(d, requests, digest, micro)
        with self.assertRaisesRegex(deploy.Stop, "해시"):
            dep.run(NOW)
        self.assertFalse(any("install.sh" in c and "sudo" in c for c in micro.commands))


class RunApplyTests(unittest.TestCase):
    """The hash gate in front of every write."""

    def run_apply(self, approved, d):
        import oci

        with patch.object(deploy, "Deploy", return_value=d), \
                patch.object(retry, "auth_config", return_value=({}, None)), \
                patch.object(deploy, "write_guard") as guard, \
                patch.object(deploy, "OneTimeKey", return_value=FakeKey()) as keys, \
                patch.object(deploy.Deployment, "run", return_value=0) as run:
            code, lines = deploy.run_apply(oci, {}, NOW, approved, "")
        return code, "\n".join(lines), guard, keys, run

    def test_hash_mismatch_creates_nothing(self):
        d = dry.fake()
        code, text, guard, keys, run = self.run_apply("0" * 64, d)
        self.assertEqual(code, 1)
        self.assertIn("승인 해시와 다릅니다", text)
        run.assert_not_called()
        keys.assert_not_called()
        self.assertEqual(guard.call_args_list[0].args[1], {})  # writes refused while checking

    def test_matching_hash_proceeds_with_the_plan_allowlist(self):
        d = dry.fake()
        code_dry, digest = dry.fake().dry_run()
        code, text, guard, keys, run = self.run_apply(digest, d)
        self.assertEqual(code, 0, text)
        run.assert_called_once()
        self.assertEqual(set(guard.call_args_list[1].args[1]),
                         {"launch_instance", "update_instance", "create_dynamic_resource_group",
                          "create_policy", "capture_console_history"})

    def test_failed_precheck_creates_nothing(self):
        d = dry.fake()
        d.env["OCI_RETRY_ENABLED"] = "true"
        code, text, guard, keys, run = self.run_apply("0" * 64, d)
        self.assertEqual(code, 1)
        self.assertIn("사전 검증 중단", text)
        run.assert_not_called()


class PlanHashCoverageTests(unittest.TestCase):
    def test_every_deployment_file_is_in_the_hash(self):
        installer = (ROOT / "deploy/install.sh").read_text()
        shipped = set(re.findall(r"(?:scripts|deploy)/[\w.-]+", installer.split("UNIT_FILES=", 1)[1]
                                 .split("log()", 1)[0]))
        units = set(re.findall(r"oci-retry[\w.-]*\.(?:service|timer)",
                               installer.split("UNIT_FILES=(", 1)[1].split(")", 1)[0]))
        covered = set(deploy.CODE_FILES)
        self.assertLessEqual(shipped, covered)
        self.assertLessEqual({f"deploy/{u}" for u in units}, covered)
        for name in ("deploy/install.sh", "deploy/cloud-init.yaml", "scripts/oci_deploy.py",
                     "scripts/deploy_remote.py", "scripts/oci_probe.py", "deploy/env.example",
                     ".github/workflows/oci-deploy.yml"):
            self.assertIn(name, covered)

    def test_changing_any_covered_file_changes_the_plan_hash(self):
        d = dry.fake()
        self.assertEqual(d.dry_run()[0], 0)
        base = deploy.plan_hash(d.requests())
        with tempfile.TemporaryDirectory() as tmp:
            for name in deploy.CODE_FILES:
                (Path(tmp) / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(ROOT / name, Path(tmp) / name)
            with patch.object(deploy, "ROOT", Path(tmp)):
                self.assertEqual(deploy.plan_hash(d.requests()), base)
                for name in ("deploy/install.sh", "deploy/oci-retry.service", "scripts/oci_deploy.py",
                             ".github/workflows/oci-deploy.yml", "deploy/cloud-init.yaml"):
                    with self.subTest(name=name):
                        path = Path(tmp) / name
                        original = path.read_bytes()
                        path.write_bytes(original + b"\n#\n")
                        self.assertNotEqual(deploy.plan_hash(d.requests()), base)
                        path.write_bytes(original)

    def test_policy_and_target_are_in_the_hash(self):
        d = dry.fake()
        d.dry_run()
        r = d.requests()
        base = deploy.plan_hash(r)
        r["policy"]["statements"].append("Allow dynamic-group x to manage all-resources in tenancy")
        self.assertNotEqual(deploy.plan_hash(r), base)


class RemoteTests(unittest.TestCase):
    def test_host_key_parsing(self):
        self.assertEqual(remote.parse_host_keys(CONSOLE),
                         [("ssh-ed25519", HOST_ED), ("ecdsa-sha2-nistp256", HOST_EC)])
        older = (remote.BEGIN + "\nssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI" + "O" * 43 + "\n" + remote.END)
        self.assertEqual(remote.parse_host_keys(older + "\n" + CONSOLE.decode())[0][1], HOST_ED)
        self.assertEqual(remote.parse_host_keys(b"nothing"), [])
        self.assertEqual(remote.parse_host_keys(remote.BEGIN + "\nssh-ed25519 " + HOST_ED), [])
        only_ecdsa = remote.BEGIN + f"\necdsa-sha2-nistp256 {HOST_EC}\n" + remote.END
        self.assertEqual(remote.parse_host_keys(only_ecdsa), [])  # ed25519 required

    def test_ssh_command_always_checks_host_keys(self):
        key = FakeKey()
        command = remote.Remote(IP, key).command("true")
        joined = " ".join(command)
        self.assertIn("StrictHostKeyChecking=yes", joined)
        self.assertIn(f"UserKnownHostsFile={key.known_hosts}", joined)
        self.assertIn("GlobalKnownHostsFile=/dev/null", joined)
        self.assertIn("BatchMode=yes", joined)
        self.assertNotRegex(joined, r"StrictHostKeyChecking=(no|accept-new|off)")
        self.assertEqual(command[-3:], [f"ubuntu@{IP}", "--", "true"])

    @unittest.skipUnless(shutil.which("ssh"), "ssh client not installed")
    def test_ssh_accepts_every_option(self):
        key = FakeKey()
        command = remote.Remote(IP, key).command("true")
        resolved = subprocess.run(["ssh", "-G", *command[1:-2]], capture_output=True, text=True,
                                  check=True).stdout.lower()
        for line in ("stricthostkeychecking true", "batchmode yes", "identitiesonly yes",
                     "passwordauthentication no", "globalknownhostsfile /dev/null"):
            self.assertIn(line, resolved)

    @unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen not installed")
    def test_one_time_key_lifecycle(self):
        key = remote.OneTimeKey("oci-retry-onetime-test")
        directory = Path(key.directory)
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        self.assertTrue(key.public.startswith("ssh-ed25519 ") and key.public.endswith(" oci-retry-onetime-test"))
        key.pin(IP, [("ssh-ed25519", HOST_ED)])
        self.assertEqual(key.known_hosts.read_text(), f"{IP} ssh-ed25519 {HOST_ED}\n")
        self.assertEqual(key.known_hosts.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(remote.RemoteError):
            key.pin(IP, [])
        key.close()
        self.assertFalse(directory.exists())

    def test_remote_maps_exit_codes_without_output_in_errors(self):
        def fake_run(command, input=None, capture_output=True, timeout=600):
            return NS(returncode=3, stdout=b"secret-marker", stderr=b"")

        r = remote.Remote(IP, FakeKey(), run=fake_run)
        self.assertEqual(r.run("x"), (3, b"secret-marker"))
        with self.assertRaises(remote.RemoteError) as caught:
            r.check("x")
        self.assertNotIn("secret-marker", str(caught.exception))

    def test_wait_ready_gives_up(self):
        calls = []
        r = remote.Remote(IP, FakeKey(), run=lambda *a, **k: calls.append(1) or NS(
            returncode=255, stdout=b"", stderr=b""), sleep=lambda s: None)
        with self.assertRaises(remote.RemoteError):
            r.wait_ready(limit=0)
        self.assertEqual(len(calls), 1)

    def test_bundle_roundtrip_matches_sha256sum(self):
        data, digests = remote.bundle(ROOT, deploy.INSTALL_FILES)
        with tempfile.TemporaryDirectory() as tmp:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
                archive.extractall(tmp, filter="data")
            out = subprocess.run(["sha256sum", *deploy.INSTALL_FILES], cwd=tmp, capture_output=True,
                                 check=True).stdout
            self.assertEqual(remote.parse_sha256sum(out), digests)
            self.assertTrue((Path(tmp) / "deploy/install.sh").stat().st_mode & 0o100)


class AllowlistTests(unittest.TestCase):
    def test_console_capture_only_for_our_instance(self):
        import oci

        d = dry.fake()
        d.dry_run()
        allowed = deploy.step_b_allowlist(oci, d.requests(), FakeKey().public, {MICRO})
        details = oci.core.models.CaptureConsoleHistoryDetails
        ok = allowed["capture_console_history"]
        self.assertTrue(ok({"body": details(instance_id=MICRO, display_name="oci-retry-hostkeys")}))
        self.assertFalse(ok({"body": details(instance_id="ocid1.instance.oc1..other")}))
        self.assertFalse(ok({"body": details(instance_id=MICRO, freeform_tags={"x": "y"})}))


class ExtraMicroTests(unittest.TestCase):
    def test_another_micro_stops_the_deployment(self):
        d = dry.fake()
        d.compute.list_instances.return_value = dry.page(NS(
            id="other", display_name="someone-else", shape=deploy.MICRO_SHAPE,
            lifecycle_state="RUNNING", freeform_tags={}))
        code, _ = d.dry_run()
        self.assertEqual(code, 1)
        self.assertTrue(any("최대 1대" in s for s in d.stops), d.stops)


if __name__ == "__main__":
    unittest.main()
