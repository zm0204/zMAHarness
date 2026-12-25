"""What a relay says about the files of the project: edits from before, files in use, ignore rules and file names."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from mah import delegate_workspace as dw
import test_relay_troubles
from relay_fixture import REPO, RelayCase
from test_relay_expired_report import as_an_older_version_wrote_it

UNSUPPORTED = "[]()@+&'%#!$,;="


class EarlierEditsTests(RelayCase):
    """Everything the author had not committed is listed, and nothing else."""

    def existing(self, *extra):
        started = self.begin(*extra)
        self.assertEqual(self.do("status")["existing_changes"], started["existing_changes"])
        self.assertEqual(started["existing_changes"]["omitted"], 0)
        return {(row["path"], row["change"], row["in_copy"]) for row in started["existing_changes"]["items"]}

    def test_what_was_only_staged(self):
        self.git("rm", "-q", "README.md")
        self.git("mv", "src/util.py", "src/helper.py")
        self.put(self.repo, "src/icon.bin", b"\x00\x01")
        self.put(self.repo, "docs/mcp.json", b"{}\n")  # Private, so it cannot be shared either.
        self.git("add", "src/icon.bin", "docs/mcp.json")
        self.assertEqual(self.existing(), {
            ("README.md", "刪除", False), ("src/util.py", "刪除", False), ("src/helper.py", "新增", True),
            ("src/icon.bin", "新增", False), ("docs/mcp.json", "新增", False)})

    def test_tracked_files_that_a_reference_folder_leaves_out(self):
        self.git("config", "core.autocrlf", "true")
        (self.repo / "docs/guide.md").unlink()
        self.git("checkout", "--", "docs/guide.md")  # Git itself writes other line endings. Nobody edited this file.
        self.assertEqual((self.repo / "docs/guide.md").read_bytes(), b"# Guide\r\n")
        self.put(self.repo, "README.md", b"demo\nauthor\n")
        self.put(self.repo, "CLAUDE.md", b"other notes\n")
        self.put(self.repo, "logo.bin", b"\x00\x09")
        self.put(self.repo, "docs/later.md", b"later\n")
        self.git("add", "docs/later.md")
        self.put(self.repo, "src/app.py", b"VALUE = 1\nBEFORE = 1\n")
        found = self.existing("--reference-dir", "tests")
        self.assertFalse((self.copy / "README.md").exists())
        self.assertEqual(found, {("README.md", "修改", False), ("CLAUDE.md", "修改", False), ("logo.bin", "修改", False),
                                 ("docs/later.md", "新增", False), ("src/app.py", "修改", True)})


class UnchangedProjectTests(RelayCase):
    def says_nothing_changed(self, result):
        text = json.dumps(result, ensure_ascii=False)
        for word in ("在接力開始後有變動", " relay rebase "):
            self.assertNotIn(word, text)
        for name in ("changed_project_files", "rebase_command"):
            self.assertNotIn(name, result)

    def test_a_file_that_another_program_holds_is_not_an_edit_of_the_author(self):
        self.begin()
        self.edit()
        release = test_relay_troubles.CarryTests.locked(self, self.repo / "src/util.py")
        try:
            status, stopped = self.do("status"), self.do("verify", code=20)
        finally:
            release()
        for result, text in ((status, status["message"]), (stopped, stopped["error"])):
            self.says_nothing_changed(result)
            for part in ("src/util.py", "讀不到", "關掉"):
                self.assertIn(part, text)
        self.says_nothing_changed(self.do("status"))
        # A file that is gone is something else. The author did that.
        (self.repo / "src/util.py").unlink()
        for result in (self.do("status"), self.do("verify", code=20)):
            self.assertEqual(result["changed_project_files"], ["src/util.py"])
            self.assertIn(" relay rebase ", result["rebase_command"])

    def user(self, name, rules=None, *, configured=False):
        """The environment of an AI whose own Git settings are in this folder."""
        folder = self.root / name
        place = folder / ("my-rules" if configured else "git/ignore")
        place.parent.mkdir(parents=True, exist_ok=True)
        if rules is not None:
            place.write_bytes(rules)
        environment = {"HOME": str(folder), "USERPROFILE": str(folder), "XDG_CONFIG_HOME": str(folder)}
        if configured:
            (folder / ".gitconfig").write_text(f"[core]\n\texcludesFile = {place.as_posix()}\n", encoding="utf-8")
        return patch.dict(os.environ, environment)

    def test_the_same_ignore_rules_in_another_place_go_all_the_way_to_the_writeback(self):
        rules = b"*.tmp\n"
        with self.user("one", rules):
            self.begin()
            self.edit()
        with self.user("two", rules, configured=True):
            self.says_nothing_changed(self.take(1))
            self.do("verify")
            report = self.do("report")
        with self.user("three", rules):
            self.says_nothing_changed(self.take(2, "charlie"))
            self.assertEqual(self.decide("apply", report)["state"], "已寫回")

    def test_no_ignore_rules_at_all_in_two_places(self):
        with self.user("one"):
            self.begin()
            self.edit()
        with self.user("two"):
            self.says_nothing_changed(self.do("status"))

    def test_other_ignore_rules_still_stop_the_acceptance(self):
        with self.user("one", b"*.tmp\n"):
            self.begin()
            self.edit()
        for name, rules in (("two", b"*.bak\n"), ("three", None)):
            with self.subTest(rules=rules), self.user(name, rules):
                stopped = self.do("verify", code=20)
                self.assertIn("忽略規則", stopped["error"])
                self.assertIn(" relay rebase ", stopped["rebase_command"])

    def test_a_relay_that_an_older_version_started_goes_on(self):
        with self.user("one", b"*.tmp\n"):
            self.begin()
            self.edit()
            self.write_the_old_starting_point(self.root / "one/git/ignore")
            status = self.do("status")
        self.says_nothing_changed(status)
        self.assertIn(" relay test ", status["next_step"])

    def write_the_old_starting_point(self, own_rules):
        """The same record with only the fields, and the digest over places and contents, that are in use already."""
        place = self.copy.parent.parent / "baseline.json"
        saved = json.loads(place.read_bytes())
        saved = {name: saved[name] for name in ("source", "files", "modes", "left_out", "existing")}
        folders = {parent for name in saved["source"]["files"] for parent in Path(name).parents}
        rules = {self.repo / parent / ".gitignore" for parent in folders} | {self.repo / ".git/info/exclude", own_rules}
        saved["source"]["ignore_rules_sha256"] = dw._digest({
            str(path): sha256(path.read_bytes()).hexdigest() if path.is_file() else None for path in rules})
        raw = dw.canonical(saved)
        place.write_bytes(raw)
        as_an_older_version_wrote_it(self, baseline_sha256=sha256(raw).hexdigest())


class FileNameTests(RelayCase):
    """A character that is not supported is named, wherever such a file turns up."""

    def test_the_character_in_the_way_is_named(self):
        names = {f"src/a{character}b.py": character for character in UNSUPPORTED}
        for name in names:
            self.put(self.repo, name, b"A = 1\n")
        self.put(self.repo, "src/說明 1.py", b"A = 1\n")
        self.put(self.repo, "src/large.txt", b"x\n" * 600_000)
        self.git("add", "-A")
        self.commit("names")
        left = {row["path"]: row["reason"] for row in self.begin()["left_out"]["items"]}
        self.assertTrue((self.copy / "src/說明 1.py").is_file())
        for name, character in names.items():
            with self.subTest(character=character):
                self.assertIn(character, left[name])
                self.assertNotIn("過大", left[name])
        self.assertIn("過大", left["src/large.txt"])

        self.put(self.copy, "src/[id]/page.tsx", b"export {}\n")
        self.put(self.copy, "src/new(2).py", b"A = 1\n")
        for result in (self.do("status"), self.do("verify", code=20)):
            found = {row["path"]: row["reason"] for row in result["problems"]}
            self.assertEqual(found.keys(), {"src/[id]/page.tsx", "src/new(2).py"})
            self.assertRegex(found["src/[id]/page.tsx"], r"[\[\]]")
            self.assertRegex(found["src/new(2).py"], r"[()]")
        for option, name, characters in (("--file", "src/@types.py", "@"), ("--dir", "src/(shop)", "()")):
            error = self.begin(task="other", scope=(option, name), code=2)["error"].replace(name, "")
            self.assertRegex(error, f"[{re.escape(characters)}]")

    def test_the_documentation_lists_them(self):
        lines = (REPO / "docs/OPERATIONS_AND_LIMITS.md").read_text(encoding="utf-8").splitlines()
        self.assertTrue([line for line in lines if "接力" in line and "檔名" in line
                         and all(character in line for character in UNSUPPORTED)])


if __name__ == "__main__":
    unittest.main()
