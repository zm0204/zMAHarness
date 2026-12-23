"""New proposal checks do not participate in approved-card reconstruction."""
from contextlib import closing
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_joint_review
import test_team_plan
from test_team_service import TeamCase
from mah import acceptance_paths, joint_service
from mah.db import connect_read_only
from mah.ledger import LedgerError


def plan(argv, cwd="."):
    return [dict(test_id="independent", argv=argv, cwd_relative=cwd)]


def forms(path):
    folder, _, name = path.rpartition("/")
    yield [sys.executable, "-I", "-B", path], "."
    yield ["python", "-m", "unittest", path[:-3].replace("/", ".") + ".Tests.test_one"], "."
    yield ["python", "-m", "pytest", "-q", path + "::test_one"], "."
    yield ["python", "-B", "./" + name], folder or "."
    yield ["python", "-m", "unittest", name[:-3]], folder or "."


class AcceptancePaths(unittest.TestCase):
    def test_all_team_writers_blocked_without_dev_tests(self):
        c = test_team_plan.TeamPlanTests()
        self.addCleanup(c.doCleanups)
        c.setUp()
        before = c.count()
        for path in test_team_plan.FILES.values():
            for argv, cwd in forms(path):
                with self.subTest(path=path, argv=argv), self.assertRaisesRegex(LedgerError, "共用唯讀.*呼叫"):
                    c.propose(integration_acceptance_plan=plan(argv, cwd))
                self.assertEqual(c.count(), before)

    def test_joint_controller_worker_and_relative_commands(self):
        c = test_joint_review.JointReviewTests()
        self.addCleanup(c.doCleanups)
        c.setUp()
        for path in ("src/api.py", "ui.py"):
            for argv, cwd in forms(path):
                with self.subTest(path=path, argv=argv), self.assertRaisesRegex(LedgerError, "共用唯讀.*呼叫"):
                    c.prepare(argv, cwd)
        with self.assertRaisesRegex(LedgerError, "共用唯讀"):
            c.prepare(["pytest", "..\\UI.py"], "src")
        with closing(connect_read_only(c.f.manager.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM cards").fetchone()[0], 0)
        self.assertIn("唯讀範圍", c.prepare(["python", "-m", "pytest", "-q"])["warnings"][0])

    def test_shared_paths_and_implicit_discovery(self):
        path = "tests/test_menu.py"
        for argv, cwd in forms(path):
            self.assertEqual(acceptance_paths.check(plan(argv, cwd), ["app.py"], [path]), {})
        for argv in (["python", "-m", "unittest", "discover"], ["pytest"], ["python", "-m", "pytest", "-q"]):
            self.assertIn("唯讀範圍", acceptance_paths.check(plan(argv), ["app.py"], [path])["warnings"][0])

    def test_approved_joint_card_completes_with_original_hash(self):
        c = test_joint_review.JointReviewTests()
        self.addCleanup(c.doCleanups)
        c.setUp()
        with patch.object(acceptance_paths, "check", return_value={}):
            card = c.prepare([sys.executable, "-I", "-B", "ui.py"])
        c.worker(card)
        joint_service.integrate(*c.args)
        joint_service.accept(*c.args)
        self.assertEqual(c.f.ledger.get_card(card["card_id"])["content_sha256"], card["card_sha256"])


class TeamProposalTests(TeamCase):
    def test_team_warns_for_discovery_without_changing_plan(self):
        proposal = self.prepare(plan(["python", "-m", "unittest", "discover"]))
        self.assertIn("唯讀範圍", proposal["warnings"][0])
        self.assertEqual(proposal, self.prepare(plan(["python", "-m", "unittest", "discover"])))

    def test_approved_team_card_completes_with_original_hash(self):
        (self.repo / "suite").mkdir()
        script = "suite/check.py"
        (self.repo / script).write_bytes(b"# fixture\n")
        for args in (["add", script], ["-c", "user.name=Fixture", "-c", "user.email=test@example.com",
                                      "-c", "commit.gpgSign=false", "-c", "core.hooksPath=disabled",
                                      "commit", "-qm", "fixture"]):
            subprocess.run(["git", "-C", self.repo, *args], check=True, timeout=20)
        self.workers[1]["write_scope"].append(script)
        tests = plan([sys.executable, "-I", "-B", "check.py"], "suite")
        self.assertIn("共用唯讀", self.prepare(tests, code=2)["error"])
        self.call("status", code=2)
        with patch.object(acceptance_paths, "check", return_value={}):
            self.start(tests)
        self.assertEqual(self.prepare(tests)["card_sha256"], self.prepared["card_sha256"])
        (Path(self.controller) / "main.txt").write_bytes(b"combined")
        self.round(1, "worker-1", {"one.txt": "first"})
        self.round(1, "worker-2", {"two.txt": "second"})
        self.assertEqual(self.call("integrate")["gate"], "ready")
        self.call("accept")
        self.assertFalse(self.call("report")["blockers"])
        self.assertEqual(self.call("status")["card_sha256"], self.prepared["card_sha256"])
