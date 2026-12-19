"""Deterministic handoffs, with synthetic Run and Delivery Ledger integration."""
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mah.audit import audit_run
from mah.fake_adapter import FakeAdapter
from mah.joint_ledger import observation, prepare_append, project
from mah.ledger import GrantLedger, LedgerError, digest, dump, timestamp
from mah.run_manager import RunManager
from mah.verifier import VerificationEvidence, Verifier


def at(seconds):
    return timestamp(datetime(2026, 12, 1, tzinfo=UTC) + timedelta(seconds=seconds))


REVIEW = dict(run_id="review-" + "1" * 32, grant_id="grant-a", template="review", task_sha256=digest("review"))
WRITE = dict(run_id="write-" + "2" * 32, grant_id="grant-b", template="delegate-implement",
             task_sha256=digest("write"))
SOURCE = digest("source")
READY = dict(phase="ready", step="tests", checkpoint_sha256=digest("verified controller work"))


def review(**changes):
    return dict(REVIEW, observed_at=at(1), state="SUCCEEDED", acceptance_status="ACCEPTED",
                dispatch_consumed=1, exit_code=0, result_sha256=digest("report"), process=None,
                task_evidence="verified", completion_evidence="verified", delivery=None,
                integrity=dict(archive=None, source=None, result="consistent")) | changes


def write(**changes):
    delivery = dict(run_id=WRITE["run_id"], delivery_id="delivery-1", receipt_sha256=digest("seal"),
                    seq=5, check_id="check-1", gate="ready", verified=True, verified_at=at(1), validity="valid",
                    accepted="accepted")
    return review(**WRITE, delivery=delivery, integrity=dict(archive="consistent", source="unchanged", result=None),
                  result_sha256=digest("patch")) | changes


def running(**changes):
    return review(state="RUNNING", acceptance_status="PENDING", process="alive", result_sha256=None,
                  exit_code=None, completion_evidence="missing",
                  integrity=dict.fromkeys(("archive", "source", "result"))) | changes


class JointLedgerTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.open(a=REVIEW)

    def open(self, **workers):
        self.events = []
        self.record("opened", dict(task_sha256=digest("joint"), source_sha256=SOURCE,
                                   max_age_seconds=10, workers=workers), t=0)

    def record(self, kind, payload, *, t=1, **options):
        params = dict(task_id="task", operation_id=f"op:{len(self.events)}", ts=at(t),
                      expected_seq=len(self.events), actor={"observed": "mah", "progress": "adapter"}.get(
                          kind, "controller"), kind=kind, payload=payload)
        event = prepare_append(self.events, **(params | options))
        if event:
            self.events.append(event)
        return event

    def view(self, t=1, source=SOURCE):
        return project(self.events, now=at(t), source_sha256=source)

    def test_interrupt_and_restart_preserve_each_live_run_and_checkpoint(self):
        self.open(read=REVIEW, edit=WRITE)
        self.record("checkpoint", dict(READY, phase="working"))
        self.record("observed", running())
        self.record("progress", dict(run_id=REVIEW["run_id"], step="inspect"))
        view = self.view()
        self.assertEqual(view["action"], "reconcile")
        self.assertIs(view["controller"]["running"], True)
        self.assertIsNone(view["workers"]["edit"]["running"])
        self.assertEqual(view["workers"]["edit"]["reason"], "run_unobserved")
        self.record("checkpoint", dict(READY, phase="interrupted"), t=2)
        self.events = json.loads(dump(self.events))
        view = self.view(2)
        self.assertFalse(view["can_integrate"])
        self.assertEqual(view["controller"]["checkpoint_sha256"], READY["checkpoint_sha256"])
        self.assertIs(view["controller"]["running"], False)
        worker = view["workers"]["read"]
        self.assertEqual((worker["running"], worker["action"], worker["progress"]["step"]), (True, "wait", "inspect"))
        self.record("checkpoint", READY, t=3)
        self.record("observed", review(observed_at=at(3)), t=3)
        self.record("observed", write(observed_at=at(3)), t=3)
        self.assertTrue(self.view(3)["can_integrate"])

    def test_replay_is_a_noop_even_after_other_events_and_cannot_renew_liveness(self):
        self.record("checkpoint", READY)
        row = self.record("observed", running())
        self.record("progress", dict(run_id=REVIEW["run_id"], step="done"), t=10)
        original = deepcopy(self.events)
        self.assertIsNone(self.record("observed", running(), t=11, operation_id=row["operation_id"], expected_seq=2))
        self.assertEqual(self.events, original)
        self.events += [deepcopy(row)]
        view = self.view(11)
        self.assertEqual(view["seq"], 4)
        self.assertEqual(view["workers"]["a"]["reason"], "observation_expired")
        self.assertIsNone(view["workers"]["a"]["running"])
        self.assertFalse(view["can_integrate"])

    def test_operation_content_and_expected_sequence_are_both_enforced(self):
        row = self.record("checkpoint", READY)
        for change in (dict(payload=dict(READY, phase="working")), dict(task_id="other"),
                       dict(actor="adapter"), dict(kind="progress")):
            with self.subTest(change=change), self.assertRaises(LedgerError):
                args = dict(kind="checkpoint", payload=READY, operation_id=row["operation_id"]) | change
                self.record(**args)
        with self.assertRaises(LedgerError):
            self.record("observed", review(), expected_seq=1)
        with self.assertRaises(LedgerError):
            self.record("observed", review(), expected_seq=True)
        self.assertEqual(len(self.events), 2)

    def test_damaged_or_mixed_stream_cannot_recover_a_successful_prefix(self):
        self.record("checkpoint", READY)
        row = self.record("observed", review())
        for change in (dict(seq=5), dict(seq=True), dict(schema_version=True), dict(task_id="other"),
                       dict(ts=at(0)), dict(ts=at(2)), dict(ts="2026-12-01"), dict(actor="adapter"),
                       dict(kind="unknown"), dict(payload=review(extra="unexpected"))):
            with self.subTest(change=change), self.assertRaises(LedgerError):
                project([*self.events[:-1], row | change], now=at(1), source_sha256=SOURCE)
        for history in ([], self.events[1:], self.events[::-1], self.events + [row | dict(ts=at(2))]):
            with self.assertRaises(LedgerError):
                project(history, now=at(2), source_sha256=SOURCE)

    def test_fixed_participants_and_actor_boundaries(self):
        for change in (dict(run_id=WRITE["run_id"]), dict(grant_id="other"), dict(template="research"),
                       dict(task_sha256=digest("other")), dict(result_sha256="bad"), dict(exit_code=False),
                       dict(dispatch_consumed=True), dict(process="ok"), dict(observed_at=at(2))):
            with self.subTest(change=change), self.assertRaises(LedgerError):
                self.record("observed", review(**change))
        for kind, payload in (("observed", review()), ("checkpoint", READY),
                              ("progress", dict(run_id=WRITE["run_id"], step="done")),
                              ("progress", dict(run_id=REVIEW["run_id"], step="ok", accepted=True))):
            with self.assertRaises(LedgerError):
                self.record(kind, payload, actor="adapter")
        for workers in ({}, dict(first=REVIEW, second=REVIEW), dict(a=REVIEW | {"private": "text"})):
            with self.assertRaises(LedgerError):
                self.open(**workers)

    def test_external_head_prevents_replaying_an_older_ready_prefix(self):
        self.record("checkpoint", READY)
        self.record("observed", review())
        self.record("checkpoint", dict(READY, phase="interrupted"))
        options = dict(now=at(1), source_sha256=SOURCE, task_id="task", expected_seq=4)
        self.assertFalse(project(self.events, **options)["can_integrate"])
        for rows, changes in ((self.events[:-1], {}), (self.events, dict(task_id="other")),
                              (self.events, dict(expected_seq=True))):
            with self.assertRaises(LedgerError):
                project(rows, **(options | changes))

    def test_late_progress_and_conflicting_verification_cannot_confirm_success(self):
        self.record("observed", review())
        with self.assertRaises(LedgerError):
            self.record("progress", dict(run_id=REVIEW["run_id"], step="working"))
        verification = REVIEW | dict(result_sha256=review()["result_sha256"], decision="verified")
        for change in (dict(run_id=WRITE["run_id"]), dict(task_sha256=digest("other")),
                       dict(result_sha256=digest("other")), dict(decision="pending")):
            with self.assertRaises(LedgerError):
                observation(review(verification=verification | change), observed_at=at(1))

    def test_controller_and_worker_age_independently_at_the_exact_deadline(self):
        self.record("checkpoint", READY)
        self.record("observed", review(observed_at=at(2)), t=2)
        self.assertTrue(self.view(10.999999)["can_integrate"])
        expired = self.view(11)
        self.assertEqual(expired["controller"]["reason"], "checkpoint_expired")
        self.assertEqual(expired["workers"]["a"]["action"], "ready")
        self.record("checkpoint", READY, t=12)
        self.record("observed", review(observed_at=at(2)), t=12)
        self.assertEqual(self.view(12)["workers"]["a"]["reason"], "observation_expired")
        self.record("observed", review(observed_at=at(12)), t=12)
        self.assertTrue(self.view(12)["can_integrate"])
        for source in (None, digest("new head")):
            self.assertEqual(self.view(12, source)["action"], "reconcile")
        with self.assertRaises(LedgerError):
            self.record("observed", review(), t=12)

    def test_no_active_or_uncertain_state_grants_permission_to_launch(self):
        for state in ("RESERVED", "PREPARED", "LAUNCHING", "RUNNING", "TIMED_OUT", "SUBMISSION_UNKNOWN",
                      "FAILED_PRE_SUBMIT", "CANCELLED", "FAILED", "ABANDONED"):
            with self.subTest(state=state):
                self.open(a=REVIEW)
                self.record("checkpoint", READY)
                refund = state in ("CANCELLED", "FAILED_PRE_SUBMIT")
                self.record("observed", running(state=state, process=None if refund else "unknown",
                                                dispatch_consumed=0 if refund else 1))
                view = self.view()
                self.assertEqual(view["action"], "reconcile")
                self.assertEqual(view["workers"]["a"]["action"], "reconcile")
                self.assertFalse(view["can_integrate"])

    def test_verified_result_and_adoption_are_separate(self):
        self.record("checkpoint", READY)
        self.record("observed", running())
        self.record("observed", review(state="COLLECTING", acceptance_status="PENDING"))
        self.assertEqual(self.view()["workers"]["a"]["action"], "collect")
        self.record("observed", review(acceptance_status="PENDING"))
        self.assertEqual(self.view()["workers"]["a"]["action"], "decide")
        self.record("observed", review(acceptance_status="REJECTED"))
        self.assertEqual(self.view()["action"], "reconcile")
        with self.assertRaises(LedgerError):
            self.record("observed", review())

    def test_missing_or_contradictory_evidence_never_promotes_a_run(self):
        for change in (dict(task_evidence="mismatch"), dict(completion_evidence="missing_result"),
                       dict(exit_code=1), dict(result_sha256=None), dict(dispatch_consumed=0),
                       dict(process="alive"), dict(state="COLLECTING"), dict(state="DELIVERED"),
                       dict(acceptance_status="MERGED"), dict(acceptance_status="DISCARDED"),
                       dict(integrity=dict(archive=None, source=None, result="mismatch"))):
            with self.subTest(change=change):
                self.open(a=REVIEW)
                self.record("checkpoint", READY)
                self.record("observed", review(**change))
                self.assertEqual(self.view()["action"], "reconcile")
                self.assertIsNone(self.view()["basis_sha256"])

    def test_cannot_rewrite_past_receipts(self):
        self.record("observed", review())
        for change in (dict(state="RUNNING"), dict(result_sha256=digest("replacement")),
                       dict(exit_code=1), dict(acceptance_status="PENDING")):
            with self.assertRaises(LedgerError):
                self.record("observed", review(**change))

    def test_after_timeout_only_a_new_ledger_observation_can_resume(self):
        self.record("observed", running(state="TIMED_OUT", process="unknown"))
        self.record("progress", dict(run_id=REVIEW["run_id"], step="working"))
        self.assertEqual(self.view()["workers"]["a"]["action"], "reconcile")
        self.record("observed", running(observed_at=at(2)), t=2)
        self.assertEqual(self.view(2)["workers"]["a"]["action"], "wait")

    def test_wait_requires_a_bound_fresh_process_and_no_conflicting_output(self):
        self.record("checkpoint", READY)
        self.record("observed", running(state="LAUNCHING"))
        self.assertIsNone(self.view()["workers"]["a"]["running"])
        self.record("observed", running())
        self.assertEqual(self.view()["action"], "wait")
        self.record("observed", running(state="TIMED_OUT"))
        self.assertTrue(self.view()["workers"]["a"]["running"])
        self.assertEqual(self.view()["action"], "reconcile")
        self.record("observed", running(integrity=dict(archive=None, source=None, result="mismatch")))
        self.assertEqual(self.view()["action"], "reconcile")

    def test_cross_run_delivery_and_out_of_window_observations_rejected(self):
        other = WRITE | dict(run_id="other-" + "3" * 32)
        self.open(a=WRITE, b=other)
        d = write()["delivery"]
        self.record("observed", write())
        for p in (write(**other, delivery=dict(d, run_id=other["run_id"])),
                  write(delivery=dict(d, verified_at=at(2))), write(observed_at=at(-1), delivery=None)):
            with self.assertRaises(LedgerError):
                self.record("observed", p)
        self.assertFalse(self.view()["can_integrate"])

    def test_continuing_only_controller_work_cannot_mask_a_worker_or_debit_conflict(self):
        self.record("checkpoint", dict(READY, phase="working"))
        self.record("observed", review())
        self.assertEqual(self.view()["action"], "continue")
        self.record("checkpoint", dict(READY, phase="blocked"))
        self.assertEqual(self.view()["action"], "reconcile")
        self.open(a=REVIEW)
        self.record("observed", running(dispatch_consumed=0))
        with self.assertRaises(LedgerError):
            self.record("observed", review())


    def test_delivery_gate_verification_and_decision_are_independent(self):
        self.open(a=WRITE)
        self.record("checkpoint", READY)
        d = write()["delivery"]
        for seq, state, gate, verified, accepted, expected in (
                (2, "COLLECTING", "pending", False, "pending", "check"),
                (3, "DELIVERED", "blocked", False, "pending", "reconcile"),
                (4, "DELIVERED", "ready", False, "pending", "verify"),
                (5, "SUCCEEDED", "ready", True, "pending", "decide"),
                (6, "SUCCEEDED", "ready", True, "accepted", "ready")):
            delivery = dict(d, seq=seq, gate=gate, verified=verified, verified_at=at(1) if verified else None,
                            accepted=accepted)
            self.record("observed", write(state=state, acceptance_status=accepted.upper(), delivery=delivery))
            self.assertEqual(self.view()["workers"]["a"]["action"], expected)
            self.assertEqual(self.view()["can_integrate"], expected == "ready")

    def test_stale_after_success_is_not_revivable(self):
        self.open(a=WRITE)
        self.record("checkpoint", READY)
        self.record("observed", write())
        self.assertTrue(self.view()["can_integrate"])
        d = write()["delivery"]
        for change in (dict(seq=4), dict(gate="blocked"), dict(seq=6, check_id="other"),
                       dict(delivery_id="other"), dict(receipt_sha256=digest("other")),
                       dict(run_id=REVIEW["run_id"]), dict(verified=1)):
            with self.subTest(change=change), self.assertRaises(LedgerError):
                self.record("observed", write(delivery=d | change))
        self.record("observed", write(delivery=dict(d, seq=6, validity="stale", gate="blocked")))
        self.assertEqual(self.view()["workers"]["a"]["reason"], "delivery_not_valid")
        self.assertFalse(self.view()["can_integrate"])
        with self.assertRaises(LedgerError):
            self.record("observed", write(delivery=dict(d, seq=7)))

    def test_accepted_alone_does_not_override_bad_delivery_evidence(self):
        d = write()["delivery"]
        for delivery in (None, dict(d, verified=False, verified_at=None), dict(d, seq=1), dict(d, verified_at=None),
                         dict(d, accepted="pending"), dict(d, accepted="rejected"),
                         dict(d, gate="blocked"), dict(d, gate="pending"), dict(d, check_id=None),
                         dict(d, validity="invalid"), dict(d, validity="discarded")):
            with self.subTest(delivery=delivery):
                self.open(a=WRITE)
                self.record("checkpoint", READY)
                self.record("observed", write(delivery=delivery))
                self.assertEqual(self.view()["action"], "reconcile")

    def test_intent_before_effect_requires_reconciliation_even_on_replay(self):
        self.record("checkpoint", READY)
        self.record("observed", review())
        intent = dict(source_sha256=SOURCE, basis_sha256=self.view()["basis_sha256"])
        receipt = intent | dict(receipt_sha256=digest("applied"))
        with self.assertRaises(LedgerError):
            self.record("integrated", receipt)
        with self.assertRaises(LedgerError):
            self.record("integration_started", intent | dict(source_sha256=digest("other")))
        first = self.record("integration_started", intent)
        self.events = json.loads(json.dumps(self.events))
        self.assertIsNone(self.record("integration_started", intent, operation_id=first["operation_id"]))
        self.assertEqual(self.view()["reason"], "integration_unconfirmed")
        self.assertFalse(self.view()["can_integrate"])
        with self.assertRaises(LedgerError):
            self.record("integration_started", intent)
        with self.assertRaises(LedgerError):
            self.record("integrated", receipt | dict(basis_sha256=digest("wrong")))
        with self.assertRaises(LedgerError):
            self.record("integrated", receipt, t=11)
        self.record("checkpoint", READY, t=11)
        self.record("observed", review(observed_at=at(11)), t=11)
        self.record("integrated", receipt, t=11)
        self.assertEqual(self.view(11)["action"], "complete")
        self.assertFalse(self.view(11)["can_integrate"])
        with self.assertRaises(LedgerError):
            self.record("integrated", receipt, t=11)
        self.assertEqual(self.view(21)["action"], "reconcile")
        self.assertEqual(self.view(11, digest("changed"))["action"], "reconcile")
        self.assertEqual(self.view(21)["receipt_sha256"], receipt["receipt_sha256"])

    def test_intent_cannot_complete_against_different_controller_work(self):
        self.record("checkpoint", READY)
        self.record("observed", review())
        intent = dict(source_sha256=SOURCE, basis_sha256=self.view()["basis_sha256"])
        self.record("integration_started", intent)
        self.record("checkpoint", dict(READY, checkpoint_sha256=digest("new")))
        self.assertEqual(self.view()["reason"], "integration_evidence_changed")
        with self.assertRaises(LedgerError):
            self.record("integrated", intent | dict(receipt_sha256=digest("wrong")))

    def test_observation_binds_live_process_and_strips_unrelated_data(self):
        private = "private-marker"
        process = dict(pid=21, identity=private)
        status = running(pid=21, process_evidence=dict(status="alive", recorded=process), conversation_id=private)
        self.record("observed", observation(status, observed_at=at(1)))
        self.assertNotIn(private, dump(self.view()))
        self.assertNotIn(private, dump(self.events))
        for changed in (dict(pid=3), dict(process_evidence=dict(status="alive", recorded=None))):
            with self.assertRaises(LedgerError):
                observation(status | changed, observed_at=at(1))
        for state in ("gone", "reused", "unknown", "missing"):
            status["process_evidence"]["status"] = state
            self.record("observed", observation(status, observed_at=at(1)))
            self.assertEqual(self.view()["workers"]["a"]["action"], "reconcile")

    def test_mixed_audit_and_delivery_reads_are_rejected(self):
        run = write()
        d = run["delivery"]
        audit = dict(run=run, integrity=run["integrity"], delivery=d)
        for change in (dict(run=review()), dict(run=dict(run, result_sha256=digest("other"))),
                       dict(delivery=dict(d, receipt_sha256=digest("other"))), dict(delivery=None)):
            with self.assertRaises(LedgerError):
                observation(run, observed_at=at(1), delivery=d, audit=audit | change)
        self.open(a=WRITE)
        self.record("checkpoint", READY)
        self.record("observed", observation(run, observed_at=at(1), delivery=d))
        self.assertFalse(self.view()["can_integrate"])

    def test_projection_does_not_alias_input_or_perform_io(self):
        payload = review()
        self.record("checkpoint", READY)
        self.record("observed", payload)
        original = deepcopy(self.events)
        payload["integrity"]["result"] = "missing"
        with (patch("builtins.open", side_effect=AssertionError),
              patch("sqlite3.connect", side_effect=AssertionError),
              patch("subprocess.Popen", side_effect=AssertionError),
              patch("socket.create_connection", side_effect=AssertionError)):
            view = self.view()
            view["workers"]["a"]["integrity"]["result"] = "missing"
            self.assertTrue(self.view()["can_integrate"])
        self.assertEqual(original, self.events)

    def test_real_read_only_ledger_replay_never_spends_another_dispatch(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        db = root / "ledger.sqlite3"
        ledger = GrantLedger(db)
        manager = RunManager(ledger)
        card = ledger.create_card("card", repo_root=root, task_key="review", trigger_ids=["T2"],
            prepare_mode="explicit", allowed_templates=["review"], max_dispatches=1, ttl_minutes=10,
            allowed_targets=[dict(adapter="fake", model="toy", effort_max="low")])
        grant = ledger.approve("card", card, via="manual_cli")
        self.open(a=REVIEW | dict(grant_id=grant))
        self.record("checkpoint", READY)
        run = REVIEW["run_id"]
        FakeAdapter(payload={"findings": []}).dispatch(manager, grant, run, repo_root=root, template="review",
                                                       model="toy", effort="low", task=b"review")

        def observe():
            status = manager.status(run)
            self.record("observed", observation(status, observed_at=at(1), audit=audit_run(db, run)))
            return self.view()["workers"]["a"]["action"]

        self.assertEqual(observe(), "collect")
        evidence = VerificationEvidence(task_sha256=REVIEW["task_sha256"], confirmed=True, workspace_changed=False,
            reviewed_findings=0, result_sha256=sha256((manager.root / run / "result.json").read_bytes()).hexdigest())
        Verifier(manager).verify(run, evidence=evidence)
        self.assertEqual(observe(), "decide")
        manager.record_acceptance(run, accepted=True, reason="reviewed")
        self.assertEqual(observe(), "ready")
        before = db.read_bytes()
        with patch.object(FakeAdapter, "dispatch", side_effect=AssertionError):
            for _ in range(3):
                self.events = json.loads(dump(self.events))
                self.assertTrue(self.view()["can_integrate"])
        self.assertEqual(before, db.read_bytes())
        self.assertEqual(ledger.get_grant(grant)["used_dispatches"], 1)
        (manager.root / run / "result.json").write_bytes(b"tampered")
        self.assertEqual(observe(), "reconcile")

    def test_real_delivery_ledger_recheck_after_adoption_and_source_drift(self):
        import test_delivery_service

        fixture = test_delivery_service.DeliveryServiceTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.now = datetime.fromisoformat(at(1))
        result = fixture.dispatch()
        run = fixture.run_id
        self.open(a=dict(WRITE, grant_id=fixture.grant, run_id=run, task_sha256=result["task_sha256"]))
        self.record("checkpoint", READY)

        def observe():
            self.record("observed", observation(fixture.manager.status(run), observed_at=at(1),
                        delivery=fixture.service.journal.show(run), audit=audit_run(fixture.ledger.database, run)))
            return self.view()["workers"]["a"]["action"]

        self.assertEqual(observe(), "verify")
        fixture.service.verify(run, fixture.evidence()[0])
        self.assertEqual(observe(), "decide")
        fixture.decide()
        self.assertEqual(observe(), "ready")
        (fixture.repo / "answer.txt").write_bytes(b"unrelated edit\n")
        self.assertEqual(observe(), "reconcile")
        self.assertFalse(self.view()["can_integrate"])


if __name__ == "__main__":
    unittest.main()
