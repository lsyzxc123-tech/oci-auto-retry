"""LocalState-only tests: atomic durable JSON, corruption handling and the flock."""

import errno
import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import local_state  # noqa: E402
from local_state import Busy, LocalState, Lock, StateError, write_atomic  # noqa: E402


def child(code):
    """Start a Python child that imports local_state from the scripts directory."""
    prelude = f"import sys; sys.path.insert(0, {str(SCRIPTS)!r})\n"
    return subprocess.Popen([sys.executable, "-I", "-c", prelude + textwrap.dedent(code)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


class StateTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.path = self.dir / "state.json"
        self.path.write_text('{"version": 1}\n')

    def leftovers(self):
        return sorted(p.name for p in self.dir.iterdir() if p.name.endswith(".tmp"))


class RoundTripTests(StateTestCase):
    def test_save_and_reload(self):
        store = LocalState(self.dir)
        store.data["pending"] = {"name": "oci-micro-1", "operation": "PLAN"}
        store.save()
        self.assertEqual(LocalState(self.dir).data["pending"]["name"], "oci-micro-1")
        self.assertEqual(LocalState.read(self.dir), store.data)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.leftovers(), [])

    def test_non_ascii_and_sorted_keys(self):
        store = LocalState(self.dir)
        store.data.update(b=1, a="한글")
        store.save()
        text = self.path.read_text(encoding="utf-8")
        self.assertIn("한글", text)
        self.assertLess(text.index('"a"'), text.index('"b"'))

    def test_fsyncs_file_and_directory(self):
        store = LocalState(self.dir)
        with patch.object(local_state.os, "fsync", wraps=os.fsync) as fsync:
            store.save()
        self.assertEqual(fsync.call_count, 2)


class DamageTests(StateTestCase):
    def assert_code(self, code):
        with self.assertRaises(StateError) as caught:
            LocalState(self.dir)
        self.assertEqual(caught.exception.code, code)

    def test_missing_file_is_never_recreated(self):
        self.path.unlink()
        self.assert_code("STATE_MISSING")
        self.assertFalse(self.path.exists())

    def test_corrupt_variants(self):
        for content in (b"{bad", b"[]", b'{"version": 2}', b"\xff\xfe", b"",
                        b'{"version": 1}' + b" " * local_state.MAX_BYTES):
            with self.subTest(content=content[:20]):
                self.path.write_bytes(content)
                self.assert_code("STATE_CORRUPT")
                self.assertEqual(self.path.read_bytes(), content)  # left for the operator

    def test_unreadable(self):
        with patch("builtins.open", side_effect=PermissionError()):
            self.assert_code("STATE_UNREADABLE")

    def test_disk_full_keeps_previous_state_and_no_temp_file(self):
        store = LocalState(self.dir)
        store.data["pending"] = {"name": "keep"}
        store.save()
        before = self.path.read_bytes()
        store.data["pending"] = {"name": "lost"}
        with patch.object(local_state.os, "write", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(StateError) as caught:
                store.save()
        self.assertEqual(caught.exception.code, "STATE_UNWRITABLE")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.leftovers(), [])

    def test_failed_rename_cleans_up(self):
        store = LocalState(self.dir)
        with patch.object(local_state.os, "replace", side_effect=OSError(errno.EIO, "io")):
            with self.assertRaises(StateError):
                store.save()
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(json.loads(self.path.read_text()), {"version": 1})

    def test_oversized_state_is_refused(self):
        store = LocalState(self.dir)
        store.data["blob"] = "x" * local_state.MAX_BYTES
        with self.assertRaises(StateError):
            store.save()
        self.assertEqual(json.loads(self.path.read_text()), {"version": 1})

    def test_stale_temp_files_removed_only_on_locked_open(self):
        stale = self.dir / ".state.json.999999.tmp"
        stale.write_text("partial")
        LocalState.read(self.dir)
        LocalState(self.dir)
        self.assertTrue(stale.exists())
        LocalState(self.dir, cleanup=True)
        self.assertFalse(stale.exists())


class CrashTests(StateTestCase):
    def test_sigkill_between_temp_write_and_rename_keeps_old_state(self):
        proc = child(f"""
            import os, signal, local_state
            from local_state import LocalState
            store = LocalState({str(self.dir)!r})
            store.data["pending"] = {{"name": "new"}}
            real = os.replace
            def die(*args):
                os.kill(os.getpid(), signal.SIGKILL)
            local_state.os.replace = die
            store.save()
        """)
        proc.wait(timeout=20)
        self.assertEqual(proc.returncode, -signal.SIGKILL)
        self.assertEqual(json.loads(self.path.read_text()), {"version": 1})
        self.assertEqual(len(self.leftovers()), 1)  # complete temp file, never renamed
        LocalState(self.dir, cleanup=True)
        self.assertEqual(self.leftovers(), [])

    def test_sigkill_during_partial_write_keeps_old_state(self):
        proc = child(f"""
            import os, signal, local_state
            from local_state import LocalState
            store = LocalState({str(self.dir)!r})
            store.data["blob"] = "x" * 100000
            real = os.write
            def partial(fd, data):
                real(fd, bytes(data[:10]))
                os.kill(os.getpid(), signal.SIGKILL)
            local_state.os.write = partial
            store.save()
        """)
        proc.wait(timeout=20)
        self.assertEqual(proc.returncode, -signal.SIGKILL)
        self.assertEqual(LocalState(self.dir, cleanup=True).data, {"version": 1})


class LockTests(StateTestCase):
    def hold(self):
        proc = child(f"""
            import time
            from local_state import Lock
            with Lock({str(self.dir)!r}):
                print("locked", flush=True)
                time.sleep(60)
        """)
        self.addCleanup(proc.kill)
        self.assertEqual(proc.stdout.readline().strip(), "locked")
        return proc

    def test_second_holder_is_refused_without_waiting(self):
        proc = self.hold()
        started = time.monotonic()
        with self.assertRaises(Busy):
            with Lock(self.dir):
                pass
        self.assertLess(time.monotonic() - started, 1)
        proc.kill()
        proc.wait()

    def test_lock_released_when_holder_is_killed(self):
        proc = self.hold()
        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=20)
        with Lock(self.dir):
            pass

    def test_lock_is_reentrant_across_sequential_runs(self):
        for _ in range(3):
            with Lock(self.dir):
                pass
        self.assertEqual((self.dir / "lock").stat().st_mode & 0o777, 0o600)


class WriteAtomicTests(unittest.TestCase):
    def test_mode_and_replace(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.json"
            write_atomic(path, b"1", mode=0o640)
            write_atomic(path, b"2", mode=0o640)
            self.assertEqual(path.read_bytes(), b"2")
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)


if __name__ == "__main__":
    unittest.main()
