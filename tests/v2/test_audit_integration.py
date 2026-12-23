"""Final decisions and live project checks on synthetic deliveries."""
import unittest

from mah import audit
import test_joint_review
from test_team_service import TeamCase


class JointAudit(unittest.TestCase):
    def test_applied_then_changed(self):
        case = test_joint_review.JointReviewTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        report = case.report()
        case.decide("apply", report)
        ids = (case.run_id, report["receipt"]["subject"]["worker_run_id"])
        for expected in ("applied", "changed"):
            for rid in ids:
                with self.subTest(expected=expected, run=rid):
                    result = audit.audit_run(case.f.manager.database, rid)
                    self.assertEqual(result["integrity"]["source"], expected)
            (case.f.repo / "ui.py").write_bytes(b"ui = 3\n")


class TeamAudit(TeamCase):
    def test_worker_points_to_final_decision(self):
        self.start()
        (self.controller / "main.txt").write_bytes(b"main")
        runs = [self.round(1, "worker-" + str(i), {name + ".txt": name})["run_id"]
                for i, name in enumerate(("one", "two"), 1)]
        rid = self.call("integrate")["run_id"]
        self.call("accept")
        report = self.call("report")
        self.call("reject", "--report-sha256", report["report_sha256"], "--decision-ref", "final:no",
                  "--reason", "不採納")
        for run in runs:
            result = audit.audit_run(self.ledger.database, run)
            self.assertEqual(result["integration"]["run_id"], rid)
            text = audit.format_audit(result)
            self.assertIn(rid, text)
            self.assertIn("REJECTED", text)
            self.assertNotIn("驗收 PENDING", text)
            self.assertNotIn("決定 pending", text)
