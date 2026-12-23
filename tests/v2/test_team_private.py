import sys
from pathlib import Path
from test_team_dev_tests import DevelopmentCase, ONE, TWO


class PrivateAcceptanceTests(DevelopmentCase):
    name = "hidden_oracle.py"
    secret = "PRIVATE_CHECK_78345"

    def prepare(self, plan=None, code=0):
        (self.repo / self.name).write_text(f'print("{self.secret}")', encoding="utf-8")
        return self.call("prepare", "--repo", self.repo, "--task-file", self.task, "--controller-file", "main.txt",
                         "--workers-file", self.json_file(self.workers), "--plan-file", self.json_file(
                             [dict(test_id="oracle", argv=[sys.executable, "-I", "-B", self.name])]),
                         "--acceptance-only-file", self.name, *getattr(self, "extra", []), code=code)

    def test_conflicts(self):
        self.extra = ["--shared-file", self.name]
        self.assertIn("重複", self.prepare(code=2)["error"])
        self.extra = []
        self.workers[0]["dev_tests"][0] = dict(test_id="unit", path=self.name)
        self.assertIn("dev_tests", self.prepare(code=2)["error"])

    def test_visible_reference(self):
        (self.repo / "main.txt").write_text("see " + self.name, encoding="utf-8")
        self.assertIn("獨立驗收", self.prepare(code=2)["error"])

    def test_indirect_disclosure(self):
        self.start()
        for value in (self.name, self.secret, f'print("{self.secret}")'):
            body = dict(kind="message", parent="sample:1", summary=value)
            result = self.call("post", "--request-id", "leak", "--body-file", self.json_file(body), code=2)
            self.assertIn("獨立驗收", result["error"])
        result = self.call("dispatch", "--worker", ONE, "--round", 1, "--instructions", self.name,
                           "--edits-file", self.json_file({}), code=2)
        self.assertIn("獨立驗收", result["error"])
        self.assertEqual(self.call("status")["workers"][ONE]["used"], 0)

    def test_source(self):
        self.start()
        (self.repo / self.name).write_bytes(b"changed")
        self.assertIn("來源", self.dispatch(1, ONE, {"one.txt": "first"}, code=10)["error"])

    def test_isolation_and_integration(self):
        self.start()
        self.assertIn("Worker 看不到", self.prepared["card_text"])
        self.assertIn(self.secret, (self.controller / self.name).read_text())
        self.code = 1
        self.output = (self.name + self.secret).encode()
        for number, role, path in ((1, ONE, "one.txt"), (2, ONE, "one.txt"), (1, TWO, "two.txt")):
            result = self.round(number, role, {path: str(number)})
            rid = result["run_id"]
            task = self.task_text(rid)
            self.assertIn("另有獨立驗收", task)
            self.assertNotIn(self.name, task)
            self.assertNotIn(self.secret, task)
            workspace = Path(self.manager.ledger.get_run(rid)["workspace_path"])
            self.assertTrue(workspace.is_dir())
            self.assertFalse((workspace / self.name).exists())
            self.code = 0
        self.assertEqual(len(self.engines), 2)
        for engine in self.engines:
            self.assertNotIn(self.name, engine.files)
        (self.controller / "main.txt").write_bytes(b"main")
        self.assertEqual(self.call("integrate")["gate"], "ready")
        self.assertIn(self.secret, self.call("accept")["tests"][0]["stdout_tail"])
        report = self.call("report")
        self.assertEqual(report, self.call("report"))
        self.call("apply", "--report-sha256", report["report_sha256"], "--decision-ref", "final:yes", "--reason", "同意")
        self.assertIn(self.secret, (self.repo / self.name).read_text())
