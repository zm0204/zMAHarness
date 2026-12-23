"""Published revisions survive retirement independently of author decisions."""
from datetime import timedelta
from unittest.mock import patch

from mah import task_cleanup
from test_import_retention import RetentionCase


class ReportRetention(RetentionCase):
    def test_closed_without_decision(self):
        ref = self.reported()
        self.assertEqual(self.tasks()[0]["reason"], "awaiting_acceptance_or_decision")
        self.ledger.close(self.call("status")["grant_id"])
        self.boundary(ref, "closed")
        self.check_archive(ref)
        self.call("apply", *self.decision, code=10)

    def test_superseded_without_decision(self):
        self.reported()
        self.approve(self.propose(task_id="successor"))
        entry = next(t for t in self.tasks(True) if t["task_id"] == "sample")
        self.assertEqual(entry["stage"], "superseded", entry)
        self.assertEqual(self.call("report")["text"], self.report["text"])

    def test_renewal_tamper_and_resume(self):
        self.reported()
        original = self.report
        later = self.now + timedelta(minutes=35)
        with (patch("mah.cli.GrantLedger", return_value=self.ledger), patch("mah.cleanup.utc_now", return_value=later),
              patch.object(self.ledger, "clock", return_value=later)):
            self.assertEqual(self.call("status")["stage"], "acceptance_expired")
            self.call("accept")
            self.report = self.call("report")
        self.assertNotEqual(original["report_sha256"], self.report["report_sha256"])
        self.ledger.close(self.call("status")["grant_id"])
        path = self.manager.root / self.rid / "joint" / (original["report_sha256"] + ".json")
        raw = path.read_bytes()
        path.write_bytes(b"{}")
        self.assertEqual(self.tasks(True)[0]["action"], "keep")
        path.write_bytes(raw)
        remove = task_cleanup.remove_tree

        def interrupt(root, tree):
            remove(root, tree)
            if root.name == self.rid:
                raise KeyboardInterrupt

        with patch.object(task_cleanup, "remove_tree", interrupt), self.assertRaises(KeyboardInterrupt):
            self.tasks(True)
        self.assertFalse(path.exists())
        for state in ("pending", "cleaned"):
            archive = self.call("report")
            self.assertEqual(archive["cleanup"], state)
            self.assertEqual(archive["text"], self.report["text"])
            self.assertEqual([(r["report_sha256"], r["text"]) for r in archive["reports"]],
                             [(r["report_sha256"], r["text"]) for r in (original, self.report)])
            if state == "pending":
                self.assertEqual(self.tasks(True)[0]["action"], "deleted")
        self.call("apply", *self.decision, code=10)
