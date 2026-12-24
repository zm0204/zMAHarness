"""Acceptance for folder scopes, refusal reasons and Worker suggestions. Participants must not change this file."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mah.cli import main

# Built from parts so that this file does not look like it holds a real one.
FAKE = "pass" + "word = '" + "example-only-value" + "'\n"


class Case(unittest.TestCase):
    enabled = ["claude-print", "codex-exec"]

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.config = self.root / "harness.toml"
        self.configure(self.enabled)

    def configure(self, enabled):
        self.config.write_text('[paths]\nstate_dir="state"\nworktree_root="worktrees"\n[adapters]\n'
                               f'enabled={json.dumps(enabled)}\nclaude_command="missing-claude"\n'
                               'codex_command="missing-codex"\n', encoding="utf-8")

    def cli(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                actual = main(["--config", str(self.config), *map(str, args)])
            except SystemExit as exc:
                actual = exc.code
        self.assertEqual(actual, code, (args, out.getvalue()[-600:], err.getvalue()[-600:]))
        try:
            return json.loads(out.getvalue())
        except ValueError:  # `joint` reports a refusal as plain text.
            self.assertNotEqual(code, 0)
            return dict(error=out.getvalue() + err.getvalue())


class SuggestTests(Case):
    windows = True

    def suggest(self, *extra, controller="claude", parts=3, solo=40, parallel=15, code=0):
        with (patch("subprocess.Popen", side_effect=AssertionError("suggest must not start a program")),
              patch("mah.team_suggest.ON_WINDOWS", self.windows)):
            return self.cli("team", "suggest", "--controller", controller, "--parts", parts, "--solo-minutes", solo,
                            "--parallel-minutes", parallel, "--overhead-minutes", 5, "--verify-minutes", 5,
                            *extra, code=code)

    def test_small_or_single_work_stays_with_the_controller(self):
        for values, gain in ((dict(solo=25), 0), (dict(solo=10), -15), (dict(parts=1), 15)):
            with self.subTest(values=values):
                result = self.suggest(**values)
                self.assertEqual((result["action"], result["workers"], result["gain_minutes"]), ("controller", [], gain))
                self.assertTrue(result["reasons"])
                self.assertTrue(result["message"] and result["next_step"])

    def test_proposal_prefers_another_quota_pool(self):
        for controller, first, second in (("claude", "codex-exec", "claude-print"), ("gpt", "claude-print", "codex-exec")):
            with self.subTest(controller=controller):
                result = self.suggest(controller=controller)
                self.assertEqual((result["action"], result["gain_minutes"]), ("propose", 15))
                self.assertEqual([w["adapter"] for w in result["workers"]], [first, second])
                self.assertEqual([w["shared_pool"] for w in result["workers"]], [False, True])
                for worker in result["workers"]:
                    self.assertTrue(worker["model"] and worker["effort"] and worker["display"] and worker["pool"])
                    self.assertEqual(worker["quota"], "unknown")
                    self.assertTrue(worker["notices"])

    def test_windows_only_worker_is_not_suggested_elsewhere(self):
        self.windows = False
        self.assertEqual({w["adapter"] for w in self.suggest()["workers"]}, {"claude-print"})
        self.configure(["codex-exec"])
        result = self.suggest()
        self.assertEqual((result["action"], result["workers"]), ("controller", []))
        self.assertTrue(any("Windows" in reason for reason in result["reasons"]), result)

    def test_only_enabled_writers_and_no_more_than_the_parts_need(self):
        self.assertEqual(len(self.suggest(parts=2)["workers"]), 1)
        self.configure(["claude-print", "agy-print"])
        self.assertEqual({w["adapter"] for w in self.suggest(parts=5)["workers"]}, {"claude-print"})
        self.configure(["agy-print"])
        result = self.suggest()
        self.assertEqual((result["action"], result["workers"]), ("controller", []))

    def test_named_worker_is_kept_or_questioned_never_replaced(self):
        result = self.suggest("--worker", "sonnet")
        self.assertEqual({(w["adapter"], w["model"]) for w in result["workers"]}, {("claude-print", "sonnet")})
        result = self.suggest("--worker", "no-such-model")
        self.assertEqual((result["action"], result["workers"]), ("clarify", []))
        self.assertIn("no-such-model", result["message"])


class ScopeTests(Case):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "source"
        (self.repo / "lib/deep").mkdir(parents=True)
        for name, text in {"main.txt": "base\n", "one.txt": "base\n", "two.txt": "base\n", "lib/a.txt": "a\n",
                           "lib/deep/b.txt": "b\n", "lib/mine.txt": "base\n", "lib/skipped.log": "log\n",
                           "lib/note.txt": FAKE, "lib/.env": "X=1\n", ".gitignore": "*.log\n"}.items():
            (self.repo / name).write_bytes(text.encode())
        (self.repo / "lib/data.bin").write_bytes(b"\xff\xfe\x00\x01")
        for args in (["init", "-q"], ["config", "core.autocrlf", "false"], ["add", "-f", "."],
                     ["-c", "user.name=Fixture", "-c", "user.email=test@example.com", "-c", "commit.gpgSign=false",
                      "-c", "core.hooksPath=disabled", "commit", "-qm", "base"]):
            subprocess.run(["git", "-C", self.repo, *args], check=True, timeout=20)
        (self.repo / "lib/untracked.txt").write_bytes(b"new\n")
        self.task = self.root / "task.md"
        self.task.write_bytes(b"Update the files.")
        self.plan = self.json_file([dict(test_id="smoke", argv=[sys.executable, "-I", "-B", "-c", "pass"])])

    def json_file(self, value):
        path = self.root / f"input-{len(list(self.root.glob('input-*')))}.json"
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def team(self, *extra, controller="lib/mine.txt", code=0):
        workers = self.json_file([dict(participant="worker-1", write_scope=["one.txt"]),
                                  dict(participant="worker-2", write_scope=["two.txt"])])
        return self.cli("team", "prepare", "--task-id", "sample", "--controller-id", "lead", "--repo", self.repo,
                        "--task-file", self.task, "--controller-file", controller, "--workers-file", workers,
                        "--plan-file", self.plan, *extra, code=code)

    def joint(self, *extra, code=0):
        return self.cli("joint", "prepare", "--task-id", "sample", "--repo", self.repo, "--task-file", self.task,
                        "--controller-file", "lib/mine.txt", "--worker-file", "one.txt", "--plan-file", self.plan,
                        *extra, code=code)

    def check(self, result):
        workspace = Path(result["controller_workspace"])
        for path in ("lib/a.txt", "lib/deep/b.txt", "lib/mine.txt"):
            self.assertIn(path, result["card_text"])
            self.assertTrue((workspace / path).is_file(), path)
        self.assertEqual({row["path"]: row["reason"] for row in result["left_out"]},
                         {"lib/skipped.log": "ignored", "lib/note.txt": "secret", "lib/.env": "private",
                          "lib/data.bin": "not_text"})
        for path in ("lib/skipped.log", "lib/note.txt", "lib/.env", "lib/data.bin", "lib/untracked.txt"):
            self.assertNotIn(path, result["card_text"])
            self.assertFalse((workspace / path).exists(), path)

    def test_team_folder_lists_every_file_and_what_was_left_out(self):
        self.check(self.team("--shared-dir", "lib"))

    def test_joint_folder(self):
        self.check(self.joint("--shared-dir", "lib/"))

    def test_acceptance_only_folder_stays_hidden_from_workers(self):
        result = self.team("--acceptance-only-dir", "lib/deep", "--shared-file", "lib/a.txt")
        self.assertEqual(result["left_out"], [])
        hidden = [line for line in result["card_text"].splitlines() if "lib/deep/b.txt" in line]
        self.assertTrue(hidden)
        self.assertFalse([line for line in hidden if line.startswith("【兩位 Worker 共同唯讀】")])

    def test_folder_must_exist_in_the_project(self):
        for folder in ("nowhere", "../source/lib", "main.txt"):
            with self.subTest(folder=folder):
                error = self.team("--shared-dir", folder, code=2)["error"]
                self.assertIn(folder, error)
                self.assertNotIn("--shared-dir", error)

    def test_refused_file_is_named_with_the_reason(self):
        for path, word, code in (("lib/skipped.log", ".gitignore", 20), ("lib/.env", "私人", 20),
                                 ("lib/note.txt", "密碼", 20), ("lib/data.bin", "UTF-8", 2)):
            for prepare in (self.team, self.joint):
                with self.subTest(path=path, prepare=prepare.__name__):
                    error = prepare("--shared-file", path, code=code)["error"]
                    self.assertIn(path, error)
                    self.assertIn(word, error)


if __name__ == "__main__":
    unittest.main()
