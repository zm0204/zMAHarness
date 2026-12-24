"""Real CLI commands, local synthetic repositories and a shared ledger."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from functools import partial
from io import StringIO
import json
from pathlib import Path
import shlex
import subprocess
import sys
from threading import Barrier
import unittest
from unittest.mock import patch

from mah import cli, safe_apply, team_service
from mah.db import connect, connect_read_only
from mah.delivery_service import DeliveryService
from test_joint_service import CHECK_BOTH
import test_joint_service
from test_team_handoff_protection import transfer
from test_team_service import TeamCase


DECIDE = ("--decision-ref", "final:author", "--reason", "作者決定")


def tree(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
            for p in root.rglob("*")}


class AuthorCommands(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Checkpoint the ledger at each independent command boundary. Reuse sealed
        # archives, never the mutable project contents or a previous final decision.
        instant = cli.utc_now()
        cls.enterClassContext(patch("mah.cli.GrantLedger", partial(cli.GrantLedger, clock=lambda: instant)))
        cls.enterClassContext(patch("mah.cleanup.utc_now", return_value=instant))
        cls.case = c = TeamCase()
        cls.joint = j = test_joint_service.JointCliTests()
        for fixture in (c, j):
            cls.addClassCleanup(fixture.doCleanups)
            fixture.setUp()
        j.config = c.config
        cls.fail_marker = c.root / "fail"
        script = f"import pathlib,sys;sys.exit(int(pathlib.Path({str(cls.fail_marker)!r}).exists()))"
        c.start([dict(test_id="combined", argv=[sys.executable, "-I", "-B", "-c", script])])
        cls.db = c.manager.database
        cls.grant = c.call("status")["grant_id"]
        (c.controller / "main.txt").write_bytes(b"new\n")
        for number, name in enumerate(("one", "two"), 1):
            command = shlex.split(c.call("status")["next_step"])
            edits = c.json_file({name + ".txt": name + "\n"})
            rid = c.cli(*command[1:-1], edits)["run_id"]
            if number == 2:
                cls.before_collection = cls.db.read_bytes()
                cls.last = rid
            c.cli(*shlex.split(c.call("status")["next_step"])[1:])
        cls.rounds = cls.db.read_bytes()
        for stage in ("integrate", "accept", "report"):
            cmd = shlex.split(c.call("status")["next_step"])
            c.assertEqual(cmd[2], stage)
            out = c.cli(*cmd[1:])
            if stage == "integrate":
                cls.rid = out["run_id"]
                cls.pending = cls.db.read_bytes()
            if stage == "accept":
                cls.verified = cls.db.read_bytes()
        cls.sha = out["report_sha256"]
        cls.expiry = datetime.fromisoformat(out["expires_at"])
        cls.reported = cls.db.read_bytes()
        task = j.write("task.md", b"Update the interface")
        check = CHECK_BOTH + "; " + script
        plan = j.write("plan.json", [dict(test_id="both", argv=[sys.executable, "-I", "-B", "-c", check])])
        args = ("--task-id", "pair")
        prepared = j.mah("joint", "prepare", *args, "--repo", str(j.repo), "--task-file", task,
                         "--plan-file", plan, "--controller-file", "src/api.py",
                         "--worker-file", "ui.py", "--shared-file", "contract.txt")
        j.mah("grant", "approve", prepared["card_id"], "--sha", prepared["card_sha256"], "--via", "codex_prompt")
        j.mah("joint", "dispatch", *args, "--task-file", task, "--edits-file", j.write("edits.json", {"ui.py": "ui = 2\n"}))
        (Path(prepared["controller_workspace"]) / "src/api.py").write_bytes(b"api = 2\n")
        j.mah("joint", "accept-worker", *args)
        cls.jrid = j.mah("joint", "integrate", *args)["run_id"]
        cls.pair_pending = cls.db.read_bytes()
        cls.cache = cls.db.parent / "joint" / "pair-pair" / "service.json"
        cls.pending_cache = cls.cache.read_bytes()
        j.mah("joint", "accept", *args)
        cls.jsha = j.mah("joint", "report", *args)["report_sha256"]
        cls.ready = cls.db.read_bytes()
        cls.cached = cls.cache.read_bytes()

    def setUp(self):
        self.c = self.case
        self.reset()
        self.addCleanup(self.fail_marker.unlink, missing_ok=True)

    def reset(self, checkpoint=None, leased=False):
        self.db.write_bytes(checkpoint or self.ready)
        self.cache.write_bytes(self.pending_cache if checkpoint is self.pair_pending else self.cached)
        self.c.common = ["--task-id", "sample", "--controller-id", "lead"]
        if leased:
            transfer(self.c)

    def at(self, instant):
        self.enterContext(patch("mah.cli.GrantLedger", return_value=self.c.ledger))
        self.enterContext(patch.object(self.c.ledger, "clock", return_value=instant))
        self.enterContext(patch("mah.cleanup.utc_now", return_value=instant))

    def decisions(self):
        with closing(connect_read_only(self.db)) as db:
            return [json.loads(row[0]) for row in db.execute(
                "SELECT payload_json FROM delivery_events WHERE kind='decision' ORDER BY rowid")]

    def decide(self, command="reject", code=0, sha=None):
        return self.c.call(command, *DECIDE, "--report-sha256", sha or self.sha, code=code)

    def test_one_ref_across_joint_and_team(self):
        self.reset(self.pair_pending)
        for _ in range(2):
            result = self.joint.mah("joint", "reject", "--task-id", "pair", *DECIDE)
            self.assertEqual(result["delivery"]["accepted"], "rejected")
        self.assertEqual(len(self.decisions()), 1)
        self.assertNotIn("report_sha256", self.decisions()[0])
        self.assertIn("已經用過", self.decide("apply", 20)["error"])
        self.assertEqual((self.c.repo / "main.txt").read_bytes(), b"base\n")
        result = self.c.call("apply", "--report-sha256", self.sha, "--decision-ref", "final:new", "--reason", "同意")
        self.assertEqual(result["stage"], "completed")
        self.assertEqual((self.c.repo / "main.txt").read_bytes(), b"new\n")
        self.assertEqual(len(self.decisions()), 2)
        for name in ("main", "one", "two"):
            (self.c.repo / (name + ".txt")).write_bytes(b"base\n")
        (self.db.parent / "safe-apply" / self.rid).rename(self.c.root / "finished")

    def test_legacy_duplicate_references_remain_readable(self):
        self.decide()
        # Build the old two-decision history, then reopen it through both CLIs.
        with patch("mah.delivery_ledger.require_unused_ref"):
            self.joint.mah("joint", "reject", "--task-id", "pair", *DECIDE, "--report-sha256", self.jsha)
        self.assertEqual(self.c.call("status")["stage"], "rejected")
        self.assertEqual(self.joint.mah("joint", "status", "--task-id", "pair")["next"], "rejected")
        self.assertEqual([p["decision_ref"] for p in self.decisions()], [DECIDE[1]] * 2)

    def test_joint_failed_acceptance_needs_no_rejection(self):
        self.fail_marker.touch()
        for leased in (False, True):
            self.reset(self.pair_pending)
            args = ["--task-id", "pair"]
            if leased:
                sent = self.joint.mah("joint", "handoff", *args, "--controller", "first", "--to", "next",
                                      "--operation-id", "move")
                args.extend(["--controller", "next", "--lease", sent["lease"]])
            self.assertEqual(self.joint.mah("joint", "accept", *args, expect=30)["next"], "acceptance_failed")
            with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                code = cli.main(["--config", str(self.c.config), "joint", "reject", *args, *DECIDE])
            self.assertEqual(code, 10, out.getvalue() + err.getvalue())
            self.assertIn("任務已結束，專案沒有改變，不需要再拒絕", err.getvalue())
            self.assertEqual(self.decisions(), [])

    def test_simultaneous_ref_claims(self):
        ready = Barrier(2, timeout=60)
        decide = DeliveryService.decide

        def together(*args, **kwargs):
            ready.wait()
            return decide(*args, **kwargs)

        def run(args):
            return cli.main(["--config", str(self.c.config), *args, *DECIDE])

        commands = (["joint", "reject", "--task-id", "pair", "--report-sha256", self.jsha],
                    ["team", "reject", *self.c.common, "--report-sha256", self.sha])
        with (patch.object(DeliveryService, "decide", together), redirect_stdout(StringIO()) as out,
              redirect_stderr(StringIO()) as err, ThreadPoolExecutor(max_workers=2) as pool):
            self.assertEqual(sorted(pool.map(run, commands)), [0, 20], out.getvalue() + err.getvalue())
        self.assertIn("已經用過", out.getvalue() + err.getvalue())
        self.assertEqual(len(self.decisions()), 1)

    def test_only_identical_rejection_replays(self):
        for leased in (False, True):
            self.reset(leased=leased)
            self.assertEqual(self.decide(), self.decide())
            for action, reason, sha in (("apply", DECIDE[-1], self.sha), ("reject", "其他", self.sha),
                                        ("reject", DECIDE[-1], "0" * 64)):
                error = self.c.call(action, *DECIDE[:-1], reason, "--report-sha256", sha, code=10)
                self.assertIn("已經用過", error["error"])
            self.assertEqual(len(self.decisions()), 1)

    def test_replaced_hash_never_returns(self):
        self.reset(self.verified)
        instant = self.expiry - timedelta(minutes=29)
        self.at(instant)
        a = self.c.call("report")
        notes = self.c.json_file({"controller": [dict(test_id="local", status="passed")]})
        with patch.object(self.c.ledger, "clock", return_value=instant + timedelta(seconds=1)):
            b = self.c.call("report", "--self-tests-file", notes)
        self.assertNotEqual(a["report_sha256"], b["report_sha256"])
        error = self.c.call("report", "--self-tests-file", self.c.json_file({}), code=20)
        self.assertIn("校正時間", error["error"])
        self.assertEqual(self.c.call("report")["report_sha256"], b["report_sha256"])
        self.decide("apply", 10, a["report_sha256"])
        self.assertEqual(self.decisions(), [])

    def test_file_index_head_drift_before_decision(self):
        def git(*args):
            return subprocess.check_output(["git", "-C", self.c.repo, *args], timeout=30)

        source = self.c.repo / "main.txt"
        head = git("rev-parse", "HEAD").decode().strip()
        for leased in (False, True):
            for change in ("file", "index", "HEAD"):
                with self.subTest(leased=leased, change=change):
                    self.reset(leased=leased)
                    try:
                        if change == "file":
                            source.write_bytes(b"author\n")
                        elif change == "index":
                            git("update-index", "--chmod=+x", "main.txt")
                        else:
                            git("-c", "user.name=Fixture", "-c", "user.email=test@example.com", "-c",
                                "commit.gpgSign=false", "-c", "core.hooksPath=disabled", "commit", "--allow-empty", "-qm", "head")
                        before = source.read_bytes(), git("ls-files", "--stage"), git("rev-parse", "HEAD")
                        status = self.read_only_status()
                        for result in ([status, self.c.call("takeover")] if leased else [status]):
                            self.assertIn("專案已變動，這份報告不能採納；可以拒絕，或把專案還原到出卡時的內容",
                                          result.get("message", result["next_step"]))
                            choices = result["decision_steps"] if leased else result["next_step"]
                            self.assertNotIn("apply", choices)
                            self.assertIn("reject", choices)
                        error = self.decide("apply", 20)["error"]
                        self.assertIn("已變動", error)
                        self.assertIn("拒絕", error)
                        self.assertFalse(self.decisions())
                        self.assertEqual(self.c.call("report")["report_sha256"], self.sha)
                        self.assertEqual(self.decide()["stage"], "rejected")
                        self.assertEqual(before, (source.read_bytes(), git("ls-files", "--stage"), git("rev-parse", "HEAD")))
                    finally:
                        source.write_bytes(b"base\n")
                        git("update-ref", "HEAD", head)
                        git("read-tree", "HEAD")

    def test_reject_after_renewal_without_report(self):
        for leased in (False, True):
            self.reset(leased=leased)
            with (patch("mah.cli.GrantLedger", return_value=self.c.ledger),
                  patch.object(self.c.ledger, "clock", return_value=self.expiry),
                  patch("mah.cleanup.utc_now", return_value=self.expiry)):
                self.assertEqual(self.c.call("accept")["stage"], "pending_report")
                error = self.decide(code=10)["error"]
                self.assertIn("mah team reject " + " ".join(self.c.common), error)
                self.assertNotIn("--report-sha256", error)
                if leased:
                    self.c.cli("team", "reject", *self.c.common[:4], *DECIDE, code=10)
                self.assertFalse(self.decisions())
                self.assertEqual(self.c.call("reject", *DECIDE)["stage"], "rejected")
                self.assertNotIn("report_sha256", self.decisions()[0])

    def test_ended_before_integration_needs_no_rejection(self):
        for reason in ("closed", "superseded"):
            self.reset(self.rounds)
            if reason == "closed":
                self.c.cli("grant", "close", self.grant)
            else:
                original = self.c.common
                self.c.common = ["--task-id", "early-replacement", "--controller-id", "lead"]
                card = self.c.prepare()
                self.c.cli("grant", "approve", card["card_id"], "--sha", card["card_sha256"], "--via", "codex_prompt")
                self.c.common = original
            before = self.db.read_bytes()
            result = self.c.call("reject", *DECIDE, code=12)
            self.assertEqual(result["stop_reason"], reason)
            self.assertEqual(result["error"], "任務已結束，專案沒有改變，不需要再拒絕")
            self.assertEqual(before, self.db.read_bytes())

    def test_finished_tasks_never_record_rejection(self):
        for leased in (False, True):
            for reason in ("failed", "closed", "superseded"):
                with self.subTest(reason=reason, leased=leased):
                    self.reset(self.pending if reason == "failed" else self.ready, leased=leased)
                    if reason == "failed":
                        self.fail_marker.touch()
                        self.c.call("accept", code=30)
                        self.fail_marker.unlink()
                    elif reason == "closed":
                        self.c.cli("grant", "close", self.grant)
                    else:
                        original = self.c.common
                        self.c.common = ["--task-id", "replacement", "--controller-id", "lead"]
                        card = self.c.prepare()
                        self.c.cli("grant", "approve", card["card_id"], "--sha", card["card_sha256"], "--via", "codex_prompt")
                        self.c.common = original
                    error = self.decide(code=10 if reason == "failed" else 12)["error"]
                    self.assertIn("任務已結束，專案沒有改變，不需要再拒絕", error)
                    self.assertEqual(self.decisions(), [])
                    if reason != "failed":
                        with patch("mah.cleanup.utc_now", return_value=self.expiry + timedelta(days=1)):
                            self.assertEqual(self.read_only_status()["stop_reason"], reason)
                            if leased:
                                self.assertEqual(self.c.call("takeover")["stop_reason"], reason)

    def read_only_status(self):
        before = tree(self.db.parent)
        result = self.c.call("status")
        self.assertEqual(before, tree(self.db.parent))
        return result

    def test_pending_write_and_absent_ledger_status_are_read_only(self):
        other = TeamCase()
        self.addCleanup(other.doCleanups)
        other.setUp()
        before = tree(other.root)
        other.call("status", code=2)
        self.assertEqual(tree(other.root), before)
        with patch.object(safe_apply, "apply_accepted", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.decide("apply")
        self.assertEqual(self.read_only_status()["stage"], "write_pending")

    def test_status_during_accept_worker_uses_one_snapshot(self):
        self.reset(self.before_collection)
        before = self.c.call("status")
        original = team_service._discussion_status

        def finish(*args, **kwargs):
            board = original(*args, **kwargs)
            with patch.object(team_service, "_discussion_status", original):
                self.c.call("accept-worker", "--run-id", self.last)
            return board

        # WAL lets the independent command commit while the reader is still open.
        with closing(connect(self.db)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            with patch.object(team_service, "_discussion_status", finish):
                self.assertEqual(self.c.call("status"), before)
            self.assertIn("mah team integrate", self.c.call("status")["next_step"])
            db.execute("PRAGMA journal_mode=DELETE")

    def test_clock_rollback_and_single_read(self):
        for leased in (False, True):
            self.reset(leased=leased)
            past = self.expiry - timedelta(hours=1)
            with (patch("mah.cli.GrantLedger", return_value=self.c.ledger),
                  patch.object(self.c.ledger, "clock", return_value=past) as clock,
                  patch("mah.cleanup.utc_now", return_value=past) as now):
                state = self.c.call("status")
                now.assert_called_once()
                self.assertEqual(state["stage"], "clock_error")
                message = state.get("message", state["next_step"])
                self.assertIn("校正時間", message)
                if leased:
                    clock.reset_mock()
                    self.assertEqual(self.c.call("takeover")["message"], message)
                    clock.assert_called_once()
                for command in ("apply", "reject"):
                    self.assertEqual(self.decide(command, 10)["error"], message)
                self.assertFalse(self.decisions())

    def test_controller_edits_and_follow_next_step(self):
        for leased in (False, True):
            self.reset(self.rounds)
            path = self.c.controller / "main.txt"
            path.write_bytes(b"base\n")
            if leased:
                transfer(self.c)
            state = self.read_only_status()
            self.assertFalse(state["can_integrate"])
            self.assertEqual(state["unchanged_controller_files"], ["main.txt"])
            self.assertNotIn("mah team integrate", state["next_step"])
            self.assertEqual(state["message"], self.c.call("integrate", code=10)["error"])
            self.assertEqual(self.c.cli(*shlex.split(state["next_step"])[1:]), state)
            path.write_bytes(b"new\n")
            state = self.c.call("status")
            self.assertTrue(state["can_integrate"])
            if leased:
                for action in ("integrate", "accept", "report", "report"):
                    step = self.c.call("status")
                    self.assertEqual(step["next_step"], self.c.call("takeover")["next_step"])
                    command = step["next_step"]
                    self.assertIn("mah team " + action, command)
                    command = command.replace("<已檢閱的完整雜湊>", step.get("controller_review_sha256", ""))
                    self.c.cli(*shlex.split(command)[1:])
                reject = self.c.call("status")["decision_steps"]["reject"]
                self.assertEqual(self.c.cli(*shlex.split(reject.replace("<決定代號>", "author")
                                                      .replace("<作者理由>", "拒絕"))[1:])["stage"], "rejected")

    def test_joint_report_and_rejection_after_source_change(self):
        source = self.joint.repo / "ui.py"
        args = ["--task-id", "pair"]
        for leased in (False, True):
            self.reset()
            if leased:
                move = self.joint.mah("joint", "handoff", *args, "--controller", "lead", "--to", "next",
                                      "--operation-id", "transfer")
                args.extend(["--controller", "next", "--lease", move["lease"]])
            try:
                source.write_bytes(b"mine\n")
                choice = [*args, *DECIDE, "--report-sha256", self.jsha]
                self.joint.mah("joint", "apply", *choice, expect=20)
                self.assertEqual(self.joint.mah("joint", "report", *args)["report_sha256"], self.jsha)
                self.joint.mah("joint", "reject", *args, *DECIDE, expect=10)
                if leased:
                    self.joint.mah("joint", "reject", "--task-id", "pair", *DECIDE, "--report-sha256",
                                   self.jsha, expect=10)
                self.joint.mah("joint", "reject", *choice)
                self.joint.mah("joint", "reject", *choice)
                self.assertEqual(len(self.decisions()), 1)
                self.assertEqual(source.read_bytes(), b"mine\n")
            finally:
                source.write_bytes(b"ui = 1\n")

    def test_manual_confirmation_cannot_follow_new_evidence(self):
        config = self.c.config.read_bytes()
        self.addCleanup(self.c.config.write_bytes, config)
        for leased in (False, True):
            for update in ("accept", "report"):
                with self.subTest(leased=leased, update=update):
                    self.reset(self.verified if update == "report" else self.reported, leased=leased)
                    before = self.db.read_bytes()
                    if update == "accept":
                        with (patch("mah.cli.GrantLedger", return_value=self.c.ledger),
                              patch.object(self.c.ledger, "clock", return_value=self.expiry)):
                            self.c.call("accept")
                    else:
                        self.c.call("report")
                    after = self.db.read_bytes()
                    self.db.write_bytes(before)

                    def confirm(action, task, repo, report):
                        self.assertEqual(report and report["report_sha256"], self.sha if update == "accept" else None)
                        # Replay the independently committed CLI checkpoint while
                        # the terminal is still showing the old evidence.
                        self.db.write_bytes(after)
                        return "interactive_terminal_confirmation"

                    self.c.config.write_bytes(config + b'[approval]\nmode="manual_cli"\n')
                    with patch.object(cli, "_confirm_joint", confirm):
                        if update == "accept":
                            with (patch("mah.cli.GrantLedger", return_value=self.c.ledger),
                                  patch.object(self.c.ledger, "clock", return_value=self.expiry)):
                                self.assertIn("驗收已更新", self.decide(code=20)["error"])
                        else:
                            self.assertIn("最新團隊報告", self.c.call("reject", *DECIDE, code=10)["error"])
                    self.assertEqual(self.decisions(), [])
                    self.c.config.write_bytes(config)

    def test_joint_renewal_rejects_old_hash_and_allows_omission(self):
        for leased in (False, True):
            self.reset()
            args = ["--task-id", "pair"]
            if leased:
                sent = self.joint.mah("joint", "handoff", *args, "--controller", "first", "--to", "next",
                                      "--operation-id", "move")
                args.extend(["--controller", "next", "--lease", sent["lease"]])
            now = datetime.fromisoformat(json.loads(self.cached)["report_expires_at"])
            with (patch("mah.cli.GrantLedger", return_value=self.c.ledger),
                  patch.object(self.c.ledger, "clock", return_value=now),
                  patch("mah.cleanup.utc_now", return_value=now)):
                self.joint.mah("joint", "accept", *args)
                self.assertEqual(self.joint.mah("joint", "status", *args)["next"], "report")
                with redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()):
                    code = cli.main(["--config", str(self.c.config), "joint", "reject", *args, *DECIDE,
                                     "--report-sha256", self.jsha])
                self.assertEqual(code, 10)
                command = shlex.split(err.getvalue().split("。", 1)[1])
                self.assertEqual(command, ["python", "-B", "-m", "mah", "--config", str(self.c.config),
                                           "joint", "reject", *args, "--decision-ref", "final:<決定代號>",
                                           "--reason", "<作者理由>"])
                self.assertFalse(self.decisions())
                self.joint.mah("joint", "reject", *args, *DECIDE)
                self.assertNotIn("report_sha256", self.decisions()[0])

    def test_joint_report_reuse_and_clock_rollback(self):
        args = ["--task-id", "pair"]
        report = json.loads((self.c.manager.root / self.jrid / "joint" / (self.jsha + ".json")).read_bytes())
        instant = datetime.fromisoformat(report["receipt"]["reported_at"])
        first = report["receipt"]["summary"]
        old = self.joint.write("old.json", first)
        new = self.joint.write("new.json", first | {"goal": "新版"})
        with (patch("mah.cli.GrantLedger", return_value=self.c.ledger),
              patch.object(self.c.ledger, "clock", return_value=instant + timedelta(seconds=2))):
            self.assertEqual(self.joint.mah("joint", "report", *args)["report_sha256"], self.jsha)
            latest = self.joint.mah("joint", "report", *args, "--summary-file", new)
            self.assertNotEqual(latest["report_sha256"], self.jsha)
        self.at(instant)
        self.joint.mah("joint", "report", *args, "--summary-file", old, expect=20)
        self.joint.mah("joint", "apply", *args, *DECIDE, "--report-sha256", self.jsha, expect=10)
        self.assertEqual(self.decisions(), [])

    def test_joint_clock_and_read_only_query(self):
        args = ["--task-id", "pair"]
        past = datetime.fromisoformat(json.loads(self.cached)["report_expires_at"]) - timedelta(hours=1)
        for leased in (False, True):
            if leased:
                sent = self.joint.mah("joint", "handoff", *args, "--controller", "first", "--to", "next",
                                      "--operation-id", "move")
                args.extend(["--controller", "next", "--lease", sent["lease"]])
            before = tree(self.db.parent)
            with (patch("mah.cleanup.utc_now", return_value=past) as now,
                  patch("mah.cli.GrantLedger", return_value=self.c.ledger),
                  patch.object(self.c.ledger, "clock", return_value=past)):
                status = self.joint.mah("joint", "status", *args)
                now.assert_called_once()
                self.assertEqual(status["next"], "clock_error")
                self.assertIn("校正時間", status["next_instruction"])
                self.assertEqual(tree(self.db.parent), before)
                if leased:
                    self.assertEqual(self.joint.mah("joint", "takeover", *args)["next"], "clock_error")
                for action in ("apply", "reject"):
                    self.joint.mah("joint", action, *args, *DECIDE, "--report-sha256", self.jsha, expect=10)
                self.assertFalse(self.decisions())
