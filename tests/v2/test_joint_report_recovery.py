"""Read back a published report after an interrupted cache update, using only the current lease."""
from datetime import timedelta
from pathlib import Path
import unittest
from unittest.mock import patch

import test_joint_handoff_renewal
from mah import joint_handoff, joint_service as joint
from mah.handoff_packet import HandoffError
from mah.ledger import LedgerError


class JointReportRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.case = c = test_joint_handoff_renewal.JointHandoffRenewalTests()
        self.addCleanup(c.doCleanups)
        c.setUp()
        self.f = c.f
        self.before = c.charges()
        self.f.now += timedelta(hours=6)
        c.call("accept", *c.owner)
        self.state = joint._load(self.f.storage, "review")
        with patch.object(joint, "_save", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            c.call("report", *c.owner)
        self.run_id = self.state["integration_run_id"]
        self.journal = c.case.service.journal
        self.pin = self.journal.latest_joint_report(self.run_id)
        self.digest = self.pin["report_sha256"]
        self.assertNotEqual(self.digest, c.first["report_sha256"])
        self.assertNotIn("report_sha256", self.state)
        self.assert_not_restored()

    def assert_not_restored(self):
        self.assertEqual(joint._load(self.f.storage, "review"), self.state)
        self.assertEqual(self.case.charges(), self.before)

    def test_successor_restores_latest_pinned_report_without_republishing(self):
        c = self.case
        c.call("takeover", "--controller", "alpha", "--lease", c.lease, expect=10)
        c.call("takeover", "--controller", "bravo", "--lease", "0.invalid", expect=10)
        self.assert_not_restored()
        discovery = c.call("takeover", "--controller", "bravo")
        self.assertEqual((discovery["lease"], discovery["next"]), (c.lease, "report"))
        self.assert_not_restored()
        with patch.object(joint, "_run_tests", side_effect=AssertionError("Duplicate acceptance")), \
                patch.object(joint, "report", side_effect=AssertionError("Duplicate report")):
            result = c.call("takeover", *c.owner)
            self.assertEqual(result["next"], "await_user_decision")
            self.assertEqual(result["integration"]["report_sha256"], self.digest)
            self.assertEqual(c.call("report", *c.owner)["report_sha256"], self.digest)
            c.call("apply", *c.owner, *c.decision, "--report-sha256", c.first["report_sha256"], expect=10)
        cached = joint._load(self.f.storage, "review")
        self.assertEqual(cached["report_sha256"], self.digest)
        self.assertEqual(cached["report_acceptance_sha256"], self.pin["acceptance_sha256"])
        self.assertEqual(cached["report_expires_at"], result["integration"]["acceptance_expires_at"])
        self.assertEqual(self.journal.latest_joint_report(self.run_id), self.pin)
        self.assertEqual(c.charges(), self.before)
        self.f.assert_source_untouched()

    def test_inconsistent_pin_cannot_pass_as_previous_acceptance(self):
        c = self.case
        first = joint._report(self.f.manager, self.state | {"report_sha256": c.first["report_sha256"]})
        previous = first["receipt"]["acceptance"]["verification_receipt_sha256"]
        mixed = self.pin | {"verification_receipt_sha256": previous}
        with patch.object(type(self.journal), "latest_joint_report", return_value=mixed):
            c.call("takeover", *c.owner, expect=10)
            c.call("report", *c.owner, expect=10)
        self.assert_not_restored()
        self.assertEqual(self.journal.latest_joint_report(self.run_id), self.pin)

    def test_cache_repair_stops_on_unverified_report_source_plan_or_candidate(self):
        c = self.case
        scope = joint._scope
        joint_task = scope(self.f.manager, self.state["integration_card_id"])["joint_task"]
        reports = self.f.manager.root / self.run_id / "joint"

        def stopped():
            with self.assertRaises((HandoffError, LedgerError)):
                joint_handoff.takeover(*c.args, controller="bravo", lease=c.lease)
            self.assert_not_restored()

        def wrong_plan(manager, card_id):
            current = scope(manager, card_id)
            if card_id == self.state["card_id"]:
                current["joint_task"]["integration_acceptance_plan"][0]["argv"][-1] = "pass"
            return current

        with patch.object(joint, "_scope", side_effect=wrong_plan):
            stopped()
        for field in ("acceptance_sha256", "verification_receipt_sha256"):
            with self.subTest(pin=field), patch.object(type(self.journal), "latest_joint_report",
                                                      return_value=self.pin | {field: "0" * 64}):
                stopped()
        earlier = reports / (c.first["report_sha256"] + ".json")
        for path, replacement in ((reports / (self.digest + ".json"), earlier.read_bytes()),
                                  (self.f.repo / "ui.py", b"author edit\n"),
                                  (Path(joint_task["integrated_review_path"]) / "candidate/ui.py", b"changed\n")):
            with self.subTest(path=path.name):
                original = path.read_bytes()
                try:
                    path.write_bytes(replacement)
                    stopped()
                finally:
                    path.write_bytes(original)
        with patch.object(joint, "report", side_effect=AssertionError("Duplicate report")):
            self.assertEqual(c.call("report", *c.owner)["report_sha256"], self.digest)
        self.assertEqual(joint._load(self.f.storage, "review")["report_sha256"], self.digest)
        self.f.assert_source_untouched()


if __name__ == "__main__":
    unittest.main()
