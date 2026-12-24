"""Read the command's local review data without changing the sealed report."""
from hashlib import sha256
import json
from pathlib import Path
import sys
import unittest

import test_joint_claude
import test_joint_review
from mah import joint_service as joint


class JointOutputTests(unittest.TestCase):
    def fixture(self, cls):
        f = cls()
        self.addCleanup(f.doCleanups)
        f.setUp()
        return f

    def test_worker_self_report_includes_notes_questions_and_recorded_boundary_count(self):
        f = self.fixture(test_joint_claude.JointClaudeTests)
        card = f.prepare()
        f.configure_worker(card)
        settings = json.loads(f.settings.read_bytes())
        settings["result"]["template_payload"]["notes"] = "Review the chosen default"
        settings["result"]["open_questions"] = ["Keep the default?"]
        f.settings.write_text(json.dumps(settings), encoding="utf-8")
        f.approve(card)
        f.dispatch()
        result = f.cli("joint", "accept-worker", "--task-id", f.tid)
        self.assertEqual(result["worker_self_report"], {
            "label": "Worker 自述", "summary": "Update answer", "notes": "Review the chosen default",
            "risks": "Review the chosen default", "open_questions": ["Keep the default?"], "boundary_attempts": 0,
        })
        self.assertEqual(result["next"], f.cli("joint", "status", "--task-id", f.tid)["next"])
        f.assert_source()

    def test_progress_patch_stats_and_logs_match_status_and_archive(self):
        self.check_flow(transfer=False)

    def test_successor_progress_and_pinned_report_replay(self):
        self.check_flow(transfer=True)

    def check_flow(self, *, transfer):
        case = self.fixture(test_joint_review.JointReviewTests)
        check = ("import sys; print(*range(10), sep='\\n'); "
                 "sys.stderr.buffer.write('notice 測試\\n'.encode('utf-8'))")
        prepared = case.prepare([sys.executable, "-I", "-B", "-c", check])
        case.approve(prepared)
        joint.dispatch_worker(*case.args, task=case.f.task, edits={"ui.py": "ui = 2\nmore = 3\n"})
        (Path(prepared["controller_workspace"]) / "src/api.py").write_bytes(b"api = 2\n")
        owner = ()

        def call(action, *args):
            return json.loads(case.command("joint", action, "--task-id", "review", *owner, *args))

        def step(action, *args):
            result = call(action, *args)
            self.assertEqual(result["next"], call("status")["next"], action)
            return result

        if transfer:
            sent = call("handoff", "--controller", "alpha", "--to", "bravo", "--operation-id", "transfer-1")
            owner = ("--controller", "bravo", "--lease", sent["lease"])
        accepted = step("accept-worker")
        self.assertIn("Worker 自述", accepted["worker_self_report"]["label"])
        rid = step("integrate")["run_id"]
        test, = step("accept")["tests"]
        self.assertEqual(test["stdout_tail"], ["5", "6", "7", "8", "9"])
        self.assertEqual(test["stderr_tail"], ["notice 測試"])
        for stream in ("stdout", "stderr"):
            path = Path(test[stream + "_path"])
            self.assertTrue(path.is_absolute())
            self.assertEqual(sha256(path.read_bytes()).hexdigest(), test[stream + "_sha256"])
        if not transfer:
            self.assertEqual(step("accept")["tests"], [test])
        report = step("report")
        if transfer:
            self.assertEqual(step("report"), report)
        self.assertEqual(sorted(report["changes"], key=lambda c: c["path"]), [
            dict(path="src/api.py", added_lines=1, deleted_lines=1),
            dict(path="ui.py", added_lines=2, deleted_lines=1),
        ])
        patch = Path(report["patch_path"])
        self.assertTrue(patch.is_absolute())
        archive = case.f.manager.root / rid / "joint" / (report["report_sha256"] + ".json")
        document = json.loads(archive.read_bytes())
        self.assertEqual(sha256(patch.read_bytes()).hexdigest(),
                         document["receipt"]["subject"]["candidate_patch_sha256"])
        self.assertEqual(document["text"], report["text"])
        for key in ("patch_path", "stderr_tail", "stdout_path", "worker_self_report"):
            self.assertNotIn(key, json.dumps(document))
        case.f.assert_source_untouched()
        applied = step("apply", "--decision-ref", "final:reviewed", "--reason", "author approved",
                       "--report-sha256", report["report_sha256"])
        self.assertEqual(applied["phase"], "applied")
        self.assertEqual(applied["next"], "done")
        final = call("status")
        self.assertNotIn("joint", final)
        self.assertIn("audit " + rid, final["next_instruction"])

    def test_non_utf8_logs_do_not_bypass_archived_evidence_checks(self):
        case = self.fixture(test_joint_review.JointReviewTests)
        case.integrate([sys.executable, "-I", "-B", "-c", r"import sys; sys.stderr.buffer.write(b'\xff')"])
        case.command("joint", "accept", "--task-id", "review", expect=2)
        case.f.assert_source_untouched()

    def test_failed_test_still_shows_its_log_and_next_step(self):
        case = self.fixture(test_joint_review.JointReviewTests)
        case.integrate([sys.executable, "-I", "-B", "-c", "print('failed check'); raise SystemExit(7)"])
        result = json.loads(case.command("joint", "accept", "--task-id", "review", expect=30))
        self.assertEqual(result["next"], "acceptance_failed")
        self.assertEqual(result["next"], json.loads(case.command("joint", "status", "--task-id", "review"))["next"])
        test, = result["tests"]
        self.assertEqual((test["exit_code"], test["stdout_tail"], test["stderr_tail"]), (7, ["failed check"], []))
        self.assertEqual(Path(test["stdout_path"]).read_text().strip(), "failed check")
        case.f.assert_source_untouched()
