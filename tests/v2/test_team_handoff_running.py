"""Worker launch, observation and competing controller commands with an offline Writer."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import sleep
from unittest.mock import patch

from mah import cli, collaboration, team_plan, team_service
from mah.config import load_config
from mah.ledger import GrantLedger, LedgerError
from mah.run_manager import RunManager
from test_team_service import TeamCase


BRIEF = dict(kind="requirement", summary="Order", detail="Sort rows", approval_ref="brief")


class TeamHandoffRunningTests(TeamCase):
    def setUp(self):
        super().setUp()
        # Keep the serial handoff contract for a downstream Worker.
        self.workers[1]["depends"] = ["worker-1"]
        self.start()

    def transfer(self, code=0):
        return self.call("handoff", "--to", "second", "--operation-id", "move-1", code=code)

    @staticmethod
    def without_clock(status):
        """The elapsed seconds of a running Worker keep changing. Everything else must not."""
        return status | dict(runs=[{k: v for k, v in run.items() if k != "progress"} for run in status["runs"]])

    def test_running_transfer_observes_then_collects_once(self):
        self.publish(BRIEF, "brief")
        self.round(1, "worker-1", {"one.txt": "sorted"},
                   posts=[dict(kind="ambiguity", parent="sample:1", summary="Order of ties?")])
        resume = self.root / "resume"
        # Keep the synthetic child alive at its first poll, independent of machine speed.
        script = ("import time, pathlib\n"
                  f"while not pathlib.Path({str(resume)!r}).exists(): time.sleep(0.01)\n"
                  + collaboration._OFFLINE_JOINT_WORKER)

        def during_wait(delay):
            if not resume.exists():
                sent = self.transfer()
                self.common = ["--task-id", "sample", "--controller-id", "second", "--lease", sent["lease"]]
                self.assertEqual(self.call("takeover")["next"], "observe")
                before = self.without_clock(self.call("status"))
                run = before["runs"][-1]
                self.assertEqual(run["state"], "RUNNING")
                self.dispatch(1, "worker-2", {}, code=10)
                self.call("accept-worker", "--run-id", run["run_id"], code=10)
                self.call("integrate", code=10)
                self.call("post", "--request-id", "spec", "--body-file", self.json_file(BRIEF), code=10)
                decision = dict(kind="user_decision", parent="sample:3", summary="Stable")
                self.call("decide", "--decision-ref", "tie", "--body-file", self.json_file(decision), code=10)
                self.assertEqual(self.without_clock(self.call("status")), before)
                resume.touch()
            sleep(delay)

        with (patch.object(collaboration, "_OFFLINE_JOINT_WORKER", script),
              patch.object(collaboration, "sleep", during_wait),
              patch.object(collaboration, "_spawn_offline_writer", wraps=collaboration._spawn_offline_writer) as spawn):
            self.dispatch(1, "worker-2", {"two.txt": "sorted"}, code=31)
            run = self.call("status")["runs"][-1]
            self.assertEqual(run["state"], "COLLECTING")
            self.assertEqual(self.call("takeover")["next"], "accept_worker")
            self.cli("team", "accept-worker", "--task-id", "sample", "--controller-id", "lead",
                     "--run-id", run["run_id"], code=10)
            self.assertTrue(self.call("accept-worker", "--run-id", run["run_id"])["received"])
            self.assertEqual(self.call("status")["workers"]["worker-2"]["used"], 1)
            spawn.assert_called_once()

    def test_defer_until_launch_confirmed(self):
        for obj, name, state in ((team_plan, "derive_round", "unreserved"),
                                 (GrantLedger, "check_and_reserve", "RESERVED"),
                                 (RunManager, "prepare", "PREPARED"),
                                 (RunManager, "claim_launch", "LAUNCHING")):
            original = getattr(obj, name)

            def interrupt(*args, **kwargs):
                original(*args, **kwargs)
                raise KeyboardInterrupt

            with self.subTest(state=state):
                with patch.object(obj, name, interrupt), self.assertRaises(KeyboardInterrupt):
                    self.dispatch(1, "worker-1", {})
                before = self.call("status")
                self.assertEqual(before["runs"][0]["state"], state)
                self.transfer(code=30)
                self.assertEqual(self.call("status"), before)

    def test_unknown_submission_stops_transfer_and_retry(self):
        writer = collaboration._run_offline_writer

        def interrupt(*args, **kwargs):
            return writer(*args, **(kwargs | dict(scenario="interrupted")))

        with patch.object(collaboration, "_run_offline_writer", interrupt):
            self.dispatch(1, "worker-1", {}, code=30)
        before = self.call("status")
        self.assertEqual(before["runs"][0]["state"], "SUBMISSION_UNKNOWN")
        with patch.object(collaboration, "_spawn_offline_writer", side_effect=AssertionError("duplicate launch")):
            self.transfer(code=10)
            self.dispatch(1, "worker-1", {}, code=10)
        self.assertEqual(self.call("status"), before)

    def test_only_one_competing_handoff_commits(self):
        barrier = Barrier(2)
        config = load_config(self.config)

        def compete(to):
            args = cli.parser().parse_args(["team", "handoff", *self.common, "--to", to, "--operation-id", to])
            barrier.wait(timeout=15)
            try:
                return cli.team_command(self.manager, config, args)
            except LedgerError as exc:
                self.assertIn(exc.code, (10, 30))
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            winner, = filter(None, pool.map(compete, ("second", "third")))
        view = self.call("takeover", "--controller-id", winner["controller"], "--lease", winner["lease"])
        self.assertEqual(view["epoch"], 1)
        self.assertEqual(view["lease"], winner["lease"])

    def test_publication_and_launch_hold_their_fences(self):
        for obj, name in ((team_service, "_publish"), (RunManager, "claim_launch")):
            original = getattr(obj, name)

            def contend(*args, **kwargs):
                self.transfer(code=30)
                return original(*args, **kwargs)

            with patch.object(obj, name, side_effect=contend, autospec=True) as protected:
                if name == "_publish":
                    self.publish(BRIEF, "brief")
                else:
                    self.dispatch(1, "worker-1", {"one.txt": "sorted"})
                protected.assert_called_once()
        self.transfer()
