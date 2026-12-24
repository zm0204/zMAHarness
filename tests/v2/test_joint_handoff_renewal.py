"""Renew an already handed-off, sealed local candidate through the CLI."""
from contextlib import closing
from datetime import timedelta
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_joint_review
import test_joint_service
from mah import joint_handoff, joint_service as joint
from mah.db import connect_read_only
from mah.handoff_packet import HandoffError
from mah.ledger import LedgerError


class JointHandoffRenewalTests(unittest.TestCase):
    def setUp(self):
        self.case = test_joint_review.JointReviewTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.f = self.case.f
        self.args = self.case.args
        # Each fresh copy has distinct stdout as well as distinct log paths.
        check = test_joint_service.CHECK_BOTH + "; print(Path.cwd())"
        _, self.first = self.f.run_to_report(self.f.prepare(task_id="review", check=check))
        self.lease = self.call("handoff", "--controller", "alpha", "--to", "bravo",
                               "--operation-id", "move-1")["lease"]
        self.owner = ("--controller", "bravo", "--lease", self.lease)
        self.decision = ("--decision-ref", "final:adopt", "--reason", "使用者採納並套用")

    def call(self, action, *args, expect=0):
        text = self.case.command("joint", action, "--task-id", "review", *args, expect=expect)
        return json.loads(text) if text else None

    def charges(self):
        with closing(connect_read_only(self.f.manager.database)) as db:
            return [tuple(row) for row in db.execute(
                "SELECT card_id, grant_id, used_dispatches, run_id FROM cards LEFT JOIN grants USING(card_id) "
                "LEFT JOIN runs USING(grant_id) ORDER BY card_id")]

    def test_expired_after_handoff_requires_accept_then_new_pinned_report(self):
        before = self.charges()
        old = ("--report-sha256", self.first["report_sha256"])
        self.assertEqual(self.call("report", *self.owner)["report_sha256"], old[1])
        with self.assertRaises(SystemExit) as missing_sha:
            self.call("apply", *self.owner, *self.decision)
        self.assertEqual(missing_sha.exception.code, 2)
        self.f.now += timedelta(minutes=30)
        for command in ("takeover", "status"):
            result = self.call(command, *self.owner)
            self.assertEqual(result["next"], "accept")
            self.assertTrue(result["integration"]["acceptance_expired"])
            self.assertIsNone(result["integration"]["report_sha256"])
        self.call("report", *self.owner, expect=10)
        self.call("apply", *self.owner, *self.decision, *old, expect=10)
        self.call("accept", "--controller", "alpha", "--lease", self.lease, expect=10)
        self.f.assert_source_untouched()
        self.assertEqual(self.call("accept", *self.owner)["tests"][0]["status"], "passed")
        self.assertEqual(self.call("takeover", *self.owner)["next"], "report")
        second = self.call("report", *self.owner)
        self.assertNotEqual(second["report_sha256"], old[1])
        sent = self.call("handoff", *self.owner, "--to", "charlie", "--operation-id", "move-2")
        successor = ("--controller", "charlie", "--lease", sent["lease"])
        latest = ("--report-sha256", second["report_sha256"])
        reread = self.call("report", *successor)
        for key in ("report_sha256", "text", "patch_path", "changes", "blockers", "next"):
            self.assertEqual(reread[key], second[key])
        self.assertIn("--controller charlie", reread["next_step"])
        self.assertIn(sent["lease"], reread["next_step"])
        self.call("apply", *self.owner, *self.decision, *latest, expect=10)
        self.call("apply", *successor, *self.decision, *old, expect=10)
        self.f.assert_source_untouched()
        self.call("apply", *successor, *self.decision, *latest)
        self.assertEqual(self.call("takeover", *successor)["next"], "done")
        self.assertEqual((self.f.repo / "ui.py").read_bytes(), b"ui = 2\n")
        self.assertEqual(self.charges(), before)

    def test_expired_grant_and_acceptance_allow_only_local_renewal_and_new_hash(self):
        before = self.charges()
        self.f.now += timedelta(hours=6)
        old = ("--report-sha256", self.first["report_sha256"])
        with patch.object(self.f.ledger, "check_and_reserve", side_effect=AssertionError("Extra Run")):
            current = self.call("takeover", *self.owner)
            self.assertLess(current["grant"]["scope"]["expires_at"], self.f.now.timestamp())
            self.assertTrue(current["integration"]["acceptance_expired"])
            self.assertEqual(current["next"], "accept")
            self.assertFalse(current["requires_user_approval"])
            self.assertTrue(self.call("takeover", *self.owner, "--intent", "retry")["requires_user_approval"])
            self.call("apply", *self.owner, *self.decision, *old, expect=10)
            self.call("report", *self.owner, expect=10)
            self.call("integrate", *self.owner, expect=10)
            self.call("accept", "--controller", "alpha", "--lease", self.lease, expect=10)
            with patch.object(joint, "_run_tests", wraps=joint._run_tests) as execute:
                self.call("accept", *self.owner)
                execute.assert_called_once()
            self.assertEqual(self.call("takeover", *self.owner)["next"], "report")
            new = self.call("report", *self.owner)
            self.assertNotEqual(new["report_sha256"], old[1])
            self.assertEqual(self.call("takeover", *self.owner)["next"], "await_user_decision")
            self.call("apply", *self.owner, *self.decision, *old, expect=10)
            with self.assertRaises(SystemExit) as missing_sha:
                self.call("apply", *self.owner, *self.decision)
            self.assertEqual(missing_sha.exception.code, 2)
            self.f.assert_source_untouched()
            self.call("apply", *self.owner, *self.decision, "--report-sha256", new["report_sha256"])
        self.assertEqual(self.charges(), before)
        self.assertEqual((self.f.repo / "ui.py").read_bytes(), b"ui = 2\n")

    def test_expired_grant_does_not_allow_renewal_after_source_change(self):
        self.f.now += timedelta(hours=6)
        (self.f.repo / "ui.py").write_bytes(b"author changed this\n")
        with patch.object(joint, "_run_tests", side_effect=AssertionError("Stale candidate")):
            self.assertNotEqual(self.call("takeover", *self.owner)["next"], "accept")
            self.call("accept", *self.owner, expect=10)
            self.call("apply", *self.owner, *self.decision, "--report-sha256", self.first["report_sha256"], expect=10)
        self.assertEqual((self.f.repo / "ui.py").read_bytes(), b"author changed this\n")

    def test_changed_candidate_or_plan_stops_both_renewal_paths(self):
        self.f.now += timedelta(hours=6)
        state = joint._load(self.f.storage, "review")
        scope = joint._scope

        def changed_plan(manager, card_id):
            result = scope(manager, card_id)
            if card_id == state["card_id"]:
                result["joint_task"]["integration_acceptance_plan"][0]["argv"][-1] = "pass"
            return result

        def stopped():
            with patch.object(joint, "_run_tests", side_effect=AssertionError("Changed evidence")):
                with self.assertRaises((HandoffError, LedgerError)):
                    joint_handoff.takeover(*self.args, controller="bravo", lease=self.lease)
                with self.assertRaises(LedgerError):
                    joint.accept(*self.args)
                self.f.assert_source_untouched()

        with patch.object(joint, "_scope", side_effect=changed_plan):
            stopped()
        integrated = scope(self.f.manager, state["integration_card_id"])["joint_task"]
        (Path(integrated["integrated_review_path"]) / "candidate" / "ui.py").write_bytes(b"changed\n")
        stopped()

    def test_interruption_after_renewal_resumes_at_report(self):
        self.f.now += timedelta(minutes=31)
        with patch.object(joint, "_save", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.call("accept", *self.owner)
        with patch.object(joint, "_run_tests", side_effect=AssertionError("Duplicate acceptance")):
            self.assertEqual(self.call("takeover", *self.owner)["next"], "report")
            renewed = self.call("report", *self.owner)
            self.assertNotEqual(renewed["report_sha256"], self.first["report_sha256"])
            self.assertEqual(self.call("report", *self.owner), renewed)

    def test_tampered_report_expiry_cannot_extend_handoff(self):
        state = joint._load(self.f.storage, "review")
        state["report_expires_at"] = "2099-01-01T00:00:00+00:00"
        joint._save(self.f.storage, "review", state)
        with self.assertRaises(HandoffError):
            joint_handoff.takeover(*self.args, controller="bravo", lease=self.lease)
        self.f.assert_source_untouched()
