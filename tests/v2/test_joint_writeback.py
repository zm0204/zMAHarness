"""Time boundaries around the single joint decision and the first project write."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_joint_review
from mah import joint_service as joint, safe_apply
from mah.ledger import LedgerError


class JointWritebackTests(unittest.TestCase):
    def setUp(self):
        self.case = case = test_joint_review.JointReviewTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.f = case.f
        self.args = case.args

    def ready(self):
        report = self.case.report()
        self.expiry = datetime.fromisoformat(report["receipt"]["acceptance"]["expires_at"])
        self.f.now = self.expiry - timedelta(microseconds=1)
        self.report_hash = report["report_sha256"]

    def apply(self):
        return joint.apply(*self.args, decision_ref="final:once", reason="test approval",
                           report_sha256=self.report_hash)

    def recover(self):
        return joint.recover(self.f.manager, "review", self.f.storage)

    def assert_expired(self):
        status = joint.status(*self.args)
        self.assertEqual(status["next"], "expired_unapplied")
        self.assertIn("重新出卡", status["next_instruction"])
        result = status["applied"]
        self.assertEqual((result["phase"], result["started"], result["failure"]),
                         ("aborted", 0, "acceptance_expired"))
        self.assertEqual(self.recover(), result)
        self.assertEqual(self.case.history()[-1]["kind"], "decision")
        with self.assertRaises(LedgerError):
            joint.accept(*self.args)
        self.f.assert_source_untouched()

    def assert_applied_once(self, install):
        self.assertEqual(joint.status(*self.args)["next"], "done")
        self.assertEqual(self.recover()["phase"], "applied")
        self.assertEqual(install.call_count, 2)
        self.assertEqual((self.f.repo / "src/api.py").read_bytes(), b"api = 2\n")
        self.assertEqual((self.f.repo / "ui.py").read_bytes(), b"ui = 2\n")
        self.assertEqual(sum(e["kind"] == "decision" for e in self.case.history()), 1)

    def test_recover_after_decision_before_cache_save(self):
        self.ready()
        with patch.object(joint, "_save", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.apply()
        self.f.assert_source_untouched()
        self.assertEqual(joint.status(*self.args)["next"], "recover_apply")
        with (patch.object(safe_apply, "_install", wraps=safe_apply._install) as install,
              patch.object(joint.DeliveryService, "decide", side_effect=AssertionError("duplicate decision"))):
            result = self.recover()
            self.assertEqual(result["approval"]["report_sha256"], self.report_hash)
            self.assert_applied_once(install)

    def test_expiry_between_decision_and_preparation(self):
        self.ready()
        original = safe_apply.apply_accepted

        def expire(*args, **kwargs):
            self.f.now = self.expiry
            return original(*args, **kwargs)

        with patch.object(safe_apply, "apply_accepted", side_effect=expire), self.assertRaises(LedgerError):
            self.apply()
        self.assert_expired()

    def test_expired_recovery_closes_without_project_writes(self):
        self.ready()
        with (patch.object(safe_apply, "apply_accepted", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.apply()
        self.f.now = self.expiry
        with patch.object(safe_apply, "_install", side_effect=AssertionError("expired")):
            self.recover()
        self.assert_expired()

    def test_first_applying_checks_deadline_after_guard(self):
        self.ready()
        original = safe_apply._guard

        def expire(plan, source, count):
            original(plan, source, count)
            self.f.now = self.expiry

        with (patch.object(safe_apply, "_guard", side_effect=expire), self.assertRaises(LedgerError),
              patch.object(safe_apply, "_install", side_effect=AssertionError("expired"))):
            self.apply()
        self.assert_expired()

    def test_expiry_after_first_write_finishes_entire_plan(self):
        self.ready()
        original = safe_apply._install

        def expire(folder, plan, number):
            original(folder, plan, number)
            if number == 0:
                self.f.now = self.expiry

        with patch.object(safe_apply, "_install", side_effect=expire) as install:
            self.apply()
            self.assert_applied_once(install)

    def test_resume_interrupted_preparation_rechecks_source_and_rebuilds_backup(self):
        self.ready()
        with patch.object(safe_apply, "_guard", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.apply()
        self.f.assert_source_untouched()
        with patch.object(safe_apply, "_install", wraps=safe_apply._install) as install:
            self.recover()
            self.assert_applied_once(install)

    def test_recovery_never_overwrites_changed_source(self):
        self.ready()
        with (patch.object(safe_apply, "apply_accepted", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.apply()
        (self.f.repo / "ui.py").write_bytes(b"local change\n")
        with self.assertRaises(LedgerError):
            self.recover()
        self.assertEqual((self.f.repo / "ui.py").read_bytes(), b"local change\n")
        self.assertEqual((self.f.repo / "src/api.py").read_bytes(), b"api = 1\n")
        self.assertEqual(joint.status(*self.args)["next"], "writeback_stopped")

    def test_invalidated_delivery_closes_interrupted_preparation(self):
        self.check_invalidated("_guard")

    def test_invalidated_delivery_closes_before_preparation(self):
        self.check_invalidated("apply_accepted")

    def check_invalidated(self, interrupt_at):
        self.ready()
        with patch.object(safe_apply, interrupt_at, side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.apply()
        (self.f.repo / "ui.py").write_bytes(b"changed after approval\n")
        with self.assertRaises(LedgerError):
            self.case.service.verify(self.case.run_id)
        self.assertEqual(self.case.history()[-1]["kind"], "invalidated")
        with patch.object(safe_apply, "_install", side_effect=AssertionError("invalidated delivery")):
            result = self.recover()
            self.assertEqual((result["phase"], result["started"]), ("aborted", 0))
            self.assertEqual(self.recover(), result)
        self.assertEqual(joint.status(*self.args)["next"], "writeback_stopped")
        self.assertEqual((self.f.repo / "ui.py").read_bytes(), b"changed after approval\n")
        self.assertEqual((self.f.repo / "src/api.py").read_bytes(), b"api = 1\n")

    def test_legacy_decision_without_confirmation_needs_a_new_card(self):
        self.ready()
        with (patch.object(safe_apply, "apply_accepted", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.apply()
        with patch.object(safe_apply, "status", return_value=None):
            status = joint.status(*self.args)
            self.assertEqual(status["next"], "writeback_stopped")
            self.assertIn("重新出卡", status["next_instruction"])
            with self.assertRaisesRegex(LedgerError, "重新出卡"):
                self.recover()
        self.f.assert_source_untouched()

    def test_handoff_recovery_still_requires_current_lease(self):
        self.ready()
        command = self.case.command
        lease = json.loads(command("joint", "handoff", "--task-id", "review", "--controller", "alpha",
                                   "--to", "bravo", "--operation-id", "move-once"))["lease"]
        with (patch.object(safe_apply, "apply_accepted", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            command("joint", "apply", "--task-id", "review", "--controller", "bravo", "--lease", lease,
                    "--decision-ref", "final:once", "--reason", "test approval", "--report-sha256", self.report_hash)
        command("joint", "recover", "--task-id", "review", "--controller", "alpha", "--lease", lease, expect=10)
        self.f.assert_source_untouched()
        result = command("joint", "recover", "--task-id", "review", "--controller", "bravo", "--lease", lease)
        self.assertEqual(json.loads(result)["phase"], "applied")

    def test_worker_time_includes_delayed_collection_and_checks(self):
        card = self.case.prepare()
        self.case.approve(card)
        joint.dispatch_worker(*self.args, task=self.f.task, edits={"ui.py": "ui = 2\n"})
        self.f.now += timedelta(minutes=30)
        (Path(card["controller_workspace"]) / "src/api.py").write_bytes(b"api = 2\n")
        joint.accept_worker(*self.args)
        joint.integrate(*self.args)
        joint.accept(*self.args)
        report = joint.report(*self.args)
        self.assertEqual(report["receipt"]["summary"]["worker"]["duration_seconds"], 1800)
        self.assertIn("Worker 用時從啟動算到交付完成，包含等待收件與檢查的時間", report["text"])
