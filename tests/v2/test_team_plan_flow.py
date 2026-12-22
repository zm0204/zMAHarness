"""Exercise the complete offline Run and delivery chain under one team approval."""
from datetime import datetime
import json
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_joint_service
from mah import collaboration, delegate_workspace as dw, delivery_artifact, joint_service, team_plan, team_service
from mah.delivery_ledger import bind_joint_verification, joint_expiry
from mah.delivery_service import DeliveryService
from mah.ledger import DELEGATE_TEMPLATE, LedgerError, bound_scope, digest, dump
from mah.shared_discussion import Discussion
from mah.team_posts import render_discussion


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

    def snapshot(self, role, *, inputs=None):
        writes = list(FILES.values()) if role == "integration" else [FILES[role]]
        if inputs is None:
            inputs = self.status()["workers"][role]["inputs"] if role in team_plan.WORKERS else []
        return dw.prepare_snapshot(
            self.f.repo, role + "-" + uuid4().hex, sorted(self.f.original.keys() - set(writes)),
            [{"path": path, "action": "modify"} for path in writes],
            worktree_root=self.f.root / "snapshots", runs_root=self.f.manager.root,
            overlays=team_service._overlays(self.f.manager, inputs),
        )

    def status(self):
        return team_plan.team_status(self.ledger, self.grant)

    def launch(self, role, edits, *, scenario="success", **round_options):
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
            record = team_plan.derive_round(self.ledger, self.grant, participant=role, snapshot=snapshot,
                                            **round_options)
            task = record["task"]
            self.assertTrue(task.startswith(TASK))
            self.assertIn(role.encode(), task)

        card = json.loads(self.ledger.get_card(record["card_id"])["content_json"])
        scope, target = card["delivery_scope"], card["allowed_targets"][0]
        joint = scope["joint_task"]
        self.assertEqual(joint["joint_grant_id"], self.grant)
        self.assertEqual(joint["joint_card_id"], self.proposal["card_id"])
        self.assertEqual(joint["joint_card_sha256"], self.proposal["card_sha256"])
        self.assertEqual(target["adapter"], "fake")
        self.assertEqual(card["task_sha256"], dw._hash(task))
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

    def test_round_with_discussion_rechecks_card_and_run_hash_at_first_success(self):
        board = Discussion("team", "controller", ("worker-1", "worker-2"))
        instructions = "Update the UI."
        budget = team_plan.discussion_budget(self.ledger, self.grant, participant="worker-1",
                                             instructions=instructions)
        section = render_discussion(board, "worker-1", record_count=0, max_bytes=budget)
        run_id = self.launch("worker-1", {"ui.py": CHANGES["ui.py"]}, instructions=instructions,
                             discussion=dict(record_count=0, max_bytes=budget, sha256=section.sha256),
                             discussion_data=section.data)
        self.assertEqual(self.service.collect(run_id)["gate"], "ready")
        history = self.service.history(run_id)
        grant = self.ledger.get_grant(self.ledger.get_run(run_id)["grant_id"])
        card = json.loads(self.ledger.get_card(grant["card_id"])["content_json"])
        card["delivery_scope"]["joint_task"]["instructions"] = "Changed after dispatch."
        raw = dump(card)
        transition = self.ledger._transition

        def drift(db, run, state, **kwargs):
            self.assertEqual((run["run_id"], state), (run_id, "SUCCEEDED"))
            if field == "instructions":
                db.execute("UPDATE cards SET content_json=?,content_sha256=? WHERE card_id=?",
                           (raw, digest(raw), grant["card_id"]))
            else:
                db.execute("UPDATE runs SET task_sha256=? WHERE run_id=?", (digest("changed task"), run_id))
                run = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            return transition(db, run, state, **kwargs)

        for field in ("instructions", "task_sha256"):
            with self.subTest(field=field):
                with (patch.object(self.ledger, "_transition", side_effect=drift) as hook,
                      self.assertRaises(LedgerError)):
                    self.verify(run_id)
                hook.assert_called_once()
                self.assertEqual(self.service.history(run_id), history)
                self.assertEqual(self.ledger.get_run(run_id)["state"], "DELIVERED")
        self.verify(run_id)
        self.assertEqual(self.ledger.get_run(run_id)["state"], "SUCCEEDED")
        self.assertEqual(self.status()["workers"]["worker-1"]["latest"]["run_id"], run_id)

    def test_no_change_confirms_updated_upstream_and_integration_rechecks_snapshot_at_first_success(self):
        def accepted(role, text):
            run_id = self.launch(role, {FILES[role]: text})
            self.assertEqual(self.service.collect(run_id)["gate"], "ready")
            self.verify(run_id)
            return self.status()["workers"][role]["latest"]

        accepted("worker-1", "ui = 3\n")
        downstream = accepted("worker-2", CHANGES["contract.txt"])
        upstream = accepted("worker-1", CHANGES["ui.py"])
        self.assertEqual(self.status()["stale"], ["worker-2"])
        self.assertFalse(self.status()["can_integrate"])

        board = Discussion("team", "controller", ("worker-1", "worker-2"))
        board = board.post("team", "controller", self.f.now,
                           dict(kind="contract", summary="Keep the contract compatible.",
                                detail="Use the same response format.", approval_ref="synthetic"))
        section = render_discussion(board, "worker-2", record_count=1, max_bytes=4096)
        instructions = "Check the updated UI against the contract."
        confirmed = self.launch(
            "worker-2", {}, scenario="no_change", instructions=instructions,
            discussion=dict(record_count=section.record_count, max_bytes=len(section.data), sha256=section.sha256),
            discussion_data=section.data,
        )
        task = (self.f.manager.root / confirmed / "task.md").read_bytes()
        self.assertIn(instructions.encode(), task)
        self.assertIn(section.data, task)
        self.assertEqual(self.service.collect(confirmed)["state_reason"], "no_change")
        run, scope, snapshot, _ = self.service.context(confirmed)
        self.assertNotIn("Keep the contract compatible.", dump(scope))
        self.assertEqual(scope["joint_task"]["inputs"], [upstream, downstream])
        confirmation = dict(participant="worker-2", round=2, run_id=confirmed,
                            snapshot_receipt_sha256=snapshot.receipt_sha256)
        status = self.status()
        self.assertEqual(status["confirmations"], [confirmation])
        self.assertEqual(status["workers"]["worker-2"]["confirmation"], confirmation)
        self.assertEqual(status["workers"]["worker-2"]["latest"], downstream)
        self.assertEqual(status["stale"], [])
        self.assertTrue(status["can_integrate"])
        integrated = self.launch("integration", CHANGES)
        self.assertEqual(self.service.collect(integrated)["gate"], "ready")
        joint = self.service.context(integrated)[1]["joint_task"]
        self.assertEqual(joint["inputs"], [upstream, downstream])
        self.assertEqual(joint["confirmations"], [confirmation])

        # Only the confirming snapshot changes. Both original deliveries remain valid.
        supporting = self.ledger.get_grant(run["grant_id"])
        card = json.loads(self.ledger.get_card(supporting["card_id"])["content_json"])
        card["delivery_scope"]["snapshot"]["receipt_sha256"] = digest("different snapshot")
        raw = dump(card)
        transition = self.ledger._transition
        history = self.service.history(integrated)

        def drift(db, current, state, **kwargs):
            self.assertEqual((current["run_id"], state), (integrated, "SUCCEEDED"))
            db.execute("UPDATE cards SET content_json=?,content_sha256=? WHERE card_id=?",
                       (raw, digest(raw), supporting["card_id"]))
            db.execute("UPDATE grants SET dispatch_scope_json=? WHERE grant_id=?",
                       (dump(bound_scope(card, digest(raw))), supporting["grant_id"]))
            return transition(db, current, state, **kwargs)

        with (patch.object(self.ledger, "_transition", side_effect=drift),
              self.assertRaisesRegex(LedgerError, "confirmations")):
            self.verify(integrated)
        self.assertEqual(self.service.history(integrated), history)
        self.assertEqual(self.ledger.get_run(integrated)["state"], "DELIVERED")
        self.assertEqual(self.verify(integrated)[0]["status"], "passed")
        self.assertEqual(self.ledger.get_run(integrated)["state"], "SUCCEEDED")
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
