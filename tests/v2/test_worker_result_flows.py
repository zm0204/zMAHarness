"""Non-completed Workers and stopped teams through the public commands, with Python-only stand-ins."""
from datetime import timedelta
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_claude_write
import test_joint_claude
import test_team_parallel
from mah import joint_service as joint, worker_result
from mah.catalog import CatalogError
from mah.cleanup import cleanup
from mah.ledger import LedgerError, dump
from test_worker_result import BILLING, SCRIPT

DECISION = ("--decision-ref", "final:reviewed", "--reason", "作者確認")
PATHS = {"worker-1": "answer.txt", "worker-2": "local.txt"}


class ManagedTeam(unittest.TestCase):
    """Two claude-print Workers. Each entry of self.replies answers one launch."""

    def setUp(self):
        j = self.joint = test_joint_claude.JointClaudeTests()
        self.addCleanup(j.doCleanups)
        j.setUp()
        self.f = j.fixture
        script = SCRIPT.replace('"answer.txt"', 'config["path"]')
        script = script.replace('"unused/../answer.txt"', '"unused/../" + config["path"]')
        self.f.script.write_text(script, encoding="utf-8")
        self.replies, self.launched = [], []
        j.spawn.side_effect = self.spawn

    def spawn(self, argv, **options):
        f = self.f
        if argv[0] == str(f.exe):
            return f.spawn(argv, **options)
        args = list(argv)
        index = args.index(str(f.exe))
        self.assertEqual(tuple(args[index + 1:-1]), test_claude_write.WRITE_FLAGS)
        run = json.loads(args[-1])["properties"]["run_id"]["const"]
        role, reply = self.replies[len(self.launched)]
        self.launched.append(run)
        changes = dict(reply.get("changes", {}))
        result = dict(schema_version="2.0", run_id=run, template="delegate-implement", status=reply.get("status", "completed"),
                      summary=f"{role} result", blocked_reason=None, open_questions=[],
                      template_payload=dict(changed_files=[PATHS[role]], commands_run=[], notes="")) | changes
        self.joint.settings.write_text(dump(dict(
            scenario="success", init={}, attempts=[], result=result, workspace=str(options["cwd"]), create=False,
            version=self.joint.version, path=PATHS[role], edit=reply.get("edit", True), final=BILLING | reply.get("metadata", {}),
            exit=reply.get("exit", 0))), encoding="utf-8")
        args[index:index + 1] = [sys.executable, "-I", "-B", str(f.script)]
        return subprocess.Popen(args, **options)

    def command(self, action, *args, code=0):
        actual, out, err = self.f.cli("team", action, "--task-id", "managed", "--controller-id", "lead", *args)
        self.assertEqual(actual, code, (action, out, err))
        return json.loads(out)

    def start(self, *, check="b'42\\n'", rounds=2):
        f, j = self.f, self.joint
        task, plan, workers = (f.root / name for name in ("task.md", "plan.json", "workers.json"))
        task.write_bytes(j.task)
        plan.write_text(dump([dict(test_id="both", argv=[sys.executable, "-I", "-B", "-c",
            f"from pathlib import Path; assert Path('answer.txt').read_bytes() == {check}"])]), encoding="utf-8")
        workers.write_text(dump([dict(participant=role, write_scope=[path], adapter="claude-print", model="sonnet",
                                      effort="low", max_rounds=rounds) for role, path in PATHS.items()]), encoding="utf-8")
        card = self.command("prepare", "--repo", f.repo, "--task-file", task, "--plan-file", plan,
                            "--workers-file", workers, "--controller-file", "api.txt")
        self.grant = j.cli("grant", "approve", card["card_id"], "--sha", card["card_sha256"], "--via", "codex_prompt")
        self.controller = Path(card["controller_workspace"])

    def dispatch(self, role, number, *, code=0, **reply):
        self.replies.append((role, reply))
        return self.command("dispatch", "--worker", role, "--round", number, code=code)

    def round(self, role, number, **reply):
        run = self.dispatch(role, number, **reply)["run_id"]
        return run, self.command("accept-worker", "--run-id", run)


class PartialTeamTests(ManagedTeam):
    def test_model_usage_through_receipt_audit_and_report(self):
        self.start()
        messages = []
        for role, number, models, mismatch in (
            ("worker-1", 1, ["sonnet"], False), ("worker-1", 2, ["different"], True),
            ("worker-2", 1, [], False), ("worker-2", 2, ["alpha", "sonnet"], True),
        ):
            metadata = dict(modelUsage={key: {} for key in models}) if models else {}
            sent = self.dispatch(role, number, metadata=metadata, edit=number == 1)
            run = sent["run_id"]
            received = self.command("accept-worker", "--run-id", run)
            state = next(r for r in self.command("status")["runs"] if r["run_id"] == run)
            audit = self.joint.cli("audit", run, "--json")
            for view in (sent, received, state, audit):
                info = view["model_info"]
                self.assertEqual((info["requested"], info["observed"], info["mismatch"]), ("sonnet", models, mismatch))
                self.assertEqual(info, sent["model_info"])
            messages.append(info["message"])
        self.assertIn("未回報", messages[2])
        self.assertIn("多個", messages[3])
        (self.controller / "api.txt").write_bytes(b"new\n")
        self.command("integrate")
        self.command("accept")
        report = self.command("report")
        for message in messages:
            self.assertIn(message, report["text"])
        self.assertEqual(report["blockers"], [])
        self.assertEqual(report["report_sha256"], self.command("report")["report_sha256"])

    def finished_with(self, *models):
        self.start()
        for role, model in zip(PATHS, models):
            self.round(role, 1, metadata=dict(modelUsage={model: {}}))
        (self.controller / "api.txt").write_bytes(b"new\n")
        self.command("integrate")
        self.command("accept")

    def test_report_lists_both_names_and_only_reminds_about_another_series(self):
        self.finished_with("claude-sonnet-5-6", "claude-haiku-5-5")
        report = self.command("report")
        first, second = report["text"].split("【worker-1")[1].split("【worker-2")
        self.assertIn("要求模型 sonnet，Claude CLI 回報模型 claude-sonnet-5-6\n", first)
        self.assertNotIn("提醒主控與作者", first)
        self.assertIn("回報模型 claude-haiku-5-5。提醒主控與作者", second)
        # A later catalog may no longer know the alias. The published report must not change with it.
        with patch("mah.catalog.load_repo_catalog", side_effect=CatalogError("changed")):
            self.assertEqual(report, self.command("report"))
            self.command("apply", "--report-sha256", report["report_sha256"], *DECISION)

    def test_earlier_report_with_the_reminder_is_returned_unchanged(self):
        self.finished_with("claude-sonnet-5-6", "claude-sonnet-5-6")
        with patch.object(worker_result, "_series", return_value=None):
            old = self.command("report")
        self.assertEqual(old["text"].count("提醒主控與作者"), 2)
        self.assertEqual(old, self.command("report"))
        self.command("apply", "--report-sha256", old["report_sha256"], *DECISION)

    def test_partial_and_blocked_rounds_continue_to_an_adopted_report(self):
        self.start()
        first = self.dispatch("worker-1", 1, status="partial", changes=dict(blocked_reason="還缺 parse_events"))
        expected = dict(status="partial", label="Worker 回報只完成一部分", reason="還缺 parse_events")
        self.assertEqual((first["state"], first["worker_report"]), ("DELIVERED", expected))
        received = self.command("accept-worker", "--run-id", first["run_id"])
        self.assertEqual((received["worker_report"], received["worker_statement"]["status"]), (expected, "partial"))
        state = self.command("status")
        self.assertFalse(state["stopped"])
        self.assertEqual(state["runs"][0]["worker_report"], expected)
        self.assertIn("worker-1 第 1 輪，Worker 回報只完成一部分", state["review_reminder"])
        self.assertTrue(state["workers"]["worker-1"]["can_dispatch"])
        # An unchanged confirmation keeps its usual meaning, whatever its status.
        _, unchanged = self.round("worker-1", 2, status="blocked", edit=False)
        self.assertTrue(unchanged["no_change"])
        self.assertEqual(unchanged["worker_report"]["status"], "blocked")
        self.round("worker-2", 1, status="blocked", changes=dict(template_payload=dict(
            changed_files=[], commands_run=[], notes="無法確認格式")))
        (self.controller / "api.txt").write_bytes(b"new\n")
        self.assertEqual(self.command("integrate")["gate"], "ready")
        self.assertEqual(self.command("accept")["stage"], "pending_report")
        report = self.command("report")
        self.assertEqual(report["blockers"], [])
        for text in ("Worker 回報只完成一部分", "還缺 parse_events", "Worker 回報無法進行", "無法確認格式"):
            self.assertIn(text, report["text"])
        self.assertEqual(self.command("report")["report_sha256"], report["report_sha256"])
        self.joint.assert_source()
        self.command("apply", "--report-sha256", report["report_sha256"], *DECISION)
        self.assertEqual((self.f.repo / "answer.txt").read_bytes(), b"42\n")

    def test_partial_result_that_fails_acceptance_cannot_be_adopted(self):
        # The sealed candidate preflight and independent acceptance use the same frozen plan.
        self.start(check="b'complete\\n'", rounds=1)
        for role in PATHS:
            self.round(role, 1, status="partial")
        (self.controller / "api.txt").write_bytes(b"new\n")
        self.assertIn("未通過", self.command("integrate", code=30)["error"])
        self.command("accept", code=10)
        self.command("report", code=10)
        self.command("apply", "--report-sha256", "0" * 64, *DECISION, code=10)
        self.joint.assert_source()

    def test_completed_rounds_keep_the_earlier_report_shape(self):
        self.start(rounds=1)
        for role in PATHS:
            self.round(role, 1)
        (self.controller / "api.txt").write_bytes(b"new\n")
        self.command("integrate")
        self.command("accept")
        text = self.command("report")["text"]
        self.assertNotIn("Worker 回報", text)
        self.assertNotIn("worker_report", json.dumps(self.command("status")))


class StoppedTeamTests(ManagedTeam):
    def test_status_names_the_worker_cause_place_cost_and_grant(self):
        self.start()
        self.round("worker-2", 1)
        post = dict(kind="message", parent="managed:1", summary="未發布的留言")
        failed = self.dispatch("worker-1", 1, code=30, status="failed",
                               changes=dict(blocked_reason="規格互相矛盾", posts=[post]))
        run = self.launched[-1]
        self.assertIn(worker_result.REASONS["worker_failed"], failed["error"])
        state = self.command("status")
        self.assertEqual((state["stopped"], state["stage"]), (True, "stopped"))
        item, = state["failures"]
        self.assertEqual((item["participant"], item["round"], item["reason"], item["run_id"]),
                         ("worker-1", 1, "worker_failed", run))
        for phrase in ("worker-1 第 1 輪", worker_result.REASONS["worker_failed"], f"audit {run}",
                       f"grant close {self.grant['grant_id']}"):
            self.assertIn(phrase, state["next_step"])
        self.assertEqual((state["usage"]["total_tokens"], state["usage"]["cost_usd"], state["usage"]["runs"]),
                         (642, 0.1, 2))
        # Nothing from the failed round reaches the discussion, another round or an integration.
        self.assertNotIn("未發布的留言", json.dumps(state, ensure_ascii=False))
        self.assertFalse((self.f.manager.root / run / "posts.json").exists())
        kept = json.loads((self.f.manager.root / run / worker_result.OUTPUT_FILE).read_bytes())
        self.assertEqual(kept["unpublished_posts"][0]["summary"], "未發布的留言")
        self.command("integrate", code=10)
        self.command("accept-worker", "--run-id", run, code=10)
        self.command("dispatch", "--worker", "worker-2", "--round", 2, code=10)
        self.assertEqual(len(self.launched), 2)
        # The explanation outlives closing the grant.
        self.joint.cli("grant", "close", self.grant["grant_id"])
        closed = self.command("status")
        self.assertEqual(closed["stop_reason"], "closed")
        self.assertIn(worker_result.REASONS["worker_failed"], closed["next_step"])
        self.assertNotIn("grant close", closed["next_step"])

    def test_retained_output_is_removed_with_the_finished_task(self):
        self.start()
        self.dispatch("worker-1", 1, code=30, status="failed", changes=dict(blocked_reason="規格互相矛盾"))
        manager, run = self.f.manager, self.launched[-1]
        kept = manager.root / run / worker_result.OUTPUT_FILE
        self.assertTrue(kept.exists())
        with patch.object(manager.ledger, "clock", return_value=manager.ledger.clock() + timedelta(days=60)):
            entry, = cleanup(manager, self.joint.config, apply=True)["tasks"]
        self.assertEqual((entry["action"], entry["stage"]), ("deleted", "round_failed"), entry)
        self.assertFalse(kept.exists())
        self.assertIn("cleanup", self.command("status"))

    def test_team_grant_explains_where_dispatches_are_counted(self):
        self.start()
        self.dispatch("worker-1", 1)
        shown = self.joint.cli("grant", "show", self.grant["grant_id"])
        self.assertEqual(shown["used_dispatches"], 0)
        self.assertIn("每一輪", shown["dispatch_note"])
        self.assertIn("team status --task-id managed", shown["dispatch_note"])
        derived = [g for g in self.joint.cli("grant", "list") if g["grant_id"] != self.grant["grant_id"]]
        self.assertEqual([("dispatch_note" in g, g["used_dispatches"]) for g in derived], [(False, 1)])


class RunningTeamTests(test_team_parallel.TeamCase):
    # Borrow the gated offline Worker without collecting its test cases again.
    background = test_team_parallel.ParallelTests.background
    wait_for = test_team_parallel.ParallelTests.wait_for
    started = test_team_parallel.ParallelTests.started
    finish = test_team_parallel.ParallelTests.finish

    def test_running_round_shows_elapsed_and_maximum(self):
        self.start()
        job = self.background("worker-1")
        self.started(job)
        row, = self.call("status")["runs"]
        self.assertEqual((row["state"], row["progress"]["timeout_seconds"]), ("RUNNING", 60))
        self.assertGreaterEqual(row["progress"]["elapsed_seconds"], 0)
        self.assertRegex(row["progress"]["message"], r"已跑 \d+ 秒，最長 60 秒")
        self.finish(job)
        row, = self.call("status")["runs"]
        self.assertNotIn("progress", row)


class PartialJointTests(unittest.TestCase):
    def setUp(self):
        j = self.joint = test_joint_claude.JointClaudeTests()
        self.addCleanup(j.doCleanups)
        j.setUp()
        j.fixture.script.write_text(SCRIPT, encoding="utf-8")

    def ready(self, status):
        j = self.joint
        prepared = j.prepare()
        j.configure_worker(prepared, status=status)
        j.approve(prepared)
        result = j.dispatch()
        (Path(prepared["controller_workspace"]) / "api.txt").write_bytes(b"new\n")
        return result

    def test_partial_worker_is_labelled_through_the_adopted_report(self):
        j = self.joint
        result = self.ready("partial")
        self.assertEqual((result["worker_state"], result["worker_run"]["worker_report"]["status"]), ("ready", "partial"))
        state = joint.status(*j.args)
        self.assertEqual(state["next"], "accept_worker")
        self.assertIn("只完成一部分", state["review_reminder"])
        accepted = joint.accept_worker(*j.args)
        self.assertEqual(accepted["worker_report"]["status"], "partial")
        joint.integrate(*j.args)
        joint.accept(*j.args)
        report = joint.report(*j.args)
        self.assertIn("Worker 回報只完成一部分", report["text"])
        # The summary author can neither drop nor invent the label, and reopening is stable.
        summary = json.loads(json.dumps(report["receipt"]["summary"]))
        self.assertIn("Claude CLI 回報模型 未回報", report["text"])
        summary["worker"]["model_info"] = worker_result.model_info("sonnet", ["invented"])
        del summary["worker"]["worker_report"]
        self.assertEqual(joint.report(*j.args, summary=summary)["report_sha256"], report["report_sha256"])
        joint.apply(*j.args, decision_ref="final:accepted", reason="採納", report_sha256=report["report_sha256"])
        self.assertEqual(joint.status(*j.args)["next"], "done")

    def test_earlier_single_worker_report_keeps_its_reminder(self):
        j = self.joint
        prepared = j.prepare()
        j.configure_worker(prepared)
        settings = json.loads(j.settings.read_bytes())
        j.settings.write_text(dump(settings | dict(final=BILLING | dict(modelUsage={"claude-sonnet-5-6": {}}))), encoding="utf-8")
        j.approve(prepared)
        j.dispatch()
        (Path(prepared["controller_workspace"]) / "api.txt").write_bytes(b"new\n")
        for step in (joint.accept_worker, joint.integrate, joint.accept):
            step(*j.args)
        with patch.object(worker_result, "_series", return_value=None):
            old = joint.report(*j.args)
        self.assertIn("提醒主控與作者", old["text"])
        self.assertEqual(old, joint.report(*j.args))
        summary = old["receipt"]["summary"] | dict(risks=["新風險"])
        new = joint.report(*j.args, summary=summary)
        self.assertIn("回報模型 claude-sonnet-5-6\n", new["text"])
        self.assertNotIn("提醒主控與作者", new["text"])
        with patch("mah.catalog.load_repo_catalog", side_effect=CatalogError("changed")):
            self.assertEqual(new, joint.report(*j.args))

    def test_partial_worker_that_fails_acceptance_cannot_be_applied(self):
        j = self.joint
        j.plan[0]["argv"][-1] = "raise SystemExit(1)"
        self.ready("partial")
        joint.accept_worker(*j.args)
        joint.integrate(*j.args)
        self.assertEqual(joint.accept(*j.args)[0]["status"], "failed")
        with self.assertRaises(LedgerError):
            joint.report(*j.args)
        with self.assertRaises(LedgerError):
            joint.apply(*j.args, decision_ref="final:accepted", reason="採納", report_sha256="0" * 64)
        j.assert_source()

    def test_failed_worker_blocks_with_a_reason(self):
        self.ready("failed")
        state = joint.status(*self.joint.args)
        self.assertEqual(state["next"], "blocked")
        self.assertIn(worker_result.REASONS["worker_failed"], state["next_instruction"])
        self.assertIn("mah audit", state["next_instruction"])
        self.assertTrue(any("worker_failed" in reason for reason in state["joint"]["reasons"]))
        with self.assertRaises(LedgerError):
            joint.accept_worker(*self.joint.args)
