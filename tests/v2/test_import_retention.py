"""Retention across real local ledgers, synthetic imports and offline workers."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import sys
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import DEFAULT, patch

from mah import collaboration, external_store, import_context, safe_apply, task_cleanup, team_service
from mah.cleanup import cleanup
from mah.config import load_config
from mah.db import transaction
from mah.ledger import GrantLedger, LedgerError
from mah.run_manager import RunManager
from test_import_context import ImportContextCase, NOTE, OLD
from test_team_dev_tests import DevelopmentCase, ONE


class RetentionCase(ImportContextCase):
    def clean_at(self, ref, instant):
        self.clock.return_value = instant
        return json.loads(self.cli("import", "cleanup", ref[:32], "--task-finished-at", OLD, "--apply"))

    def tasks(self, apply=False):
        with patch.object(self.ledger, "clock", return_value=self.now + timedelta(days=400)):
            return cleanup(self.manager, load_config(self.config), apply=apply)["tasks"]

    def boundary(self, ref, stage, *, retire_first=False):
        entry = next(r for r in self.tasks() if r["task_id"] == "sample")
        self.assertEqual((entry["action"], entry.get("stage")), ("delete", stage), entry)
        end = datetime.fromisoformat(entry["last_event_at"])
        if retire_first:
            self.assertEqual(self.tasks(True)[0]["action"], "deleted")
            self.assertIn(NOTE, self.cli("import", "export", ref[:32]))
            self.assertIn("原文仍保留", self.call("report")["reference_text"])
        for days in (29, 30):
            self.assertFalse(self.clean_at(ref, end + timedelta(days=days))["removed"])
        self.assertTrue(self.clean_at(ref, end + timedelta(days=30, microseconds=1))["removed"])
        if not retire_first:
            self.assertEqual(self.tasks(True)[0]["action"], "deleted")

    def integrated(self):
        ref = self.review()
        card = self.propose(ref)
        self.approve(card)
        (Path(card["controller_workspace"]) / "main.txt").write_bytes(b"new")
        self.round(1, ONE, {"one.txt": "one"})
        self.round(1, "worker-2", {"two.txt": "two"})
        self.rid = self.call("integrate")["run_id"]
        return ref

    def reported(self):
        ref = self.integrated()
        self.call("accept")
        self.report = self.call("report")
        self.decision = ("--decision-ref", "final:review", "--reason", "reviewed",
                         "--report-sha256", self.report["report_sha256"])
        self.assertFalse(self.cleanup(ref, 400)["removed"])
        return ref

    def check_archive(self, ref):
        report = self.call("report")
        self.assertEqual(report["text"], self.report["text"])
        self.assertEqual(report["report_sha256"], self.report["report_sha256"])
        for view in (report, self.call("status"), self.manager.status(self.rid)):
            self.assertEqual(view["cleanup"], "cleaned")
            self.assertIn("原文已清理", view["reference_text"])
            pin, = view["imports"]["reviews"]
            self.assertEqual(pin["provider"], "manual")
            self.assertEqual(pin["context_sha256"], ref[33:])
            self.assertEqual(sum(pin["categories"].values()), pin["count"])
            self.assertGreater(pin["count"], 0)
        audit = self.cli("audit", self.rid)
        self.assertIn(ref[33:], audit)
        self.assertIn("原文已清理", audit)
        self.assert_private()
        self.assertNotIn(NOTE.encode(), self.db.read_bytes())


class RetentionTests(RetentionCase):
    def test_apply_then_retire_task_before_review(self):
        ref = self.reported()
        self.call("apply", *self.decision)
        self.boundary(ref, "completed", retire_first=True)
        self.check_archive(ref)

    def test_reject_then_retire_review_before_task(self):
        ref = self.reported()
        self.call("reject", *self.decision)
        self.boundary(ref, "rejected")
        self.check_archive(ref)

    def test_recovery_protects_until_rollback(self):
        ref = self.reported()
        with (patch.object(safe_apply, "_install", wraps=safe_apply._install, side_effect=[DEFAULT, KeyboardInterrupt]),
              patch.object(safe_apply, "_rollback", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt)):
            self.call("apply", *self.decision)
        self.assertFalse(self.cleanup(ref, 400)["removed"])
        self.assertEqual(self.call("recover")["stage"], "rolled_back")
        self.boundary(ref, "rolled_back")
        self.check_archive(ref)

    def test_failed_acceptance_window(self):
        flag = self.root / "fail"
        check = f"from pathlib import Path; assert not Path({str(flag)!r}).exists()"
        self.plan = self.json_file([dict(test_id="smoke", argv=[sys.executable, "-I", "-B", "-c", check])])
        ref = self.integrated()
        flag.touch()
        self.call("accept", code=30)
        self.boundary(ref, "acceptance_failed")

    def test_failed_round_window(self):
        ref = self.review()
        self.approve(self.propose(ref))
        writer = collaboration._run_offline_writer

        def fail(*args, **kwargs):
            return writer(*args, **(kwargs | dict(scenario="failed")))

        with patch.object(collaboration, "_run_offline_writer", fail):
            self.dispatch(1, ONE, {}, code=30)
        self.boundary(ref, "round_failed")

    def test_expired_window(self):
        ref = self.review()
        grant = self.approve(self.propose(ref))
        expires = datetime.fromisoformat(self.ledger.get_grant(grant)["expires_at"])
        self.assertEqual(self.tasks()[0]["last_event_at"], expires.isoformat(timespec="microseconds"))
        self.boundary(ref, "expired")

    def test_closed_window(self):
        ref = self.review()
        grant = self.approve(self.propose(ref))
        self.ledger.close(grant)
        self.boundary(ref, "closed")

    def test_superseded_window(self):
        ref = self.review()
        self.approve(self.propose(ref))
        self.approve(self.propose(task_id="successor"))
        self.boundary(ref, "superseded")

    def test_shared_review_waits_for_running_task_and_latest_event(self):
        ref = self.review()
        self.approve(self.propose(ref, task_id="previous"))
        self.approve(self.propose(ref))
        release = RunManager.mark_write_releasing
        seen = []

        def during(manager, rid, owner):
            release(manager, rid, owner)
            self.assertEqual(manager.ledger.get_run(rid)["state"], "RUNNING")
            seen.append(self.cleanup(ref, 400)["removed"])

        with patch.object(RunManager, "mark_write_releasing", during):
            self.round(1, ONE, {"one.txt": "working"})
        self.assertEqual(seen, [False])
        old, latest = self.tasks()
        self.assertEqual((old["stage"], latest["stage"]), ("superseded", "expired"))
        self.assertLess(old["last_event_at"], latest["last_event_at"])
        instant = datetime.fromisoformat(old["last_event_at"]) + timedelta(days=30, seconds=1)
        self.assertFalse(self.clean_at(ref, instant)["removed"])
        self.boundary(ref, "expired")

    def test_unapproved_card_expires_only_for_imports(self):
        ref = self.review()
        card = self.propose(ref)
        self.ledger = GrantLedger(self.state / "ledger.sqlite3")
        self.manager = RunManager(self.ledger)
        start = datetime.fromisoformat(self.ledger.get_card(card["card_id"])["created_at"])
        for days in (29, 30):
            self.assertFalse(self.clean_at(ref, start + timedelta(days=days))["removed"])
        self.assertTrue(self.clean_at(ref, start + timedelta(days=30, microseconds=1))["removed"])
        self.assertEqual(self.tasks(True)[0]["reason"], "approval_pending_or_end_unknown")
        shown = self.cli("card", "show", card["card_id"])
        for label in ("manual", ref[33:], "原文已清理"):
            self.assertIn(label, shown)
        with self.assertRaisesRegex(LedgerError, "原文已清理.*重新出卡"):
            self.approve(card)
        self.assertEqual(self.ledger.get_card(card["card_id"])["status"], "PROPOSED")

    def test_rejected_proposal_and_damaged_retirement(self):
        ref = self.review()
        card = self.propose(ref, team=False)
        self.ledger = GrantLedger(self.state / "ledger.sqlite3")
        self.manager = RunManager(self.ledger)
        with patch.object(self.ledger, "clock", return_value=self.now + timedelta(days=12)):
            self.ledger.reject_card(card["card_id"])
        self.assertFalse(self.cleanup(ref, 40)["removed"])
        self.assertEqual(self.tasks(True)[0]["action"], "deleted")
        with transaction(self.manager.database) as db:
            db.execute("UPDATE task_retirements SET receipt=receipt||' '")
        self.assertFalse(self.cleanup(ref, 400)["removed"])

    def test_old_proposal_approval_cannot_race_review_deletion(self):
        ref = self.review()
        card = self.propose(ref)
        day = self.now + timedelta(days=40)
        ledger = GrantLedger(self.state / "ledger.sqlite3", clock=lambda: day)
        resolve = import_context.resolve
        seen = []

        def while_approving(*args, **kwargs):
            text = resolve(*args, **kwargs)
            # The approval has checked the text but has not committed its Grant yet.
            seen.append(self.clean_at(ref, day)["removed"])
            return text

        with patch.object(import_context, "resolve", while_approving):
            ledger.approve(card["card_id"], card["card_sha256"], via="codex_prompt")
        self.assertEqual(seen, [False])
        self.assertFalse(self.clean_at(ref, day)["removed"])
        self.assertIn(NOTE, self.cli("import", "export", ref[:32]))

    def test_interrupted_cleanup_uses_pinned_last_event(self):
        ref = self.review()
        grant = self.approve(self.propose(ref))
        self.ledger.close(grant)
        end = datetime.fromisoformat(self.tasks()[0]["last_event_at"])
        with patch.object(task_cleanup, "remove_tree", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.tasks(True)
        self.assertEqual(self.call("status")["cleanup"], "pending")
        with patch.object(task_cleanup, "_assess", side_effect=AssertionError("must use retirement")):
            self.assertFalse(self.clean_at(ref, end + timedelta(days=30))["removed"])
            self.assertTrue(self.clean_at(ref, end + timedelta(days=30, microseconds=1))["removed"])
        self.assertEqual(self.tasks(True)[0]["action"], "deleted")
        self.assertIn("原文已清理", self.call("status")["reference_text"])

    def test_concurrent_issue_and_cleanup_keeps_every_new_link(self):
        ref = self.review()
        self.propose(ref, task_id="first")
        self.clock.return_value = self.now + timedelta(days=400)
        args = SimpleNamespace(review_id=ref[:32], action="cleanup", task_finished_at=OLD, apply=True)
        resolve, hold = import_context.resolve, import_context.cleanup_hold

        def issue(*a, **kw):
            if kw.get("link"):
                barrier.wait(timeout=10)  # ledger writer
            return resolve(*a, **kw)

        def sweep(*a, **kw):
            barrier.wait(timeout=10)  # review writer
            return hold(*a, **kw)

        with (ThreadPoolExecutor(1) as pool, patch.object(import_context, "resolve", issue),
              patch.object(import_context, "cleanup_hold", sweep)):
            for n in range(5):
                barrier = Barrier(2)
                future = pool.submit(external_store.review_command, self.state, args, mode="codex_prompt")
                card = self.propose(ref, task_id=f"overlap{n}")
                self.assertFalse(future.result(timeout=3)["removed"])
                with closing(sqlite3.connect(self.db)) as db:
                    link = db.execute("SELECT card_sha256 FROM review_links WHERE review_id=? AND card_id=?",
                                      (ref[:32], card["card_id"])).fetchone()
                    self.assertEqual(link, (card["card_sha256"],))
        self.assertTrue(self.cleanup(ref, 400)["removed"])


class FeedbackTests(ImportContextCase, DevelopmentCase):
    def test_import_and_truncated_feedback_resume_identical_input(self):
        self.task.write_bytes(b"x" * 17500)
        ref = self.review()
        card = self.propose(ref)
        self.approve(card)
        self.output, self.code = b"a" * 16000 + b"failure-tail", 10
        self.round(1, ONE, {"one.txt": "first"})
        self.code, self.output = 0, b""
        before = []

        def interrupt(manager, child, task, edits, **kwargs):
            joint = child["card"]["delivery_scope"]["joint_task"]
            self.assertNotIn("dev_feedback", joint)
            before.append(import_context.worker_task(manager.database, joint, task))
            raise KeyboardInterrupt

        args = (2, ONE, {"one.txt": "second"})
        with patch.object(team_service, "_run_fake", interrupt), self.assertRaises(KeyboardInterrupt):
            self.dispatch(*args)
        self.publish(dict(kind="contract", summary="late", detail="later message"), "later")
        self.round(*args)
        self.assertEqual(before, [self.inputs[-1].encode()])
        self.assertEqual(len(before[0]), 32768)
        for token in ("輸出截短", "failure-tail", card["reference_text"]):
            self.assertIn(token, self.inputs[-1])
        for table, column in (("cards", "content_json"), ("grants", "dispatch_scope_json")):
            self.assertFalse(self.query(f"SELECT 1 FROM {table} WHERE {column} LIKE '%failure-tail%'"))
        self.assert_private()
