"""Interleave revocation, expiry and scope changes with actual joint ledger commits."""
from argparse import Namespace
from datetime import datetime, timedelta
from pathlib import Path
import unittest
from unittest.mock import patch

import test_joint_handoff
from mah import joint_handoff as host, joint_service as joint
from mah.db import transaction
from mah.delivery_ledger import DeliveryLedger
from mah.ledger import LedgerError


class JointGrantRaces(unittest.TestCase):
    def setUp(self):
        task = self.task = test_joint_handoff.JointHandoffTests()
        self.addCleanup(task.doCleanups)
        task.setUp()
        task.dispatch()
        self.f = task.fixture
        self.ledger = self.f.ledger
        self.expiry = datetime.fromisoformat(self.ledger.get_grant(task.grant)["expires_at"])

    def command(self, action, invoke):
        args = Namespace(action=action, task_id="paired", controller="bravo", lease=self.task.transfer())
        return host.command(self.f.manager, self.f.storage, args, invoke)

    def check_worker_not_verified(self):
        self.assertEqual(self.ledger.get_run(self.task.rid)["state"], "DELIVERED")
        service = joint.DeliveryService(self.f.manager)
        delivery = service.result(self.task.rid)["delivery"]
        self.assertFalse(delivery["verified"])
        self.assertEqual(service.history(delivery["delivery_id"])[-1]["kind"], "check_finished")
        self.f.assert_source_untouched()

    def test_revocation_during_collection_blocks_worker_acceptance(self):
        collect = joint.DeliveryService.collect

        def revoked(service, run_id):
            self.ledger.close(self.task.grant)
            return collect(service, run_id)

        with patch.object(joint.DeliveryService, "collect", revoked), self.assertRaises(LedgerError) as caught:
            self.command("accept-worker", lambda: joint.accept_worker(*self.task.args))
        self.assertEqual(caught.exception.code, 12)
        self.assertEqual(self.ledger.get_grant(self.task.grant)["status"], "CLOSED")
        self.check_worker_not_verified()

    def test_changed_worker_grant_scope_blocks_verification_commit(self):
        append = DeliveryLedger.append

        def change_before_append(journal, *args, **kwargs):
            if kwargs["kind"] == "verified":
                with transaction(self.ledger.database) as db:
                    db.execute("UPDATE grants SET dispatch_scope_json='{}' WHERE grant_id=?", (self.task.grant,))
            return append(journal, *args, **kwargs)

        with patch.object(DeliveryLedger, "append", change_before_append), self.assertRaises(LedgerError) as caught:
            self.command("accept-worker", lambda: joint.accept_worker(*self.task.args))
        self.assertEqual(caught.exception.code, 10)
        self.check_worker_not_verified()

    def test_expiry_at_worker_transition_rolls_back_verified_event(self):
        transition = self.ledger._transition

        def expire_at_transition(db, run, state, **kwargs):
            if state == "SUCCEEDED":
                event = db.execute("SELECT kind FROM delivery_events WHERE delivery_id=? ORDER BY seq DESC LIMIT 1",
                                   (kwargs["evidence"]["delivery_id"],)).fetchone()
                self.assertEqual(event["kind"], "verified")
                self.f.now = self.expiry
            return transition(db, run, state, **kwargs)

        with (patch.object(self.ledger, "_transition", expire_at_transition),
              self.assertRaises(LedgerError) as caught):
            self.command("accept-worker", lambda: joint.accept_worker(*self.task.args))
        self.assertEqual(caught.exception.code, 12)
        self.check_worker_not_verified()

    def ready_to_integrate(self):
        joint.accept_worker(*self.task.args)
        (Path(self.task.prepared["controller_workspace"]) / "src/api.py").write_bytes(b"api = 2\n")
        self.f.now = self.expiry - timedelta(seconds=1)

    def check_no_integration_run(self):
        state = joint._load(self.f.storage, "paired")
        self.assertIsNone(self.ledger.get_run(state["integration_run_id"]))
        self.assertEqual(self.ledger.get_grant(self.task.grant)["used_dispatches"], 1)
        self.f.assert_source_untouched()
        return state

    def test_expiry_after_card_creation_blocks_inherited_grant(self):
        self.ready_to_integrate()
        create = joint._create_integration_card

        def expire_after_creation(*args, **kwargs):
            result = create(*args, **kwargs)
            self.f.now = self.expiry
            return result

        with (patch.object(joint, "_create_integration_card", expire_after_creation),
              self.assertRaises(LedgerError) as caught):
            self.command("integrate", lambda: joint.integrate(*self.task.args))
        self.assertEqual(caught.exception.code, 12)
        state = self.check_no_integration_run()
        self.assertEqual(self.ledger.get_card(state["integration_card_id"])["status"], "PROPOSED")
        self.assertEqual(len(self.ledger.list_grants()), 1)

    def test_expiry_after_grant_issue_blocks_integration_reservation(self):
        self.ready_to_integrate()
        reserve = self.ledger.check_and_reserve

        def expire_before_reservation(*args, **kwargs):
            self.f.now = self.expiry
            return reserve(*args, **kwargs)

        with (patch.object(self.ledger, "check_and_reserve", expire_before_reservation),
              self.assertRaises(LedgerError) as caught):
            self.command("integrate", lambda: joint.integrate(*self.task.args))
        self.assertEqual(caught.exception.code, 12)
        state = self.check_no_integration_run()
        self.assertEqual(joint._grant_for(self.f.manager, state["integration_card_id"])["used_dispatches"], 0)

    def test_original_grant_expires_before_reservation_without_handoff(self):
        self.ready_to_integrate()
        self.f.now = self.expiry - timedelta(microseconds=1)
        reserve = self.ledger.check_and_reserve

        def cross_deadline(*args, **kwargs):
            self.f.now = self.expiry + timedelta(seconds=1)
            return reserve(*args, **kwargs)

        with (patch.object(self.ledger, "check_and_reserve", cross_deadline),
              self.assertRaises(LedgerError) as caught):
            joint.integrate(*self.task.args)
        self.assertEqual(caught.exception.code, 12)
        state = self.check_no_integration_run()
        grant = joint._grant_for(self.f.manager, state["integration_card_id"])
        self.assertEqual(grant["used_dispatches"], 0)
        self.assertEqual(grant["status"], "EXPIRED")

    def test_scope_change_after_grant_issue_blocks_integration_reservation(self):
        self.ready_to_integrate()
        reserve = self.ledger.check_and_reserve

        def change_before_reservation(*args, **kwargs):
            with transaction(self.ledger.database) as db:
                db.execute("UPDATE grants SET allowed_targets='[]' WHERE grant_id=?", (self.task.grant,))
            return reserve(*args, **kwargs)

        with (patch.object(self.ledger, "check_and_reserve", change_before_reservation),
              self.assertRaises(LedgerError) as caught):
            self.command("integrate", lambda: joint.integrate(*self.task.args))
        self.assertEqual(caught.exception.code, 10)
        state = self.check_no_integration_run()
        self.assertEqual(joint._grant_for(self.f.manager, state["integration_card_id"])["used_dispatches"], 0)
