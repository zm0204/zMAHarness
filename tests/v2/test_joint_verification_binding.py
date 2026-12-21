"""Only the current test execution may renew a joint verification."""
from datetime import datetime, timedelta
from hashlib import sha256
import json
import sys
import unittest
from unittest.mock import patch

import test_joint_review
from mah import delegate_workspace as dw, joint_service as joint
from mah.db import transaction
from mah.delivery_ledger import DeliveryLedger
from mah.delivery_service import DeliveryService
from mah.ledger import LedgerError


class JointVerificationBindingTests(unittest.TestCase):
    def setUp(self):
        self.case = case = test_joint_review.JointReviewTests()
        self.addCleanup(case.doCleanups)
        case.setUp()

    def evidence(self):
        folder = self.case.f.storage / "pair-review" / "acceptance"
        return next(path for path in folder.glob("*/evidence.json")
                    if json.loads(path.read_bytes())["run_id"] == self.case.run_id)

    def test_renewal_rejects_replayed_and_reworded_evidence(self):
        case = self.case
        case.report()
        old = self.evidence()
        original = old.read_bytes()
        edited = dw.canonical(json.loads(original) | {"difference_reason": "unchanged"})
        history = case.history()
        previous = history[-1]["payload"]["verification_receipt_sha256"]
        case.f.now += timedelta(hours=6)
        for raw in (original, edited):
            with self.subTest(unchanged=raw == original):
                old.write_bytes(raw)
                with self.assertRaises(LedgerError):
                    case.service.verify(case.run_id, old, renew_joint=previous)
                with self.assertRaises(LedgerError):
                    case.service.verify(case.run_id, old, renew_joint=previous, executed=raw)
        self.assertEqual(case.history(), history)

        verify = DeliveryService.verify

        def substitute(service, run_id, path, **kwargs):
            path.write_bytes(edited)
            return verify(service, run_id, path, **kwargs)

        with patch.object(DeliveryService, "verify", substitute), self.assertRaises(LedgerError):
            joint.accept(*case.args)
        self.assertEqual(case.history(), history)
        with self.assertRaises(LedgerError):
            joint.report(*case.args)
        case.f.assert_source_untouched()

    def test_failed_retest_cannot_be_replaced_with_an_old_pass(self):
        case = self.case
        marker = case.f.root / "first-run"
        case.integrate([sys.executable, "-I", "-B", "-c",
                        f"from pathlib import Path; Path({str(marker)!r}).touch(exist_ok=False)"])
        self.assertEqual(joint.accept(*case.args)[0]["status"], "passed")
        joint.report(*case.args)
        old = json.loads(self.evidence().read_bytes())
        case.f.now += timedelta(hours=6)
        verify = DeliveryService.verify
        executed = []

        def substitute(service, run_id, path, **kwargs):
            executed.append(path.read_bytes())
            path.write_bytes(dw.canonical(old | {"difference_reason": "unchanged"}))
            return verify(service, run_id, path, **kwargs)

        with patch.object(DeliveryService, "verify", substitute):
            actual = joint.accept(*case.args)
        self.assertEqual(actual[0]["status"], "failed")
        self.assertEqual(actual[0]["exit_code"], json.loads(executed[0])["tests"][0]["exit_code"])
        last = case.history()[-1]
        self.assertEqual(last["kind"], "invalidated")
        self.assertEqual(last["payload"]["reason"], "verification_failed")
        self.assertEqual(last["payload"]["observation_sha256"], sha256(executed[0]).hexdigest())
        folder = case.f.manager.root / case.run_id / "verification" / last["payload"]["observation_sha256"]
        self.assertEqual((folder / "failed.json").read_bytes(), executed[0])
        self.assertEqual(joint.status(*case.args)["next"], "acceptance_failed")
        with self.assertRaises(LedgerError):
            joint.report(*case.args)
        case.f.assert_source_untouched()

    def test_direct_verify_cannot_register_first_success_after_original_grant_expires(self):
        case = self.case
        case.integrate()
        with patch.object(DeliveryService, "verify", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            joint.accept(*case.args)
        history = case.history()
        case.f.now += timedelta(hours=6)
        self.assertEqual(joint.status(*case.args)["next"], "blocked")
        case.command("verify", case.run_id, "--evidence-file", self.evidence(), expect=20)
        self.assertEqual(case.history(), history)
        self.assertEqual(joint.status(*case.args)["next"], "blocked")
        case.f.assert_source_untouched()

    def test_original_grant_rechecked_at_first_verification_commit(self):
        case = self.case
        case.integrate()
        history = case.history()
        original = joint._record(case.f.manager, joint._load(case.f.storage, "review"))
        expires = datetime.fromisoformat(original.grant_expires_at)
        append = DeliveryLedger.append

        def expire(journal, *args, **kwargs):
            case.f.now = expires
            return append(journal, *args, **kwargs)

        case.f.now = expires - timedelta(microseconds=1)
        with patch.object(DeliveryLedger, "append", expire), self.assertRaises(LedgerError):
            joint.accept(*case.args)
        self.assertEqual(case.history(), history)
        case.f.now = expires - timedelta(minutes=1)
        with transaction(case.f.ledger.database) as db:
            db.execute("UPDATE grants SET status='CLOSED' WHERE grant_id=?", (original.grant_id,))
        with self.assertRaises(LedgerError):
            case.service.verify(case.run_id, self.evidence())
        self.assertEqual(case.history(), history)
        self.assertEqual(joint.status(*case.args)["next"], "blocked")
        case.f.assert_source_untouched()
