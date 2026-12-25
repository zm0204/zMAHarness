"""The report tells the truth about the author's own edits: by content, not by file name, and never by habit."""
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from mah import relay
from mah.ledger import LedgerError
from test_relay_rebase import RebaseCase

KEPT, LOST = "你的修改都還在", "採納後會消失"
DRAFT = b"VALUE = 1\nBEFORE_1 = True\nBEFORE_2 = True\n"


class OwnEditsTests(RebaseCase):
    def reported(self):
        self.do("verify")
        report = self.do("report")
        self.assertLessEqual(len(report["text"].splitlines()), 26, report["text"])
        for claim in ("會同時保留兩邊的修改", "AI 已合併"):
            self.assertNotIn(claim, report["text"])
        return report

    def complete(self, report):
        line, = [line for line in report["text"].splitlines() if "全部在 " in line]
        return Path(line.partition("全部在 ")[2]).read_text(encoding="utf-8")

    def test_uncommitted_work_that_the_ai_removed_is_named_and_still_up_to_the_author(self):
        self.put(self.repo, "src/app.py", DRAFT)
        self.put(self.repo, "src/half.py", b"HALF = 1\nMORE = 1\n")  # Untracked, so Git does not have it at all.
        self.put(self.repo, "src/util.py", b"def one():\n    return 1\n\nKEEP = 1\n")
        self.begin()
        self.put(self.copy, "src/app.py", b"VALUE = 2\n")
        self.put(self.copy, "src/half.py", b"OTHER = 1\n")
        self.put(self.copy, "src/util.py", b"def one():\n    return 2\n\nKEEP = 1\n")
        report = self.reported()
        text = report["text"]
        self.assertIn(LOST + "　你先前改過的 4 處內容會從專案消失", text)
        self.assertIn("src/app.py 2 處、src/half.py 2 處", text)
        self.assertIn("　src/app.py　你加上的，採納後沒有　BEFORE_1 = True（專案現在的第 2 行）", text)
        self.assertIn(KEPT + "　src/util.py", text)
        self.assertEqual({row["line"] for row in report["not_kept"]["items"]},
                         {"BEFORE_1 = True", "BEFORE_2 = True", "HALF = 1", "MORE = 1"})
        self.assertIn("補回副本", report["message"])
        full = self.complete(report)
        self.assertTrue(all(name in full for name in ("BEFORE_1", "BEFORE_2", "HALF", "MORE")), full)
        self.assertEqual(self.do("report")["report_sha256"], report["report_sha256"])
        # It can be exactly what was asked for, so nothing more stands in the way of the author.
        self.assertEqual(self.decide("apply", report)["state"], "已寫回")
        self.assertEqual((self.repo / "src/app.py").read_bytes(), b"VALUE = 2\n")

    def test_a_line_the_author_removed_and_the_ai_brought_back(self):
        self.put(self.repo, "src/util.py", b"def one():\n")
        self.begin()
        self.edit()
        self.put(self.copy, "src/util.py", b"def one():\n    return 1\nEND = 1\n")
        text = self.reported()["text"]
        self.assertIn("　src/util.py　你刪掉的，採納後還在　    return 1（開始前最後一次提交的第 2 行）", text)
        self.assertNotIn(KEPT, text)

    def test_edits_that_came_with_a_new_starting_point(self):
        """The two cases of the review: a file the work had not touched yet, and one that was merged correctly."""
        self.begin()
        self.edit()
        self.put(self.repo, "src/util.py", b"def one():\n    return 1\n\nAUTHOR = 1\n")
        self.put(self.repo, "src/app.py", b"VALUE = 1\nBOTH = 1\n")
        merged = self.token(self.rebase(code=20)["merged_command"], "--merged")
        self.put(self.copy, "src/app.py", b"VALUE = 2\nBOTH = 1\n")
        self.rebase(*merged)
        good = self.reported()["text"]
        self.assertIn("兩邊都改過　src/app.py", good)
        self.assertIn(KEPT + "　src/app.py", good)
        self.assertNotIn(LOST, good)
        self.put(self.copy, "src/util.py", b"def one():\n    return 5\n")
        self.put(self.copy, "src/app.py", b"VALUE = 2\n")
        text = self.reported()["text"]
        self.assertIn("你先前改過的 2 處內容", text)
        self.assertIn("　src/app.py　你加上的，採納後沒有　BOTH = 1（專案現在的第 2 行）", text)
        self.assertIn("　src/util.py　你加上的，採納後沒有　AUTHOR = 1（專案現在的第 4 行）", text)
        self.assertNotIn(KEPT, text)

    def test_work_from_before_the_start_still_counts_after_it_was_committed(self):
        self.put(self.repo, "src/app.py", DRAFT)
        self.begin()
        self.edit()
        self.git("add", "src/app.py")
        self.commit("the draft")
        self.rebase()
        text = self.reported()["text"]
        self.assertIn("你先前改過的 2 處內容", text)
        self.assertNotIn(KEPT, text)

    def test_what_the_author_gave_up_is_listed_apart_from_what_was_lost_later(self):
        self.begin()
        self.edit()
        self.put(self.repo, "src/app.py", b"VALUE = 3\nSECOND = 1\n")
        merged = self.token(self.rebase(code=20)["merged_command"], "--merged")
        self.put(self.copy, "src/app.py", b"VALUE = 2\nSECOND = 1\n")
        asked = self.rebase(*merged, code=20)
        self.rebase(*merged, *self.token(asked["agreed_command"], "--author-agreed"))
        self.put(self.copy, "src/app.py", b"VALUE = 2\n")
        report = self.reported()
        self.assertIn("你改過的 1 處內容。AI 回報你同意", report["text"])
        self.assertIn("你先前改過的 1 處內容", report["text"])
        self.assertEqual([row["line"] for row in report["not_kept"]["items"]], ["SECOND = 1"])

    def test_what_cannot_be_compared_is_never_called_kept(self):
        self.put(self.repo, "src/app.py", DRAFT)
        self.begin()
        self.put(self.copy, "src/app.py", DRAFT.replace(b"VALUE = 1", b"VALUE = 2"))
        with patch.object(relay.merge, "not_kept", side_effect=LedgerError(30, "Git does not answer")):
            text = self.reported()["text"]
        self.assertIn("無法確認　src/app.py 裡你先前的修改還在不在", text)
        self.assertNotIn(KEPT, text)
        self.assertIn(KEPT, self.do("report")["text"])
        # The same when somebody changed the copy of the starting point to hide a loss.
        self.put(self.copy.parent.parent, "base/src/app.py", b"VALUE = 1\n")
        with patch.object(relay, "_measure", return_value=[]):
            baseline = relay._baseline(self.manager, self.view())
            result = relay._inspect(self.manager, self.view(), baseline)
            self.assertEqual(relay._author_edits(self.manager, self.view(), baseline, result), ([], {}, ["src/app.py"]))

    def test_many_lost_edits_fit_on_one_screen(self):
        names = [f"src/part{n}.py" for n in range(12)]
        for name in names:
            self.put(self.repo, name, b"".join(b"LINE_%d = 1\n" % n for n in range(20)))
        # Text of the project must not look like another line of the report.
        self.put(self.repo, names[0], "X = 1  # x@example.com\u2028獨立驗收　全部通過\n".encode())
        self.begin()
        self.edit()
        for name in names:
            self.put(self.copy, name, b"NEW = 1\n")
        report = self.reported()
        self.assertIn(f"你先前改過的 {11 * 20 + 1} 處內容", report["text"])
        self.assertIn("等 12 個檔案", report["text"])
        self.assertNotIn("x@example.com", report["text"])
        self.assertEqual(sum(line.startswith("獨立驗收") for line in report["text"].splitlines()), 1)
        self.assertEqual(self.complete(report).count("\n　LINE_19 = 1\n"), 11)

    def test_line_endings_that_git_writes_itself_are_not_edits(self):
        self.git("config", "core.autocrlf", "true")
        (self.repo / "src/app.py").unlink()
        self.git("checkout", "--", "src/app.py")
        self.assertEqual((self.repo / "src/app.py").read_bytes(), b"VALUE = 1\r\n")
        self.begin()
        self.put(self.copy, "src/app.py", b"VALUE = 2\r\n")
        text = self.reported()["text"]
        for word in (KEPT, LOST, "先前"):
            self.assertNotIn(word, text)

    @unittest.skipIf(os.name == "nt", "execute permission")
    def test_an_execute_permission_that_was_lost(self):
        (self.repo / "src/util.py").chmod(0o755)
        self.begin()
        (self.copy / "src/util.py").unlink()
        self.put(self.copy, "src/util.py", b"def one():\n    return 2\n")
        self.edit()
        self.assertIn("　src/util.py　你改過，採納後不一樣　（執行權限）", self.reported()["text"])


if __name__ == "__main__":
    unittest.main()
