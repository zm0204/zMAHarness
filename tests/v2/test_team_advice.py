from test_team_dev_tests import DevelopmentCase, ONE, TWO


class AdviceTests(DevelopmentCase):
    def test_advice_only(self):
        self.workers[0]["max_rounds"] = 3
        self.start()
        self.round(1, TWO, {"two.txt": "peer"})
        (self.controller / "main.txt").write_bytes(b"main")
        self.code = 1
        failed = self.round(1, ONE, {"one.txt": "a"})
        self.assertIn("status", failed["next_step"])
        self.assertIn("--round 2", failed["message"])
        self.code = 0
        passed = self.round(2, ONE, {"one.txt": "b"})
        self.assertIn("integrate", passed["next_step"])
        self.assertIn("程式", passed["message"])
        self.code = 1
        last = self.round(3, ONE, {"one.txt": "c"})
        self.assertIn("用完", last["message"])
        self.assertIn("status", last["next_step"])
        self.assertEqual(self.call("integrate")["gate"], "ready")
