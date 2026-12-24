"""What each side of a controller handoff sees, with offline Workers and a local ledger."""
from contextlib import chdir, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shlex
from unittest.mock import patch

from mah import cli
from mah.config import load_config
from test_team_service import TeamCase


ONE, TWO = "worker-1", "worker-2"


class HandoffCase(TeamCase):
    def transfer(self, to="second", code=0):
        return self.call("handoff", "--to", to, "--operation-id", "to-" + to, code=code)

    def follow(self, sent):
        self.common = ["--task-id", "sample", "--controller-id", sent["controller"], "--lease", sent["lease"]]

    def tasks(self):
        return self.cli("team", "list")["tasks"]


class DiscoveryTests(HandoffCase):
    def test_transfer_prints_one_complete_command_even_for_a_relative_config(self):
        self.start()
        with chdir(self.root):
            out = io.StringIO()
            with redirect_stdout(out):
                code = cli.main(["--config", self.config.name, "team", "handoff", *self.common,
                                 "--to", "second", "--operation-id", "move"])
        self.assertEqual(code, 0)
        sent = json.loads(out.getvalue())
        args = shlex.split(sent["next_step"])
        self.assertEqual(args[:9], ["python", "-B", "-m", "mah", "--config", str(self.config), "team", "takeover",
                                    "--task-id"])
        self.assertEqual(args[9:12], ["sample", "--controller-id", "second"])
        self.assertIn("交接給 second", sent["message"])
        self.assertIn(str(Path(cli.__file__).resolve().parents[1]), sent["message"])
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(args[4:]), 0)
        self.assertEqual(json.loads(out.getvalue())["controller"], "second")

    def test_list_finds_the_task_without_its_name(self):
        self.prepared = self.prepare()
        row, = self.tasks()
        self.assertEqual((row["task_id"], row["controller"], row["stage"], row["expires_at"]),
                         ("sample", "lead", "awaiting_approval", None))
        self.assertEqual(row["project"], json.loads(self.ledger_card())["repo_root"])
        self.start()
        self.assertEqual(self.tasks()[0]["stage"], self.call("status")["stage"])
        self.follow(self.transfer())
        before = self.ledger.database.read_bytes()
        row, = self.tasks()
        self.assertEqual(self.ledger.database.read_bytes(), before)
        self.assertEqual((row["controller"], row["epoch"], row["stage"]), ("second", 1, "developing"))
        self.assertEqual(row["expires_at"], self.call("status")["expires_at"])
        self.assertTrue(row["expires_at_local"])
        step = shlex.split(row["next_step"].replace("python -B -m mah --config ", ""))
        self.assertEqual(step[-5:], ["takeover", "--task-id", "sample", "--controller-id", "second"])
        self.assertEqual(self.call("takeover")["epoch"], 1)

    def ledger_card(self):
        from mah.ledger import GrantLedger
        return GrantLedger(load_config(self.config).database).get_card(self.prepared["card_id"])["content_json"]

    def test_one_broken_task_does_not_hide_the_others(self):
        self.start()
        other = self.common.copy()
        self.common[1] = "another"
        self.prepare()
        self.common = other
        with patch("mah.team_service._status", side_effect=[KeyError("x"), dict(stage="developing", expires_at=None)]):
            rows = {row["task_id"]: row for row in self.tasks()}
        self.assertEqual(rows["sample"]["stage"], "reconcile")
        self.assertEqual(rows["another"]["stage"], "developing")

    def test_list_without_a_ledger_creates_nothing(self):
        self.cli("team", "list", code=2)
        self.assertFalse(load_config(self.config).database.exists())
