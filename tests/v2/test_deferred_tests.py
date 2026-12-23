"""Staged development checks use the normal isolated-runner transcript."""
from test_team_dev_tests import DevelopmentCase, ONE, TWO, TEST


class DeferredTests(DevelopmentCase):
    def test_delayed_until_second_round(self):
        self.workers[0]["dev_tests"] = [dict(TEST, start_round=2)]
        self.start()
        self.assertIn("第 2 輪起才跑", self.prepared["card_text"])
        (self.controller / "main.txt").write_bytes(b"main")
        self.round(1, TWO, {"two.txt": "second"})
        response = self.round(1, ONE, {"one.txt": "draft"})
        self.assertEqual(response["dev_tests"][0]["reason"], "第 2 輪起才跑")
        self.assertIn("integrate", response["next_step"])
        self.assertNotIn("修正", response.get("message", ""))
        self.assertFalse(self.engines)
        self.assertFalse(self.query("SELECT * FROM team_dev_results"))
        last = self.round(2, ONE, {"one.txt": "ready"})
        self.assertEqual(last["dev_tests"][0]["status"], "passed")
        self.assertEqual(len(self.engines), 1)
        self.assertEqual(self.receive(last["run_id"])["dev_tests"], last["dev_tests"])
        self.assertEqual(len(self.engines), 1)
        self.call("integrate")
        self.call("accept")
        report = self.call("report")
        self.assertIn("第 2 輪起才跑", report["text"])
        self.assertEqual(self.call("report"), report)

    def test_invalid_round(self):
        for value in (True, 0, 3, "2", 1.5):
            self.workers[0]["dev_tests"] = [dict(TEST, start_round=value)]
            self.assertIn("start_round", self.prepare(code=2)["error"])
