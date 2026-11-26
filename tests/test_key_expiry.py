"""Server-side expiry of the one-time SSH key.

The Micro's keysync gives every one-time key an absolute UTC expiry (sshd's expiry-time), drops
it from both key files once expired and never takes an expired key from the metadata again.
These tests run the real keysync script against real files; the runner-side cases (SIGKILL,
lost network) leave the cleanup undone on purpose and let the server expire the key.
"""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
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
from test_oci_deploy_step_b import (B2_STALE, CONSOLE, KEY_BLOB, KEY_DIR, MICRO, NOW,  # noqa: E402
                                    FakeKey, FakeMicro, oci_fakes)
from test_resume import resume_run  # noqa: E402

SCRIPT = (ROOT / deploy.KEYSYNC_FILE).read_text()
EXPIRY = deploy.key_expiry(NOW)
AFTER = EXPIRY + timedelta(seconds=1)
BLOB = "ssh-ed25519 " + "A" * 68


def keysync():
    namespace = {"__name__": "keysync"}
    exec(SCRIPT, namespace)
    return namespace


def sync(tmp, value, now, home_lines=None, fail=False):
    """One keysync run. Returns (stored key-file lines, home lines)."""
    dest, home = Path(tmp) / "keys" / "ubuntu", Path(tmp) / "authorized_keys"
    if home_lines is not None:
        home.write_text("".join(line + "\n" for line in home_lines))

    def opener(request, timeout):
        if fail:
            raise OSError("imds down")
        return contextlib.nullcontext(io.BytesIO(json.dumps({deploy.KEY_METADATA: value}).encode()))
    with contextlib.redirect_stdout(io.StringIO()):
        keysync()["main"](dest=str(dest), opener=opener, home=str(home), now=now)
    return (dest.read_text().splitlines() if dest.exists() else [],
            home.read_text().splitlines() if home.exists() else [])


def one_time(until, run="77"):
    return f"{BLOB} oci-retry-onetime-{run}-until-{until}"


class KeysyncExpiryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="oci-retry-keysync-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.key = one_time(EXPIRY.strftime("%Y%m%dT%H%M%SZ"))
        self.option = f'expiry-time="{EXPIRY.strftime("%Y%m%d%H%M%S")}Z" '

    def test_valid_key_gets_an_absolute_expiry(self):
        stored, _ = sync(self.tmp, self.key + f"\n{BLOB} phone", NOW)
        self.assertEqual(stored, [self.option + self.key, f"{BLOB} phone"])  # ordinary key untouched

    def test_expired_key_is_removed_and_never_registered_again(self):
        sync(self.tmp, self.key, NOW)
        for later in (AFTER, AFTER + timedelta(minutes=5), AFTER + timedelta(days=30)):
            stored, _ = sync(self.tmp, self.key, later)  # the metadata still holds the key
            self.assertEqual(stored, [])

    def test_expired_key_is_removed_while_the_metadata_is_unreachable(self):
        sync(self.tmp, self.key, NOW)
        stored, _ = sync(self.tmp, self.key, AFTER, fail=True)
        self.assertEqual(stored, [])
        stored, _ = sync(self.tmp, self.key, NOW, fail=True)  # outage alone keeps a valid key
        self.assertEqual(stored, [])
        sync(self.tmp, self.key, NOW)
        stored, _ = sync(self.tmp, self.key, NOW + timedelta(minutes=1), fail=True)
        self.assertEqual(stored, [self.option + self.key])

    def test_home_file_keys_expire_too_and_other_lines_are_untouched(self):
        other = ['command="x",no-pty ssh-ed25519 ' + "B" * 68 + " backup", f"{BLOB} phone", "# note"]
        _, home = sync(self.tmp, "", NOW, home_lines=[self.key, B2_STALE] + other)
        self.assertEqual(home, [self.option + self.key] + other)  # B-2 key had no expiry: dropped
        _, home = sync(self.tmp, "", AFTER)
        self.assertEqual(home, other)

    def test_abnormal_expiry_is_refused(self):
        far = (NOW + timedelta(hours=4, seconds=1)).strftime("%Y%m%dT%H%M%SZ")
        bad = ["20261399T000000Z", "20261126T250000Z", "2026-11-26T13:40:00Z", "20261126T134000",
               "1795700000", "never", "", far, NOW.strftime("%Y%m%dT%H%M%SZ"),
               (NOW - timedelta(days=1)).strftime("%Y%m%dT%H%M%SZ")]
        lines = [one_time(value) for value in bad]
        lines += [f"{BLOB} oci-retry-onetime-77", f"{BLOB} oci-retry-onetime-77-until-",
                  f'expiry-time="20991231000000Z" {BLOB} oci-retry-onetime-77',
                  f"{BLOB} oci-retry-onetime-{'x' * 40}-until-{EXPIRY.strftime('%Y%m%dT%H%M%SZ')}"]
        stored, home = sync(self.tmp, "\n".join(lines), NOW, home_lines=lines)
        self.assertEqual((stored, home), ([], []))
        edge = one_time((NOW + timedelta(hours=4)).strftime("%Y%m%dT%H%M%SZ"))
        self.assertEqual(len(sync(self.tmp, edge, NOW)[0]), 1)  # exactly MAX_TTL is the limit

    def test_policy_survives_a_reboot(self):
        """Nothing is kept in memory: the files and the script are the whole state."""
        sync(self.tmp, self.key, NOW)
        stored = (Path(self.tmp) / "keys" / "ubuntu").read_text()
        self.assertIn(self.option, stored)  # sshd itself refuses the key after this time
        # A fresh process, as after a reboot, with the metadata service not reachable yet.
        code = f"""
import datetime
ns = {{"__name__": "keysync"}}
exec(open({str(ROOT / deploy.KEYSYNC_FILE)!r}).read(), ns)
def down(request, timeout):
    raise OSError("no network yet")
ns["main"](dest={str(Path(self.tmp) / 'keys' / 'ubuntu')!r}, home={str(Path(self.tmp) / 'none')!r},
           opener=down, now=datetime.datetime.fromisoformat({AFTER.isoformat()!r}))
"""
        done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
        self.assertEqual((Path(self.tmp) / "keys" / "ubuntu").read_text(), "", done.stderr)

    def test_symlinked_key_file_is_not_followed(self):
        target = Path(self.tmp) / "target"
        target.write_text(B2_STALE + "\n")
        os.symlink(target, Path(self.tmp) / "authorized_keys")
        sync(self.tmp, "", NOW)
        self.assertEqual(target.read_text(), B2_STALE + "\n")

    def test_selftest_runs_with_the_system_interpreter(self):
        done = subprocess.run(["/usr/bin/python3", "-I", str(ROOT / deploy.KEYSYNC_FILE), "--selftest"],
                              capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "KEYSYNC_SELFTEST_OK"))


class ShippedEverywhereTests(unittest.TestCase):
    def test_cloud_init_carries_the_same_script_and_keeps_the_timer(self):
        import yaml

        data = yaml.safe_load((ROOT / "deploy/cloud-init.yaml").read_text())
        files = {f["path"]: f for f in data["write_files"]}
        self.assertEqual(files[deploy.KEYSYNC_PATH]["content"], SCRIPT)  # new instances: from boot
        timer = files["/etc/systemd/system/oci-retry-keysync.timer"]["content"]
        self.assertIn("OnBootSec=1min", timer)
        self.assertIn("WantedBy=timers.target", timer)
        self.assertIn(["systemctl", "enable", "--now", "oci-retry-keysync.timer"], data["runcmd"])

    def test_script_and_lifetime_are_in_the_plan_hash(self):
        self.assertIn(deploy.KEYSYNC_FILE, deploy.CODE_FILES)
        code, digest = dry.fake().dry_run()
        d = dry.fake()
        with patch.object(deploy, "KEY_TTL_S", deploy.KEY_TTL_S + 60):
            self.assertNotEqual(d.dry_run()[1], digest)

    def test_lifetime_outlasts_the_job_and_fits_the_server_limit(self):
        self.assertGreater(deploy.KEY_TTL_S, 90 * 60)  # workflow timeout-minutes: 90
        self.assertLess(timedelta(seconds=deploy.KEY_TTL_S), keysync()["MAX_TTL"])
        comment = deploy.key_comment("45804031040", NOW)
        self.assertEqual(comment, "oci-retry-onetime-45804031040-until-20261126T134000Z")
        self.assertIsNot(keysync()["expiry"](comment, NOW), False)
        self.assertRegex(deploy.key_comment("../x y", NOW), r"^oci-retry-onetime-xy-until-\d{8}T\d{6}Z$")


class RunnerLossTests(unittest.TestCase):
    """The runner disappears; nothing on its side cleans up. The server must do it."""

    def killed_after(self, stage):
        """Run a resume and kill the process (no cleanup at all) when `stage` starts."""
        d, requests, dep, micro, instance = resume_run()
        original = dep.stage

        def stage_or_die(name):
            if name.startswith(stage):
                raise KeyboardInterrupt("SIGKILL")
            original(name)
        dep.stage = stage_or_die
        dep.cleanup = lambda: None  # SIGKILL: no finally block does anything useful
        with self.assertRaises(KeyboardInterrupt):
            dep.run(NOW)
        return d, micro, instance

    def test_sigkill_after_the_first_connection_expires_on_the_server(self):
        d, micro, instance = self.killed_after("5 ")
        self.assertIn(deploy.KEY_METADATA, instance.metadata)  # nothing was cleaned up
        self.assertFalse(micro.revoked)
        micro.run_keysync(now=EXPIRY - timedelta(seconds=1))
        self.assertFalse(micro.revoked)  # still valid until the absolute expiry
        self.assertIn(f'expiry-time="{EXPIRY.strftime("%Y%m%d%H%M%S")}Z" ', micro.dest.read_text())
        for later in (AFTER, AFTER + timedelta(hours=1)):
            micro.run_keysync(now=later)
            self.assertTrue(micro.revoked)  # removed, and not registered again from metadata
        self.assertEqual(micro.stale, 0)

    def test_sigkill_before_the_first_connection_is_a_residual_risk_on_the_existing_micro(self):
        """NOT a pass for expiry: the Micro as Step B-2 left it runs the old keysync until the
        first connection replaces it, so a key sent before that never expires by itself."""
        d, micro, instance = self.killed_after("3 ")
        micro(IP := "203.0.113.50", FakeKey())  # what the old keysync timer then does
        micro.run_keysync(now=AFTER + timedelta(days=30))
        self.assertFalse(micro.revoked)  # residual risk: the public key stays registered
        self.assertIn(deploy.KEY_METADATA, instance.metadata)
        # Manual recovery (deploy/README.md): mode=revoke-key, then keysync drops it.
        import oci

        d.oci = oci
        with patch.object(deploy, "write_guard"):
            self.assertEqual(deploy.revoke_key(d, oci), 0, dry.text(d))
        self.assertNotIn(deploy.KEY_METADATA, instance.metadata)
        micro.run_keysync()
        self.assertTrue(micro.revoked)

    def test_lost_network_reports_the_failed_cleanup_and_the_server_expires_the_key(self):
        micro = FakeMicro(check_failures=0, resume=True)
        d, requests, dep, micro, instance = resume_run(micro=micro)
        update = d.compute.update_instance.side_effect
        original = micro.run

        def run(command, stdin=None, timeout=600):
            if "install.sh" in command:  # the network goes away in the middle of the install
                micro.online = False
                d.compute.update_instance.side_effect = ConnectionError("network unreachable")
                d.compute.get_instance.side_effect = ConnectionError("network unreachable")
            return original(command, stdin, timeout)
        micro.run = run
        with self.assertRaises(remote.RemoteError):
            dep.run(NOW)
        report = dry.text(d)
        self.assertIn("1 메타데이터 키 제거 · 미확인 · ConnectionError", report)
        self.assertIn("2 서버 키 파일의 일회용 키 · 미확인", report)
        self.assertIn("4 같은 키로 새 접속 · 미확인 · 접속 실패 원인을 판별하지 못함", report)
        self.assertNotIn("거부 확인", report)  # a dead network is not a refused key
        self.assertTrue(dep.failures)
        self.assertIn(deploy.KEY_METADATA, instance.metadata)
        d.compute.update_instance.side_effect = update
        micro.run_keysync(now=AFTER)
        self.assertTrue(micro.revoked)


class NewInstanceTests(unittest.TestCase):
    def test_launch_key_carries_the_expiry_and_cloud_init_keysync_enforces_it(self):
        key = FakeKey()
        micro = FakeMicro()
        micro.keysync = SCRIPT  # a new instance has the expiry-aware keysync from cloud-init
        micro("203.0.113.50", key)
        self.assertIn("-until-20261126T134000Z", micro.home.read_text())
        micro.run_keysync(now=NOW + timedelta(minutes=2))  # first timer run after boot
        self.assertTrue(micro.home.read_text().startswith('expiry-time="20261126134000Z" '))
        micro.run_keysync(now=AFTER)
        self.assertTrue(micro.revoked)


class RevokeKeyModeTests(unittest.TestCase):
    def setUp(self):
        import oci

        self.oci = oci
        self.d = dry.fake()
        self.instance = oci_fakes(self.d, existing=True)
        self.d.oci = oci

    def test_removes_only_the_recovery_key_and_confirms(self):
        self.instance.metadata[deploy.KEY_METADATA] = FakeKey().public
        with patch.object(deploy, "write_guard") as guard:
            self.assertEqual(deploy.revoke_key(self.d, self.oci), 0, dry.text(self.d))
        self.assertEqual(self.instance.metadata, {"ssh_authorized_keys": "x", "user_data": "u"})
        self.assertEqual(guard.call_args_list[-1].args[1], {})  # writes closed again
        allowed = guard.call_args_list[0].args[1]
        self.assertEqual(set(allowed), {"update_instance"})
        self.assertNotIn(KEY_BLOB, dry.text(self.d))

    def test_nothing_to_remove_changes_nothing(self):
        with patch.object(deploy, "write_guard") as guard:
            self.assertEqual(deploy.revoke_key(self.d, self.oci), 0)
        guard.assert_not_called()
        self.d.compute.update_instance.assert_not_called()

    def test_guard_admits_no_other_write(self):
        sent = Mock(return_value=NS(data=self.instance))
        patcher = patch.object(self.oci.base_client.BaseClient, "call_api",
                               lambda client, *a, **k: sent(*a, **k))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.instance.metadata[deploy.KEY_METADATA] = FakeKey().public
        signer = Mock(spec=self.oci.auth.signers.SecurityTokenSigner)
        compute = self.oci.core.ComputeClient({"region": retry.REGION}, signer=signer,
                                              retry_strategy=self.oci.retry.NoneRetryStrategy())
        captured = {}
        real_guard = deploy.write_guard

        def guard(oci, allowed):
            captured.setdefault("allowed", allowed)
            real_guard(oci, allowed)
        with patch.object(deploy, "write_guard", guard):
            deploy.revoke_key(self.d, self.oci)
        real_guard(self.oci, captured["allowed"])
        models = self.oci.core.models
        keep = {"ssh_authorized_keys": "x", "user_data": "u"}
        compute.update_instance(MICRO, models.UpdateInstanceDetails(metadata=keep))
        for write in (
                lambda: compute.update_instance(MICRO, models.UpdateInstanceDetails(
                    metadata={**keep, deploy.KEY_METADATA: "ssh-ed25519 " + "Z" * 68})),
                lambda: compute.update_instance("ocid1.instance.oc1..other",
                                                models.UpdateInstanceDetails(metadata=keep)),
                lambda: compute.update_instance(MICRO, models.UpdateInstanceDetails(
                    display_name="x")),
                lambda: compute.instance_action(MICRO, "SOFTRESET"),
                lambda: compute.terminate_instance(MICRO),
                lambda: compute.launch_instance(models.LaunchInstanceDetails(shape="x"))):
            with self.assertRaises(probe.ReadOnlyViolation):
                write()
        self.assertEqual(sent.call_count, 1)


SSHD = shutil.which("sshd") or ("/usr/sbin/sshd" if os.path.exists("/usr/sbin/sshd") else None)


@unittest.skipUnless(SSHD and os.geteuid() == 0, "needs a local sshd and root")
class RealSshdTests(unittest.TestCase):
    """OpenSSH itself (same 9.6p1 as Ubuntu 24.04 on the Micro) refuses the key after the
    expiry that keysync wrote, with no keysync run in between."""

    def test_login_works_before_and_is_refused_after_the_expiry(self):
        tmp = tempfile.mkdtemp(prefix="oci-retry-sshd-")
        self.addCleanup(shutil.rmtree, tmp, True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", f"{tmp}/host"], check=True)
        until = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=4)
        line = f"ssh-ed25519 {KEY_BLOB} oci-retry-onetime-9-until-{until.strftime('%Y%m%dT%H%M%SZ')}"
        stored, _ = sync(tmp, line, datetime.now(timezone.utc))
        self.assertTrue(stored[0].startswith('expiry-time="'))
        port = 20000 + os.getpid() % 20000
        Path(f"{tmp}/cfg").write_text(
            f"Port {port}\nListenAddress 127.0.0.1\nHostKey {tmp}/host\nPidFile {tmp}/pid\n"
            f"AuthorizedKeysFile {tmp}/keys/ubuntu\nStrictModes no\nPasswordAuthentication no\n"
            "UsePAM no\n")
        os.makedirs("/run/sshd", exist_ok=True)
        subprocess.run([SSHD, "-f", f"{tmp}/cfg", "-E", f"{tmp}/log"], check=True)
        self.addCleanup(lambda: subprocess.run(["kill", Path(f"{tmp}/pid").read_text().strip()]))
        time.sleep(0.5)
        Path(f"{tmp}/known").write_text(
            f"[127.0.0.1]:{port} " + " ".join(Path(f"{tmp}/host.pub").read_text().split()[:2]) + "\n")
        command = ["ssh", "-p", str(port), "-i", f"{KEY_DIR}/id", "-o", "IdentitiesOnly=yes",
                   "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={tmp}/known",
                   "-o", "GlobalKnownHostsFile=/dev/null", "-o", "BatchMode=yes",
                   "-o", "LogLevel=ERROR", "root@127.0.0.1", "echo", "LOGIN_OK"]
        before = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(before.stdout.strip(), "LOGIN_OK", before.stderr)
        time.sleep(max(0, (until - datetime.now(timezone.utc)).total_seconds()) + 1.5)
        after = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(after.returncode, 255)
        self.assertIn("Permission denied", after.stderr)


if __name__ == "__main__":
    unittest.main()
