"""A file that cannot be read is explained in Chinese, with the option and the path as it was given."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mah import cli


class InputFileTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        (self.root / "home").mkdir()
        self.config = self.root / "home" / "harness.local.toml"
        self.config.write_text("", encoding="utf-8")
        self.good = self.root / "good.json"
        self.good.write_text("{}", encoding="utf-8")
        self.missing = self.root / "沒有 這個" / "x.md"

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--config", str(self.config), *map(str, args)])
        text = out.getvalue().strip()
        # The team and relay commands answer in JSON, where every backslash is written twice once.
        return code, json.loads(text)["error"] if text.startswith("{") else err.getvalue()

    def check(self, option, *args, bad=None, words="找不到"):
        bad = bad or self.missing
        code, text = self.run_cli(*(bad if arg is None else arg for arg in args))
        self.assertEqual(code, 2, text)
        self.assertIn(option, text)
        self.assertIn(str(bad), text)
        self.assertIn(words, text)
        for english in ("Errno", "WinError", "No such file", "codec", "Traceback"):
            self.assertNotIn(english, text)
        self.assertNotIn(str(bad).replace("\\", "\\\\"), text) if "\\" in str(bad) else None

    def test_every_option_that_reads_a_file(self):
        repo = ("--repo", self.root)
        lead = ("--task-id", "t", "--controller-id", "lead")
        good = self.good
        cases = {
            "relay task": ("--task-file", "relay", "start", *repo, "--task-id", "t", "--dir", ".", "--task-file", None,
                           "--plan-file", good),
            "relay plan": ("--plan-file", "relay", "start", *repo, "--task-id", "t", "--dir", ".", "--task-file", good,
                           "--plan-file", None),
            "joint task": ("--task-file", "joint", "prepare", *repo, "--task-id", "t", "--controller-file", "a",
                           "--worker-file", "b", "--plan-file", good, "--task-file", None),
            "joint plan": ("--plan-file", "joint", "prepare", *repo, "--task-id", "t", "--controller-file", "a",
                           "--worker-file", "b", "--task-file", good, "--plan-file", None),
            "team task": ("--task-file", "team", "prepare", *repo, *lead, "--controller-file", "a", "--plan-file", good,
                          "--workers-file", good, "--task-file", None),
            "team workers": ("--workers-file", "team", "prepare", *repo, *lead, "--controller-file", "a", "--plan-file",
                             good, "--task-file", good, "--workers-file", None),
            "team instructions": ("--instructions-file", "team", "dispatch", *lead, "--worker", "worker-1", "--round", "1",
                                  "--instructions-file", None),
            "team edits": ("--edits-file", "team", "dispatch", *lead, "--worker", "worker-1", "--round", "1",
                           "--edits-file", None),
            "team posts": ("--posts-file", "team", "dispatch", *lead, "--worker", "worker-1", "--round", "1",
                           "--posts-file", None),
            "team post": ("--body-file", "team", "post", *lead, "--request-id", "r", "--body-file", None),
            "team decide": ("--body-file", "team", "decide", *lead, "--decision-ref", "r", "--body-file", None),
            "team report": ("--self-tests-file", "team", "report", *lead, "--self-tests-file", None),
            "card": ("--file", "card", "create", "--file", None),
            "delegate": ("--task-file", "delegate", "prepare", *repo, "--scope-file", good, "--output",
                         self.root / "card.json", "--model", "m", "--effort", "e", "--task-key", "k", "--run-id", "claude-" + "0" * 32, "--task-file", None),
            "delegate scope": ("--scope-file", "delegate", "prepare", *repo, "--task-file", good, "--output",
                               self.root / "card.json", "--model", "m", "--effort", "e", "--task-key", "k", "--run-id",
                               "claude-" + "0" * 32, "--scope-file", None),
            "bundle check": ("--task-file", "bundle", "check", *repo, "--task-file", None),
        }
        nothing = {"mah.cli.claude_write_adapter": SimpleNamespace(max_task_bytes=10_000), "mah.cli.delegate_trigger_fields": {},
                   "mah.cli.require_unsandboxed_dispatch": None}
        for name, (option, *args) in cases.items():
            with self.subTest(name), patch.multiple(cli, **{key.split(".")[-1]: lambda *a, value=value, **k: value
                                                            for key, value in nothing.items()}):
                self.check(option, *args)

    def test_a_folder_an_unreadable_file_and_wrong_encoding(self):
        dispatch = ("team", "dispatch", "--task-id", "t", "--controller-id", "lead", "--worker", "worker-1", "--round", "1",
                    "--instructions-file")
        with patch.object(cli, "require_unsandboxed_dispatch"):
            self.check("--instructions-file", *dispatch, self.root, bad=self.root, words="是資料夾")
            with patch.object(Path, "read_bytes", side_effect=PermissionError(13, "denied", str(self.good))):
                self.check("--instructions-file", *dispatch, self.good, bad=self.good, words="沒有權限")
            binary = self.root / "big5.txt"
            binary.write_bytes("指示".encode("big5"))
            self.check("--instructions-file", *dispatch, binary, bad=binary, words="不是 UTF-8")

    def test_other_failures_keep_their_own_message(self):
        other = FileNotFoundError(2, "gone", str(self.root / "ledger"))
        args = cli.parser().parse_args(["bundle", "check", "--repo", ".", "--task-file", str(self.good)])
        self.assertIs(cli._input_error(other, args), other)
        plain = ValueError("x")
        self.assertIs(cli._input_error(plain, args), plain)


if __name__ == "__main__":
    unittest.main()
