"""Unclaimed team reservations and the inclusive launch budget."""
from datetime import timedelta
import unittest
from unittest.mock import patch

import test_team_round_guards
from mah import run_manager
from mah.db import transaction
from mah.ledger import LedgerError
from test_team_plan import FIRST, SECOND


class ReservationTests(unittest.TestCase):
    def setUp(self):
        self.case = case = test_team_round_guards.ReservationTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.team, self.manager = case.team, case.manager
        self.ledger = self.team.ledger

    def test_closed_replaced_and_expired_reservations_are_refunded_once(self):
        for state in ("RESERVED", "PREPARED"):
            for stop in ("closed", "superseded", "expired"):
                with self.subTest(state=state, stop=stop):
                    name = state + stop
                    self.team.approve(task_id=name)
                    old = self.team.grant
                    if state == "RESERVED":
                        run = self.ledger.check_and_reserve(**self.team.derive())
                    else:
                        run, _ = self.case.prepare()
                    self.assertEqual(self.ledger.get_run(run)["state"], state)
                    if stop == "closed":
                        self.ledger.close(old)
                        self.case.assert_refunded(run)
                    if stop == "expired":
                        self.team.now += timedelta(hours=3)
                    self.team.approve(task_id=name + "-new")
                    before = self.ledger.database.read_bytes()
                    self.assertTrue(self.team.status()["workers"][FIRST]["can_dispatch"])
                    self.assertEqual(before, self.ledger.database.read_bytes())
                    self.case.assert_refunded(run)
                    active = self.ledger.check_and_reserve(**self.team.derive())
                    self.manager.cancel(active)

    def test_status_ignores_expired_other_repo_until_write(self):
        t = self.team
        t.approve(ttl_minutes=1)
        run, _ = self.case.prepare()
        t.repo = t.root / "second"
        t.repo.mkdir()
        t.controller = t.snapshot("controller")
        t.approve(task_id="other")
        t.now += timedelta(minutes=1)
        before = self.ledger.database.read_bytes()
        self.assertTrue(t.status()["workers"][FIRST]["can_dispatch"])
        self.assertEqual(self.ledger.database.read_bytes(), before)
        self.assertEqual(self.ledger.get_run(run)["state"], "PREPARED")
        active = self.ledger.check_and_reserve(**t.derive())
        self.assertEqual(self.ledger.get_run(active)["state"], "RESERVED")
        self.manager.cancel(active)
        self.case.assert_refunded(run)

    def test_uncertain_or_running_work_stays_busy(self):
        for state in ("LAUNCHING", "RUNNING", "SUBMISSION_UNKNOWN"):
            with self.subTest(state=state):
                self.team.approve(task_id=state)
                run, invocation = self.case.prepare()
                self.manager.claim_launch(run, invocation=invocation)
                with transaction(self.ledger.database) as db:
                    db.execute("UPDATE runs SET state=? WHERE run_id=?", (state, run))
                self.team.approve(task_id=state + "-new")
                self.ledger.clear_inactive_teams()
                self.assertEqual(self.team.status()["workers"][FIRST]["reason"], "busy")
                self.assertEqual(self.ledger.get_run(run)["state"], state)
                self.assertEqual(self.ledger.get_run(run)["dispatch_consumed"], 1)
                with transaction(self.ledger.database) as db:
                    db.execute("UPDATE runs SET state='FAILED' WHERE run_id=?", (run,))

    def test_expiry_during_invocation_publication_cannot_claim(self):
        t = self.team
        t.approve(ttl_minutes=2)
        run, invocation = self.case.prepare()
        publish = run_manager._publish

        def cross(path, data):
            publish(path, data)
            if path.name == "invocation.json":
                t.now += timedelta(minutes=2)

        with patch.object(run_manager, "_publish", cross), self.assertRaisesRegex(LedgerError, "過期"):
            self.manager.claim_launch(run, invocation=invocation)
        row = self.ledger.get_run(run)
        self.assertEqual((row["state"], row["dispatch_consumed"], row["launched_at"]), ("CANCELLED", 0, None))
        self.assertEqual(t.status()["failed_runs"], [])

    def test_new_resumed_and_integration_time_boundaries(self):
        t = self.team
        for action in ("new", "resume", "integration"):
            for us in (0, 1, 59999999, 60000000):
                with self.subTest(action=action, remaining=us):
                    t.approve(task_id=action + str(us), ttl_minutes=2)
                    if action == "integration":
                        t.finish(FIRST)
                        t.finish(SECOND)
                    if action == "resume":
                        run, invocation = self.case.prepare()
                    t.now += timedelta(minutes=2, microseconds=-us)
                    status = t.status()
                    reason = (status["integration_reason"] if action == "integration"
                              else status["workers"][SECOND]["reason"])
                    if us < 60000000:
                        self.assertEqual(reason, "insufficient_time" if us else "expired")
                        with self.assertRaisesRegex(LedgerError, "剩餘" if us else "過期"):
                            if action == "resume":
                                self.manager.claim_launch(run, invocation=invocation)
                            else:
                                t.derive("integration" if action == "integration" else SECOND)
                        if action == "resume":
                            self.case.assert_refunded(run)
                    elif action == "resume":
                        self.manager.claim_launch(run, invocation=invocation)
                        self.assertEqual(self.ledger.get_run(run)["state"], "LAUNCHING")
                        with transaction(self.ledger.database) as db:
                            db.execute("UPDATE runs SET state='FAILED' WHERE run_id=?", (run,))
                    else:
                        self.assertIsNone(reason)
                        args = t.derive("integration" if action == "integration" else SECOND)
                        self.manager.cancel(self.ledger.check_and_reserve(**args))
