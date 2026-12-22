"""A collected empty round can confirm a delivery against newer upstream inputs."""
from copy import deepcopy
import json
import unittest

import test_team_plan as fixtures
from mah import team_plan
from mah.db import transaction
from mah.ledger import LedgerError, bound_scope, digest, dump

UPSTREAM, DOWNSTREAM = team_plan.WORKERS


class ConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.TeamPlanTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()

    def no_change(self, role):
        f = self.f
        run_id = f.ledger.check_and_reserve(**f.derive(role))
        # Supply the same evidence as the collector, without creating a delivery.
        with transaction(f.ledger.database) as db:
            db.execute("UPDATE runs SET state='COLLECTING',exit_code=0 WHERE run_id=?", (run_id,))
            run = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            f.ledger._transition(db, run, "FAILED", reason="no_change",
                                 evidence={"no_change_execution_sha256": digest("synthetic execution")})
        return run_id

    def stale_delivery(self, upstream_rounds=2, downstream_rounds=2):
        f = self.f
        f.approve(workers=[fixtures.WORKERS[0] | dict(max_rounds=upstream_rounds),
                           fixtures.WORKERS[1] | dict(max_rounds=downstream_rounds, depends=[UPSTREAM])])
        f.finish(UPSTREAM)
        f.finish(DOWNSTREAM)
        f.finish(UPSTREAM)
        self.assertEqual(f.status()["stale"], [DOWNSTREAM])
        self.assertEqual(f.status()["integration_reason"], "stale")

    def card(self, args):
        grant = self.f.ledger.get_grant(args["grant_id"])
        return json.loads(self.f.ledger.get_card(grant["card_id"])["content_json"])

    def test_no_change_confirms_current_inputs_and_preserves_delivery(self):
        self.stale_delivery()
        f = self.f
        before = f.status()["integration_inputs"]
        run_id = self.no_change(DOWNSTREAM)
        expected = dict(participant=DOWNSTREAM, round=2, run_id=run_id, snapshot_receipt_sha256=digest(run_id))
        status = f.status()
        worker = status["workers"][DOWNSTREAM]
        self.assertEqual((worker["used"], worker["remaining"], worker["latest"]), (2, 0, before[1]))
        self.assertEqual(worker["confirmation"], expected)
        self.assertFalse(worker["stale"])
        self.assertEqual(status["stale"], [])
        self.assertTrue(status["can_integrate"])
        self.assertEqual(status["integration_inputs"], before)
        self.assertEqual(status["confirmations"], [expected])
        args = f.derive("integration", inputs=before, confirmations=[expected])
        joint = self.card(args)["delivery_scope"]["joint_task"]
        self.assertEqual(joint["inputs"], before)
        self.assertEqual(joint["confirmations"], [expected])
        f.ledger.check_and_reserve(**args)

    def test_new_upstream_delivery_invalidates_confirmation_and_pending_integration_card(self):
        self.stale_delivery(upstream_rounds=3)
        f = self.f
        self.no_change(DOWNSTREAM)
        args = f.derive("integration")
        f.finish(UPSTREAM)
        status = f.status()
        self.assertEqual(status["stale"], [DOWNSTREAM])
        self.assertEqual(status["confirmations"], [])
        self.assertIsNone(status["workers"][DOWNSTREAM]["confirmation"])
        with self.assertRaisesRegex(LedgerError, DOWNSTREAM):
            f.ledger.check_and_reserve(**args)
        with self.assertRaisesRegex(LedgerError, DOWNSTREAM):
            f.derive("integration")

    def test_first_no_change_cannot_supply_a_missing_delivery(self):
        f = self.f
        f.approve(dependent=True)
        f.finish(UPSTREAM)
        self.no_change(DOWNSTREAM)
        status = f.status()
        self.assertIsNone(status["workers"][DOWNSTREAM]["latest"])
        self.assertIsNone(status["workers"][DOWNSTREAM]["confirmation"])
        self.assertEqual(status["confirmations"], [])
        self.assertEqual(status["integration_reason"], "missing")
        with self.assertRaisesRegex(LedgerError, "尚缺"):
            f.derive("integration")

    def test_only_evidence_needed_for_current_delivery_is_cited(self):
        f = self.f
        f.approve(dependent=True)
        f.finish(UPSTREAM)
        f.finish(DOWNSTREAM)
        self.no_change(UPSTREAM)
        self.no_change(DOWNSTREAM)
        self.assertEqual(self.card(f.derive("integration"))["delivery_scope"]["joint_task"]["confirmations"], [])
        self.stale_delivery(downstream_rounds=3)
        self.no_change(DOWNSTREAM)
        self.assertEqual(len(f.status()["confirmations"]), 1)
        f.finish(DOWNSTREAM)
        self.assertTrue(f.status()["can_integrate"])
        self.assertEqual(f.status()["confirmations"], [])

    def test_no_change_without_collection_evidence_never_confirms(self):
        self.stale_delivery()
        f = self.f
        f.finish(DOWNSTREAM, "FAILED", "no_change")
        status = f.status()
        self.assertEqual(status["stop_reason"], "failed")
        self.assertEqual(status["stale"], [DOWNSTREAM])
        self.assertEqual(status["confirmations"], [])

    def test_modified_confirmations_rejected_at_creation_and_reservation(self):
        self.stale_delivery()
        f = self.f
        self.no_change(DOWNSTREAM)
        args = f.derive("integration")
        original = self.card(args)
        confirmation, = f.status()["confirmations"]
        changes = [[], [confirmation, confirmation]]
        for key, value in dict(participant=UPSTREAM, round=1, run_id="other-" + "a" * 32,
                               snapshot_receipt_sha256=digest("other snapshot")).items():
            changes.append([confirmation | {key: value}])
        for altered in [*changes, None]:
            with self.subTest(confirmations=altered):
                draft = deepcopy(original)
                joint = draft["delivery_scope"]["joint_task"]
                if altered is None:
                    del joint["confirmations"]
                else:
                    joint["confirmations"] = altered
                    with self.assertRaisesRegex(LedgerError, "confirmations"):
                        f.derive("integration", confirmations=altered)
                with self.assertRaisesRegex(LedgerError, "confirmations"):
                    team_plan.issue_derived(f.ledger, draft | {"card_id": "changed"})
                # Keep the card and grant consistent so reservation must rederive confirmations.
                raw = dump(draft)
                with transaction(f.ledger.database) as db:
                    db.execute("UPDATE cards SET content_json=?, content_sha256=? WHERE card_id=?",
                               (raw, digest(raw), draft["card_id"]))
                    db.execute("UPDATE grants SET dispatch_scope_json=? WHERE grant_id=?",
                               (dump(bound_scope(draft, digest(raw))), args["grant_id"]))
                with self.assertRaisesRegex(LedgerError, "confirmations"):
                    f.ledger.check_and_reserve(**args)
                self.assertEqual(f.ledger.get_grant(args["grant_id"])["used_dispatches"], 0)
                self.assertEqual(f.count(), (6, 6, 4))
