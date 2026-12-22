"""Exercise the real waiting launcher, using only local Python writers."""
from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_claude_write
import test_delivery_service
import test_joint_claude
import test_joint_review
from mah import collaboration, joint_handoff, joint_service, team_service
from mah.db import connect_read_only
from mah.fake_adapter import FakeAdapter
from mah.ledger import GrantLedger, LedgerError
from mah.run_manager import RunManager
from test_team_service import TeamCase


def events(manager, rid):
    with closing(connect_read_only(manager.database)) as db:
        return [(row[0], json.loads(row[1] or "{}")) for row in db.execute(
            "SELECT to_state,detail_json FROM run_events WHERE run_id=? ORDER BY id", (rid,))]


class ReleaseTests(TeamCase):
    def refused(self, manager, rid):
        run = manager.ledger.get_run(rid)
        self.assertEqual((run["state"], run["dispatch_consumed"]), ("CANCELLED", 0))
        self.assertEqual(manager.ledger.get_grant(run["grant_id"])["used_dispatches"], 0)
        self.assertFalse((manager.root / rid / "DONE").exists())
        history = events(manager, rid)
        self.assertEqual([s for s, d in history],
                         ["RESERVED", "PREPARED", "LAUNCHING", "RUNNING", "RUNNING", "CANCELLED"])
        waiting, denied, cancelled = [d for s, d in history[-3:]]
        self.assertEqual(waiting["process"], denied["process"])
        self.assertEqual(waiting["write_launch"]["stage"], "waiting")
        self.assertEqual(denied["write_launch"]["stage"], "denied")
        self.assertTrue(cancelled["tree_empty"] and cancelled["refund"] and cancelled["refusal"])
        self.assertEqual(manager.process_probe(waiting["process"]["pid"])[0], "gone")

    def managed(self):
        joint = test_joint_claude.JointClaudeTests()
        self.addCleanup(joint.doCleanups)
        joint.setUp()
        f = joint.fixture
        self.config = f.root / "harness.local.toml"
        self.task.write_bytes(joint.task)
        self.repo = f.repo
        self.workers = [dict(participant="worker-1", write_scope=["answer.txt"], adapter="claude-print",
                             model="sonnet", effort="low"), dict(participant="worker-2", write_scope=["local.txt"])]

        def spawn(argv, **options):
            if argv[0] == str(f.exe):
                return f.spawn(argv, **options)
            args = list(argv)
            offset = args.index(str(f.exe))
            args[offset:offset + 1] = [sys.executable, "-I", "-B", "-c",
                                       "from pathlib import Path; Path('answer.txt').write_bytes(b'ran')"]
            return subprocess.Popen(args, **options)

        joint.spawn.side_effect = spawn
        return joint

    def refusals(self, managed):
        joint = self.managed() if managed else None
        filename = "answer.txt" if managed else "one.txt"
        options = [] if managed else ["--edits-file", self.json_file({filename: "ran"})]
        original = (self.repo / filename).read_bytes()
        release = RunManager.mark_write_releasing
        for reason in ("closed", "superseded", "expired", "insufficient_time"):
            with self.subTest(reason=reason):
                self.common = ["--task-id", reason, "--controller-id", "lead"]
                if managed:
                    proposal = self.call("prepare", "--repo", self.repo, "--task-file", self.task,
                                         "--controller-file", "api.txt", "--workers-file", self.json_file(self.workers),
                                         "--plan-file", self.json_file(joint.plan))
                    self.ledger, self.manager = joint.ledger, joint.manager
                    joint.approve(proposal)
                else:
                    self.start()
                current = self.call("status")
                grant = current["grant_id"]
                expiry = datetime.fromisoformat(current["grant_expires_at"])
                if reason == "closed":
                    sent = self.call("handoff", "--to", "second", "--operation-id", "move")
                    self.common = ["--task-id", reason, "--controller-id", "second", "--lease", sent["lease"]]
                if reason == "superseded":
                    replacement = self.cli("team", "prepare", "--task-id", "replacement", "--controller-id", "lead",
                                           "--repo", self.repo, "--task-file", self.task, "--controller-file",
                                           "api.txt" if managed else "main.txt", "--workers-file", self.json_file(self.workers),
                                           "--plan-file", self.json_file([dict(test_id="read", argv=["python", "-V"])]))

                def stop(manager, rid, owner):
                    if reason == "closed":
                        manager.ledger.close(grant)
                    elif reason == "superseded":
                        manager.ledger.approve(replacement["card_id"], replacement["card_sha256"], via="codex_prompt")
                    else:
                        delta = timedelta(seconds=0 if reason == "expired" else 1)
                        manager.ledger.clock = lambda: expiry - delta
                    return release(manager, rid, owner)

                cleanup = collaboration.contained_runner._stop

                def guarded(*args):
                    with self.assertRaisesRegex(LedgerError, "busy"), joint_handoff._writer(self.manager, reason):
                        self.fail("task unlocked before cleanup")
                    cleanup(*args)

                with (patch.object(RunManager, "mark_write_releasing", stop),
                      patch.object(collaboration.contained_runner, "_stop", guarded)):
                    result = self.call("dispatch", "--worker", "worker-1", "--round", 1, *options, code=12)
                self.assertTrue(result["error"])
                with patch("mah.cleanup.utc_now", return_value=expiry - timedelta(seconds=1)
                           if reason == "insufficient_time" else self.ledger.clock()):
                    state = self.call("status")
                if reason == "insufficient_time":
                    self.assertEqual(state["workers"]["worker-1"]["reason"], reason)
                else:
                    self.assertEqual(state["stop_reason"], reason)
                self.assertEqual(state["failed_runs"], [])
                self.assertEqual(state["workers"]["worker-1"]["used"], 0)
                rid = state["runs"][0]["run_id"]
                self.refused(self.manager, rid)
                workspace = Path(self.ledger.get_run(rid)["workspace_path"])
                self.assertEqual((workspace / filename).read_bytes(), original)
                self.assertEqual((self.repo / filename).read_bytes(), original)

    def test_offline_release_refusals(self):
        self.refusals(False)

    def test_managed_release_refusals(self):
        self.refusals(True)

    def test_close_after_release_keeps_debit(self):
        self.start()
        grant = self.call("status")["grant_id"]
        release = RunManager.mark_write_releasing

        def close(manager, rid, owner):
            release(manager, rid, owner)
            manager.ledger.close(grant)

        with patch.object(RunManager, "mark_write_releasing", close):
            result = self.dispatch(1, "worker-1", {"one.txt": "ran"})
        run = self.ledger.get_run(result["run_id"])
        self.assertEqual((run["state"], run["dispatch_consumed"]), ("DELIVERED", 1))
        self.assertEqual((Path(run["workspace_path"]) / "one.txt").read_bytes(), b"ran")
        self.assertEqual(result["stop_reason"], "closed")

    def test_handoff_reserved_round_and_integration_need_full_time(self):
        self.start()
        (self.controller / "main.txt").write_bytes(b"updated")
        sent = self.call("handoff", "--to", "second", "--operation-id", "move")
        self.common = ["--task-id", "sample", "--controller-id", "second", "--lease", sent["lease"]]
        expiry = datetime.fromisoformat(self.call("status")["grant_expires_at"])
        prepare = RunManager.prepare

        def interrupt(*args):
            prepare(*args)
            raise LedgerError(20, "pause before launch")

        def short(action, stage):
            before = self.manager.database.read_bytes()
            instant = expiry - timedelta(seconds=60) + timedelta(microseconds=1)
            with (patch("mah.cleanup.utc_now", return_value=instant),
                  patch.object(self.ledger, "clock", return_value=instant),
                  patch("mah.cli.GrantLedger", return_value=self.ledger),
                  patch.object(team_service, "_preflight", side_effect=AssertionError("unexpected preflight")),
                  patch.object(RunManager, "claim_launch", side_effect=AssertionError("unexpected launch"))):
                status = self.call("status")
                reason = (status["workers"]["worker-1"]["reason"] if stage == "round"
                          else status["integration_reason"])
                self.assertEqual(reason, "insufficient_time")
                self.assertIn(reason, status["message"])
                self.assertEqual(self.manager.database.read_bytes(), before)
                self.assertIn(reason, action(12)["error"])

        def dispatch(code):
            return self.dispatch(1, "worker-1", {"one.txt": "first"}, code=code)

        with patch.object(RunManager, "prepare", interrupt):
            self.assertIn("pause before launch", dispatch(20)["error"])
        short(dispatch, "round")
        self.round(1, "worker-1", {"one.txt": "first"})
        self.round(1, "worker-2", {"two.txt": "second"})
        review = self.call("status").get("controller_review_sha256")
        flags = ["--confirm-controller-sha256", review] if review else []

        def integrate(code):
            return self.call("integrate", *flags, code=code)

        short(integrate, "integration")
        with patch.object(RunManager, "prepare", interrupt):
            self.assertIn("pause before launch", integrate(20)["error"])
        short(integrate, "integration")
        with (patch("mah.cli.GrantLedger", return_value=self.ledger),
              patch.object(self.ledger, "clock", return_value=expiry - timedelta(seconds=60))):
            self.assertEqual(integrate(0)["gate"], "ready")

    def test_replacement_team_status_then_dispatch_without_scan(self):
        self.start()
        reserve = GrantLedger.check_and_reserve

        def interrupt(*args, **kwargs):
            reserve(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(GrantLedger, "check_and_reserve", interrupt), self.assertRaises(KeyboardInterrupt):
            self.dispatch(1, "worker-1", {"one.txt": "old"})
        rid = self.call("status")["runs"][0]["run_id"]
        self.common[1] = "replacement"
        proposal = self.prepare()
        self.ledger.approve(proposal["card_id"], proposal["card_sha256"], via="codex_prompt")
        self.assertEqual(self.ledger.get_run(rid)["state"], "CANCELLED")
        before = self.manager.database.read_bytes()
        status = self.call("status")
        self.assertTrue(status["workers"]["worker-1"]["can_dispatch"])
        self.assertIn("mah team dispatch", status["next_step"])
        self.assertEqual(before, self.manager.database.read_bytes())
        with patch.object(RunManager, "scan", side_effect=AssertionError("unexpected scan")):
            self.assertEqual(self.dispatch(1, "worker-1", {"one.txt": "new"})["gate"], "ready")

    def test_execution_budget_ends_at_earlier_deadline(self):
        self.start()
        expiry = datetime.fromisoformat(self.call("status")["grant_expires_at"])
        with patch.object(self.ledger, "clock", return_value=expiry - timedelta(microseconds=1)):
            self.assertEqual(self.manager.write_remaining(100, lambda: 90, expiry), 0.000001)
            self.assertEqual(self.manager.write_remaining(100, lambda: 100, expiry), 0)
        release = RunManager.mark_write_releasing

        def cross(manager, rid, owner):
            release(manager, rid, owner)
            manager.ledger.clock = lambda: expiry

        with patch.object(RunManager, "mark_write_releasing", cross):
            self.dispatch(1, "worker-1", {"one.txt": "ran"}, code=30)
        run = self.call("status")["runs"][0]
        self.assertEqual(run["state"], "TIMED_OUT")
        self.assertEqual(self.ledger.get_run(run["run_id"])["dispatch_consumed"], 1)

    def test_joint_and_delegate_close_before_release(self):
        release = RunManager.mark_write_releasing
        for cls in (test_joint_review.JointReviewTests, test_joint_claude.JointClaudeTests,
                    test_claude_write.ClaudeWriteTests, test_delivery_service.DeliveryServiceTests):
            with self.subTest(case=cls.__name__):
                fixture = cls()
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                if cls is test_joint_review.JointReviewTests:
                    grant = fixture.approve(fixture.prepare())
                    dispatch = lambda: joint_service.dispatch_worker(*fixture.args, task=fixture.f.task,
                                                                    edits={"ui.py": "ran"})
                    manager = fixture.f.manager
                elif cls is test_joint_claude.JointClaudeTests:
                    card = fixture.prepare()
                    fixture.configure_worker(card)
                    grant = fixture.approve(card)
                    dispatch, manager = fixture.dispatch, fixture.manager
                else:
                    fixture.prepare()
                    grant, manager = fixture.grant, fixture.manager
                    dispatch = fixture.dispatch if cls is test_claude_write.ClaudeWriteTests else (
                        lambda: FakeAdapter(payload={}).dispatch_delivery(manager, grant, fixture.run_id))
                seen = []

                def close(current, rid, owner):
                    seen.append(rid)
                    current.ledger.close(grant)
                    return release(current, rid, owner)

                with patch.object(RunManager, "mark_write_releasing", close), self.assertRaises(LedgerError) as error:
                    dispatch()
                self.assertEqual(error.exception.code, 12)
                self.refused(manager, seen[0])
                fixture.doCleanups()
