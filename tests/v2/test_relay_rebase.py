"""The author keeps working in the project. A relay moves to the new content and nobody's edits get lost."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

from mah import relay, relay_copy, relay_ledger
from relay_fixture import CHECK, RelayCase
from test_relay_interrupt import InterruptCase

GO = ("--reason", "作者回覆繼續")
AUTHOR = b"VALUE = 1\nAUTHOR = 1\n"
BOTH = b"VALUE = 2\nAUTHOR = 1\n"


class RebaseCase(RelayCase):
    def rebase(self, *extra, code=0):
        before = self.snapshot(), self.git_state()
        result = self.do("rebase", *GO, *extra, code=code)
        self.assertEqual((self.snapshot(), self.git_state()), before)  # The project is only ever read.
        if code == 0:
            self.copy = relay._copy(self.manager, self.view())
            self.assertEqual(result["workspace"], str(self.copy))
        return result

    def finish(self):
        """Accept again, let the author adopt it, and return the report. Only the reported files may change."""
        before = self.snapshot()
        self.do("verify")
        report = self.do("report")
        self.decide("apply", report, ref="final:new")
        after = self.snapshot()
        changed = {row["path"] for row in self.view().submitted["changes"]}
        self.assertEqual({name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}, changed)
        return report["text"]

    def token(self, command, name):
        words = command.split()
        return name, words[words.index(name) + 1]


class RebaseTests(RebaseCase):
    def test_unrelated_edits_additions_and_deletions_are_taken_and_the_work_is_kept(self):
        self.begin()
        self.edit()
        self.do("note", "--todo", "補文件")
        self.do("verify")
        old_report, old_run = self.do("report"), self.view().submitted["run_id"]
        self.put(self.repo, "src/util.py", b"def one():\n    return 1  # author\n")
        self.put(self.repo, "src/later.py", b"LATER = 1\n")
        self.put(self.repo, "notes.txt", b"private draft\n")
        (self.repo / "README.md").unlink()
        stopped = self.decide("apply", old_report, code=20)
        self.assertIn("作者說要繼續時", stopped["error"])
        self.assertIn(" relay rebase ", stopped["rebase_command"])
        # The line that is safe to paste never starts it. Only the author's word does.
        self.assertIn(" relay status ", stopped["next_step"])
        self.assertIn(" relay rebase ", self.do("status")["rebase_command"])
        old_copy, kept = self.copy, self.snapshot(self.copy)

        moved = self.rebase()
        self.assertEqual({(row["path"], row["change"]) for row in moved["from_project"]["items"]},
                         {("src/util.py", "修改"), ("src/later.py", "新增"), ("README.md", "刪除")})
        self.assertIn(" relay test ", moved["next_step"])
        self.assertIsNone(moved["last_test"])
        self.assertEqual(moved["notes"]["todo"], ["補文件"])
        self.assertEqual({row["path"] for row in moved["changes"]["items"]}, {"src/app.py", "src/new/extra.py"})
        self.assertEqual(self.snapshot(old_copy), kept)
        found = self.snapshot(self.copy)
        self.assertEqual(found["src/util.py"], b"def one():\n    return 1  # author\n")
        self.assertEqual((found["src/app.py"], found["src/later.py"]), (b"VALUE = 2\n", b"LATER = 1\n"))
        self.assertNotIn("README.md", found)

        # The old acceptance and its report are gone for good, in the relay and in the delivery record.
        self.do("report", code=10)
        self.assertIn("還沒有通過獨立驗收", self.decide("apply", old_report, code=10)["error"])
        self.assertEqual(relay.DeliveryService(self.manager).result(old_run)["delivery"]["validity"], "invalid")
        text = self.finish()
        self.assertIn("新的起點　開始後專案有變動（3 個檔案）", text)
        self.assertIn("換起點時已有　", text)
        self.assertNotIn("兩邊都改過", text)
        self.assertNotIn("驗收用的檔案", text)
        self.assertEqual((self.repo / "src/util.py").read_bytes(), b"def one():\n    return 1  # author\n")
        self.assertEqual((self.repo / "notes.txt").read_bytes(), b"private draft\n")
        self.assertFalse((self.repo / "README.md").exists())

    def test_unrelated_commit_and_a_staged_file(self):
        self.begin()
        self.edit()
        self.git("-c", "user.name=Fixture", "-c", "user.email=test@example.com", "-c", "commit.gpgSign=false",
                 "commit", "-q", "--allow-empty", "-m", "other")
        self.assertEqual(self.rebase()["from_project"]["items"], [])
        self.put(self.repo, "docs/other.md", b"other\n")
        self.git("add", "docs/other.md")
        self.assertIn("Git 索引", self.do("status")["message"])
        self.assertIn("第 3 個", self.rebase()["starting_point"])
        self.assertIn("新的起點　開始後專案有變動（1 個檔案）", self.finish())

    def test_nothing_to_do_when_the_project_is_the_same(self):
        self.begin()
        self.edit()
        self.do("test")
        self.assertIn("不需要換", self.rebase(code=10)["error"])
        self.assertTrue(self.do("status")["last_test"]["current"])
        self.assertEqual(self.view().number, 1)

    def test_same_file_is_never_merged_alone_and_goes_on_after_both_sides_are_in(self):
        self.begin()
        self.edit()
        self.put(self.repo, "src/app.py", AUTHOR)
        kept = self.snapshot(self.copy)
        stopped = self.rebase(code=20)
        self.assertIn("沒有自動合併", stopped["error"])
        row, = stopped["conflicts"]
        self.assertEqual((row["path"], row["project"]), ("src/app.py", "改過這個檔案"))
        self.assertEqual(Path(row["project_file"]).read_bytes(), AUTHOR)
        self.assertEqual(Path(row["start_file"]).read_bytes(), b"VALUE = 1\n")
        self.assertNotIn("merged", stopped["next_step"])
        self.assertEqual((self.view().number, self.snapshot(self.copy)), (1, kept))
        merged = self.token(stopped["merged_command"], "--merged")

        # Confirming without putting the author's line in names that line and stops.
        early = self.rebase(*merged, code=20)
        self.assertEqual(early["not_kept"], [dict(
            path="src/app.py", line="AUTHOR = 1", what="你加上的，合併後沒有",
            where="換起點時專案的第 2 行，在「VALUE = 1」和檔案的開頭或結尾之間")])
        self.assertEqual(self.view().number, 1)
        self.put(self.copy, "src/app.py", BOTH)
        # An edit that the author made after the list was shown makes the confirmation useless.
        self.put(self.repo, "src/app.py", AUTHOR + b"MORE = 1\n")
        late = self.rebase(*merged, code=20)
        self.assertIn("又有變動", late["error"])
        self.put(self.copy, "src/app.py", BOTH + b"MORE = 1\n")
        self.rebase(*self.token(late["merged_command"], "--merged"))
        text = self.finish()
        self.assertIn("修改 src/app.py　+1 −1", text)
        self.assertIn("兩邊都改過　src/app.py", text)
        self.assertIn("你的修改都還在　src/app.py", text)
        self.assertEqual((self.repo / "src/app.py").read_bytes(), BOTH + b"MORE = 1\n")

    def test_only_the_author_can_give_up_an_edit_and_the_report_says_so(self):
        self.begin()
        self.edit()
        self.put(self.repo, "src/app.py", b"VALUE = 3\n")
        merged = self.token(self.rebase(code=20)["merged_command"], "--merged")
        asked = self.rebase(*merged, code=20)
        self.assertEqual([row["line"] for row in asked["not_kept"]], ["VALUE = 3"])
        self.rebase(*merged, "--author-agreed", "0" * 64, code=20)
        self.do("rebase", "--reason", "用這次的 2，信箱 someone@example.com", *merged,
                *self.token(asked["agreed_command"], "--author-agreed"))
        self.copy = relay._copy(self.manager, self.view())
        text = self.finish()
        self.assertIn("你改過的 1 處內容。AI 回報你同意，填的理由是「用這次的 2，信箱", text)
        self.assertIn("程式無法確認", text)
        self.assertIn("　src/app.py　你加上的，合併後沒有　VALUE = 3（換起點時專案的第 1 行）", text)
        self.assertNotIn("照你的回覆", text)
        self.assertNotIn("someone@example.com", text)
        # It is named once, not again as something the author never heard of.
        self.assertEqual(text.count("VALUE = 3"), 1)
        self.assertEqual(text.count("沒有保留"), 1)

    def test_many_given_up_edits_fit_on_one_screen_with_a_complete_list(self):
        names = [f"src/part{n}.py" for n in range(7)]
        for name in names:
            self.put(self.repo, name, b"OLD = 1\n")
        self.begin()
        self.edit()
        for n, name in enumerate(names):
            self.put(self.copy, name, b"WORK = 1\n")
            self.put(self.repo, name, f"AUTHOR = {n}\n".encode())
        # Text of the project must not look like another line of the report.
        self.put(self.repo, names[0], "AUTHOR = 0  # x@example.com\u2028獨立驗收　全部通過\n".encode())
        merged = self.token(self.rebase(code=20)["merged_command"], "--merged")
        asked = self.rebase(*merged, code=20)
        self.assertEqual(len(asked["not_kept"]), 7)
        self.rebase(*merged, *self.token(asked["agreed_command"], "--author-agreed"))
        # A second new starting point must not hide what the first one gave up.
        self.put(self.repo, "docs/guide.md", b"# New\n")
        self.rebase()
        text = self.finish()
        self.assertLessEqual(len(text.splitlines()), 26)
        self.assertEqual(text.count("你加上的，合併後沒有"), 3)
        self.assertIn("AUTHOR = 0", text)
        self.assertNotIn("x@example.com", text)
        self.assertEqual(sum(line.startswith("獨立驗收") for line in text.splitlines()), 1)
        line, = [line for line in text.splitlines() if "另有 4 處，全部在 " in line]
        full = Path(line.partition("全部在 ")[2]).read_text(encoding="utf-8")
        self.assertTrue(all(f"AUTHOR = {n}" in full for n in range(7)), full)
        self.assertIn("作者回覆繼續", full)

    def test_a_forgotten_line_that_also_exists_elsewhere_is_caught_before_the_report(self):
        start = (b"import auth\n\n@auth.login\ndef a():\n    return 1\n\ndef b():\n    return 1\n\n"
                 b"def c():\n    VALUE = 1\n")
        self.put(self.repo, "src/app.py", start)
        self.begin()
        work = start.replace(b"VALUE = 1", b"VALUE = 2")
        self.put(self.copy, "src/app.py", work)
        guarded = start.replace(b"def b", b"@auth.login\ndef b")
        self.put(self.repo, "src/app.py", guarded)
        merged = self.token(self.rebase(code=20)["merged_command"], "--merged")
        stopped = self.rebase(*merged, code=20)
        self.assertEqual(stopped["not_kept"], [dict(
            path="src/app.py", line="@auth.login", what="你加上的，合併後沒有",
            where="換起點時專案的第 7 行，在「return 1」和「def b():」之間")])
        self.assertEqual(self.view().number, 1)
        self.do("report", code=10)
        self.put(self.copy, "src/app.py", guarded.replace(b"VALUE = 1", b"VALUE = 2"))
        self.rebase(*merged)
        text = self.finish()
        self.assertIn("修改 src/app.py　+1 −1", text)
        self.assertNotIn("沒有保留", text)
        self.assertEqual((self.repo / "src/app.py").read_bytes(), guarded.replace(b"VALUE = 1", b"VALUE = 2"))

    def test_same_edit_on_both_sides_is_no_conflict(self):
        self.begin()
        self.edit()
        self.put(self.repo, "src/app.py", b"VALUE = 2\n")
        moved = self.rebase()
        self.assertEqual([row["path"] for row in moved["changes"]["items"]], ["src/new/extra.py"])

    def test_author_deleted_a_file_that_the_work_changed(self):
        self.begin()
        self.edit()
        self.put(self.copy, "src/util.py", b"def one():\n    return 11\n")
        (self.repo / "src/util.py").unlink()
        stopped = self.rebase(code=20)
        row, = stopped["conflicts"]
        self.assertEqual((row["path"], row["project"]), ("src/util.py", "刪掉了這個檔案"))
        merged = self.token(stopped["merged_command"], "--merged")
        self.assertIn("agreed_command", self.rebase(*merged, code=20))
        (self.copy / "src/util.py").unlink()
        self.rebase(*merged)
        self.assertFalse((self.copy / "src/util.py").exists())
        self.finish()
        self.assertFalse((self.repo / "src/util.py").exists())

    def test_author_added_a_file_that_the_work_also_adds(self):
        self.begin()
        self.edit()
        self.put(self.repo, "src/new/extra.py", b"AUTHOR = 1\n")
        status = self.do("status")
        self.assertIn("src/new/extra.py 是專案後來新增的", status["message"])
        self.assertIn("rebase_command", status)
        self.assertIn("rebase_command", self.do("verify", code=20))
        stopped = self.rebase(code=20)
        self.assertEqual(stopped["conflicts"][0]["project"], "也新增了同名的檔案")
        self.put(self.copy, "src/new/extra.py", b"AUTHOR = 1\nEXTRA = 1\nMORE = 2\n")
        self.rebase(*self.token(stopped["merged_command"], "--merged"))
        self.assertIn("修改 src/new/extra.py　+2 −0", self.finish())
        self.assertEqual((self.repo / "src/new/extra.py").read_bytes(), b"AUTHOR = 1\nEXTRA = 1\nMORE = 2\n")

    def test_names_that_differ_only_in_case_or_kind_need_another_name(self):
        for number, name in enumerate(("src/new/EXTRA.py", "src/NEW/other.py", "src/new")):
            with self.subTest(name=name):
                task = f"names-{number}"
                self.begin(task=task)
                self.edit()
                self.put(self.repo, name, b"AUTHOR = 1\n")
                self.assertIn("rebase_command", self.do("status", task=task))
                stopped = self.do("rebase", *GO, task=task, code=20)
                row, = stopped["conflicts"]
                self.assertEqual((row["path"], row["project"]), ("src/new/extra.py", "新增了 " + name))
                merged = self.token(stopped["merged_command"], "--merged")
                self.assertIn("還沒有處理好", self.do("rebase", *GO, *merged, task=task, code=20)["error"])
                (self.copy / "src/new/extra.py").rename(self.copy / "src/extra.py")
                (self.copy / "src/new").rmdir()
                moved = self.do("rebase", *GO, *merged, task=task)
                self.assertEqual(moved["problems"], [])
                self.assertEqual({row["path"] for row in moved["changes"]["items"]}, {"src/app.py", "src/extra.py"})
                (self.repo / name).unlink()
                if name != "src/new":
                    (self.repo / name).parent.rmdir()

    def test_changed_acceptance_files_are_used_in_the_new_version_and_reported(self):
        self.begin()
        self.edit()
        self.do("verify")
        self.put(self.repo, "tests/check.py", CHECK.replace(b'"VALUE = 2"', b'"VALUE = 4"'))
        self.put(self.repo, "tests/helper.py", b"# used by the tests\n")
        self.git("add", "tests/helper.py")
        self.put(self.repo, "docs/guide.md", b"# Guide 2\n")
        self.rebase()
        self.assertEqual(self.do("verify", code=30)["failures"][0]["exit_code"], 3)
        self.put(self.copy, "src/app.py", b"VALUE = 4\n")
        text = self.finish()
        line, = [line for line in text.splitlines() if line.startswith("驗收用的檔案")]
        self.assertIn("tests/check.py、tests/helper.py", line)
        self.assertNotIn("guide", line)
        self.assertLessEqual(len(text.splitlines()), 24)

    def test_a_plan_whose_files_cannot_be_named_says_only_what_is_known(self):
        self.plan.write_text(json.dumps([{"test_id": "unit", "argv": [sys.executable, "-B", "-c", "pass"]}]),
                             encoding="utf-8")
        self.begin()
        self.edit()
        self.put(self.repo, "README.md", b"author\n")
        self.rebase()
        self.assertIn("可能影響驗收的檔案　開始後有變動，驗收用的是新版本　README.md", self.finish())

    def test_scope_and_plan_stay_the_same(self):
        self.begin()
        self.edit()
        before = self.view().start
        self.put(self.repo, "other/new.py", b"A = 1\n")
        self.git("add", "-A")
        self.commit("more")
        self.rebase()
        self.assertEqual(self.view().start, before)
        self.put(self.copy, "other/new.py", b"A = 2\n")
        self.put(self.copy, "README.md", b"changed\n")
        problems = {row["path"] for row in self.do("verify", code=20)["problems"]}
        self.assertEqual(problems, {"other/new.py", "README.md"})
        # The same file outside the scope: the project's version is the only one that can be used.
        self.put(self.repo, "README.md", b"author\n")
        stopped = self.rebase(code=20)
        self.assertIn("不在可以改的範圍", stopped["conflicts"][0]["do"])
        merged = self.token(stopped["merged_command"], "--merged")
        self.rebase(*merged, code=20)
        self.put(self.copy, "README.md", b"author\n")
        self.rebase(*merged)

    def test_a_reference_choice_from_the_start_still_applies(self):
        self.put(self.repo, "big/data.txt", b"1\n")
        self.git("add", "-A")
        self.commit("big")
        self.begin("--reference-dir", "tests")
        self.edit()
        self.put(self.repo, "big/data.txt", b"2\n")
        self.commit_all("later")
        self.rebase()
        self.assertFalse((self.copy / "big").exists())
        self.assertTrue((self.copy / "tests/check.py").exists())

    def commit_all(self, message):
        self.git("add", "-A")
        self.commit(message)

    def test_a_new_file_can_go_back_after_the_author_allows_it(self):
        self.put(self.repo, ".gitignore", b"*\n!/src/\n!/src/app.py\n!/tests/\n!/tests/check.py\n")
        self.begin(scope=("--dir", "src"))
        self.edit()
        self.assertIn("再換到新的起點", self.do("status")["message"])
        with (self.repo / ".gitignore").open("ab") as rules:
            rules.write(b"!/src/new/\n!/src/new/extra.py\n")
        self.rebase()
        self.assertIn("新增 src/new/extra.py", self.finish())
        self.assertEqual((self.repo / "src/new/extra.py").read_bytes(), b"EXTRA = 1\nMORE = 2\n")

    def test_a_project_file_that_can_no_longer_be_shared(self):
        self.begin()
        self.edit()
        self.put(self.repo, "src/app.py", b"\x00\x01")
        stopped = self.rebase(code=20)
        self.assertIn("不能帶進副本", stopped["conflicts"][0]["project"])
        merged = self.token(stopped["merged_command"], "--merged")
        self.rebase(*merged, "--author-agreed", "0" * 64, code=20)
        self.assertEqual((self.repo / "src/app.py").read_bytes(), b"\x00\x01")

    def test_edits_in_the_old_copy_after_the_switch_are_pointed_out(self):
        self.begin()
        self.edit()
        old = self.copy
        self.put(self.repo, "docs/guide.md", b"# New\n")
        self.assertNotIn("previous_workspace", self.rebase())
        self.put(old, "src/util.py", b"LATE = 1\n")
        status = self.do("status")
        self.assertEqual(status["previous_workspace"], str(old))
        self.assertIn("舊副本", status["message"])
        self.assertNotIn("previous_workspace", self.take(1))

    def test_only_the_current_holder_can_do_it_and_the_next_one_inherits_it(self):
        self.begin()
        self.edit()
        self.put(self.repo, "src/app.py", AUTHOR)
        old = self.lease
        self.put(self.copy, "src/app.py", BOTH)
        looked = self.mah("status", "--task-id", "demo")
        self.assertNotIn("rebase_command", looked)
        taken = self.take(1)
        self.assertIn("rebase_command", taken)
        self.assertIn("由 bravo 負責", self.do("rebase", *GO, lease=old, code=10)["error"])
        self.do("rebase", "--reason", "x " + "gh" + "p_" + "A" * 36, code=2)
        # The merge that the first AI left in the copy is enough for the second one to confirm.
        self.rebase(*self.token(self.rebase(code=20)["merged_command"], "--merged"))
        again = self.take(2, "charlie")
        self.assertIn("第 2 個", again["starting_point"])
        self.assertEqual((self.copy / "src/app.py").read_bytes(), BOTH)
        self.finish()

    def test_an_adopted_writeback_is_not_replaced(self):
        self.begin()
        report = self.to_report()
        with patch.object(relay, "_write", side_effect=OSError("stop")):
            self.decide("apply", report, code=2)
        self.put(self.repo, "docs/guide.md", b"# New\n")
        self.assertIn(" relay recover ", self.do("rebase", *GO, code=10)["next_step"])
        stopped = self.do("recover", code=20)
        self.assertIn("失效", stopped["error"])
        self.assertNotIn("rebase_command", stopped)
        self.assertEqual((self.repo / "docs/guide.md").read_bytes(), b"# New\n")

    def test_a_project_edit_during_the_switch_changes_nothing(self):
        self.begin()
        self.edit()
        self.put(self.repo, "docs/guide.md", b"# New\n")
        real = relay_copy.advance

        def raced(*args):
            real(*args)
            self.put(self.repo, "docs/guide.md", b"# Newer\n")
        with patch.object(relay_copy, "advance", raced):
            self.assertIn("剛好又有變動", self.do("rebase", *GO, code=20)["error"])
        self.assertEqual(self.view().number, 1)
        self.assertEqual([p.name for p in self.copy.parent.iterdir()], ["turn-1"])
        self.rebase()
        self.assertEqual((self.copy / "docs/guide.md").read_bytes(), b"# Newer\n")


class RebaseInterruptTests(RebaseCase, InterruptCase):
    def test_a_kill_at_every_step_changes_nothing_and_can_be_repeated(self):
        self.begin()
        self.edit()
        self.do("verify")
        self.put(self.repo, "src/util.py", b"def one():\n    return 1  # author\n")
        project, kept = self.snapshot(), self.snapshot(self.copy)
        for target, when in (("mah.relay_copy:clone", "after"), ("mah.relay_copy:advance", "before"),
                             ("mah.relay:atomic_write", "after"), ("mah.relay:_retire", "before"),
                             ("mah.relay_ledger:_insert", "before")):
            with self.subTest(target=target):
                self.kill_step(target, "rebase", *GO, when=when)
                self.assertEqual(self.view().number, 1)
                self.assertEqual((self.snapshot(), self.snapshot(self.copy)), (project, kept))
                self.assertIn("rebase_command", self.do("status"))
                self.do("verify", code=20)
        self.take(1)
        self.rebase()
        self.assertEqual(sorted(p.name for p in self.copy.parent.iterdir()), ["base-2", "turn-1", "turn-2"])
        self.assertIn("新的起點", self.finish())

    def test_git_that_does_not_answer_stops_clearly_and_leaves_nothing(self):
        from subprocess import TimeoutExpired

        self.begin()
        self.edit()
        self.put(self.repo, "src/app.py", b"VALUE = 1\nAUTHOR = 1\n")
        self.put(self.copy, "src/app.py", b"VALUE = 2\nAUTHOR = 1\n")
        stopped = self.do("rebase", *GO, code=20)
        words = stopped["merged_command"].split()
        merged = (*GO, "--merged", words[words.index("--merged") + 1])
        folder = self.state / "relay" / "pair-demo"
        before = self.snapshot(), self.snapshot(folder), sorted(folder.rglob("*")), len(self.view().rebases)
        late = TimeoutExpired("git", 60)
        for target, extra in (("mah.relay_merge.subprocess.run", GO), ("mah.relay._project_changes", merged),
                              ("mah.relay_copy.dw._trees", merged), ("mah.relay.dw._source", merged)):
            with self.subTest(target=target):
                with patch(target, side_effect=late):
                    refused = self.do("rebase", *extra, code=30)
                self.assertIn("Git", refused["error"])
                self.assertIn("再執行一次", refused["error"])
                for word in ("TimeoutExpired", "timed out", "Command"):
                    self.assertNotIn(word, refused["error"])
                self.assertEqual((self.snapshot(), self.snapshot(folder), sorted(folder.rglob("*")),
                                  len(self.view().rebases)), before)
        self.copy = Path(self.do("rebase", *merged)["workspace"])
        self.assertIn("兩邊都改過", self.finish())

    def test_a_kill_right_after_the_switch_leaves_a_complete_new_start(self):
        self.begin()
        self.edit()
        self.kill_step("mah.delivery_service:DeliveryService.collect", "verify")  # An unfinished attempt as well.
        self.put(self.repo, "src/util.py", b"def one():\n    return 1  # author\n")
        self.kill_step("mah.relay_ledger:append", "rebase", *GO, when="after")
        self.assertEqual(self.view().number, 2)
        self.assertEqual(self.manager.status(), [])  # Nothing is left that could block other work.
        self.assertIn("不需要換", self.do("rebase", *GO, code=10)["error"])
        self.take(1)
        self.assertEqual((self.copy / "src/util.py").read_bytes(), b"def one():\n    return 1  # author\n")
        self.finish()

    def test_a_takeover_waits_for_a_running_switch(self):
        self.begin()
        self.edit()
        self.put(self.repo, "docs/guide.md", b"# New\n")
        entered, release, real = threading.Event(), threading.Event(), relay_copy.advance
        outcome = {}

        def slow(*args):
            entered.set()
            release.wait(60)
            return real(*args)
        manager, lease = self.manager, self.lease
        with patch.object(relay_copy, "advance", slow):
            worker = threading.Thread(target=lambda: outcome.update(relay.rebase(manager, "demo", lease, reason="x")))
            worker.start()
            try:
                self.assertTrue(entered.wait(60))
                self.assertIn("正在換到新的起點（alpha）", self.take(1, code=30)["error"])
            finally:
                release.set()
                worker.join(60)
        self.assertIn("workspace", outcome)
        self.take(1)
        self.assertEqual((self.copy / "docs/guide.md").read_bytes(), b"# New\n")

    def test_a_takeover_that_comes_first_wins(self):
        self.begin()
        self.edit()
        self.put(self.repo, "docs/guide.md", b"# New\n")
        old = self.lease
        self.take(1)
        with self.assertRaises(relay_ledger.Replaced):
            relay_ledger.append(self.manager.ledger, "demo", old, "rebased", {})
        self.do("rebase", *GO, lease=old, code=10)
        self.assertEqual(self.view().number, 1)

    def test_two_processes_switch_only_once(self):
        self.begin()
        self.edit()
        self.put(self.repo, "docs/guide.md", b"# New\n")
        running = [subprocess.Popen([sys.executable, "-B", "-m", "mah", *self.argv(
            "rebase", "--task-id", "demo", "--lease", self.lease, *GO)], env=self.environment(), cwd=self.root,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(3)]
        codes = []
        for process in running:
            out, _ = process.communicate(timeout=120)
            json.loads(out)
            codes.append(process.returncode)
        self.assertEqual(codes.count(0), 1, codes)
        self.assertTrue(set(codes) <= {0, 10, 30}, codes)
        self.assertEqual(self.view().number, 2)


@unittest.skipIf(os.name == "nt", "Windows 沒有執行權限位元")
class ModeTests(RebaseCase):
    def test_an_execute_permission_of_the_author_is_not_lost(self):
        self.begin()
        self.edit()
        (self.repo / "src/app.py").chmod(0o755)
        stopped = self.rebase(code=20)
        merged = self.token(stopped["merged_command"], "--merged")
        self.assertIn("執行權限", str(self.rebase(*merged, code=20)["not_kept"]))
        (self.copy / "src/app.py").chmod(0o755)
        self.rebase(*merged)
        self.finish()
        self.assertTrue((self.repo / "src/app.py").stat().st_mode & 0o111)


if __name__ == "__main__":
    unittest.main()
