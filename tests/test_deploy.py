"""Deployment files: systemd syntax and limits, installer idempotency, cloud-init hygiene."""

import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
sys.path.insert(0, str(ROOT / "scripts"))
import micro_retry as micro  # noqa: E402

UNITS = ["oci-retry.service", "oci-retry.timer", "oci-retry-check.service",
         "oci-retry-heartbeat.service", "oci-retry-heartbeat.timer"]


def unit(name):
    sections, current = {}, None
    for line in (DEPLOY / name).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            current = sections.setdefault(line.strip("[]"), {})
            continue
        key, value = line.split("=", 1)
        assert key not in current, (name, key)
        current[key] = value
    return sections


def tool(name):
    found = shutil.which(name) or shutil.which(name, path=str(Path(sys.executable).parent))
    return found


class SystemdTests(unittest.TestCase):
    @unittest.skipUnless(tool("systemd-analyze"), "systemd-analyze not installed")
    def test_units_pass_systemd_analyze_verify_without_warnings(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name in UNITS:
                text = (DEPLOY / name).read_text().replace(
                    "/opt/oci-retry/venv/bin/python", sys.executable)
                (Path(tmp) / name).write_text(text)
            proc = subprocess.run([tool("systemd-analyze"), "verify",
                                   *[f"./{name}" for name in UNITS]],
                                  cwd=tmp, capture_output=True, text=True, timeout=60)
        self.assertEqual((proc.returncode, proc.stdout + proc.stderr), (0, ""))

    def test_retry_timer_every_20_minutes_and_not_catch_up(self):
        timer = unit("oci-retry.timer")["Timer"]
        self.assertEqual(timer["OnCalendar"], "*-*-* *:00/30:00")
        self.assertEqual(timer["Persistent"], "false")
        self.assertEqual(timer["Unit"], "oci-retry.service")

    def test_retry_service_limits_and_isolation(self):
        sections = unit("oci-retry.service")
        service = sections["Service"]
        self.assertEqual(service["Type"], "oneshot")
        self.assertEqual(service["TimeoutStartSec"], "15min")
        self.assertEqual((service["User"], service["Group"]), ("oci-retry", "oci-retry"))
        self.assertEqual(service["EnvironmentFile"], "/etc/oci-retry/env")
        self.assertTrue(service["ExecStart"].endswith("micro_retry.py run"))
        self.assertIn(" -I -B ", service["ExecStart"])
        self.assertEqual(sections["Unit"]["ConditionPathExists"], "/etc/oci-retry/activation.json")
        for key, value in {"NoNewPrivileges": "yes", "ProtectSystem": "strict",
                           "ProtectHome": "yes", "PrivateTmp": "yes", "CapabilityBoundingSet": "",
                           "LimitCORE": "0", "MemoryMax": "400M", "UMask": "0077",
                           "StateDirectory": "oci-retry", "StateDirectoryMode": "0700"}.items():
            self.assertEqual(service[key], value, key)
        self.assertIn("network-online.target", sections["Unit"]["After"])

    def test_script_deadlines_fit_inside_the_unit_timeout(self):
        self.assertLess(micro.WAIT_SECONDS, micro.WORK_SECONDS)
        self.assertLessEqual(micro.WORK_SECONDS + 90, 15 * 60)

    def test_check_and_heartbeat_cannot_write_state(self):
        for name in ("oci-retry-check.service", "oci-retry-heartbeat.service"):
            service = unit(name)["Service"]
            self.assertNotIn("StateDirectory", service, name)
            self.assertNotIn("ReadWritePaths", service, name)
            self.assertEqual(service["ProtectSystem"], "strict")
            self.assertNotIn("ConditionPathExists", unit(name).get("Unit", {}))

    def test_heartbeat_is_separate_daily_and_catches_up(self):
        timer = unit("oci-retry-heartbeat.timer")["Timer"]
        self.assertEqual(timer["Unit"], "oci-retry-heartbeat.service")
        self.assertEqual(timer["OnCalendar"], "*-*-* 00:05:00 UTC")
        self.assertEqual(timer["Persistent"], "true")
        self.assertIn("heartbeat", unit("oci-retry-heartbeat.service")["Service"]["ExecStart"])


class ShellTests(unittest.TestCase):
    SCRIPTS = [DEPLOY / "install.sh", DEPLOY / "oci-retryctl"]

    def test_bash_syntax(self):
        for script in self.SCRIPTS:
            subprocess.run(["bash", "-n", str(script)], check=True)
            self.assertTrue(os.access(script, os.X_OK), script)

    @unittest.skipUnless(tool("shellcheck"), "shellcheck not installed")
    def test_shellcheck_clean(self):
        proc = subprocess.run([tool("shellcheck"), *map(str, self.SCRIPTS)],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout)

    def test_installer_never_turns_the_retry_timer_on_or_off(self):
        for line in (DEPLOY / "install.sh").read_text().splitlines():
            code = line.split("#", 1)[0]
            if re.search(r"oci-retry\.timer", code):
                self.assertNotRegex(code, r"\b(enable|start|disable|stop|restart|mask)\b", line)

    def test_only_ctl_turns_the_retry_timer_on_and_only_in_two_steps(self):
        text = (DEPLOY / "oci-retryctl").read_text()
        # started for this boot by `enable` (pending), made persistent only by confirm-activation
        self.assertEqual(len(re.findall(r"systemctl start oci-retry\.timer", text)), 1)
        self.assertEqual(len(re.findall(r"systemctl enable oci-retry\.timer", text)), 1)
        self.assertNotIn("enable --now oci-retry.timer", text)
        enable = text.split("  enable)", 1)[1].split(";;", 1)[0]
        self.assertIn('"${1:-}" != "--github-disabled"', enable)
        self.assertLess(enable.index("validate-config"), enable.index("activation-pending"))
        self.assertLess(enable.index("activation-pending"), enable.index("systemctl start oci-retry.timer"))
        self.assertIn("systemd-run", enable)
        self.assertNotIn("systemctl enable", enable)
        confirm = text.split("  confirm-activation)", 1)[1].split(";;", 1)[0]
        self.assertLess(confirm.index("systemctl enable oci-retry.timer"),
                        confirm.index("activation-confirm"))


class HygieneTests(unittest.TestCase):
    def test_cloud_init_has_no_secrets_and_does_not_start_automation(self):
        import yaml

        text = (DEPLOY / "cloud-init.yaml").read_text()
        self.assertTrue(text.startswith("#cloud-config\n"))
        data = yaml.safe_load(text)
        self.assertNotRegex(text, r"ocid1\.|BEGIN [A-Z ]*PRIVATE KEY|\d{6,}:[A-Za-z0-9_-]{20,}")
        commands = " ".join(" ".join(cmd) if isinstance(cmd, list) else cmd
                            for cmd in data["runcmd"])
        # Only the recovery-key sync and the metadata guard start at boot, never the retry.
        self.assertNotRegex(commands, r"oci-retry\.(timer|service)\b|micro_retry|install\.sh")
        self.assertEqual(set(re.findall(r"oci-retry[\w.-]*", commands)),
                         {"oci-retry-imds-guard.service", "oci-retry-keysync.timer",
                          "oci-retry-keysync.service", "oci-retry-hostkeys.timer",
                          "oci-retry-hostkeys.service"})
        self.assertNotIn("git clone", commands)
        sshd = [f for f in data["write_files"] if f["path"].startswith("/etc/ssh/sshd_config.d/")]
        self.assertIn("PasswordAuthentication no", sshd[0]["content"])
        self.assertIn("PermitRootLogin no", sshd[0]["content"])
        self.assertEqual(data["swap"]["size"], 1024 ** 3)
        self.assertIn("python3-venv", data["packages"])

    def test_env_example_has_placeholders_only(self):
        text = (DEPLOY / "env.example").read_text()
        values = dict(line.split("=", 1) for line in text.splitlines()
                      if line and not line.startswith("#"))
        self.assertEqual(set(values), {"OCI_STACK_ID", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"})
        self.assertEqual((values["TELEGRAM_BOT_TOKEN"], values["TELEGRAM_CHAT_ID"]), ("", ""))
        self.assertIn("REPLACE_ME", values["OCI_STACK_ID"])
        self.assertNotIn("OCI_PRIVATE_KEY", text.replace("# ", ""))

    def test_install_ships_every_runtime_file(self):
        installer = (DEPLOY / "install.sh").read_text()
        for name in ("oci_retry.py", "cost_guard.py", "local_state.py", "micro_retry.py"):
            self.assertIn(f"scripts/{name}", installer)
        for name in UNITS:
            self.assertIn(name, installer)


FAKE_SYSTEMCTL = """#!/usr/bin/env bash
echo "$*" >> "$FAKE_SYSTEMCTL_LOG"
case "$1" in
  is-enabled) echo disabled; exit 1 ;;
  is-active) exit 3 ;;
esac
exit 0
"""


@unittest.skipUnless(os.geteuid() == 0, "installer tests need root (file ownership)")
class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.root, self.src, self.log = base / "root", base / "src", base / "systemctl.log"
        shutil.copytree(ROOT, self.src, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        fake = base / "systemctl"
        fake.write_text(FAKE_SYSTEMCTL)
        fake.chmod(0o755)
        self.env = dict(os.environ, OCI_RETRY_ROOT=str(self.root), OCI_RETRY_USER="root",
                        OCI_RETRY_SYSTEMCTL=str(fake), OCI_RETRY_SKIP_VENV="1",
                        FAKE_SYSTEMCTL_LOG=str(self.log))

    def install(self, check=True):
        proc = subprocess.run(["bash", str(self.src / "deploy/install.sh")], env=self.env,
                              capture_output=True, text=True, timeout=120)
        if check:
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc

    def snapshot(self):
        tree = {}
        for path in sorted(self.root.rglob("*")):
            info = path.lstat()
            entry = [stat.filemode(info.st_mode), info.st_uid, info.st_gid]
            if path.is_symlink():
                entry.append(os.readlink(path))
            elif path.is_file():
                entry.append(hashlib.sha256(path.read_bytes()).hexdigest())
            tree[str(path.relative_to(self.root))] = entry
        return tree

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_first_install_layout_and_permissions(self):
        self.install()
        r = self.root
        modes = {"etc/oci-retry": 0o750, "etc/oci-retry/env": 0o600,
                 "etc/oci-retry/target.json": 0o640, "etc/oci-retry/approval.json": 0o640,
                 "var/lib/oci-retry": 0o700, "var/lib/oci-retry/state.json": 0o600,
                 "var/lib/oci-retry/lock": 0o600, "usr/local/sbin/oci-retryctl": 0o755}
        for rel, mode in modes.items():
            self.assertEqual((r / rel).stat().st_mode & 0o777, mode, rel)
        self.assertEqual((r / "var/lib/oci-retry/state.json").read_text(), '{"version": 1}\n')
        self.assertEqual((r / "etc/oci-retry/env").read_text(),
                         (DEPLOY / "env.example").read_text())
        current = r / "opt/oci-retry/current"
        self.assertTrue(current.is_symlink())
        self.assertTrue((current / "scripts/micro_retry.py").is_file())
        self.assertTrue((current / ".complete").is_file())
        for name in UNITS:
            self.assertEqual((r / "etc/systemd/system" / name).read_bytes(),
                             (DEPLOY / name).read_bytes())
        self.assertFalse((r / "etc/oci-retry/activation.json").exists())
        calls = self.calls()
        self.assertIn("daemon-reload", calls)
        self.assertIn("enable --now oci-retry-heartbeat.timer", calls)
        self.assertFalse([c for c in calls if "oci-retry.timer" in c and not
                          c.startswith("is-enabled")], calls)

    def test_reinstall_is_a_no_op_and_preserves_operator_files(self):
        self.install()
        r = self.root
        (r / "etc/oci-retry/env").write_text("OCI_STACK_ID=ocid1.ormstack.oc1..mine\n")
        (r / "etc/oci-retry/target.json").write_text('{"name": "mine"}\n')
        (r / "var/lib/oci-retry/state.json").write_text('{"version": 1, "pending": {"x": 1}}')
        (r / "etc/oci-retry/env").chmod(0o644)  # loosened by hand; the installer restores it
        first = self.snapshot()
        self.log.unlink()
        proc = self.install()
        second = self.snapshot()
        first["etc/oci-retry/env"][0] = "-rw-------"
        self.assertEqual(first, second)
        self.assertIn("릴리스 유지", proc.stdout)
        self.assertNotIn("daemon-reload", self.calls())
        self.assertFalse([c for c in self.calls() if "oci-retry.timer" in c and not
                          c.startswith("is-enabled")])

    def test_corrupt_state_is_left_untouched(self):
        self.install()
        state = self.root / "var/lib/oci-retry/state.json"
        state.write_text("{broken")
        self.install()
        self.assertEqual(state.read_text(), "{broken")

    def test_changed_code_installs_a_new_release_and_keeps_the_old(self):
        self.install()
        old = os.readlink(self.root / "opt/oci-retry/current")
        script = self.src / "scripts/micro_retry.py"
        script.write_text(script.read_text() + "\n# changed\n")
        self.install()
        new = os.readlink(self.root / "opt/oci-retry/current")
        self.assertNotEqual(old, new)
        self.assertTrue((self.root / "opt/oci-retry" / old).is_dir())
        self.assertIn("# changed", (self.root / "opt/oci-retry" / new /
                                    "scripts/micro_retry.py").read_text())

    def test_installer_waits_for_a_running_retry(self):
        self.install()
        holder = subprocess.Popen([sys.executable, "-I", "-c", textwrap.dedent(f"""
            import sys, time
            sys.path.insert(0, {str(ROOT / 'scripts')!r})
            from local_state import Lock
            with Lock({str(self.root / 'var/lib/oci-retry')!r}):
                print("locked", flush=True)
                time.sleep(60)
        """)], stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "locked")
        before = self.snapshot()
        script = self.src / "scripts/micro_retry.py"
        script.write_text(script.read_text() + "\n# changed\n")
        proc = self.install(check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("실행 중", proc.stderr)
        self.assertEqual(self.snapshot(), before)

    @unittest.skipUnless(os.environ.get("OCI_RETRY_INSTALL_VENV_TEST") == "1",
                         "set OCI_RETRY_INSTALL_VENV_TEST=1 to build the real virtualenv")
    def test_real_virtualenv_build_is_reused(self):
        self.env.pop("OCI_RETRY_SKIP_VENV")
        self.install()
        venv = self.root / "opt/oci-retry/venv"
        subprocess.run([str(venv / "bin/python"), "-I", "-c", "import oci"], check=True)
        proc = self.install()
        self.assertIn("Python 가상환경 유지", proc.stdout)


if __name__ == "__main__":
    unittest.main()
