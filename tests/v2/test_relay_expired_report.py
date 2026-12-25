"""The author answers after the acceptance has expired. Nothing else changed, so one answer is enough."""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import timedelta
import io
import json
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from mah import cleanup
from mah.cli import main
from mah.ledger import GrantLedger, dump, timestamp, utc_now
from mah.time_display import display_time
from relay_fixture import RelayCase
from test_relay_interrupt import InterruptCase

# What the frozen plan runs. Files beside the project decide what happens, so neither the project nor the copy differs.
CHECK = b"""from pathlib import Path
import sys
outside = Path(sys.argv[1])
with (outside / "runs").open("a", encoding="utf-8") as log:
    log.write("x")
good = "VALUE = 2" in Path("src/app.py").read_text(encoding="utf-8")
sys.exit(0 if good and not (outside / "broken").exists() else 3)
"""
DONE = "已寫回"


@contextmanager
def minutes_from_now(minutes):
    """Every command inside sees another time. A command that runs as its own process always sees the real one."""
    real = GrantLedger.__init__.__kwdefaults__["clock"]
    with patch.dict(GrantLedger.__init__.__kwdefaults__, clock=lambda: real() + timedelta(minutes=minutes)):
        yield


def as_an_older_version_wrote_it(case, **changes):
    """Rewrite the first row of the task with only the fields that ledgers in use already have."""
    known = ("version", "task_id", "turn", "controller", "copy", "lease_sha256", "goal", "repo", "repo_identity", "files",
             "folders", "plan", "reference", "max_files", "max_lines", "baseline_sha256")
    with sqlite3.connect(case.state / "ledger.sqlite3") as db:
        trigger, = db.execute("SELECT sql FROM sqlite_master WHERE name='relay_events_no_update'").fetchone()
        saved = json.loads(db.execute("SELECT payload_json FROM relay_events WHERE task='demo' AND seq=1").fetchone()[0])
        db.execute("DROP TRIGGER relay_events_no_update")
        db.execute("UPDATE relay_events SET payload_json=? WHERE task='demo' AND seq=1",
                   (dump({name: saved[name] for name in known} | changes),))
        db.execute(trigger)
    db.close()


class SharedCase(InterruptCase):
    """One relay is prepared for all classes with the same prepare(). Every test begins with exactly these files again."""
    ready = {}

    @classmethod
    def setUpClass(cls):
        key = cls.prepare.__func__
        if key not in cls.ready:
            case = RelayCase("snapshot")
            unittest.addModuleCleanup(case.doCleanups)
            case.setUp()
            cls.prepare(case)
            cls.ready[key] = case, {path: path.read_bytes() if path.is_file() else None for path in case.root.rglob("*")}
        cls.case, cls.saved = cls.ready[key]

    @classmethod
    def prepare(cls, case):
        raise NotImplementedError

    def setUp(self):
        self.restore()

    def restore(self):
        self.__dict__.update({name: value for name, value in vars(self.case).items() if not name.startswith("_")})
        for path in sorted(self.root.rglob("*"), reverse=True):
            if path not in self.saved:
                if path.is_dir():
                    path.rmdir()
                else:
                    path.chmod(0o600)  # Git writes its objects read-only.
                    path.unlink()
        for path, raw in self.saved.items():
            if raw is None:
                path.mkdir(exist_ok=True)
            elif not path.is_file() or path.read_bytes() != raw:
                path.write_bytes(raw)

    def stopped(self, action, *extra, lease=None):
        """A refusal with any exit code. It never touches the project and records no decision."""
        before, out = (self.snapshot(), self.git_state(), self.decisions()), io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = main(self.argv(action, "--task-id", "demo", "--lease", lease or self.lease, *extra))
        self.assertNotEqual(code, 0, out.getvalue())
        self.assertEqual((self.snapshot(), self.git_state(), self.decisions()), before, out.getvalue())
        return json.loads(out.getvalue())

    def decisions(self):
        with sqlite3.connect(self.state / "ledger.sqlite3") as db:
            rows = db.execute("SELECT payload_json FROM delivery_events WHERE kind='decision'").fetchall()
        db.close()
        return [json.loads(row[0]) for row in rows]


class ExpiredReportTests(SharedCase):
    @classmethod
    def prepare(cls, case):
        outside = case.root / "outside"
        outside.mkdir()
        case.put(case.repo, "tests/check.py", CHECK)
        case.git("add", "-A")
        case.commit("check")
        plan = json.loads(case.plan.read_text(encoding="utf-8"))
        plan[0]["argv"].append(str(outside))
        case.plan.write_text(json.dumps(plan), encoding="utf-8")
        with minutes_from_now(-40):
            case.begin()
            case.edit()
            case.do("verify")
            case.put(case.copy, "src/result.log", b"x\n")
            case.older = case.do("report")  # It names the ignored file. The latest one has no notes either.
            (case.copy / "src/result.log").unlink()
            case.report = case.do("report")

    def setUp(self):
        super().setUp()
        self.outside = self.root / "outside"
        self.before, self.git_before = self.snapshot(), self.git_state()
        self.after = self.before | {"src/app.py": b"VALUE = 2\n", "src/new/extra.py": b"EXTRA = 1\nMORE = 2\n"}

    def answer(self, report=None, ref="final:1"):
        """The words of the one line that the author's answer allows."""
        return ("--report-sha256", (report or self.report)["report_sha256"], "--decision-ref", ref, "--reason", "作者回覆")

    def adopt(self, **options):
        return self.do("apply", *self.answer(), **options)

    def runs(self):
        return len((self.outside / "runs").read_text(encoding="utf-8"))

    def written_once(self):
        """The project holds exactly the approved content, and the author's one answer is recorded once."""
        self.assertEqual((self.snapshot(), self.git_state()), (self.after, self.git_before))
        decision, = self.decisions()
        self.assertEqual((decision["decision"], decision["report_sha256"], decision["decision_ref"], decision["reason"]),
                         ("accept_and_apply", self.report["report_sha256"], "final:1", "作者回覆"))
        status = self.do("status")
        self.assertEqual((status["state"], status["reverified"]["report_sha256"]), (DONE, self.report["report_sha256"]))
        return status

    @contextmanager
    def terminal(self, during=lambda: None):
        """manual_cli with an author who types what the prompt asks for."""
        self.config.write_text('[approval]\nmode = "manual_cli"\n', encoding="utf-8")
        asked = []

        def typed(prompt):
            asked.append(prompt)
            during()
            return prompt.split("請親自輸入 ")[1].rstrip("：")
        with patch("mah.cli._require_terminal"), patch("builtins.input", typed), patch("builtins.print"):
            yield asked

    def confirmed(self):
        """(exit code, result) of the same line in the author's terminal, where the report is shown as well."""
        shown = []
        with patch("mah.cli.output", shown.append):
            code = main(self.argv("apply", "--task-id", "demo", "--lease", self.lease, *self.answer()))
        return code, shown[-1]

    # ---- Nothing changed
    def test_the_same_tests_run_again_and_one_answer_in_the_terminal_is_enough(self):
        begun = display_time(timestamp(utc_now()))
        with self.terminal() as asked:
            code, done = self.confirmed()
        self.assertEqual((code, done.get("state"), self.runs()), (0, DONE, 2), done)
        self.assertEqual(["APPLY demo" in prompt for prompt in asked], [True])
        status = self.written_once()
        self.assertEqual(done["reverified"], status["reverified"])
        self.assertTrue(begun <= status["reverified"]["verified_at"] <= display_time(timestamp(utc_now())), status)
        self.assertEqual(json.loads(Path(status["report_path"]).read_bytes())["text"], self.report["text"])
        # A lost reply can be repeated. What the author did since then stays.
        self.config.write_text("", encoding="utf-8")
        self.put(self.repo, "src/app.py", b"VALUE = 3  # author\n")
        self.after["src/app.py"] = b"VALUE = 3  # author\n"
        self.assertEqual(self.adopt()["state"], DONE)
        self.assertEqual(self.runs(), 2)
        self.do("apply", *self.answer(ref="final:2"), code=10)
        self.written_once()
        # The record outlives the copies.
        clock = cleanup.utc_now
        with patch.object(cleanup, "utc_now", lambda: clock() + timedelta(days=60)), redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--config", str(self.config), "cleanup", "--apply"]), 0)
        self.assertFalse(self.copy.exists())
        self.assertEqual(self.do("status")["reverified"], status["reverified"])

    def test_the_same_line_goes_on_after_every_kill(self):
        nothing = self.before, []
        self.kill_step("mah.joint_service:_run_tests", "apply", *self.answer())
        self.assertEqual((self.snapshot(), self.decisions()), nothing, "killed while the tests ran")
        self.kill_step("mah.delivery_service:DeliveryService.decide", "apply", *self.answer())
        self.assertEqual((self.snapshot(), self.decisions()), nothing, "killed after the tests had passed")
        # The author edits the project between the new acceptance and the writeback, and takes it back.
        self.put(self.repo, "src/util.py", b"AUTHOR = 1\n")
        self.stopped("apply", *self.answer())
        self.put(self.repo, "src/util.py", self.before["src/util.py"])
        self.kill_step("mah.delivery_service:DeliveryService.decide", "apply", *self.answer(), when="after")
        self.assertEqual((self.snapshot(), len(self.decisions())), (self.before, 1), "killed after the answer was recorded")
        again = self.adopt()
        if again["state"] != DONE:  # As with a report that is still valid, the reply names the step that goes on.
            self.assertIn(" relay recover ", again["next_step"])
            self.do("recover")
        self.written_once()

    def test_before_it_expires_nothing_is_different(self):
        with minutes_from_now(-35):
            self.do("note", "--todo", "作者看過報告之後才寫的")
            done = self.adopt()
            status = self.do("status")
        self.assertEqual((done["state"], self.snapshot(), self.runs()), (DONE, self.after, 1))
        self.assertNotIn("reverified", done)
        self.assertNotIn("reverified", status)

    # ---- Something is different
    def test_a_failed_test_stops_also_when_it_expired_while_the_author_was_reading(self):
        (self.outside / "broken").touch()
        passed, real = [-35], GrantLedger.__init__.__kwdefaults__["clock"]
        with self.terminal(lambda: passed.__setitem__(0, 0)) as asked, patch.dict(
                GrantLedger.__init__.__kwdefaults__, clock=lambda: real() + timedelta(minutes=passed[0])):
            code, failed = self.confirmed()
        self.assertEqual((len(asked), self.runs()), (1, 2), failed)
        self.assertEqual((code, [row["test_id"] for row in failed["failures"]]), (30, ["unit"]))
        self.assertEqual((self.snapshot(), self.decisions()), (self.before, []))
        # The report is used up, even when the same tests would pass now.
        (self.outside / "broken").unlink()
        self.config.write_text("", encoding="utf-8")
        self.stopped("apply", *self.answer())

    def test_any_other_difference_needs_a_new_report(self):
        cases = {
            "project": lambda: self.put(self.repo, "src/util.py", b"AUTHOR = 1\n"),
            "commit": lambda: self.git("-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgSign=false",
                                       "commit", "-q", "--allow-empty", "-m", "other"),
            "copy": lambda: self.put(self.copy, "src/app.py", b"VALUE = 2  # later\n"),
            "ignored file that the report has to name": lambda: self.put(self.copy, "src/result.log", b"x\n"),
            "note that the report has to show": lambda: self.do("note", "--question", "要不要改名"),
        }
        for name, change in cases.items():
            with self.subTest(different=name):
                self.restore()
                change()
                self.assertTrue(self.stopped("apply", *self.answer())["error"])
        with self.subTest(different="not the latest report"):
            self.restore()
            self.stopped("apply", *self.answer(self.older))
            self.assertEqual(self.do("status")["state"], "驗收已過期")

    def test_without_the_author_at_a_terminal_nothing_is_adopted(self):
        self.config.write_text('[approval]\nmode = "manual_cli"\n', encoding="utf-8")
        self.assertIn("互動終端", self.stopped("apply", *self.answer())["error"])


if __name__ == "__main__":
    unittest.main()
