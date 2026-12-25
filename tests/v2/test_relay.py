"""Relay between AI controllers: scope, takeover, acceptance, the author's decision and writeback."""
from datetime import timedelta
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from mah import delegate_workspace as dw, relay, relay_copy, safe_apply
from mah.db import transaction
from mah.ledger import GrantLedger, LedgerError
from relay_fixture import CHECK, FAKE_SECRET, FILES, PLAN, RelayCase


class RelayFlowTests(RelayCase):
    def test_start_edit_verify_report_and_apply_change_only_approved_content(self):
        before, git = self.snapshot(), self.git_state()
        started = self.begin()
        self.assertEqual(started["goal"], self.task.read_text(encoding="utf-8"))
        self.assertEqual(started["allowed"], dict(files=["docs/guide.md"], folders=["src/"]))
        self.assertEqual({row["path"] for row in started["left_out"]["items"]}, {"CLAUDE.md", "logo.bin"})
        # The copy can run the project's own tests, so the other shareable tracked files are there too.
        self.assertEqual(set(self.snapshot(self.copy)), FILES.keys() - {"CLAUDE.md", "logo.bin"})
        self.edit()
        verified = self.do("verify")
        self.assertEqual([t["status"] for t in verified["tests"]], ["passed"])
        report = self.do("report")
        self.assertEqual(self.do("report")["report_sha256"], report["report_sha256"])
        self.assertLessEqual(len(report["text"].splitlines()), 24)
        for part in ("目標", "修改 src/app.py　+1 −1", "新增 src/new/extra.py　+2 −0", "獨立驗收", "修補檔"):
            self.assertIn(part, report["text"])
        self.assertIn(b"+VALUE = 2", Path(report["patch_path"]).read_bytes())
        self.assertEqual(self.snapshot(), before)

        done = self.decide("apply", report)
        self.assertEqual(done["state"], "已寫回")
        expected = before | {"src/app.py": b"VALUE = 2\n", "src/new/extra.py": b"EXTRA = 1\nMORE = 2\n"}
        self.assertEqual(self.snapshot(), expected)
        self.assertEqual(self.git_state(), git)
        # A lost reply can be repeated, another decision cannot, and nobody can continue a finished task.
        self.assertEqual(self.decide("apply", report)["state"], "已寫回")
        self.assertIn("error", self.decide("apply", report, ref="final:2", code=10))
        self.assertIn("已經結束", self.take(1, code=10)["error"])
        self.assertEqual(self.snapshot(), expected)

    def test_a_computer_with_two_or_three_cores_goes_all_the_way_to_the_writeback(self):
        for number in range(40):  # Enough files that several are read at once at every step.
            self.put(self.repo, f"src/many/f{number:02}.py", b"N = %d\n" % number)
        self.git("add", "-A")
        self.commit("many files")
        for workers, task in ((2, "two"), (3, "three")):
            with self.subTest(workers=workers), patch.object(dw, "WORKERS", workers):
                before = self.snapshot()
                self.begin(task=task)
                self.take(1, task=task)
                self.put(self.copy, "src/app.py", b"VALUE = 2\n")
                for number in range(18):
                    self.put(self.copy, f"src/many/f{number:02}.py", b"N = %d  # %d\n" % (number, workers))
                self.do("test", task=task)
                self.do("verify", task=task)
                done = self.decide("apply", self.do("report", task=task), ref="final:" + task, task=task)
                self.assertEqual(done["state"], "已寫回")
                changed = {path for path, raw in self.snapshot().items() if before.get(path) != raw}
                self.assertGreaterEqual(len(changed), 18)
                self.assertEqual(self.snapshot()["src/many/f17.py"], b"N = 17  # %d\n" % workers)

    def test_second_ai_continues_from_files_alone_without_any_note(self):
        self.begin()
        self.put(self.copy, "src/app.py", b"VALUE = 0\n")
        failed = self.do("test", code=30)
        self.assertEqual(failed["failures"][0]["exit_code"], 3)
        self.edit()
        # The first AI is gone. Only the list and the line in it are used from here on.
        row, = self.mah("list")["tasks"]
        self.assertIn("--from-turn 1", row["takeover_command"])
        self.assertIn("VALUE", row["goal"])
        taken = self.take(1)
        self.assertIsNone(taken["notes"])
        self.assertEqual(taken["goal"], self.task.read_text(encoding="utf-8"))
        self.assertEqual({c["path"] for c in taken["changes"]["items"]}, {"src/app.py", "src/new/extra.py"})
        self.assertFalse(taken["last_test"]["passed"])
        self.assertEqual(taken["last_test"]["by"], "alpha")
        self.assertEqual(taken["last_test"]["changed_since"], ["src/app.py", "src/new/extra.py"])
        self.assertEqual((taken["taken_from"], taken["controller"], taken["turn"]), ("alpha", "bravo", 2))
        self.assertEqual((self.copy / "src/app.py").read_bytes(), b"VALUE = 2\n")
        self.assertIn(" relay test ", taken["next_step"])
        report = self.to_report()
        self.assertEqual(self.decide("apply", report)["state"], "已寫回")
        self.assertEqual((self.repo / "src/app.py").read_bytes(), b"VALUE = 2\n")

    def test_previous_controller_is_refused_everywhere_and_its_copy_no_longer_matters(self):
        self.begin()
        self.edit()
        old_lease, old_copy = self.lease, self.copy
        self.take(1)
        kept = self.snapshot(self.copy)
        self.put(old_copy, "src/app.py", b"VALUE = 99\n")
        self.put(old_copy, "outside.txt", b"late\n")
        database = self.state / "ledger.sqlite3"
        before = database.read_bytes()
        decision = ("--report-sha256", "0" * 64, "--decision-ref", "final:x", "--reason", "x")
        for action, extra in (("test", ()), ("note", ("--todo", "x")), ("verify", ()), ("report", ()),
                              ("apply", decision), ("reject", decision), ("recover", ()), ("status", ())):
            with self.subTest(action=action):
                refused = self.do(action, *extra, lease=old_lease, code=10)
                self.assertIn("由 bravo 負責", refused["error"])
                self.assertIn("沒有改變任何東西", refused["error"])
                self.assertIn(" relay status ", refused["next_step"])
                self.assertNotIn(self.lease, json.dumps(refused))
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(self.snapshot(self.copy), kept)
        # Anyone may look, but looking never hands out the lease or a command that continues the work.
        looked = self.mah("status", "--task-id", "demo")
        self.assertNotIn(self.lease, json.dumps(looked))
        self.assertNotIn("workspace", looked)

    def test_audit_and_cleanup_handle_a_finished_relay(self):
        from contextlib import redirect_stdout
        import io
        from mah import cleanup
        from mah.cli import main
        self.begin()
        self.decide("apply", self.to_report())
        run_id = self.view().submitted["run_id"]
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["--config", str(self.config), "audit", run_id]), 0)
        self.assertIn(run_id, out.getvalue())
        clock = cleanup.utc_now
        with patch.object(cleanup, "utc_now", lambda: clock() + timedelta(days=60)), \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["--config", str(self.config), "cleanup", "--apply"]), 0)
        self.assertFalse((self.state / "runs" / run_id).exists(), out.getvalue())
        self.assertEqual(self.do("status")["state"], "已寫回")
        self.assertEqual(self.mah("list", "--all")["tasks"][0]["state"], "已寫回")

    def test_no_output_claims_an_approval_that_never_happened(self):
        from contextlib import redirect_stdout
        import io
        from mah.cli import main

        def shown(*argv):
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["--config", str(self.config), *argv]), 0)
            return out.getvalue()
        self.begin()
        report = self.to_report()
        saved = self.view().submitted
        run_id, note = saved["run_id"], "mah 的本機紀錄（接力 demo）。沒有送給任何模型，不需要也沒有作者核准"
        commands = (("audit", run_id), ("audit", run_id, "--json"), ("status", run_id), ("grant", "list"),
                    ("grant", "show", saved["grant_id"]), ("card", "show", saved["card_id"]),
                    ("card", "show", saved["card_id"], "--json"))
        for decided in (False, True):
            for command in commands:
                with self.subTest(command=command[:2], decided=decided):
                    text = shown(*command)
                    self.assertIn(note, text)
                    for claim in ("核准 Grant", "使用者明確要求", "codex_prompt", "approved", "APPROVED", "合成 Worker"):
                        self.assertNotIn(claim, text)
            rows = json.loads(shown("audit", run_id, "--json"))["timeline"]
            # The author appears only where the author really decided.
            self.assertEqual({row["kind"] for row in rows if row["actor"] == "user"},
                             {"decision", "run_state"} if decided else set())
            if not decided:
                self.decide("apply", report)
        self.assertIn("user  接受並套用交付（作者回覆）", shown("audit", run_id))

    def test_generic_commands_cannot_go_around_the_relay(self):
        self.begin()
        self.edit()
        self.do("verify")
        run_id = self.view().submitted["run_id"]
        from contextlib import redirect_stderr
        import io
        from mah.cli import main
        for argv in (["verify", run_id], ["accept", run_id], ["reject", run_id], ["collect", run_id],
                     ["resolve", run_id, "--mark-failed", "--reason", "x"], ["delivery", "check", run_id]):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()) as err:
                self.assertEqual(main(["--config", str(self.config), *argv]), 10)
                self.assertIn("接力任務", err.getvalue())
        # Even a caller inside the process needs the current lease.
        from mah.delivery_service import DeliveryService
        with self.assertRaisesRegex(LedgerError, "只能用 mah relay"):
            DeliveryService(self.manager)._append(run_id, "decision", dict(
                decision="accept", reason="x", approved_via="codex_prompt", decision_ref="final:y",
                decision_sha256="0" * 64, verification_receipt_sha256=relay._submission(
                    self.manager, self.view())["verification_sha256"]), actor="user")

    def test_many_turns_keep_the_history_and_only_the_last_one_is_valid(self):
        self.begin()
        leases = [self.lease]
        for turn, name in enumerate(("bravo", "charlie", "delta", "alpha"), 1):
            self.put(self.copy, "src/app.py", f"VALUE = 2  # {turn}\n".encode())
            self.take(turn, name)
            self.assertEqual((self.copy / "src/app.py").read_bytes(), f"VALUE = 2  # {turn}\n".encode())
            leases.append(self.lease)
        status = self.do("status")
        self.assertEqual([(row["turn"], row["controller"]) for row in status["history"]],
                         [(1, "alpha"), (2, "bravo"), (3, "charlie"), (4, "delta"), (5, "alpha")])
        # The first turn had the same name. The lease decides, not the name.
        for lease in leases[:-1]:
            self.do("note", "--todo", "x", lease=lease, code=10)
        self.do("note", "--todo", "還要補文件")
        self.assertEqual(self.do("status")["notes"]["todo"], ["還要補文件"])
        with self.assertRaises(Exception), transaction(self.state / "ledger.sqlite3") as db:
            db.execute("DELETE FROM relay_events")

    def test_codex_is_told_which_folder_it_must_be_allowed_to_write(self):
        self.assertNotIn("codex_write_access", self.begin())
        note = self.take(1, "codex")["codex_write_access"]
        self.assertIn(f'--add-dir "{self.state}"', note)
        self.assertTrue(self.copy.is_relative_to(self.state))
        self.assertIn("請作者允許", note)
        self.assertNotIn("codex_write_access", self.take(2, "claude"))

    def test_a_stale_takeover_line_names_the_winner(self):
        self.begin()
        self.take(1, "bravo")
        lost = self.take(1, "charlie", code=10)
        self.assertIn("已經由 bravo 接走", lost["error"])
        self.assertIn("--from-turn 2", lost["takeover_command"])
        self.assertEqual(self.view().turn, 2)
        self.assertIn("沒有第 9 棒", self.take(9, "charlie", code=2)["error"])

    def test_work_that_started_before_the_relay_is_listed_apart_and_kept(self):
        self.put(self.repo, "src/app.py", b"VALUE = 1\nBEFORE = True\n")
        self.put(self.repo, "src/half.py", b"HALF = 1\n")
        self.put(self.repo, "notes.txt", b"untracked\n")
        self.put(self.repo, "logo.bin", b"\x00\x09")
        (self.repo / "README.md").unlink()
        started = self.begin()
        self.assertEqual({(r["path"], r["change"], r["in_copy"]) for r in started["existing_changes"]["items"]},
                         {("src/app.py", "修改", True), ("src/half.py", "新增", True), ("notes.txt", "新增", False),
                          ("README.md", "刪除", False), ("logo.bin", "修改", False)})
        self.put(self.copy, "src/app.py", b"VALUE = 2\nBEFORE = True\n")
        self.put(self.copy, "src/half.py", b"HALF = 1\nDONE = 1\n")
        self.do("verify")
        report = self.do("report")
        self.assertIn("修改 src/app.py　+1 −1", report["text"])
        self.assertIn("修改 src/half.py　+1 −0", report["text"])
        self.assertIn("開始前已有　5 個檔案", report["text"])
        self.assertIn("你的修改都還在　src/app.py、src/half.py", report["text"])
        self.assertNotIn("not_kept", report)
        self.decide("apply", report)
        self.assertEqual((self.repo / "src/app.py").read_bytes(), b"VALUE = 2\nBEFORE = True\n")
        self.assertEqual((self.repo / "src/half.py").read_bytes(), b"HALF = 1\nDONE = 1\n")
        self.assertEqual((self.repo / "notes.txt").read_bytes(), b"untracked\n")
        self.assertFalse((self.repo / "README.md").exists())

    def test_project_changes_while_the_author_decides_stop_the_writeback(self):
        self.begin()
        report = self.to_report()
        for name in ("src/app.py", "src/util.py"):
            original = (self.repo / name).read_bytes()
            self.put(self.repo, name, b"AUTHOR = 1\n")
            before = self.snapshot()
            stopped = self.decide("apply", report, code=20)
            self.assertIn(name, stopped["error"])
            self.assertEqual(stopped["changed_project_files"], [name])
            self.assertEqual(self.snapshot(), before)
            self.assertIn(name, self.do("status")["message"])
            self.put(self.repo, name, original)
        self.assertEqual(self.decide("apply", report)["state"], "已寫回")

    def test_new_commit_is_named_as_head(self):
        self.begin()
        report = self.to_report()
        self.git("-c", "user.name=Fixture", "-c", "user.email=test@example.com", "-c", "commit.gpgSign=false",
                 "commit", "-q", "--allow-empty", "-m", "other")
        self.assertIn("HEAD", self.decide("apply", report, code=20)["error"])

    def test_a_new_file_never_replaces_one_that_appeared_first(self):
        self.begin()
        report = self.to_report()
        for name in ("src/new/extra.py", "src/new/EXTRA.py", "src/NEW/other.py"):
            with self.subTest(name=name):
                self.put(self.repo, name, b"AUTHOR = 1\n")
                before = self.snapshot()
                stopped = self.decide("apply", report, code=20)
                self.assertIn("src/new/extra.py", stopped["error"])
                self.assertIn("已經有同名的檔案", stopped["error"])
                self.assertEqual(self.snapshot(), before)
                (self.repo / name).unlink()
                (self.repo / name).parent.rmdir()
        self.assertEqual(self.decide("apply", report)["state"], "已寫回")

    def test_a_file_created_during_the_final_move_is_not_replaced(self):
        self.begin()
        report = self.to_report()
        install = safe_apply._install

        def raced(folder, plan, number):
            if plan["files"][number]["path"] == "src/new/extra.py":
                self.put(self.repo, "src/new/extra.py", b"AUTHOR = 1\n")
            return install(folder, plan, number)
        with patch.object(safe_apply, "_install", raced):
            self.decide("apply", report, code=20)
        self.assertEqual((self.repo / "src/new/extra.py").read_bytes(), b"AUTHOR = 1\n")
        self.assertEqual((self.repo / "src/app.py").read_bytes(), b"VALUE = 1\n")


class RelayRefusalTests(RelayCase):
    def refused(self, name, words, *, code=20):
        result = self.do("verify", code=code)
        self.assertIn(name, result["error"])
        self.assertIn(words, result["error"])
        self.assertNotIn(FAKE_SECRET, json.dumps(result))
        self.assertIsNone(self.view().submitted)
        return result

    def test_unsafe_content_blocks_acceptance_and_names_the_file(self):
        self.begin()
        self.edit()
        cases = [("README.md", b"changed\n", "不在可以改的範圍"), ("other.txt", b"new\n", "不在可以改的範圍"),
                 ("src/.env", b"A=1\n", "私人檔案"), ("src/keys.py", f"T = '{FAKE_SECRET}'\n".encode(), "密碼"),
                 ("src/run.log", f"{FAKE_SECRET}\n".encode(), "密碼"), ("src/data.bin", b"\x00\x01", "UTF-8"),
                 ("src/.gitignore", b"*.py\n", ".gitignore"), ("src/.git/config", b"x\n", "Git 專案")]
        for name, raw, words in cases:
            with self.subTest(name=name):
                original = FILES.get(name)
                self.put(self.copy, name, raw)
                self.refused("src/.git" if "/.git/" in name else name, words)
                self.assertNotIn(FAKE_SECRET, json.dumps(self.do("status")))
                if original is None:
                    (self.copy / name).unlink()
                    if "/.git/" in name:
                        (self.copy / name).parent.rmdir()
                else:
                    self.put(self.copy, name, original)
        (self.copy / "src/util.py").rename(self.copy / "src/renamed.py")
        self.refused("src/util.py", "不支援刪除和改名")
        (self.copy / "src/renamed.py").rename(self.copy / "src/util.py")
        # Caches of a test run are left alone and never written back.
        self.put(self.copy, "src/__pycache__/app.pyc", b"\x00")
        self.put(self.copy, "src/build/out.txt", b"generated\n")
        status = self.do("status")
        self.assertEqual(status["problems"], [])
        self.assertEqual(status["not_written_back"]["items"], ["src/build/out.txt", "src/__pycache__/"])

    def test_links_block_acceptance(self):
        self.begin()
        self.edit()
        os.link(self.copy / "src/util.py", self.copy / "src/hard.py")
        self.refused("src/hard.py", "連結")
        (self.copy / "src/hard.py").unlink()
        try:
            os.symlink(self.repo / "README.md", self.copy / "src/soft.py")
        except OSError:
            self.skipTest("這台電腦不能建立符號連結，硬連結已測")
        self.refused("src/soft.py", "連結")

    def test_problem_added_after_acceptance_blocks_the_writeback(self):
        self.begin()
        report = self.to_report()
        before = self.snapshot()
        self.put(self.copy, "src/keys.py", f"T = '{FAKE_SECRET}'\n".encode())
        stopped = self.decide("apply", report, code=20)
        self.assertIn("src/keys.py", stopped["error"])
        self.assertNotIn(FAKE_SECRET, json.dumps(stopped))
        self.assertEqual(self.snapshot(), before)

    def test_takeover_carries_wrong_files_so_that_the_next_ai_sees_them(self):
        self.begin()
        self.edit()
        self.put(self.copy, "outside.txt", b"new\n")
        self.put(self.copy, "run.log", b"generated\n")
        self.put(self.copy, "src/__pycache__/app.pyc", b"\x00")
        taken = self.take(1)
        self.assertEqual([row["path"] for row in taken["problems"]], ["outside.txt"])
        self.assertEqual((self.copy / "outside.txt").read_bytes(), b"new\n")
        self.assertEqual(taken["not_carried_over"]["items"], ["run.log"])
        self.assertFalse((self.copy / "src/__pycache__").exists())

    def test_new_files_the_project_ignores_are_kept_and_named_until_the_author_knows(self):
        self.put(self.repo, ".gitignore", b"*\n!/src/\n!/src/app.py\n!/tests/\n!/tests/check.py\n")
        self.begin(scope=("--dir", "src"))
        self.edit()
        taken = self.take(1)
        self.assertEqual((self.copy / "src/new/extra.py").read_bytes(), b"EXTRA = 1\nMORE = 2\n")
        self.assertIn("src/new/extra.py 被專案的 .gitignore 排除", taken["message"])
        self.do("verify")
        report = self.do("report")
        self.assertIn("沒有寫回　src/new/extra.py", report["text"])
        self.decide("apply", report)
        self.assertFalse((self.repo / "src/new").exists())

    def test_failed_acceptance_cannot_be_reported_or_adopted(self):
        self.begin()
        self.put(self.copy, "src/util.py", b"def one():\n    return 11\n")
        failed = self.do("verify", code=30)
        self.assertEqual(failed["failures"][0]["test_id"], "unit")
        self.assertIn(" relay test ", failed["next_step"])
        self.do("report", code=10)
        self.do("apply", "--report-sha256", "0" * 64, "--decision-ref", "final:1", "--reason", "x", code=10)
        # The same task goes on: fix it and accept again.
        self.assertIn("採納並套用", self.to_report()["message"])

    def test_expired_acceptance_and_replaced_reports_cannot_be_adopted(self):
        self.begin()
        first = self.to_report()
        self.put(self.copy, "src/util.py", b"def one():\n    return 2\n")
        self.assertIn("又改過", self.decide("apply", first, code=10)["error"])
        self.do("verify")
        self.assertIn("還沒有報告", self.decide("apply", first, code=10)["error"])
        second = self.do("report")
        self.assertIn("已經換過", self.decide("apply", first, code=10)["error"])
        self.do("note", "--question", "要不要改名")
        third = self.do("report")
        self.assertIn("要不要改名", third["text"])
        self.assertIn("已經換過", self.decide("apply", second, code=10)["error"])

        clock = GrantLedger.__init__.__kwdefaults__["clock"]
        later = lambda: clock() + timedelta(minutes=31)  # noqa: E731
        before = self.snapshot()
        self.do("note", "--todo", "作者看過報告之後才寫的")  # So the expired report no longer says everything.
        with patch.dict(GrantLedger.__init__.__kwdefaults__, clock=later):
            self.assertIn("過期", self.decide("apply", third, code=10)["error"])
            self.assertEqual(self.snapshot(), before)
            self.do("verify")
            fresh = self.do("report")
            self.assertNotEqual(fresh["report_sha256"], third["report_sha256"])
            self.assertEqual(self.decide("apply", fresh)["state"], "已寫回")

    def test_reject_ends_the_task_without_touching_the_project(self):
        self.begin()
        report = self.to_report()
        before = self.snapshot()
        self.assertEqual(self.decide("reject", report)["state"], "作者已拒絕")
        self.assertEqual(self.decide("reject", report)["state"], "作者已拒絕")
        self.decide("apply", report, ref="final:2", code=10)
        self.take(1, code=10)
        self.assertEqual(self.snapshot(), before)

    def test_manual_mode_needs_the_author_at_a_terminal(self):
        self.begin()
        report = self.to_report()
        self.config.write_text('[approval]\nmode = "manual_cli"\n', encoding="utf-8")
        before = self.snapshot()
        for action in ("apply", "reject"):
            self.assertIn("終端", self.decide(action, report, code=10)["error"])
        self.assertEqual(self.snapshot(), before)
        with patch("mah.cli._require_terminal"), patch("mah.cli.secrets.token_hex", return_value="ab12"), \
                patch("builtins.input", return_value="APPLY demo WRONG"), patch("builtins.print"):
            with self.assertRaises(LedgerError):
                relay.apply(self.manager, "demo", self.lease, report_sha256=report["report_sha256"],
                            decision_ref="final:1", reason="x", mode="manual_cli",
                            confirm=__import__("mah.cli", fromlist=["x"])._confirm_relay)
        with patch("mah.cli._require_terminal"), patch("mah.cli.secrets.token_hex", return_value="ab12"), \
                patch("builtins.input", return_value="APPLY demo AB12"), patch("builtins.print"):
            done = relay.apply(self.manager, "demo", self.lease, report_sha256=report["report_sha256"],
                               decision_ref="final:1", reason="x", mode="manual_cli",
                               confirm=__import__("mah.cli", fromlist=["x"])._confirm_relay)
        self.assertEqual(done["state"], "已寫回")

    def test_size_limits_name_files_lines_and_line_ending_changes(self):
        self.put(self.repo, "src/long.py", b"".join(b"x%d = 1\n" % n for n in range(1100)))
        self.git("add", "-A")
        self.commit("long")
        self.begin("--max-files", "2")
        self.edit()
        crlf = (self.copy / "src/long.py").read_bytes().replace(b"\n", b"\r\n")
        self.put(self.copy, "src/long.py", crlf)
        stopped = self.do("verify", code=16)
        for part in ("3 個檔案、2204 行", "2 個檔案、2000 行", "src/long.py +1100 −1100", "只有換行格式改變", "--max-lines"):
            self.assertIn(part, stopped["error"])
        self.put(self.copy, "src/long.py", crlf.replace(b"= 1", b"= 2"))
        self.assertIn("可能是換行格式改變", self.do("status")["size_warning"])
        self.put(self.copy, "src/long.py", crlf.replace(b"\r\n", b"\n").replace(b"= 1", b"= 2"))
        self.assertIn("可能是換行格式改變", self.do("status")["size_warning"])
        self.assertIsNone(self.view().submitted)

    def test_author_can_raise_the_limits_at_the_start_only_for_relay(self):
        started = self.begin("--max-files", "40", "--max-lines", "9000")
        self.assertEqual(started["limits_raised"], "變更上限已調高到 40 個檔案（預設 20）、9,000 行（預設 2,000）")
        self.edit()
        for n in range(30):
            self.put(self.copy, f"src/many/m{n}.py", b"A = 1\n" * 100)
        self.do("verify")
        report = self.do("report")
        self.assertIn("32 個檔案，+3003", report["text"])
        self.assertIn("\n變更上限　已調高到 40 個檔案（預設 20）、9,000 行（預設 2,000）\n", report["text"])
        self.assertLessEqual(len(report["text"].splitlines()), 24)
        self.decide("apply", report)
        self.assertEqual(len(list((self.repo / "src/many").iterdir())), 30)
        from mah.delivery_artifact import DeliveryLimits, _limits
        with self.assertRaises(LedgerError):
            _limits(DeliveryLimits(max_changed_paths=21))
        self.begin("--max-files", "501", task="other", code=2)

    def test_only_a_limit_that_was_really_raised_is_mentioned(self):
        self.assertNotIn("limits_raised", self.begin("--max-files", "20", "--max-lines", "100"))
        self.assertNotIn("變更上限", self.to_report()["text"])
        self.assertEqual(self.begin("--max-files", "10", "--max-lines", "2001", task="other")["limits_raised"],
                         "變更上限已調高到 2,001 行（預設 2,000）")

    def test_start_refuses_what_could_never_be_accepted(self):
        self.assertIn("tests/check.py", self.begin(scope=("--dir", "."), code=2)["error"])
        self.assertIn("私人檔案", self.begin(scope=("--file", "CLAUDE.md"), code=2)["error"])
        self.assertIn("UTF-8", self.begin(scope=("--file", "logo.bin"), code=2)["error"])
        self.assertIn("不在專案內", self.begin(scope=("--dir", "../x"), code=2)["error"])
        self.assertIn("大小寫", self.begin(scope=("--dir", "SRC"), code=2)["error"])
        self.begin(scope=(), code=2)
        self.plan.write_text(json.dumps([{"test_id": "u", "argv": ["python", "-m", "unittest"]}]), encoding="utf-8")
        self.assertIn("python -B", self.begin(code=2)["error"])
        self.plan.write_text(json.dumps(PLAN), encoding="utf-8")
        self.task.write_text(f"用 {FAKE_SECRET}", encoding="utf-8")
        self.assertNotIn(FAKE_SECRET, json.dumps(self.begin(code=2)))
        self.assertFalse((self.state / "relay" / "pair-demo").exists())
        self.task.write_text("ok", encoding="utf-8")
        self.begin()
        self.assertIn("已經用過", self.begin(code=2)["error"])

    def test_acceptance_never_runs_a_test_file_the_work_created(self):
        self.put(self.repo, "checks/test_a.py", CHECK)
        self.git("add", "-A")
        self.commit("checks")
        self.plan.write_text(json.dumps([{"test_id": "u", "argv": [
            sys.executable, "-B", "-m", "unittest", "discover", "-s", "checks"]}]), encoding="utf-8")
        self.begin(scope=("--dir", "src", "--file", "checks/test_new.py"), code=2)
        self.plan.write_text(json.dumps([{"test_id": "u", "argv": [
            sys.executable, "-B", "-m", "unittest", "discover", "-s", "."]}]), encoding="utf-8")
        self.begin()
        self.put(self.copy, "src/__init__.py", b"")
        self.put(self.copy, "src/test_mine.py", b"")
        self.assertIn("src/test_mine.py", self.do("verify", code=2)["error"])

    def test_notes_and_failure_output_never_show_a_secret(self):
        self.begin()
        self.assertNotIn(FAKE_SECRET, json.dumps(self.do("note", "--todo", FAKE_SECRET, code=2)))
        self.assertIsNone(self.view().noted)
        self.put(self.copy, "src/app.py", b"VALUE = 3\n")
        with patch.object(relay.joint_service, "_run_tests", side_effect=self._leaky(relay.joint_service._run_tests)):
            failed = self.do("test", code=30)
        self.assertNotIn(FAKE_SECRET, json.dumps(failed))

    @staticmethod
    def _leaky(original):
        def run(*args):
            rows = original(*args)
            Path(rows[0]["stderr_path"]).write_text("token " + FAKE_SECRET, encoding="utf-8")
            return rows
        return run

    @unittest.skipIf(os.name == "nt", "Windows 沒有執行權限位元")
    def test_executable_files_keep_their_mode(self):
        self.begin()
        self.edit()
        self.put(self.copy, "src/tool.sh", b"#!/bin/sh\n")
        (self.copy / "src/tool.sh").chmod(0o755)
        (self.copy / "src/util.py").chmod(0o755)
        self.do("verify")
        self.decide("apply", self.do("report"))
        for name in ("src/tool.sh", "src/util.py"):
            self.assertTrue((self.repo / name).stat().st_mode & 0o111, name)
        self.assertFalse((self.repo / "src/new/extra.py").stat().st_mode & 0o111)


class RelayCopyTests(unittest.TestCase):
    def test_failure_output_stays_readable_but_hides_secrets(self):
        text = "\n".join((r'  File "C:\Users\someone\app.py", line 3, in run', "AssertionError: 1 != 2",
                          "password = 'abcdefghijklmnop'", "key " + FAKE_SECRET))
        shown = relay._tail(text.encode())
        self.assertEqual(shown[:2], [r'  File "~\app.py", line 3, in run', "AssertionError: 1 != 2"])
        self.assertNotIn("abcdefgh", str(shown))
        self.assertNotIn(FAKE_SECRET, str(shown))
        split = FAKE_SECRET[:20] + "\n" + FAKE_SECRET[20:]
        self.assertNotIn(FAKE_SECRET[:20], str(relay._tail(split.encode())))

    def test_controller_name_is_guessed_for_display_only(self):
        self.assertEqual(relay.guess_controller({"CLAUDECODE": "1"}), "claude")
        self.assertEqual(relay.guess_controller({"CODEX_THREAD_ID": "x"}), "codex")
        self.assertIsNone(relay.guess_controller({"PATH": "x"}))

    def test_every_reason_has_words(self):
        for code in ("private", "ignored", "secret", "not_text", "unsafe", "link", "git", "outside", "missing", "case",
                     "taken", "tracked", "rules", "unreadable"):
            self.assertTrue(relay_copy.REASONS[code])


if __name__ == "__main__":
    unittest.main()
