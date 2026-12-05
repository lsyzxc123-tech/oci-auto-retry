"""Runner-side SSH for Step B: one-time key, verified host keys, remote commands.

Host keys are never trusted on first use. The Micro prints its SSH host public keys to the
serial console (cloud-init: oci-retry-hostkeys); the deployment reads them through the
authenticated OCI console-history API and writes them to a private known_hosts file used with
StrictHostKeyChecking=yes.
"""

import hashlib
import io
import os
import re
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

BEGIN = "-----BEGIN OCI-RETRY SSH HOST KEYS-----"
END = "-----END OCI-RETRY SSH HOST KEYS-----"
HOST_KEY = re.compile(r"(ssh-ed25519|ecdsa-sha2-nistp256) (AAAA[A-Za-z0-9+/]{40,700}={0,3})")
USER = "ubuntu"


class RemoteError(Exception):
    """A remote step failed. The message never contains remote output."""


# cloud-init's keys_to_console module prints the same public keys in its own block.
CLOUD_BEGIN = "-----BEGIN SSH HOST KEY KEYS-----"
CLOUD_END = "-----END SSH HOST KEY KEYS-----"


def last_block(text, begin, end):
    """(position, keys) of the last complete begin/end block, or None."""
    stop = text.rfind(end)
    if stop < 0:
        return None
    start = text.rfind(begin, 0, stop)
    if start < 0:
        return None
    keys = []
    for kind, blob in HOST_KEY.findall(text[start:stop]):
        if (kind, blob) not in keys:
            keys.append((kind, blob))
    return start, keys


def parse_host_keys(console):
    """Host keys from the most recent complete block on the serial console.

    Both the oci-retry block and cloud-init's own block are accepted. When both are present
    their ed25519 keys must be identical, otherwise nothing is trusted.
    """
    text = console.decode("utf-8", errors="replace") if isinstance(console, bytes) else console
    blocks = [b for b in (last_block(text, BEGIN, END), last_block(text, CLOUD_BEGIN, CLOUD_END))
              if b is not None and any(kind == "ssh-ed25519" for kind, _ in b[1])]
    if not blocks:
        return []
    ed25519 = [{blob for kind, blob in keys if kind == "ssh-ed25519"} for _, keys in blocks]
    if any(found != ed25519[0] for found in ed25519):
        return []
    return max(blocks)[1]


class OneTimeKey:
    """An ed25519 key pair in a private temporary directory, removed by close()."""

    def __init__(self, comment, run=subprocess.run):
        self.directory = tempfile.mkdtemp(prefix="oci-retry-ssh-")
        os.chmod(self.directory, 0o700)
        self.path = Path(self.directory) / "id_ed25519"
        self.comment = comment
        run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", str(self.path)],
            check=True, capture_output=True, timeout=30)
        self.public = (self.path.with_suffix(".pub")).read_text().strip()
        self.known_hosts = Path(self.directory) / "known_hosts"

    def pin(self, host, keys):
        if not keys:
            raise RemoteError("검증된 호스트 키가 없습니다")
        self.known_hosts.write_text("".join(f"{host} {kind} {blob}\n" for kind, blob in keys))
        os.chmod(self.known_hosts, 0o600)

    def close(self):
        for name in ("id_ed25519", "id_ed25519.pub", "known_hosts"):
            try:
                (Path(self.directory) / name).unlink()
            except FileNotFoundError:
                pass
        try:
            os.rmdir(self.directory)
        except OSError:
            pass


class Remote:
    def __init__(self, host, key, run=subprocess.run, sleep=time.sleep):
        self.host, self.key, self._run, self.sleep = host, key, run, sleep

    def command(self, remote):
        return ["ssh", "-i", str(self.key.path), "-o", "IdentitiesOnly=yes",
                "-o", "StrictHostKeyChecking=yes",
                "-o", f"UserKnownHostsFile={self.key.known_hosts}",
                "-o", "GlobalKnownHostsFile=/dev/null", "-o", "BatchMode=yes",
                "-o", "PasswordAuthentication=no", "-o", "ConnectTimeout=15",
                "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
                "-o", "LogLevel=ERROR", f"{USER}@{self.host}", "--", remote]

    def run(self, remote, stdin=None, timeout=600):
        """(exit code, combined output). Exit 255 means SSH itself failed."""
        try:
            done = self._run(self.command(remote), input=stdin, capture_output=True,
                             timeout=timeout)
        except subprocess.TimeoutExpired:
            return 124, b""
        return done.returncode, (done.stdout or b"") + (done.stderr or b"")

    def check(self, remote, stdin=None, timeout=600, ok=(0,)):
        code, output = self.run(remote, stdin, timeout)
        if code not in ok:
            raise RemoteError(f"원격 명령 실패(exit {code})")
        return code, output

    def wait_ready(self, limit=900, interval=15):
        deadline = time.monotonic() + limit
        while True:
            code, _ = self.run("true", timeout=30)
            if code == 0:
                return
            if time.monotonic() > deadline:
                raise RemoteError(f"SSH 접속 불가(exit {code})")
            self.sleep(interval)


def bundle(root, files):
    """A gzip tar of the given repository files and their sha256 digests."""
    buffer = io.BytesIO()
    digests = {}
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name in files:
            data = (Path(root) / name).read_bytes()
            digests[name] = hashlib.sha256(data).hexdigest()
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), 0o755 if name.endswith(
                (".sh", "oci-retryctl")) else 0o644, 0
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue(), digests


def parse_sha256sum(output):
    found = {}
    for line in output.decode("utf-8", errors="replace").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  (\S+)", line.strip())
        if match:
            found[match.group(2)] = match.group(1)
    return found
