"""Report notices are bound to the receipt, including during team writeback."""
from copy import deepcopy
from hashlib import sha256
import unittest
from unittest.mock import patch

import test_joint_review
import test_team_delivery
from mah import joint_report as jr


NOTICE = "測試在你的電腦上執行，沒有隔離"


def legacy_publication(name):
    # Only the initial publication uses the old format. The journal's own
    # verification and all subsequent rebuilds must run the current code.
    build = getattr(jr, name)
    first = True

    def publish(**kwargs):
        nonlocal first
        doc = build(**kwargs)
        if first:
            first = False
            return jr._legacy_report(doc)
        return doc

    return patch.object(jr, name, publish)


class ReportNoticeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Fixture(test_team_delivery.TeamDeliveryTests):
            pass

        cls.fixture = Fixture
        cls.addClassCleanup(Fixture.doClassCleanups)
        Fixture.setUpClass()

    def single(self):
        case = test_joint_review.JointReviewTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def team(self):
        case = self.fixture()
        self.addCleanup(case.doCleanups)
        return case

    def check_notice(self, doc):
        self.assertIn(f"【獨立驗收】\n{NOTICE}\n計畫　", doc["text"])
        self.assertEqual(doc["text"].count(NOTICE), 1)
        self.assertEqual(jr.verify_report(doc)["acceptance_execution"], "local_unisolated")
        for change in ("remove", "replace", "mode", "null"):
            with self.subTest(change=change):
                altered = deepcopy(doc)
                receipt = altered["receipt"]
                if change in ("remove", "replace"):
                    altered["text"] = altered["text"].replace(
                        NOTICE + "\n", "" if change == "remove" else "驗收已隔離\n")
                    receipt["text_sha256"] = sha256(altered["text"].encode()).hexdigest()
                else:
                    receipt["acceptance_execution"] = "isolated" if change == "mode" else None
                altered["report_sha256"] = jr.digest(receipt)
                with self.assertRaises(jr.ReportError):
                    jr.verify_report(altered)

    def test_joint_notice_and_tampering(self):
        self.check_notice(self.single().report())

    def test_team_notice_and_tampering(self):
        self.check_notice(self.team().ready())

    def check_legacy(self, case, doc):
        self.assertNotIn(NOTICE, doc["text"])
        self.assertNotIn("acceptance_execution", jr.verify_report(doc))
        pin = case.service.journal.latest_joint_report(case.run_id)
        self.assertEqual(pin["report_sha256"], doc["report_sha256"])

    def test_legacy_joint_pin_verifies_and_applies(self):
        case = self.single()
        with legacy_publication("build_report"):
            doc = case.report()
        self.check_legacy(case, doc)
        case.decide("apply", doc)
        self.assertEqual(case.history()[-1]["payload"]["report_sha256"], doc["report_sha256"])
        self.assertEqual((case.f.repo / "ui.py").read_bytes(), b"ui = 2\n")
        self.assertEqual((case.f.repo / "src/api.py").read_bytes(), b"api = 2\n")

    def test_legacy_team_pin_verifies_and_applies(self):
        case = self.team()
        with legacy_publication("build_team_report"):
            doc = case.ready()
        self.check_legacy(case, doc)
        case.assert_applied(case.decide())
