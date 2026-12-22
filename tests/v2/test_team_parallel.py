"""Independent dispatch commands against a shared synthetic team and real local journal."""
from datetime import datetime
import json
import os
import subprocess
import sys
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

import test_joint_service

from mah import cleanup, collaboration, joint_handoff, joint_service, team_handoff, team_plan
from mah.config import load_config
from mah.ledger import LedgerError, digest
from mah.run_manager import RunManager
from test_team_messages import MESSAGE, ONE, POSITION, REQUIREMENT, RULING, TECHNICAL, TWO
from test_team_service import TeamCase


# Only the offline writer is delayed. The CLI, locks, launcher and ledger run in separate processes.
COMMAND = """
import os, sys
from mah import cli, collaboration
from mah.run_manager import RunManager
collaboration._OFFLINE_JOINT_WORKER = sys.argv[1] + collaboration._OFFLINE_JOINT_WORKER
if sys.argv[2] == 'interrupt':
    RunManager.record_exit = lambda *args, **kwargs: os._exit(77)
sys.exit(cli.main(sys.argv[3:]))
"""


class ParallelTests(TeamCase):
    def background(self, role, *, number=1, posts=None, mode="success"):
        gate = self.root / f"{role}-{number}"
        code = (f"import pathlib, time\np = pathlib.Path({str(gate)!r})\n"
                "p.with_suffix('.started').touch(exist_ok=False)\n"
                "while not p.exists(): time.sleep(0.02)\n")
        if mode == "fail":
            code += "raise SystemExit(7)\n"
        filename = "one.txt" if role == ONE else "two.txt"
        args = [sys.executable, "-B", "-c", COMMAND, code, mode, "--config", self.config,
                "team", "dispatch", *self.common, "--worker", role, "--round", str(number),
                "--edits-file", self.json_file({filename: role + "\n"})]
        if posts:
            args += ["--posts-file", self.json_file(posts)]
        process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   env=os.environ | {"PYTHONIOENCODING": "utf-8"})

        def finish():
            gate.touch()
            if process.poll() is None:
                process.communicate(timeout=90)

        self.addCleanup(finish)
        return process, gate

    def wait_for(self, condition, process):
        deadline = monotonic() + 45
        while not condition():
            if process.poll() is not None:
                self.fail(process.communicate())
            self.assertLess(monotonic(), deadline)
            sleep(0.02)

    def started(self, *jobs):
        for process, gate in jobs:
            self.wait_for(gate.with_suffix(".started").exists, process)

    def finish(self, job, code=0):
        process, gate = job
        gate.touch()
        out, err = process.communicate(timeout=90)
        self.assertEqual(process.returncode, code, (out, err))
        return json.loads(out) if out else None

    def test_concurrent_commands_scan_cleanup_and_apply(self):
        self.start()
        self.assertIn("可以同時執行", self.prepared["card_text"])
        self.assertIn("含本機整合最長 180 秒", self.prepared["card_text"])
        self.assertIn("額度可能共用", self.prepared["card_text"])
        self.assertIn("同一帳號", self.prepared["card_text"])
        a, b = self.background(ONE), self.background(TWO)
        self.started(a, b)
        status = self.call("status")
        ids = {r["run_id"] for r in status["runs"]}
        self.assertEqual(len(ids), 2)
        self.assertIn("等待", status["next_step"])
        self.assertEqual({r["run_id"] for r in json.loads(self.cli("status", "--active"))}, ids)
        self.assertEqual({r["run_id"] for r in self.manager.scan() if r["state"] == "RUNNING"}, ids)
        kept = cleanup.cleanup(self.manager, load_config(self.config), older_than_days=1, apply=True)
        self.assertEqual({r["run_id"] for r in kept["runs"] if r["reason"] == "run_not_finished"}, ids)
        self.dispatch(2, ONE, {}, code=10)
        self.call("integrate", code=10)
        for _, gate in (a, b):
            gate.touch()
        results = [self.finish(job) for job in (a, b)]
        self.assertEqual({r["run_id"] for r in results if r["gate"] == "ready"}, ids)
        for rid in ids:
            self.call("accept-worker", "--run-id", rid)
        self.assertEqual([s["used"] for s in self.call("status")["workers"].values()], [1, 1])
        (self.controller / "main.txt").write_bytes(b"both\n")
        self.assertEqual(self.call("integrate")["gate"], "ready")
        self.call("accept")
        report = self.call("report")
        self.assertFalse(report["blockers"])
        result = self.call("apply", "--report-sha256", report["report_sha256"],
                           "--decision-ref", "final:both", "--reason", "verified")
        self.assertEqual(result["stage"], "completed")
        for name, text in (("main", "both"), ("one", ONE), ("two", TWO)):
            self.assertEqual((self.repo / (name + ".txt")).read_bytes(), (text + "\n").encode())

    def test_peer_posts_late_position_and_next_round(self):
        self.start()
        self.publish(REQUIREMENT, "brief")
        self.round(1, ONE, {"one.txt": "draft"}, posts=[TECHNICAL])
        b = self.background(TWO, posts=[POSITION, MESSAGE])
        self.started(b)
        self.assertIn("--worker worker-1 --round 2", self.call("status")["next_step"])
        ambiguity = dict(kind="ambiguity", parent="sample:2", summary="Which column?")
        result = self.dispatch(2, ONE, {"one.txt": "updated"}, posts=[POSITION, ambiguity])
        self.assertIn("accept-worker", self.call("status")["next_step"])
        first = self.call("accept-worker", "--run-id", result["run_id"])
        self.assertEqual(first["posts"]["refs"], ["sample:4", "sample:5"])
        self.publish(RULING, "order")
        decision = dict(kind="user_decision", parent="sample:5", summary="First")
        self.call("decide", "--decision-ref", "column", "--body-file", self.json_file(decision))
        self.call("integrate", code=10)
        rid = self.finish(b)["run_id"]
        self.assertNotIn(RULING["summary"], (self.manager.root / rid / "task.md").read_text("utf8"))
        second = self.call("accept-worker", "--run-id", rid)
        self.assertEqual(second["posts"]["late"], [dict(index=1, code="late_position")])
        self.assertEqual(second["posts"]["refs"], ["sample:8"])
        board = self.call("status")["discussion"]
        self.assertEqual(board["processed"][result["run_id"]], first["posts"])
        self.assertEqual(board["messages"][-1]["summary"], MESSAGE["summary"])

    def test_handoff_observes_both_then_receives_each_once(self):
        self.start()
        a, b = self.background(ONE), self.background(TWO)
        self.started(a, b)
        sent = self.call("handoff", "--to", "next", "--operation-id", "transfer")
        self.dispatch(1, ONE, {}, code=10)
        self.common = ["--task-id", "sample", "--controller-id", "next", "--lease", sent["lease"]]
        view = self.call("takeover")
        self.assertEqual(view["next"], "observe")
        self.assertEqual([r["state"] for r in view["packet"]["runs"]], ["RUNNING", "RUNNING"])
        for role in (ONE, TWO):
            self.dispatch(1, role, {}, code=10)
        for role, job in ((ONE, a), (TWO, b)):
            self.finish(job, 10)
            view = self.call("takeover")
            self.assertEqual(view["next"], "accept_worker")
            rid = view["workers"][role]["latest_run"]["run_id"]
            self.assertTrue(self.call("accept-worker", "--run-id", rid)["received"])
        self.assertEqual([r["state"] for r in self.call("status")["runs"]], ["SUCCEEDED"] * 2)

    def test_leased_controller_can_send_next_round_while_peer_runs(self):
        self.start()
        sent = self.call("handoff", "--to", "next", "--operation-id", "transfer")
        self.common = ["--task-id", "sample", "--controller-id", "next", "--lease", sent["lease"]]
        b = self.background(TWO)
        self.started(b)
        self.round(1, ONE, {"one.txt": "draft"})
        self.publish(REQUIREMENT, "brief")
        self.assertIn("--worker worker-1 --round 2", self.call("takeover")["next_step"])
        self.round(2, ONE, {"one.txt": "ready"})
        self.call("integrate", code=10)
        self.assertEqual(self.finish(b)["gate"], "ready")
        self.assertEqual([s["used"] for s in self.call("status")["workers"].values()], [2, 1])

    def test_interrupted_owner_resumes_without_duplicate(self):
        self.start()
        a, b = self.background(ONE, mode="interrupt"), self.background(TWO)
        self.started(a, b)
        self.finish(a, 77)
        with patch.object(collaboration, "_spawn_offline_writer", side_effect=AssertionError("duplicate")):
            rid = self.dispatch(1, ONE, {"one.txt": "different"})["run_id"]
            self.call("accept-worker", "--run-id", rid)
        self.assertEqual(len(self.manager.status()), 1)
        self.assertEqual(self.finish(b)["gate"], "ready")
        self.assertEqual(len(self.call("status")["runs"]), 2)

    def test_failure_after_both_released_preserves_peer(self):
        self.start()
        a, b = self.background(ONE, mode="fail"), self.background(TWO)
        self.started(a, b)
        self.finish(a, 30)
        self.assertEqual(self.call("status")["stop_reason"], "failed")
        self.assertIsNone(b[0].poll())
        result = self.finish(b)
        self.assertEqual((result["state"], result["gate"], result["stop_reason"]), ("DELIVERED", "ready", "failed"))
        self.dispatch(2, TWO, {}, code=10)
        self.call("integrate", code=10)
        self.assertEqual([w["used"] for w in self.call("status")["workers"].values()], [1, 1])

    def deny_release(self, reason):
        self.start()
        a = self.background(ONE, mode="fail" if reason == "failed" else "success")
        self.started(a)
        current = self.call("status")
        first = current["runs"][0]["run_id"]
        release = RunManager.mark_write_releasing

        def stop(manager, rid, owner):
            if reason == "failed":
                a[1].touch()
                self.wait_for(lambda: self.ledger.get_run(first)["state"] == "FAILED", a[0])
            elif reason == "closed":
                self.ledger.close(current["grant_id"])
            else:
                manager.ledger.clock = lambda: datetime.fromisoformat(current["grant_expires_at"])
            return release(manager, rid, owner)

        with patch.object(RunManager, "mark_write_releasing", stop):
            self.dispatch(1, TWO, {"two.txt": "never"}, code=10 if reason == "failed" else 12)
        self.finish(a, 30 if reason == "failed" else 0)
        status = self.call("status")
        self.assertEqual(status["stop_reason"], reason)
        one, two = [self.ledger.get_run(r["run_id"]) for r in status["runs"]]
        self.assertEqual((one["dispatch_consumed"], two["dispatch_consumed"]), (1, 0))
        self.assertEqual(two["state"], "CANCELLED")
        self.assertFalse((self.manager.root / two["run_id"] / "DONE").exists())
        self.assertEqual(self.ledger.get_grant(two["grant_id"])["used_dispatches"], 0)

    def test_peer_failure_before_release(self):
        self.deny_release("failed")

    def test_close_before_release(self):
        self.deny_release("closed")

    def test_expiry_before_release(self):
        self.deny_release("expired")

    def test_joint_and_read_only_stay_exclusive(self):
        self.start()
        pair = test_joint_service.JointServiceTests()
        self.addCleanup(pair.doCleanups)
        pair.setUp()
        pair.manager, pair.ledger = self.manager, self.ledger
        proposal = pair.prepare()
        joint = self.ledger.approve(proposal["card_id"], proposal["card_sha256"], via="codex_prompt")
        sha = self.ledger.create_card("review", repo_root=self.root, task_key="review", trigger_ids=["T2"],
                                     prepare_mode="card", allowed_templates=["review"], max_dispatches=1,
                                     allowed_targets=[dict(adapter="fake", model="fake", effort_max="low")],
                                     ttl_minutes=10)
        review = self.ledger.approve("review", sha, via="manual_cli")
        a = self.background(ONE)
        self.started(a)
        with self.assertRaises(LedgerError) as exc:
            joint_service.dispatch_worker(self.manager, pair.storage, proposal["task_id"], task=pair.task, edits={})
        self.assertEqual(exc.exception.code, 13)
        with self.assertRaises(LedgerError) as exc:
            self.ledger.check_and_reserve(review, "read-" + uuid4().hex, repo_root=self.root, template="review",
                                          adapter="fake", model="fake", effort="low", workspace_kind="read_only",
                                          workspace_path=self.root, task_sha256=digest("review"))
        self.assertEqual(exc.exception.code, 13)
        for grant in (joint, review):
            self.assertEqual(self.ledger.get_grant(grant)["used_dispatches"], 0)
        self.assertEqual(self.finish(a)["gate"], "ready")

    def test_lock_timeout_costs_nothing(self):
        self.start()
        with (joint_handoff._writer(self.manager, "sample"), patch.object(team_handoff, "DISPATCH_WAIT_SECONDS", 0.1)):
            result = self.dispatch(1, ONE, {}, code=30)
        self.assertIn("任務鎖", result["error"])
        self.assertEqual(self.call("status")["runs"], [])

    def test_unused_peer_card_and_frozen_discussion(self):
        self.start()
        derive = team_plan.derive_round

        def interrupt(*args, **kwargs):
            derive(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(team_plan, "derive_round", interrupt), self.assertRaises(KeyboardInterrupt):
            self.dispatch(1, ONE, {})
        self.round(1, TWO, {"two.txt": "second"})
        self.publish(REQUIREMENT, "brief")
        first = self.dispatch(1, ONE, {"one.txt": "first"})
        self.assertNotIn(REQUIREMENT["detail"], (self.manager.root / first["run_id"] / "task.md").read_text("utf8"))
        self.assertEqual(len(self.call("status")["runs"]), 2)

    def test_legacy_approval_keeps_digest_and_serial_execution(self):
        original = team_plan._team_card
        with patch.object(team_plan, "_team_card", lambda *a, **kw: original(*a, legacy=True)):
            self.start()
        self.assertIn("依序派工", self.prepared["card_text"])
        self.assertNotIn("可以同時執行", self.prepared["card_text"])
        self.assertEqual(self.prepare()["card_sha256"], self.prepared["card_sha256"])
        a = self.background(ONE)
        self.started(a)
        self.dispatch(1, TWO, {}, code=10)
        self.assertEqual(self.call("status")["workers"][TWO]["used"], 0)
        self.call("accept-worker", "--run-id", self.finish(a)["run_id"])
        self.round(1, TWO, {"two.txt": "second"})
        (self.controller / "main.txt").write_bytes(b"both\n")
        self.assertEqual(self.call("integrate")["gate"], "ready")
        self.call("accept")
        self.assertFalse(self.call("report")["blockers"])
