"""Every relay step can be killed. The next run continues or stops safely, and nothing half done looks finished."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

from mah import relay, relay_copy
from relay_fixture import REPO, RelayCase

# Runs one relay command and ends the process, without any cleanup, before or after the chosen call.
KILLED = """
import importlib, os, sys
module, name, when, nth, *argv = sys.argv[1:]
owner = importlib.import_module(module)
*path, name = name.split(".")
for part in path:
    owner = getattr(owner, part)
real, seen = getattr(owner, name), [0]
def hooked(*args, **kwargs):
    seen[0] += 1
    if when == "before" and seen[0] == int(nth):
        os._exit(77)
    result = real(*args, **kwargs)
    if when == "after" and seen[0] == int(nth):
        os._exit(77)
    return result
setattr(owner, name, hooked)
from mah.cli import main
sys.exit(main(argv))
"""


class InterruptCase(RelayCase):
    def environment(self):
        return os.environ | {"PYTHONPATH": str(REPO), "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}

    def killed(self, target, *args, when="before", nth=1):
        module, name = target.split(":")
        done = subprocess.run([sys.executable, "-B", "-c", KILLED, module, name, when, str(nth), *self.argv(*args)],
                              env=self.environment(), cwd=self.root, capture_output=True, timeout=120)
        self.assertEqual(done.returncode, 77, done.stdout.decode("utf-8", "replace") + done.stderr.decode("utf-8", "replace"))

    def kill_step(self, target, action, *extra, **options):
        self.killed(target, action, "--task-id", "demo", "--lease", self.lease, *extra, **options)


class StartAndTakeoverTests(InterruptCase):
    def test_start_can_be_repeated_after_a_kill(self):
        args = ("start", "--repo", self.repo, "--task-id", "demo", "--task-file", self.task, "--plan-file", self.plan,
                "--dir", "src")
        for target, when in (("mah.relay_copy:write", "after"), ("mah.relay_ledger:_insert", "before")):
            with self.subTest(target=target):
                self.killed(target, *args, when=when)
                self.assertEqual(self.mah("list")["tasks"], [])
        self.begin()
        self.assertEqual((self.copy / "src/app.py").read_bytes(), b"VALUE = 1\n")

    def test_takeover_can_be_repeated_after_a_kill(self):
        self.begin()
        self.edit()
        args = ("takeover", "--task-id", "demo", "--from-turn", 1, "--controller", "bravo")
        for target in ("mah.relay_copy:clone", "mah.relay_ledger:_insert"):
            with self.subTest(target=target):
                self.killed(target, *args, when="after" if "clone" in target else "before")
                self.assertEqual(self.view().turn, 1)
        self.put(self.copy, "src/app.py", b"VALUE = 2  # later\n")
        self.take(1)
        self.assertEqual((self.copy / "src/app.py").read_bytes(), b"VALUE = 2  # later\n")
        self.assertEqual(sorted(p.name for p in self.copy.parent.iterdir()), ["turn-1", "turn-2"])

    def test_two_processes_taking_over_at_once_have_one_winner(self):
        self.begin()
        self.edit()
        names = ("bravo", "charlie", "delta")
        running = [subprocess.Popen([sys.executable, "-B", "-m", "mah", *self.argv(
            "takeover", "--task-id", "demo", "--from-turn", 1, "--controller", name)], env=self.environment(),
            cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for name in names]
        results = {}
        for name, process in zip(names, running):
            out, err = process.communicate(timeout=120)
            results[name] = (process.returncode, json.loads(out), err)
        winners = [name for name, (code, _, _) in results.items() if code == 0]
        self.assertEqual(len(winners), 1, results)
        for name, (code, result, _) in results.items():
            if name not in winners:
                self.assertEqual(code, 10)
                self.assertIn(f"由 {winners[0]} 接走", result["error"])
        view = self.view()
        self.assertEqual((view.turn, view.controller), (2, winners[0]))
        self.assertTrue(view.holds(results[winners[0]][1]["lease"]))

    def test_contenders_that_pass_the_lock_still_have_one_winner(self):
        self.begin()
        observed = self.view()
        for name in ("bravo", "charlie"):
            payload = dict(turn=2, controller=name, copy="turn-2", lease_sha256="0" * 64, previous="alpha")
            if name == "bravo":
                relay.journal.take(self.manager.ledger, observed, payload)
            else:
                with self.assertRaisesRegex(relay.journal.Replaced, "由 bravo 接走"):
                    relay.journal.take(self.manager.ledger, observed, payload)

    def test_takeover_waits_for_a_running_step_and_keeps_its_result(self):
        self.begin()
        self.edit()
        entered, release, real = threading.Event(), threading.Event(), relay.joint_service._run_tests
        outcome = {}

        def slow(*args, **kwargs):
            entered.set()
            release.wait(60)
            return real(*args, **kwargs)
        manager, lease = self.manager, self.lease
        with patch.object(relay.joint_service, "_run_tests", slow):
            worker = threading.Thread(target=lambda: outcome.update(relay.verify(manager, "demo", lease)))
            worker.start()
            try:
                self.assertTrue(entered.wait(60))
                busy = self.take(1, code=30)
                self.assertIn("正在驗收（alpha）", busy["error"])
                self.assertIn("--from-turn 1", busy["next_step"])
                self.do("verify", code=30)
                self.assertEqual(self.view().turn, 1)
            finally:
                release.set()
                worker.join(60)
        self.assertEqual(outcome["tests"][0]["status"], "passed")
        run_id = self.view().submitted["run_id"]
        taken = self.take(1)
        self.assertTrue(taken["last_test"]["independent"])
        self.assertIn(" relay report ", taken["next_step"])
        self.do("verify")
        self.assertEqual(self.view().submitted["run_id"], run_id)
        self.assertEqual(self.decide("apply", self.do("report"))["state"], "已寫回")


    def test_takeover_waits_for_a_running_writeback(self):
        self.begin()
        report = self.to_report()
        entered, release, real = threading.Event(), threading.Event(), relay.safe_apply._install
        outcome = {}

        def slow(folder, plan, number):
            if number == 1:
                entered.set()
                release.wait(60)
            return real(folder, plan, number)
        manager, lease = self.manager, self.lease
        with patch.object(relay.safe_apply, "_install", slow):
            worker = threading.Thread(target=lambda: outcome.update(relay.apply(
                manager, "demo", lease, report_sha256=report["report_sha256"], decision_ref="final:1", reason="x")))
            worker.start()
            try:
                self.assertTrue(entered.wait(60))
                self.assertIn("正在寫回（alpha）", self.take(1, code=30)["error"])
                self.do("recover", code=30)
            finally:
                release.set()
                worker.join(60)
        self.assertEqual(outcome["state"], "已寫回")
        self.assertIn("已經結束", self.take(1, code=10)["error"])
        self.assertEqual((self.repo / "src/new/extra.py").read_bytes(), b"EXTRA = 1\nMORE = 2\n")


class VerifyKillTests(InterruptCase):
    def check(self, target, when="before", nth=1, *, same=None):
        """Kill acceptance, let the next AI take over, and carry the work through to the project."""
        self.begin()
        self.edit()
        self.kill_step(target, "verify", when=when, nth=nth)
        first = self.view().submitted
        self.do("report", code=10)
        taken = self.take(1)
        self.assertIn("驗收中斷" if same is not None else "", taken["state"])
        self.do("verify")
        if same is not None:
            self.assertEqual(self.view().submitted["run_id"] == first["run_id"], same)
        # An interrupted attempt must not block other work on this computer.
        self.assertEqual(self.manager.status(), [])
        self.assertEqual(self.decide("apply", self.do("report"))["state"], "已寫回")
        self.assertEqual((self.repo / "src/app.py").read_bytes(), b"VALUE = 2\n")

    def test_before_the_run_is_reserved(self):
        self.check("mah.ledger:GrantLedger.check_and_reserve", same=False)

    def test_after_the_run_is_reserved(self):
        self.check("mah.run_manager:RunManager.claim_launch", same=False)

    def test_before_the_copy_step_is_recorded(self):
        self.check("mah.run_manager:RunManager.mark_running", same=False)

    def test_while_the_copy_step_is_released(self):
        self.check("mah.run_manager:RunManager.mark_write_releasing", when="after", same=False)

    def test_before_collection(self):
        self.check("mah.delivery_service:DeliveryService.collect", same=True)

    def test_during_collection(self):
        self.check("mah.delivery_artifact:_roundtrip", same=False)

    def test_before_the_check_finishes(self):
        self.check("mah.delivery_protocol.runner:run_gate", same=True)

    def test_during_the_independent_tests(self):
        self.check("mah.joint_service:_run_tests", when="after", same=True)

    def test_after_the_result_is_recorded(self):
        self.begin()
        self.edit()
        self.kill_step("mah.relay:_record_test", "verify")
        run_id = self.view().submitted["run_id"]
        self.assertIn(" relay report ", self.take(1)["next_step"])
        self.do("verify")
        self.assertEqual(self.view().submitted["run_id"], run_id)


class ApplyKillTests(InterruptCase):
    def setUp(self):
        super().setUp()
        self.before = self.snapshot()
        self.begin()
        self.report = self.to_report()

    def kill_apply(self, target, **options):
        self.kill_step(target, "apply", "--report-sha256", self.report["report_sha256"], "--decision-ref", "final:1",
                       "--reason", "作者回覆", **options)

    def test_kill_between_files_is_undone_by_the_next_ai(self):
        self.kill_apply("mah.safe_apply:_install", when="after", nth=2)
        self.assertNotEqual(self.snapshot(), self.before)
        self.put(self.repo, "docs/author.md", b"later\n")
        taken = self.take(1)
        self.assertEqual(taken["state"], "寫回中斷")
        self.assertIn(" relay recover ", taken["next_step"])
        for action in ("test", "verify", "report"):
            self.assertIn(" relay recover ", self.do(action, code=10)["next_step"])
        self.do("recover")
        self.assertEqual(self.snapshot(), self.before | {"docs/author.md": b"later\n"})
        self.assertFalse((self.repo / "src/new").exists())
        # The work itself is not lost. A new acceptance and a new decision finish it.
        self.do("recover", code=10)
        self.do("verify")
        self.assertEqual(self.decide("apply", self.do("report"), ref="final:2")["state"], "已寫回")

    def test_kill_inside_one_replacement_is_undone(self):
        self.kill_apply("mah.safe_apply:_take", when="after")
        self.assertFalse((self.repo / "src/app.py").exists())
        self.do("recover")
        self.assertEqual(self.snapshot(), self.before)

    def test_recovery_can_be_killed_too(self):
        self.kill_apply("mah.safe_apply:_install", when="after", nth=2)
        self.kill_step("mah.safe_apply:_undo", "recover", when="after")
        self.assertEqual(self.do("status")["state"], "寫回中斷")
        self.do("recover")
        self.assertEqual(self.snapshot(), self.before)
        self.assertFalse((self.repo / "src/new").exists())

    def test_recovery_keeps_later_edits_and_files_of_the_author(self):
        self.kill_apply("mah.safe_apply:_install", when="after", nth=2)
        self.put(self.repo, "src/app.py", b"VALUE = 7  # author\n")
        self.put(self.repo, "src/new/mine.py", b"MINE = 1\n")
        result = self.do("recover")
        self.assertIn("src/app.py", result["message"])
        self.assertEqual((self.repo / "src/app.py").read_bytes(), b"VALUE = 7  # author\n")
        self.assertEqual((self.repo / "src/new/mine.py").read_bytes(), b"MINE = 1\n")
        self.assertFalse((self.repo / "src/new/extra.py").exists())

    def test_adopted_but_not_started_writeback_continues_without_asking_again(self):
        self.kill_apply("mah.relay:_write")
        self.assertEqual(self.snapshot(), self.before)
        taken = self.take(1)
        self.assertEqual(taken["state"], "已採納，還沒開始寫回")
        self.assertEqual(self.do("recover")["state"], "已寫回")
        self.assertEqual((self.repo / "src/new/extra.py").read_bytes(), b"EXTRA = 1\nMORE = 2\n")

    def test_kill_while_preparing_backups_leaves_the_project_untouched(self):
        self.kill_apply("mah.safe_apply:_backup")
        self.assertEqual(self.snapshot(), self.before)
        self.do("recover")
        self.assertEqual(self.do("status")["state"], "寫回已撤回")
        self.assertEqual(self.snapshot(), self.before)

    def test_kill_before_the_final_record_does_not_look_finished(self):
        self.kill_apply("mah.safe_apply:_guard", nth=3)
        self.assertEqual(self.do("status")["state"], "寫回中斷")
        self.do("recover")
        self.assertEqual(self.snapshot(), self.before)

    def test_leftovers_of_an_interrupted_takeover_are_never_mistaken_for_a_turn(self):
        leftover = self.copy.with_name("turn-2")
        relay_copy.clone(self.copy, leftover, self.repo)
        Path(leftover / "src/app.py").write_bytes(b"STALE\n")
        self.take(1)
        self.assertEqual((self.copy / "src/app.py").read_bytes(), b"VALUE = 2\n")


if __name__ == "__main__":
    unittest.main()
