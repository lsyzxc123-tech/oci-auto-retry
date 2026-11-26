"""Durable single-host state for the AMD Micro runner.

The state file is the write-ahead record of every Resource Manager request, so it is never
guessed or recreated: a missing, unreadable or corrupt file stops the runner before any OCI
call. Writes go to a temporary file in the same directory, are fsynced, atomically renamed
over the old file and the directory is fsynced, so a crash or power loss leaves either the
old or the new state. A non-blocking flock keeps a single writer.
"""

import errno
import fcntl
import json
import os
from pathlib import Path

STATE_FILE = "state.json"
LOCK_FILE = "lock"
MAX_BYTES = 1024 * 1024
VERSION = 1


class StateError(Exception):
    """STATE_MISSING, STATE_UNREADABLE, STATE_CORRUPT or STATE_UNWRITABLE."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class Busy(Exception):
    """Another process holds the lock."""


class Lock:
    """Exclusive, non-blocking flock; the kernel releases it if the holder is killed."""

    def __init__(self, directory):
        self.path = Path(directory) / LOCK_FILE
        self.fd = None

    def __enter__(self):
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            os.close(fd)
            if error.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                raise Busy from None
            raise
        self.fd = fd
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)
        self.fd = None


def temp_name(path):
    return path.with_name(f".{path.name}.{os.getpid()}.tmp")


def write_atomic(path, payload, mode=0o600):
    """Write bytes so that readers only ever see the old or the complete new file."""
    path = Path(path)
    tmp = temp_name(path)
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, mode)
    try:
        view = memoryview(payload)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
        os.close(fd)
        fd = None
        os.replace(tmp, path)
    except BaseException:
        if fd is not None:
            os.close(fd)
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def read_state(path):
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_BYTES + 1)
    except FileNotFoundError:
        raise StateError("STATE_MISSING") from None
    except OSError:
        raise StateError("STATE_UNREADABLE") from None
    if len(raw) > MAX_BYTES:
        raise StateError("STATE_CORRUPT")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise StateError("STATE_CORRUPT") from None
    if not isinstance(data, dict) or data.get("version") != VERSION:
        raise StateError("STATE_CORRUPT")
    return data


class LocalState:
    """Same interface as GitHubState (`data`, `save()`), backed by a local file."""

    def __init__(self, directory, cleanup=False):
        self.directory = Path(directory)
        self.path = self.directory / STATE_FILE
        if cleanup:
            # Only under the lock: leftovers of a writer that was killed mid-write.
            for stale in self.directory.glob(f".{STATE_FILE}.*.tmp"):
                try:
                    stale.unlink()
                except OSError:
                    pass
        self.data = read_state(self.path)

    @staticmethod
    def read(directory):
        """Lock-free read for status and heartbeat; atomic renames make it consistent."""
        return read_state(Path(directory) / STATE_FILE)

    def save(self):
        payload = (json.dumps(self.data, sort_keys=True, ensure_ascii=False) + "\n").encode()
        if len(payload) > MAX_BYTES:
            raise StateError("STATE_UNWRITABLE")
        try:
            write_atomic(self.path, payload)
        except OSError:
            raise StateError("STATE_UNWRITABLE") from None
