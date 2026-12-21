"""Joint controller changes through the public CLI and the managed writer double."""
from contextlib import closing
from pathlib import Path
import sys
import unittest

import test_joint_claude
import test_joint_service
from mah import joint_handoff
from mah.config import load_config
from mah.db import connect_read_only


class JointHandoffCliTests(unittest.TestCase):
    def test_successive_controllers_finish_one_dispatch_and_one_integration(self):
        fixture = test_joint_service.JointCliTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        mah = fixture.mah
        task = fixture.write("task.md", b"Update the interface")
        plan = fixture.write("plan.json", [{"test_id": "both", "argv": [
            sys.executable, "-I", "-B", "-c", test_joint_service.CHECK_BOTH]}])
        edits = fixture.write("edits.json", {"ui.py": "ui = 2\n"})
        task_args = ("--task-id", "paired")
        prepared = mah("joint", "prepare", *task_args, "--repo", str(fixture.repo),
                       "--task-file", task, "--plan-file", plan, "--controller-file", "src/api.py",
                       "--worker-file", "ui.py", "--shared-file", "contract.txt")
        mah("grant", "approve", prepared["card_id"], "--sha", prepared["card_sha256"], "--via", "codex_prompt")
        dispatch = ("joint", "dispatch", *task_args, "--task-file", task, "--edits-file", edits)
        mah(*dispatch)
        (Path(prepared["controller_workspace"]) / "src/api.py").write_bytes(b"api = 2\n")
        self.assertEqual([t["task_id"] for t in mah("joint", "list")["tasks"]], ["paired"])

        database = load_config(fixture.config).database

        def charges():
            with closing(connect_read_only(database)) as db:
                return [tuple(row) for row in db.execute(
                    "SELECT grant_id, used_dispatches, run_id FROM grants LEFT JOIN runs USING(grant_id)")]

        worker = charges()
        self.assertEqual(len(worker), 1)
        self.assertEqual(worker[0][1], 1)
        self.assertIsNotNone(worker[0][2])
        first = mah("joint", "handoff", *task_args, "--controller", "alpha", "--to", "bravo",
                    "--operation-id", "transfer-1")
        received = mah("joint", "takeover", *task_args, "--controller", "bravo")
        self.assertEqual(received["lease"], first["lease"])
        self.assertEqual(received["next"], "accept_worker")
        self.assertFalse(received["requires_user_approval"])
        self.assertTrue(received["redispatch_requires_user_approval"])
        bravo = ("--controller", "bravo", "--lease", first["lease"])
        self.assertEqual(mah("joint", "status", *task_args)["next"], "takeover")
        local = mah("joint", "status", *task_args, *bravo)
        self.assertEqual(local["controller_workspace"], prepared["controller_workspace"])
        self.assertEqual(local["controller_files"], ["src/api.py"])
        self.assertEqual(local["shared_files"], ["contract.txt"])
        for missing_or_old in ((), ("--controller", "bravo"), ("--controller", "alpha", "--lease", first["lease"])):
            with self.subTest(args=missing_or_old):
                mah("joint", "accept-worker", *task_args, *missing_or_old, expect=10)
        mah(*dispatch, *bravo, expect=10)
        mah("joint", "accept-worker", *task_args, *bravo)
        second = mah("joint", "handoff", *task_args, *bravo, "--to", "charlie", "--operation-id", "transfer-2")
        self.assertNotEqual(second["lease"], first["lease"])
        charlie = ("--controller", "charlie", "--lease", second["lease"])
        mah("joint", "integrate", *task_args, *bravo, expect=10)
        mah("joint", "integrate", *task_args, "--controller", "charlie", "--lease", first["lease"], expect=10)
        self.assertEqual(charges(), worker)

        def current(action, *args):
            return mah("joint", action, *task_args, *charlie, *args)

        self.assertEqual(current("takeover")["next"], "integrate")
        self.assertEqual(current("integrate")["gate"], "ready")
        self.assertEqual(current("takeover")["next"], "accept")
        self.assertEqual([t["status"] for t in current("accept")["tests"]], ["passed"])
        self.assertEqual(current("takeover")["next"], "report")
        report = current("report")
        self.assertEqual(report["blockers"], [])
        self.assertEqual(current("takeover")["next"], "await_user_decision")
        self.assertEqual((fixture.repo / "ui.py").read_bytes(), b"ui = 1\n")
        decision = ("--decision-ref", "final:approved", "--reason", "作者確認採納並套用",
                    "--report-sha256", report["report_sha256"])
        mah("joint", "apply", *task_args, *bravo, *decision, expect=10)
        self.assertEqual((fixture.repo / "ui.py").read_bytes(), b"ui = 1\n")
        self.assertEqual(current("apply", *decision)["phase"], "applied")
        self.assertEqual(current("takeover")["next"], "done")
        self.assertEqual((fixture.repo / "ui.py").read_bytes(), b"ui = 2\n")
        self.assertEqual((fixture.repo / "src/api.py").read_bytes(), b"api = 2\n")
        final = charges()
        self.assertEqual(len(final), 2)
        self.assertIn(worker[0], final)
        self.assertEqual(sum(used for _, used, _ in final), 2)

    def test_managed_writer_takeover_does_not_launch_or_probe_again(self):
        fixture = test_joint_claude.JointClaudeTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        prepared = fixture.prepare()
        fixture.configure_worker(prepared)
        grant_id = fixture.approve(prepared)
        fixture.dispatch()
        (Path(prepared["controller_workspace"]) / "api.txt").write_bytes(b"new\n")
        sent = joint_handoff.transfer(*fixture.args, controller="alpha", to="bravo", operation_id="transfer-1")
        received = joint_handoff.takeover(*fixture.args, controller="bravo", lease=sent["lease"])
        self.assertEqual(received["next"], "accept_worker")
        fixture.assert_managed_worker()
        self.assertEqual(fixture.ledger.get_grant(grant_id)["used_dispatches"], 1)
        fixture.assert_source()
