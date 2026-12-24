"""Drive a sealed, offline team through the author decision and crash recovery."""
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import re
import shlex
import sys
import unittest
from unittest.mock import patch

from mah import cli, collaboration, delivery_service, joint_service, safe_apply
from mah.db import connect_read_only
from mah.delivery_ledger import DeliveryLedger, joint_expiry
from mah.delivery_service import DeliveryService
from mah.team_discussion import TeamDiscussion
from test_team_service import TeamCase


class TeamProgressTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Reuse the expensive real Git snapshots, executions and immutable seals.
        # Each test starts with a private copy of the relevant ledger checkpoint.
        cls.case = c = TeamCase()
        cls.addClassCleanup(c.doCleanups)
        c.setUp()
        cls.fail_test = c.root / "fail-test"
        script = ("import sys, pathlib; print('checking files'); "
                  f"sys.exit(7 if pathlib.Path({str(cls.fail_test)!r}).exists() else 0)")
        c.start([dict(test_id="combined", argv=[sys.executable, "-I", "-B", "-c", script])])
        cls.db = c.manager.database
        cls.files = {"main.txt": b"controller\n", "one.txt": b"first\n", "two.txt": b"second\n"}
        (c.controller / "main.txt").write_bytes(cls.files["main.txt"])
        cls.worker_run = c.round(1, "worker-1", {"one.txt": "first\n"})["run_id"]
        c.round(1, "worker-2", {"two.txt": "second\n"})
        cls.rounds = cls.db.read_bytes()
        cls.integrated = c.call("integrate")
        cls.run_id = cls.integrated["run_id"]
        cls.pending = cls.db.read_bytes()
        c.call("accept")
        cls.accepted = cls.db.read_bytes()
        cls.reported = c.call("report")
        cls.ready = cls.db.read_bytes()
        cls.service = DeliveryService(c.manager)
        verified = cls.service.history(cls.run_id)[-1]["payload"]
        cls.expires = joint_expiry(verified["verified_at"])

    def setUp(self):
        self.db.write_bytes(self.ready)
        self.call = self.case.call
        self.addCleanup(self.restore)

    def restore(self):
        self.fail_test.unlink(missing_ok=True)
        for name in self.files:
            (self.case.repo / name).write_bytes(b"base\n")
        # Keep prior write backups separate until the entire fixture is removed.
        backup = self.db.parent / "safe-apply" / self.run_id
        if backup.exists():
            self.assertTrue(backup.resolve().is_relative_to(self.case.root))
            backup.rename(self.case.root / self._testMethodName)

    def at(self, instant):
        self.enterContext(patch("mah.cli.GrantLedger", return_value=self.case.ledger))
        self.enterContext(patch.object(self.case.ledger, "clock", return_value=instant))
        self.enterContext(patch("mah.cleanup.utc_now", return_value=instant))

    def status(self, stage, result=None, action=None):
        before = self.db.read_bytes()
        state = self.call("status")
        self.assertEqual(self.db.read_bytes(), before, "status modified the ledger")
        self.assertEqual(state["stage"], stage)
        if result is not None:
            self.assertEqual(result["next_step"], state["next_step"])
        if action:
            for arg in ("mah team " + action, "--task-id sample", "--controller-id lead"):
                self.assertIn(arg, state["next_step"])
        return state

    def follow(self, state, code=0):
        program, group, *args = shlex.split(state["next_step"])
        self.assertEqual((program, group), ("mah", "team"))
        return self.case.cli(group, *args, code=code)

    def decision(self, action="apply", report=None, code=0):
        sha = (report or self.reported)["report_sha256"]
        return self.call(action, "--report-sha256", sha, "--reason", "作者已確認",
                         "--decision-ref", "final:author", code=code)

    def decisions(self):
        return [e["payload"]["decision"] for e in self.service.history(self.run_id) if e["kind"] == "decision"]

    def source(self):
        return {name: (self.case.repo / name).read_bytes() for name in self.files}

    def unchanged(self):
        self.assertEqual(self.source(), dict.fromkeys(self.files, b"base\n"))

    def interrupt_after(self, owner, name, command):
        original = getattr(owner, name)

        def interrupt(*args, **kwargs):
            original(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(owner, name, interrupt), self.assertRaises(KeyboardInterrupt):
            command()

    def test_accept_and_report_resume_after_commit_without_second_test_or_report(self):
        self.db.write_bytes(self.pending)
        self.status("pending_acceptance", self.integrated, "accept")
        self.interrupt_after(joint_service, "_verify", lambda: self.call("accept"))
        with patch.object(joint_service, "_run_tests", side_effect=AssertionError("second test execution")):
            accepted = self.call("accept")
        self.status("pending_report", accepted, "report")
        self.interrupt_after(DeliveryLedger, "record_joint_report", lambda: self.call("report"))
        pinned = self.service.journal.latest_joint_report(self.run_id)
        self.at(self.case.ledger.clock() + timedelta(minutes=1))
        report = self.call("report")
        state = self.status("awaiting_decision", report)
        self.assertEqual(report["report_sha256"], pinned["report_sha256"])
        self.assertEqual(state["report_sha256"], report["report_sha256"])
        with closing(connect_read_only(self.db)) as db:
            count = db.execute("SELECT count(*) FROM run_events WHERE run_id=? AND to_state='JOINT_REPORTED'",
                               (self.run_id,)).fetchone()[0]
        self.assertEqual(count, 1)

    def test_missing_project_and_restored_source(self):
        repo = self.case.repo
        moved = repo.with_name("moved")
        repo.rename(moved)
        try:
            state = self.status("awaiting_decision")
            self.assertIn("找不到專案目錄", state["message"])
            self.assertNotIn("apply", state["decision_steps"])
        finally:
            moved.rename(repo)
        source = repo / "main.txt"
        source.write_bytes(b"changed")
        self.assertNotIn("apply", self.status("awaiting_decision")["decision_steps"])
        source.write_bytes(b"base\n")
        self.assertIn("apply", self.status("awaiting_decision", self.reported)["decision_steps"])
        self.assertEqual(self.decision()["stage"], "completed")
        self.assertEqual(self.source(), self.files)

    def test_expiry_renews_same_candidate_and_requires_new_report_before_apply(self):
        state = self.status("awaiting_decision", self.reported)
        self.assertEqual(state["expires_at"], self.expires)
        self.assertEqual(state["report_sha256"], self.reported["report_sha256"])
        self.at(datetime.fromisoformat(self.expires))
        expired = self.status("acceptance_expired", action="accept")
        self.assertIn("mah team report", expired["message"])
        self.decision(code=10)
        self.unchanged()
        pending = self.status("pending_report", self.follow(expired), "report")
        renewed = self.follow(pending)
        self.assertNotEqual(renewed["report_sha256"], state["report_sha256"])
        self.assertEqual(self.status("awaiting_decision", renewed)["integration_run_id"], self.run_id)
        self.decision(code=10)
        self.assertEqual(self.decisions(), [])
        self.status("completed", self.decision(report=renewed))
        self.assertEqual(self.source(), self.files)
        self.assertEqual(self.decisions(), ["accept_and_apply"])

    def test_inline_team_guide_commands(self):
        guide = Path(__file__).resolve().parents[2] / ".agents/skills/zmaharness/references/team.md"
        lines = re.findall(r"`python -B -m mah ([^`]+)`", guide.read_text(encoding="utf-8"))
        commands = {args[1]: args for args in map(shlex.split, lines)}
        self.assertEqual(set(commands), {"status", "recover", "reject", "close", "setup", "check"})
        for action in ("setup", "check"):  # Listed for the author. Only setup with a flag downloads.
            self.assertEqual(commands[action], ["isolation", action])
            self.assertFalse(vars(cli.parser().parse_args(commands[action])).get("confirm_download"))
        state = self.case.cli(*commands["status"])
        self.assertEqual(state["stage"], "awaiting_decision")
        with patch.object(safe_apply, "apply_accepted", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.decision()
        self.assertEqual(self.case.cli(*commands["recover"])["stage"], "completed")
        self.assertEqual(self.source(), self.files)
        self.restore()
        self.db.write_bytes(self.ready)
        reject = [state["report_sha256"] if v == "<report_sha256>" else v for v in commands["reject"]]
        self.assertEqual(self.case.cli(*reject)["stage"], "rejected")
        self.unchanged()
        self.db.write_bytes(self.rounds)
        self.case.cli(*(state["grant_id"] if v == "<團隊授權>" else v for v in commands["close"]))
        self.assertEqual(self.call("status")["stop_reason"], "closed")

    def test_interrupted_apply_reuses_decision_and_installs_each_file_once(self):
        with patch.object(safe_apply, "apply_accepted", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.decision()
        self.status("write_pending", action="recover")
        self.unchanged()
        with patch.object(safe_apply, "_install", wraps=safe_apply._install) as install:
            self.status("completed", self.decision())
            self.status("completed", self.call("recover"))
            self.status("completed", self.decision())
        self.assertEqual(install.call_count, len(self.files))
        self.assertEqual(self.decisions(), ["accept_and_apply"])
        self.assertEqual(self.source(), self.files)

    def test_sealed_integration_survives_expired_grant_and_retired_controller_copy(self):
        state = self.status("awaiting_decision")
        self.at(datetime.fromisoformat(state["grant_expires_at"]))
        copy = self.case.controller
        retired = copy.with_name("retired")
        copy.rename(retired)
        self.addCleanup(retired.rename, copy)
        expired = self.status("acceptance_expired", action="accept")
        self.assertFalse(expired["stopped"])
        refreshed = self.follow(self.follow(expired))
        self.assertNotEqual(refreshed["report_sha256"], self.reported["report_sha256"])
        self.status("completed", self.decision(report=refreshed))
        self.assertEqual(self.source(), self.files)

    def test_recover_interrupted_rollback_restores_source_even_after_expiry(self):
        with patch.object(safe_apply, "_rollback", side_effect=KeyboardInterrupt):
            self.interrupt_after(safe_apply, "_install", self.decision)
        self.assertEqual(sum(value != b"base\n" for value in self.source().values()), 1)
        self.at(datetime.fromisoformat(self.expires))
        pending = self.status("write_pending", action="recover")
        self.interrupt_after(safe_apply, "_undo", lambda: self.follow(pending))
        self.status("write_pending", action="recover")
        with patch.object(safe_apply, "_undo", side_effect=OSError("busy")):
            conflict = self.follow(pending, code=30)
            self.assertTrue(conflict["conflicts"])
            self.assertIn(conflict["conflicts"][0], conflict["error"])
            self.status("write_pending", conflict, "recover")
        for _ in range(2):
            self.status("rolled_back", self.call("recover"))
            self.unchanged()
        self.assertEqual(self.decisions(), ["accept_and_apply"])

    def test_author_ends_a_writeback_that_cannot_be_undone(self):
        with patch.object(safe_apply, "_rollback", side_effect=KeyboardInterrupt):
            self.interrupt_after(safe_apply, "_install", self.decision)
        name, = (name for name, value in self.source().items() if value != b"base\n")
        target = self.case.repo / name
        target.unlink()
        target.write_bytes(b"author\n")
        shown = self.call("recover", code=30)
        row, = shown["unfinished_writeback"]["files"]
        self.assertEqual((row["path"], Path(row["original"]).read_bytes()), (name, b"base\n"))
        self.assertEqual(self.status("write_pending", shown, "recover")["decision_steps"], shown["decision_steps"])
        target.write_bytes(b"author again\n")
        settle = shlex.split(shown["decision_steps"]["settle"].split(" team ")[1])
        before = self.db.read_bytes()
        self.assertIn("又有變動", self.case.cli("team", *settle, code=20)["error"])
        self.assertEqual(self.db.read_bytes(), before)
        settle = shlex.split(self.call("status")["decision_steps"]["settle"].split(" team ")[1])
        left_out = settle.index("--reason")
        self.case.cli("team", *settle[:left_out], code=2)
        project = self.source()
        done = self.case.cli("team", *settle)
        self.assertEqual((done["stage"], done["phase"], done["next"]), ("rolled_back", "settled", "writeback_stopped"))
        self.assertIn("備份在", done["message"])
        self.assertEqual(self.source(), project)
        self.assertEqual(self.case.cli("team", *settle)["phase"], "settled")
        self.status("rolled_back", self.call("recover"))
        self.assertEqual(self.source(), project)
        self.assertEqual(self.decisions(), ["accept_and_apply"])

    def test_unstarted_write_expires_without_installation(self):
        with patch.object(safe_apply, "apply_accepted", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.decision()
        self.at(datetime.fromisoformat(self.expires))
        with patch.object(safe_apply, "_install", side_effect=AssertionError("expired write")):
            self.status("write_expired", self.call("recover"))
        self.assertEqual(self.decisions(), ["accept_and_apply"])
        self.unchanged()

    def test_interrupted_reject_never_repeats_the_decision(self):
        self.interrupt_after(DeliveryService, "decide", lambda: self.decision("reject"))
        self.status("rejected", self.decision("reject"))
        self.assertEqual(self.decisions(), ["reject"])
        self.unchanged()

    def test_reject_without_published_report_defers_to_delivery(self):
        self.db.write_bytes(self.accepted)
        rejected = self.call("reject", "--decision-ref", "final:withdraw", "--reason", "作者決定不採用")
        self.status("rejected", rejected)
        self.assertEqual(self.decisions(), ["reject"])
        self.unchanged()

    def test_other_controller_cannot_advance_a_team(self):
        for action in ("accept", "report", "apply", "reject", "recover"):
            with self.subTest(action=action):
                args = ["--controller-id", "other"]
                if action in ("apply", "reject"):
                    args.extend(["--report-sha256", self.reported["report_sha256"],
                                 "--decision-ref", "final:other", "--reason", "另一位主控"])
                self.assertIn("主控", self.call(action, *args, code=10)["error"])
        self.status("awaiting_decision", self.reported)
        self.assertEqual(self.decisions(), [])
        self.unchanged()

    def test_open_technical_issue_and_ambiguity_identified_on_apply(self):
        self.db.write_bytes(self.pending)
        board = TeamDiscussion(self.db, "sample", self.case.prepared["card_sha256"])
        request = dict(kind="requirement", summary="排序", detail="排序清單", approval_ref="brief")
        head = board.post_controller("lead", 0, [request], expected=board.create()).head
        board.post_worker("worker-1", self.worker_run, [
            dict(kind="technical", parent="sample:1", summary="排序穩定性"),
            dict(kind="ambiguity", parent="sample:1", summary="升冪或降冪"),
        ], expected=head)
        self.call("accept")
        report = self.call("report")
        response = self.decision(report=report, code=10)
        for ref in ("sample:3", "sample:4"):
            self.assertIn(ref, response["error"])
        self.assertEqual(self.decisions(), [])
        self.unchanged()

    def test_failed_acceptance_retains_log_and_blocks_write(self):
        self.db.write_bytes(self.pending)
        self.fail_test.touch()
        failure = self.call("accept", code=30)
        state = self.status("acceptance_failed", failure)
        with patch.object(joint_service, "_run_tests", side_effect=AssertionError("retry of failed execution")):
            self.assertEqual(self.follow(state, code=30), failure)
        test, = failure["tests"]
        self.assertEqual((test["test_id"], test["exit_code"]), ("combined", 7))
        self.assertIn("checking files", test["stdout_tail"])
        self.assertTrue(Path(test["stdout_path"]).is_file())
        self.assertEqual(self.decisions(), [])
        self.unchanged()

    def test_interrupted_failed_acceptance_only_reopens_the_bound_logs(self):
        self.db.write_bytes(self.pending)
        self.fail_test.touch()
        self.interrupt_after(joint_service, "_verify", lambda: self.call("accept"))
        self.fail_test.unlink()
        with patch.object(joint_service, "_run_tests", side_effect=AssertionError("unexpected execution")):
            result = self.follow(self.status("acceptance_failed"), code=30)
        self.assertEqual(result["tests"][0]["exit_code"], 7)
        Path(result["tests"][0]["stdout_path"]).write_bytes(b"unexpected data")
        self.assertIn("紀錄", self.call("accept", code=20)["error"])
        self.unchanged()

    def test_blocked_gate_is_distinct_from_failed_acceptance(self):
        self.db.write_bytes(self.rounds)
        run_gate = delivery_service.runner.run_gate

        def blocked(*args, **kwargs):
            return run_gate(*args, **kwargs) | dict(verdict="BLOCKED", category="checker_error", reason="interrupted")

        with patch.object(delivery_service.runner, "run_gate", blocked):
            failure = self.call("integrate", code=30)
        self.status("gate_blocked", failure)
        self.unchanged()

    def test_definite_launch_failure_cannot_use_remaining_rounds(self):
        self.db.write_bytes(self.rounds)

        def not_started(manager, *, run_id, **kwargs):
            invocation = (manager.root / run_id / "invocation.json").read_bytes()
            manager.record_write_not_started(run_id, invocation, dict(errno=2, winerror=None))

        with patch.object(collaboration, "_run_offline_writer", not_started):
            failure = self.case.dispatch(2, "worker-1", {}, code=30)
        state = self.status("stopped", failure)
        self.assertEqual(state["runs"][-1]["reason"], "process_not_started")
        self.assertEqual(state["stop_reason"], "failed")
        self.case.dispatch(2, "worker-2", {}, code=10)
        self.unchanged()

    def test_failed_closed_and_expired_teams_have_no_dispatch_step(self):
        self.db.write_bytes(self.rounds)
        with patch("mah.cleanup.utc_now", return_value=self.case.ledger.clock() + timedelta(days=1)):
            self.assertEqual(self.status("stopped")["stop_reason"], "expired")
        grant = next(g for g in self.case.ledger.list_grants() if g["card_id"] == self.case.prepared["card_id"])
        self.case.cli("grant", "close", grant["grant_id"])
        self.assertEqual(self.status("stopped")["stop_reason"], "closed")
        self.db.write_bytes(self.rounds)
        writer = collaboration._run_offline_writer

        def fail(*args, **kwargs):
            return writer(*args, **(kwargs | dict(scenario="failed")))

        with patch.object(collaboration, "_run_offline_writer", fail):
            failure = self.case.dispatch(2, "worker-1", {}, code=30)
        state = self.status("stopped", failure)
        self.assertEqual(state["stop_reason"], "failed")
        self.assertNotIn("mah team dispatch", state["next_step"])
