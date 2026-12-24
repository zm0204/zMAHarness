"""Public handoff decisions and rollback against a real temporary ledger and offline writer."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import unittest
from unittest.mock import patch

import test_joint_service
from mah import joint_service as joint, safe_apply
from mah.cli import main
from mah.db import transaction
from mah.delivery_service import DeliveryService


class JointRecoveryTests(unittest.TestCase):
    def setUp(self):
        f = self.case = test_joint_service.JointServiceTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.storage = f.ledger.database.parent / "joint"
        self.config = f.root / "harness.local.toml"
        self.config.write_text('[paths]\nstate_dir = "state"\n[approval]\nmode = "codex_prompt"\n', encoding="utf-8")
        self.args = f.manager, f.storage, "paired"
        _, self.report = f.run_to_report(f.prepare(task_id="paired"))
        self.state = joint._load(f.storage, "paired")
        self.rid = self.state["integration_run_id"]
        self.service = DeliveryService(f.manager)
        self.auth = []

    def command(self, action, *args, expect=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch("mah.cli.GrantLedger", return_value=self.case.ledger):
            code = main(["--config", str(self.config), "joint", action, "--task-id", "paired", *self.auth, *args])
        self.assertEqual(code, expect, err.getvalue())
        return json.loads(out.getvalue()) if out.getvalue().strip() else None

    def transfer(self):
        sent = self.command("handoff", "--controller", "alpha", "--to", "bravo", "--operation-id", "move-1")
        self.auth = ["--controller", "bravo", "--lease", sent["lease"]]

    def apply(self, digest, expect=0):
        return self.command("apply", "--decision-ref", "final:once", "--reason", "作者確認採納並套用",
                            "--report-sha256", digest, expect=expect)

    def test_successor_cannot_apply_after_report_cache_reverts(self):
        f = self.case
        summary = joint._default_summary(joint._record(f.manager, self.state),
                                         joint._scope(f.manager, self.state["card_id"])["joint_task"])
        f.tick()
        latest = joint.report(*self.args, summary=summary | {"risks": ["Fixture risk B"]})
        self.assertNotEqual(latest["report_sha256"], self.report["report_sha256"])
        self.transfer()
        seen = self.command("report")
        self.assertEqual(seen["report_sha256"], latest["report_sha256"])
        self.assertIn("Fixture risk B", seen["text"])
        joint._save(f.storage, "paired", self.state)
        for digest in (self.report["report_sha256"], seen["report_sha256"]):
            with self.subTest(digest=digest):
                self.apply(digest, expect=10)
                self.assertIsNone(safe_apply.status(self.service, self.rid))
                self.assertEqual(self.service.result(self.rid)["delivery"]["accepted"], "pending")
                f.assert_source_untouched()

    def interrupt(self):
        install = safe_apply._install

        def interrupt_after_write(*args):
            install(*args)
            raise KeyboardInterrupt

        with patch.object(safe_apply, "_install", side_effect=interrupt_after_write), \
                patch.object(safe_apply, "_rollback", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.apply(self.report["report_sha256"])
        self.assertEqual(safe_apply.status(self.service, self.rid)["phase"], "applying")
        self.assertEqual((self.case.repo / "src/api.py").read_bytes(), b"api = 2\n")

    def check_recovery(self, phase):
        valid = self.auth[-1]
        self.auth[-1] = "0.invalid"
        self.command("recover", expect=10)
        self.auth[-1] = valid
        self.assertEqual(self.command("takeover")["next"], "recover_apply")
        self.assertEqual(self.command("status")["next"], "recover_apply")
        self.assertTrue(self.command("takeover", "--intent", "retry")["requires_user_approval"])
        before = self.case.manager.database.read_bytes()
        pending = safe_apply.status(self.service, self.rid)
        self.assertEqual(pending["phase"], phase)
        with patch.object(safe_apply, "_install", side_effect=AssertionError("Unexpected install")):
            applied = self.apply(self.report["report_sha256"])
            expected = pending | {"next": "recover_apply"}
            self.assertEqual({k: applied[k] for k in expected}, expected)
            self.assertIn("joint recover", applied["next_step"])
            self.assertEqual(self.case.manager.database.read_bytes(), before)
            self.assertEqual((self.case.repo / "src/api.py").read_bytes(), b"api = 2\n")
            self.assertEqual(self.command("recover")["phase"], "rolled_back")
        self.case.assert_source_untouched()

    def test_recover_without_worker_receipt_still_checks_task_and_backup(self):
        f = self.case
        self.interrupt()
        self.transfer()
        record = joint._record(f.manager, self.state)
        (f.manager.root / record.worker_run_id / "process.receipt.json").unlink()
        current = joint._load(f.storage, "paired")
        joint._save(f.storage, "paired", current | {"integration_card_id": record.card_id})
        self.command("recover", expect=10)
        joint._save(f.storage, "paired", current)
        with transaction(f.manager.database) as db:
            row = db.execute("SELECT id, detail_json FROM run_events WHERE run_id=? ORDER BY id DESC LIMIT 1",
                             (self.rid,)).fetchone()
            damaged = json.loads(row["detail_json"])
            damaged["safe_apply"]["started"] = 0
            db.execute("UPDATE run_events SET detail_json=? WHERE id=?", (json.dumps(damaged), row["id"]))
        self.command("recover", expect=10)
        with transaction(f.manager.database) as db:
            db.execute("UPDATE run_events SET detail_json=? WHERE id=?", (row["detail_json"], row["id"]))
        backup = f.manager.database.parent / "safe-apply" / self.rid / "backup-0"
        raw = backup.read_bytes()
        backup.write_bytes(b"damaged")
        self.command("recover", expect=20)
        self.assertEqual((f.repo / "src/api.py").read_bytes(), b"api = 2\n")
        backup.write_bytes(raw)
        # An unrelated edit is never overwritten. Restore the staged file identity
        # and prove a subsequent recovery can finish after the transient conflict.
        target = f.repo / "src/api.py"
        displaced = target.rename(f.root / "displaced")
        target.write_bytes(b"newer edit")
        self.assertEqual(self.command("recover")["phase"], "recovery_required")
        self.assertEqual(target.read_bytes(), b"newer edit")
        displaced.replace(target)
        self.check_recovery("recovery_required")

    def test_recover_without_archived_report_after_transfer(self):
        self.transfer()
        self.interrupt()
        (self.case.manager.root / self.rid / "joint" / (self.report["report_sha256"] + ".json")).unlink()
        self.assertEqual(self.command("takeover")["next"], "recover_apply")
        sent = self.command("handoff", "--to", "charlie", "--operation-id", "move-2")
        self.command("recover", expect=10)
        self.auth = ["--controller", "charlie", "--lease", sent["lease"]]
        self.check_recovery("applying")


if __name__ == "__main__":
    unittest.main()
