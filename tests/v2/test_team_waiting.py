"""Controller commands wait for a short check on the same task, then say who is busy."""
from contextlib import ExitStack
import threading
import time
from unittest.mock import patch

from mah import joint_handoff, team_handoff, team_service
from test_team_service import TeamCase

ONE, TWO = "worker-1", "worker-2"
MESSAGE = dict(kind="message", parent="sample:1", summary="hello")


class WaitingTests(TeamCase):
    def busy(self, seconds, *, board=False, doing="worker-2 第 1 輪派工"):
        """Another holder of the same lock, exactly as a finishing dispatch takes it."""
        ready = threading.Event()

        def hold():
            with team_handoff.command_lock(self.manager, "sample", doing, task=not board, board=board):
                ready.set()
                time.sleep(seconds)

        thread = threading.Thread(target=hold)
        thread.start()
        self.addCleanup(thread.join)
        self.assertTrue(ready.wait(10))
        return thread

    def occupied(self):
        """The same lock, held for longer than the limit."""
        stack = self.enterContext(ExitStack())
        stack.enter_context(joint_handoff._writer(self.manager, "sample", doing="worker-2 第 1 輪派工"))
        stack.enter_context(patch.object(team_handoff, "DISPATCH_WAIT_SECONDS", 0.2))
        return stack

    def waits(self, action, *args, board=False):
        thread = self.busy(0.6, board=board)
        result = self.call(action, *args)
        self.assertFalse(thread.is_alive())
        return result

    def refuses(self, action, *args):
        before = self.ledger.database.read_bytes()
        with self.occupied():
            result = self.call(action, *args, code=30)
        self.assertIn("worker-2 第 1 輪派工", result["error"])
        self.assertIn("什麼都沒做", result["error"])
        self.assertIn("重送同一個指令", result["error"])
        self.assertNotIn("busy", result["error"])
        self.assertEqual(self.ledger.database.read_bytes(), before)

    def test_every_controller_command_waits_then_refuses_without_changes(self):
        self.start()
        run = self.dispatch(1, ONE, {"one.txt": "one"})["run_id"]
        steps = [("accept-worker", "--run-id", run)]
        with self.occupied():
            self.assertEqual(self.call("status")["discussion"]["unprocessed"], [run])
        for step in steps:
            self.refuses(*step)
            self.assertTrue(self.waits(*step)["received"])
        post = ("post", "--request-id", "hello", "--body-file", self.json_file(MESSAGE))
        self.assertEqual(self.waits(*post, board=True)["ref"], "sample:2")
        self.round(1, TWO, {"two.txt": "two"})
        self.waits("post", "--request-id", "ask", "--body-file",
                   self.json_file(dict(kind="ambiguity", parent="sample:1", summary="which?")), board=True)
        self.waits("decide", "--decision-ref", "answer", "--body-file",
                   self.json_file(dict(kind="user_decision", parent="sample:3", summary="this")), board=True)
        (self.controller / "main.txt").write_bytes(b"main")
        for action in ("integrate", "accept", "report"):
            with self.subTest(action=action):
                self.refuses(action)
                result = self.waits(action)
        decision = ("--report-sha256", result["report_sha256"], "--decision-ref", "final:yes", "--reason", "ok")
        self.refuses("apply", *decision)
        self.assertEqual(self.waits("apply", *decision)["stage"], "completed")
        self.assertEqual((self.repo / "one.txt").read_bytes(), b"one")

    def test_handoff_and_takeover_wait(self):
        self.start()
        move = ("handoff", "--to", "second", "--operation-id", "move")
        self.refuses(*move)
        sent = self.waits(*move)
        self.common = ["--task-id", "sample", "--controller-id", "second"]
        self.refuses("takeover")
        self.assertEqual(self.waits("takeover")["lease"], sent["lease"])
        self.common += ["--lease", sent["lease"]]
        post = ("post", "--request-id", "hello", "--body-file", self.json_file(MESSAGE))
        self.refuses(*post)
        self.assertTrue(self.waits(*post)["ref"])

    def test_unknown_holder_is_not_guessed(self):
        self.start()
        with self.busy_forever(doing=""), patch.object(team_handoff, "DISPATCH_WAIT_SECONDS", 0.1):
            error = self.call("handoff", "--to", "second", "--operation-id", "move", code=30)["error"]
        self.assertIn("另一個操作", error)

    def busy_forever(self, doing):
        # An earlier named holder that stopped without a clean release must not be blamed.
        with joint_handoff._writer(self.manager, "sample", doing="worker-1 第 1 輪派工"):
            stale = {p: p.read_bytes() for p in (self.root / "state/joint-locks").iterdir() if p.suffix != ".lock"}
        self.assertTrue(stale)
        for path, raw in stale.items():
            path.write_bytes(raw)
        return joint_handoff._writer(self.manager, "sample", doing=doing)

    def test_dispatch_that_cannot_finish_points_to_the_existing_run(self):
        self.start()
        release = team_handoff.DispatchLock.mark_write_releasing
        with ExitStack() as held:
            def contend(*args, **kwargs):
                release(*args, **kwargs)
                held.enter_context(joint_handoff._writer(self.manager, "sample", doing="主控收件"))
                held.enter_context(patch.object(team_handoff, "DISPATCH_WAIT_SECONDS", 0.1))

            with patch.object(team_handoff.DispatchLock, "mark_write_releasing", contend):
                error = self.dispatch(1, ONE, {"one.txt": "one"}, code=30)["error"]
        self.assertIn("主控收件", error)
        self.assertIn("accept-worker", error)
        self.assertNotIn("什麼都沒做", error)
        run, = self.call("status")["runs"]
        self.assertTrue(self.call("accept-worker", "--run-id", run["run_id"])["received"])

    def test_transferred_controller_waits_for_the_peer_exit_record(self):
        self.start()
        run = self.dispatch(1, ONE, {"one.txt": "one"})["run_id"]
        sent = self.call("handoff", "--to", "second", "--operation-id", "move")
        self.common = ["--task-id", "sample", "--controller-id", "second", "--lease", sent["lease"]]
        parent, seen = team_service._parent, []

        def pending(*args, **kwargs):
            seen.append(kwargs["action"])
            if len(seen) < 3:
                raise team_handoff._ExitPending(30, "pending")
            return parent(*args, **kwargs)

        with patch.object(team_service, "_parent", pending):
            self.assertTrue(self.call("accept-worker", "--run-id", run)["received"])
        self.assertEqual(seen, ["accept-worker"] * 3)
