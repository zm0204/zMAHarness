"""Simulate a lost or changed review after reservation, with the launcher already waiting."""
from unittest.mock import patch

from mah import collaboration
from mah.run_manager import RunManager, WriteReleaseDenied
from test_import_context import ImportContextCase


class ReleaseTests(ImportContextCase):
    def deny(self, team, change):
        ref = self.review("second")
        card = self.propose(self.review(), ref, team=team)
        self.approve(card)
        release = RunManager.mark_write_releasing
        launch = collaboration._spawn_offline_writer
        sends, runs, reasons = [], [], []

        def spy(*args, **kwargs):
            process = launch(*args, **kwargs)
            send = process.stdin.write

            def write(data):
                sends.append(len(data))
                return send(data)
            process.stdin.write = write
            return process

        def invalidate(manager, rid, owner):
            runs.append(rid)
            run = manager.ledger.get_run(rid)
            self.assertEqual((run["state"], run["dispatch_consumed"]), ("RUNNING", 1))
            self.change(change + " WHERE review_id=?", ref[:32])
            try:
                return release(manager, rid, owner)
            except WriteReleaseDenied as exc:
                reasons.append(str(exc))
                raise

        with patch.object(RunManager, "mark_write_releasing", invalidate), \
                patch.object(collaboration, "_spawn_offline_writer", spy):
            if team:
                self.dispatch(1, "worker-1", {"one.txt": "never"}, code=10)
            else:
                self.cli("joint", "dispatch", "--task-id", "sample", "--task-file", self.task,
                         "--edits-file", self.json_file({"one.txt": "never"}), code=10)
        self.assertEqual(sends, [])
        self.assertIn("重新匯入、核准並重新出卡", reasons[0])
        rid, = runs
        run = self.ledger.get_run(rid)
        self.assertEqual((run["state"], run["state_reason"], run["dispatch_consumed"]),
                         ("CANCELLED", "write_release_denied", 0))
        self.assertEqual(self.ledger.get_grant(run["grant_id"])["used_dispatches"], 0)
        self.assertFalse((self.manager.root / rid / "DONE").exists())

    def test_joint_lost(self):
        self.deny(False, "DELETE FROM reviews")

    def test_team_lost(self):
        self.deny(True, "DELETE FROM reviews")

    def test_joint_changed(self):
        self.deny(False, "UPDATE reviews SET context=context||' '")

    def test_team_changed(self):
        self.deny(True, "UPDATE reviews SET context=context||' '")
