"""The project, the copy or the state folder is not in its usual state. Taking over still works or says why not."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from mah import relay, relay_copy
from relay_fixture import CHECK, FAKE_SECRET, RelayCase
from test_relay_rebase import RebaseCase
from test_settle import SettleCase

UTIL = b"import os\nimport sys\n\n\ndef one():\n    return 1\n\n\ndef two():\n    return 2\n"


class ProjectTroubleTests(RelayCase):
    """Only acceptance and the writeback need the project itself."""

    def merge_conflict(self):
        self.git("checkout", "-q", "-b", "other")
        self.put(self.repo, "docs/guide.md", b"# Other\n")
        self.git("add", "docs/guide.md")
        self.commit("other")
        self.git("checkout", "-q", "-")
        self.put(self.repo, "docs/guide.md", b"# Mine\n")
        self.git("add", "docs/guide.md")
        self.commit("mine")
        merge = subprocess.run(["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "merge",
                                "other"], capture_output=True)
        self.assertEqual(merge.returncode, 1, merge.stdout)

    def works(self, words):
        """Taking over, looking, noting and testing. What needs the project stops and names the reason."""
        taken = self.take(self.view().turn)
        self.assertIn(words, taken["message"])
        self.assertIn(words, taken["project_problem"])
        self.assertTrue(taken["lease"])
        self.assertEqual({row["path"] for row in taken["changes"]["items"]}, {"src/app.py", "src/new/extra.py"})
        self.assertEqual(taken["problems"], [])
        self.assertIn(" relay test ", taken["next_step"])
        self.assertTrue(self.do("test")["last_test"]["passed"])
        for shown in (self.do("status"), self.mah("status", "--task-id", "demo"), self.do("note", "--todo", "x")):
            self.assertIn(words, shown["message"])
        for action, extra in (("verify", ()), ("rebase", ("--reason", "go on"))):
            refused = self.do(action, *extra, code=20)
            self.assertIn(words, refused["error"])
            self.assertIn(" relay status ", refused["next_step"])

    def test_a_merge_with_open_conflicts(self):
        self.begin()
        self.edit()
        self.merge_conflict()
        self.works("還有沒解完的合併衝突")
        # The ignore rules still count: generated files stay behind as always.
        self.put(self.copy, "run.log", b"generated\n")
        self.assertEqual(self.take(2)["not_carried_over"]["items"], ["run.log"])
        self.put(self.copy, "outside.txt", b"x\n")  # What is wrong with the copy itself is not hidden by it.
        self.assertIn("outside.txt 不在可以改的範圍", self.do("status")["message"])
        (self.copy / "outside.txt").unlink()
        self.git("merge", "--abort")
        self.do("rebase", "--reason", "go on")
        self.do("verify")
        self.assertEqual(self.decide("apply", self.do("report"))["state"], "已寫回")

    def test_a_sparse_checkout(self):
        self.begin()
        self.edit()
        self.git("config", "core.sparseCheckout", "true")
        self.works("sparse checkout")

    def test_an_intended_addition(self):
        self.begin()
        self.edit()
        self.put(self.repo, "docs/later.md", b"later\n")
        self.git("add", "-N", "docs/later.md")
        self.works("git add -N")

    def test_a_damaged_git_index(self):
        self.begin()
        self.edit()
        index = self.repo / ".git" / "index"
        good = index.read_bytes()
        index.write_bytes(b"not an index")
        self.works("現在不能核對專案")
        self.assertEqual((self.copy / "src/new/extra.py").read_bytes(), b"EXTRA = 1\nMORE = 2\n")
        index.write_bytes(good)
        self.do("verify")

    def test_a_project_folder_that_is_away_or_replaced(self):
        self.begin()
        self.edit()
        away = self.repo.with_name("away")
        self.repo.rename(away)
        self.works("找不到原本的專案")
        # Without the project nobody knows its ignore rules, so what may be work comes along.
        self.put(self.copy, "src/result.log", b"maybe work\n")
        self.put(self.copy, "run.log", b"generated\n")
        taken = self.take(2)
        self.assertEqual(taken["not_carried_over"]["items"], ["run.log"])
        self.assertIn("分不出是不是自動產生的檔案", taken["message"])
        self.assertEqual((self.copy / "src/result.log").read_bytes(), b"maybe work\n")
        self.repo.mkdir()
        self.assertIn("已經換成另一個資料夾", self.do("status")["message"])
        self.repo.rmdir()
        away.rename(self.repo)
        self.assertNotIn("project_problem", self.do("status"))
        self.do("verify")
        self.assertEqual(self.decide("apply", self.do("report"))["state"], "已寫回")


class InterruptedWritebackTests(SettleCase):
    def test_undoing_is_reported_as_done_while_the_project_is_in_trouble(self):
        """The files were put back, so the answer must not be an error."""
        self.interrupt()
        self.put(self.repo, "docs/later.md", b"later\n")
        self.git("add", "-N", "docs/later.md")
        done = self.do("recover")
        self.assertEqual(done["state"], "寫回已撤回")
        self.assertIn("git add -N", done["message"])
        self.assertEqual(self.snapshot(), self.before | {"docs/later.md": b"later\n"})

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


class CarryTests(RebaseCase):
    """Work never disappears between two copies without a word."""

    def locked(self, path):
        """Nobody can read the file, as when another program holds it for itself."""
        if os.name != "nt":
            path.chmod(0)
            return lambda: path.chmod(0o644)
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                       wintypes.DWORD, wintypes.HANDLE)
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
        self.assertNotEqual(handle, wintypes.HANDLE(-1).value)
        return lambda: kernel.CloseHandle(handle)

    def test_a_file_that_cannot_be_read_stops_the_takeover_and_the_new_start(self):
        self.begin()
        self.edit()
        self.put(self.copy, "src/util.py", b"def one():\n    return 11\n")
        self.put(self.repo, "docs/guide.md", b"# New\n")
        for name in ("src/util.py", "src/new/extra.py"):  # A changed file and a new one.
            with self.subTest(name=name):
                release = self.locked(self.copy / name)
                try:
                    stopped = self.take(1, code=20)
                    again = self.do("rebase", "--reason", "go on", code=20)
                finally:
                    release()
                for result in (stopped, again):
                    self.assertIn(name, result["error"])
                    self.assertIn("讀不到", result["error"])
                    self.assertIn("再執行一次", result["error"])
                self.assertIn(" relay takeover --task-id demo --from-turn 1", stopped["next_step"])
                self.assertEqual((self.view().turn, self.view().number), (1, 1))
                self.assertEqual([p.name for p in self.copy.parent.iterdir()], ["turn-1"])
        self.take(1)
        self.assertEqual((self.copy / "src/util.py").read_bytes(), b"def one():\n    return 11\n")

    def test_every_file_left_behind_is_named_with_its_reason_and_its_place(self):
        self.begin()
        self.edit()
        old = self.copy
        for number in range(relay_copy.IGNORED_FILES):
            self.put(old, f"src/a{number:03}.log", b"x\n")
        self.put(old, "src/result.log", b"the result\n")
        self.put(old, "other.log", b"x\n")
        taken = self.take(1)
        left = taken["not_carried_over"]
        self.assertEqual(len(left["items"]) + left["omitted"], relay_copy.IGNORED_FILES + 2)
        self.assertEqual(left["from"], str(old))
        self.assertIn(str(old), taken["message"])
        self.assertIn(f"{relay_copy.IGNORED_FILES + 1} 個", taken["message"])
        self.assertIn(".gitignore", taken["message"])
        full = Path(left["complete_list"]).read_text(encoding="utf-8")
        for name in ("src/result.log", "src/a199.log", "other.log"):
            self.assertIn(name, full)
        # The next one can still find out, even when the answer of the takeover was never seen.
        self.assertEqual(self.do("status")["not_carried_over"]["from"], str(old))

    def test_a_normal_takeover_says_nothing_about_it(self):
        self.begin()
        self.edit()
        self.put(self.copy, "src/__pycache__/app.pyc", b"\x00")
        taken = self.take(1)
        self.assertNotIn("not_carried_over", taken)
        self.assertNotIn("沒有帶", taken["message"])


class RenameTests(RebaseCase):
    """The author renamed a file that the work had changed."""

    def renamed(self, name, *, change=lambda raw: raw, commit=True):
        self.put(self.repo, "src/util.py", UTIL)
        self.git("add", "-A")
        self.commit("util")
        self.begin()
        self.edit()
        self.work = UTIL.replace(b"return 2", b"return 22")
        self.put(self.copy, "src/util.py", self.work)
        if commit:
            self.git("mv", "src/util.py", name)
        else:
            (self.repo / "src/util.py").rename(self.repo / name)
        now = change(UTIL)
        self.put(self.repo, name, now)
        if commit:
            self.git("add", "-A")
            self.commit("rename")
        stopped = self.rebase(code=20)
        row, = stopped["conflicts"]
        self.assertEqual(row["path"], "src/util.py")
        self.assertIn(name, row["project"])
        self.assertIn("改名", row["project"])
        self.assertIn(name, row["do"])
        self.assertIn("搬", row["do"])
        self.assertEqual(Path(row["project_file"]).read_bytes(), now)
        return self.token(stopped["merged_command"], "--merged"), now

    def moved_over(self, name, merged, now):
        """What the AI does when it follows the text. Then nothing is lost and nobody is asked for nothing."""
        (self.copy / "src/util.py").unlink()
        self.put(self.copy, name, now.replace(b"return 2", b"return 22"))
        self.rebase(*merged)
        self.assertEqual((self.copy / name).read_bytes(), now.replace(b"return 2", b"return 22"))
        text = self.finish()
        self.assertIn(f"修改 {name}　+1 −1", text)
        self.assertNotIn("採納後會消失", text)
        self.assertEqual((self.repo / name).read_bytes(), now.replace(b"return 2", b"return 22"))

    def test_the_same_content_under_a_new_name(self):
        merged, now = self.renamed("src/helper.py")
        self.assertIn("agreed_command", self.rebase(*merged, code=20))  # The old name is still in the copy.
        self.moved_over("src/helper.py", merged, now)

    def test_renamed_and_changed_and_not_committed(self):
        merged, now = self.renamed("src/helper.py", change=lambda raw: raw + b"\n\ndef three():\n    return 3\n",
                                   commit=False)
        # Leaving out what the author added is still noticed.
        (self.copy / "src/util.py").unlink()
        self.put(self.copy, "src/helper.py", self.work)
        lines = [row["line"].strip() for row in self.rebase(*merged, code=20)["not_kept"]]
        self.assertIn("def three():", lines)
        self.assertNotIn("return 2", lines)
        (self.copy / "src/util.py").write_bytes(self.work)
        self.moved_over("src/helper.py", merged, now)

    def test_only_the_case_changed(self):
        merged, now = self.renamed("src/Util.py")
        self.moved_over("src/Util.py", merged, now)

    def test_an_unrelated_new_file_is_no_new_name(self):
        self.begin()
        self.edit()
        self.put(self.copy, "src/util.py", b"def one():\n    return 11\n")
        (self.repo / "src/util.py").unlink()
        self.put(self.repo, "src/different.py", b"class Different:\n    pass\n")
        row, = self.rebase(code=20)["conflicts"]
        self.assertEqual(row["project"], "刪掉了這個檔案")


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


class SecretTests(RelayCase):
    """The same rule as for notes, wherever text is kept and shown again."""

    def test_a_plan_with_a_secret_is_refused_before_anything_starts(self):
        for test in (dict(test_id="unit", argv=[sys.executable, "-B", "tests/check.py", FAKE_SECRET]),
                     dict(test_id="unit", argv=[sys.executable, "-B", "tests/check.py", "api_key='" + "x" * 24 + "'"])):
            self.plan.write_text(json.dumps([test]), encoding="utf-8")
            refused = self.begin(code=2)
            self.assertIn("驗收計畫看起來含有密碼或金鑰", refused["error"])
            self.assertNotIn(test["argv"][-1], json.dumps(refused))
        self.assertEqual(self.mah("list")["tasks"], [])

    def test_a_reason_with_a_secret_is_never_recorded(self):
        self.begin()
        report, before = self.to_report(), self.snapshot()
        for action in ("apply", "reject"):
            for given in (dict(reason=f"ok {FAKE_SECRET}", ref="final:1"), dict(reason="ok", ref="final:" + FAKE_SECRET)):
                with self.subTest(action=action, **given):
                    refused = self.do(action, "--report-sha256", report["report_sha256"], "--decision-ref", given["ref"],
                                      "--reason", given["reason"], code=2)
                    self.assertIn("看起來含有密碼或金鑰，沒有記下", refused["error"])
                    self.assertNotIn(FAKE_SECRET, json.dumps(refused))
        self.assertEqual(self.do("status")["state"], "等作者決定")
        self.assertEqual(self.snapshot(), before)
        self.assertNotIn(FAKE_SECRET.encode(), (self.state / "ledger.sqlite3").read_bytes())
        self.assertEqual(self.decide("apply", report)["state"], "已寫回")


class SettleSecretTests(SettleCase):
    def test_the_answer_that_ends_a_writeback(self):
        shown = self.stuck()
        for extra in (("--reason", f"ok {FAKE_SECRET}"), ("--decision-ref", "final:" + FAKE_SECRET)):
            refused = self.answer(shown, *extra, code=2)
            self.assertIn("看起來含有密碼或金鑰，沒有記下", refused["error"])
        self.assertEqual(self.do("status")["state"], "寫回中斷")


class LostLedgerTests(RelayCase):
    """The ledger is gone or was restored from an older backup."""

    def test_an_existing_folder_with_the_same_name_is_kept_and_named(self):
        self.begin()
        self.edit()
        work = self.snapshot(self.state / "relay" / "pair-demo")
        (self.state / "ledger.sqlite3").unlink()
        started = self.begin()
        kept = Path(started["kept_folder"])
        self.assertIn(str(kept), started["message"])
        self.assertEqual(self.snapshot(kept), work)
        self.assertEqual((kept / "copies/turn-1/src/app.py").read_bytes(), b"VALUE = 2\n")
        self.assertEqual((self.copy / "src/app.py").read_bytes(), b"VALUE = 1\n")
        # Twice is not a problem either, and the usual start has nothing to say.
        (self.state / "ledger.sqlite3").unlink()
        self.assertNotEqual(self.begin()["kept_folder"], str(kept))
        self.assertEqual(self.snapshot(kept), work)
        self.assertNotIn("kept_folder", self.begin(task="other"))


if __name__ == "__main__":
    unittest.main()
