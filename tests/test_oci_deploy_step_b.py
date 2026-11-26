"""Step B end to end against fakes: launch, verified SSH, install, IAM, checks, key revocation,
interruption and resume. No OCI request and no SSH connection leaves this process.
"""

import contextlib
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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import console_history as ch  # noqa: E402
import deploy_diagnose as dx  # noqa: E402
import deploy_remote as remote  # noqa: E402
import micro_retry  # noqa: E402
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


KEY_DIR = tempfile.mkdtemp(prefix="oci-retry-test-key-")
subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "x", "-f", f"{KEY_DIR}/id"],
               check=True, capture_output=True)
KEY_BLOB = Path(f"{KEY_DIR}/id.pub").read_text().split()[1]
B2_STALE = "ssh-ed25519 " + "S" * 68 + " oci-retry-onetime-45804031040"


class FakeKey:
    """A real ed25519 public key with the comment a run at NOW would give it."""

    def __init__(self, now=None):
        self.comment = deploy.key_comment("1", now or NOW)
        self.public = f"ssh-ed25519 {KEY_BLOB} {self.comment}"
        self.pinned = None
        self.known_hosts = Path("/nonexistent/known_hosts")
        self.path = Path("/nonexistent/id")
        self.directory = "/nonexistent/oci-retry-ssh-test"

    def pin(self, host, keys):
        if not keys:
            raise remote.RemoteError("no keys")
        self.pinned = (host, keys)

    def close(self):
        self.closed = True


OLD_KEYSYNC = "old"  # the Micro as Step B-2 left it: keysync without any expiry rule


JOB_FAILED = ("Job for oci-retry-check.service failed because the control process exited with "
              "error code.\nSee \"systemctl status oci-retry-check.service\" for details.\n")
# check_mode -> (exit code, output, unit state afterwards)
FAILED_CHECKS = {
    "iam": (1, "- 실패 · Stack·홈 리전·AD·구획·인스턴스 조회 · PERMISSION_ERROR · "
               "PERMISSION(HTTP 404 NotAuthorizedOrNotFound)\nCHECK_FAILED\n" + JOB_FAILED,
            {"Result": "exit-code", "ExecMainStatus": "1", "ActiveState": "failed"}),
    "network": (1, "- 실패 · DNS · auth.ap-osaka-1.oraclecloud.com · NETWORK_TIMEOUT(TimeoutError)\n"
                   "CHECK_FAILED\n" + JOB_FAILED,
                {"Result": "exit-code", "ExecMainStatus": "1", "ActiveState": "failed"}),
    "config": (1, "- 실패 · 설정 · target.json·OCI_STACK_ID · CONFIG_INVALID\nCHECK_FAILED\n" + JOB_FAILED,
               {"Result": "exit-code", "ExecMainStatus": "1", "ActiveState": "failed"}),
    "mode": (1, "- 실패 · 활성화 이후 GitHub Job · MODE_CONFLICT\nCHECK_FAILED\n" + JOB_FAILED,
             {"Result": "exit-code", "ExecMainStatus": "1", "ActiveState": "failed"}),
    "silent": (1, "", {"Result": "success", "ExecMainStatus": "0", "ActiveState": "inactive"}),
    "exec": (1, JOB_FAILED, {"Result": "exit-code", "ExecMainStatus": "203", "ActiveState": "failed"}),
    "namespace": (1, JOB_FAILED, {"Result": "exit-code", "ExecMainStatus": "226", "ActiveState": "failed"}),
    "python": (1, "Traceback (most recent call last):\n  File \"/opt/oci-retry/current/scripts/"
                  "micro_retry.py\", line 25, in <module>\nModuleNotFoundError: No module named 'oci'\n"
                  + JOB_FAILED,
               {"Result": "exit-code", "ExecMainStatus": "1", "ActiveState": "failed"}),
    "files": (1, "UNKNOWN_ERROR · PermissionError\n" + JOB_FAILED,
              {"Result": "exit-code", "ExecMainStatus": "1", "ActiveState": "failed"}),
    "oom": (1, JOB_FAILED, {"Result": "oom-kill", "ExecMainStatus": "9", "ActiveState": "failed"}),
    "timeout": (1, JOB_FAILED, {"Result": "timeout", "ExecMainStatus": "15", "ActiveState": "failed"}),
}
DIAGNOSTIC_COMMANDS = {command for _, command, _ in dx.DIAGNOSTICS}
# Everything a careless diagnostic could leak, to prove the log never shows it.
DIAGNOSTIC_TEXT = (
    "Active: inactive (dead)\nResult=success\nExecMainStatus=0\nInvocationID=\n"
    f"instance {MICRO} at 10.0.0.25 and 161.33.44.55\n"
    "TELEGRAM_BOT_TOKEN=123456789:AAHsecretsecretsecretsecretsecret12\n"
    "Environment=OCI_API_KEY=supersecretvalue TELEGRAM_CHAT_ID=987654321\n"
    "Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789\n"
    "token eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJvY2lkMSJ9.c2lnbmF0dXJlc2lnbmF0dXJl\n"
    "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----\n"
    "-----BEGIN CERTIFICATE-----\nMIIDcertificatebody\n-----END CERTIFICATE-----\n"
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl host\n"
    "session c2Vzc2lvbi10b2tlbi1zZXNzaW9uLXRva2VuLXNlc3Npb24tdG9rZW4tc2Vzc2lvbi10b2tlbi1zZXNz\n"
    "release 01ff9a37258c sha256 e9b29aed383c3ace0d5c04cbe9cab6ebfaf0a8ff6470ca4fd69bf075c49c7645\n"
    "path /opt/oci-retry/venv/lib/python3.12/site-packages/oci/auth/signers/instance_principals.py\n")


PASSING_CHECK_LINES = (
    "- 정보 · 승인 · 2026-11 · 등록", "- 정보 · 활성화 기록 · 없음", "- 정보 · 상태 · HALT · 없음",
    "- 정보 · 상태 · 대기 요청 · 없음", "- 정보 · 같은 이름 인스턴스 · 0개",
    "- 정보 · A1 인스턴스 존재 · 아니오", "- 통과 · 이번 달 승인 기준 OCI 무료 한도",
    "- 정보 · 진행 중 Stack Job · 0건", "- 정보 · GitHub Actions Job · 0건")


class FakeMicro:
    """Answers remote commands like the Micro would. The two authorized-key files are real
    files, the uploaded keysync is the real script, and key commands run in a real shell."""

    def __init__(self, fail=None, check_failures=1, timer="disabled", imds="차단됨 또는 응답 없음",
                 cloud_init=0, resume=False, key_lines=1, key_mode="root:root 755\nroot:root 644\n",
                 keysync_timer="enabled", check_mode="iam"):
        self.commands, self.files, self.fail = [], {}, set(fail or ())
        self.check_failures, self.timer, self.imds, self.cloud_init = check_failures, timer, imds, cloud_init
        self.resume, self.key_lines, self.key_mode = resume, key_lines, key_mode
        self.keysync_timer = keysync_timer
        # What a failing check looks like: "iam" (permission not propagated yet), "network",
        # "silent" (exit 1, nothing printed), "exec", "namespace", "python", "oom", "config".
        self.check_mode = check_mode
        self.unit_state = {"Result": "success", "ExecMainCode": "0", "ExecMainStatus": "0",
                           "ActiveState": "inactive", "InvocationID": ""}
        self.diagnostic_text = DIAGNOSTIC_TEXT
        self.check_lines = list(PASSING_CHECK_LINES)
        self.service_state = "inactive"
        self.enable_works = True
        self.telegram_messages, self.telegram_ok = [], True
        self.src = {}
        self.root = Path(tempfile.mkdtemp(prefix="oci-retry-fake-micro-"))
        self.home, self.dest = self.root / "authorized_keys", self.root / "keys" / "ubuntu"
        self.config, self.state_dir = self.root / "etc", self.root / "state"
        self.config.mkdir()
        self.state_dir.mkdir()
        (self.config / "env").write_text("# comment\nOCI_STACK_ID=stack\nTELEGRAM_BOT_TOKEN=\n"
                                         "TELEGRAM_CHAT_ID=\n")
        (self.config / "approval.json").write_text(json.dumps([
            {"month": "2026-11", "oci_free_reviewed": True, "oci_ocpu_hours": 0, "oci_gb_hours": 0}]))
        (self.state_dir / "state.json").write_text('{"version": 1}\n')
        self.timer_running = False
        self.confirm = "ok"   # "fail", "lost" (applied, answer lost), "lost-unapplied"
        self.state_query_fails = self.confirm_sent = False
        self.nfs_mounts, self.rpcbind, self.rpcbind_stops = 0, True, True
        self.env_mode, self.env_readable = "600 root:root", False
        if self.timer == "enabled":  # a Micro that is already ACTIVE
            (self.config / "activation.json").write_text(json.dumps({
                "state": "ACTIVE", "requested_at": (NOW - timedelta(hours=1)).isoformat(),
                "activated_at": (NOW - timedelta(hours=1)).isoformat(),
                "confirmed_at": (NOW - timedelta(hours=1)).isoformat(),
                "github_disabled_confirmed": True}))
        self.keysync = OLD_KEYSYNC
        self.source = None  # the instance whose metadata the Micro reads
        self.now = NOW
        self.online = True
        self.keysync_broken = False

    def __call__(self, host, key, sleep=None):
        self.host, self.key = host, key
        self.dest.parent.mkdir(exist_ok=True)
        if self.resume:
            self.home.write_text(B2_STALE + "\n")
            self.run_keysync()  # the 5 minute timer has already picked up the metadata key
            if self.key_lines > 1:
                with self.dest.open("a") as handle:
                    handle.write("ssh-ed25519 " + "O" * 68 + " someone-else\n")
        else:
            self.home.write_text(key.public + "\n")  # ssh_authorized_keys at launch
            self.dest.write_text("")
        return self

    # ---------------------------------------------------------------- state

    def metadata(self):
        return dict(getattr(self.source, "metadata", None) or {})

    def key_text(self):
        return "".join(p.read_text() for p in (self.home, self.dest) if p.exists())

    @property
    def revoked(self):
        return KEY_BLOB not in self.key_text()

    @property
    def stale(self):
        return self.home.read_text().count("oci-retry-onetime-45804031040")

    def run_keysync(self, now=None):
        """What the keysync timer does on the Micro, with whichever script is installed."""
        value = self.metadata().get(deploy.KEY_METADATA, "")
        if self.keysync == OLD_KEYSYNC:
            self.dest.write_text("".join(line + "\n" for line in value.splitlines() if line))
            return
        namespace = {"__name__": "keysync"}
        exec(self.keysync, namespace)
        opener = lambda request, timeout: contextlib.nullcontext(  # noqa: E731
            io.BytesIO(json.dumps(self.metadata()).encode()))
        with contextlib.redirect_stdout(io.StringIO()):
            namespace["main"](dest=str(self.dest), opener=opener, home=str(self.home),
                              now=now or self.now)

    def shell(self, command):
        local = command.replace("~/.ssh/authorized_keys", str(self.home)).replace(
            "/etc/ssh/oci-retry-keys/ubuntu", str(self.dest)).replace("sudo -n ", "")
        done = subprocess.run(["bash", "-c", local], capture_output=True)
        return done.returncode, done.stdout + done.stderr

    def wait_ready(self, limit=900, interval=15):
        self.commands.append("wait_ready")

    def run(self, command, stdin=None, timeout=600):
        self.commands.append(command)
        if not self.online:
            return 255, b""
        if command == "true":
            return (255, b"ubuntu@host: Permission denied (publickey).\n") if self.revoked else (0, b"")
        if "ONE_TIME_KEYS=" in command:
            # One session: remove, sync, count. The open session survives the key's removal.
            parts = command.split("; ")
            self.shell(parts[0])
            self.run_keysync()
            if self.keysync_broken:
                return 0, b""
            return self.shell(parts[2])
        for word in self.fail:
            if word in command:
                return 1, b"failed"
        if command.startswith("cloud-init status"):
            return self.cloud_init, b"status: done\n"
        if command.startswith("stat -c"):
            return 0, self.key_mode.encode()
        if deploy.KEYSYNC_PATH in command:
            if "install -m" in command:
                self.keysync = stdin.decode()
                return 0, b""
            if command.startswith("sha256sum"):
                digest = hashlib.sha256(self.keysync.encode()).hexdigest()
                return 0, f"{digest}  {deploy.KEYSYNC_PATH}\n".encode()
            script = self.root / "keysync"
            script.write_text(self.keysync)
            done = subprocess.run([sys.executable, "-I", str(script), "--selftest"],
                                  capture_output=True)
            return done.returncode, done.stdout + done.stderr
        if "is-enabled oci-retry-keysync.timer" in command:
            return 0, f"{self.keysync_timer}\n".encode()
        if command == "sudo -n systemctl start oci-retry-keysync.service":
            self.run_keysync()
            return 0, b""
        if command.split()[0] in ("cat", "grep", "sed", "ssh-keygen"):
            return self.shell(command)
        if command.startswith("dpkg --audit"):
            return 0, b""
        if command.startswith("apt-get -s"):
            return 0, b"3\n"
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
        if command == "test -e /etc/oci-retry/activation.json":
            return (0 if (self.config / "activation.json").exists() else 1), b""
        if command in DIAGNOSTIC_COMMANDS:
            return 0, self.diagnostic_text.encode()
        if command == dx.RESULT_COMMAND:
            return 0, "".join(f"{k}={v}\n" for k, v in self.unit_state.items()).encode()
        if "oci-retryctl check" in command:
            if self.check_failures:
                self.check_failures -= 1
                code, text, state = FAILED_CHECKS[self.check_mode]
                self.unit_state = dict(self.unit_state, **state)
                return code, text.encode()
            self.unit_state = dict(self.unit_state, Result="success", ExecMainStatus="0",
                                   ActiveState="inactive", InvocationID="")
            return 0, (f"- 정보 · 자동화 서버 OCID · {MICRO}\n" + "\n".join(self.check_lines)
                       + "\nCHECK_PASSED\nUNIT_RESULT · oci-retry-check.service · exit 0\n").encode()
        if "oci-retryctl telegram-" in command:
            return self.program(command.rsplit("oci-retryctl ", 1)[1], stdin)
        if "oci-retryctl enable --github-disabled" in command:
            if not self.enable_works:
                return 0, b""
            code, out = self.program("activation-pending")
            if code == 0:
                self.timer_running = True  # started for this boot, not yet persistent
            return code, out
        if "oci-retryctl confirm-activation" in command:
            self.confirm_sent = True
            if self.confirm == "fail":
                return 1, "ACTIVATION_NOT_CONFIRMED\n".encode()
            if self.confirm == "lost-unapplied":
                return 255, b""
            code, out = self.program("activation-confirm")
            if code == 0:
                self.timer = "enabled"
            return (255, b"") if self.confirm == "lost" else (code, out)
        if "oci-retryctl activation-state" in command:
            if self.state_query_fails and self.confirm_sent:  # unreachable after the confirm
                return 255, b""
            return self.program("activation-state")
        if "oci-retryctl guard" in command:
            code, out = self.program("activation-guard")
            if b"GUARD_OK" not in out:
                self.timer, self.timer_running = "disabled", False
            return code, out
        if "oci-retryctl disable" in command:
            self.timer, self.timer_running = "disabled", False
            code, out = self.program("activation-disable")
            return code, out + "비활성화됨\n".encode()
        if "oci-retryctl stop-now" in command:
            self.service_state = "inactive"
            return 0, "종료됨\n".encode()
        if "oci-retryctl approve " in command:
            return self.program("approve", arguments=command.rsplit("approve ", 1)[1].split())
        if command == "sudo -n cat /etc/oci-retry/approval.json":
            return 0, (self.config / "approval.json").read_bytes()
        if command == "systemctl is-active oci-retry.timer":
            return 0, (b"active\n" if self.timer_on else b"inactive\n")
        if command == "systemctl is-active oci-retry.service":
            return 3, f"{self.service_state}\n".encode()
        if "test -e /etc/oci-retry/activation.json; echo ACTIVATION_RECORD" in command:
            exists = (self.config / "activation.json").exists()
            return 0, f"ACTIVATION_RECORD={0 if exists else 1}\n".encode()
        if command.startswith("echo NFS_MOUNTS="):
            return 0, f"NFS_MOUNTS={self.nfs_mounts}\nnfs-common,\n".encode()
        if "systemctl disable --now rpcbind.socket rpcbind.service" in command:
            self.rpcbind = not self.rpcbind_stops
            return 0, b""
        if command.startswith("ss -H -lntu | grep -cE ':111"):
            return 0, (b"4\n" if self.rpcbind else b"0\n")
        if command.startswith("systemctl is-active rpcbind.socket"):
            word = "active" if self.rpcbind else "inactive"
            return 0, f"{word}\n{word}\ndisabled\ndisabled\n".encode()
        if command == "sudo -n stat -c '%a %U:%G' /etc/oci-retry/env":
            return 0, f"{self.env_mode}\n".encode()
        if command == "sudo -n runuser -u oci-retry -- test -r /etc/oci-retry/env":
            return (0 if self.env_readable else 1), b""
        if command.startswith("sudo -n awk -F= '/^TELEGRAM_"):
            lines = [line.split("=", 1) for line in (self.config / "env").read_text().splitlines()
                     if line.startswith("TELEGRAM_")]
            return 0, "".join(f"{k}={'<set>' if v else '<empty>'}\n" for k, v in lines).encode()
        if "oci-retryctl status" in command:
            active = self.timer_on
            return 0, (f"활성화 상태 · {self.activation_state()}\n"
                       f"운영 · {'재시도 중' if active else '비활성'}\n"
                       f"재시도 타이머 · {'active' if active else 'inactive'} · 활성화 기록 "
                       f"{'2026-11-26 12:00:00 UTC / 2026-11-26 21:00:00 KST' if active else '없음'}\n"
                       "승인 · 2026-11 등록\n").encode()
        if "oci-retryctl security" in command:
            return 0, f"## 다른 로컬 사용자의 인스턴스 메타데이터 접근(nobody)\n{self.imds}\n##\n".encode()
        if "oci-retryctl validate" in command:
            return 0, b"CONFIG_OK\n"
        return 0, b"ok\n"

    @property
    def timer_on(self):
        return self.timer == "enabled" or self.timer_running

    def program(self, name, stdin=None, arguments=None):
        """The real root commands of the shipped program against this fake's /etc and /var/lib.
        Nothing leaves the process: Telegram sending is captured, the clock is the fake's."""
        paths = micro_retry.Paths({"OCI_RETRY_CONFIG_DIR": str(self.config),
                                   "OCI_RETRY_STATE_DIR": str(self.state_dir)})
        out = io.StringIO()

        def capture(request, timeout):
            if not self.telegram_ok:
                raise OSError("telegram down")
            self.telegram_messages.append(json.loads(request.data)["text"])
            return contextlib.nullcontext()
        with contextlib.redirect_stdout(out), patch.object(retry, "open_request", capture), \
                patch.object(retry, "utcnow", return_value=self.now):
            if name == "approve":
                code = micro_retry.command_approve({}, paths, arguments)
            elif name in ("telegram-set", "telegram-verify"):
                code = getattr(micro_retry, micro_retry.COMMANDS[name])(
                    {}, paths, io.StringIO((stdin or b"").decode()))
            else:
                code = getattr(micro_retry, micro_retry.COMMANDS[name])({}, paths)
        return code, out.getvalue().encode()

    def telegram(self, name, stdin):
        return self.program(name, stdin)

    def activation_state(self):
        return self.program("activation-state")[1].decode().split(" · ")[1].strip()

    def check(self, command, stdin=None, timeout=600, ok=(0,)):
        code, output = self.run(command, stdin, timeout)
        if code not in ok:
            raise remote.RemoteError(f"exit {code}")
        return code, output


class NotFound(Exception):
    status = 404
    code = "NotAuthorizedOrNotFound"


def console_fakes(d, contents):
    """capture / get / delete / content with unique ids; deleted ids answer 404."""
    state = NS(stored={}, deleted=set(), contents=list(contents), count=0)

    def capture(details):
        state.count += 1
        hid = f"ocid1.consolehistory.oc1.ap-osaka-1.cap{state.count:04d}"
        content = state.contents.pop(0) if len(state.contents) > 1 else state.contents[0]
        state.stored[hid] = content
        return NS(data=NS(id=hid, lifecycle_state="REQUESTED"))

    def get(hid):
        if hid in state.deleted:
            raise NotFound()
        return NS(data=NS(lifecycle_state="SUCCEEDED"))

    def delete(hid):
        state.deleted.add(hid)

    def content(hid, offset=0, length=None):
        return NS(data=state.stored[hid][offset:offset + length])

    d.compute.capture_console_history.side_effect = capture
    d.compute.get_console_history.side_effect = get
    d.compute.delete_console_history.side_effect = delete
    d.compute.get_console_history_content.side_effect = content
    d.compute.list_console_histories.side_effect = lambda *a, **k: dry.page(*[
        NS(id=h, lifecycle_state="SUCCEEDED") for h in state.stored if h not in state.deleted])
    return state


def oci_fakes(d, existing=None):
    """Compute/storage/network answers for launch, wait, verify and console capture."""
    instance = NS(id=MICRO, lifecycle_state="RUNNING", shape=deploy.MICRO_SHAPE,
                  availability_domain=dry.AD, compartment_id=dry.TENANCY,
                  display_name=deploy.MICRO_NAME, freeform_tags=dict(deploy.TAGS),
                  time_created=NOW - timedelta(hours=1),
                  metadata={"ssh_authorized_keys": "x", "user_data": "u"})

    def update(instance_id, details):
        instance.metadata = dict(details.metadata)
        return NS(data=instance)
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
    d.compute.update_instance.side_effect = update
    d.console = console_fakes(d, [CONSOLE])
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
        micro.source = d.compute.get_instance.return_value.data
        return deploy.Deployment(d, requests, digest, key or FakeKey(), remote=micro,
                                 sleep=lambda seconds: None, clock=lambda: NOW)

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
        # the expiry-aware keysync is installed and proven before anything else
        self.assertTrue(order[0].startswith(f"sudo -n install -m 0755 -o root -g root /dev/stdin "
                                            f"{deploy.KEYSYNC_PATH}"))
        self.assertIn("--selftest", order[1])
        first = next(i for i, c in enumerate(order) if c.startswith("cloud-init status --wait"))
        self.assertLess(order.index("sudo -n systemctl start oci-retry-keysync.service"), first)
        self.assertEqual(micro.keysync, (ROOT / deploy.KEYSYNC_FILE).read_text())
        self.assertIn("서버 자체 만료 · keysync 설치(sha256 일치)·자체 시험 통과", dry.text(d))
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
        report = dry.text(d)
        self.assertIn("2 서버 키 파일의 일회용 키 · 확인(마지막 SSH 세션 안에서 0개 확인)", report)
        self.assertIn("4 같은 키로 새 접속 · 거부 확인(sshd가 키를 거부)", report)
        self.assertIn("check 실행 1/3 · exit 1", report)
        self.assertIn("IAM_PROPAGATION", report)
        self.assertIn("90초 뒤 2번째 실행", report)
        self.assertIn("check 실행 2/3 · exit 0", report)
        for line in ("- check · PASS", "- security · PASS", "- status · PASS"):
            self.assertIn(line, report)
        # the console capture was read and deleted again
        self.assertEqual(d.compute.capture_console_history.call_count, 1)
        self.assertEqual(d.console.deleted, set(d.console.stored))
        self.assertNotRegex(dry.text(d), r"ocid1\.[a-z]+\.oc1\.[a-z0-9-]*\.[a-z0-9]{7,}")
        self.assertNotIn(IP, dry.text(d))
        d.compute.update_instance.assert_not_called()  # fresh path uses ssh_authorized_keys

    def test_resume_reuses_the_instance_and_delivers_the_key_by_metadata(self):
        d, requests, digest, instance = prepared(existing=True)
        self.assertEqual(requests["mode"], "resume")
        self.assertNotIn("launch_instance", requests)
        micro = FakeMicro(check_failures=0, resume=True)
        dep = self.deployment(d, requests, digest, micro)
        with patch.object(deploy.Deploy, "billing", lambda self: None):
            self.assertEqual(dep.run(NOW), 0, dry.text(d))
        d.compute.launch_instance.assert_not_called()
        d.compute.instance_action.assert_not_called()  # keys were on the console: no reboot
        self.assertEqual(micro.stale, 0)  # Step B-2's key removed from ~/.ssh/authorized_keys
        self.assertIn("만료 없는 일회용 키 0개", dry.text(d))
        self.assertNotIn(deploy.KEY_METADATA, instance.metadata)
        sent = [c.args[1].metadata for c in d.compute.update_instance.call_args_list]
        self.assertEqual(sent[0][deploy.KEY_METADATA], dep.key.public)
        self.assertNotIn(deploy.KEY_METADATA, sent[1])  # cleared again at the end
        self.assertEqual(sent[0]["ssh_authorized_keys"], "x")  # unchanged, as OCI requires
        self.assertIn("sudo -n systemctl start oci-retry-keysync.service", micro.commands)
        self.assertIn("기존 인스턴스 재사용", dry.text(d))
        self.assertIn("1 메타데이터 키 제거 · 확인(OCI API로 다시 읽음)", dry.text(d))

    def test_interrupted_install_resumes_without_a_second_micro(self):
        d, requests, digest, _ = prepared()
        micro = FakeMicro(fail=["install.sh"])
        dep = self.deployment(d, requests, digest, micro)
        with self.assertRaises(remote.RemoteError):
            dep.run(NOW)
        self.assertTrue(micro.revoked)  # key still revoked on failure
        d.compute.launch_instance.assert_called_once()
        d.identity.create_policy.assert_not_called()  # IAM only after a good install
        # Second run: the instance now exists, so the plan is a resume plan (new hash) that
        # cannot launch, and the apply plan's hash no longer matches.
        d2, requests2, digest2, _ = prepared(existing=True)
        self.assertNotEqual(digest2, digest)
        self.assertEqual(requests2["mode"], "resume")
        dep2 = self.deployment(d2, requests2, digest2, FakeMicro(check_failures=0, resume=True))
        with patch.object(deploy.Deploy, "billing", lambda self: None):
            self.assertEqual(dep2.run(NOW), 0, dry.text(d2))
        d2.compute.launch_instance.assert_not_called()

    def test_no_ssh_without_verified_host_keys(self):
        d, requests, digest, _ = prepared()
        d.console.contents[:] = [b"no keys printed yet"]
        micro = FakeMicro()
        dep = self.deployment(d, requests, digest, micro)
        with self.assertRaisesRegex(deploy.Stop, "검증 없이 접속하지 않음"):
            dep.run(NOW)
        self.assertEqual(micro.commands, [])
        attempts = len(requests["console"]["waits_s"])
        self.assertEqual(d.compute.capture_console_history.call_count, attempts)  # bounded
        self.assertEqual(len(d.console.deleted), attempts)  # every capture deleted again
        self.assertIn(f"이번 실행의 콘솔 캡처 · {attempts}개 생성 · {attempts}개 삭제", dry.text(d))

    def test_cloud_init_error_timer_enabled_and_failed_check_stop(self):
        for micro, message in ((FakeMicro(cloud_init=1), "exit 1"),
                               (FakeMicro(timer="enabled"), "재시도 타이머가 켜져"),
                               (FakeMicro(check_failures=99), "필수 검증을 모두 통과하지 못했습니다")):
            with self.subTest(message=message):
                d, requests, digest, _ = prepared()
                dep = self.deployment(d, requests, digest, micro)
                with self.assertRaisesRegex(Exception, message):
                    dep.run(NOW)
                self.assertTrue(micro.revoked)

    def test_unblocked_metadata_is_reported_as_a_failure(self):
        d, requests, digest, _ = prepared()
        dep = self.deployment(d, requests, digest, FakeMicro(imds="가능 · 노출"))
        with self.assertRaisesRegex(deploy.Stop, "security FAIL"):
            dep.run(NOW)
        self.assertIn("- security · FAIL", dry.text(d))
        self.assertIn("- status · PASS", dry.text(d))  # still ran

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

    mode = "apply"

    def run_apply(self, approved, d):
        import oci

        with patch.object(deploy, "Deploy", return_value=d), \
                patch.object(retry, "auth_config", return_value=({}, None)), \
                patch.object(deploy, "write_guard") as guard, \
                patch.object(deploy, "OneTimeKey", return_value=FakeKey()) as keys, \
                patch.object(deploy.Deployment, "run", return_value=0) as run:
            code, lines = deploy.run_apply(oci, {}, NOW, approved, "", mode=self.mode)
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
                          "create_policy", "capture_console_history", "delete_console_history"})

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
