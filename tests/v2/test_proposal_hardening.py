"""Regression tests for proposal Workers with offline fixtures."""
import unittest

from mah import proposal
from test_proposal_flows import edit


class ByteTests(unittest.TestCase):
    def test_delete_cannot_strip_outside_match(self):
        plan, bad = proposal.plan_edits([edit("a", ("b", ""))], {"a": b"a\r\n\r\n\r\nb"}, {"a"})
        self.assertEqual(plan, {})
        self.assertIn("檔尾", bad[0]["problem"])

    def test_context_and_bom(self):
        for raw, old, new, want in [
                (b"a\r\nb\nc\r\nd", "a\nb\nc", "A\nb\nC", b"A\r\nb\nC\r\nd"),
                (b"a\r\nb\nc\r\nd", "a\nb\nc\nd", "A\nb\nd", b"A\r\nb\nd"),
                ("\ufeff甲\r\n中\r\n乙".encode(), "中", "文", "\ufeff甲\r\n文\r\n乙".encode()),
                (b"a\r\nb\nc\r\nd", "a\nb\nc", "A\nextra\nb\nC", b"A\r\nextra\r\nb\nC\r\nd")]:
            with self.subTest(raw=raw):
                self.assertEqual(proposal.plan_edits([edit("a", (old, new))], {"a": raw}, {"a"}),
                                 ({"a": want}, []))
