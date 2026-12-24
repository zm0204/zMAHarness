"""Regression checks for cleanup --older-than-days validation and Chinese retention explanations."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from mah.cli import main


class CleanupNewcomerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "source"
        self.repo.mkdir()
        for name in ("main.txt", "one.txt"):
            (self.repo / name).write_bytes(b"base\n")
        for args in (
            ["init", "-q"],
            ["config", "core.autocrlf", "false"],
            ["add", "."],
            ["-c", "user.name=Fixture", "-c", "user.email=test@example.com",
             "-c", "commit.gpgSign=false", "-c", "core.hooksPath=disabled", "commit", "-qm", "base"],
        ):
            subprocess.run(["git", "-C", self.repo, *args], check=True, timeout=20)
        self.config = self.root / "harness.local.toml"
        self.config.write_text('[paths]\nstate_dir="state"\nworktree_root="worktrees"\n', encoding="utf-8")

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--config", str(self.config), *map(str, args)])
        return code, out.getvalue(), err.getvalue()

    def test_cli_rejects_zero_and_negative_older_than_days(self):
        for value in ("0", "-1"):
            for extra in ((), ("--apply",)):
                with self.subTest(value=value, extra=extra):
                    code, out, err = self.run_cli("cleanup", "--older-than-days", value, *extra)
                    self.assertEqual(code, 2, (out, err))
                    self.assertEqual(out.strip(), "")
                    self.assertIn("1", err)
                    self.assertIn("retain_run_dirs_days", err)

    def test_kept_entries_keep_english_code_and_add_chinese_reason_text(self):
        task = self.root / "task.md"
        task.write_bytes(b"Check cleanup reasons.")
        plan = self.root / "plan.json"
        plan.write_text(json.dumps([dict(test_id="smoke", argv=[sys.executable, "-I", "-B", "-c", "pass"])]),
                        encoding="utf-8")
        code, out, err = self.run_cli(
            "joint", "prepare", "--task-id", "keep-me", "--repo", self.repo,
            "--task-file", task, "--plan-file", plan,
            "--controller-file", "main.txt", "--worker-file", "one.txt",
        )
        self.assertEqual(code, 0, err)
        code, out, err = self.run_cli("cleanup")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertEqual(len(report["tasks"]), 1)
        entry = report["tasks"][0]
        self.assertEqual(entry["action"], "keep")
        self.assertEqual(entry["reason"], "approval_pending_or_end_unknown")
        self.assertIn("reason_text", entry)
        self.assertRegex(entry["reason_text"], r"[\u4e00-\u9fff]")

        # Reject the card so the task finishes, then preview -> kept as not_expired with Chinese reason_text
        prepared = json.loads(self.run_cli("joint", "status", "--task-id", "keep-me")[1])
        self.assertEqual(self.run_cli("card", "reject", prepared["card_id"])[0], 0)
        report2 = json.loads(self.run_cli("cleanup")[1])
        entry2 = report2["tasks"][0]
        self.assertEqual(entry2["action"], "keep")
        self.assertEqual(entry2["reason"], "not_expired")
        self.assertIn("reason_text", entry2)
        self.assertRegex(entry2["reason_text"], r"[\u4e00-\u9fff]")

        # --older-than-days 0 must refuse and NOT list the freshly finished task as deletable
        code0, out0, err0 = self.run_cli("cleanup", "--older-than-days", "0")
        self.assertEqual(code0, 2)
        self.assertEqual(out0.strip(), "")
        self.assertNotIn("delete", out0)
        self.assertIn("retain_run_dirs_days", err0)


if __name__ == "__main__":
    unittest.main()
