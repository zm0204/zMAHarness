"""The next check must never consume a previous test's edits."""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import test_joint_review
from mah import delegate_workspace as dw, joint_service as joint
from mah.delivery_service import DeliveryService
from mah.ledger import LedgerError
from test_team_service import TeamCase


def plan(path, original, condition="True"):
    prefix = f"from pathlib import Path; p = Path({path!r}); "
    return [dict(test_id=name, argv=[sys.executable, "-I", "-B", "-c", prefix + body])
            for name, body in (
                ("setup", f"assert p.read_bytes() == {original!r}; {condition} and p.write_bytes(b'temp')"),
                ("check", f"assert p.read_bytes() == (b'temp' if {condition} else {original!r})"),
                ("restore", f"{condition} and p.write_bytes({original!r})"))]


class CandidateTests(TeamCase):
    def ready(self, condition):
        self.start(plan("one.txt", b"one\n", condition))
        (self.controller / "main.txt").write_bytes(b"main\n")
        self.round(1, "worker-1", {"one.txt": "one\n"})
        self.round(1, "worker-2", {"two.txt": "two\n"})

    def test_preflight_stops_before_reservation(self):
        self.ready("True")
        before = self.call("status")
        result = self.call("integrate", code=30)
        for text in ("setup", "one.txt", "check (not_run)", "restore (not_run)"):
            self.assertIn(text, result["error"])
        self.assertEqual(self.call("status"), before)
        self.assertEqual(len(before["runs"]), 2)
        self.assertIsNone(before["integration_run_id"])

    def test_acceptance_after_handoff_archives_failure(self):
        self.ready("'acceptance' in p.resolve().parts")
        run_id = self.call("integrate")["run_id"]
        sent = self.call("handoff", "--to", "second", "--operation-id", "move")
        self.common = ["--task-id", "sample", "--controller-id", "second", "--lease", sent["lease"]]
        result = self.call("accept", code=30)
        self.assertIn("one.txt", result["error"])
        self.assertEqual(result["tests"], self.call("accept", code=30)["tests"])
        self.assertEqual([t["status"] for t in result["tests"]], ["failed", "not_run", "not_run"])
        event = DeliveryService(self.manager).history(run_id)[-1]
        self.assertEqual(event["kind"], "discarded")
        digest = event["payload"]["observation_sha256"]
        raw = (self.manager.root / run_id / "verification" / digest / "failed.json").read_bytes()
        self.assertEqual(sha256(raw).hexdigest(), digest)
        tests = json.loads(raw)["tests"]
        self.assertEqual(tests[0]["changed_files"], ["one.txt"])
        self.assertEqual((tests[0]["status"], tests[0]["exit_code"]), ("failed", 0))
        self.assertEqual([t["execution_error"] for t in tests[1:]], ["not_run", "not_run"])
        self.call("apply", "--report-sha256", "0" * 64, "--reason", "review",
                  "--decision-ref", "final:review", code=10)
        self.assertEqual((self.repo / "one.txt").read_bytes(), b"base\n")

    def test_joint_accept_stops_on_changed_copy(self):
        case = test_joint_review.JointReviewTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        f = case.f
        case.worker(joint.prepare(f.manager, f.storage, f.repo, task_id="review", task=f.task,
                                  controller_files=["src/api.py"], worker_files=["ui.py"], shared=["contract.txt"],
                                  acceptance_plan=plan("ui.py", b"ui = 2\n")))
        case.run_id = joint.integrate(*case.args)["run_id"]
        result = json.loads(case.command("joint", "accept", "--task-id", "review", expect=30))
        self.assertEqual([t["status"] for t in result["tests"]], ["failed", "not_run", "not_run"])
        self.assertEqual(result["tests"][0]["changed_files"], ["ui.py"])
        self.assertEqual(case.history()[-1]["kind"], "discarded")
        with self.assertRaises(LedgerError):
            joint.report(*case.args)
        f.assert_source_untouched()

    def test_empty_directory_changes_stop_the_plan(self):
        tests = joint.normalize_plan(plan("one.txt", b"one"))
        for operation in ("add", "delete", "before", "last"):
            with self.subTest(operation=operation):
                root, logs = self.root / operation, self.root / (operation + "-logs")
                root.mkdir()
                logs.mkdir()
                (root / "one.txt").write_bytes(b"one")
                folder = root / "empty"
                if operation == "delete":
                    folder.mkdir()
                manifest = dw.inventory(root, allow_empty=True, include_directories=True)
                if operation != "delete":
                    del manifest["directories"]  # The sealed file-only format.
                if operation == "before":
                    folder.mkdir()

                def execute(*args, **kwargs):
                    if operation == "delete":
                        folder.rmdir()
                    elif operation == "add" or run.call_count == len(tests):
                        folder.mkdir()
                    return subprocess.CompletedProcess(args[0], 0, b"", b"")

                with patch.object(subprocess, "run", side_effect=execute) as run:
                    actual = joint._run_tests(root, tests, logs, manifest, {"one.txt": "100644"})
                index = len(tests) - 1 if operation == "last" else 0
                self.assertEqual(run.call_count, 0 if operation == "before" else index + 1)
                self.assertEqual(actual[index]["changed_files"], ["empty/"])
                status = "error" if operation == "before" else "failed"
                self.assertEqual([t["status"] for t in actual],
                                 ["passed"] * index + [status] + ["not_run"] * (len(tests) - index - 1))

    def test_add_delete_mode_timeout_and_read_only_evidence(self):
        logs = self.root / "logs"
        logs.mkdir()
        root = self.root / "copy"
        root.mkdir()
        path = root / "one.txt"
        path.write_bytes(b"one")
        manifest = dw.inventory(root)
        modes = {"one.txt": "100644"}
        operations = ["add", "delete", "timeout", "read"]
        if os.name != "nt":
            operations.append("mode")
        tests = joint.normalize_plan(plan("one.txt", b"one"))
        for operation in operations:
            def execute(*args, **kwargs):
                if operation == "add":
                    (root / "extra").write_bytes(b"")
                elif operation == "delete":
                    path.unlink()
                elif operation == "timeout":
                    path.write_bytes(b"changed")
                    raise subprocess.TimeoutExpired(args[0], 1)
                elif operation == "mode":
                    path.chmod(0o755)
                return subprocess.CompletedProcess(args[0], 0, b"read", b"")

            with self.subTest(operation=operation), patch.object(subprocess, "run", side_effect=execute) as run:
                actual = joint._run_tests(root, tests, logs, manifest, modes)
                if operation == "read":
                    expected = [t | dict(exit_code=0, status="passed", stdout_sha256=dw._hash(b"read"),
                                         stderr_sha256=dw._hash(b""), stdout_path=str(logs / (t["test_id"] + ".stdout")),
                                         stderr_path=str(logs / (t["test_id"] + ".stderr"))) for t in tests]
                    self.assertEqual(dw._digest(actual), dw._digest(expected))
                    self.assertEqual(run.call_count, 3)
                else:
                    self.assertEqual(run.call_count, 1)
                    self.assertEqual(actual[0]["changed_files"], ["extra" if operation == "add" else "one.txt"])
                    self.assertEqual(actual[0]["status"], "timed_out" if operation == "timeout" else "failed")
                    self.assertEqual([t["status"] for t in actual[1:]], ["not_run", "not_run"])
            (root / "extra").unlink(missing_ok=True)
            path.write_bytes(b"one")
