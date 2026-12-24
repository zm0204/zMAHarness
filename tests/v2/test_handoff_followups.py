"""What each side of a controller handoff sees, with offline Workers and a local ledger."""
from contextlib import ExitStack, chdir, closing, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shlex
import subprocess
import sys
from unittest.mock import patch

from mah import cli, collaboration, joint_handoff, team_handoff, team_plan
from mah.config import load_config
from mah.db import connect_read_only, transaction
from mah.ledger import GrantLedger, dump, timestamp
from mah.run_manager import RunManager
import test_claude_write
import test_joint_claude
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


class RunningTests(HandoffCase):
    """The first controller's dispatch is still waiting when its successor takes over."""

    def around(self, *, after_exit=lambda manager: None):
        """Transfer once the Worker has been released, then observe the recorded exit."""
        stack = ExitStack()
        release = team_handoff.DispatchLock.mark_write_releasing

        def released(lock, *args):
            release(lock, *args)
            self.sent = self.transfer()

        stack.enter_context(patch.object(team_handoff.DispatchLock, "mark_write_releasing", released))
        for name in ("record_exit", "record_write_exit"):
            def recorded(manager, *args, original=getattr(RunManager, name), **kwargs):
                original(manager, *args, **kwargs)
                after_exit(manager)

            stack.enter_context(patch.object(RunManager, name, recorded))
        return stack

    def interrupted_dispatch(self, run):
        """The original command adds nothing to the ledger once the exit is recorded."""
        kept = []
        with self.around(after_exit=lambda _: kept.append(self.dump())):
            result = run()
        self.assertEqual([self.dump()], kept)
        return result

    def dump(self):
        with closing(connect_read_only(self.ledger.database)) as db:
            return list(db.iterdump())

    def test_original_command_reports_the_transfer_without_collecting(self):
        self.start()
        self.round(1, ONE, {"one.txt": "one"})
        result = self.interrupted_dispatch(lambda: self.dispatch(1, TWO, {"two.txt": "two"}, code=31))
        self.assertNotIn("error", result)
        self.assertEqual((result["handed_over_to"], result["worker"], result["round"], result["state"]),
                         ("second", TWO, 1, "COLLECTING"))
        for text in ("已交接給 second", "已做完", "由現任主控收件", "用量"):
            self.assertIn(text, result["message"])
        self.assertEqual(result["usage"], dict(total_tokens="未知", cost_usd="未知"))
        self.assertNotIn(self.sent["lease"], json.dumps(self.raw_result))
        self.assertNotIn("takeover", json.dumps(self.raw_result))
        self.follow(self.sent)
        run = self.call("status")["runs"][-1]
        self.assertEqual(run["run_id"], result["run_id"])
        with patch("mah.team_service._run_fake", side_effect=AssertionError("dispatched again")):
            self.assertTrue(self.call("accept-worker", "--run-id", result["run_id"])["received"])
        self.assertEqual(self.call("status")["workers"][TWO]["used"], 1)

    def test_transfer_is_reported_while_the_successor_holds_the_task_lock(self):
        self.start()
        with patch.object(team_handoff, "DISPATCH_WAIT_SECONDS", 0.2), ExitStack() as held:
            with self.around(after_exit=lambda manager: held.enter_context(
                    joint_handoff._writer(manager, "sample", doing="接手核對"))):
                result = self.dispatch(1, ONE, {"one.txt": "one"}, code=31)
        self.assertEqual(result["handed_over_to"], "second")

    def test_failed_worker_is_not_described_as_finished(self):
        self.start()
        writer = collaboration._run_offline_writer

        def failing(*args, **kwargs):
            return writer(*args, **(kwargs | dict(scenario="failed")))

        with patch.object(collaboration, "_run_offline_writer", failing):
            result = self.interrupted_dispatch(lambda: self.dispatch(1, ONE, {}, code=31))
        self.assertEqual((result["handed_over_to"], result["state"]), ("second", "FAILED"))
        self.assertIn("沒有成功", result["message"])
        self.assertNotIn("已做完", result["message"])

    def test_managed_worker_usage_reaches_the_first_controller(self):
        joint = test_joint_claude.JointClaudeTests()
        self.addCleanup(joint.doCleanups)
        joint.setUp()
        f = self.fixture = joint.fixture
        self.config = f.root / "harness.local.toml"
        self.ledger, self.manager = f.ledger, f.manager

        def spawn(argv, **options):
            if argv[0] == str(f.exe):
                return f.spawn(argv, **options)
            args = list(argv)
            offset = args.index(str(f.exe))
            run_id = json.loads(args[-1])["properties"]["run_id"]["const"]
            f.script.write_text(test_claude_write.FAKE_CLAUDE.replace("permission_denials=", "total_cost_usd=0.25, usage=dict("
                "input_tokens=100, output_tokens=20, cache_creation_input_tokens=0, cache_read_input_tokens=3), "
                "permission_denials="), encoding="utf-8")
            result = dict(schema_version="2.0", run_id=run_id, template="delegate-implement", status="completed",
                          summary="Updated", blocked_reason=None, open_questions=[],
                          template_payload=dict(changed_files=["answer.txt"], commands_run=[], notes=""))
            joint.settings.write_text(dump(dict(scenario="success", init={}, attempts=[], result=result, create=False,
                                                workspace=str(options["cwd"]), version=joint.version)), encoding="utf-8")
            args[offset:offset + 1] = [sys.executable, "-I", "-B", str(f.script)]
            return subprocess.Popen(args, **options)

        joint.spawn.side_effect = spawn
        self.repo, self.task = f.repo, f.root / "task.md"
        self.task.write_bytes(joint.task)
        self.workers = [dict(participant=ONE, write_scope=["answer.txt"], adapter="claude-print", model="sonnet",
                             effort="low"), dict(participant=TWO, write_scope=["local.txt"])]
        prepared = self.call("prepare", "--repo", f.repo, "--task-file", self.task, "--plan-file",
                             self.json_file(joint.plan), "--workers-file", self.json_file(self.workers),
                             "--controller-file", "api.txt")
        self.cli("grant", "approve", prepared["card_id"], "--sha", prepared["card_sha256"], "--via", "codex_prompt")
        result = self.interrupted_dispatch(lambda: self.call("dispatch", "--worker", ONE, "--round", 1, code=31))
        self.assertEqual(result["usage"], dict(total_tokens=123, cost_usd=0.25))
        self.assertIn("123 tokens", result["message"])
        self.follow(self.sent)
        accepted = self.call("accept-worker", "--run-id", result["run_id"])
        self.assertTrue(accepted["received"])
        self.assertEqual(accepted["total_tokens"], 123)


class FencedTests(HandoffCase):
    def test_replaced_controller_learns_who_is_in_charge(self):
        self.start()
        run = self.dispatch(1, ONE, {"one.txt": "one"})["run_id"]
        old, sent = self.common.copy(), self.transfer()
        before = self.ledger.database.read_bytes()
        post = self.json_file(dict(kind="message", parent="sample:1", summary="late"))
        for args in (("post", "--request-id", "late", "--body-file", post), ("accept-worker", "--run-id", run),
                     ("integrate",), ("status",), ("takeover",), ("handoff", "--to", "third", "--operation-id", "x")):
            with self.subTest(action=args[0]):
                self.common = old
                result = self.call(*args, code=10)
                self.assertIn("現在由 second 負責", result["error"])
                self.assertIn("Controller fenced", result["error"])
                self.assertIn("second", result["message"])
                self.assertEqual(result["next_step"], "mah team list")
                self.assertNotIn("takeover", json.dumps(result))
                self.assertNotIn(sent["lease"], json.dumps(result))
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(["--config", str(self.config), "collect", run]), 10)
        self.assertIn("現在由 second 負責", err.getvalue())
        self.assertEqual(self.ledger.database.read_bytes(), before)

    def test_current_controller_without_its_lease_is_still_sent_to_takeover(self):
        self.start()
        self.transfer()
        self.common = ["--task-id", "sample", "--controller-id", "second"]
        result = self.call("integrate", code=10)
        self.assertEqual(result["next_step"], "mah team takeover --task-id sample --controller-id second")
        self.assertEqual(self.call("takeover")["controller"], "second")


class ProgressTests(HandoffCase):
    def ended(self, worker, path):
        """The Worker has exited and nobody has collected it yet."""
        with (patch("mah.team_service._collect", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt)):
            self.dispatch(1, worker, {path: "done"})

    def test_ended_worker_waits_for_collection_instead_of_looking_busy(self):
        self.start()
        self.ended(TWO, "two.txt")
        self.follow(self.transfer())
        state = self.call("status")
        self.assertEqual(state["runs"][-1]["state"], "COLLECTING")
        self.assertEqual(state["workers"][TWO]["reason"], "awaiting_collection")
        self.assertIn("等待收件", state["workers"][TWO]["message"])
        self.assertEqual(state["integration_reason"], "awaiting_collection")
        self.assertNotIn("執行中", json.dumps(self.raw_result, ensure_ascii=False))
        self.assertIn("accept-worker", state["next_step"])
        self.assertTrue(state["workers"][ONE]["can_dispatch"])
        self.assertFalse(state["workers"][TWO]["can_dispatch"])
        self.assertIn("等待收件", self.dispatch(2, TWO, {}, code=10)["error"])
        self.assertEqual(self.call("takeover")["workers"][TWO]["reason"], "awaiting_collection")

    def test_running_peer_is_still_busy(self):
        self.start()
        self.ended(ONE, "one.txt")
        self.ended(TWO, "two.txt")
        state = self.call("status")
        self.assertEqual({w["reason"] for w in state["workers"].values()}, {"awaiting_collection"})
        run = state["runs"][0]["run_id"]
        with transaction(self.ledger.database) as db:
            db.execute("UPDATE runs SET state='RUNNING' WHERE run_id=?", (run,))
        with closing(connect_read_only(self.ledger.database)) as db:
            parent = team_plan._parent(db, state["grant_id"])
            view = team_plan._project(db, parent, timestamp(self.ledger.clock()))
        self.assertEqual(view["workers"][ONE]["reason"], "busy")
        self.assertEqual(view["workers"][TWO]["reason"], "awaiting_collection")
        self.assertEqual(view["integration_reason"], "busy")


class RemainingRoundTests(HandoffCase):
    NOTE = "worker-1 還有 1 輪沒用，卡上有分段工作請先確認。"

    def test_integration_advice_mentions_unused_rounds_without_blocking(self):
        self.workers[1]["max_rounds"] = 1
        self.start()
        self.round(1, ONE, {"one.txt": "first half"})
        self.follow(self.transfer())
        self.assertNotIn("沒用", self.call("status").get("message", ""))
        received = self.round(1, TWO, {"two.txt": "two"})
        self.assertNotIn("沒用", received.get("message", ""))  # The controller still has to edit its files.
        (self.controller / "main.txt").write_bytes(b"main\n")
        for view in (self.call("status"), self.call("takeover")):
            self.assertEqual(view["next"], "review_controller_changes")
            self.assertIn(self.NOTE, view["message"])
            self.assertNotIn("worker-2 還有", view["message"])
            self.assertTrue(view["next_step"].startswith("mah team integrate "))
        self.assertTrue(self.call("status")["can_integrate"])
        digest = self.call("takeover")["controller_review_sha256"]
        self.assertEqual(self.call("integrate", "--confirm-controller-sha256", digest)["gate"], "ready")

    def test_unchanged_controller_after_transfer_still_gets_the_reminder(self):
        self.start()
        self.round(1, ONE, {"one.txt": "one"})
        self.round(1, TWO, {"two.txt": "two"})
        (self.controller / "main.txt").write_bytes(b"main\n")
        self.assertIn("worker-1 還有 1 輪、worker-2 還有 1 輪沒用", self.call("status")["message"])
        self.follow(self.transfer())
        view = self.call("takeover")
        self.assertEqual(view["next"], "integrate")
        self.assertIn("worker-1 還有 1 輪、worker-2 還有 1 輪沒用", view["message"])

    def test_no_reminder_when_every_round_is_used(self):
        for worker in self.workers:
            worker["max_rounds"] = 1
        self.start()
        self.round(1, ONE, {"one.txt": "one"})
        self.round(1, TWO, {"two.txt": "two"})
        (self.controller / "main.txt").write_bytes(b"main\n")
        self.assertNotIn("沒用", self.call("status").get("message", ""))
