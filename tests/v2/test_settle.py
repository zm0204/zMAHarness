"""The author ends a writeback that recovery had to leave half done. Nobody else can, and no file is touched."""
import json
import os
import shutil
import sqlite3
import unittest
from unittest.mock import patch

from mah import relay, settle
from mah.cli import main
from mah.ledger import LedgerError
from test_relay_interrupt import InterruptCase

LATE = b"VALUE = 7  # author\n"


class SettleCase(InterruptCase):
    def setUp(self):
        super().setUp()
        self.before = self.snapshot()
        self.begin()
        self.report = self.to_report()
        self.run_id = self.view().submitted["run_id"]

    def interrupt(self, nth=2, target="mah.safe_apply:_install", when="after"):
        self.kill_step(target, "apply", "--report-sha256", self.report["report_sha256"], "--decision-ref", "final:1",
                       "--reason", "作者回覆", when=when, nth=nth)

    def stuck(self):
        """The writeback was killed and the author went on with one of its files."""
        self.interrupt()
        self.put(self.repo, "src/app.py", LATE)
        self.put(self.repo, "src/new/mine.py", b"MINE = 1\n")
        return self.do("recover")

    def answer(self, shown, *extra, ref=None, code=0, **options):
        """Run the command that the output offers, exactly as it is printed."""
        words = shown["decision_steps"]["settle"].split(" relay settle ")[1].split()
        given = dict(zip(words[::2], words[1::2]))
        if ref:
            given["--decision-ref"] = ref
        return self.mah("settle", *(part for pair in given.items() for part in pair), *extra, code=code, **options)

    def events(self):
        with sqlite3.connect(self.state / "ledger.sqlite3") as db:
            return [(actor, json.loads(raw)) for actor, raw in db.execute(
                "SELECT actor, detail_json FROM run_events WHERE run_id=? ORDER BY id", (self.run_id,)) if raw]


class RelaySettleTests(SettleCase):
    def test_the_author_sees_each_file_and_where_the_original_is(self):
        shown = self.stuck()
        self.assertEqual(shown["state"], "寫回中斷")
        state = shown["unfinished_writeback"]
        row, = state["files"]
        self.assertEqual((row["path"], row["state"]), ("src/app.py", "寫入之後又被改過，和寫回前、這次寫入的都不同"))
        with open(row["original"], "rb") as file:
            self.assertEqual(file.read(), b"VALUE = 1\n")
        with open(row["approved"], "rb") as file:
            self.assertEqual(file.read(), b"VALUE = 2\n")
        folder, = state["folders"]
        self.assertEqual(folder["path"], "src/new/")
        self.assertIn("mine.py", folder["state"])
        self.assertEqual(state["undone_files"], 1)  # src/new/extra.py was taken back.
        for part in ("src/app.py", row["original"], "不會刪掉", "mine.py"):
            self.assertIn(part, state["text"])
        self.assertIn(" relay recover ", shown["next_step"])
        self.assertIn("作者明確說", shown["message"])
        # Looking changes nothing, and the same state always has the same name.
        again = self.do("status")
        self.assertEqual(again["unfinished_writeback"], state)
        self.assertEqual(again["decision_steps"], shown["decision_steps"])
        # Someone without the lease sees the state but gets no command to end it.
        looked = self.mah("status", "--task-id", "demo")
        self.assertIn("unfinished_writeback", looked)
        self.assertNotIn("decision_steps", looked)

    def test_the_decision_only_records_and_both_the_task_and_the_project_go_on(self):
        shown = self.stuck()
        project, git = self.snapshot(), self.git_state()
        backup = self.state / "safe-apply" / self.run_id
        kept = self.snapshot(backup)
        done = self.answer(shown)
        self.assertEqual(done["state"], "寫回已由作者結束")
        self.assertEqual(done["last_writeback"]["backup_folder"], str(backup))
        self.assertEqual((self.snapshot(), self.git_state()), (project, git))
        self.assertEqual(self.snapshot(backup), kept)
        # The author's word is in the history as the author's, together with what was shown.
        decision, = [row["decision"] for actor, row in self.events() if actor == "user" and "decision" in row]
        self.assertEqual((decision["decision"], decision["state_sha256"]),
                         ("settle_writeback", shown["unfinished_writeback"]["state_sha256"]))
        # A lost reply can be repeated. Another decision about the same writeback cannot.
        self.assertEqual(self.answer(shown)["state"], "寫回已由作者結束")
        self.assertIn("已經由作者決定結束", self.answer(shown, ref="final:other", code=10)["error"])
        self.do("recover", code=10)

        # A new relay in the same project is not held up any more.
        first = self.lease, self.copy
        self.begin(task="second")
        self.put(self.copy, "docs/guide.md", b"# Guide\nMore\n")
        self.plan.write_text("[]", encoding="utf-8")
        # Its acceptance needs VALUE = 2, so it works on the author's version of the file as well.
        self.put(self.copy, "src/app.py", b"VALUE = 2\n# author\n")
        self.do("verify", task="second")
        self.assertEqual(self.decide("apply", self.do("report", task="second"), ref="final:second", task="second")["state"],
                         "已寫回")
        self.assertEqual((self.repo / "docs/guide.md").read_bytes(), b"# Guide\nMore\n")

        # The first task goes on as well, from the project as it is now.
        self.lease, self.copy = first
        moved = self.do("status")
        self.assertIn("rebase_command", moved)
        stopped = self.do("rebase", "--reason", "作者說繼續", code=20)
        self.assertEqual([row["path"] for row in stopped["conflicts"]], ["src/app.py"])
        self.put(self.copy, "src/app.py", b"VALUE = 2\n# author\n")
        rebased = self.do("rebase", "--reason", "作者說繼續")
        self.copy = type(self.copy)(rebased["workspace"])
        self.do("verify")
        self.assertEqual(self.decide("apply", self.do("report"), ref="final:3")["state"], "已寫回")
        self.assertEqual((self.repo / "src/new/extra.py").read_bytes(), b"EXTRA = 1\nMORE = 2\n")
        self.assertEqual((self.repo / "src/new/mine.py").read_bytes(), b"MINE = 1\n")

    def test_any_later_change_needs_a_new_look(self):
        shown = self.stuck()
        changes = (("src/app.py", b"VALUE = 8\n"), ("src/new/mine.py", b"MINE = 22\n"), ("src/new/other.py", b"X = 1\n"))
        for path, raw in changes:
            with self.subTest(path=path):
                self.put(self.repo, path, raw)
                project, database = self.snapshot(), (self.state / "ledger.sqlite3").read_bytes()
                refused = self.answer(shown, code=20)
                self.assertIn("又有變動", refused["error"])
                self.assertIn(" relay status ", refused["next_step"])
                self.assertEqual((self.snapshot(), (self.state / "ledger.sqlite3").read_bytes()), (project, database))
                shown = self.do("status")
        # A file outside this writeback is not part of the question.
        self.put(self.repo, "docs/other.md", b"later\n")
        self.answer(shown)

    def test_nobody_but_the_author_can_end_it(self):
        shown = self.stuck()
        state = shown["unfinished_writeback"]["state_sha256"]
        database = self.state / "ledger.sqlite3"
        before = database.read_bytes()
        complete = {"--state-sha256": state, "--decision-ref": "final:x", "--reason": "x"}
        for missing in complete:
            with self.subTest(missing=missing):
                words = [part for pair in complete.items() if pair[0] != missing for part in pair]
                self.assertIn(missing, self.do("settle", *words, code=2)["error"])
        for changed, code in (({"--decision-ref": "card:abc"}, 2), ({"--reason": " "}, 2), ({"--state-sha256": "0" * 64}, 20),
                              ({"--decision-ref": "final:1"}, 20)):  # final:1 was the adoption itself.
            with self.subTest(changed=changed):
                self.do("settle", *(part for pair in (complete | changed).items() for part in pair), code=code)
        self.assertEqual(database.read_bytes(), before)
        old = self.lease
        self.take(1)
        self.assertIn("由 bravo 負責", self.answer(shown, code=10)["error"])
        self.assertNotEqual(old, self.lease)
        # Even inside the process the current holder is checked in the same step that records the decision.
        with self.assertRaisesRegex(LedgerError, "只能用 mah relay"):
            settle.settle(relay.DeliveryService(self.manager), self.run_id, task_id="demo", state_sha256=state,
                          decision_ref="final:y", reason="x")
        self.assertEqual(self.do("status")["state"], "寫回中斷")

    def test_manual_mode_needs_the_author_in_a_terminal(self):
        shown = self.stuck()
        self.config.write_text('[approval]\nmode = "manual_cli"\n', encoding="utf-8")
        before = (self.state / "ledger.sqlite3").read_bytes()
        self.assertIn("互動終端", self.answer(shown, code=10)["error"])
        self.assertEqual((self.state / "ledger.sqlite3").read_bytes(), before)
        seen = []

        def typed(prompt):
            seen.append(prompt)
            return prompt.split("請親自輸入 ")[1].rstrip("：")

        with patch("mah.cli._require_terminal"), patch("builtins.input", typed), patch("builtins.print") as printed:
            state = shown["unfinished_writeback"]["state_sha256"]
            self.assertEqual(main(self.argv("settle", "--task-id", "demo", "--lease", self.lease, "--state-sha256", state,
                                            "--decision-ref", "final:end", "--reason", "就這樣")), 0)
        self.assertIn("SETTLE demo", seen[0])
        self.assertIn(shown["unfinished_writeback"]["text"], [call.args[0] for call in printed.call_args_list if call.args])
        decision, = [row["decision"] for actor, row in self.events() if actor == "user" and "decision" in row]
        self.assertEqual((decision["approved_via"], decision["approval_evidence"]),
                         ("manual_cli", "interactive_terminal_confirmation"))

    def test_an_adoption_given_in_a_terminal_is_not_overruled_by_a_changed_setting(self):
        shown = self.stuck()
        with patch.object(settle, "_must_confirm", return_value=True):
            self.assertIn("互動終端", self.answer(shown, code=10)["error"])

    def test_undoing_comes_first(self):
        self.interrupt()
        shown = self.do("status")
        self.assertNotIn("decision_steps", shown)
        refused = self.do("settle", "--state-sha256", "0" * 64, "--decision-ref", "final:x", "--reason", "x", code=10)
        self.assertIn("請先執行 recover", refused["error"])
        self.do("recover")
        self.assertEqual(self.snapshot(), self.before)
        self.do("settle", "--state-sha256", "0" * 64, "--decision-ref", "final:x", "--reason", "x", code=10)

    def test_a_file_taken_away_and_not_put_back_is_named_as_missing(self):
        self.interrupt(target="mah.safe_apply:_take", nth=1)
        self.assertFalse((self.repo / "src/app.py").exists())
        self.put(self.repo, "src/app.py", LATE)
        shown = self.do("recover")
        (self.repo / "src/app.py").unlink()
        with patch.object(relay.safe_apply, "_undo", side_effect=OSError("busy")):
            shown = self.do("recover")
        row, = shown["unfinished_writeback"]["files"]
        self.assertEqual(row["state"], "現在不存在，寫回前有這個檔案")
        self.answer(shown)
        self.assertFalse((self.repo / "src/app.py").exists())
        with open(row["original"], "rb") as file:
            self.assertEqual(file.read(), b"VALUE = 1\n")

    def test_a_damaged_backup_or_a_replaced_project_can_still_be_ended(self):
        self.interrupt()
        backup = self.state / "safe-apply" / self.run_id
        (backup / "backup-0").write_bytes(b"damaged")
        shown = self.do("recover")
        row = next(row for row in shown["unfinished_writeback"]["files"] if row["path"] == "src/app.py")
        # The displaced file itself is still a verified copy of the original.
        self.assertEqual(row["original"], str(backup / "old-0"))
        self.assertEqual(row["state"], "是這次寫入的內容，沒有撤回")
        plan = (backup / "plan.json").read_bytes()
        (backup / "plan.json").write_bytes(b"{}")
        shown = self.do("recover")
        self.assertIn("備份清單讀不到", shown["unfinished_writeback"]["note"])
        (backup / "plan.json").write_bytes(plan)

        moved = self.root / "moved"
        os.rename(self.repo, moved)
        shown = self.do("recover")
        self.assertIn("找不到原本的專案資料夾", shown["unfinished_writeback"]["note"])
        shutil.copytree(moved, self.repo)
        self.answer(shown, code=20)
        shown = self.do("recover")
        self.assertIn("已經換成另一個", shown["unfinished_writeback"]["note"])
        project = self.snapshot()
        done = self.answer(shown)
        self.assertEqual(done["state"], "寫回已由作者結束")
        self.assertEqual(self.snapshot(), project)

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_links_are_named_and_never_followed(self):
        self.interrupt()
        outside = self.root / "outside.txt"
        outside.write_bytes(b"outside\n")
        (self.repo / "src/app.py").unlink()
        (self.repo / "src/app.py").symlink_to(outside)
        shown = self.do("recover")
        self.assertEqual(shown["unfinished_writeback"]["files"][0]["state"], "現在是連結，沒有跟著讀")
        self.answer(shown)
        self.assertEqual(outside.read_bytes(), b"outside\n")

    def test_a_kill_records_all_or_nothing(self):
        shown = self.stuck()
        words = shown["decision_steps"]["settle"].split(" relay settle ")[1].split()
        project = self.snapshot()
        for nth in (1, 2):  # Before the decision, and between the decision and the end of the writeback.
            with self.subTest(nth=nth):
                self.killed("mah.settle:event", "settle", *words, nth=nth)
                self.assertEqual(self.do("status")["state"], "寫回中斷")
        self.killed("mah.settle:_record", "settle", *words, when="after")
        self.assertEqual(self.do("status")["state"], "寫回已由作者結束")
        self.assertEqual(self.answer(shown)["state"], "寫回已由作者結束")
        self.assertEqual(self.snapshot(), project)

    def test_the_audit_names_the_author_and_cleanup_keeps_the_backup(self):
        from contextlib import redirect_stdout
        from datetime import timedelta
        import io
        from mah import cleanup

        self.answer(self.stuck())
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["--config", str(self.config), "audit", self.run_id]), 0)
        self.assertIn("user  不再撤回，用專案當時的樣子結束這次寫回（作者回覆用專案現在的樣子結束）", out.getvalue())
        backup = self.snapshot(self.state / "safe-apply" / self.run_id)
        clock = cleanup.utc_now
        with patch.object(cleanup, "utc_now", lambda: clock() + timedelta(days=90)), redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--config", str(self.config), "cleanup", "--apply"]), 0)
        self.assertEqual(self.snapshot(self.state / "safe-apply" / self.run_id), backup)


class JointSettleTests(unittest.TestCase):
    """The same decision for a single Worker and for a team. Both use the same writeback."""

    def setUp(self):
        import test_joint_recovery

        self.case = test_joint_recovery.JointRecoveryTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.repo = self.case.case.repo

    def stuck(self):
        self.case.interrupt()
        target = self.repo / "src/api.py"
        target.unlink()
        target.write_bytes(b"api = 9\n")
        shown = self.case.command("recover")
        self.assertEqual((shown["phase"], shown["next"]), ("recovery_required", "recover_apply"))
        self.assertIn(" joint recover ", shown["next_step"])
        return shown

    def answer(self, shown, expect=0):
        words = shown["decision_steps"]["settle"].split(" joint settle ")[1].split()
        given = dict(zip(words[::2], words[1::2]))
        auth = [given.pop(name) for name in ("--controller", "--lease") if name in given]
        self.assertEqual(auth, self.case.auth[1::2])
        self.assertEqual(given.pop("--task-id"), "paired")
        return self.case.command("settle", *(part for pair in given.items() for part in pair), expect=expect)

    def check(self):
        shown = self.stuck()
        row, = shown["unfinished_writeback"]["files"]
        self.assertEqual(row["path"], "src/api.py")
        with open(row["original"], "rb") as file:
            self.assertEqual(file.read(), b"api = 1\n")
        seen = self.case.command("status")
        self.assertEqual(seen["unfinished_writeback"], shown["unfinished_writeback"])
        self.assertEqual(seen["decision_steps"], shown["decision_steps"])
        (self.repo / "src/api.py").write_bytes(b"api = 10\n")
        self.answer(shown, expect=20)
        before = {p: p.read_bytes() for p in self.repo.rglob("*.py")}
        shown = self.case.command("status")
        done = self.answer(shown)
        self.assertEqual((done["phase"], done["next"]), ("settled", "writeback_stopped"))
        self.assertEqual(self.answer(shown)["phase"], "settled")
        self.assertEqual({p: p.read_bytes() for p in self.repo.rglob("*.py")}, before)
        ended = self.case.command("status")
        self.assertEqual(ended["next"], "writeback_stopped")
        self.assertNotIn("decision_steps", ended)
        self.case.command("recover", expect=10)
        # The project is open for the next writeback.
        from mah.db import transaction
        from mah.safe_apply import _PENDING, _status
        with transaction(self.case.case.manager.database) as db:
            self.assertNotIn(_status(db, self.case.rid)["phase"], _PENDING)

    def test_a_single_worker_task(self):
        self.check()

    def test_after_a_handover_only_the_current_controller_can_record_it(self):
        self.case.transfer()
        self.check()

    def test_a_stale_lease_changes_nothing(self):
        self.case.transfer()
        shown = self.stuck()
        self.case.auth[-1] = "0.invalid"
        with self.assertRaises(AssertionError):
            self.answer(shown)
        words = shown["decision_steps"]["settle"].split(" --state-sha256 ")[1].split()
        self.case.command("settle", "--state-sha256", words[0], "--decision-ref", "final:x", "--reason", "x", expect=10)
        self.assertEqual(self.case.service.result(self.case.rid)["state"], "SUCCEEDED")

    def test_cleanup_keeps_the_whole_task_with_its_backup(self):
        from contextlib import closing
        from datetime import timedelta
        from mah import task_cleanup
        from mah.db import connect_read_only

        self.answer(self.stuck())
        manager = self.case.case.manager
        with closing(connect_read_only(manager.database)) as db:
            runs = db.execute("SELECT * FROM runs").fetchall()
            tasks, _ = task_cleanup.discover(db, runs, manager.database.parent)
        entry, = task_cleanup.process(manager, tasks, now=manager.ledger.clock() + timedelta(days=90), days=30, apply=True)
        self.assertEqual((entry["action"], entry["reason"]), ("keep", "writeback_settled"))
        self.assertTrue((manager.database.parent / "safe-apply" / self.case.rid / "backup-0").is_file())


if __name__ == "__main__":
    unittest.main()
