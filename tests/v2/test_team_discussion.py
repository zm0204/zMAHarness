"""Synthetic discussion histories in disposable local ledgers."""
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mah.db import connect, connect_read_only, initialize, transaction
from mah.shared_discussion import Discussion, DiscussionError
from mah.team_discussion import (
    IncompleteDiscussion, IntegrityError, RunConflict, StaleHead, TeamDiscussion,
)


AT = datetime(2026, 1, 1, 1, 2, 3, 456, tzinfo=UTC)
TASK = "fake-task"
CARD = "c" * 64
WORKERS = ("worker-1", "worker-2")
REQUEST = dict(kind="requirement", approval_ref="fake-approval", summary="測試需求", detail="假資料內文")
MESSAGE = dict(kind="message", parent="fake-task:1", summary="測試留言", detail="測試內容")
ISSUES = [dict(kind=kind, parent="fake-task:2", summary="測試爭議 " + kind) for kind in ("technical", "ambiguity")]
RULING = dict(kind="ruling", parent="fake-task:3", summary="測試裁決", reason="測試理由")
DECISION = dict(kind="user_decision", parent="fake-task:4", summary="測試決定", approval_ref="fake-user")
RUN = "fake-run"


class DiscussionStoreTests(unittest.TestCase):
    def setUp(self):
        self.database = Path(self.enterContext(TemporaryDirectory())) / "fake.sqlite3"
        initialize(self.database)
        self.now = AT
        self.store = self.reopen()

    def reopen(self, task=TASK, card=CARD):
        return TeamDiscussion(self.database, task, card, clock=lambda: self.now)

    def publish(self):
        return self.store.post_controller("fake-lead", 0, [REQUEST], expected=self.store.create()).head

    def submit(self, head, bodies, run=RUN, **kwargs):
        return self.store.post_worker(WORKERS[0], run, bodies, expected=head, **kwargs)

    def disputed(self):
        return self.submit(self.publish(), [MESSAGE, *ISSUES]).head

    def change(self, sql, args=()):
        with transaction(self.database) as db:
            db.execute(sql, args)

    def test_reopen_exact_history_and_controller_succession(self):
        initial = self.publish()
        first = self.submit(initial, [MESSAGE | dict(to=WORKERS[1])])
        second = self.store.post_worker(WORKERS[1], "fake-other", [
            dict(kind="progress", parent=first.refs[0], summary="測試進度")], expected=first.head)
        saved = self.store.load()
        self.assertEqual(saved.head, second.head)
        self.assertEqual(saved, self.reopen().load())
        self.assertEqual(saved.discussion, Discussion(TASK, "controller", WORKERS)
                         .post(TASK, "controller", AT, REQUEST)
                         .post(TASK, WORKERS[0], AT, MESSAGE | dict(to=WORKERS[1]))
                         .post(TASK, WORKERS[1], AT, dict(kind="progress", parent=first.refs[0], summary="測試進度")))
        next_store = self.reopen()
        self.assertEqual(next_store.create(), saved.head)
        next_store.post_controller("fake-next", 1, [REQUEST | dict(kind="contract")], expected=saved.head)
        sources = self.store.audit().sources
        self.assertEqual([(s.actor, s.run_id, s.controller_id, s.handoff_epoch) for s in sources], [
            ("controller", None, "fake-lead", 0), (WORKERS[0], RUN, None, None),
            (WORKERS[1], "fake-other", None, None), ("controller", None, "fake-next", 1)])
        self.assertEqual(next_store.load().discussion.workers, WORKERS)

    def test_invalid_middle_post_rolls_back_batch_and_run(self):
        head = self.publish()
        before = self.store.load()
        with self.assertRaises(DiscussionError):
            self.submit(head, [MESSAGE, MESSAGE | dict(parent="fake-task:99"), MESSAGE])
        self.assertEqual(before, self.store.load())
        self.assertEqual(self.submit(head, [MESSAGE] * 3).refs, ("fake-task:2", "fake-task:3", "fake-task:4"))

    def test_same_run_after_later_progress_and_conflicting_retries(self):
        head = self.publish()
        body = MESSAGE | dict(summary="token=fake-value-one")
        receipt = self.submit(head, [body, MESSAGE])
        self.store.post_controller("fake-next", 1, [MESSAGE], expected=receipt.head)
        current = self.store.load()
        reordered = dict(reversed(list(body.items())))
        self.assertEqual(receipt, self.reopen().post_worker(WORKERS[0], RUN, [reordered, MESSAGE], expected=head))
        for worker, bodies in ((WORKERS[1], [body, MESSAGE]), (WORKERS[0], [MESSAGE, body]),
                               (WORKERS[0], [body | dict(summary="token=fake-value-two"), MESSAGE])):
            with self.assertRaises(RunConflict):
                self.store.post_worker(worker, RUN, bodies, expected=current.head)
        self.assertEqual(current, self.store.load())
        self.assertNotIn(b"fake-value-one", self.database.read_bytes())
        other = self.reopen("fake-other")
        root = other.post_controller("fake-lead", 0, [REQUEST], expected=other.create())
        with self.assertRaises(RunConflict):
            other.post_worker(WORKERS[0], RUN, [MESSAGE | dict(parent=root.refs[0])], expected=root.head)

    def test_compare_both_position_and_hash(self):
        head = self.publish()
        for stale in (replace(head, sha256="f" * 64), replace(head, seq=0), replace(head, seq=True)):
            with self.assertRaisesRegex(StaleHead, "Re-read"):
                self.submit(stale, [MESSAGE])
        self.assertEqual(self.store.load().head, head)

    def test_worker_cannot_publish_rule_or_decide(self):
        head = self.disputed()
        for body in (REQUEST, REQUEST | dict(kind="constraint"), REQUEST | dict(kind="contract"), RULING, DECISION):
            with self.subTest(kind=body["kind"]), self.assertRaises(DiscussionError):
                self.submit(head, [body], "fake-new")
        for actor in ("user", "controller", "fake-outsider"):
            with self.assertRaises(DiscussionError):
                self.store.post_worker(actor, "fake-new", [MESSAGE], expected=head)
        self.assertEqual(self.store.load().head, head)

    def test_controller_and_author_are_separate(self):
        head = self.disputed()
        with self.assertRaises(DiscussionError):
            self.store.post_controller("fake-lead", 0, [DECISION], expected=head)
        for body in (RULING, MESSAGE, REQUEST):
            with self.assertRaises(DiscussionError):
                self.store.post_user_decision(body, expected=head)
        with self.assertRaises(DiscussionError):
            self.store.post_controller("fake-lead", True, [RULING], expected=head)
        self.assertEqual(self.store.load().head, head)

    def test_disputes_name_waiting_party_and_close_independently(self):
        head = self.disputed()
        self.assertEqual([(r["kind"], r["status"]) for r in self.store.open_disputes()],
                         [("technical", "pending_controller"), ("ambiguity", "pending_user")])
        position = dict(kind="position", summary="測試意見", parent=RULING["parent"])
        answer = self.store.post_controller("fake-next", 1, [position, RULING], expected=head)
        self.assertEqual([r["ref"] for r in self.store.open_disputes()], [DECISION["parent"]])
        self.store.post_user_decision(DECISION, expected=answer.head)
        self.assertEqual(self.reopen().open_disputes(), ())
        self.assertEqual([d["actor"] for d in self.store.audit().decisions], ["controller", "user"])

    def test_missing_payload_keeps_audit_but_blocks_resume_and_even_retry(self):
        head = self.disputed()
        self.store.post_user_decision(DECISION, expected=head)
        before = self.store.audit()
        self.assertFalse(before.missing_refs)
        self.assertNotIn("detail", before.records[0])
        self.assertNotIn("summary", before.records[1])
        self.assertNotIn("detail", before.records[1])
        self.change("DELETE FROM team_discussion_payloads WHERE seq=2")
        after = self.reopen().audit()
        self.assertEqual(after, replace(before, missing_refs=("fake-task:2",)))
        self.assertEqual(after.records[2]["challenged"]["summary"], MESSAGE["summary"])
        self.assertEqual(after.decisions[0]["approval_ref"], DECISION["approval_ref"])
        self.assertEqual(self.store.open_disputes()[0]["status"], "pending_controller")
        with self.assertRaisesRegex(IncompleteDiscussion, "Audit only"):
            self.store.load()
        with self.assertRaises(IncompleteDiscussion):
            self.store.post_controller("fake-next", 1, [RULING], expected=after.head)
        with self.assertRaises(IncompleteDiscussion):
            self.submit(head, [MESSAGE, *ISSUES])
        self.change("DELETE FROM team_discussion_payloads")
        self.assertEqual(self.store.audit().records, before.records)
        self.change("UPDATE team_discussion_audit SET audit_json='{}' WHERE seq=3")
        with self.assertRaises(IntegrityError):
            self.store.open_disputes()

    def test_tampering_stops_reads_writes_and_recreation_without_repairs(self):
        head = self.disputed()
        original = self.database.read_bytes()
        for sql in (
            "DELETE FROM team_discussion_audit WHERE seq=1",
            "DELETE FROM team_discussion_audit WHERE seq=4",
            "UPDATE team_discussion_audit SET seq=9 WHERE seq=2",
            "UPDATE team_discussion_audit SET audit_json=replace(audit_json,'測試需求','假改動') WHERE seq=1",
            "UPDATE team_discussion_audit SET record_sha256='bad' WHERE seq=2",
            "UPDATE team_discussion_payloads SET payload_json='{}' WHERE seq=2",
            "UPDATE team_discussion_payloads SET payload_json=x'ff' WHERE seq=2",
            "UPDATE team_discussion_payloads SET seq=9 WHERE seq=2",
            "UPDATE team_discussions SET roster_json='[]'",
            "UPDATE team_discussions SET card_sha256=replace(card_sha256,'c','a')",
            "DELETE FROM team_discussions",
            "DELETE FROM team_discussion_heads",
            "UPDATE team_discussion_heads SET seq=3",
            "UPDATE team_discussion_heads SET head_sha256='bad'",
            "UPDATE team_discussion_batches SET run_id='fake-replaced' WHERE first_seq=2",
            "UPDATE team_discussion_batches SET handoff_epoch=1 WHERE first_seq=1",
            "DELETE FROM team_discussion_batches WHERE first_seq=2",
            "DROP TABLE team_discussion_payloads",
        ):
            with self.subTest(sql=sql):
                self.database.write_bytes(original)
                self.change(sql)
                self.assert_blocked(head)

    def assert_blocked(self, head):
        damaged = self.database.read_bytes()
        for operation in (self.store.load, self.store.audit, self.store.create,
                          lambda: self.submit(head, [MESSAGE], "fake-new")):
            with self.assertRaisesRegex(IntegrityError, "Check"):
                operation()
        self.assertEqual(self.database.read_bytes(), damaged)

    def test_swapped_records_fail_even_if_payloads_move_with_them(self):
        head = self.submit(self.publish(), [MESSAGE, MESSAGE | dict(summary="另一筆測試")]).head
        with transaction(self.database) as db:
            for table in ("team_discussion_audit", "team_discussion_payloads"):
                for old, new in ((2, 9), (3, 2), (9, 3)):
                    db.execute(f"UPDATE {table} SET seq=? WHERE seq=?", (new, old))
        self.assert_blocked(head)

    def test_card_binding_and_empty_head_are_immutable(self):
        head = self.store.create()
        wrong = self.reopen(card="a" * 64)
        for operation in (wrong.load, wrong.audit, wrong.create,
                          lambda: wrong.post_controller("fake-lead", 0, [REQUEST], expected=head)):
            with self.assertRaisesRegex(IntegrityError, "card"):
                operation()
        self.change("DELETE FROM team_discussion_heads")
        self.assert_blocked(head)

    def test_clock_rollback_clamps_new_records_only(self):
        head = self.publish()
        prior = self.store.load().discussion.records
        self.now = (AT - timedelta(days=1)).astimezone(timezone(timedelta(hours=8)))
        receipt = self.submit(head, [MESSAGE, MESSAGE])
        self.now = AT + timedelta(microseconds=1)
        self.submit(receipt.head, [MESSAGE], "fake-next")
        records = self.store.load().discussion.records
        self.assertEqual(records[:1], prior)
        self.assertEqual([r.at for r in records], ["2026-01-01T01:02:03.000456+00:00"] * 3
                         + ["2026-01-01T01:02:03.000457+00:00"])

    def test_old_ledger_and_absent_task_are_read_only(self):
        before = self.database.read_bytes()
        modified = self.database.stat().st_mtime_ns
        self.assertIsNone(self.store.load())
        self.assertIsNone(self.store.audit())
        self.assertIsNone(self.store.open_disputes())
        self.assertEqual(self.database.read_bytes(), before)
        self.assertEqual(self.database.stat().st_mtime_ns, modified)
        self.publish()
        self.assertIsNone(self.reopen("fake-absent").load())
        with closing(connect_read_only(self.database)) as db:
            self.assertEqual(db.execute("SELECT value FROM schema_meta WHERE key='ledger_schema_version'")
                             .fetchone()[0], "4")

    def test_outer_rollback_includes_first_use_ddl_and_later_posts(self):
        before = self.database.read_bytes()
        with transaction(self.database) as db:
            head = self.store.create(db=db)
            self.store.post_controller("fake-lead", 0, [REQUEST], expected=head, db=db)
            self.assertIsNone(self.store.load())
            db.rollback()
        self.assertEqual(self.database.read_bytes(), before)
        head = self.publish()
        with transaction(self.database) as db:
            self.submit(head, [MESSAGE], db=db)
            db.rollback()
        self.assertEqual(self.store.load().head, head)
        self.submit(head, [MESSAGE])
        with closing(connect(self.database)) as db, self.assertRaisesRegex(DiscussionError, "open ledger"):
            self.store.create(db=db)

    def test_caught_mid_write_error_rolls_back_savepoint_and_hides_diagnostic(self):
        head = self.publish()
        with transaction(self.database) as db:
            db.execute("""CREATE TEMP TRIGGER synthetic_abort BEFORE INSERT ON team_discussion_audit
                          WHEN NEW.seq=3 BEGIN SELECT RAISE(ABORT, 'fake-sensitive-body'); END""")
            with self.assertRaises(IntegrityError) as caught:
                self.submit(head, [MESSAGE, MESSAGE], db=db)
            self.assertNotIn("fake-sensitive-body", str(caught.exception))
            self.assertTrue(db.in_transaction)
            self.assertEqual(db.execute("SELECT count(*) FROM team_discussion_audit").fetchone()[0], 1)
            db.execute("CREATE TABLE fake_outer_work (id INTEGER)")
        with closing(connect_read_only(self.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM fake_outer_work").fetchone()[0], 0)
        self.assertEqual(self.store.load().head, head)
        self.submit(head, [MESSAGE, MESSAGE])

    def test_replay_failure_stops_verified_chain_without_exposing_text(self):
        head = self.publish()
        with patch.object(Discussion, "replay", side_effect=DiscussionError("fake-sensitive-body")):
            with self.assertRaises(IntegrityError) as caught:
                self.store.load()
            self.assertNotIn("fake-sensitive-body", str(caught.exception))
            with self.assertRaises(IntegrityError):
                self.submit(head, [MESSAGE])
        self.assertEqual(self.store.load().head, head)

    def test_worker_request_frozen_before_clock_callback(self):
        head = self.publish()
        body = MESSAGE.copy()

        def clock():
            body["summary"] = "changed by fake callback"
            return AT

        store = TeamDiscussion(self.database, TASK, CARD, clock=clock)
        receipt = store.post_worker(WORKERS[0], RUN, [body], expected=head)
        self.assertEqual(self.store.load().discussion.records[-1].summary, MESSAGE["summary"])
        self.assertEqual(self.submit(head, [MESSAGE]), receipt)
        with self.assertRaises(RunConflict):
            self.submit(head, [body])

    def test_unreplayable_masked_body_never_commits(self):
        head = self.publish()
        # Masking the fixed-length fake prefix creates a new word boundary.
        body = MESSAGE | dict(summary="AKIA" + "X" * 16 + "bearer fake-example")
        with self.assertRaises(DiscussionError):
            self.submit(head, [MESSAGE, body])
        self.assertEqual(self.store.load().head, head)
        self.submit(head, [MESSAGE])
