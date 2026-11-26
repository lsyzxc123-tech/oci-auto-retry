"""oci-retryctl enable / confirm-activation / guard / disable, run for real under bash.

The shipped script is executed with a fake systemctl, systemd-run and runuser in PATH and the
real runner program against a temporary /etc/oci-retry. Only the fixed paths at the top of the
script are redirected.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
import test_oci_retry as base  # noqa: E402

FAKE_SYSTEMCTL = r'''#!/bin/bash
echo "systemctl $*" >> "$FAKE/calls"
case "$1 $2 $3" in
  "start oci-retry.timer "*) touch "$FAKE/timer_active" ;;
  "enable oci-retry.timer "*) touch "$FAKE/timer_enabled" ;;
  "disable --now oci-retry.timer") rm -f "$FAKE/timer_active" "$FAKE/timer_enabled" ;;
  "stop oci-retry.timer "*) rm -f "$FAKE/timer_active" ;;
  "is-active --quiet oci-retry.timer") [ -e "$FAKE/timer_active" ] ;;
  "is-active --quiet oci-retry.service") exit 3 ;;
esac
'''
FAKE_SYSTEMD_RUN = r'''#!/bin/bash
echo "systemd-run $*" >> "$FAKE/calls"
[ ! -e "$FAKE/systemd_run_fails" ]
'''
FAKE_RUNUSER = r'''#!/bin/bash
# runuser -u <user> -- <command...>
shift 3
exec "$@"
'''


@unittest.skipUnless(os.geteuid() == 0, "oci-retryctl only runs as root")
class CtlActivationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="oci-retry-ctl-act-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.tmp)]))
        self.etc, self.state, self.bin = self.tmp / "etc", self.tmp / "state", self.tmp / "bin"
        for directory in (self.etc, self.state, self.bin):
            directory.mkdir()
        now = datetime.now(timezone.utc)
        (self.etc / "env").write_text("OCI_STACK_ID=ocid1.ormstack.oc1.ap-osaka-1.fixture\n")
        (self.etc / "target.json").write_text(json.dumps(base.TARGET))
        (self.etc / "approval.json").write_text(json.dumps([
            {"month": now.strftime("%Y-%m"), "oci_free_reviewed": True, "oci_ocpu_hours": 0,
             "oci_gb_hours": 0}]))
        (self.state / "state.json").write_text('{"version": 1}\n')
        for name, text in (("systemctl", FAKE_SYSTEMCTL), ("systemd-run", FAKE_SYSTEMD_RUN),
                           ("runuser", FAKE_RUNUSER)):
            (self.bin / name).write_text(text)
            os.chmod(self.bin / name, 0o755)
        # The interpreter the script calls: the real one, pointed at the temporary directories.
        wrapper = self.tmp / "py"
        wrapper.write_text(f"#!/bin/bash\nexport OCI_RETRY_CONFIG_DIR={self.etc} "
                           f"OCI_RETRY_STATE_DIR={self.state} OCI_RETRY_RUNTIME_DIR={self.tmp}\n"
                           f'exec {sys.executable} "$@"\n')
        os.chmod(wrapper, 0o755)
        text = (ROOT / "deploy/oci-retryctl").read_text()
        for old, new in (("PY=/opt/oci-retry/venv/bin/python", f"PY={wrapper}"),
                         ("APP=/opt/oci-retry/current/scripts/micro_retry.py",
                          f"APP={ROOT / 'scripts/micro_retry.py'}"),
                         ("ETC=/etc/oci-retry", f"ETC={self.etc}"),
                         ("SAFE_PATH=/usr/local/sbin:", f"SAFE_PATH={self.bin}:/usr/local/sbin:")):
            self.assertIn(old, text)
            text = text.replace(old, new)
        self.ctl = self.tmp / "oci-retryctl"
        self.ctl.write_text(text)
        os.chmod(self.ctl, 0o755)

    def ctl_run(self, *arguments):
        done = subprocess.run(["bash", str(self.ctl), *arguments], capture_output=True, text=True,
                              env={"PATH": f"{self.bin}:/usr/bin:/bin", "FAKE": str(self.tmp)})
        return done.returncode, done.stdout + done.stderr

    def calls(self):
        path = self.tmp / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def record(self):
        path = self.etc / "activation.json"
        return json.loads(path.read_text()) if path.exists() else None

    def state_word(self):
        return self.ctl_run("activation-state")[1].split(" · ")[1].strip()

    def timer(self):
        return ((self.tmp / "timer_active").exists(), (self.tmp / "timer_enabled").exists())

    def test_enable_is_pending_and_starts_the_timer_for_this_boot_only(self):
        code, output = self.ctl_run("enable", "--github-disabled")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.record()["state"], "PENDING")
        self.assertEqual(self.timer(), (True, False))        # running, not persistent
        self.assertEqual(self.state_word(), "PENDING_ACTIVATION")
        calls = self.calls()
        self.assertIn("systemctl start oci-retry.timer", calls)
        self.assertFalse(any(c.startswith("systemctl enable") for c in calls))
        guard = next(c for c in calls if c.startswith("systemd-run"))
        self.assertIn("--on-active=11min", guard)
        self.assertIn("--unit=oci-retry-pending-guard", guard)
        self.assertTrue(guard.endswith(f"{self.ctl} guard"))  # absolute path of the script itself
        self.assertIn("PENDING_ACTIVATION", output)

    def test_confirm_makes_it_active_and_persistent(self):
        self.ctl_run("enable", "--github-disabled")
        code, output = self.ctl_run("confirm-activation")
        self.assertEqual(code, 0, output)
        self.assertEqual(self.record()["state"], "ACTIVE")
        self.assertEqual(self.timer(), (True, True))
        self.assertEqual(self.state_word(), "ACTIVE")
        self.assertIn("systemctl stop oci-retry-pending-guard.timer", self.calls())
        code, output = self.ctl_run("confirm-activation")     # confirming again changes nothing
        self.assertEqual(code, 0)
        self.assertIn("ACTIVATION_ALREADY_ACTIVE", output)

    def test_enable_without_the_flag_or_twice_changes_nothing(self):
        self.assertEqual(self.ctl_run("enable")[0], 2)
        self.assertIsNone(self.record())
        self.ctl_run("enable", "--github-disabled")
        before = self.record()
        code, output = self.ctl_run("enable", "--github-disabled")
        self.assertEqual(code, 3)
        self.assertIn("ACTIVATION_REFUSED", output)
        self.assertEqual(self.record(), before)
        self.assertEqual(sum(c.startswith("systemd-run") for c in self.calls()), 1)

    def test_guard_turns_an_expired_pending_activation_off(self):
        self.ctl_run("enable", "--github-disabled")
        self.assertIn("GUARD_OK · PENDING_ACTIVATION", self.ctl_run("guard")[1])
        self.assertEqual(self.timer(), (True, False))
        record = self.record()
        past = datetime.now(timezone.utc) - timedelta(minutes=20)
        record.update(requested_at=past.isoformat(),
                      expires_at=(past + timedelta(minutes=10)).isoformat())
        (self.etc / "activation.json").write_text(json.dumps(record))
        code, output = self.ctl_run("guard")
        self.assertEqual(code, 0)
        self.assertIn("GUARD_DISABLE · PENDING_EXPIRED", output)
        self.assertEqual(self.timer(), (False, False))
        self.assertEqual(self.state_word(), "DISABLED")
        self.assertIn("systemctl disable --now oci-retry.timer", self.calls())

    def test_confirm_after_expiry_fails_and_turns_the_timer_off(self):
        self.ctl_run("enable", "--github-disabled")
        record = self.record()
        past = datetime.now(timezone.utc) - timedelta(minutes=20)
        record.update(requested_at=past.isoformat(),
                      expires_at=(past + timedelta(minutes=10)).isoformat())
        (self.etc / "activation.json").write_text(json.dumps(record))
        code, output = self.ctl_run("confirm-activation")
        self.assertEqual(code, 1, output)
        self.assertEqual(self.timer(), (False, False))
        self.assertEqual(self.state_word(), "DISABLED")

    def test_confirm_needs_a_running_timer(self):
        self.ctl_run("enable", "--github-disabled")
        (self.tmp / "timer_active").unlink()                  # as after a reboot while pending
        code, output = self.ctl_run("confirm-activation")
        self.assertEqual(code, 1)
        self.assertEqual(self.record()["state"], "PENDING")
        self.assertEqual(self.timer(), (False, False))

    def test_enable_is_undone_when_the_expiry_guard_cannot_be_scheduled(self):
        (self.tmp / "systemd_run_fails").touch()
        code, output = self.ctl_run("enable", "--github-disabled")
        self.assertEqual(code, 1)
        self.assertIsNone(self.record())
        self.assertEqual(self.timer(), (False, False))
        self.assertEqual(self.state_word(), "DISABLED")

    def test_damaged_record_is_disabled_by_the_guard(self):
        (self.etc / "activation.json").write_text("{broken")
        (self.tmp / "timer_active").touch()
        self.assertEqual(self.state_word(), "ACTIVATION_INVALID")
        self.assertIn("GUARD_DISABLE · ACTIVATION_INVALID", self.ctl_run("guard")[1])
        self.assertEqual(self.timer(), (False, False))

    def test_disable_from_every_state_and_repeated(self):
        self.ctl_run("enable", "--github-disabled")
        self.ctl_run("confirm-activation")
        for _ in range(3):
            code, output = self.ctl_run("disable")
            self.assertEqual(code, 0, output)
            self.assertIsNone(self.record())
            self.assertEqual(self.timer(), (False, False))
            self.assertEqual(self.state_word(), "DISABLED")
        self.assertIn("disabled_at", json.loads((self.etc / "disabled.json").read_text()))
        self.assertEqual(self.ctl_run("enable", "--github-disabled")[0], 0)  # can start again
        self.assertEqual(self.ctl_run("disable")[0], 0)                      # from pending too
        self.assertEqual(self.state_word(), "DISABLED")


if __name__ == "__main__":
    unittest.main()
