"""Task identities shared by the joint and team card writers."""
import json
import sys
import unittest
from uuid import uuid4

import test_joint_recovery
import test_joint_review
import test_joint_service
import test_team_plan
from mah import delegate_workspace as dw, joint_service, team_plan
from mah.db import transaction
from mah.ledger import GrantLedger, LedgerError, digest, dump, timestamp


class JointTaskIdTests(unittest.TestCase):
    def fixture(self, cls=test_joint_service.JointServiceTests):
        case = cls()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def team(self, project, task_id, ledger):
        snapshot = dw.prepare_snapshot(
            project.repo, "controller-" + uuid4().hex, ["contract.txt", "ui.py"],
            [dict(path="src/api.py", action="modify")], worktree_root=project.root / "snapshots",
            runs_root=ledger.database.parent / "runs",
        )
        return team_plan.propose_team(
            ledger, controller=snapshot, task_id=task_id, task=b"Update the API, UI and contract.",
            workers=[dict(participant="worker-1", write_scope=["ui.py"]),
                     dict(participant="worker-2", write_scope=["contract.txt"])],
            integration_acceptance_plan=[dict(test_id="smoke", argv=[sys.executable, "-I", "-B", "-c", "pass"])],
        )

    def assert_only_card(self, ledger, card_id):
        with transaction(ledger.database) as db:
            self.assertEqual([r[0] for r in db.execute("SELECT card_id FROM cards")], [card_id])

    def test_team_root_rejects_existing_joint_id_across_repositories_and_case(self):
        project, other = self.fixture(), self.fixture()
        proposal = project.prepare(task_id="Shared")
        with self.assertRaisesRegex(LedgerError, "任務代號"):
            self.team(other, "shared", project.ledger)
        self.assert_only_card(project.ledger, proposal["card_id"])

    def test_joint_root_rejects_existing_team_id_across_repositories_and_case(self):
        project, other = self.fixture(), self.fixture()
        proposal = self.team(other, "shared", project.ledger)
        with self.assertRaisesRegex(LedgerError, "任務代號"):
            project.prepare(task_id="Shared")
        self.assert_only_card(project.ledger, proposal["card_id"])

    def test_ledger_checks_both_directions_in_the_writing_transaction(self):
        left, right = self.fixture(), self.fixture()
        single = left.ledger.get_card(left.prepare(task_id="paired")["card_id"])
        team = right.ledger.get_card(self.team(right, "paired", right.ledger)["card_id"])
        for original, conflicting in ((single, team), (team, single)):
            ledger = GrantLedger(left.root / (original["card_id"] + ".sqlite3"))
            with self.subTest(card_id=conflicting["card_id"]), transaction(ledger.database) as db:
                # The first root is still invisible to a separate read connection.
                ledger._insert_card(db, json.loads(original["content_json"]), timestamp(ledger.clock()))
                self.assertTrue(db.in_transaction)
                with self.assertRaisesRegex(LedgerError, "任務代號"):
                    ledger._insert_card(db, json.loads(conflicting["content_json"]), timestamp(ledger.clock()),
                                        override=True)
                self.assertEqual([r[0] for r in db.execute("SELECT card_id FROM cards")], [original["card_id"]])

    def test_ordinary_cards_without_joint_scope_do_not_claim_task_ids(self):
        project = self.fixture()
        ledger = project.ledger
        options = dict(repo_root=project.repo, trigger_ids=["T5"], prepare_mode="explicit",
                       allowed_templates=["review"], max_dispatches=1, ttl_minutes=10,
                       allowed_targets=[dict(adapter="fake", model="fake", effort_max="low")])
        ledger.create_card("review-paired", task_key="paired", **options)
        self.assertTrue(project.prepare(task_id="paired")["card_id"])
        self.assertTrue(self.team(project, "group", ledger)["card_id"])
        self.assertTrue(ledger.create_card("review-group", task_key="group", **options))

    @staticmethod
    def restore_legacy_card(ledger, row):
        # Copy a complete, independently issued proposal to model a pre-existing collision.
        with transaction(ledger.database) as db:
            db.execute("INSERT INTO cards VALUES (?,?,?,?,?,?,?,?,?)", tuple(row))

    def legacy_team(self, project, task_id, *, same_repo=True):
        archive = GrantLedger(project.ledger.database.with_name("old.sqlite3"), clock=project.ledger.clock)
        card = self.team(project if same_repo else self.fixture(), task_id, archive)
        self.restore_legacy_card(project.ledger, archive.get_card(card["card_id"]))

    def test_team_round_and_integration_reuse_their_parent_id_despite_legacy_joint_card(self):
        project = self.fixture()
        single = project.prepare(task_id="menu")
        case = self.fixture(test_team_plan.TeamPlanTests)
        case.approve(task_id="menu")
        self.restore_legacy_card(case.ledger, project.ledger.get_card(single["card_id"]))
        case.finish()
        case.finish(test_team_plan.SECOND)
        case.derive("integration")
        with transaction(case.ledger.database) as db:
            children = db.execute("SELECT content_json FROM cards JOIN grants USING(card_id) "
                                  "WHERE approval_evidence=? ORDER BY cards.rowid", ("derived:" + case.grant,))
            tasks = [json.loads(row[0])["delivery_scope"]["joint_task"] for row in children]
        self.assertEqual([t["kind"] for t in tasks], ["round", "round", "integration"])
        for task in tasks:
            self.assertEqual((task["task_id"], task["joint_card_id"]), ("menu", case.proposal["card_id"]))

    def check_legacy_integration(self, same_repo):
        case = self.fixture(test_joint_review.JointReviewTests)
        card = case.prepare()
        case.worker(card)
        self.legacy_team(case.f, "review", same_repo=same_repo)
        result = json.loads(case.command("joint", "integrate", "--task-id", "review"))
        self.assertEqual(result["gate"], "ready")
        state = joint_service._load(case.f.storage, "review")
        scope = joint_service._scope(case.f.manager, state["integration_card_id"])
        self.assertEqual(scope["joint_task"]["joint_card_id"], card["card_id"])

    def test_legacy_team_in_same_repository_allows_original_joint_integration(self):
        self.check_legacy_integration(same_repo=True)

    def test_legacy_team_in_other_repository_allows_original_joint_integration(self):
        self.check_legacy_integration(same_repo=False)

    def test_damaged_unknown_or_linked_team_card_stops_integration_recovery(self):
        case = self.fixture(test_joint_review.JointReviewTests)
        card = case.prepare()
        case.worker(card)
        self.legacy_team(case.f, "review")
        with transaction(case.f.ledger.database) as db:
            team = db.execute("SELECT * FROM cards WHERE card_id<>?", (card["card_id"],)).fetchone()
        data = json.loads(team["content_json"])
        for field, value in (("hash", None), ("kind", "unknown"), ("version", 3),
                             ("joint_card_id", card["card_id"])):
            with self.subTest(field=field):
                changed = json.loads(team["content_json"])
                if field != "hash":
                    changed["delivery_scope"]["joint_task"][field] = value
                raw = dump(changed)
                sha = "0" * 64 if field == "hash" else digest(raw)
                with transaction(case.f.ledger.database) as db:
                    db.execute("UPDATE cards SET content_json=?,content_sha256=? WHERE card_id=?",
                               (raw, sha, data["card_id"]))
                self.assertEqual(joint_service.status(*case.args)["next"], "stop_and_inspect")
                with self.assertRaises(LedgerError):
                    joint_service.integrate(*case.args)
                self.assertNotIn("integration_run_id", joint_service._load(case.f.storage, "review"))
                case.f.assert_source_untouched()

    def test_legacy_team_does_not_hide_single_worker_status(self):
        case = self.fixture(test_joint_review.JointReviewTests)
        card = case.prepare()
        self.legacy_team(case.f, "REVIEW")
        status = json.loads(case.command("joint", "status", "--task-id", "review"))
        self.assertEqual((status["next"], status["card_id"]), ("await_user_approval", card["card_id"]))

    def test_legacy_team_does_not_block_single_worker_decision(self):
        case = self.fixture(test_joint_review.JointReviewTests)
        case.integrate()
        self.legacy_team(case.f, "review")
        result = json.loads(case.decide("reject"))
        self.assertEqual(result["delivery"]["accepted"], "rejected")
        case.f.assert_source_untouched()

    def test_legacy_team_allows_status_and_recovery_of_interrupted_joint_write(self):
        case = self.fixture(test_joint_recovery.JointRecoveryTests)
        self.legacy_team(case.case, "paired")
        case.interrupt()
        self.assertEqual(case.command("status")["next"], "recover_apply")
        self.assertEqual(case.command("recover")["phase"], "rolled_back")
        case.case.assert_source_untouched()
