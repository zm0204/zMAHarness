import sys
from pathlib import Path
from unittest.mock import patch

from mah import team_posts, team_service
from test_import_context import ImportContextCase
from test_team_dev_tests import DevelopmentCase, ONE, TWO


class PrivateAcceptanceTests(DevelopmentCase):
    name = "hidden_oracle.py"
    secret = "PRIVATE_CHECK_78345"
    content = f'print("{secret}")'

    def prepare(self, plan=None, code=0):
        (self.repo / self.name).parent.mkdir(exist_ok=True)
        (self.repo / self.name).write_text(self.content, encoding="utf-8")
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

    def ordinary(self, content):
        """An ordinary hidden test names the files, words and code its Workers already see."""
        self.content = content
        self.start()
        self.assertNotIn("warnings", self.prepared)
        for role, path in ((ONE, "one.txt"), (TWO, "two.txt")):
            result = self.call("dispatch", "--worker", role, "--round", 1, "--instructions", f"完成 {path}，參考 main.txt",
                               "--edits-file", self.json_file({path: "done\n"}))
            self.assertTrue(self.receive(result["run_id"])["received"])
        (self.controller / "main.txt").write_bytes(b"main\n")
        self.assertEqual(self.call("integrate")["gate"], "ready")
        self.assertEqual(self.call("accept")["stage"], "pending_report")
        report = self.call("report")
        self.call("apply", "--report-sha256", report["report_sha256"], "--decision-ref", "final:yes", "--reason", "同意")
        self.assertEqual((self.repo / "one.txt").read_bytes(), b"done\n")

    def test_acceptance_may_name_a_visible_file(self):
        self.ordinary('assert open("main.txt").read()')

    def test_acceptance_may_use_words_from_the_specification(self):
        self.task.write_bytes("輸出 total_items 與 worker-1 的 position 欄位。".encode())
        self.content = 'keys = ["total_items", "worker-1", "position", "ambiguity"]\n'
        self.start()
        self.assertTrue(self.round(1, ONE, {"one.txt": "done"})["received"])

    def test_acceptance_may_share_code_lines_with_visible_files(self):
        shared = "from pathlib import Path\nroot = Path(__file__).parent\n"
        (self.repo / "test_index.py").write_text(shared + "# visible\n", encoding="utf-8")
        self.content = shared.replace("\n", "\r\n") + 'assert (root / "main.txt").is_file()\r\n'
        self.start()
        result = self.call("dispatch", "--worker", ONE, "--round", 1, "--instructions", "保留 root = Path(__file__).parent",
                           "--edits-file", self.json_file({"one.txt": "done"}))
        self.assertTrue(self.receive(result["run_id"])["received"])

    def test_same_base_name_in_another_folder(self):
        self.name = "final/test_index.py"
        self.start()
        self.assertTrue(self.round(1, ONE, {"one.txt": "修改 test_index.py"})["received"])
        error = self.call("dispatch", "--worker", ONE, "--round", 2, "--instructions", "看 final\\test_index.py",
                          "--edits-file", self.json_file({}), code=2)["error"]
        self.assertIn("final/test_index.py", error)

    def test_accepted_work_is_visible_to_later_instructions(self):
        self.content = 'names = ["normalize_rows"]'
        self.start()
        send = lambda number, code: self.call(
            "dispatch", "--worker", ONE, "--round", number, "--instructions", "修正 normalize_rows",
            "--edits-file", self.json_file({"one.txt": f"def normalize_rows(): return {number}\n"}), code=code)
        self.assertIn("normalize_rows", send(1, 2)["error"])
        self.round(1, ONE, {"one.txt": "def normalize_rows(): pass\n"})
        self.assertTrue(self.receive(send(2, 0)["run_id"])["received"])
        self.publish(dict(kind="message", parent="sample:1", summary="沿用 normalize_rows"), "name")

    def test_refusal_names_the_passage(self):
        self.content = f'print("{self.secret}")\nassert total_of_rows(3) == 42\n'
        self.start()
        line = "assert total_of_rows(3) == 42"
        for text, passage in ((f"請加上 {line}", line), (f"值是 {self.secret.lower()}", self.secret), (f"看 {self.name}", self.name)):
            with self.subTest(text=text):
                error = self.call("dispatch", "--worker", ONE, "--round", 1, "--instructions", text,
                                  "--edits-file", self.json_file({}), code=2)["error"]
                self.assertIn(f"「{passage}」", error)
                for kind, extra in (("message", dict(parent="sample:1")), ("contract", dict(detail=text))):
                    body = dict(kind=kind, summary=text) | extra
                    self.assertIn(f"「{passage}」", self.call("post", "--request-id", "leak", "--body-file",
                                                             self.json_file(body), code=2)["error"])
        self.assertEqual(self.call("status")["runs"], [])

    def test_post_fields_are_not_content(self):
        self.content = 'kinds = ["requirement", "approval_ref", "worker-1", "sample:1"]'
        self.start()
        self.publish(dict(kind="requirement", summary="保留大小寫", detail="照原文", approval_ref="case-1"), "case")
        self.publish(dict(kind="message", parent="sample:1", to=ONE, summary="照規格"), "note")

    def test_task_conflicts_are_reported_with_the_card(self):
        line = f'print("{self.secret}")'
        for text, passage in ((line, line), (f"see {self.name}", self.name)):
            self.task.write_text(text, encoding="utf-8")
            self.assertIn(f"「{passage}」", self.prepare(code=2)["error"])
            self.call("status", code=2)
        # A quoted word may simply be the specification. The author sees it before approving a usable card.
        self.task.write_text(f"輸出 {self.secret}", encoding="utf-8")
        self.start()
        warning, = self.prepared["warnings"]
        self.assertIn(f"「{self.secret}」", warning)
        self.assertTrue(self.round(1, ONE, {"one.txt": "done"})["received"])

    def test_dev_test_name_conflict_is_reported_with_the_card(self):
        self.name = "oracle-final"
        self.workers[0]["dev_tests"] = [dict(test_id=self.name, path="test_index.py")]
        self.assertIn(self.name, self.prepare(code=2)["error"])

    def test_worker_may_repeat_a_hidden_line_by_chance(self):
        self.content = "result = sorted(names)\n"
        self.start()
        posts = [dict(kind="message", parent="sample:1", summary="result = sorted(names)"),
                 dict(kind="message", parent="sample:1", summary=self.name)]
        received = self.round(1, ONE, {"one.txt": "result = sorted(names)\n"}, posts=posts)
        self.assertEqual((received["posts"]["status"], len(received["posts"]["refs"])), ("ok", 2))
        for number, role, path in ((1, TWO, "two.txt"), (2, ONE, "one.txt")):
            self.assertTrue(self.round(number, role, {path: str(number)})["received"])

    def test_old_unsafe_posts_receipt_can_still_be_closed(self):
        self.start()
        run = self.dispatch(1, ONE, {"one.txt": "done"})["run_id"]
        old = team_posts.Batch(issues=(team_posts.Notice(0, "acceptance_only"),))
        with patch.object(team_service.team_posts, "read_posts", return_value=old):
            self.assertEqual(self.receive(run)["posts"]["status"], "needs_review")
        self.assertEqual(self.call("accept-worker", "--run-id", run, "--close-reason", "已核對")["posts"]["status"], "closed")


class PrivateReferenceTests(ImportContextCase):
    """Imported references are the third way for hidden text to reach a Worker."""
    line = "expected_total = 78345 + 12"

    def prepare_with(self, ref, code=0):
        (self.repo / "hidden.py").write_text(self.line, encoding="utf-8")
        return self.call("prepare", "--repo", self.repo, "--task-file", self.task, "--controller-file", "main.txt",
                         "--workers-file", self.json_file(self.workers), "--plan-file", self.plan,
                         "--acceptance-only-file", "hidden.py", "--import-ref", ref, code=code)

    def test_conflicting_reference_is_refused_with_the_card(self):
        self.assertIn(self.line, self.prepare_with(self.review(data="Goal: use " + self.line), code=2)["error"])
        self.call("status", code=2)
        self.approve(self.prepare_with(self.review("other", data="Goal: use a plain total")))
        self.assertTrue(self.round(1, ONE, {"one.txt": "done"})["received"])
