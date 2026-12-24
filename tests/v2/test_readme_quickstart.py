"""Regression checks for Item 7: joint --controller-id alias, README quickstart walkthrough, docs split, and sync."""
from contextlib import chdir, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mah.cli import main, parser

REPO = Path(__file__).resolve().parents[2]


class JointControllerIdAliasTests(unittest.TestCase):
    def test_joint_accepts_both_controller_and_controller_id(self):
        cli = parser()
        for flag in ("--controller", "--controller-id"):
            with self.subTest(flag=flag):
                parsed = cli.parse_args(["joint", "takeover", "--task-id", "demo", flag, "bravo"])
                self.assertEqual(parsed.controller, "bravo")
                parsed2 = cli.parse_args(["joint", "status", "--task-id", "demo", flag, "bravo", "--lease", "1.abc"])
                self.assertEqual(parsed2.controller, "bravo")
                parsed3 = cli.parse_args(["joint", "handoff", "--task-id", "demo", flag, "alpha",
                                          "--to", "bravo", "--operation-id", "op1"])
                self.assertEqual(parsed3.controller, "alpha")


class DocsStructureAndQuickstartTests(unittest.TestCase):
    def test_readme_zh_en_and_docs_structure_and_deduplication(self):
        zh = (REPO / "README.md").read_text(encoding="utf-8")
        en = (REPO / "README.en.md").read_text(encoding="utf-8")
        ops = (REPO / "docs/OPERATIONS_AND_LIMITS.md").read_text(encoding="utf-8")
        skill = (REPO / ".agents/skills/zmaharness/SKILL.md").read_text(encoding="utf-8")

        # Required concise sections in Chinese README
        for heading in ("## 第一次使用", "## 日常流程", "## 常見問題", "## 移除"):
            self.assertIn(heading, zh)
        self.assertIn("harness.local.example.toml", zh)
        self.assertIn("python -B -m mah where", zh)
        self.assertIn("-Offline", zh)
        self.assertIn("docs/OPERATIONS_AND_LIMITS.md", zh)

        # Outdated claims removed from both READMEs
        self.assertNotIn("只做唯讀分析", zh)
        self.assertNotIn("`agy-print` 和對話核准（`codex_prompt`）預設啟用", zh)
        self.assertNotIn("performs read-only analysis only", en)
        self.assertNotIn("T4 (high controller quota usage) remains disabled", en)
        self.assertNotIn("the two `zmaharness` Skill directories", en)
        self.assertIn("harness.local.example.toml", en)
        self.assertIn("python -B -m mah where", en)
        self.assertIn("-Offline", en)
        self.assertIn("docs/OPERATIONS_AND_LIMITS.md", en)

        # Internal low-level byte/line specs moved out of README into docs/OPERATIONS_AND_LIMITS.md
        for marker in ("retained-*.json", "64 行", "64 KiB", "1 KiB", "controller_changes",
                       "routing_cache.json", "modelUsage", "duration_seconds", "worktree_contains_link",
                       "start_round", "--acceptance-only-file"):
            self.assertIn(marker, ops)
        self.assertNotIn("retained-*.json", zh)
        self.assertNotIn("64 KiB", zh)

        # SKILL.md no longer embeds the 10-row team message JSON table
        self.assertEqual(len(re.findall(r'`(\{"kind":.*?\})`', skill)), 0)
        self.assertIn("references/team.md", skill)

    def test_readme_quickstart_offline_walkthrough_produces_first_report(self):
        for filename, marker in (("README.md", "### 共同開發的離線範例"), ("README.en.md", "### Joint development walkthrough")):
            with self.subTest(doc=filename):
                text = (REPO / filename).read_text(encoding="utf-8")
                section = text.split(marker, 1)[1].split("\n## ", 1)[0]
                self._run_walkthrough(section)

    def _run_walkthrough(self, section):
        commands = re.findall(r"^python -B -m mah (.+)$", section, re.M)
        self.assertGreaterEqual(len(commands), 8, "Quickstart walkthrough should list the full offline command sequence")

        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            home = root / "mah-home"
            home.mkdir()
            (home / "harness.local.toml").write_bytes((REPO / "harness.local.example.toml").read_bytes())

            repo = root / "demo-repo"
            repo.mkdir()
            (repo / "app.py").write_text("from helper import greet\n\ndef main():\n    return greet('world')\n",
                                         encoding="utf-8")
            (repo / "helper.py").write_text("def greet(name):\n    return f'hi {name}'\n", encoding="utf-8")
            (repo / "test_demo.py").write_text(
                "import unittest\nfrom app import main\n\nclass T(unittest.TestCase):\n"
                "    def test_main(self):\n        self.assertEqual(main(), 'HELLO world!')\n",
                encoding="utf-8",
            )
            for args in (
                ["init", "-q"],
                ["config", "core.autocrlf", "false"],
                ["add", "."],
                ["-c", "user.name=Demo", "-c", "user.email=demo@example.com",
                 "-c", "commit.gpgSign=false", "-c", "core.hooksPath=disabled", "commit", "-qm", "init"],
            ):
                subprocess.run(["git", "-C", repo, *args], check=True, timeout=20)

            # Extract the documented input files from the walkthrough section
            for name, content in re.findall(r"^`([\w.-]+)`\n\n```(?:markdown|json)\n(.*?)\n```$", section, re.M | re.S):
                (root / name).write_bytes(content.encode("utf-8"))

            if os.name == "posix":
                (root / "python").symlink_to(sys.executable)

            env_patch = {"ZMAHARNESS_HOME": str(home)}
            if os.name == "posix":
                env_patch["PATH"] = str(root) + os.pathsep + os.environ["PATH"]

            ids = {}
            report_result = None
            with patch.dict(os.environ, env_patch), chdir(root):
                for line in commands:
                    argv = [ids.get(tok, tok) for tok in shlex.split(line)]
                    out, err = io.StringIO(), io.StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        code = main(argv)
                    self.assertEqual(code, 0, (argv, out.getvalue(), err.getvalue()))
                    data = json.loads(out.getvalue())
                    if argv[:2] == ["joint", "prepare"]:
                        ids["<card_id>"] = data["card_id"]
                        ids["<card_sha256>"] = data["card_sha256"]
                        ctrl_app = Path(data["controller_workspace"]) / "app.py"
                        ctrl_app.write_text(
                            "from helper import greet\n\ndef main():\n    return greet('world') + '!'\n",
                            encoding="utf-8",
                        )
                    elif argv[:2] == ["joint", "report"]:
                        report_result = data
                        ids["<report_sha256>"] = data["report_sha256"]

            self.assertIsNotNone(report_result)
            self.assertIn("report_sha256", report_result)
            self.assertIn("text", report_result)
            self.assertEqual(report_result["blockers"], [])


if __name__ == "__main__":
    unittest.main()
