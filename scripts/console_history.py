"""Serial-console history of the Micro: facts from the text, chunked reads, owned objects.

The deployment reads the Micro's SSH host keys from the serial console through the
authenticated OCI console-history API. This module holds the parts that do not depend on a
client: parsing console text, reading content in bounded chunks, and deciding which console
history objects this tool created (only those may ever be deleted).
"""

import base64
import hashlib
import re
from datetime import datetime, timezone

# Display names this tool gives to console captures. Nothing else is ever deleted.
HOSTKEYS_NAME = "oci-retry-hostkeys"
INSPECT_NAME = "oci-retry-inspect"
OWN_NAMES = (HOSTKEYS_NAME, INSPECT_NAME)

CHUNK = 256 * 1024
MAX_CONTENT = 1024 * 1024  # a capture holds at most the most recent megabyte

# Step B-2 (GitHub run 45804031040): 10:43:52Z to 11:02:25Z on 2026-11-26, with slack for
# clock differences. Console histories of the Micro created inside it are that run's objects.
B2_WINDOW = (datetime(2026, 11, 26, 10, 43, 0, tzinfo=timezone.utc),
             datetime(2026, 11, 26, 11, 4, 0, tzinfo=timezone.utc))

OURS_BEGIN = "-----BEGIN OCI-RETRY SSH HOST KEYS-----"
CLOUD_BEGIN = "-----BEGIN SSH HOST KEY KEYS-----"
CLOUD_END = "-----END SSH HOST KEY KEYS-----"
FINISHED = re.compile(r"Cloud-init v\. (\S+) finished at (.+?)\. Datasource .*?Up ([0-9.]+) seconds")
FINAL_START = re.compile(r"Cloud-init v\. \S+ running 'modules:final'")
KERNEL_TIME = re.compile(r"^\[\s*([0-9]+\.[0-9]+)\]", re.M)
# cloud-init's own failure wording; package names such as liberror-perl must not match.
FAILURE = re.compile(r"(Traceback \(most recent call last\)|Failed to run module|"
                     r"\bWARNING\]?:? .*cloud-init|cloud-init.*\b(ERROR|CRITICAL)\b|"
                     r"Failed to start [A-Za-z0-9 ._-]+)")
APT_STEP = re.compile(r"(?:^|: )(Setting up|Unpacking|Get:\d+) ", re.M)
STAGE = re.compile(r"Cloud-init v\. \S+ running '([a-z:-]+)'")


def text_of(content):
    return content.decode("utf-8", errors="replace") if isinstance(content, bytes) else content


def read_content(get, history_id, chunk=CHUNK, limit=MAX_CONTENT):
    """Whole capture in bounded chunks; never more than limit + one chunk of requests."""
    data, offset = b"", 0
    while offset <= limit:
        part = get(history_id, offset=offset, length=chunk).data or b""
        if isinstance(part, str):
            part = part.encode("utf-8", errors="replace")
        data += part
        if len(part) < chunk:
            break
        offset += len(part)
    return data


CONTROL = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x08\x0b-\x1f\x7f]")


KEY_BLOB = re.compile(r"(ssh-ed25519|ecdsa-sha2-nistp\d+|ssh-rsa) (AAAA[A-Za-z0-9+/]+={0,3})")


def short_key(match):
    try:
        return f"{match.group(1)} <{fingerprint(match.group(2))}>"
    except ValueError:
        return f"{match.group(1)} <key>"


def tail_lines(content, count=25, width=160):
    """Last non-empty console lines without control sequences or key blobs (caller masks
    addresses)."""
    lines = [KEY_BLOB.sub(short_key, CONTROL.sub("", line)).strip()
             for line in text_of(content).splitlines()]
    return [line[:width] for line in lines if line][-count:]


def console_facts(content):
    """What the console says about boot progress. Never returns raw console text."""
    text = text_of(content)
    finished = FINISHED.findall(text)
    times = KERNEL_TIME.findall(text)
    failures = [line.strip()[:160] for line in text.splitlines() if FAILURE.search(line)]
    return {
        "bytes": len(content),
        "ours_block": OURS_BEGIN in text,
        "cloud_block": CLOUD_BEGIN in text and CLOUD_END in text,
        "final_started": bool(FINAL_START.search(text)),
        "stages": STAGE.findall(text),
        "finished": finished[-1] if finished else None,
        "apt_steps": len(APT_STEP.findall(text)),
        "last_kernel_seconds": float(times[-1]) if times else None,
        "failures": failures[-5:],
    }


def fingerprint(blob):
    """OpenSSH SHA256 fingerprint of a public key blob (public data)."""
    digest = hashlib.sha256(base64.b64decode(blob)).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def owned(history, instance, window, names=OWN_NAMES):
    """True only for a console history this tool created on its own Micro inside the window."""
    start, end = window
    created = history.time_created
    return (history.instance_id == instance.id
            and history.display_name in names
            and created is not None and start <= created <= end)


def created_in(instance, window):
    """The Micro itself was created inside the window (Step B-2 created it)."""
    start, end = window
    return instance.time_created is not None and start <= instance.time_created <= end
