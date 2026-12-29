"""Tests for bridge_lib/outbox.py and the busy lock and worker of bridge_lib/task_runner.py.

Real-world path: the user hides the Bridge palette during a post, or a model
download runs while Fusion stays responsive.
Failure it prevents: a running request reported as unknown (the web app then
gives up on it), replies kept forever, a refused request that frees the lock
of the running one, and Fusion API calls from the worker thread.
"""

import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "Bridge"))

from bridge_lib.messages import clean_request_ids  # noqa: E402
from bridge_lib.outbox import Outbox  # noqa: E402
from bridge_lib.task_runner import BusyLock, TaskRunner  # noqa: E402


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class TestOutbox(unittest.TestCase):
    def test_running_request_replays_its_latest_progress(self):
        box = Outbox(clock=Clock())
        box.start("p-1")
        box.record("cam-post-progress", {"requestId": "p-1", "stage": "generating"})
        box.record("cam-post-progress", {"requestId": "p-1", "stage": "posting"})
        self.assertEqual(box.status(["p-1"])["running"], ["p-1"])
        self.assertEqual(
            box.replay(["p-1"]),
            [("cam-post-progress", {"requestId": "p-1", "stage": "posting"})],
        )
        box.record("cam-post-complete", {"requestId": "p-1", "files": []})
        self.assertEqual(box.status(["p-1"])["held"], ["p-1"])
        self.assertEqual(
            box.replay(["p-1"]), [("cam-post-complete", {"requestId": "p-1", "files": []})]
        )

    def test_replies_go_after_24_hours(self):
        clock = Clock()
        box = Outbox(clock=clock)
        box.record("export-complete", {"requestId": "e-1"})
        clock.now += 24 * 60 * 60 + 1
        self.assertEqual(box.status(["e-1"])["unknown"], ["e-1"])

    def test_replies_without_request_id_are_not_kept(self):
        box = Outbox(clock=Clock())
        box.record("export-complete", {"exportId": "x"})
        self.assertEqual(box.replay(["x"]), [])
        self.assertEqual(clean_request_ids(["a", "a", 3, "", "b", True, None]), ["a", "3", "b"])


class TestBusyLock(unittest.TestCase):
    def test_refused_request_cannot_release_the_running_one(self):
        lock = BusyLock()
        token = lock.acquire("cam-post", "p-1")
        self.assertIsNotNone(token)
        self.assertIsNone(lock.acquire("open-file", "o-1"))
        lock.release(None)
        lock.release(object())
        self.assertEqual(lock.current, {"action": "cam-post", "requestId": "p-1"})
        lock.release(token)
        self.assertIsNone(lock.current)


class TestTaskRunner(unittest.TestCase):
    def test_callbacks_run_only_on_drain(self):
        fired = threading.Event()
        runner = TaskRunner(fire=fired.set)
        seen = []
        main = threading.get_ident()
        runner.run(
            lambda report: report({"n": 1}) or "done",
            lambda result, error: seen.append(("done", result, error, threading.get_ident())),
            lambda payload: seen.append(("progress", payload, None, threading.get_ident())),
        )
        self.assertTrue(fired.wait(2))
        # Give the worker time to queue the final callback.
        for _ in range(100):
            if len(runner._queue) >= 2:
                break
            threading.Event().wait(0.01)
        self.assertEqual(seen, [])
        runner.drain()
        self.assertEqual([s[0] for s in seen], ["progress", "done"])
        self.assertEqual(seen[1][1], "done")
        self.assertTrue(all(s[3] == main for s in seen))

    def test_worker_error_reaches_on_done(self):
        runner = TaskRunner(fire=lambda: None, spawn=lambda target: target())
        seen = []

        def work(report):
            raise OSError("down")

        runner.run(work, lambda result, error: seen.append(error))
        runner.drain()
        self.assertIsInstance(seen[0], OSError)


if __name__ == "__main__":
    unittest.main()
