"""Handoff while a single offline writer starts, collects and checks a delivery."""
from argparse import Namespace
import unittest
from unittest.mock import patch

import test_controller_handoff as contract
import test_joint_claude
import test_joint_handoff
from mah import collaboration, delivery_artifact, delivery_service, joint_handoff as host, joint_service
from mah.controller_handoff import reconcile_takeover
from mah.handoff_packet import HandoffError, build_handoff_packet
from mah.ledger import LedgerError


class PendingWorkerTests(unittest.TestCase):
    def offline(self):
        task = test_joint_handoff.JointHandoffTests()
        self.addCleanup(task.doCleanups)
        task.setUp()
        return task

    def test_transfer_waits_until_launch_is_confirmed(self):
        task = self.offline()
        f = task.fixture
        phases = []

        def probe(phase, call):
            def wrapped(*args, **kwargs):
                with self.assertRaisesRegex(HandoffError, "launch"):
                    task.transfer()
                phases.append(phase)
                return call(*args, **kwargs)
            return wrapped

        request = Namespace(task_id="paired", action="dispatch", controller=None, lease=None)
        with patch.object(f.manager, "prepare", probe("RESERVED", f.manager.prepare)), \
                patch.object(f.manager, "claim_launch", probe("PREPARED", f.manager.claim_launch)), \
                patch.object(collaboration, "_run_offline_writer",
                             probe("LAUNCHING", collaboration._run_offline_writer)):
            host.command(f.manager, f.storage, request, task.dispatch)
        self.assertEqual(phases, ["RESERVED", "PREPARED", "LAUNCHING"])
        lease = task.transfer()
        result = task.read(lease=lease)
        self.assertEqual((result["epoch"], result["next"]), (1, "accept_worker"))
        self.assertEqual(result["grant"]["used_dispatches"], 1)

    def test_managed_collection_is_observed_until_the_first_collector_finishes(self):
        f = test_joint_claude.JointClaudeTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        prepared = f.prepare()
        f.configure_worker(prepared)
        grant = f.approve(prepared)
        write = delivery_artifact.atomic_write
        leases = []

        def during_collection(path, data):
            write(path, data)
            if path.name != "operation.json":
                return
            sent = host.transfer(*f.args, controller="alpha", to="bravo", operation_id="move")
            leases.append(sent["lease"])
            result = host.takeover(*f.args, controller="bravo", lease=sent["lease"])
            self.assertEqual((result["next"], result["action"]), ("observe", "observe"))
            self.assertIn("collection_pending", result["reasons"])
            request = Namespace(task_id=f.tid, action="accept-worker", controller="bravo", lease=sent["lease"])
            with self.assertRaises(LedgerError) as busy:
                host.command(f.manager, f.storage, request, lambda: self.fail("Second collector started"))
            self.assertEqual(busy.exception.code, 30)
            self.assertIn("takeover", str(busy.exception))

        request = Namespace(task_id=f.tid, action="dispatch", controller=None, lease=None)
        with patch.object(delivery_artifact, "atomic_write", during_collection):
            host.command(f.manager, f.storage, request, f.dispatch)
        self.assertEqual(len(leases), 1)
        self.assertEqual(host.takeover(*f.args, controller="bravo", lease=leases[0])["next"], "accept_worker")
        f.assert_managed_worker()
        self.assertEqual(f.ledger.get_grant(grant)["used_dispatches"], 1)
        f.assert_source()

    def test_sealed_delivery_waits_for_gate_then_continues_under_same_lease(self):
        task = self.offline()
        task.dispatch()
        service = delivery_service.DeliveryService(task.fixture.manager)
        check = service.check
        leases = []

        def before_check(delivery_id):
            lease = task.transfer()
            leases.append(lease)
            result = task.read(lease=lease)
            self.assertEqual((result["next"], result["action"]), ("observe", "observe"))
            self.assertIn("gate_pending", result["reasons"])
            worker = result["packet"]["workers"][0]
            self.assertEqual((worker["delivery"], worker["delivery_id"]), ("pending", delivery_id))
            self.assertIsNone(worker["failure"])
            self.assertEqual(worker["evidence"]["receipt_sha256"], service.show(delivery_id)["receipt_sha256"])
            task.blocked("accept-worker", lease)
            return check(delivery_id)

        with patch.object(service, "check", before_check):
            service.collect(task.rid)
        result = task.read(lease=leases[0])
        self.assertEqual((result["epoch"], result["next"]), (1, "accept_worker"))
        self.assertEqual(result["grant"]["used_dispatches"], 1)

    def test_started_gate_binds_its_completion_and_rejects_a_different_check(self):
        task = self.offline()
        task.dispatch()
        service = delivery_service.DeliveryService(task.fixture.manager)
        run = delivery_service.runner.run_gate
        leases = []

        def during_check(request, *args, **kwargs):
            lease = task.transfer()
            leases.append(lease)
            result = task.read(lease=lease)
            self.assertEqual(result["next"], "observe")
            self.assertEqual(result["packet"]["worker_check_id"], request["scan_id"])
            return run(request, *args, **kwargs)

        with patch.object(delivery_service.runner, "run_gate", during_check):
            service.collect(task.rid)
        lease = leases[0]
        self.assertEqual(task.read(lease=lease)["next"], "accept_worker")
        service.check(task.rid)
        self.assertEqual(task.read(lease=lease)["next"], "reconcile")
        task.blocked("accept-worker", lease)
        with self.assertRaises(HandoffError):
            task.transfer(controller="bravo", lease=lease, to="charlie", operation_id="move-2")

    def test_blocked_gate_and_broken_check_evidence_are_distinct(self):
        task = self.offline()
        task.dispatch()
        service = delivery_service.DeliveryService(task.fixture.manager)
        run = delivery_service.runner.run_gate

        def fail_check(*args, **kwargs):
            return run(*args, **kwargs) | dict(verdict="BLOCKED", category="checker_error", reason="interrupted")

        with patch.object(delivery_service.runner, "run_gate", fail_check):
            service.collect(task.rid)
        lease = task.transfer()
        result = task.read(lease=lease)
        self.assertEqual((result["next"], result["worker"]["delivery"]), ("inspect", "blocked"))
        task.blocked("accept-worker", lease)
        incomplete = [e for e in service.history(task.rid) if e["kind"] != "check_started"]
        with patch.object(delivery_service.DeliveryService, "history", return_value=incomplete):
            with self.assertRaises(HandoffError):
                task.read(lease=lease)
            task.blocked("accept-worker", lease)

    def test_gate_recheck_on_delivered_worker_needs_same_check_identity(self):
        # A later check can already be under way on a previously delivered Run.
        packet = contract.record() | dict(schema_version=2, worker_check_id="1" * 32, controller_changes={})
        contract.advance(packet["workers"][0], "DELIVERED", "pending")
        raw, anchor = build_handoff_packet(packet)
        head = contract.project((raw, anchor))
        live = contract.snapshot(packet, anchor) | dict(worker_check_id=packet["worker_check_id"])
        worker = live["workers"][0]

        def plan():
            waiting = worker["run_id"] if worker["delivery"] == "pending" else None
            return reconcile_takeover(raw, live, current=head, presented=head,
                                      now=contract.NOW, waiting_run_id=waiting)

        self.assertEqual(plan().action, "observe")
        worker["delivery"] = "blocked"
        self.assertEqual(plan().action, "inspect")
        worker["delivery"] = "ready"
        self.assertEqual(plan().action, "verify")
        live["worker_check_id"] = "2" * 32
        self.assertEqual(plan().action, "reconcile")


class ManagedCollectionTests(unittest.TestCase):
    def setUp(self):
        f = self.task = test_joint_claude.JointClaudeTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        prepared = f.prepare()
        f.configure_worker(prepared)
        self.grant = f.approve(prepared)
        self.rid = f.fixture.run_id
        self.service = delivery_service.DeliveryService(f.manager)

    def transfer(self):
        sent = host.transfer(*self.task.args, controller="alpha", to="bravo", operation_id="move")
        self.current = dict(controller="bravo", lease=sent["lease"])

    def read(self):
        return host.takeover(*self.task.args, **self.current)

    def accept(self):
        f = self.task
        request = Namespace(task_id=f.tid, action="accept-worker", **self.current)
        return host.command(f.manager, f.storage, request, lambda: joint_service.accept_worker(*f.args))

    def assert_accepted_once(self):
        self.assertTrue(self.accept()["delivery"]["verified"])
        self.assertEqual(self.task.ledger.get_grant(self.grant)["used_dispatches"], 1)
        self.assertEqual(len(self.task.fixture.launches), 1)
        self.assertEqual(sum(e["kind"] == "sealed" for e in self.service.history(self.rid)), 1)
        self.task.assert_source()

    def test_live_collector_finishes_after_transfer_before_owner_file(self):
        record_exit = self.task.manager.record_write_exit

        def record_then_transfer(*args):
            record_exit(*args)
            self.transfer()
            result = self.read()
            self.assertEqual(result["next"], "observe")
            self.assertIn("collection_pending", result["reasons"])
            with self.assertRaisesRegex(LedgerError, "收集進行中") as busy:
                self.accept()
            self.assertEqual(busy.exception.code, 30)
            self.assertIsNone(self.service._find(self.rid))

        with patch.object(self.task.manager, "record_write_exit", record_then_transfer):
            self.task.dispatch()
        self.assertEqual(self.read()["next"], "accept_worker")
        self.assert_accepted_once()

    def test_successor_collects_after_interrupted_owner_is_gone(self):
        # Stop after the owner record is published but before staging any files.
        with patch.object(delivery_artifact, "collect_candidate", side_effect=KeyboardInterrupt), \
                patch.object(delivery_service, "probe_process", return_value=("alive", "old-identity")), \
                self.assertRaises(KeyboardInterrupt):
            self.task.dispatch()
        owner = self.task.fixture.directory / ".collect.owner"
        evidence = owner.read_bytes()
        with patch.object(delivery_service, "probe_process", return_value=("unknown", None)):
            self.transfer()
            self.assertIn("collection_pending", self.read()["reasons"])
        # The PID now has a different creation identity.
        self.assertEqual(self.read()["next"], "accept_worker")
        self.assertEqual(owner.read_bytes(), evidence)
        self.assertIsNone(self.service._find(self.rid))
        self.assert_accepted_once()

    def test_successor_collects_unrecorded_exit_after_general_scan(self):
        f = self.task
        with patch.object(delivery_service.DeliveryService, "collect_lock", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            f.dispatch()
        live, = f.manager.scan()
        self.assertEqual((live["state"], live["completion_evidence"]), ("RUNNING", "verified"))
        with patch.object(f.manager, "process_probe", return_value=("gone", None)):
            ended, = f.manager.scan()
        self.assertEqual((ended["state"], ended["exit_code"]), ("COLLECTING", 0))
        self.transfer()
        self.assertEqual(self.read()["next"], "accept_worker")
        self.assertFalse((f.fixture.directory / ".collect.lock").exists())
        self.assertIsNone(self.service._find(self.rid))
        self.assert_accepted_once()

    def test_unrelated_collection_error_is_not_busy(self):
        with patch.object(delivery_service.DeliveryService, "collect", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.task.dispatch()
        self.transfer()
        error = LedgerError(30, "invalid collection evidence")
        with patch.object(delivery_service.DeliveryService, "collect_lock", side_effect=error), \
                self.assertRaisesRegex(LedgerError, "invalid collection evidence"):
            self.accept()
        self.assertIsNone(self.service._find(self.rid))
