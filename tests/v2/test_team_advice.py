import unittest

from mah import audit, joint_report, team_service
from test_team_dev_tests import DevelopmentCase, ONE, TWO


class AdviceTests(DevelopmentCase):
    def test_advice_only(self):
        self.workers[0]["max_rounds"] = 3
        self.start()
        self.round(1, TWO, {"two.txt": "peer"})
        (self.controller / "main.txt").write_bytes(b"main")
        self.code = 1
        failed = self.round(1, ONE, {"one.txt": "a"})
        self.assertIn("status", failed["next_step"])
        self.assertIn("--round 2", failed["message"])
        self.code = 0
        passed = self.round(2, ONE, {"one.txt": "b"})
        self.assertIn("integrate", passed["next_step"])
        self.assertIn("程式", passed["message"])
        self.code = 1
        last = self.round(3, ONE, {"one.txt": "c"})
        self.assertIn("用完", last["message"])
        self.assertIn("status", last["next_step"])
        self.assertEqual(self.call("integrate")["gate"], "ready")

    def test_times_and_applied_source(self):
        self.start()
        first = self.round(1, ONE, {"one.txt": "first"})
        status = self.call("status")
        for tests in (first["dev_tests"], status["workers"][ONE]["dev_tests"]):
            self.assertGreaterEqual(tests[0]["duration_seconds"], 0)
        self.integrate()
        self.call("accept")
        report = self.call("report")
        self.assertIn("不含主控收件和自測", report["text"])
        self.call("apply", "--report-sha256", report["report_sha256"], "--decision-ref", "final:yes", "--reason", "同意")
        for run in (first["run_id"], self.call("status")["integration_run_id"]):
            self.assertEqual(audit.audit_run(self.ledger.database, run)["integrity"]["source"], "applied")
        (self.repo / "one.txt").write_bytes(b"first!")
        self.assertEqual(audit.audit_run(self.ledger.database, run)["integrity"]["source"], "changed")


class DisplayTests(unittest.TestCase):
    def test_cost(self):
        row = dict(duration_seconds=2, total_tokens=4, cost_usd=0.1 + 0.2)
        self.assertIn("0.30000000000000004 美元", joint_report._usage(row))
        self.assertIn("0.3 美元", joint_report._usage(row, compact=True))

    def test_latest(self):
        runs = [dict(participant=ONE, kind="round", run_id=str(i), round=i, state="SUCCEEDED") for i in range(1, 4)]
        discussion = dict(unprocessed=[], processed={str(i): dict(review_statement=True) for i in range(1, 4)})
        view = team_service._approved_status(dict(card_text="", card_id="a"), dict(stage="developing"), runs, discussion)
        self.assertTrue(view["review_reminder"].endswith("3"))
        self.assertNotIn("1", view["review_reminder"])
