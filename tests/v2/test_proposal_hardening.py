"""Regression tests for proposal Workers with offline fixtures."""
from datetime import timedelta
import sys
import unittest
from unittest.mock import patch

from mah.cleanup import cleanup
from mah.config import load_config
from mah.run_manager import RunManager
import test_proposal_flows as flows
from test_proposal_flows import ONE

from mah import proposal
from test_proposal_flows import edit


class ByteTests(unittest.TestCase):
    def test_delete_cannot_strip_outside_match(self):
        plan, bad = proposal.plan_edits([edit("a", ("b", ""))], {"a": b"a\r\n\r\n\r\nb"}, {"a"})
        self.assertEqual(plan, {})
        self.assertIn("檔尾", bad[0]["problem"])

    def test_context_and_bom(self):
        for raw, old, new, want in [
                (b"a\r\nb\nc\r\nd", "a\nb\nc", "A\nb\nC", b"A\r\nb\nC\r\nd"),
                (b"a\r\nb\nc\r\nd", "a\nb\nc\nd", "A\nb\nd", b"A\r\nb\nd"),
                ("\ufeff甲\r\n中\r\n乙".encode(), "中", "文", "\ufeff甲\r\n文\r\n乙".encode()),
                (b"a\r\nb\nc\r\nd", "a\nb\nc", "A\nextra\nb\nC", b"A\r\nextra\r\nb\nC\r\nd")]:
            with self.subTest(raw=raw):
                self.assertEqual(proposal.plan_edits([edit("a", (old, new))], {"a": raw}, {"a"}),
                                 ({"a": want}, []))


class TeamTests(flows.StandInCase):
    mixed = flows.TeamProposalTests.mixed
    send = flows.TeamProposalTests.send
    receive = flows.TeamProposalTests.receive

    def cleaned(self):
        with patch.object(self.ledger, "clock", return_value=self.ledger.clock() + timedelta(days=60)):
            entry, = cleanup(self.manager, load_config(self.config), apply=True)["tasks"]
        self.assertEqual(entry["action"], "deleted", entry)

    def deny(self, adapter):
        self.mixed(first=adapter)
        name = "oracle_final.py"
        source = self.repo / name
        source.write_bytes(b"print('CANARY_INITIAL')")
        plan = [dict(test_id="oracle", argv=[sys.executable, "-I", "-B", name])]
        self.prepare = lambda *_: self.call(
            "prepare", "--repo", self.repo, "--task-file", self.task, "--controller-file", "main.txt",
            "--workers-file", self.json_file(self.workers), "--plan-file", self.json_file(plan),
            "--acceptance-only-file", name)
        self.start()
        release = RunManager.mark_write_releasing
        runs = []

        def change(manager, rid, process):
            runs.append(rid)
            source.write_bytes(b"print('CANARY_CHANGED')")
            return release(manager, rid, process)

        with patch.object(RunManager, "mark_write_releasing", change):
            self.assertIn("來源已變動", self.send(ONE, code=10)["error"])
        self.assertEqual(self.launched(), [])
        run = self.ledger.get_run(runs[0])
        self.assertEqual((run["state"], run["state_reason"], run["dispatch_consumed"]),
                         ("CANCELLED", "write_release_denied", 0))
        self.assertEqual(self.ledger.get_grant(run["grant_id"])["used_dispatches"], 0)
        self.cleaned()

    def test_codex_release(self):
        self.deny("codex-exec")

    def test_claude_release(self):
        self.deny("claude-print")
