"""Offline writer races and abrupt process exits against a real SQLite ledger."""
from datetime import UTC, datetime
from multiprocessing import get_context
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mah.db import initialize, transaction
from mah.team_discussion import StaleHead, TeamDiscussion


AT = datetime(2026, 1, 1, tzinfo=UTC)
WORKERS = ("worker-1", "worker-2")
STALE = 23
INTERRUPTED = 73


def _store(database):
    return TeamDiscussion(database, "fake-task", "a" * 64, clock=lambda: AT)


def _post(store, worker, expected, db=None):
    bodies = [dict(kind=kind, parent="fake-task:1", summary=f"fake {worker} {kind}")
              for kind in ("message", "technical")]
    return store.post_worker(worker, f"fake-run-{worker}", bodies, expected=expected, db=db)


def _race(database, worker, barrier):
    store = _store(database)
    expected = store.load().head
    barrier.wait(timeout=30)  # Both readers must hold the same head before either write.
    try:
        _post(store, worker, expected)
    except StaleHead:
        raise SystemExit(STALE) from None


def _interrupt(database, before_commit):
    store = _store(database)
    expected = store.load().head
    with transaction(database) as db:
        _post(store, WORKERS[0], expected, db)
        if before_commit:
            os._exit(INTERRUPTED)
    os._exit(INTERRUPTED)  # The caller never received the committed result.


class DiscussionProcessTests(unittest.TestCase):
    def setUp(self):
        self.context = get_context("spawn")
        self.database = Path(self.enterContext(TemporaryDirectory())) / "fake.sqlite3"
        initialize(self.database)
        self.store = _store(self.database)
        body = dict(kind="requirement", summary="fake request", detail="fake excerpt",
                    approval_ref="fake-approval")
        self.store.post_controller("fake-lead", 0, [body], expected=self.store.create())
        self.initial = self.store.load()

    def children(self, target, *arguments):
        processes = []
        try:
            for args in arguments:
                process = self.context.Process(target=target, args=(self.database, *args))
                process.start()
                processes.append(process)
            for process in processes:
                process.join(timeout=45)
                self.assertIsNotNone(process.exitcode, "Writer did not exit")
            return [process.exitcode for process in processes]
        finally:
            for process in processes:
                if process.is_alive():
                    process.kill()
                    process.join(timeout=10)
                process.close()

    def test_concurrent_writers_require_reread(self):
        barrier = self.context.Barrier(2)
        codes = self.children(_race, (WORKERS[0], barrier), (WORKERS[1], barrier))
        self.assertCountEqual(codes, [0, STALE])
        winner, loser = WORKERS[codes.index(0)], WORKERS[codes.index(STALE)]
        fresh = self.store.load()
        self.assertEqual([r.actor for r in fresh.discussion.records], ["controller", winner, winner])
        _post(self.store, loser, fresh.head)
        final = self.store.load()
        self.assertEqual(final.discussion.records[:3], fresh.discussion.records)
        self.assertEqual([r.actor for r in final.discussion.records[3:]], [loser, loser])

    def test_exit_before_commit_rolls_back_whole_batch(self):
        self.assertEqual(self.children(_interrupt, (True,)), [INTERRUPTED])
        self.assertEqual(self.store.load(), self.initial)
        _post(self.store, WORKERS[0], self.initial.head)
        self.assertEqual(len(self.store.load().discussion.records), 3)

    def test_exit_after_commit_retry_returns_original_batch(self):
        self.assertEqual(self.children(_interrupt, (False,)), [INTERRUPTED])
        committed = self.store.load()
        records = committed.discussion.records
        self.assertEqual([r.kind for r in records], ["requirement", "message", "technical"])
        receipt = _post(self.store, WORKERS[0], self.initial.head)
        self.assertEqual(receipt.head, committed.head)
        self.assertEqual(tuple(receipt.refs), tuple(r.ref for r in records[1:]))
        self.assertEqual(self.store.load(), committed)
