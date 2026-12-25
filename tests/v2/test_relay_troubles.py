"""The project, the copy or the state folder is not in its usual state. Taking over still works or says why not."""
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from mah import relay, relay_copy
from relay_fixture import CHECK, RelayCase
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


class TestResultTests(RelayCase):
    """A program that the tests left running does not cost the result."""

    def test_a_result_is_recorded_before_anything_is_cleaned_up(self):
        started = self.root / "started"
        self.put(self.repo, "tests/check.py", CHECK.replace(b"import sys\n", (
            "import subprocess, sys\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'],\n"
            "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            f"open({str(started)!r}, 'a').write(str(child.pid) + '\\n')\n").encode()))
        self.git("add", "-A")
        self.commit("check")
        self.begin()
        self.edit()
        real = relay_copy.remove

        def remove(folder):
            if Path(folder).name == "copy" and os.name != "nt":  # Linux would simply delete it.
                raise PermissionError(13, "in use", str(folder))
            real(folder)
        try:
            with patch.object(relay_copy, "remove", side_effect=remove):
                tested = self.do("test")
            self.assertTrue(tested["last_test"]["passed"])
            self.assertTrue(list((self.copy.parent.parent / "tests").glob("*/copy")))
            self.assertTrue(self.take(1)["last_test"]["passed"])
        finally:
            for pid in started.read_text().split():
                os.kill(int(pid), 9)
        # Once the program is gone, the next test takes the leftover away.
        self.git("checkout", "-q", "HEAD~1", "--", "tests/check.py")
        self.commit("check again")
        self.do("rebase", "--reason", "go on")
        self.copy = relay._copy(self.manager, self.view())
        self.do("test")
        self.assertEqual(list((self.state / "relay/pair-demo/tests").glob("*/copy")), [])


if __name__ == "__main__":
    unittest.main()
