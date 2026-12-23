"""The same release boundary for all three local writer entry points."""
from datetime import datetime, timedelta
import json
import unittest
from unittest.mock import patch

import test_delivery_service
import test_joint_review
import test_team_service
from test_team_release import events
from mah import collaboration, joint_service
from mah.db import transaction
from mah.delivery_service import DeliveryService
from mah.fake_adapter import FakeAdapter
from mah.ledger import LedgerError
from mah.run_manager import RunManager


class WriteReleaseTests(unittest.TestCase):
    def writer(self, kind):
        case = {"team": test_team_service.TeamCase, "joint": test_joint_review.JointReviewTests,
                "delegate": test_delivery_service.DeliveryServiceTests}[kind]()
        self.addCleanup(case.doCleanups)
        case.setUp()
        if kind == "team":
            case.start()
            return case.manager, lambda denied: case.dispatch(1, "worker-1", {"one.txt": "ran"},
                                                            code=12 if denied else 0)
        if kind == "joint":
            case.approve(case.prepare())
            return case.f.manager, lambda _: joint_service.dispatch_worker(*case.args, task=case.f.task,
                                                                             edits={"ui.py": "ran"})
        case.prepare()
        return case.manager, lambda _: FakeAdapter(payload={}).dispatch_delivery(case.manager, case.grant, case.run_id)

    def boundary(self, kind):
        release = RunManager.mark_write_releasing
        for point in ("exact", "short", "expired"):
            with self.subTest(point=point):
                manager, dispatch = self.writer(kind)
                seen = []

                def timed(current, rid, owner):
                    seen.append(rid)
                    grant = current.ledger.get_grant(current.ledger.get_run(rid)["grant_id"])
                    expiry = datetime.fromisoformat(grant["expires_at"])
                    self.assertEqual(current.team_write_expiry(rid), expiry)
                    timeout = json.loads(grant["dispatch_scope_json"])["timeout_seconds"]
                    now = expiry - timedelta(seconds=timeout, microseconds=-int(point == "short"))
                    current.ledger.clock = lambda: expiry if point == "expired" else now
                    return release(current, rid, owner)

                with patch.object(RunManager, "mark_write_releasing", timed):
                    if kind != "team" and point != "exact":
                        with self.assertRaises(LedgerError) as failure:
                            dispatch(True)
                        self.assertEqual(failure.exception.code, 12)
                    else:
                        dispatch(point != "exact")
                rid, = seen
                run = manager.ledger.get_run(rid)
                self.assertEqual(run["dispatch_consumed"], int(point == "exact"))
                self.assertEqual(manager.ledger.get_grant(run["grant_id"])["used_dispatches"], int(point == "exact"))
                self.assertEqual((manager.root / rid / "DONE").exists(), point == "exact")
                finished = "COLLECTING" if kind == "joint" else "DELIVERED"
                self.assertEqual(run["state"], finished if point == "exact" else "CANCELLED")
                self.doCleanups()

    def test_joint_boundary(self):
        self.boundary("joint")

    def test_delegate_boundary(self):
        self.boundary("delegate")

    def test_team_boundary(self):
        self.boundary("team")

    def interrupted(self):
        manager, dispatch = self.writer("team")
        release = RunManager.mark_write_releasing
        stop = collaboration.contained_runner._stop
        seen = []

        def deny(current, rid, owner):
            seen.append(rid)
            grant = current.ledger.get_grant(current.ledger.get_run(rid)["grant_id"])
            current.ledger.close(grant["approval_evidence"].removeprefix("derived:"))
            return release(current, rid, owner)

        def interrupt(*args):
            stop(*args)
            raise SystemExit(77)  # No graceful interrupt handler after a controller crash.

        with (patch.object(RunManager, "mark_write_releasing", deny),
              patch.object(collaboration.contained_runner, "_stop", interrupt), self.assertRaises(SystemExit)):
            dispatch(True)
        rid, = seen
        self.assertEqual(events(manager, rid)[-1][1]["write_launch"]["stage"], "denied")
        return manager, rid

    def assert_refund(self, manager, rid):
        manager.scan()
        manager.scan()
        run = manager.ledger.get_run(rid)
        self.assertEqual((run["state"], run["dispatch_consumed"]), ("CANCELLED", 0))
        self.assertEqual(manager.ledger.get_grant(run["grant_id"])["used_dispatches"], 0)
        self.assertEqual(sum(bool(d.get("refund")) for _, d in events(manager, rid)), 1)

    def test_scan_denial_requires_gone_and_no_conflicting_evidence(self):
        manager, rid = self.interrupted()
        owner = events(manager, rid)[-1][1]["process"]
        for status, identity in (("alive", owner["identity"]), ("unknown", None), ("alive", "reused")):
            with patch.object(manager, "process_probe", return_value=(status, identity)):
                manager.scan()
                with self.assertRaises(LedgerError):
                    DeliveryService(manager).resolve(rid, action="mark_failed", reason="interrupted")
                self.assertEqual(manager.ledger.get_run(rid)["dispatch_consumed"], 1)
        marker = manager.root / rid / "DONE"
        marker.write_bytes(b"conflict")
        manager.scan()
        self.assertEqual(manager.ledger.get_run(rid)["dispatch_consumed"], 1)
        marker.unlink()
        self.assert_refund(manager, rid)

    def test_resolve_denial_after_previous_unknown(self):
        manager, rid = self.interrupted()
        with transaction(manager.database) as db:
            manager._change(db, manager._run(db, rid), "SUBMISSION_UNKNOWN", reason="process_gone")
        result = DeliveryService(manager).resolve(rid, action="mark_failed", reason="interrupted")
        self.assertEqual(result["state"], "CANCELLED")
        self.assert_refund(manager, rid)
