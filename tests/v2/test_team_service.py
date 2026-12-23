"""Synthetic CLI exercises against an isolated Git source and a real local ledger."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import shlex
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from mah import collaboration, joint_service, team_plan
from mah.cli import main
from mah.config import load_config
from mah.ledger import GrantLedger
from mah.run_manager import RunManager


class TeamCase(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "source"
        self.repo.mkdir()
        for name in ("main.txt", "one.txt", "two.txt"):
            (self.repo / name).write_bytes(b"base\n")
        for args in (["init", "-q"], ["config", "core.autocrlf", "false"], ["add", "."],
                     ["-c", "user.name=Fixture", "-c", "user.email=test@example.com", "-c", "commit.gpgSign=false",
                      "-c", "core.hooksPath=disabled", "commit", "-qm", "base"]):
            subprocess.run(["git", "-C", self.repo, *args], check=True, timeout=20)
        self.config = self.root / "團隊 設定.toml"
        self.config.write_text('[paths]\nstate_dir="state"\nworktree_root="worktrees"\n', encoding="utf-8")
        self.task = self.root / "task.md"
        self.task.write_bytes(b"Update the three files.")
        self.common = ["--task-id", "sample", "--controller-id", "lead"]
        self.workers = [dict(participant="worker-1", write_scope=["one.txt"]),
                        dict(participant="worker-2", write_scope=["two.txt"])]

    def json_file(self, obj):
        path = self.root / (uuid4().hex + ".json")
        path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        return path

    def cli(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            actual = main(["--config", str(self.config), *map(str, args)])
        self.assertEqual(actual, code, (args, out.getvalue(), err.getvalue()))
        if args[0] == "team":
            result = json.loads(out.getvalue())
            self.assertTrue(result["next_step"])
            # Verify the executable prefix before comparing task-specific arguments.
            self.raw_result = json.loads(out.getvalue())
            path = f"'{self.config}'" if os.name == "nt" else shlex.quote(str(self.config))
            prefix = f"python -B -m mah --config {path} "
            self.assertEqual(shlex.split(prefix), ["python", "-B", "-m", "mah", "--config", str(self.config)])
            for row in (result, result.get("decision_steps", {}), *result.get("workers", {}).values()):
                for key in ("next_step", "message", "show_card", "apply", "reject", "error"):
                    if isinstance(row.get(key), str):
                        self.assertNotRegex(row[key], r"mah (team|joint|card|grant|audit) ")
                        row[key] = row[key].replace(prefix, "mah ")
            return result
        return out.getvalue()

    def call(self, action, *args, code=0):
        return self.cli("team", action, *self.common, *args, code=code)

    def prepare(self, plan=None, code=0):
        plan = plan or [dict(test_id="smoke", argv=[sys.executable, "-I", "-B", "-c", "pass"])]
        return self.call("prepare", "--repo", self.repo, "--task-file", self.task, "--controller-file", "main.txt",
                         "--workers-file", self.json_file(self.workers), "--plan-file", self.json_file(plan),
                         *(arg for name in getattr(self, "shared", ()) for arg in ("--shared-file", name)), code=code)

    def start(self, plan=None):
        self.prepared = self.prepare(plan)
        self.controller = Path(self.prepared["controller_workspace"])
        self.cli("grant", "approve", self.prepared["card_id"], "--sha", self.prepared["card_sha256"],
                 "--via", "codex_prompt")
        self.ledger = GrantLedger(load_config(self.config).database)
        self.manager = RunManager(self.ledger)

    def publish(self, body, request_id):
        return self.call("post", "--request-id", request_id, "--body-file", self.json_file(body))

    def dispatch(self, number, worker, edits, posts=None, code=0):
        optional = ["--posts-file", self.json_file(posts)] if posts is not None else []
        return self.call("dispatch", "--worker", worker, "--round", number,
                         "--edits-file", self.json_file(edits), *optional, code=code)

    def round(self, number, worker, edits, posts=None):
        run = self.dispatch(number, worker, edits, posts=posts)["run_id"]
        return self.call("accept-worker", "--run-id", run)


class TeamRoundTests(TeamCase):
    def test_prepare_retry_and_read_only_status(self):
        self.call("status", code=2)
        self.assertFalse(load_config(self.config).database.exists())
        with patch("mah.team_service._discussion_init", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.prepare()
        with patch.object(team_plan, "propose_team", side_effect=AssertionError("duplicate proposal")):
            proposed = self.prepare()
        self.assertEqual(proposed, self.prepare())
        self.assertIn("worker-2", proposed["card_text"])
        self.assertIn("smoke", proposed["card_text"])
        self.assertEqual(self.call("status")["card_status"], "PROPOSED")
        self.assertEqual(self.call("status")["discussion"]["messages"], [])
        self.call("decide", "--body-file", self.json_file({}), code=2)
        self.dispatch(1, "worker-1", {}, code=10)
        self.task.write_bytes(b"Different task")
        self.prepare(code=10)
        self.call("status", "--controller-id", "other", code=10)
        self.cli("joint", "integrate", "--task-id", "sample", code=10)

    def test_expired_card_cannot_dispatch(self):
        from datetime import UTC, datetime

        self.start()
        with patch("mah.cleanup.utc_now", return_value=datetime(2099, 1, 1, tzinfo=UTC)):
            self.assertEqual(self.call("status")["stop_reason"], "expired")
        with (patch("mah.cli.GrantLedger", return_value=self.ledger),
              patch.object(self.ledger, "clock", return_value=datetime(2099, 1, 1, tzinfo=UTC))):
            self.dispatch(1, "worker-1", {}, code=12)
        self.assertEqual(self.call("status")["runs"], [])

    def test_refuse_joint_task(self):
        plan = [dict(test_id="smoke", argv=[sys.executable, "-I", "-B", "-c", "pass"])]
        self.cli("joint", "prepare", "--task-id", "sample", "--repo", self.repo, "--task-file", self.task,
                 "--plan-file", self.json_file(plan), "--controller-file", "main.txt", "--worker-file", "one.txt")
        self.call("status", code=10)
        self.prepare(code=10)

    def test_upstream_pending_and_no_change_refresh(self):
        self.workers[1]["depends"] = ["worker-1"]
        self.start()
        one = self.dispatch(1, "worker-1", {"one.txt": "first\n"})
        self.assertIn("worker-1", self.dispatch(1, "worker-2", {}, code=10)["error"])
        self.call("accept-worker", "--run-id", one["run_id"])
        self.round(1, "worker-2", {"two.txt": "second\n"})
        self.round(2, "worker-1", {"one.txt": "revised\n"})
        self.assertEqual(self.call("status")["stale"], ["worker-2"])
        receipt = self.round(2, "worker-2", {})
        self.assertTrue(receipt["no_change"])
        self.assertIsNone(receipt["patch_path"])
        self.assertEqual(receipt["changes"], [])
        self.assertEqual(receipt["total_tokens"], "未知")
        state = self.call("status")
        self.assertFalse(state["can_integrate"])
        self.assertEqual(state["unchanged_controller_files"], ["main.txt"])
        self.assertIn("main.txt", self.call("integrate", code=10)["error"])
        self.assertEqual(state["confirmations"][0]["round"], 2)
        self.assertIn("輪數", self.dispatch(3, "worker-1", {}, code=10)["error"])
        (self.controller / "main.txt").write_bytes(b"controller\n")
        self.assertTrue(self.call("status")["can_integrate"])
        self.assertEqual(self.call("integrate")["gate"], "ready")

    def test_resume_issued_reserved_prepared_and_collected(self):
        self.start()
        args = (1, "worker-1", {"one.txt": "hello\n"})
        for obj, name in ((team_plan, "derive_round"), (GrantLedger, "check_and_reserve"),
                          (RunManager, "prepare"), (collaboration, "_run_offline_writer")):
            original = getattr(obj, name)

            def interrupt(*a, **kw):
                original(*a, **kw)
                raise KeyboardInterrupt

            with patch.object(obj, name, interrupt), self.assertRaises(KeyboardInterrupt):
                self.dispatch(*args)
            self.assertEqual(len(self.call("status")["runs"]), 1)
        with patch.object(collaboration, "_run_offline_writer", side_effect=AssertionError("duplicate")):
            run = self.dispatch(*args)["run_id"]
            self.assertEqual(self.dispatch(*args)["run_id"], run)
            verify = joint_service._verify

            def after_verification(*args, **kwargs):
                verify(*args, **kwargs)
                raise KeyboardInterrupt

            with patch.object(joint_service, "_verify", after_verification), self.assertRaises(KeyboardInterrupt):
                self.call("accept-worker", "--run-id", run)
            self.assertEqual(self.call("status")["discussion"]["unprocessed"], [run])
            for _ in range(2):
                self.call("accept-worker", "--run-id", run)
        self.assertEqual(self.call("status")["workers"]["worker-1"]["used"], 1)
        self.assertEqual(len(self.call("status")["discussion"]["messages"]), 1)

    def test_unknown_run_cannot_be_relaunched(self):
        self.start()
        original = collaboration._run_offline_writer

        def interrupt(*args, **kwargs):
            return original(*args, **(kwargs | dict(scenario="interrupted")))

        with patch.object(collaboration, "_run_offline_writer", interrupt):
            self.dispatch(1, "worker-1", {}, code=30)
        state = self.call("status")
        self.assertEqual(state["runs"][0]["state"], "SUBMISSION_UNKNOWN")
        self.dispatch(1, "worker-1", {}, code=10)
        self.dispatch(1, "worker-2", {}, code=10)
        self.assertEqual(self.call("status"), state)

    def test_manual_decision_needs_author_at_terminal(self):
        self.start()
        self.publish(dict(kind="requirement", summary="Choose ordering", detail="Sort rows", approval_ref="approved"),
                     "spec")
        self.round(1, "worker-1", {"one.txt": "ok"}, posts=[
            dict(kind="ambiguity", parent="sample:1", summary="Order of ties?")])
        with self.config.open("a", encoding="utf-8") as config:
            config.write('[approval]\nmode="manual_cli"\n')
        decision = dict(kind="user_decision", parent="sample:3", summary="Stable")
        args = ("decide", "--decision-ref", "decision-1", "--body-file", self.json_file(decision))
        self.call(*args, code=10)
        self.assertTrue(self.call("status")["discussion"]["open_disputes"])
        with patch("mah.cli._confirm_decision", return_value="interactive_terminal_confirmation") as confirm:
            self.call(*args)
            self.call(*args)
        confirm.assert_called_once()
        self.assertFalse(self.call("status")["discussion"]["open_disputes"])

    def test_malformed_or_duplicate_posts_are_quarantined_without_losing_delivery(self):
        self.start()
        for role, file, raw in (("worker-1", "one.txt", b"[broken"),
                                ("worker-2", "two.txt", b'[{"kind":"message","kind":"position"}]')):
            fixture = self.json_file([])
            fixture.write_bytes(raw)
            launched = self.call("dispatch", "--worker", role, "--round", 1, "--posts-file", fixture,
                                 "--edits-file", self.json_file({file: "ok"}))
            if role == "worker-1":
                self.dispatch(2, role, {}, code=10)
                self.assertTrue(self.call("status")["workers"]["worker-2"]["can_dispatch"])
            result = self.call("accept-worker", "--run-id", launched["run_id"])
            self.assertTrue(result["received"])
            self.assertEqual(result["posts"]["status"], "needs_review")
            self.assertEqual(result["posts"]["issues"][0]["code"],
                             "invalid_posts" if role == "worker-1" else "duplicate_key")

    def test_failed_round_never_publishes_or_retries(self):
        self.start()
        writer = collaboration._run_offline_writer

        def fail(*args, **kwargs):
            return writer(*args, **(kwargs | dict(scenario="failed")))

        with patch.object(collaboration, "_run_offline_writer", fail):
            self.dispatch(1, "worker-1", {}, posts=[{"kind": "message"}], code=30)
        state = self.call("status")
        self.assertEqual(state["stop_reason"], "failed")
        self.call("accept-worker", "--run-id", state["runs"][0]["run_id"], code=10)
        self.dispatch(1, "worker-2", {}, code=10)
        self.assertEqual(state["discussion"]["processed"], {})
        self.assertEqual([m["summary"] for m in state["discussion"]["messages"]], ["作者已核准團隊任務"])
