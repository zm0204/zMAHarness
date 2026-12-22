"""Exercise the real offline CLI with a long, disposable state directory."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import sys
import unittest
from unittest.mock import patch

from mah import cli, delivery_artifact as artifact
from test_team_service import TeamCase


class CollectionPaths(TeamCase):
    def configure(self, length):
        state = self.root / ("s" * (length - artifact._windows_units(self.root) - 1))
        self.assertEqual(artifact._windows_units(state), length)
        state.mkdir()
        self.config.write_text(f'[paths]\nstate_dir="{state.name}"\nworktree_root="worktrees"\n', encoding="utf8")
        return state

    def single(self, *args, code=0):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            actual = cli.main(["--config", str(self.config), *map(str, args)])
        self.assertEqual(actual, code, err.getvalue())
        return err.getvalue() if code else json.loads(out.getvalue())

    def test_config_preserves_participant_text_and_formats_generated_hints(self):
        import shlex
        from mah.team_handoff import StatusHint

        message = "請在本機用 mah team status 查看這則討論"
        result = dict(packet={}, task=message, discussion=dict(open_disputes=[
            dict(summary=message), dict(summary=StatusHint(message))]), error="請用 mah team takeover",
            next_step="mah team status", workers={"worker-1": dict(message="mah team accept-worker")})
        with redirect_stdout(StringIO()) as out:
            cli._team_output(result, self.config)
        data = json.loads(out.getvalue())
        original, fallback = data["discussion"]["open_disputes"]
        self.assertEqual(original["summary"], message)
        self.assertEqual(data["task"], message)
        for text in (data["error"], data["next_step"], fallback["summary"], data["workers"]["worker-1"]["message"]):
            self.assertEqual(shlex.split(text[text.index("python "):])[:7],
                             ["python", "-B", "-m", "mah", "--config", str(self.config), "team"])
        with redirect_stdout(StringIO()) as out:
            self.assertEqual(cli.main(["--config", str(self.config), "team", "status", *self.common, message]), 2)
        self.assertIn(message, json.loads(out.getvalue())["error"])

    def limit(self, **kind):
        for size in range(259, 0, -1):
            try:
                artifact.check_state_path("C:\\" + "s" * (size - 3), **kind)
            except cli.LedgerError:
                continue
            return size
        self.fail("No usable Windows path")

    @unittest.skipUnless(os.name == "nt", "Git for Windows")
    def test_long_state_refused_before_grant_or_launch(self):
        plan = self.json_file([dict(test_id="test", argv=[sys.executable, "-c", "pass"])])
        for family, task in (("team", "sample"), ("joint", "pair")):
            limit = self.limit(**{family: task})
            for length in (limit + 1, 220):
                state = self.configure(length)
                if family == "team":
                    error = self.prepare(code=2)["error"]
                else:
                    error = self.single("joint", "prepare", "--task-id", task, "--repo", self.repo,
                                        "--task-file", self.task, "--controller-file", "main.txt", "--worker-file",
                                        "one.txt", "--plan-file", plan, code=2)
                for hint in (str(length), str(limit), "state_dir", "較短"):
                    self.assertIn(hint, error)
                self.assertEqual(list(state.iterdir()), [])
                state.rmdir()
                self.assertFalse(state.exists())

    @unittest.skipUnless(os.name == "nt", "Git for Windows")
    def test_delegate_refuses_before_probe(self):
        state = self.configure(220)
        scope = self.json_file(dict(read_scope=[], write_scope=[dict(path="one.txt", action="modify")],
                                    acceptance_plan=[dict(test_id="smoke", argv=[sys.executable, "-c", "pass"],
                                                          cwd_relative=".", environment_policy_sha256="0" * 64)]))
        output = self.root / "card.json"
        with (patch("mah.cli.claude_write_adapter") as adapter, patch("mah.cli.check_t5_cooldown"),
              patch("mah.cli.check_write_version") as version):
            adapter.return_value.prefix = "claude"
            adapter.return_value.max_task_bytes = 4096
            error = self.single("delegate", "prepare", "--repo", self.repo, "--task-file", self.task,
                                "--scope-file", scope, "--output", output, "--task-key", "solo",
                                "--model", "sonnet", "--effort", "low", code=2)
            version.assert_not_called()
        self.assertIn("目前長度 220，上限", error)
        self.assertIn("state_dir", error)
        self.assertFalse(output.exists())
        state.rmdir()
        self.assertFalse(state.exists())

    def test_team_at_boundary_or_long_posix_path(self):
        state = self.configure(self.limit(team="sample") if os.name == "nt" else 180)
        self.start()
        (self.controller / "main.txt").write_bytes(b"controller")
        message = "保留 mah team apply 與 mah joint reject"
        self.round(1, "worker-1", {"one.txt": "new"},
                   posts=[dict(kind="message", parent="sample:1", to="worker-2", summary=message)])
        self.assertIn(message, json.dumps(self.call("status")["discussion"], ensure_ascii=False))
        self.round(1, "worker-2", {"two.txt": "new"})
        self.assertEqual(self.call("integrate")["gate"], "ready")
        self.call("accept")
        report = self.call("report")
        applied = self.call("apply", "--report-sha256", report["report_sha256"],
                            "--reason", "確認", "--decision-ref", "final:approved")
        self.assertEqual(applied["stage"], "completed")
        shutil.rmtree(state)
        self.assertFalse(state.exists())

    def test_joint_at_boundary_or_long_posix_path(self):
        state = self.configure(self.limit(joint="pair") if os.name == "nt" else 180)
        plan = self.json_file([dict(test_id="test", argv=[sys.executable, "-I", "-B", "-c", "pass"])])
        def joint(action, *args):
            return self.single("joint", action, "--task-id", "pair", *args)

        card = joint("prepare", "--repo", self.repo, "--task-file", self.task, "--controller-file", "main.txt",
                     "--worker-file", "one.txt", "--plan-file", plan)
        self.cli("grant", "approve", card["card_id"], "--sha", card["card_sha256"], "--via", "codex_prompt")
        joint("dispatch", "--task-file", self.task, "--edits-file", self.json_file({"one.txt": "new"}))
        (Path(card["controller_workspace"]) / "main.txt").write_bytes(b"controller")
        joint("accept-worker")
        self.assertEqual(joint("integrate")["gate"], "ready")
        joint("accept")
        sha = joint("report")["report_sha256"]
        applied = joint("apply", "--report-sha256", sha, "--decision-ref", "final:ok", "--reason", "確認")
        self.assertEqual(applied["phase"], "applied")
        shutil.rmtree(state)
        self.assertFalse(state.exists())
