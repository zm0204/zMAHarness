"""The author gives up a relay that nobody will finish. It ends without acceptance and without a writeback."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
import io
import json
import sqlite3
import unittest
from unittest.mock import patch

from mah import cleanup, relay
from mah.cli import main
from relay_fixture import FAKE_SECRET, REPO, RelayCase

ANSWER = ("--decision-ref", "final:stop", "--reason", "作者說不做了")
ENDED = "作者已放棄"


class AbandonTests(RelayCase):
    def setUp(self):
        super().setUp()
        self.project = self.snapshot(), self.git_state()

    def abandon(self, *answer, code=0, **options):
        result = self.do("abandon", *(answer or ANSWER), code=code, **options)
        self.assertEqual((self.snapshot(), self.git_state()), self.project)  # The project is never touched.
        return result

    def ledger(self):
        with sqlite3.connect(self.state / "ledger.sqlite3") as db:
            return list(db.iterdump())

    def open_tasks(self, *extra):
        return {row["task_id"]: row["state"] for row in self.mah("list", *extra)["tasks"]}

    def cleaned(self, *args):
        clock, out = cleanup.utc_now, io.StringIO()
        with patch.object(cleanup, "utc_now", lambda: clock() + timedelta(days=60)), redirect_stdout(out):
            self.assertEqual(main(["--config", str(self.config), "cleanup", *args]), 0)
        row, = [row for row in json.loads(out.getvalue())["relays"] if row.get("task_id") == "demo"]
        return row

    def test_unfinished_work_can_be_ended_and_stays_on_disk(self):
        self.begin()
        self.edit()
        kept = self.snapshot(self.copy)
        self.assertEqual(self.abandon()["state"], ENDED)
        self.assertEqual(self.snapshot(self.copy), kept)
        self.assertEqual(self.do("status")["state"], ENDED)
        self.assertEqual(self.open_tasks(), {})
        self.assertEqual(self.open_tasks("--all"), {"demo": ENDED})

    def test_nothing_goes_on_afterwards(self):
        self.begin()
        report = self.to_report()
        self.abandon()
        before = self.ledger()
        for action, extra in (("test", ()), ("verify", ()), ("report", ()), ("note", ("--done", "x")),
                              ("rebase", ("--reason", "x"))):
            with self.subTest(action=action):
                self.assertIn("已經結束", self.do(action, *extra, code=10)["error"])
        self.assertIn("已經結束", self.take(1, code=10)["error"])
        self.decide("apply", report, code=10)  # A report from before the end is worth nothing.
        self.assertEqual((self.ledger(), self.snapshot()), (before, self.project[0]))

    def test_an_accepted_result_can_be_given_up_before_it_is_adopted(self):
        self.begin()
        self.to_report()
        self.assertEqual(self.abandon()["state"], ENDED)

    def test_an_unfinished_writeback_comes_first(self):
        self.begin()
        report = self.to_report()
        with patch.object(relay, "_write", side_effect=OSError("stop")):
            self.decide("apply", report, code=2)
        before = self.ledger()
        self.assertIn(" relay recover ", self.abandon(code=10)["next_step"])
        self.assertEqual(self.ledger(), before)

    def test_a_task_that_ended_otherwise_stays_as_it_is(self):
        self.begin()
        self.decide("reject", self.to_report())
        before = self.ledger()
        self.abandon(code=10)
        self.assertEqual((self.ledger(), self.do("status")["state"]), (before, "作者已拒絕"))

    def test_the_same_answer_again_changes_nothing_and_another_one_is_refused(self):
        self.begin()
        self.abandon()
        before = self.ledger()
        self.assertEqual(self.abandon()["state"], ENDED)
        self.abandon("--decision-ref", "final:other", "--reason", "作者說不做了", code=10)
        self.abandon("--decision-ref", "final:stop", "--reason", "別的理由", code=10)
        self.assertEqual(self.ledger(), before)

    def test_only_the_current_holder_can_record_it(self):
        self.begin()
        old = self.lease
        self.take(1)
        before = self.ledger()
        self.assertIn("bravo", self.abandon(code=10, lease=old)["error"])
        self.assertEqual(self.ledger(), before)
        self.abandon()

    def test_the_answer_of_the_author_is_required_and_never_holds_a_secret(self):
        self.begin()
        before = self.ledger()
        for answer in (("--decision-ref", "final:stop", "--reason", "  "),
                       ("--decision-ref", "stop", "--reason", "x"),
                       ("--decision-ref", "final:stop", "--reason", "x" * 501),
                       ("--decision-ref", "final:stop", "--reason", "x " + FAKE_SECRET)):
            with self.subTest(answer=answer[1]):
                self.assertNotIn(FAKE_SECRET, json.dumps(self.abandon(*answer, code=2)))
        self.assertEqual(self.ledger(), before)

    def test_manual_mode_needs_the_author_in_a_terminal(self):
        self.begin()
        self.config.write_text('[approval]\nmode = "manual_cli"\n', encoding="utf-8")
        before = self.ledger()
        self.assertIn("互動終端", self.abandon(code=10)["error"])
        self.assertEqual(self.ledger(), before)
        seen = []

        def typed(prompt):
            seen.append(prompt)
            return prompt.split("請親自輸入 ")[1].rstrip("：")
        with patch("mah.cli._require_terminal"), patch("builtins.input", typed), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(main(self.argv("abandon", "--task-id", "demo", "--lease", self.lease, *ANSWER)), 0)
        self.assertIn("ABANDON demo", seen[0])
        self.assertEqual(self.do("status")["state"], ENDED)

    def test_cleanup_treats_it_as_finished_but_asks_about_unwritten_work(self):
        self.begin()
        self.edit()
        self.assertEqual(self.cleaned("--apply")["reason"], "relay_open")
        self.abandon()
        row = self.cleaned("--apply")
        self.assertEqual((row["action"], row["reason"]), ("keep", "relay_unwritten"))
        self.assertTrue((self.copy / "src/new/extra.py").is_file())
        digest = row["discard_command"].split("--discard-relay ")[1].split()[0]
        self.assertEqual(self.cleaned("--apply", "--discard-relay", digest)["action"], "deleted")
        self.assertFalse(self.copy.exists())
        self.assertEqual(self.do("status")["state"], ENDED)

    def test_the_guide_explains_it(self):
        guide = (REPO / ".agents/skills/zmaharness/references/relay.md").read_text(encoding="utf-8")
        self.assertIn("relay abandon", guide)


if __name__ == "__main__":
    unittest.main()
