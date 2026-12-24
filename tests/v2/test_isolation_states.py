"""Regression checks distinguishing missing Docker, stopped Docker Desktop, and unprepared image."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mah.cli import main
from test_isolation import Images


class DockerThreeStatesTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "source"
        self.repo.mkdir()
        for name in ("main.txt", "one.txt", "two.txt", "test_one.py"):
            (self.repo / name).write_bytes(b"pass\n")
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
        self.task = self.root / "task.md"
        self.task.write_bytes(b"Run dev tests.")
        self.plan = self.root / "plan.json"
        self.plan.write_text(json.dumps([dict(test_id="smoke", argv=[sys.executable, "-I", "-B", "-c", "pass"])]),
                             encoding="utf-8")
        self.workers = self.root / "workers.json"
        self.workers.write_text(json.dumps([
            dict(participant="worker-1", write_scope=["one.txt"],
                 dev_tests=[dict(test_id="unit", path="test_one.py")]),
            dict(participant="worker-2", write_scope=["two.txt"]),
        ]), encoding="utf-8")
        self.engine = Images()

    def run_cli(self, *args):
        out, err = StringIO(), StringIO()
        real_run = subprocess.run

        def dispatch(argv, **kwargs):
            if argv and Path(str(argv[0])).stem.lower() == "docker":
                return self.engine(argv, **kwargs)
            return real_run(argv, **kwargs)

        with patch("subprocess.run", side_effect=dispatch), redirect_stdout(out), redirect_stderr(err):
            code = main(["--config", str(self.config), *map(str, args)])
        return code, out.getvalue(), err.getvalue()

    def prepare_with_dev_tests(self):
        return self.run_cli(
            "team", "prepare", "--task-id", "dev1", "--controller-id", "lead",
            "--repo", self.repo, "--task-file", self.task, "--controller-file", "main.txt",
            "--shared-file", "test_one.py", "--workers-file", self.workers, "--plan-file", self.plan,
        )

    def test_docker_not_installed_is_reported_immediately_on_all_three_commands(self):
        self.engine.faults = {"version": FileNotFoundError()}

        code, out, err = self.run_cli("isolation", "setup")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("尚未安裝 Docker", out)
        self.assertIn("dev_tests", out)

        code, _, err = self.run_cli("isolation", "check")
        self.assertEqual(code, 14)
        self.assertIn("backend_missing", err)
        self.assertIn("尚未安裝 Docker", err)
        self.assertIn("dev_tests", err)

        code, out, _ = self.prepare_with_dev_tests()
        self.assertEqual(code, 14)
        data = json.loads(out)
        self.assertIn("backend_missing", data["error"])
        self.assertIn("尚未安裝 Docker", data["error"])
        self.assertIn("dev_tests", data["error"])
        self.assertIn("isolation setup", data["next_step"])
        self.assertNotIn("team prepare --help", data["next_step"])

    def test_docker_not_running_is_distinguished_from_not_installed(self):
        self.engine.faults = {"version": 1}

        code, out, err = self.run_cli("isolation", "setup")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("尚未啟動", out)
        self.assertIn("打開 Docker Desktop", out)
        self.assertIn("dev_tests", out)

        code, _, err = self.run_cli("isolation", "check")
        self.assertEqual(code, 14)
        self.assertIn("backend_unavailable", err)
        self.assertIn("打開 Docker Desktop", err)
        self.assertIn("dev_tests", err)

        code, out, _ = self.prepare_with_dev_tests()
        self.assertEqual(code, 14)
        data = json.loads(out)
        self.assertIn("backend_unavailable", data["error"])
        self.assertIn("dev_tests", data["error"])
        self.assertIn("isolation check", data["next_step"])

    def test_docker_running_but_image_not_prepared(self):
        self.engine.faults = {}

        code, out, err = self.run_cli("isolation", "setup")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("dev_tests", out)
        self.assertIn("isolation setup --confirm-download", out)

        code, _, err = self.run_cli("isolation", "check")
        self.assertEqual(code, 14)
        self.assertIn("not_prepared", err)
        self.assertIn("isolation setup --confirm-download", err)
        self.assertIn("dev_tests", err)

        code, out, _ = self.prepare_with_dev_tests()
        self.assertEqual(code, 14)
        data = json.loads(out)
        self.assertIn("not_prepared", data["error"])
        self.assertIn("dev_tests", data["error"])
        self.assertIn("isolation setup --confirm-download", data["next_step"])


if __name__ == "__main__":
    unittest.main()
