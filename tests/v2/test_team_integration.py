"""Offline integration boundaries, from preflight through the delivery gate."""
from contextlib import closing
import json
import sys
from unittest.mock import patch

from mah import collaboration, joint_service, team_plan, team_stage
from mah.db import connect_read_only
from mah.delivery_service import DeliveryService
from mah.ledger import GrantLedger
from mah.run_manager import RunManager
from test_team_service import TeamCase


class Interrupted(BaseException):
    pass


class IntegrationTests(TeamCase):
    def ready(self, expected=None):
        check = "from pathlib import Path; "
        if expected:
            check += f"assert Path('main.txt').read_bytes() == {expected!r}; "
        # A preflight is allowed to modify its private copy only.
        check += "Path('one.txt').write_bytes(b'from test')"
        self.start(plan=[{"test_id": "combined", "argv": [sys.executable, "-I", "-B", "-c", check]}])
        (self.controller / "main.txt").write_bytes(b"first\n")
        self.round(1, "worker-1", {"one.txt": "one\n"})
        self.round(1, "worker-2", {"two.txt": "two\n"})

    def integrations(self):
        with closing(connect_read_only(self.manager.database)) as db:
            rows = db.execute("""
                SELECT g.grant_id, g.status, c.content_json, r.run_id, r.state
                FROM grants g JOIN cards c USING(card_id) LEFT JOIN runs r USING(grant_id)
                WHERE g.approval_evidence LIKE 'derived:%' ORDER BY g.rowid
            """)
            return [dict(row) for row in rows
                    if json.loads(row["content_json"])["delivery_scope"]["joint_task"]["kind"] == "integration"]

    def check_candidate(self, result, expected):
        self.assertEqual(result["gate"], "ready")
        sealed = DeliveryService(self.manager).journal._seal(result["delivery"])
        candidate = sealed.path / "candidate"
        self.assertEqual((candidate / "main.txt").read_bytes(), expected)
        self.assertEqual((candidate / "one.txt").read_bytes(), b"one\n")
        self.assertEqual((candidate / "two.txt").read_bytes(), b"two\n")

    def interrupt_after(self, obj, method):
        original = getattr(obj, method)

        def interrupt(*args, **kwargs):
            original(*args, **kwargs)
            raise Interrupted

        with patch.object(obj, method, interrupt), self.assertRaises(Interrupted):
            self.call("integrate")

    def test_failed_preflight_issues_nothing_then_fresh_copy_passes(self):
        self.ready(expected=b"fixed\n")
        failure = self.call("integrate", code=30)
        self.assertIn("combined", failure["error"])
        self.assertEqual(self.integrations(), [])
        (self.controller / "main.txt").write_bytes(b"fixed\n")
        self.check_candidate(self.call("integrate"), b"fixed\n")

    def test_edit_during_preflight_then_after_issuance_requires_new_seal(self):
        self.ready()
        test = joint_service._run_tests

        def edit_after_test(*args):
            results = test(*args)
            (self.controller / "main.txt").write_bytes(b"second\n")
            return results

        with patch.object(joint_service, "_run_tests", edit_after_test):
            self.assertIn("主控", self.call("integrate", code=20)["error"])
        self.assertEqual(self.integrations(), [])
        self.interrupt_after(team_plan, "derive_integration")
        (self.controller / "main.txt").write_bytes(b"third\n")
        with patch.object(joint_service, "_run_tests", wraps=test) as rerun:
            self.check_candidate(self.call("integrate"), b"third\n")
        rerun.assert_called_once()
        old, new = self.integrations()
        self.assertEqual(old["status"], "CLOSED")
        self.assertIsNone(old["run_id"])
        self.assertEqual(new["state"], "DELIVERED")

    def test_interruptions_reuse_card_run_writer_and_pending_gate(self):
        self.ready()
        self.interrupt_after(team_stage, "seal_team_candidate")
        self.assertEqual(self.integrations(), [])
        self.interrupt_after(team_plan, "derive_integration")
        pending, = self.integrations()
        self.assertIsNone(pending["run_id"])
        for obj, method, state in (
            (GrantLedger, "check_and_reserve", "RESERVED"),
            (RunManager, "prepare", "PREPARED"),
            (collaboration, "_run_offline_writer", "COLLECTING"),
        ):
            self.interrupt_after(obj, method)
            current, = self.integrations()
            self.assertEqual(current["grant_id"], pending["grant_id"])
            self.assertEqual(current["state"], state)
        with (patch.object(collaboration, "_run_offline_writer", side_effect=AssertionError("duplicate launch")),
              patch.object(team_plan, "derive_integration", side_effect=AssertionError("duplicate card"))):
            with patch.object(DeliveryService, "check", side_effect=Interrupted), self.assertRaises(Interrupted):
                self.call("integrate")
            self.interrupt_after(DeliveryService, "check")
            result = self.call("integrate")
            self.assertEqual(self.call("integrate")["run_id"], result["run_id"])
            self.assertEqual(result["run_id"], current["run_id"])
            self.check_candidate(result, b"first\n")
        self.assertEqual(len(self.integrations()), 1)

    def test_claimed_integration_is_never_relaunched(self):
        self.ready()
        self.interrupt_after(RunManager, "claim_launch")
        existing, = self.integrations()
        self.assertEqual(existing["state"], "LAUNCHING")
        with patch.object(collaboration, "_run_offline_writer", side_effect=AssertionError("duplicate launch")):
            self.assertIn("LAUNCHING", self.call("integrate", code=10)["error"])
        self.assertEqual(self.integrations(), [existing])

    def test_controller_change_refunds_only_unlaunched_integrations(self):
        self.ready()
        self.interrupt_after(GrantLedger, "check_and_reserve")
        (self.controller / "main.txt").write_bytes(b"second\n")
        self.interrupt_after(RunManager, "prepare")
        (self.controller / "main.txt").write_bytes(b"third\n")
        with (patch.object(joint_service, "_run_tests", wraps=joint_service._run_tests) as rerun,
              patch.object(collaboration, "_run_offline_writer", wraps=collaboration._run_offline_writer) as writer):
            result = self.call("integrate")
        rerun.assert_called_once()
        writer.assert_called_once()
        self.check_candidate(result, b"third\n")
        first, second, final = self.integrations()
        for stale in (first, second):
            self.assertEqual(stale["state"], "CANCELLED")
            self.assertEqual(stale["status"], "CLOSED")
            self.assertEqual(self.ledger.get_run(stale["run_id"])["dispatch_consumed"], 0)
        self.assertEqual(final["run_id"], result["run_id"])
        self.assertEqual(self.ledger.get_run(final["run_id"])["dispatch_consumed"], 1)
