"""Interrupt a synthetic container at each point around the two release checks."""
from datetime import datetime
import unittest
from unittest.mock import patch

import test_team_dev_tests as fixtures
from mah import collaboration


class ContainerReleaseTests(unittest.TestCase):
    def interrupt(self, cause):
        for stage in ("create", "inspect", "probe", "test"):
            with self.subTest(stage=stage):
                c = fixtures.DevelopmentTests()
                self.addCleanup(c.doCleanups)
                c.setUp()
                c.workers[0]["dev_tests"].append(fixtures.TEST | dict(test_id="later"))
                c.start()
                rid = c.dispatch(1, fixtures.ONE, {"one.txt": "first"})["run_id"]
                status = c.call("status")
                expiry = datetime.fromisoformat(status["grant_expires_at"])

                def fail(manager, *, run_id, **kw):
                    invocation = (manager.root / run_id / "invocation.json").read_bytes()
                    manager.record_write_not_started(run_id, invocation, dict(errno=2, winerror=None))

                def on_step(step):
                    if step != stage:
                        return
                    if cause == "handoff":
                        c.call("handoff", "--to", "next", "--operation-id", "move")
                    elif cause == "close":
                        c.ledger.close(status["grant_id"])
                    elif cause == "expire":
                        c.ledger.clock = lambda: expiry
                    else:
                        with patch.object(collaboration, "_run_offline_writer", fail):
                            c.dispatch(1, fixtures.TWO, {}, code=30)

                c.hook = on_step
                code = {"handoff": 10, "expire": 12, "close": 12, "peer": 0}[cause]
                with patch("mah.cli.GrantLedger", return_value=c.ledger):
                    response = c.receive(rid, code=code)
                engine, = c.engines
                self.assertEqual(engine.steps.count("start"), int(stage in ("probe", "test")))
                self.assertEqual(engine.steps.count("test"), int(stage == "test"))
                self.assertEqual(engine.steps[-1], "rm")
                row, = c.query("SELECT * FROM team_dev_containers")
                self.assertTrue(row["removed_at"])
                results = c.query("SELECT * FROM team_dev_results")
                if cause == "peer":
                    self.assertEqual(len(results), 2)
                    tests = response["dev_tests"]
                    self.assertEqual([t["status"] for t in tests],
                                     ["passed" if stage == "test" else "not_run", "not_run"])
                    self.assertIn("同伴", tests[-1]["reason"])
                    self.assertEqual(response["stop_reason"], "failed")
                else:
                    self.assertEqual(results, [])
                    self.assertIn({"handoff": "現在由 next 負責", "expire": "過期", "close": "關閉"}[cause], response["error"])
                self.doCleanups()

    def test_handoff(self):
        self.interrupt("handoff")

    def test_expiration(self):
        self.interrupt("expire")

    def test_closure(self):
        self.interrupt("close")

    def test_peer_failure(self):
        self.interrupt("peer")
