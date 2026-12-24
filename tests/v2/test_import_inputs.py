"""Configuration spellings and pasted text files for mah import. Synthetic local files only."""
from contextlib import chdir, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mah.cli import main


REPO = Path(__file__).resolve().parents[2]
SAMPLE = ("目標：報表欄位順序固定為 日期、品名、金額。\n決定：金額一律用整數分計算。\n"
          "決定：日期格式用 2026-12-24，不要用斜線。\n備註：這一行只是範例。\n")


def link_directory(link, target):
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


class InputCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="mah import inputs ", dir=REPO.parent))).resolve()
        self.home, self.work = self.root / "home", self.root / "work"
        self.home.mkdir()
        self.work.mkdir()
        self.config = self.home / "x.toml"
        self.config.write_text('[paths]\nstate_dir = "state"\n', encoding="utf-8")
        self.enterContext(chdir(self.work))

    def run_import(self, *args, config=None, code=0, data=b""):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch("sys.stdin", io.TextIOWrapper(io.BytesIO(data))):
            result = main(["--config", str(config or self.config), "import", *map(str, args)])
        self.assertEqual(result, code, (out.getvalue(), err.getvalue()))
        return err.getvalue() if code == 2 else json.loads(out.getvalue())

    def paste(self, text=SAMPLE, **options):
        return self.run_import("propose", "--provider", "manual", "--locator", "note", "--whole", "--stdin",
                               data=text.encode(), **options)


class ConfigPathTests(InputCase):
    def test_parent_relative_config_works_like_every_other_command(self):
        for spelling in (os.path.join("..", "home", "x.toml"), "../home/x.toml",
                         str(self.work / ".." / "home" / "x.toml"), "../work/../home/./x.toml"):
            with self.subTest(spelling=spelling):
                draft = self.paste(config=spelling)
                review = draft["preview"]["review_id"]
                self.assertEqual(self.run_import("preview", review), draft)
        self.assertTrue((self.home / "state/external-import/reviews.sqlite3").is_file())
        self.assertFalse((self.work / "state").exists())

    def test_links_are_refused_by_name_even_when_dots_leave_them(self):
        target = self.root / "elsewhere/deep"
        target.mkdir(parents=True)
        (target.parent / "x.toml").write_bytes(self.config.read_bytes())
        link_directory(self.root / "alias", target)
        link_directory(self.root / "homelink", self.home)
        for spelling in ("../alias/../home/x.toml", "../homelink/x.toml", "../alias/none/../../home/x.toml"):
            with self.subTest(spelling=spelling):
                error = self.paste(config=spelling, code=2)
                self.assertIn(spelling.removeprefix("../"), error.replace("\\", "/"))
                self.assertIn("連結", error)
                self.assertIn("設定檔", error)
        self.assertFalse((self.home / "state").exists())

    def test_refusals_name_the_path_and_the_reason(self):
        for spelling, reason in ((r"\\example.com\share\x.toml", "網路"), ("../.claude/x.toml", "私人"),
                                 ("../home/x.json", ".toml"), ("../home/*.toml", "萬用字元"),
                                 ("../home/token.toml", "私人")):
            with self.subTest(spelling=spelling):
                error = self.paste(config=spelling, code=2)
                self.assertIn(spelling.replace("\\", "/"), error.replace("\\", "/"))
                self.assertIn(reason, error)
                self.assertIn("拒絕", error)
        self.assertIn("none.toml", self.paste(config="../home/none.toml", code=2))

    def test_unusable_state_directory_is_named(self):
        self.config.write_text('[paths]\nstate_dir = "//example.com/state"\n', encoding="utf-8")
        error = self.paste(code=2)
        self.assertIn("state_dir", error)
        self.assertIn("網路", error)

    @unittest.skipUnless(os.name == "nt", "Windows drive types")
    def test_mapped_network_drive_is_named_before_any_file_access(self):
        import ctypes
        with (patch.object(ctypes.windll.kernel32, "GetDriveTypeW", return_value=4),
              patch.object(Path, "lstat", side_effect=AssertionError("unexpected stat"))):
            self.assertIn("網路", self.paste(config="../home/x.toml", code=2))


if __name__ == "__main__":
    unittest.main()
