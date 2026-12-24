"""A small project and the relay commands, shared by the relay tests. Everything is offline."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from mah import relay
from mah.cli import main
from mah.ledger import GrantLedger
from mah.run_manager import RunManager

REPO = Path(__file__).resolve().parents[2]
CHECK = b"""from pathlib import Path
import sys
sys.exit(0 if "VALUE = 2" in Path("src/app.py").read_text(encoding="utf-8") else 3)
"""
FILES = {"src/app.py": b"VALUE = 1\n", "src/util.py": b"def one():\n    return 1\n", "tests/check.py": CHECK,
         "docs/guide.md": b"# Guide\n", "README.md": b"demo\n", ".gitignore": b"build/\n*.log\n",
         "logo.bin": b"\x00\x01\x02", "CLAUDE.md": b"private notes\n"}
PLAN = [{"test_id": "unit", "argv": [sys.executable, "-B", "tests/check.py"]}]
FAKE_SECRET = "gh" + "p_" + "A" * 36


class RelayCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "project"
        self.home = self.root / "home"
        self.home.mkdir()
        self.config = self.home / "harness.local.toml"
        self.config.write_text("", encoding="utf-8")
        for name, raw in FILES.items():
            self.put(self.repo, name, raw)
        self.git("init", "-q")
        self.git("config", "core.autocrlf", "false")
        self.git("add", "-A")
        self.commit("base")
        self.task = self.root / "task.md"
        self.task.write_text("把 VALUE 改成 2，並新增說明。", encoding="utf-8")
        self.plan = self.root / "plan.json"
        self.plan.write_text(json.dumps(PLAN), encoding="utf-8")

    @staticmethod
    def put(root, name, raw):
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True, timeout=30).stdout

    def commit(self, message):
        self.git("-c", "user.name=Fixture", "-c", "user.email=test@example.com", "-c", "commit.gpgSign=false",
                 "-c", "core.hooksPath=" + os.devnull, "commit", "-qm", message)

    @property
    def state(self):
        return self.home / "state"

    @property
    def manager(self):
        return RunManager(GrantLedger(self.state / "ledger.sqlite3"))

    # ---- The command line, exactly as an AI uses it
    def argv(self, *args):
        return ["--config", str(self.config), "relay", *map(str, args)]

    def mah(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            found = main(self.argv(*args))
        self.assertEqual(found, code, out.getvalue() + err.getvalue())
        result = json.loads(out.getvalue())
        self.assertTrue(result["next_step"].startswith("python -B -m mah --config "), result["next_step"])
        self.assertNotIn("<", result["next_step"])
        self.assertNotIn("\n", result["next_step"])
        return result

    def begin(self, *extra, task="demo", scope=("--dir", "src", "--file", "docs/guide.md"), code=0):
        result = self.mah("start", "--repo", self.repo, "--task-id", task, "--task-file", self.task,
                          "--plan-file", self.plan, "--controller", "alpha", *scope, *extra, code=code)
        if code == 0:
            self.lease, self.copy = result["lease"], Path(result["workspace"])
        return result

    def take(self, turn, name="bravo", *, task="demo", code=0):
        result = self.mah("takeover", "--task-id", task, "--from-turn", turn, "--controller", name, code=code)
        if code == 0:
            self.lease, self.copy = result["lease"], Path(result["workspace"])
        return result

    def do(self, action, *extra, lease=None, task="demo", code=0):
        return self.mah(action, "--task-id", task, "--lease", lease or self.lease, *extra, code=code)

    def edit(self):
        self.put(self.copy, "src/app.py", b"VALUE = 2\n")
        self.put(self.copy, "src/new/extra.py", b"EXTRA = 1\nMORE = 2\n")

    def to_report(self):
        self.edit()
        self.do("verify")
        return self.do("report")

    def decide(self, action, report, *extra, ref="final:1", **options):
        return self.do(action, "--report-sha256", report["report_sha256"], "--decision-ref", ref,
                       "--reason", "作者回覆", *extra, **options)

    def snapshot(self, root=None):
        root = root or self.repo
        return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*"))
                if p.is_file() and ".git" not in p.relative_to(root).parts}

    def git_state(self):
        return self.git("rev-parse", "HEAD"), self.git("ls-files", "--stage")

    def view(self, task="demo"):
        return relay.journal.load(self.state / "ledger.sqlite3", task)
