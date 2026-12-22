"""Offline host tests with real local journals, subprocesses and delivery archives."""
from argparse import Namespace
from contextlib import closing
from datetime import timedelta
from itertools import count
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_joint_service
from mah import collaboration, joint_handoff as host, joint_service as joint, safe_apply
from mah.db import connect_read_only, transaction
from mah.handoff_packet import HandoffError, METRICS
from mah.ledger import LedgerError
from mah.run_manager import RunManager


class JointHandoffTests(unittest.TestCase):
    def setUp(self):
        f = self.fixture = test_joint_service.JointServiceTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.prepared = f.prepare(task_id="paired")
        self.args = (f.manager, f.storage, "paired")
        self.db = f.manager.database

    def dispatch(self, scenario="success"):
        f = self.fixture
        self.grant = f.ledger.approve(self.prepared["card_id"], self.prepared["card_sha256"], via="codex_prompt")
        state = joint.dispatch_worker(*self.args, task=f.task, edits={"ui.py": "ui = 2\n"}, scenario=scenario)
        self.rid = state["worker_run"]["run_id"]

    def transfer(self, **overrides):
        params = dict(controller="alpha", to="bravo", operation_id="move-1")
        return host.transfer(*self.args, **(params | overrides))["lease"]

    def read(self, **overrides):
        return host.takeover(*self.args, **({"controller": "bravo"} | overrides))

    def blocked(self, action, lease):
        args = Namespace(action=action, task_id="paired", controller="bravo", lease=lease)
        with self.assertRaises(LedgerError) as error:
            host.command(*self.args[:2], args, lambda: self.fail("Blocked action reached service"))
        self.assertEqual(error.exception.code, 10)

    def test_live_worker_only_observed_then_collected_under_same_grant(self):
        manager = self.fixture.manager
        release = manager.mark_write_releasing

        def while_waiting(run_id, process):
            lease = self.transfer()
            result = self.read(lease=lease)
            self.assertEqual(result["next"], "observe")
            self.assertEqual(result["worker"]["process"], "alive")
            for action in ("dispatch", "accept-worker", "integrate"):
                self.blocked(action, lease)
            release(run_id, process)

        # Charge one poll interval per clock read, independent of controller latency.
        with (patch.object(collaboration, "_offline_clock", side_effect=count(0, 0.02)),
              patch.object(manager, "mark_write_releasing", side_effect=while_waiting) as waiting):
            self.dispatch()
        waiting.assert_called_once()
        after = self.read()
        self.assertEqual(after["next"], "accept_worker")
        self.assertEqual(after["worker"]["run_id"], self.rid)
        self.assertEqual(after["grant"]["used_dispatches"], 1)
        self.assertEqual(after["action"], "collect")
        self.assertIn("RUNNING", after["events"])

    def test_unknown_submission_stops_without_retry(self):
        self.dispatch("interrupted")
        lease = self.transfer()
        result = self.read()
        self.assertEqual(result["next"], "reconcile")
        self.assertIn("unknown_state", result["reasons"])
        self.blocked("accept-worker", lease)
        self.blocked("dispatch", lease)
        self.assertEqual(self.fixture.ledger.get_run(self.rid)["state"], "SUBMISSION_UNKNOWN")
        self.assertEqual(self.fixture.ledger.get_grant(self.grant)["used_dispatches"], 1)

    def test_interrupted_integration_collects_existing_run_without_reservation(self):
        self.dispatch()
        joint.accept_worker(*self.args)
        lease = self.transfer()
        self.assertEqual(self.read()["next"], "controller_edit")
        (Path(self.prepared["controller_workspace"]) / "src/api.py").write_bytes(b"api = 2\n")
        args = Namespace(action="integrate", task_id="paired", controller="bravo", lease=lease)

        def integrate():
            return host.command(*self.args[:2], args, lambda: joint.integrate(*self.args))

        with patch.object(joint.DeliveryService, "collect", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            integrate()
        status = self.read()
        self.assertEqual(status["integration"]["state"], "COLLECTING")
        with patch.object(self.fixture.ledger, "check_and_reserve", side_effect=AssertionError("extra reservation")):
            self.assertEqual(integrate()["run_id"], status["integration"]["run_id"])
        self.assertEqual(self.read()["next"], "accept")

    def test_interrupted_writeback_only_allows_recovery(self):
        f = self.fixture
        _, report = f.run_to_report(self.prepared)
        install = safe_apply._install

        def interrupt(*args):
            install(*args)
            raise KeyboardInterrupt

        with patch.object(safe_apply, "_install", side_effect=interrupt), \
                patch.object(safe_apply, "_rollback", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            joint.apply(*self.args, report_sha256=report["report_sha256"],
                        decision_ref="final:once", reason="作者確認採納並套用")
        lease = self.transfer()
        result = self.read()
        self.assertEqual((result["next"], result["safe_apply"]), ("recover_apply", "applying"))
        self.assertIn("unfinished_writeback", result["reasons"])
        self.blocked("apply", lease)
        self.blocked("integrate", lease)
        args = Namespace(action="recover", task_id="paired", controller="bravo", lease=lease)
        outcome = host.command(f.manager, f.storage, args, lambda: joint.recover(f.manager, "paired", f.storage))
        self.assertEqual(outcome["phase"], "rolled_back")
        f.assert_source_untouched()
        self.assertEqual(self.read()["next"], "reconcile")

    def test_pending_report_is_read_back_and_acceptance_must_match_receipt(self):
        _, report = self.fixture.run_to_report(self.prepared)
        lease = self.transfer()
        self.fixture.tick()
        args = Namespace(action="report", task_id="paired", controller="bravo", lease=lease, summary_file=None)
        seen = host.command(*self.args[:2], args, lambda: self.fail("Would replace the pending report"))
        self.assertEqual(seen["report_sha256"], report["report_sha256"])
        self.assertEqual(seen["text"], report["text"])
        state = joint._load(self.fixture.storage, "paired")
        state["acceptance_tests"][0]["stdout_sha256"] = "1" * 64
        joint._save(self.fixture.storage, "paired", state)
        with self.assertRaisesRegex(HandoffError, "acceptance"):
            self.read()
        self.blocked("apply", lease)

    def test_failed_acceptance_and_lost_integration_state_cannot_repeat_integration(self):
        self.prepared = self.fixture.prepare(check="raise SystemExit(3)", task_id="failing")
        self.args = (*self.args[:2], "failing")
        with self.assertRaises(LedgerError):
            self.fixture.run_to_report(self.prepared)
        self.transfer()
        self.assertEqual(self.read()["next"], "acceptance_failed")
        state = joint._load(self.fixture.storage, "failing")
        for key in ("integration_card_id", "integration_card_sha256", "integration_run_id"):
            del state[key]
        joint._save(self.fixture.storage, "failing", state)
        with self.assertRaisesRegex(HandoffError, "integration"):
            self.read()

    def test_full_grant_never_authorizes_retry_or_expansion(self):
        self.dispatch()
        lease = self.transfer()
        result = self.read()
        grant = result["grant"]
        self.assertEqual(grant["used_dispatches"], grant["scope"]["max_dispatches"])
        self.assertTrue(result["redispatch_requires_user_approval"])
        for intent in ("retry", "change_model", "increase_budget", "widen_scope"):
            with self.subTest(intent=intent):
                request = self.read(intent=intent)
                self.assertTrue(request["requires_user_approval"])
                self.assertEqual(request["next"], "requires_user_approval")
        self.blocked("dispatch", lease)
        self.assertEqual(self.fixture.ledger.get_grant(self.grant)["used_dispatches"], 1)

    def test_expiry_rechecked_before_each_action(self):
        self.dispatch()
        lease = self.transfer()
        self.assertEqual(self.read()["next"], "accept_worker")
        self.fixture.now += timedelta(hours=2)
        result = self.read()
        self.assertTrue(result["requires_user_approval"])
        self.assertIn("expired", result["reasons"])
        self.blocked("accept-worker", lease)
        self.assertEqual(self.fixture.ledger.get_run(self.rid)["state"], "COLLECTING")

    def test_changed_limits_and_grant_binding_fail_closed(self):
        self.dispatch()
        lease = self.transfer()
        with transaction(self.db) as db:
            db.execute("UPDATE grants SET expires_at='2026-12-22T00:00:00+00:00'")
        result = self.read()
        self.assertIn("scope_changed", result["reasons"])
        self.assertTrue(result["requires_user_approval"])
        self.blocked("accept-worker", lease)
        with transaction(self.db) as db:
            db.execute("UPDATE grants SET allowed_targets='[]'")
        with self.assertRaises(LedgerError):
            self.read()
        self.blocked("accept-worker", lease)

    def test_operation_replay_restart_and_stale_lease(self):
        self.dispatch()
        first = self.transfer()
        self.args = (RunManager(self.fixture.ledger), *self.args[1:])
        self.fixture.tick()
        self.assertEqual(first, self.transfer())
        with self.assertRaises(HandoffError):
            self.transfer(to="charlie")
        second = self.transfer(controller="bravo", lease=first, to="charlie", operation_id="move-2")
        self.assertEqual(second, self.transfer(controller="bravo", lease=first, to="charlie", operation_id="move-2"))
        self.assertEqual(self.read(controller="charlie")["epoch"], 2)
        with self.assertRaises(HandoffError):
            self.transfer()
        with self.assertRaises(HandoffError):
            self.transfer(controller="charlie", lease=second, to="alpha")
        with self.assertRaises(HandoffError):
            self.read(controller="charlie", lease=first)
        with closing(connect_read_only(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM joint_handoffs").fetchone()[0], 2)

    def test_tampered_packet_detached_anchor_and_truncation(self):
        self.dispatch()
        self.transfer()
        with transaction(self.db) as db:
            raw = db.execute("SELECT packet FROM joint_packets").fetchone()[0]
            db.execute("UPDATE joint_packets SET packet=?", (raw.replace(b"bravo", b"other"),))
        with self.assertRaisesRegex(HandoffError, "anchor"):
            self.read()
        with transaction(self.db) as db:
            db.execute("UPDATE joint_packets SET packet=?", (raw,))
            db.execute("UPDATE joint_handoffs SET anchor=?", ("0" * 64,))
        with self.assertRaisesRegex(HandoffError, "anchor"):
            self.read()
        with transaction(self.db) as db:
            db.execute("DELETE FROM joint_handoffs")
        with self.assertRaisesRegex(HandoffError, "Incomplete"):
            self.read()

    def test_interrupted_commit_never_publishes_half_a_transfer(self):
        self.dispatch()
        first = self.transfer()
        append = host._append

        def crash(*args):
            append(*args)
            raise KeyboardInterrupt

        with patch.object(host, "_append", side_effect=crash), self.assertRaises(KeyboardInterrupt):
            self.transfer(controller="bravo", lease=first, to="charlie", operation_id="move-2")
        self.assertEqual(self.read()["lease"], first)
        self.assertEqual(self.transfer(controller="bravo", lease=first, to="charlie", operation_id="move-2"),
                         self.read(controller="charlie")["lease"])

    def test_advancement_and_transfer_exclude_each_other_and_generic_cli_is_fenced(self):
        self.dispatch()
        args = Namespace(action="accept-worker", task_id="paired", controller=None, lease=None)

        def in_flight():
            with self.assertRaises(LedgerError) as caught:
                self.transfer()
            self.assertEqual(caught.exception.code, 30)

        host.command(*self.args[:2], args, in_flight)
        self.transfer()
        self.fixture.prepare(task_id="other")
        joint._save(self.fixture.storage, "other", joint._load(self.fixture.storage, "paired"))
        args.task_id = "other"
        with self.assertRaises(LedgerError):
            host.command(*self.args[:2], args, lambda: self.fail("Copied state bypassed the fence"))
        for request in (Namespace(group="dispatch", grant=self.grant), Namespace(group="collect", run_id=self.rid)):
            with self.assertRaises(LedgerError), host.guard_direct(self.fixture.manager, request):
                self.fail("Unleased generic command reached service")

    def test_reject_private_inputs_and_preserve_unknown_measurements(self):
        self.dispatch()
        for alias in ("private-chat", "ghp_example", "sk-example", "C:/Users/sample", "privateconversation"):
            with self.subTest(alias=alias), self.assertRaises(HandoffError):
                self.transfer(to=alias)
        self.transfer()
        result = self.read()
        self.assertIn("未知", result["metrics_note"])
        packet = result["packet"]
        self.assertEqual(packet["workers"][0]["metrics"], dict.fromkeys(METRICS))
        text = json.dumps(packet, ensure_ascii=False)
        self.assertNotIn(self.fixture.task.decode(), text)
        self.assertNotIn(str(self.fixture.root), text.replace("\\\\", "\\"))
        self.assertNotIn("workspace", text)

    def test_missing_exit_proof_and_source_drift_never_authorize_acceptance(self):
        self.dispatch()
        lease = self.transfer()
        (self.fixture.repo / "ui.py").write_text("changed", encoding="utf-8")
        self.assertEqual(self.read()["next"], "reconcile")
        (self.fixture.repo / "ui.py").write_bytes(self.fixture.original["ui.py"])
        receipt = self.fixture.manager.root / self.rid / "process.receipt.json"
        receipt.unlink()
        self.assertEqual(self.read()["next"], "reconcile")
        self.blocked("accept-worker", lease)


if __name__ == "__main__":
    unittest.main()
