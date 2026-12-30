"""File persistence tests use only private temporary directories."""
import multiprocessing
import tempfile
import time
import unittest
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from state_store import poller_lock, read_state, state_lock, write_state


def increment(path):
    with state_lock(path):
        count = read_state(path).get("count", 0)
        time.sleep(0.005)  # Force competing clients to overlap.
        write_state(path, {"count": count + 1})


def try_poller(path):
    try:
        with poller_lock(path):
            return True
    except RuntimeError:
        return False


class StateStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "runtime" / "state.json"

    def test_missing_and_invalid_states(self):
        self.assertEqual(read_state(self.path), {})
        self.path.parent.mkdir(exist_ok=True)
        for bad in ("", "{", "[]", "null", '{"a": NaN}'):
            with self.subTest(bad=bad):
                self.path.write_text(bad, encoding="utf-8")
                with self.assertRaises(ValueError):
                    read_state(self.path)
                self.assertEqual(self.path.read_text(encoding="utf-8"), bad)

    def test_failed_writes_leave_previous_state_untouched(self):
        original = {"title": "议程", "revision": 12}
        write_state(self.path, original)
        self.assertEqual(read_state(self.path), original)
        before = self.path.read_bytes()
        for operation in ("fsync", "replace"):
            with self.subTest(operation=operation):
                with patch("state_store.os." + operation, side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        write_state(self.path, {"revision": 13})
                self.assertEqual(self.path.read_bytes(), before)
                self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        with self.assertRaises(TypeError):
            write_state(self.path, {"x": object()})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_locks_release_on_exceptions(self):
        with self.assertRaises(ValueError):
            with poller_lock(self.path), state_lock(self.path):
                raise ValueError("aborted")
        self.assertTrue(try_poller(self.path))
        increment(self.path)
        self.assertEqual(read_state(self.path), {"count": 1})

    def test_concurrent_poller_and_transactions(self):
        # Spawn fresh interpreters so open locks cannot be inherited via fork.
        with ThreadPoolExecutor(3) as threads, ProcessPoolExecutor(
            2, mp_context=multiprocessing.get_context("spawn")
        ) as processes:
            with poller_lock(self.path):
                self.assertFalse(try_poller(self.path))
                for pool in (threads, processes):
                    self.assertFalse(pool.submit(try_poller, self.path).result(timeout=10))
                tasks = [pool.submit(increment, self.path)
                         for _ in range(6) for pool in (threads, processes)]
                for task in tasks:
                    task.result(timeout=10)
                self.assertEqual(read_state(self.path), {"count": len(tasks)})
            self.assertTrue(processes.submit(try_poller, self.path).result(timeout=10))
