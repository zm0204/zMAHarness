"""Folder expansion, the reason each file is left out, and refusals that name the file."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mah import delegate_workspace as dw, scope_files
from mah.ledger import LedgerError
from test_scope_and_suggest import FAKE, ScopeTests as Commands


class RepoCase(unittest.TestCase):
    files = {"main.txt": b"main\n", "lib/a.txt": b"a\n", "lib/deep/b.txt": b"b\n", "library/c.txt": b"c\n"}

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name).resolve() / "source"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "core.autocrlf", "false")
        for name, raw in self.files.items():
            self.write(name, raw)
        self.commit()

    def git(self, *args, data=None):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        return subprocess.run(["git", "-C", self.repo, *args], check=True, timeout=20, env=env, input=data,
                              capture_output=True).stdout

    def commit(self):
        self.git("add", "-f", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=test@example.com", "-c", "commit.gpgSign=false",
                 "-c", "core.hooksPath=disabled", "commit", "-qm", "base")

    def write(self, name, raw):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)

    def expand(self, *folders, taken=()):
        return scope_files.expand(self.repo, folders, taken)

    def refused(self, folder, word, taken=()):
        with self.assertRaises(LedgerError) as caught:
            self.expand(folder, taken=taken)
        self.assertEqual(caught.exception.code, 2)
        self.assertIn(folder, str(caught.exception))
        self.assertIn(word, str(caught.exception))


class ExpandTests(RepoCase):
    def test_only_tracked_files_of_the_folder_itself(self):
        self.write("lib/untracked.txt", b"new\n")
        everything = ["lib/a.txt", "lib/deep/b.txt"]
        for spelling in ("lib", "lib/", "./lib", *(["lib\\"] if os.name == "nt" else [])):
            with self.subTest(spelling=spelling):
                self.assertEqual(self.expand(spelling), (everything, []))
        self.assertEqual(self.expand("lib/deep"), (["lib/deep/b.txt"], []))
        self.assertEqual(self.expand(".")[0], [*everything, "library/c.txt", "main.txt"])
        self.assertEqual(self.expand(), ([], []))
        self.git("add", "lib/untracked.txt")  # Staged is tracked.
        self.assertIn("lib/untracked.txt", self.expand("lib")[0])

    def test_files_that_already_have_a_place_are_not_repeated(self):
        self.write("lib/.env", b"X=1\n")
        self.commit()
        self.assertEqual(self.expand("lib", "lib/deep", taken=["lib/a.txt", "lib/.env"]), (["lib/deep/b.txt"], []))
        self.assertEqual(self.expand("lib/deep", taken=["lib/deep/b.txt"]), ([], []))
        if os.name == "nt":
            self.assertEqual(self.expand("lib", taken=["LIB\\A.txt", "lib/.env"])[0], ["lib/deep/b.txt"])

    def test_deleted_file_is_not_listed(self):
        (self.repo / "lib/a.txt").unlink()
        self.assertEqual(self.expand("lib"), (["lib/deep/b.txt"], []))
        (self.repo / "lib/deep/b.txt").unlink()
        self.refused("lib", "沒有可以列入的檔案")

    def test_folder_must_be_a_real_folder_in_the_project(self):
        self.write("empty/new.txt", b"new\n")
        for folder, word in (("nowhere", "不存在"), ("lib/nowhere", "不存在"), ("../source/lib", "不在專案內"),
                             ("lib/../lib", "不在專案內"), (str(self.repo / "lib"), "不在專案內"), ("", "不在專案內"),
                             ("main.txt", "是檔案"), ("lib/a.txt", "是檔案"), ("lib/a.txt/x", "是檔案"),
                             ("empty", "已追蹤"), (".git", "已追蹤")):
            with self.subTest(folder=folder):
                self.refused(folder, word)
        # One bad folder stops the whole command even when another one is fine.
        with self.assertRaises(LedgerError):
            self.expand("lib", "nowhere")

    def test_folder_with_nothing_to_share_says_why(self):
        self.write("private/.env", b"X=1\n")
        self.commit()
        self.refused("private", "private/.env 是私人檔案")

    def test_linked_folder_is_refused(self):
        outside = self.repo.parent / "outside"
        outside.mkdir()
        (outside / "a.txt").write_bytes(b"outside\n")
        link = self.repo / "linked"
        try:
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(str(outside), str(link))
            else:
                link.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"cannot create a link here: {exc}")
        self.refused("linked", "連結")
        self.assertEqual(scope_files.reason(self.repo, "linked/a.txt"), "unsafe")


class ReasonTests(RepoCase):
    def check(self, expected):
        """The same answer for one path, for the folder, and from the snapshot that enforces it."""
        files, left_out = self.expand("lib")
        self.assertEqual({row["path"]: row["reason"] for row in left_out}, expected)
        self.assertEqual(files, ["lib/a.txt", "lib/deep/b.txt"])
        for path, code in expected.items():
            with self.subTest(path=path):
                self.assertEqual(scope_files.reason(self.repo, path), code)
                with self.assertRaises((LedgerError, UnicodeDecodeError)):
                    dw._source(self.repo, [path], {}, dw.SnapshotLimits())
        dw._source(self.repo, files, {}, dw.SnapshotLimits())

    def test_ordinary_missing_and_untracked_files_have_no_reason(self):
        self.write("lib/untracked.txt", b"new\n")
        for path in ("lib/a.txt", "lib/untracked.txt", "lib/missing.txt", "nowhere/missing.txt"):
            self.assertIsNone(scope_files.reason(self.repo, path), path)

    def test_names_ignore_rules_and_contents(self):
        self.write(".gitignore", b"*.log\n.env\n")
        for name, raw in {"lib/.env": b"X=1\n", "lib/CLAUDE.md": b"rules\n", "lib/server.key": b"text\n",
                          "lib/run.log": b"log\n", "lib/note.txt": FAKE.encode(), "lib/data.bin": b"\xff\xfe\x00\x01",
                          "lib/zero.txt": b"a\0b\n",
                          "lib/model.dat": b"version https://git-lfs.github.com/spec/v1\noid sha256:0\nsize 1\n"}.items():
            self.write(name, raw)
        self.commit()
        self.check({"lib/.env": "private", "lib/CLAUDE.md": "private", "lib/server.key": "private",
                    "lib/run.log": "ignored", "lib/note.txt": "secret", "lib/data.bin": "not_text",
                    "lib/zero.txt": "not_text", "lib/model.dat": "not_text"})

    def test_links_submodules_sizes_and_unsafe_names(self):
        big = b"x" * (dw.SnapshotLimits().max_file_bytes + 1)
        for name, raw in {"lib/big.txt": big, "lib/shrunk.txt": big, "lib/odd(1).txt": b"odd\n",
                          "lib/link.txt": b"a.txt", "lib/twin.txt": b"twin\n"}.items():
            self.write(name, raw)
        self.commit()
        self.write("lib/shrunk.txt", b"small now\n")  # Git still holds an object the snapshot refuses.
        os.link(self.repo / "lib/twin.txt", self.repo.parent / "twin.txt")
        blob = self.git("hash-object", "-w", "--stdin", data=b"a.txt").decode().strip()
        head = self.git("rev-parse", "HEAD").decode().strip()
        self.git("update-index", "--cacheinfo", f"120000,{blob},lib/link.txt")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{head},lib/module")
        (self.repo / "lib/module").mkdir()
        (self.repo / "lib/module/inside.txt").write_bytes(b"inside\n")
        self.check(dict.fromkeys(("lib/big.txt", "lib/shrunk.txt", "lib/odd(1).txt", "lib/link.txt", "lib/twin.txt",
                                  "lib/module"), "unsafe"))
        for path in ("lib/module/inside.txt", "../source/lib/a.txt", "lib\\a.txt", "", "a\nb"):
            self.assertEqual(scope_files.reason(self.repo, path), "unsafe", path)

    @unittest.skipUnless(os.name == "nt", "NTFS streams")
    def test_hidden_windows_stream(self):
        self.write("lib/stream.txt", b"text\n")
        self.commit()
        with open(f"{self.repo / 'lib/stream.txt'}:hidden", "wb") as stream:
            stream.write(b"extra")
        self.check({"lib/stream.txt": "unsafe"})


class RefusalTests(RepoCase):
    def named(self, exc, *paths):
        return scope_files.name_refusal(self.repo, paths, exc)

    def test_exit_code_is_kept_and_contents_are_not_shown(self):
        self.write("lib/note.txt", FAKE.encode())
        self.write("lib/.env", b"X=1\n")
        original = LedgerError(20, "Explicit scope includes an excluded path")
        exc = self.named(original, "lib/a.txt", "lib/.env", "lib/note.txt")
        self.assertEqual(exc.code, 20)
        for text in ("lib/.env", "私人", "lib/note.txt", "密碼"):
            self.assertIn(text, str(exc))
        self.assertNotIn("lib/a.txt", str(exc))
        self.assertNotIn("example-only-value", str(exc))
        self.write("lib/data.bin", b"\xff")
        exc = self.named(UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"), "lib/data.bin")
        self.assertEqual(exc.code, 2)

    def test_other_failures_are_left_alone(self):
        self.write("lib/.env", b"X=1\n")
        for exc, path in ((LedgerError(10, "授權已過期"), "lib/.env"), (OSError("disk"), "lib/.env"),
                          (LedgerError(20, "Explicit scope includes an excluded path"), "lib/a.txt"),
                          (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "task file"), "lib/a.txt")):
            self.assertIs(self.named(exc, path), exc)
        with patch.object(dw, "_trees", side_effect=LedgerError(20, "Sparse checkout is unsupported")):
            exc = LedgerError(20, "Unsafe snapshot path")
            self.assertIs(self.named(exc, "lib/.env"), exc)

    def test_a_long_list_is_shortened(self):
        names = [f"lib/{n}.key" for n in range(9)]
        text = str(self.named(LedgerError(20, "Explicit scope includes an excluded path"), *names))
        self.assertIn("另有 4 個", text)


class CommandTests(Commands):
    """Reuse the command fixture of the acceptance tests, not its tests."""

    def add(self, name, raw):
        (self.repo / name).write_bytes(raw)
        subprocess.run(["git", "-C", self.repo, "add", "-f", name], check=True, timeout=20)

    def test_no_folder_reports_an_empty_list(self):
        for prepare in (self.team, self.joint):
            with self.subTest(prepare=prepare.__name__):
                self.assertEqual(prepare()["left_out"], [])
                self.task = self.root / "other.md"
                self.config = self.root / "other" / "harness.toml"
                self.config.parent.mkdir(exist_ok=True)
                self.task.write_bytes(b"Update the files.")
                self.configure(self.enabled)

    def test_hidden_folder_wins_over_an_overlapping_shared_folder(self):
        result = self.team("--shared-dir", "lib", "--acceptance-only-dir", "lib/deep")
        lines = result["card_text"].splitlines()
        self.assertEqual([line for line in lines if "lib/deep/b.txt" in line],
                         ["【僅供獨立驗收，Worker 看不到】lib/deep/b.txt"])
        self.assertTrue(any(line.startswith("【兩位 Worker 共同唯讀】") and "lib/a.txt" in line for line in lines))

    def test_files_of_a_worker_are_not_shared_twice(self):
        card = self.team("--shared-dir", ".", code=0)["card_text"].splitlines()
        shared = next(line for line in card if line.startswith("【兩位 Worker 共同唯讀】"))
        for path in ("one.txt", "two.txt"):
            self.assertNotIn(path, shared)

    def test_card_is_frozen_when_the_folder_grows(self):
        first = self.team("--shared-dir", "lib/deep")
        self.assertEqual(self.team("--shared-dir", "lib/deep"), first)
        self.add("lib/deep/later.txt", b"later\n")
        refused = self.team("--shared-dir", "lib/deep", code=10)
        self.assertIn("提案內容不同", refused["error"])
        card = self.team("--shared-file", "lib/deep/b.txt")  # The approved list still matches the same card.
        self.assertEqual((card["card_sha256"], card["card_text"]), (first["card_sha256"], first["card_text"]))
        self.assertNotIn("later.txt", card["card_text"])

    def test_joint_folder_errors_are_plain_and_leave_no_task(self):
        for folder in ("nowhere", "../source/lib", "main.txt"):
            with self.subTest(folder=folder):
                self.assertIn(folder, self.joint("--shared-dir", folder, code=2)["error"])
        self.joint("--shared-dir", "lib/deep")  # The task name is still free.

    def test_refused_files_of_every_role_are_named(self):
        self.assertIn("lib/.env", self.team(controller="lib/.env", code=20)["error"])
        self.assertIn("lib/.env", self.team("--acceptance-only-file", "lib/.env", code=20)["error"])
        error = self.joint("--shared-file", "lib/note.txt", code=20)["error"]
        self.assertNotIn("example-only-value", error)


for name in [name for name in dir(Commands) if name.startswith("test_") and name not in vars(CommandTests)]:
    setattr(CommandTests, name, None)  # Already run from their own file.
del Commands


if __name__ == "__main__":
    unittest.main()
