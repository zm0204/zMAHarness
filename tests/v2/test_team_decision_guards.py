"""Exercise the delivery and author-decision boundaries with offline Runs."""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import test_joint_service
import test_team_delivery
import test_team_plan_flow as flow
from mah import delegate_workspace as dw, delivery_artifact, joint_service, team_delivery as team
from mah.delivery_ledger import TERMINAL_EVIDENCE, bind_joint_verification
from mah.delivery_service import DeliveryService
from mah.ledger import LedgerError


def explained_change(mode_only=False):
    """Submit accurate measurements of a changed copy, including the controller's reason."""
    verify = DeliveryService.verify

    def change(service, run_id, path, *, executed, **options):
        data = json.loads(executed)
        root = Path(data["acceptance_root"])
        target = root / "ui.py"
        if mode_only:
            target.chmod(target.stat().st_mode ^ 0o111)
        else:
            target.write_bytes(b"ui = 3\n")
        manifest = dw.inventory(root)
        _, _, receipt = service._observe(data["delivery_id"])
        modes = delivery_artifact._modes(root, manifest["files"], receipt["candidate_modes"])
        data.update(applied_manifest_sha256=dw._digest(manifest), applied_modes_sha256=dw._digest(modes),
                    difference_reason="主控補正")
        measured = dw.canonical(data)
        path.write_bytes(measured)
        with bind_joint_verification(run_id, measured):
            return verify(service, run_id, path, executed=measured, **options)

    return patch.object(DeliveryService, "verify", change)


class TeamDecisionGuards(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Share the sealed setup across tests, independently of the original suite.
        class Fixture(test_team_delivery.TeamDeliveryTests):
            pass

        cls.fixture = Fixture
        cls.addClassCleanup(Fixture.doClassCleanups)
        Fixture.setUpClass()

    def integrated(self):
        case = self.fixture()
        self.addCleanup(case.doCleanups)
        case.integrate()
        return case

    def assert_exact_candidate(self, case, run_id, accept):
        history = case.service.history(run_id)
        for mode_only in ([False] if os.name == "nt" else [False, True]):
            with self.subTest(mode_only=mode_only), explained_change(mode_only):
                with self.assertRaisesRegex(LedgerError, "檔案與模式必須符合封存交付"):
                    accept()
                self.assertEqual(case.service.history(run_id), history)
                self.assertEqual(case.service.result(run_id)["state"], "DELIVERED")
        case.f.assert_source_untouched()

    def test_round_rejects_explained_difference(self):
        case = flow.TeamDeliveryTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        run_id = case.launch("worker-1", {"ui.py": flow.CHANGES["ui.py"]})
        case.service.collect(run_id)
        self.assert_exact_candidate(case, run_id, lambda: case.verify(run_id))

    def test_integration_rejects_explained_difference(self):
        case = self.integrated()
        self.assert_exact_candidate(case, case.run_id, case.accept)

    def test_single_worker_allows_explained_difference(self):
        case = test_joint_service.JointServiceTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        proposal = case.prepare()
        case.ledger.approve(proposal["card_id"], proposal["card_sha256"], via="codex_prompt")
        args = case.manager, case.storage, proposal["task_id"]
        joint_service.dispatch_worker(*args, task=case.task, edits={"ui.py": flow.CHANGES["ui.py"]})
        with explained_change():
            self.assertEqual(joint_service.accept_worker(*args)["state"], "SUCCEEDED")
        case.assert_source_untouched()

    def test_first_verification_transaction_checks_tree_and_manifest(self):
        case = self.integrated()
        append = DeliveryService._append

        def attempt(service, delivery_id, kind, payload, **options):
            self.assertEqual(kind, "verified")
            for field in ("actual_tree", "actual_manifest_sha256"):
                changed = payload | {field: "0" * len(payload[field])}
                with self.subTest(field=field), self.assertRaisesRegex(LedgerError, "封存交付"):
                    append(service, delivery_id, kind, changed, **options)
                self.assertFalse(case.service.result(delivery_id)["delivery"]["verified"])
            return append(service, delivery_id, kind, payload, **options)

        with patch.object(DeliveryService, "_append", attempt):
            case.accept()

    def test_reject_before_first_acceptance(self):
        case = self.integrated()
        with self.assertRaises(LedgerError):
            case.decide()
        with self.assertRaises(LedgerError):
            case.decide(team.reject, report_sha256="a" * 64)
        with self.assertRaises(LedgerError):
            case.decide(team.reject, approved_via="manual_cli")
        with patch.object(joint_service, "_run_tests", side_effect=AssertionError("unexpected acceptance")):
            result = case.decide(team.reject)
        case.assert_rejected(result)
        self.assertFalse(result["delivery"]["verified"])
        self.assertIsNone(case.decisions()[0]["verification_receipt_sha256"])
        self.assertEqual(result, case.decide(team.reject))

    def test_reject_unverified_after_team_grant_expiry(self):
        case = self.integrated()
        case.f.now = datetime.fromisoformat(case.f.ledger.get_grant(case.grant)["expires_at"])
        self.assertEqual(case.f.ledger.get_grant(case.grant)["status"], "EXPIRED")
        with self.assertRaises(LedgerError):
            case.accept()
        case.assert_rejected(case.decide(team.reject))

    def test_reject_expired_acceptance_without_report(self):
        case = self.integrated()
        case.accept()
        case.f.now += timedelta(minutes=31)
        case.assert_rejected(case.decide(team.reject))

    def test_reject_expired_acceptance_requires_latest_full_report(self):
        case = self.integrated()
        case.accept()
        old = case.publish()["report_sha256"]
        case.f.tick()
        case.publish()
        case.f.now = case.expiry
        for invalid in (None, old, case.sha[:12]):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(LedgerError, "最新團隊報告"):
                case.decide(team.reject, report_sha256=invalid)
        with self.assertRaisesRegex(LedgerError, "驗收已過期"):
            case.decide()
        case.assert_rejected(case.decide(team.reject))

    def test_reject_rechecks_first_acceptance_during_confirmation(self):
        case = self.integrated()

        def verify(action, task_id, repo, document):
            self.assertIsNone(document)
            case.accept()
            return TERMINAL_EVIDENCE

        with self.assertRaisesRegex(LedgerError, "驗收已更新"):
            case.decide(team.reject, approved_via="manual_cli", confirm=verify)
        self.assertFalse(case.decisions())
        case.f.assert_source_untouched()
