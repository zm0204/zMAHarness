"""Regression checks for required --report-sha256 usage in --help and fixed participant docs."""
from contextlib import redirect_stdout
import io
from pathlib import Path
import unittest

from mah.cli import parser


REPO = Path(__file__).resolve().parents[2]


class CliHelpAndParticipantDocsTests(unittest.TestCase):
    def help_text(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit) as caught:
            parser().parse_args([*argv, "--help"])
        self.assertEqual(caught.exception.code, 0)
        return out.getvalue()

    def test_apply_help_marks_report_sha256_as_required(self):
        for group in ("team", "joint"):
            with self.subTest(group=group):
                text = self.help_text(group, "apply")
                usage = text.split("\n\n", 1)[0]
                self.assertIn("--report-sha256 REPORT_SHA256", usage)
                self.assertNotIn("[--report-sha256 REPORT_SHA256]", usage)

    def test_reject_help_keeps_report_sha256_optional(self):
        for group in ("team", "joint"):
            with self.subTest(group=group):
                text = self.help_text(group, "reject")
                usage = text.split("\n\n", 1)[0]
                self.assertIn("[--report-sha256 REPORT_SHA256]", usage)

    def test_team_prepare_help_and_guide_state_fixed_participant_names(self):
        help_text = self.help_text("team", "prepare")
        self.assertIn("worker-1", help_text)
        self.assertIn("worker-2", help_text)
        guide = (REPO / ".agents/skills/zmaharness/references/team.md").read_text(encoding="utf-8")
        self.assertIn("participant", guide)
        self.assertRegex(guide, r"participant.*固定.*worker-1.*worker-2|固定.*worker-1.*worker-2")


if __name__ == "__main__":
    unittest.main()
