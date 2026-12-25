"""The project, the copy or the state folder is not in its usual state. Taking over still works or says why not."""
import unittest

from test_settle import SettleCase


class InterruptedWritebackTests(SettleCase):
    def test_a_project_that_the_author_put_back_with_git_counts_as_undone(self):
        """The contents are what they were before, so there is nothing left for the author to do."""
        self.interrupt()
        self.git("checkout", "--", ".")
        self.assertEqual((self.repo / "src/app.py").read_bytes(), b"VALUE = 1\n")
        done = self.do("recover")
        self.assertEqual(done["state"], "寫回已撤回")
        self.assertNotIn("decision_steps", done)
        self.assertEqual(self.snapshot(), self.before)
        self.assertFalse((self.repo / "src/new").exists())
        self.do("verify")
        self.assertEqual(self.decide("apply", self.do("report"), ref="final:2")["state"], "已寫回")

    def test_the_author_put_back_only_one_of_the_files(self):
        self.stuck()
        self.git("checkout", "--", "src/app.py")
        shown = self.do("recover")  # Another file of the author is still in the new folder, and stays.
        self.assertEqual([row["path"] for row in shown["unfinished_writeback"]["files"]], [])
        self.assertEqual([row["path"] for row in shown["unfinished_writeback"]["folders"]], ["src/new/"])
        (self.repo / "src/new/mine.py").unlink()
        self.assertEqual(self.do("recover")["state"], "寫回已撤回")
        self.assertEqual(self.snapshot(), self.before)


if __name__ == "__main__":
    unittest.main()
