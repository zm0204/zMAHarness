"""Final consent must follow both joint grants and the latest published report."""
from contextlib import redirect_stderr, redirect_stdout
import io
import unittest
from unittest.mock import patch

import test_joint_review
from mah import cli, joint_service as joint
from mah.db import transaction
from mah.delivery_service import DeliveryService
from mah.ledger import LedgerError


class JointDecisionPolicyTests(unittest.TestCase):
    def setUp(self):
        self.c = c = test_joint_review.JointReviewTests()
        self.addCleanup(c.doCleanups)
        c.setUp()
        self.f = c.f

    def manual_report(self, original="manual_cli"):
        c = self.c
        c.worker(c.earlier(), via=original)
        c.command("joint", "integrate", "--task-id", "review", mode="manual_cli", expect=10)
        state = joint._load(self.f.storage, "review")
        c.command("grant", "approve", state["integration_card_id"], "--sha", state["integration_card_sha256"],
                  "--via", "manual_cli", mode="manual_cli", terminal="confirm")
        c.command("joint", "integrate", "--task-id", "review", mode="manual_cli")
        c.run_id = state["integration_run_id"]
        joint.accept(*c.args)
        return joint.report(*c.args)

    def refused(self, *args, mode="codex_prompt"):
        self.c.config.write_text(f'[paths]\nstate_dir = "state"\n[approval]\nmode = "{mode}"\n', encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch("builtins.input", side_effect=AssertionError):
            code = cli.main(["--config", str(self.c.config), *map(str, args)])
        self.assertNotEqual(code, 0, out.getvalue())
        return out.getvalue(), err.getvalue()

    def test_manual_cards_survive_mode_change_for_apply_and_reject(self):
        c = self.c
        report = self.manual_report()
        for action in ("apply", "reject"):
            for terminal in (None, "deny"):
                with self.subTest(action=action, terminal=terminal):
                    c.decide(action, report, terminal=terminal, expect=10)
                    self.assertEqual(c.history()[-1]["kind"], "verified")
                    self.f.assert_source_untouched()
        out = c.decide("apply", report, terminal="confirm")
        self.assertIn(report["report_sha256"], out)
        decision = c.history()[-1]["payload"]
        self.assertEqual(decision["approved_via"], "manual_cli")
        self.assertEqual(decision["approval_evidence"], "interactive_terminal_confirmation")
        self.assertEqual((self.f.repo / "ui.py").read_bytes(), b"ui = 2\n")

    def test_manual_integration_alone_requires_terminal_evidence(self):
        c = self.c
        report = self.manual_report(original="codex_prompt")
        c.decide("apply", report, expect=10)
        c.decide("reject", report, expect=10)
        with self.assertRaises(LedgerError):
            joint.reject(*c.args, report_sha256=report["report_sha256"], decision_ref="final:reviewed", reason="offline", approved_via="manual_cli",
                         confirm=lambda *args: None)
        self.assertEqual(c.history()[-1]["kind"], "verified")
        self.assertIn(report["report_sha256"], c.decide("reject", report, terminal="confirm"))
        decision = c.history()[-2]["payload"]
        self.assertEqual(decision["approval_evidence"], "interactive_terminal_confirmation")
        self.assertEqual(decision["approved_via"], "manual_cli")
        self.f.assert_source_untouched()

    def test_ledger_rechecks_original_grant_before_recording_decision(self):
        c = self.c
        report = c.report()
        original = joint._record(self.f.manager, joint._load(self.f.storage, "review"))
        decide = DeliveryService.decide

        def tighten(service, *args, **kwargs):
            with transaction(self.f.ledger.database) as db:
                db.execute("UPDATE grants SET approved_via='manual_cli', "
                           "approval_evidence='interactive_terminal_confirmation' WHERE grant_id=?",
                           (original.grant_id,))
            return decide(service, *args, **kwargs)

        with patch.object(DeliveryService, "decide", tighten), self.assertRaisesRegex(LedgerError, "終端"):
            joint.reject(*c.args, report_sha256=report["report_sha256"], decision_ref="final:reviewed", reason="offline")
        self.assertEqual(c.history()[-1]["kind"], "verified")
        self.f.assert_source_untouched()

    def test_generic_decision_commands_and_raw_ledger_cannot_finalize_joint_delivery(self):
        c = self.c
        report = self.manual_report()
        verification = report["receipt"]["acceptance"]["verification_receipt_sha256"]
        view = c.service.result(c.run_id)["delivery"]
        for action in ("accept", "reject", "reject-result"):
            with self.subTest(action=action):
                data = dict(operation_id="direct-" + action, delivery_id=view["delivery_id"],
                            decision="accept" if action == "accept" else "reject", reason="offline",
                            decision_ref="final:direct", approved_via="codex_prompt",
                            verification_receipt_sha256=verification if action == "accept" else None)
                path = joint._decision_file(self.f.storage, "review", data)
                _, error = self.refused(action, c.run_id, "--decision-file", path, mode="manual_cli")
                self.assertIn("python -B -m mah", error)
                self.assertIn("joint status", error)
        with self.assertRaisesRegex(LedgerError, "mah joint"):
            c.service._append(view["delivery_id"], "decision", dict(
                decision="reject", reason="offline", approved_via="manual_cli", decision_ref="final:direct",
                decision_sha256="b" * 64, verification_receipt_sha256=None), actor="user")
        self.assertEqual(c.history()[-1]["kind"], "verified")
        self.f.assert_source_untouched()

    def test_reject_checks_latest_report_before_display_and_again_when_recorded(self):
        c = self.c
        first = c.report()
        old = joint._load(self.f.storage, "review")
        self.f.tick()
        summary = first["receipt"]["summary"]
        second = joint.report(*c.args, summary=summary | {"goal": "修訂摘要"})
        current = joint._load(self.f.storage, "review")
        joint._save(self.f.storage, "review", old)
        with patch.object(cli, "_confirm_joint", side_effect=AssertionError("stale report presented")):
            with patch.object(cli, "_require_terminal"):
                out, error = self.refused("joint", "reject", "--task-id", "review", "--decision-ref",
                                          "final:reviewed", "--reason", "offline", "--report-sha256",
                                          first["report_sha256"], mode="manual_cli")
        self.assertIn("最新報告", error)
        self.assertNotIn(first["report_sha256"], out)
        joint._save(self.f.storage, "review", current)
        confirm = cli._confirm_joint

        def publish(*args):
            result = confirm(*args)
            self.f.tick()
            joint.report(*c.args, summary=summary | {"goal": "再次修訂"})
            return result

        with patch.object(cli, "_confirm_joint", publish):
            c.decide("reject", second, mode="manual_cli", terminal="confirm", expect=20)
        self.assertEqual(c.history()[-1]["kind"], "verified")
        latest = c.service.journal.latest_joint_report(c.run_id)
        self.assertNotEqual(latest["report_sha256"], second["report_sha256"])
        out = c.decide("reject", latest, mode="manual_cli", terminal="confirm")
        self.assertIn(latest["report_sha256"], out)
        decision = c.history()[-2]["payload"]
        for key in ("report_sha256", "acceptance_sha256"):
            self.assertEqual(decision[key], latest[key])
        self.f.assert_source_untouched()

    def test_reject_before_first_report_remains_available(self):
        c = self.c
        c.integrate()
        view = c.service.result(c.run_id)["delivery"]
        decision = dict(operation_id="early-accept", delivery_id=view["delivery_id"], decision="accept",
                        reason="offline", decision_ref="final:early", approved_via="codex_prompt",
                        verification_receipt_sha256="d" * 64)
        path = joint._decision_file(self.f.storage, "review", decision)
        _, error = self.refused("accept", c.run_id, "--decision-file", path)
        self.assertIn("python -B -m mah", error)
        self.assertIn("joint status", error)
        c.decide("reject", mode="manual_cli", terminal="confirm")
        decision = c.history()[-2]["payload"]
        self.assertNotIn("report_sha256", decision)
        self.assertEqual(decision["approval_evidence"], "interactive_terminal_confirmation")
        self.assertEqual(joint.status(*c.args)["next"], "rejected")
        self.f.assert_source_untouched()
