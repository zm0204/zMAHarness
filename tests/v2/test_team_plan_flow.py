"""Exercise the complete offline Run and delivery chain under one team approval."""
from datetime import datetime
import json
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_joint_service
from mah import collaboration, delegate_workspace as dw, delivery_artifact, joint_service, team_plan
from mah.delivery_ledger import bind_joint_verification, joint_expiry
from mah.delivery_service import DeliveryService
from mah.ledger import DELEGATE_TEMPLATE, LedgerError


FILES = {"controller": "src/api.py", "worker-1": "ui.py", "worker-2": "contract.txt"}
CHANGES = {"src/api.py": "api = 2\n", "ui.py": "ui = 2\n", "contract.txt": "v2\n"}
TASK = b"Update API, UI and contract together."
REVIEW = dw._hash(b"synthetic local review")


class TeamDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.f = f = test_joint_service.JointServiceTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.ledger = f.ledger
        self.service = DeliveryService(f.manager)
        check = test_joint_service.CHECK_BOTH + "; assert Path('contract.txt').read_bytes() == b'v2\\n'"
        self.proposal = team_plan.propose_team(
            self.ledger, controller=self.snapshot("controller"), task_id="team", task=TASK,
            workers=[{"participant": "worker-1", "write_scope": ["ui.py"]},
                     {"participant": "worker-2", "write_scope": ["contract.txt"], "depends": ["worker-1"]}],
            shared=["unselected.txt"],
            integration_acceptance_plan=[{"test_id": "combined", "argv": [sys.executable, "-I", "-B", "-c", check]}],
        )
        self.grant = self.ledger.approve(self.proposal["card_id"], self.proposal["card_sha256"], via="codex_prompt")

    def snapshot(self, role):
        writes = list(FILES.values()) if role == "integration" else [FILES[role]]
        return dw.prepare_snapshot(
            self.f.repo, role + "-" + uuid4().hex, sorted(self.f.original.keys() - set(writes)),
            [{"path": path, "action": "modify"} for path in writes],
            worktree_root=self.f.root / "snapshots", runs_root=self.f.manager.root,
        )

    def status(self):
        return team_plan.team_status(self.ledger, self.grant)

    def launch(self, role, edits, *, scenario="success"):
        self.f.tick()
        snapshot = self.snapshot(role)
        manager, run_id = self.f.manager, snapshot.run_id
        if role == "integration":
            review = self.f.root / "local-review"
            review.mkdir()
            record = team_plan.derive_integration(
                self.ledger, self.grant, snapshot=snapshot, integrated_review_sha256=REVIEW,
                integrated_review_path=str(review),
            )
            task = joint_service._integration_task("team", REVIEW)
        else:
            record = team_plan.derive_round(self.ledger, self.grant, participant=role, snapshot=snapshot)
            task = TASK

        card = json.loads(self.ledger.get_card(record["card_id"])["content_json"])
        scope, target = card["delivery_scope"], card["allowed_targets"][0]
        joint = scope["joint_task"]
        self.assertEqual(joint["joint_grant_id"], self.grant)
        self.assertEqual(joint["joint_card_id"], self.proposal["card_id"])
        self.assertEqual(joint["joint_card_sha256"], self.proposal["card_sha256"])
        self.assertEqual(target["adapter"], "fake")
        self.ledger.check_and_reserve(
            record["grant_id"], run_id, repo_root=self.f.repo, template=DELEGATE_TEMPLATE,
            adapter="fake", model=target["model"], effort=target["effort_max"],
            workspace_kind="disposable_worktree", workspace_path=snapshot.workspace,
            task_sha256=dw._hash(task), timeout_seconds=card["timeout_seconds"],
        )
        authorization = delivery_artifact._authorization(dict(self.ledger.get_run(run_id)) | {
            "card_sha256": record["card_sha256"], "permission_profile_sha256": dw._digest(scope["profile"]),
            "delivery_limits": scope["limits"],
        }, snapshot)
        invocation = dw.canonical({
            "run_id": run_id, "task_sha256": dw._hash(task), "template": DELEGATE_TEMPLATE,
            "cwd": str(snapshot.workspace), "workspace_path": str(snapshot.workspace),
            "workspace_format": scope["workspace_format"], "snapshot_receipt_sha256": snapshot.receipt_sha256,
            "authorization_sha256": dw._digest(authorization), "timeout_s": card["timeout_seconds"],
            "synthetic": True,
        })
        manager.prepare(run_id, task)
        manager.claim_launch(run_id, invocation=invocation)
        collaboration._run_offline_writer(
            manager, run_id=run_id, workspace=snapshot.workspace, task_sha256=dw._hash(task),
            timeout_seconds=card["timeout_seconds"], invocation_hash=dw._hash(invocation),
            edits=edits, scenario=scenario, summary="Synthetic team edits",
        )
        return run_id

    def verify(self, run_id):
        self.f.tick()
        run, scope, _, _ = self.service.context(run_id)
        return joint_service._verify(self.f.manager, self.f.storage, "team", run_id,
                                     task_sha256=run["task_sha256"], plan=scope["acceptance_plan"])

    def assert_parent_rechecked(self, run_id):
        # Revoke after the verified event is inserted, just before the Run transition.
        # Both records must roll back in the same transaction.
        transition = self.ledger._transition
        expiry = datetime.fromisoformat(self.ledger.get_grant(self.grant)["expires_at"])
        history = self.service.history(run_id)
        self.assertEqual(history[-1]["kind"], "check_finished")

        def revoke(db, run, state, **kwargs):
            self.assertEqual(state, "SUCCEEDED")
            self.assertTrue(db.in_transaction)
            self.assertEqual(db.execute("SELECT kind FROM delivery_events WHERE delivery_id=? "
                                        "ORDER BY seq DESC LIMIT 1", (run_id,)).fetchone()[0], "verified")
            if cause == "expired":
                self.f.now = expiry
            else:
                db.execute("UPDATE grants SET status=? WHERE grant_id=?", (cause, self.grant))
            return transition(db, run, state, **kwargs)

        for cause in ("expired", "CLOSED", "SUPERSEDED"):
            with self.subTest(run_id=run_id, cause=cause):
                before = self.f.now
                with (patch.object(self.ledger, "_transition", side_effect=revoke) as hook,
                      self.assertRaises(LedgerError)):
                    self.verify(run_id)
                hook.assert_called_once()
                self.f.now = before
                self.assertEqual(self.ledger.get_run(run_id)["state"], "DELIVERED")
                self.assertEqual(self.service.history(run_id), history)

    def assert_no_author_decision(self, run_id):
        history = self.service.history(run_id)
        verified = history[-1]["payload"]
        for decision in ("accept", "reject", "accept_and_apply"):
            with self.subTest(run_id=run_id, decision=decision):
                payload = dict(decision=decision, reason="synthetic", approved_via="codex_prompt",
                               decision_ref="final:offline", decision_sha256=dw._digest(decision),
                               verification_receipt_sha256=(None if decision == "reject" else
                                                            verified["verification_receipt_sha256"]))
                if decision == "accept_and_apply":
                    payload["expires_at"] = joint_expiry(verified["verified_at"])
                with self.assertRaisesRegex(LedgerError, "團隊"):
                    self.service._append(run_id, "decision", payload, actor="user")
                self.assertEqual(self.ledger.get_run(run_id)["acceptance_status"], "PENDING")
                self.assertEqual(self.service.history(run_id), history)

    def test_one_approval_through_both_rounds_and_integration_rechecks_at_first_success(self):
        with patch.object(self.ledger, "approve", side_effect=AssertionError("second approval")):
            first = self.launch("worker-1", {"ui.py": CHANGES["ui.py"]})
            self.assertEqual(self.service.collect(first)["gate"], "ready")
            self.assertFalse(self.status()["workers"]["worker-2"]["can_dispatch"])
            self.assert_parent_rechecked(first)
            self.verify(first)
            self.assert_no_author_decision(first)
            latest = self.status()["workers"]["worker-1"]["latest"]
            self.assertEqual(latest, {"participant": "worker-1", "round": 1, "run_id": first,
                                      "receipt_sha256": self.service.result(first)["delivery"]["receipt_sha256"]})
            self.assertEqual(self.status()["workers"]["worker-2"]["inputs"], [latest])
            empty = self.launch("worker-1", {}, scenario="no_change")
            result = self.service.collect(empty)
            self.assertEqual((result["state"], result["state_reason"], result["delivery"]),
                             ("FAILED", "no_change", None))
            status = self.status()
            self.assertFalse(status["stopped"])
            worker = status["workers"]["worker-1"]
            self.assertEqual((worker["used"], worker["remaining"], worker["latest"]), (2, 0, latest))

            second = self.launch("worker-2", {"contract.txt": CHANGES["contract.txt"]})
            self.assertEqual(self.service.collect(second)["gate"], "ready")
            self.assertFalse(self.status()["can_integrate"])
            self.verify(second)
            self.assertTrue(self.status()["can_integrate"])

            integrated = self.launch("integration", CHANGES)
            self.assertEqual(self.service.collect(integrated)["gate"], "ready")
            self.assertFalse(self.status()["workers"]["worker-2"]["can_dispatch"])
            self.assertFalse(self.status()["can_integrate"])
            self.assert_parent_rechecked(integrated)
            self.assertEqual(self.verify(integrated)[0]["status"], "passed")
            self.assertEqual(self.ledger.get_run(integrated)["state"], "SUCCEEDED")
            self.assert_no_author_decision(integrated)
        self.f.assert_source_untouched()

    def assert_stopped(self, run_id):
        status = self.status()
        self.assertTrue(status["stopped"])
        self.assertEqual((status["stop_reason"], status["failed_runs"]), ("failed", [run_id]))
        self.assertEqual(status["workers"]["worker-1"]["remaining"], 1)
        self.assertFalse(status["workers"]["worker-1"]["can_dispatch"])
        self.assertFalse(status["workers"]["worker-2"]["can_dispatch"])
        self.assertFalse(status["can_integrate"])
        self.f.assert_source_untouched()

    def assert_collection_failure(self, edits):
        run_id = self.launch("worker-1", edits)
        with self.assertRaises(LedgerError):
            self.service.collect(run_id)
        result = self.service.result(run_id)
        self.assertEqual((result["state"], result["state_reason"], result["delivery"]),
                         ("FAILED", "delivery_collection_failed", None))
        self.assert_stopped(run_id)

    def test_declared_change_without_new_bytes_stops_team(self):
        self.assert_collection_failure({"ui.py": self.f.original["ui.py"].decode()})

    def test_editing_another_workers_file_stops_team(self):
        self.assert_collection_failure({"contract.txt": CHANGES["contract.txt"]})

    def test_failed_controller_verification_stops_team(self):
        run_id = self.launch("worker-1", {"ui.py": CHANGES["ui.py"]})
        self.assertEqual(self.service.collect(run_id)["gate"], "ready")
        verify = DeliveryService.verify

        def decline(service, run_id, evidence, *, executed, **kwargs):
            review = dw.canonical(json.loads(executed) | {"confirmed": False})
            evidence.write_bytes(review)
            with bind_joint_verification(run_id, review):
                return verify(service, run_id, evidence, executed=review, **kwargs)

        with patch.object(DeliveryService, "verify", decline):
            self.verify(run_id)
        result = self.service.result(run_id)
        self.assertEqual((result["state"], result["state_reason"]), ("FAILED", "verification_failed"))
        self.assertEqual(self.service.history(run_id)[-1]["kind"], "discarded")
        self.assert_stopped(run_id)
