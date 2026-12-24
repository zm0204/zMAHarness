"""Offline checks at card issuance, launch and manual delivery resolution."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
import io
import json
import unittest
from unittest.mock import patch

import test_team_plan
import test_team_plan_flow as flow
from mah import cli, delegate_workspace as dw, team_plan
from mah.delivery_ledger import bind_joint_verification
from mah.delivery_service import DeliveryService
from mah.ledger import DELEGATE_TEMPLATE, LedgerError, digest
from mah.run_manager import RunManager

FIRST, SECOND = team_plan.WORKERS


class RoundDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.team = team = flow.TeamDeliveryTests()
        self.addCleanup(team.doCleanups)
        team.setUp()

    def accept(self, participant, text):
        team = self.team
        run = team.launch(participant, {flow.FILES[participant]: text})
        self.assertEqual(team.service.collect(run)["gate"], "ready")
        team.verify(run)
        return team.status()["workers"][participant]["latest"]

    def test_round_refuses_missing_stale_or_unrelated_overlay(self):
        team = self.team

        def refuse(role, snapshot):
            with (patch.object(team.ledger, "_insert_card", side_effect=AssertionError("unexpected card")),
                  self.assertRaisesRegex(LedgerError, "疊加")):
                team_plan.derive_round(team.ledger, team.grant, participant=role, snapshot=snapshot)

        first = self.accept(FIRST, "ui = 3\n")
        refuse(SECOND, team.snapshot(SECOND, inputs=[]))
        second = self.accept(SECOND, "v2\n")
        refuse(FIRST, team.snapshot(FIRST, inputs=[first, second]))
        stale = team.snapshot(SECOND)
        self.accept(FIRST, "ui = 2\n")
        refuse(SECOND, stale)

    def resolve(self, run_id, expected_code):
        config = self.team.f.root / "harness.local.toml"
        config.write_text('[paths]\nstate_dir="state"\n', encoding="utf-8")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--config", str(config), "resolve", run_id, "--mark-failed", "--reason", "cleanup"])
        self.assertEqual(code, expected_code, err.getvalue())
        return err.getvalue()

    def test_mark_failed_preserves_delivered_round_and_integration(self):
        team = self.team

        def protected(run):
            self.assertEqual(team.service.collect(run)["state"], "DELIVERED")
            history = team.service.history(run)
            message = self.resolve(run, 20)
            self.assertIn("python -B -m mah", message)
            self.assertIn("team reject", message)
            self.assertIn("grant close " + team.grant, message)
            with self.assertRaisesRegex(LedgerError, "mah team reject"):
                team.service._append(run, "discarded", dict(reason="cleanup", observation_sha256=digest("cleanup")))
            self.assertEqual(team.ledger.get_run(run)["state"], "DELIVERED")
            self.assertEqual(team.service.history(run), history)

        first = team.launch(FIRST, {"ui.py": flow.CHANGES["ui.py"]})
        protected(first)
        team.verify(first)
        self.accept(SECOND, flow.CHANGES["contract.txt"])
        protected(team.launch("integration", flow.CHANGES))

    def close_uncollected(self, scenario, state):
        run = self.team.launch(FIRST, {}, scenario=scenario)
        self.assertEqual(self.team.ledger.get_run(run)["state"], state)
        self.resolve(run, 0)
        self.assertEqual(self.team.ledger.get_run(run)["state"], "FAILED")

    def test_mark_failed_after_interrupted_launch(self):
        self.close_uncollected("interrupted", "SUBMISSION_UNKNOWN")

    def test_mark_failed_after_timeout(self):
        self.close_uncollected("timeout", "TIMED_OUT")


class ReservationTests(unittest.TestCase):
    def setUp(self):
        self.team = team = test_team_plan.TeamPlanTests()
        self.addCleanup(team.doCleanups)
        team.setUp()
        self.manager = RunManager(team.ledger)

    def test_integration_refuses_overlay(self):
        team = self.team
        team.approve()
        team.finish(FIRST)
        team.finish(SECOND)
        snapshot = team.snapshot("integration")
        team.receipts[snapshot.run_id]["overlay_sources"] = team.status()["integration_inputs"]
        before = team.count()
        with self.assertRaisesRegex(LedgerError, "整合快照不得疊加"):
            team_plan.derive_integration(team.ledger, team.grant, snapshot=snapshot,
                                         integrated_review_sha256=digest("review"),
                                         integrated_review_path=team.root / "review")
        self.assertEqual(team.count(), before)

    def prepare(self):
        team = self.team
        snapshot = team.snapshot(SECOND)
        child = team_plan.derive_round(team.ledger, team.grant, participant=SECOND, snapshot=snapshot)
        card = json.loads(team.ledger.get_card(child["card_id"])["content_json"])
        target, = card["allowed_targets"]
        run = team.ledger.check_and_reserve(
            child["grant_id"], snapshot.run_id, repo_root=team.repo, template=DELEGATE_TEMPLATE,
            adapter=target["adapter"], model=target["model"], effort=target["effort_max"],
            workspace_kind="disposable_worktree", workspace_path=snapshot.workspace,
            task_sha256=card["task_sha256"], timeout_seconds=card["timeout_seconds"])
        self.manager.prepare(run, child["task"])
        return run, dw.canonical(dict(run_id=run, task_sha256=card["task_sha256"], cwd=str(snapshot.workspace),
                                      timeout_s=card["timeout_seconds"]))

    def assert_refunded(self, run_id):
        run = self.team.ledger.get_run(run_id)
        self.assertEqual((run["state"], run["dispatch_consumed"], run["launched_at"]), ("CANCELLED", 0, None))
        self.assertEqual(self.team.ledger.get_grant(run["grant_id"])["used_dispatches"], 0)
        self.assertFalse((self.manager.root / run_id / "invocation.json").exists())
        self.assertEqual(self.manager.status(), [])

    def test_verification_failure_after_reservation_refunds_at_launch(self):
        team = self.team
        team.approve()
        first = team.finish(FIRST, state="DELIVERED")
        run, invocation = self.prepare()
        check = self.manager._require_snapshot_head

        def decline_before_claim(*args):
            check(*args)
            with bind_joint_verification(first, b"declined"):
                DeliveryService(self.manager)._append(first, "discarded",
                    dict(reason="verification_failed", observation_sha256=digest("declined")))

        with (patch.object(self.manager, "_require_snapshot_head", side_effect=decline_before_claim),
              self.assertRaisesRegex(LedgerError, "失敗")):
            self.manager.claim_launch(run, invocation=invocation)
        self.assertEqual(team.status()["failed_runs"], [first])
        self.assert_refunded(run)

    def test_closed_superseded_or_expired_team_refunds_at_launch(self):
        team = self.team
        for reason in ("closed", "superseded", "expired"):
            with self.subTest(reason=reason):
                team.approve(task_id="task-" + reason)
                run, invocation = self.prepare()
                if reason == "closed":
                    team.ledger.close(team.grant)
                elif reason == "superseded":
                    team.approve(task_id="replacement")
                else:
                    team.now += timedelta(minutes=120)
                with self.assertRaises(LedgerError):
                    self.manager.claim_launch(run, invocation=invocation)
                self.assert_refunded(run)

    def test_scan_releases_interrupted_reservation_only_after_team_stops(self):
        self.team.approve()
        run = self.team.ledger.check_and_reserve(**self.team.derive())
        self.assertEqual(self.manager.scan()[0]["state"], "RESERVED")
        self.team.ledger.close(self.team.grant)
        self.manager.scan()
        self.assert_refunded(run)
