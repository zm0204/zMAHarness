"""Only the author sees line pointers. Never echo matching content."""
import unittest
from unittest.mock import patch

from mah import team_plan
import test_team_private


class VisibleOverlapTests(unittest.TestCase):
    def test_card_warns_without_an_extra_block_or_hash_change(self):
        case = test_team_private.PrivateAcceptanceTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.content = "a = 1\nb = 2\nassert CANARY == a + b\n"
        (case.repo / "one.txt").write_text("# reference\n" + case.content, encoding="utf-8")
        first = case.prepare()
        warning, = first["warnings"]
        self.assertIn("one.txt 第 2–4 行", warning)
        self.assertIn("hidden_oracle.py 第 1–3 行", warning)
        self.assertNotIn("CANARY", warning)
        self.assertEqual(first["card_sha256"], case.prepare()["card_sha256"])

    def test_ignore_trivia_and_require_consecutive_matching_lines(self):
        team = dict(task="task", workers=[], acceptance_only=["private.py"])
        private = {"private.py": b"one\n(\n\ntwo\n)\nthree\n"}
        for raw, warn in ((b"one\ntwo\nthree", True), (b"one\n(\n\ntwo\n)", False),
                          (b"one\ntwo\nfour\nthree", False)):
            with patch.object(team_plan, "_approved_files", return_value=(private, {"visible.py": raw})):
                self.assertEqual(bool(team_plan.check_private(team, None)), warn)
