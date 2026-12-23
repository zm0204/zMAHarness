"""Retry removal against offline transcripts, never re-enter acceptance."""
from datetime import datetime, timedelta
import shlex
from unittest.mock import patch

from mah import collaboration, isolated_runner
from mah.cleanup import cleanup
from mah.config import load_config
from mah.db import transaction
from test_team_dev_tests import DevelopmentCase, ONE, TWO
from test_team_handoff_protection import transfer


class ContainerCleanup(DevelopmentCase):
    def pending(self):
        self.start()
        run = self.dispatch(1, ONE, {"one.txt": "first"})["run_id"]

        def unavailable(step):
            if step == "test":
                self.engines[-1].faults["rm"] = 1

        self.hook = unavailable
        self.assertEqual(self.receive(run)["dev_tests"][0]["status"], "unknown")
        self.hook = None
        return run

    def closeout(self, mode):
        rid = self.pending()
        before = self.query("SELECT * FROM team_dev_results")
        old = self.common.copy()
        if mode == "handoff":
            transfer(self)
        state = self.call("status")
        if mode == "expired":
            later = datetime.fromisoformat(state["grant_expires_at"])
            self.enterContext(patch("mah.cleanup.utc_now", return_value=later))
            self.enterContext(patch("mah.cli.GrantLedger", return_value=self.ledger))
            self.enterContext(patch.object(self.ledger, "clock", return_value=later))
        elif mode == "failed":
            writer = collaboration._run_offline_writer

            def fail(*args, **kwargs):
                return writer(*args, **(kwargs | dict(scenario="failed")))

            with patch.object(collaboration, "_run_offline_writer", fail):
                self.dispatch(1, TWO, {}, code=30)
        else:
            self.ledger.close(state["grant_id"])
        config = load_config(self.config)
        instant = self.ledger.clock() + timedelta(days=60)
        with patch.object(self.ledger, "clock", return_value=instant):
            self.assertEqual(cleanup(self.manager, config, apply=True)["tasks"][0]["reason"],
                             "container_removal_unconfirmed")
        status = self.call("status")
        item, = status["pending_containers"]
        self.assertEqual(self.call("takeover")["pending_containers"], [item])
        self.assertEqual(item["run_id"], rid)
        self.assertEqual(item["container_name"], before[0]["container_name"])
        args = shlex.split(item["next_step"])
        self.assertEqual(args[:6], ["python", "-B", "-m", "mah", "--config", str(self.config)])
        if mode == "handoff":
            self.cli("team", "cleanup-containers", *old, "--run-id", rid, code=10)
            self.assertIn("--lease", args)
        with patch.object(isolated_runner.IsolatedRunner, "run", side_effect=AssertionError):
            with patch.object(isolated_runner.IsolatedRunner, "cleanup", return_value={"cleanup": "unconfirmed"}):
                self.cli(*args[6:], code=30)
            self.assertEqual(self.call("status")["pending_containers"], [item])
            self.cli(*args[6:])
        self.assertEqual(self.removals, [item["container_name"]])
        self.assertEqual(len(self.engines), 1)
        self.assertEqual(self.query("SELECT * FROM team_dev_results"), before)
        after = self.call("status")
        self.assertFalse(after.get("pending_containers"))
        self.assertEqual(after["stage"], status["stage"])
        with patch.object(self.ledger, "clock", return_value=instant):
            entry, = cleanup(self.manager, config, apply=True)["tasks"]
            self.assertEqual(entry["action"], "deleted", entry)

    def test_closed(self):
        self.closeout("closed")

    def test_expired(self):
        self.closeout("expired")

    def test_failed_peer(self):
        self.closeout("failed")

    def test_transfer(self):
        self.closeout("handoff")

    def test_wrong_receipt(self):
        rid = self.pending()
        self.ledger.close(self.call("status")["grant_id"])
        with transaction(self.manager.database) as db:
            db.execute("UPDATE team_dev_containers SET receipt_sha256=?", ("0" * 64,))
        self.call("cleanup-containers", "--run-id", rid, code=20)
        self.assertFalse(self.removals)
