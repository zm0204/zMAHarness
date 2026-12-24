"""Late saves must be visible to the successor before local integration."""
from argparse import Namespace
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_joint_review
from mah import joint_checkpoint, joint_handoff as host, joint_service as joint
from mah.db import transaction
from mah.handoff_packet import build_handoff_packet
from mah.ledger import LedgerError


class ControllerCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.case = case = test_joint_review.JointReviewTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.f = case.f
        card = case.prepare()
        case.worker(card)
        self.path = Path(card["controller_workspace"]) / "src/api.py"
        self.original = sha256(self.path.read_bytes()).hexdigest()
        first = self.call("handoff", "--controller", "alpha", "--to", "bravo", "--operation-id", "move-1")
        self.owner = ("--controller", "bravo", "--lease", first["lease"])

    def call(self, action, *args, expect=0):
        text = self.case.command("joint", action, "--task-id", "review", *args, expect=expect)
        return json.loads(text) if text else None

    def test_changed_completed_file_requires_exact_current_confirmation(self):
        self.path.write_bytes(b"api = 3\n")
        seen = self.call("takeover", *self.owner)
        self.assertEqual(seen["next"], "review_controller_changes")
        self.assertEqual(seen["packet"]["controller_changes"], {"src/api.py": self.original})
        self.assertEqual(seen["controller_diff"], [{"path": "src/api.py", "before_sha256": self.original,
                                                   "after_sha256": sha256(self.path.read_bytes()).hexdigest()}])
        self.call("integrate", *self.owner, expect=10)
        self.call("handoff", *self.owner, "--to", "charlie", "--operation-id", "move-2", expect=10)
        self.path.write_bytes(b"api = 4\n")
        flag = "--confirm-controller-sha256"
        self.call("integrate", *self.owner, flag, seen["controller_review_sha256"], expect=10)
        self.assertNotIn("integration_run_id", joint._load(self.f.storage, "review"))
        current = self.call("takeover", *self.owner)
        result = self.call("integrate", *self.owner, flag, current["controller_review_sha256"])
        self.assertEqual(result["gate"], "ready")
        candidate = self.f.manager.root / result["run_id"] / "delivery" / result["run_id"] / "candidate"
        self.assertEqual((candidate / "src/api.py").read_bytes(), b"api = 4\n")
        self.f.assert_source_untouched()

    def test_late_write_after_command_check_cannot_enter_sealed_integration(self):
        create = joint._create_integration_card

        def delayed_save(*args, **kwargs):
            self.path.write_bytes(b"api = 3\n")
            return create(*args, **kwargs)

        with patch.object(joint, "_create_integration_card", delayed_save):
            self.call("integrate", *self.owner, expect=10)
        self.assertNotIn("integration_run_id", joint._load(self.f.storage, "review"))
        self.f.assert_source_untouched()
        self.path.write_bytes(b"api = 2\n")
        self.assertEqual(self.call("integrate", *self.owner)["gate"], "ready")

    def test_transfer_cannot_erase_a_checkpoint_when_capture_fails(self):
        with patch.object(joint_checkpoint, "capture", side_effect=LedgerError(10, "unavailable")):
            self.call("handoff", *self.owner, "--to", "charlie", "--operation-id", "move-2", expect=10)
        self.assertEqual(self.call("takeover", *self.owner)["packet"]["controller_changes"],
                         {"src/api.py": self.original})

    def test_command_callback_cannot_integrate_a_different_revision(self):
        request = Namespace(action="integrate", task_id="review", controller="bravo", lease=self.owner[-1])

        def invoke():
            self.path.write_bytes(b"api = 3\n")
            return joint.integrate(*self.case.args)

        with self.assertRaises(LedgerError):
            host.command(self.f.manager, self.f.storage, request, invoke)
        self.assertNotIn("integration_run_id", joint._load(self.f.storage, "review"))

    def test_legacy_handoff_requires_review_of_existing_edits(self):
        packet = self.call("takeover", *self.owner)["packet"]
        del packet["controller_changes"], packet["worker_check_id"]
        raw, anchor = build_handoff_packet(packet | dict(schema_version=1))
        with transaction(self.f.ledger.database) as db:
            head, _, saved = host._journal(db, "review")
            db.execute("DELETE FROM joint_handoffs")
            db.execute("DELETE FROM joint_packets")
            host._append(db, "review", saved, replace(head, packet_sha256=anchor), raw, anchor)
        seen = self.call("takeover", "--controller", "bravo")
        self.assertEqual(seen["next"], "review_controller_changes")
        self.assertIsNone(seen["controller_diff"][0]["before_sha256"])
        self.assertEqual(seen["controller_diff"][0]["after_sha256"], self.original)
        self.call("integrate", "--controller", "bravo", "--lease", seen["lease"], expect=10)

    def test_existing_review_requires_restoring_sealed_version_before_grant(self):
        with patch.object(self.f.ledger, "approve", side_effect=LedgerError(10, "interrupted")):
            self.call("integrate", *self.owner, expect=10)
        self.path.write_bytes(b"api = 3\n")
        seen = self.call("takeover", *self.owner)
        self.assertEqual(seen["next"], "reconcile")
        self.assertIn("sealed_controller_changed", seen["reasons"])
        self.assertEqual(seen["controller_diff"][0]["before_sha256"], self.original)
        self.call("integrate", *self.owner, expect=10)
        self.assertEqual(len(self.f.ledger.list_grants()), 1)
        self.path.write_bytes(b"api = 2\n")
        self.assertEqual(self.call("integrate", *self.owner)["gate"], "ready")
