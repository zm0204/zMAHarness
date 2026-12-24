"""mah cleanup for relay tasks: old copies go, work in progress and unwritten work never go silently."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
import io
import json
import os
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from mah import cleanup, relay, relay_cleanup, relay_copy
from mah.cli import main
from test_relay_interrupt import InterruptCase


class RelayCleanupTests(InterruptCase):
    def cleanup(self, *args, days=60, code=0):
        clock, out, err = cleanup.utc_now, io.StringIO(), io.StringIO()
        with patch.object(cleanup, "utc_now", lambda: clock() + timedelta(days=days)), \
                redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(main(["--config", str(self.config), "cleanup", *args]), code, err.getvalue())
        return json.loads(out.getvalue()) if out.getvalue() else err.getvalue()

    def entry(self, *args, task="demo", **options):
        found = [row for row in self.cleanup(*args, **options)["relays"] if row.get("task_id") == task]
        self.assertLessEqual(len(found), 1)
        return found[0] if found else None

    @property
    def folder(self):
        return self.state / "relay" / "pair-demo"

    def everything(self):
        return {name: raw for name, raw in self.snapshot(self.state).items() if not name.startswith("ledger")}

    def finish(self, action="apply"):
        """Three turns and a new starting point, so that there are old copies of every kind."""
        self.begin()
        self.edit()
        self.take(1)
        self.put(self.copy, "src/app.py", b"VALUE = 2  # better\n")
        self.take(2, "charlie")
        self.put(self.repo, "docs/guide.md", b"# Guide\nauthor\n")
        self.copy = Path(self.do("rebase", "--reason", "作者說繼續")["workspace"])
        self.do("test")
        self.do("verify")
        self.report = self.do("report")
        return self.decide(action, self.report)

    def test_a_listing_changes_nothing_and_apply_removes_only_the_copies(self):
        self.finish()
        project, before = self.snapshot(), self.everything()
        run_id = self.view().submitted["run_id"]
        listed = self.entry()
        self.assertEqual((listed["action"], listed["state"], listed["copies"]), ("delete", "已寫回", 4))
        self.assertGreater(listed["bytes"], 0)
        self.assertNotIn("unwritten", listed)  # Every earlier version went on into the next copy.
        self.assertEqual(self.everything(), before)

        history = [tuple(row) for row in self.rows()]
        done = self.cleanup("--apply")
        self.assertEqual([row["action"] for row in done["relays"]], ["deleted"])
        self.assertEqual((done["summary"]["relays"], done["summary"]["runs"]), (1, 1))
        left = self.snapshot(self.state)
        self.assertFalse([name for name in left if "/copies/" in name or "/base" in name.partition("pair-demo")[2]
                          and not name.endswith(".json") or name.startswith("runs/")], left.keys())
        self.assertEqual(self.snapshot(), project)
        # The ledger, the report and its patch stay, and the commands still answer.
        self.assertEqual([tuple(row) for row in self.rows()], history)
        status = self.do("status")
        self.assertEqual((status["state"], {row["path"] for row in status["changes"]["items"]}),
                         ("已寫回", {"src/app.py", "src/new/extra.py"}))
        saved = json.loads(Path(status["report_path"]).read_bytes())
        self.assertEqual(saved["text"], self.report["text"])
        patch_file = self.folder / "reports" / (self.report["report_sha256"] + ".patch")
        self.assertIn(b"+VALUE = 2  # better", patch_file.read_bytes())
        self.assertEqual(self.mah("list", "--all")["tasks"][0]["state"], "已寫回")
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["--config", str(self.config), "audit", run_id]), 0)
        self.assertIn("已依保留期限清理", out.getvalue())
        # Nothing is left to do, so the task is not listed again.
        self.assertIsNone(self.entry("--apply"))

    def rows(self):
        import sqlite3
        with sqlite3.connect(self.state / "ledger.sqlite3") as db:
            return db.execute("SELECT * FROM relay_events ORDER BY seq").fetchall()

    def test_the_existing_retention_period_counts(self):
        self.finish()
        self.assertEqual(self.entry(days=0)["reason"], "not_expired")
        self.assertEqual(self.entry("--older-than-days", "40", days=30)["reason"], "not_expired")
        self.assertEqual(self.entry("--older-than-days", "5", days=10)["action"], "delete")
        self.config.write_text("[privacy]\nretain_run_dirs_days = 0\n", encoding="utf-8")
        self.assertIn("停用清理", self.cleanup("--apply", code=2))

    def test_work_in_progress_is_never_deleted(self):
        self.begin()
        self.edit()
        self.take(1)
        self.assert_untouched("relay_open")
        self.do("verify")
        self.assert_untouched("relay_open")  # Waiting for the report.
        self.report = self.do("report")
        self.assert_untouched("relay_open")  # Waiting for the author.
        self.kill_step("mah.safe_apply:_install", "apply", "--report-sha256", self.report["report_sha256"],
                       "--decision-ref", "final:1", "--reason", "x", when="after")
        self.assert_untouched("writeback_pending")
        self.put(self.repo, "src/app.py", b"VALUE = 7\n")
        shown = self.do("recover")
        self.assert_untouched("writeback_pending")
        words = shown["decision_steps"]["settle"].split(" relay settle ")[1].split()
        self.mah("settle", *words)
        self.assert_untouched("relay_open")  # The author ended the writeback, not the work.

    def assert_untouched(self, reason):
        before = self.everything()
        entry = self.entry("--apply", days=400)
        self.assertEqual((entry["action"], entry["reason"]), ("keep", reason))
        self.assertTrue(entry["reason_text"])
        self.assertEqual(self.everything(), before)

    def test_unwritten_work_is_listed_and_needs_its_own_confirmation(self):
        self.finish()
        first = self.folder / "copies" / "turn-1"
        self.put(first, "src/app.py", b"VALUE = 99  # typed after the takeover\n")
        self.put(self.copy, "src/later.py", b"LATER = 1\n")
        self.put(self.copy, "src/debug.log", b"ignored\n")
        before = self.everything()
        listed = self.entry("--apply")
        self.assertEqual((listed["action"], listed["reason"]), ("keep", "relay_unwritten"))
        self.assertEqual([(row["copy"], row["path"]) for row in listed["unwritten"]["items"]],
                         [("base-2", "src/debug.log"), ("base-2", "src/later.py"), ("turn-1", "src/app.py")])
        self.assertEqual(self.everything(), before)
        words = listed["discard_command"].split(" cleanup ")[1].split()
        # Another change after the listing needs another look.
        self.put(self.copy, "src/later.py", b"LATER = 2\n")
        self.assertEqual(self.entry(*words)["reason"], "relay_unwritten")
        words = self.entry()["discard_command"].split(" cleanup ")[1].split()
        self.assertEqual(self.entry(*words)["action"], "deleted")
        self.assertFalse((self.folder / "copies").exists())

    def test_a_refused_task_lists_everything_that_was_never_written(self):
        self.finish("reject")
        listed = self.entry("--apply")
        self.assertEqual(listed["reason"], "relay_unwritten")
        self.assertEqual({(row["copy"], row["path"]) for row in listed["unwritten"]["items"]},
                         {("base-2", "src/app.py"), ("base-2", "src/new/extra.py")})
        self.assertEqual(self.entry(*listed["discard_command"].split(" cleanup ")[1].split())["action"], "deleted")
        status = self.do("status")
        self.assertEqual(status["state"], "作者已拒絕")
        self.assertIn("已經清理", status["message"])
        self.assertEqual(json.loads(Path(status["report_path"]).read_bytes())["text"], self.report["text"])

    def test_history_from_before_this_version_is_judged_by_content(self):
        self.finish()
        with patch.object(relay_cleanup, "_handed_on", return_value={}):
            listed = self.entry()
        # Without the proof that a copy was handed on complete, only what a later copy still has is safe.
        self.assertEqual([(row["copy"], row["path"]) for row in listed["unwritten"]["items"]], [("turn-1", "src/app.py")])

    def test_unknown_files_and_links_are_never_followed_or_deleted(self):
        self.finish()
        outside = self.root / "outside"
        self.put(outside, "keep.txt", b"keep\n")
        strange = self.folder / "copies" / "my notes"
        self.put(strange, "note.txt", b"mine\n")
        self.assertIn("unknown_copy", self.entry("--apply")["reason"])
        shutil.rmtree(strange)
        link = self.copy / "src" / "linked"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside), str(link))
        else:
            link.symlink_to(outside, target_is_directory=True)
        before = self.everything()
        listed = self.entry("--apply")
        self.assertEqual((listed["action"], listed["reason"]), ("keep", "contains_link"))
        self.assertEqual(self.everything(), before)
        self.assertEqual((outside / "keep.txt").read_bytes(), b"keep\n")
        link.rmdir() if os.name == "nt" else link.unlink()
        self.assertEqual(self.entry("--apply")["action"], "deleted")
        self.assertEqual((outside / "keep.txt").read_bytes(), b"keep\n")

    def test_an_interrupted_cleanup_can_be_repeated(self):
        self.finish()
        clock = "import mah.cleanup as c; from datetime import timedelta; base = c.utc_now; " \
                "c.utc_now = lambda: base() + timedelta(days=60)\n"
        for target, when, nth in (("mah.atomic_io:atomic_write", "before", 1), ("mah.relay_cleanup:_keep_reports", "after", 1),
                                  ("os:rename", "after", 2), ("mah.cleanup:_delete_tree", "before", 3)):
            with self.subTest(target=target):
                self.killed_cleanup(clock, target, when, nth)
        self.assertEqual(self.entry("--apply")["action"], "deleted")
        self.assertEqual(self.do("status")["state"], "已寫回")
        self.assertTrue((self.folder / "reports" / (self.report["report_sha256"] + ".json")).is_file())
        self.assertFalse((self.folder / ".deleting").exists())

    def killed_cleanup(self, clock, target, when, nth):
        import subprocess
        import sys
        from test_relay_interrupt import KILLED

        module, name = target.split(":")
        done = subprocess.run([sys.executable, "-B", "-c", clock + KILLED, module, name, when, str(nth), "--config",
                               str(self.config), "cleanup", "--apply"], env=self.environment(), cwd=self.root,
                              capture_output=True, timeout=120)
        self.assertEqual(done.returncode, 77, done.stdout.decode("utf-8", "replace") + done.stderr.decode("utf-8", "replace"))

    def test_a_missing_report_or_a_running_command_keeps_the_task(self):
        self.finish()
        run = self.state / "runs" / self.view().submitted["run_id"]
        name = run / "relay" / (self.report["report_sha256"] + ".json")
        raw = name.read_bytes()
        name.write_bytes(b"damaged")
        self.assertEqual(self.entry("--apply")["reason"], "missing_report_pin")
        self.assertTrue(self.copy.is_dir())
        name.write_bytes(raw)
        with relay._locked(self.manager, "demo", "測試"):
            self.assertIn("正在", self.entry("--apply")["reason"])
        self.assertEqual(self.entry("--apply")["action"], "deleted")

    def test_leftovers_of_a_start_that_never_happened(self):
        self.begin()
        left = self.state / "relay" / ".new-other"
        self.put(left, "base/a.txt", b"a\n")
        found = [row for row in self.cleanup("--apply", days=1)["relays"] if "task_id" not in row]
        self.assertEqual([row["reason"] for row in found], ["not_expired"])
        found = [row for row in self.cleanup("--apply")["relays"] if "task_id" not in row]
        self.assertEqual([row["action"] for row in found], ["deleted"])
        self.assertFalse(left.exists())
        self.assertTrue(self.copy.is_dir())


if __name__ == "__main__":
    unittest.main()
