"""Exercise the published summary format and replay a pre-measurement report."""
import json
from pathlib import Path
import unittest

import test_joint_report
import test_joint_review
from mah import joint_report as jr, joint_service as joint


GUIDE = Path(__file__).resolve().parents[2] / ".agents/skills/zmaharness/references/joint.md"


class JointSummaryTests(unittest.TestCase):
    def test_guide_example_works_as_summary_file(self):
        case = test_joint_review.JointReviewTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.integrate()
        joint.accept(*case.args)
        section = GUIDE.read_text(encoding="utf-8").split("## 摘要檔範例", 1)[1]
        raw = section.split("```json\n", 1)[1].split("```", 1)[0]
        path = case.f.root / "summary.json"
        path.write_bytes(raw.encode("utf-8"))
        args = ("joint", "report", "--task-id", "review", "--summary-file", path)
        report = json.loads(case.command(*args))
        self.assertEqual(report["blockers"], [])
        self.assertIn(json.loads(raw)["goal"], report["text"])
        self.assertIn("preview 通過", report["text"])
        self.assertIn("未知項目　未知", report["text"])
        for invalid in (b"null", b"{}", b"[]", json.dumps(json.loads(raw) | {"controller": "text"}).encode()):
            with self.subTest(invalid=invalid):
                path.write_bytes(invalid)
                case.command(*args, expect=2)
                self.assertEqual(case.service.journal.latest_joint_report(case.run_id)["report_sha256"],
                                 report["report_sha256"])

    def test_summary_errors_identify_field_and_expected_value(self):
        row = test_joint_report.example()["summary"]
        part = row["controller"]
        test = part["self_tests"][0]
        required = {k: v for k, v in row.items() if k != "controller"}
        cases = [
            ([], "summary", "JSON 物件"),
            (required, "summary.controller", "必填"),
            (row | {"worker": "text"}, "summary.worker", "JSON 物件"),
            (row | {"goal": "a\nb"}, "summary.goal", "單行字串"),
            (row | {"risks": [1]}, "summary.risks[0]", "單行字串"),
            (row | {"integration": {"total_tokens": False}}, "summary.integration.total_tokens", "非負整數"),
            (row | {"worker": part | {"changes": []}}, "summary.worker.changes", "至少含一項"),
            (row | {"worker": part | {"extra": 1}}, "summary.worker.extra", "goal, changes, self_tests"),
            (row | {"worker": part | {"self_tests": None}}, "summary.worker.self_tests", "清單"),
        ]
        for invalid, key, expected in (
            ({"status": "passed"}, "test_id", "必填"),
            (test | {"name": "one"}, "name", "test_id, status"),
            (test | {"test_id": ""}, "test_id", "單行字串"),
            (test | {"status": "ok"}, "status", "passed, failed, skipped, error, timed_out, unknown"),
            (test | {"status": []}, "status", "passed, failed, skipped, error, timed_out, unknown"),
        ):
            bad = row | {"controller": part | {"self_tests": [test, invalid]}}
            cases.append((bad, f"summary.controller.self_tests[1].{key}", expected))
        for value, field, expected in cases:
            with self.subTest(field=field):
                with self.assertRaises(jr.ReportError) as caught:
                    joint._measured_summary(None, None, None, None, value)
                self.assertIn(field, str(caught.exception))
                self.assertIn(expected, str(caught.exception))

    def test_documented_statuses_and_empty_lists(self):
        data = test_joint_report.example()
        summary = data["summary"]
        summary.update(risks=None, objections=[], unknowns=None)
        statuses = ("passed", "failed", "skipped", "error", "timed_out", "unknown")
        summary["worker"]["self_tests"] = [dict(test_id=s, status=s) for s in statuses]
        summary["controller"]["self_tests"] = []
        receipt = jr.verify_report(jr.build_report(**data))
        self.assertEqual(receipt["summary"]["worker"]["self_tests"], summary["worker"]["self_tests"])
        guide = GUIDE.read_text(encoding="utf-8")
        for status in statuses:
            self.assertIn(f"`{status}`", guide)

    def test_legacy_report_rebuilds_byte_for_byte(self):
        # Pin the entire canonical document, including the original UTF-8 text and receipt.
        report = jr._legacy_report(jr.build_report(**test_joint_report.legacy_example()))
        self.assertEqual(jr.digest(report), "fb97dfa6165e0c1d55b28147b4807bf074c32219da61df8a6583a54bc36e498b")
        self.assertEqual(jr.verify_report(report), report["receipt"])
