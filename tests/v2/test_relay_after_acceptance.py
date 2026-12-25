"""After the acceptance: what the author reads, and what still works when the files of that acceptance are lost.

SharedCase.setUpClass prepares one accepted relay for both classes.
"""
import json
import shutil
import sqlite3
import unittest

from mah import relay
from test_relay_expired_report import SharedCase, as_an_older_version_wrote_it

TASK = """
下面是這次的工作。

## 修好 **登入** 時 `user_name` 的[檢查](https://example.com/spec) ##

- 第一點
"""
LABELS = ("沒做完", "有疑問")
WAITING = "等作者決定"


class AcceptedCase(SharedCase):
    @classmethod
    def prepare(cls, case):
        case.begin(task="other")
        case.task.write_text(TASK, encoding="utf-8", newline="\r\n")
        case.begin()
        case.edit()
        case.verified = case.do("verify")
        case.report = case.do("report")
        case.run_id = case.view().submitted["run_id"]


class ReportTextTests(AcceptedCase):
    def lines(self, label, report=None):
        text = (report or self.do("report"))["text"]
        return [line for line in text.splitlines() if line.startswith(label)]

    def both(self, report=None):
        """The two lines about the notes, which have to be there exactly once."""
        report = report or self.do("report")
        (todo,), (questions,) = (self.lines(label, report) for label in LABELS)
        return todo, questions

    # ---- The goal
    def goal(self, text):
        """The goal line for another task text. Only the ledger row differs, as older versions wrote it."""
        as_an_older_version_wrote_it(self, goal=text)
        line, = self.lines("目標")
        return line.partition("　")[2]

    def test_the_goal_is_the_title_without_markdown(self):
        self.assertEqual(self.lines("目標", self.report), ["目標　修好 登入 時 user_name 的檢查"])
        self.assertEqual(self.do("status")["goal"].splitlines(), TASK.strip().splitlines())

    def test_the_goal_for_other_kinds_of_task_text(self):
        for text, shown in (
                ("把 VALUE 改成 2，並新增說明。\n\n細節在後面。", "把 VALUE 改成 2，並新增說明。"),
                ("- 修好 `__init__.py` 和 *舊的* 說明\n- 第二點", "修好 __init__.py 和 舊的 說明"),
                ("修好安裝\n\n```sh\n# 先裝套件\n```\n", "修好安裝"),
                ("# 支援 C# 和 snake_case 名稱\n\n## 第二節", "支援 C# 和 snake_case 名稱")):
            with self.subTest(text=text):
                self.assertEqual(self.goal(text), shown)
        title = "把設定檔的讀取改成先檢查格式再套用" * 10
        shown = self.goal("# " + title)
        self.assertLessEqual(len(shown), 80)
        self.assertEqual(shown[:70], title[:70])

    # ---- Notes
    def test_without_notes_the_report_says_nothing_and_the_ai_is_reminded_first(self):
        self.assertIn("relay note", self.verified["message"])
        self.assertIn(" relay report ", self.verified["next_step"])
        self.assertEqual([self.lines(label, self.report) for label in LABELS], [[], []])
        self.assertNotIn("沒有留下說明", self.report["text"])
        # One note is enough, also after somebody else took over.
        self.do("note", "--done", "都做完了")
        self.assertEqual(self.both(), ("沒做完　沒有", "有疑問　沒有"))
        self.take(1)
        self.assertNotIn("relay note", self.do("verify")["message"])

    def noted(self):
        return self.do("note", "--todo", "還沒寫 extra.py", "--question", "要不要改名")["notes"]["at"]

    def marked(self, at, *, changed):
        for line, said in zip(self.both(), ("還沒寫 extra.py", "要不要改名")):
            for part in (said, "alpha", at):
                self.assertIn(part, line)
            (self.assertIn if changed else self.assertNotIn)("之後內容又改過", line)

    def test_notes_of_the_previous_ai_name_who_wrote_them_and_when(self):
        at = self.noted()
        self.assertEqual(self.both(), ("沒做完　還沒寫 extra.py", "有疑問　要不要改名"))
        self.take(1, "alpha")  # Another conversation with the same AI has the same name.
        self.marked(at, changed=False)
        self.noted()  # A new note speaks for the present again.
        self.assertEqual(self.both(), ("沒做完　還沒寫 extra.py", "有疑問　要不要改名"))

    def test_notes_from_before_the_last_change_say_so(self):
        final = (self.copy / "src/app.py").read_bytes()
        self.put(self.copy, "src/app.py", b"VALUE = 0\n")
        at = self.noted()
        self.put(self.copy, "src/app.py", final)
        self.marked(at, changed=True)

    def test_a_note_that_an_older_version_recorded_still_works(self):
        relay.journal.append(self.manager.ledger, "demo", self.lease, "noted", dict(
            done=[], todo=["還沒寫 extra.py"], questions=["要不要改名"], controller="alpha"))
        self.assertRegex(self.both()[0], "^沒做完　還沒寫 extra.py")
        at = self.take(1)["notes"]["at"]
        self.marked(at, changed=False)


class DamagedAcceptanceTests(AcceptedCase):
    """Only that acceptance is lost, not the list of tasks and not the work."""

    def damage(self, kind):
        self.restore()
        run = self.state / "runs" / self.run_id
        records = run / "verification"
        log, receipt = (next(records.rglob(name)) for name in ("0.stdout.log", "verification.receipt.json"))
        {"log changed": lambda: log.write_bytes(b"something else\n"),
         "log gone": log.unlink,
         "receipt changed": lambda: receipt.write_bytes(b"{}"),
         "receipt gone": receipt.unlink,
         "all records gone": lambda: shutil.rmtree(records),
         "the whole run gone": lambda: shutil.rmtree(run)}[kind]()

    def test_the_list_shows_every_task_and_says_which_one_is_damaged(self):
        for kind in ("log changed", "log gone", "receipt changed", "receipt gone", "all records gone", "the whole run gone"):
            with self.subTest(kind=kind):
                self.damage(kind)
                rows = {row["task_id"]: row for row in self.mah("list")["tasks"]}
                self.assertEqual(rows.keys(), {"demo", "other"})
                self.assertIn("驗收紀錄", rows["demo"]["message"])
                self.assertNotEqual(rows["demo"]["state"], WAITING)
                self.assertIn("--task-id demo --from-turn 1", rows["demo"]["takeover_command"])
                self.assertEqual(rows["other"]["state"], "進行中")
                self.assertNotIn("驗收紀錄", json.dumps(rows["other"], ensure_ascii=False))

    def test_the_status_still_works_but_the_acceptance_counts_no_more(self):
        for kind in ("log changed", "the whole run gone"):
            with self.subTest(kind=kind):
                self.damage(kind)
                status = self.do("status")
                self.assertNotEqual(status["state"], WAITING)
                self.assertNotIn("decision_steps", status)
                self.assertIn(" relay verify ", status["next_step"])
                self.assertEqual({row["path"] for row in status["changes"]["items"]}, {"src/app.py", "src/new/extra.py"})
                self.stopped("report")
                self.stopped("apply", "--report-sha256", self.report["report_sha256"], "--decision-ref", "final:1",
                             "--reason", "x")

    def test_the_next_ai_takes_over_and_accepts_the_same_work_again(self):
        self.damage("all records gone")
        self.take(1)
        self.assertEqual((self.copy / "src/new/extra.py").read_bytes(), b"EXTRA = 1\nMORE = 2\n")
        self.assertEqual([test["status"] for test in self.do("verify")["tests"]], ["passed"])
        self.assertNotEqual(self.do("report")["report_sha256"], self.report["report_sha256"])
        status = self.do("status")
        self.assertEqual(status["state"], WAITING)
        self.assertIn(" relay apply ", status["decision_steps"]["apply"])

    def test_a_ledger_that_was_changed_still_stops_that_task(self):
        with sqlite3.connect(self.state / "ledger.sqlite3") as db:
            db.execute("DROP TRIGGER relay_events_no_delete")
            db.execute("DELETE FROM relay_events WHERE task='demo' AND kind='tested'")
        db.close()
        rows = {row["task_id"]: row for row in self.mah("list")["tasks"]}
        self.assertEqual((rows["demo"]["state"], rows["other"]["state"]), ("紀錄不完整", "進行中"))
        self.assertNotIn("takeover_command", rows["demo"])
        for action in ("status", "test", "verify", "report"):
            self.assertIn("接力紀錄不完整", self.do(action, code=20)["error"])
        self.take(1, code=20)


if __name__ == "__main__":
    unittest.main()
