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

    def _interrupted_acceptance(self):
        case = self.case
        case.integrate()
        with patch.object(DeliveryService, "verify", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            joint.accept(*case.args)
        return case.history()

    def _refuse_unconfirmed_evidence(self, history, *, renewal=False):
        case = self.case
        path = self.evidence()
        forged = dw.canonical(json.loads(path.read_bytes()) | {"confirmed": False})
        path.write_bytes(forged)
        options = {}
        if renewal:
            options = dict(renew_joint=history[-1]["payload"]["verification_receipt_sha256"], executed=forged)
        with self.assertRaisesRegex(LedgerError, "mah joint status") as caught:
            case.service.verify(case.run_id, path, **options)
        self.assertEqual(caught.exception.code, 20)
        self.assertEqual(case.history(), history)
        case.f.assert_source_untouched()

    def test_direct_unconfirmed_evidence_cannot_discard_first_acceptance(self):
        self._refuse_unconfirmed_evidence(self._interrupted_acceptance())

    def test_direct_unconfirmed_evidence_cannot_invalidate_renewal_after_handoff(self):
        case = self.case
        case.report()
        case.command("joint", "handoff", "--task-id", "review", "--controller", "alpha",
                     "--to", "bravo", "--operation-id", "transfer")
        case.f.now += timedelta(hours=6)
        self._refuse_unconfirmed_evidence(case.history(), renewal=True)

    def _before_and_after_handoff(self):
        yield False
        self.case.command("joint", "handoff", "--task-id", "review", "--controller", "alpha",
                          "--to", "bravo", "--operation-id", "transfer")
        yield True

    def _assert_direct_verification_blocked(self, run_id, accept):
        case = self.case
        with patch.object(DeliveryLedger, "append", side_effect=KeyboardInterrupt) as append, \
                self.assertRaises(KeyboardInterrupt):
            accept(*case.args)
        args, kwargs = append.call_args
        self.assertEqual(kwargs["kind"], "verified")
        history = case.service.history(args[0])
        for transferred in self._before_and_after_handoff():
            with self.subTest(transferred=transferred):
                # A valid payload from interrupted acceptance is not permission to publish it.
                with self.assertRaisesRegex(LedgerError, "mah joint status") as caught:
                    case.service.journal.append(*args, **kwargs)
                self.assertEqual(caught.exception.code, 20)
                self.assertEqual(case.service.history(args[0]), history)
                self.assertEqual(case.f.ledger.get_run(run_id)["state"], "DELIVERED")
        case.f.assert_source_untouched()

    def test_worker_verification_requires_joint_execution_before_and_after_handoff(self):
        case = self.case
        case.approve(case.prepare())
        joint.dispatch_worker(*case.args, task=case.f.task, edits={"ui.py": "ui = 2\n"})
        worker = joint._record(case.f.manager, joint._load(case.f.storage, "review")).worker_run_id
        case.service.collect(worker)
        self._assert_direct_verification_blocked(worker, joint.accept_worker)

    def test_integration_verification_requires_joint_execution_before_and_after_handoff(self):
        case = self.case
        case.integrate()
        self._assert_direct_verification_blocked(case.run_id, joint.accept)

    def test_direct_verify_cannot_register_first_success_after_original_grant_expires(self):
        case = self.case
        history = self._interrupted_acceptance()
        case.f.now += timedelta(hours=6)
        self.assertEqual(joint.status(*case.args)["next"], "blocked")
        for transferred in self._before_and_after_handoff():
            with self.subTest(transferred=transferred):
                case.command("verify", case.run_id, "--evidence-file", self.evidence(), expect=10)
                self.assertEqual(case.history(), history)
                self.assertEqual(joint.status(*case.args)["next"], "blocked")
        case.f.assert_source_untouched()

    def test_ledger_cannot_register_first_success_after_original_grant_expires(self):
        case = self.case
        history = self._interrupted_acceptance()
        case.f.now += timedelta(hours=6)
        for transferred in self._before_and_after_handoff():
            with self.subTest(transferred=transferred):
                with self.assertRaisesRegex(LedgerError, "Joint approval expired or closed") as caught:
                    case.service.verify(case.run_id, self.evidence())
                self.assertEqual(caught.exception.code, 20)
                self.assertEqual(case.history(), history)
                self.assertEqual(case.f.ledger.get_run(case.run_id)["state"], "DELIVERED")
        case.f.assert_source_untouched()

    def test_expiry_at_integration_transition_rolls_back_first_verification(self):
        case = self.case
        case.integrate()
        history = case.history()
        original = joint._record(case.f.manager, joint._load(case.f.storage, "review"))
        expires = datetime.fromisoformat(original.grant_expires_at)
        transition = case.f.ledger._transition

        def expire_after_append(db, run, state, **kwargs):
            self.assertEqual(state, "SUCCEEDED")
            case.f.now = expires
            return transition(db, run, state, **kwargs)

        for transferred in self._before_and_after_handoff():
            with self.subTest(transferred=transferred):
                case.f.now = expires - timedelta(microseconds=1)
                with (patch.object(case.f.ledger, "_transition", expire_after_append),
                      self.assertRaisesRegex(LedgerError, "Joint approval expired or closed") as caught):
                    joint.accept(*case.args)
                self.assertEqual(caught.exception.code, 12)
                self.assertEqual(case.history(), history)
                self.assertEqual(case.f.ledger.get_run(case.run_id)["state"], "DELIVERED")
        case.f.assert_source_untouched()

    def test_exhausted_expired_grant_permits_local_renewal_without_handoff(self):
        case = self.case
        case.report()
        before = case.history()[-1]["payload"]
        case.f.now += timedelta(hours=6)
        original = joint._record(case.f.manager, joint._load(case.f.storage, "review"))
        self.assertEqual(original.grant_status, "EXHAUSTED")
        self.assertLess(datetime.fromisoformat(original.grant_expires_at), case.f.now)
        grants = case.f.ledger.list_grants()
        with patch.object(case.f.ledger, "check_and_reserve", side_effect=AssertionError("Extra Run")):
            case.command("joint", "accept", "--task-id", "review")
        after = case.history()[-1]["payload"]
        self.assertEqual(after["previous_verification_sha256"], before["verification_receipt_sha256"])
        self.assertEqual(after["actual_tree"], before["actual_tree"])
        self.assertNotEqual(after["tests_sha256"], before["tests_sha256"])
        self.assertEqual(case.f.ledger.list_grants(), grants)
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
