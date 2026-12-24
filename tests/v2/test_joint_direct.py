"""Joint decisions and verifications must always use the joint command path."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
import io
from unittest.mock import patch
import unittest

import test_joint_review
from mah import cli, joint_service as joint
from mah.delivery_service import DeliveryService
from mah.ledger import LedgerError


class DirectCommandTests(unittest.TestCase):
    def setUp(self):
        self.case = case = test_joint_review.JointReviewTests()
        self.addCleanup(case.doCleanups)
        case.setUp()

    def refused(self, *args):
        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = cli.main(["--config", str(self.case.config), *map(str, args)])
        self.assertEqual(code, 10, err.getvalue())
        self.assertIn("python -B -m mah", err.getvalue())
        self.assertIn("joint status", err.getvalue())

    def test_expired_first_acceptance_cannot_use_generic_verification(self):
        case = self.case
        case.integrate()
        with patch.object(DeliveryService, "verify", side_effect=KeyboardInterrupt) as verify, \
                self.assertRaises(KeyboardInterrupt):
            joint.accept(*case.args)
        evidence = verify.call_args.args[1]
        self.assertTrue(evidence.is_file())
        case.f.now += timedelta(hours=6)
        case.command("joint", "accept", "--task-id", "review", expect=12)
        before = case.history()
        self.refused("verify", case.run_id, "--evidence-file", evidence)
        self.assertEqual(case.history(), before)
        self.assertEqual(case.f.ledger.get_run(case.run_id)["state"], "DELIVERED")
        case.f.assert_source_untouched()

    def test_joint_commands_only_for_both_runs_even_before_handoff(self):
        case = self.case
        case.worker(case.prepare(), via="manual_cli")
        case.command("joint", "integrate", "--task-id", "review", mode="manual_cli", expect=10)
        state = joint._load(case.f.storage, "review")
        case.command("grant", "approve", state["integration_card_id"], "--sha", state["integration_card_sha256"],
                     "--via", "manual_cli", mode="manual_cli", terminal="confirm")
        case.command("joint", "integrate", "--task-id", "review", mode="manual_cli")
        worker = joint._record(case.f.manager, state).worker_run_id
        for transferred in (False, True):
            if transferred:
                case.command("joint", "handoff", "--task-id", "review", "--controller", "alpha",
                             "--to", "bravo", "--operation-id", "transfer", mode="manual_cli")
            for rid in (worker, state["integration_run_id"]):
                for command in ("verify", "accept", "reject", "reject-result"):
                    with self.subTest(transferred=transferred, run=rid, command=command), \
                            patch.object(DeliveryService, "command") as generic:
                        generic.side_effect = AssertionError("Generic delivery service reached")
                        self.refused(command, rid)
                self.assertEqual(case.service.result(rid)["delivery"]["accepted"], "pending")
        case.f.assert_source_untouched()

    def test_raw_decisions_blocked_for_both_runs_before_and_after_handoff(self):
        case = self.case
        report = case.report()
        worker = joint._record(case.f.manager, joint._load(case.f.storage, "review")).worker_run_id
        for transferred in (False, True):
            if transferred:
                case.command("joint", "handoff", "--task-id", "review", "--controller", "alpha",
                             "--to", "bravo", "--operation-id", "transfer")
            for rid in (worker, case.run_id):
                view = case.service.result(rid)["delivery"]
                delivery_id = view["delivery_id"]
                history = case.service.history(delivery_id)
                verification = history[-1]["payload"]["verification_receipt_sha256"]
                decisions = [dict(decision="accept", verification_receipt_sha256=verification),
                             dict(decision="reject", verification_receipt_sha256=None)]
                if rid == case.run_id:
                    decisions.append(dict(decision="accept_and_apply", verification_receipt_sha256=verification,
                                          report_sha256=report["report_sha256"],
                                          acceptance_sha256=report["receipt"]["acceptance_sha256"],
                                          expires_at=report["receipt"]["acceptance"]["expires_at"]))
                for data in decisions:
                    with self.subTest(transferred=transferred, run=rid, decision=data["decision"]):
                        with self.assertRaisesRegex(LedgerError, "mah joint") as caught:
                            case.service._append(delivery_id, "decision", dict(
                                **data, reason="offline", approved_via="codex_prompt",
                                decision_ref="final:direct", decision_sha256="b" * 64), actor="user")
                        self.assertEqual(caught.exception.code, 20)
                        self.assertEqual(case.service.history(delivery_id), history)
                self.assertEqual(case.f.ledger.get_run(rid)["acceptance_status"], "PENDING")
        case.f.assert_source_untouched()
