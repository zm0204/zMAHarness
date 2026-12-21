"""Resume an integration proposal whose ledger commit outlived its service cache."""
from argparse import Namespace
from datetime import timedelta
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_joint_handoff
from mah import joint_handoff as host, joint_service as joint
from mah.db import transaction
from mah.handoff_packet import HandoffError
from mah.ledger import LedgerError, digest, dump


class IntegrationProposalTests(unittest.TestCase):
    def setUp(self):
        task = self.task = test_joint_handoff.JointHandoffTests()
        self.addCleanup(task.doCleanups)
        task.setUp()
        task.dispatch()
        self.f = task.fixture
        self.ledger = self.f.ledger
        joint.accept_worker(*task.args)
        (Path(task.prepared["controller_workspace"]) / "src/api.py").write_bytes(b"api = 2\n")
        self.before = joint._load(self.f.storage, "paired")

    def integrate(self, lease=None):
        args = Namespace(task_id="paired", action="integrate", controller="bravo" if lease else None, lease=lease)
        return host.command(self.f.manager, self.f.storage, args, lambda: joint.integrate(*self.task.args))

    def interrupt(self, lease=None):
        with patch.object(joint, "_save", side_effect=KeyboardInterrupt) as save, self.assertRaises(KeyboardInterrupt):
            self.integrate(lease)
        refs = save.call_args.args[2]
        self.card = self.ledger.get_card(refs["integration_card_id"])
        self.run = refs["integration_run_id"]
        self.assertEqual(self.card["status"], "PROPOSED")
        self.assertIsNone(self.ledger.get_run(self.run))
        self.assertEqual(joint._load(self.f.storage, "paired"), self.before)

    def finish(self, lease=None):
        with patch.object(self.ledger, "create_card", side_effect=AssertionError("duplicate proposal")):
            result = self.integrate(lease)
        self.assertEqual((result["run_id"], result["gate"]), (self.run, "ready"))
        saved = joint._load(self.f.storage, "paired")
        self.assertEqual(saved["integration_card_id"], self.card["card_id"])
        self.assertEqual(saved["integration_card_sha256"], self.card["content_sha256"])
        self.assertEqual(saved["integration_run_id"], self.run)
        self.assertEqual(sorted(g["used_dispatches"] for g in self.ledger.list_grants()), [1, 1])
        self.f.assert_source_untouched()

    def test_status_previews_unique_proposal_and_retry_reuses_it(self):
        self.interrupt()
        status = joint.status(*self.task.args)
        self.assertEqual(status["next"], "integrate")
        self.assertEqual(status["pending_integration"]["integration_run_id"], self.run)
        self.assertEqual(joint._load(self.f.storage, "paired"), self.before)
        self.finish()
        self.task.transfer()
        self.assertEqual(self.task.read()["next"], "accept")

    def test_missing_cache_allows_handoff_but_only_current_controller_can_reattach(self):
        self.interrupt()
        lease = self.task.transfer()
        self.assertEqual(self.task.read(lease=lease)["next"], "integrate")
        with self.assertRaises(LedgerError):
            self.integrate()
        self.assertEqual(joint._load(self.f.storage, "paired"), self.before)
        self.finish(lease)

    def test_proposal_created_after_handoff_can_resume_under_same_lease(self):
        lease = self.task.transfer()
        self.interrupt(lease)
        self.assertEqual(self.task.read(lease=lease)["next"], "integrate")
        self.finish(lease)

    def assert_stopped(self):
        self.assertEqual(joint.status(*self.task.args)["next"], "stop_and_inspect")
        with self.assertRaises(HandoffError):
            self.task.transfer()
        with patch.object(self.ledger, "create_card", side_effect=AssertionError("duplicate proposal")), \
                self.assertRaises(LedgerError):
            self.integrate()
        self.assertIsNone(self.ledger.get_run(self.run))
        self.assertEqual(len(self.ledger.list_grants()), 1)
        self.assertEqual(joint._load(self.f.storage, "paired"), self.before)

    def test_mismatched_plan_snapshot_review_or_expired_approval_stops_recovery(self):
        self.interrupt()
        card = json.loads(self.card["content_json"])
        scope = card["delivery_scope"]

        def replace(content):
            with transaction(self.task.db) as db:
                db.execute("UPDATE cards SET content_json=?,content_sha256=? WHERE card_id=?",
                           (content, digest(content), self.card["card_id"]))

        replace(dump(card | {"delivery_scope": scope | {"acceptance_plan": []}}))
        self.assert_stopped()
        replace(self.card["content_json"])
        review = Path(scope["joint_task"]["integrated_review_path"])
        for path in (Path(card["workspace_path"]) / "ui.py", review / "candidate" / "ui.py"):
            with self.subTest(file=path.name):
                original = path.read_bytes()
                path.write_bytes(b"stale\n")
                self.assert_stopped()
                path.write_bytes(original)
        self.f.now += timedelta(hours=2)
        self.assert_stopped()
        self.f.assert_source_untouched()

    def test_ambiguous_integration_cards_cannot_be_reattached(self):
        self.interrupt()
        with transaction(self.task.db) as db:
            db.execute("""INSERT INTO cards SELECT 'other-proposal',created_at,repo_root,task_key,trigger_ids,
                          prepare_mode,content_json,content_sha256,status FROM cards WHERE card_id=?""",
                       (self.card["card_id"],))
        self.assert_stopped()
