"""A merge that loses an edit of the author is always noticed, and one that keeps them all is not stopped."""
import random
import unittest

from mah.relay_merge import BACK, MISSING, UNSURE, not_kept

START = b"""import auth

@auth.login
def a():
    return 1

def b():
    return 1

def c():
    return 3
"""
GUARDED = START.replace(b"def b", b"@auth.login\ndef b")


def text(*lines, end="\n"):
    return "".join(line + end for line in lines).encode()


class MergeCase(unittest.TestCase):
    def lost(self, *raws):
        return [(row["line"], row["what"]) for row in not_kept(*raws)]

    def kept(self, *raws):
        self.assertEqual(self.lost(*raws), [])


class LostTests(MergeCase):
    def test_a_line_that_exists_elsewhere_was_added_and_forgotten(self):
        row, = not_kept(START, GUARDED, START.replace(b"return 3", b"return 4"))
        self.assertEqual((row["line"], row["what"], row["side"], row["number"]), ("@auth.login", MISSING, "project", 7))
        self.assertEqual(row["near"], ("return 1", "def b():"))
        # At the wrong function it is not kept either.
        wrong = START.replace(b"def c", b"@auth.login\ndef c")
        self.assertIn(("@auth.login", MISSING), self.lost(START, GUARDED, wrong))

    def test_one_of_two_equal_lines_was_removed_and_is_still_there(self):
        start = text("a", "log()", "b", "c", "log()", "d", "e")
        project = text("a", "log()", "b", "c", "d", "e")
        row, = not_kept(start, project, start.replace(b"e\n", b"E\n"))
        self.assertEqual((row["line"], row["what"], row["side"], row["number"], row["copy"]), ("log()", BACK, "start", 5, 5))
        # Taking out the other one is not the same edit.
        self.assertIn("log()", str(self.lost(start, project, text("a", "b", "c", "log()", "d", "E"))))
        self.kept(start, project, project.replace(b"e\n", b"E\n"))

    def test_a_line_was_moved_and_is_still_at_the_old_place(self):
        start = text("setup()", "one", "two", "three", "four", "five")
        project = text("one", "two", "three", "setup()", "four", "five")
        found = not_kept(start, project, start.replace(b"five", b"FIVE"))
        self.assertEqual({(row["what"], row["number"]) for row in found}, {(MISSING, 4), (BACK, 1)})
        # In both places at once, or with everything in between changed as well.
        self.assertTrue(self.lost(start, project, text("setup()", "one", "two", "three", "setup()", "four", "FIVE")))
        self.assertTrue(self.lost(start, project, text("setup()", "1", "2", "3", "FOUR", "five")))
        self.kept(start, project, project.replace(b"five", b"FIVE"))
        self.kept(start, project, text("ONE", "two", "THREE", "setup()", "four", "five"))

    def test_plain_edits_and_indentation(self):
        self.assertEqual(self.lost(b"a\nb\n", b"a\nb\nc\n", b"a\nx\n"), [("c", MISSING)])
        self.assertEqual(self.lost(b"a\nb\n", b"a\n", b"a\nb\nx\n"), [("b", BACK)])
        self.assertEqual(self.lost(b"a\n", b"  a\n", b"a\nx\n"), [("  a", MISSING), ("a", BACK)])
        self.assertEqual(self.lost(b"a\n\n\nb\n", b"a\n\nb\n", b"a\n\n\nB\n")[0][0], "（空白行）")

    def test_the_other_side_rewrote_everything_around_it(self):
        start = text("x", "same", "y", "z")
        project = text("x", "same", "y", "same", "z")
        self.assertTrue(self.lost(start, project, text("X", "same", "Y", "Z")))
        # As many as the author has, but nothing shows where. One question is better than a guess.
        self.assertIn(("same", UNSURE), self.lost(start, project, text("X", "same", "same", "Y", "Z")))

    def test_line_endings_and_the_last_line(self):
        crlf = START.replace(b"\n", b"\r\n")
        self.assertEqual(self.lost(START, crlf, START.replace(b"return 3", b"return 4"))[0][0], "（換行格式）")
        self.kept(START, crlf, crlf.replace(b"return 3", b"return 4"))
        self.assertEqual(self.lost(b"a\nb", b"a\nb\n", b"A\nb"), [("（檔尾換行）", "你改過，合併後不一樣")])
        self.assertTrue(self.lost(b"a\nb\nc\n", b"a\r\nb\nc\n", b"a\nb\nC\n"))  # Only one line was converted.

    def test_new_file_on_both_sides(self):
        self.assertEqual(self.lost(None, b"c\nd\n", b"x\nd\n"), [("c", MISSING)])
        self.assertTrue(self.lost(None, b"a\nx\nb\nx\n", b"a\nx\nb\n"))


class KeptTests(MergeCase):
    def test_both_sides_changed_lines_next_to_each_other(self):
        self.kept(text("a", "b", "c", "d"), text("a", "B", "c", "d"), text("a", "B", "C", "d"))
        self.kept(text("a", "b", "c", "d"), text("a", "b", "C", "d"), text("a", "B", "C", "d"))
        self.kept(text("a", "b"), text("a", "mine", "b"), text("A", "mine", "B"))
        self.kept(text("a", "b", "c"), text("a", "c"), text("A", "C"))
        self.kept(START, GUARDED, GUARDED.replace(b"def b():", b"def b(x):"))
        self.kept(START, GUARDED, GUARDED.replace(b"def b", b"@cached\ndef b"))

    def test_two_new_functions_at_the_same_place(self):
        mine, theirs = b"\ndef m():\n    return 1\n", b"\ndef t():\n    return 1\n"
        for project, merged in ((theirs, theirs + mine), (theirs, mine + theirs), (mine, theirs + mine)):
            self.kept(START, START + project, START + merged)

    def test_crlf_and_a_missing_last_line_ending(self):
        def crlf(raw):
            return raw.replace(b"\n", b"\r\n")
        merged = GUARDED.replace(b"return 3", b"return 4")
        self.kept(crlf(START), crlf(GUARDED), crlf(merged))
        # Only the work itself changed the ending. The report already points that out for the whole file.
        self.kept(START, GUARDED, crlf(merged))
        self.kept(b"a\n", b"a\nc", b"a\nc\nx\n")
        self.kept(b"a\nb", b"a\nb\nc", b"A\nb\nc\n")
        self.kept(b"a\nb", b"A\nb", b"A\nb\nc\n")

    def test_new_file_on_both_sides(self):
        self.kept(None, b"import os\n\nA = 1\n", b"import os\n\nA = 1\n\nB = 2\n")
        self.kept(None, b"\nA = 1\n\n", b"\nB = 2\n\nA = 1\n\n")
        self.kept(None, b"A = 1\r\n", b"B = 2\r\nA = 1\r\n")
        self.kept(None, b"", b"B = 2\n")

    def test_a_repeated_line_between_two_other_changes(self):
        rows = ["0"] * 30
        project, merged = rows.copy(), rows.copy()
        project[15] = merged[15] = "5"
        merged[4], merged[25] = "1", "2"
        self.kept(text(*rows), text(*project), text(*merged))
        self.assertTrue(self.lost(text(*rows), text(*project), text(*merged[:15], "0", *merged[16:])))

    def test_random_merges(self):
        """Build both edits line by line, so it is known whether the author's are all there."""
        missed = blocked = 0
        for seed in range(60):
            pick = random.Random(seed)
            start = [pick.choice(("}", "", "return x")) if pick.random() < .4 else f"line {n}" for n in range(24)]
            # Far enough apart that the author's two edits cannot cancel each other out.
            early, late = pick.randrange(10), pick.randrange(14, 24)
            theirs = {early: [start[early], pick.choice(start[:8]) or "}"], late: [f"author {seed}"]}
            mine = {n: [f"work {n}"] for n in pick.sample([n for n in range(24) if n not in theirs], 3)}

            def build(*edits):
                return text(*(line for n in range(24) for line in next((e[n] for e in edits if n in e), [start[n]])))
            project, forgot = build(theirs), dict(list(theirs.items())[1:])
            blocked += bool(not_kept(text(*start), project, build(mine, theirs)))
            missed += not not_kept(text(*start), project, build(mine, forgot))
        self.assertEqual(missed, 0)
        self.assertLessEqual(blocked, 3)  # Only where equal lines leave no way to tell.


if __name__ == "__main__":
    unittest.main()
