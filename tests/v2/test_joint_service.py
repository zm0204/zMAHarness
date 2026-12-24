from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from mah import joint_report, joint_service
from mah.cli import main
from mah.delivery_service import DeliveryService
from mah.ledger import GrantLedger, LedgerError
from mah.run_manager import RunManager


CHECK_BOTH = ("from pathlib import Path; "
              "assert Path('src/api.py').read_bytes() == b'api = 2\\n' "
              "and Path('ui.py').read_bytes() == b'ui = 2\\n'")


def earlier_cards():
    """Issue joint cards as the previous version did, without the task text, notices or listed integration."""
    create = GrantLedger.create_card

    def strip(self, *args, delivery_scope=None, **kwargs):
        if delivery_scope and "joint_task" in delivery_scope:
            joint = {k: v for k, v in delivery_scope["joint_task"].items() if k not in ("task", "notices", "integration")}
            delivery_scope = delivery_scope | dict(joint_task=joint)
        return create(self, *args, delivery_scope=delivery_scope, **kwargs)
    return patch.object(GrantLedger, "create_card", strip)


class JointServiceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "source"
        (self.repo / "src").mkdir(parents=True)
        self.git("init", "-q")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "core.hooksPath", str(self.root / "no-hooks"))
        self.original = {"src/api.py": b"api = 1\n", "ui.py": b"ui = 1\n",
                         "contract.txt": b"v1\n", "unselected.txt": b"local\n"}
        for name, raw in self.original.items():
            (self.repo / name).write_bytes(raw)
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=test@example.com",
                 "-c", "commit.gpgSign=false", "commit", "-qm", "base")
        self.now = datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc)
        state = self.root / "state"
        state.mkdir()
        self.storage = self.root / "pairs"
        self.ledger = GrantLedger(state / "ledger.sqlite3", clock=lambda: self.now)
        self.manager = RunManager(self.ledger)
        self.task = "更新 ui.py 以配合新介面".encode("utf-8")
        self.head = self.git("rev-parse", "HEAD")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args], timeout=20)

    def tick(self):
        self.now += timedelta(seconds=1)

    def prepare(self, check=CHECK_BOTH, task_id=None):
        return joint_service.prepare(
            self.manager, self.storage, self.repo, task_id=task_id or "t" + uuid4().hex[:12],
            task=self.task, controller_files=["src/api.py"], worker_files=["ui.py"], shared=["contract.txt"],
            acceptance_plan=[{"test_id": "joint-smoke", "argv": [sys.executable, "-I", "-B", "-c", check]}],
        )

    def run_to_report(self, prepared, *, via="codex_prompt"):
        tid = prepared["task_id"]
        evidence = "interactive_terminal_confirmation" if via == "manual_cli" else None
        self.ledger.approve(prepared["card_id"], prepared["card_sha256"], via=via, evidence=evidence)
        self.tick()
        joint_service.dispatch_worker(self.manager, self.storage, tid, task=self.task, edits={"ui.py": "ui = 2\n"})
        (Path(prepared["controller_workspace"]) / "src/api.py").write_bytes(b"api = 2\n")
        self.tick()
        joint_service.accept_worker(self.manager, self.storage, tid)
        self.tick()
        integrated = joint_service.integrate(self.manager, self.storage, tid)
        self.assertEqual(integrated["gate"], "ready")
        self.tick()
        tests = joint_service.accept(self.manager, self.storage, tid)
        self.tick()
        return tests, joint_service.report(self.manager, self.storage, tid)

    def assert_source_untouched(self):
        for name, raw in self.original.items():
            self.assertEqual((self.repo / name).read_bytes(), raw, name)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)

    def test_card_states_scope_plan_and_single_final_decision(self):
        prepared = self.prepare()
        text = prepared["card_text"]
        for expected in ("共同開發", "src/api.py", "ui.py", "contract.txt", "joint-smoke", "不送任何模型", "採納並套用"):
            self.assertIn(expected, text)
        status = joint_service.status(self.manager, self.storage, prepared["task_id"])
        self.assertEqual(status["next"], "await_user_approval")
        with self.assertRaises(LedgerError) as caught:
            joint_service.dispatch_worker(self.manager, self.storage, prepared["task_id"], task=self.task,
                                          edits={"ui.py": "ui = 2\n"})
        self.assertEqual(caught.exception.code, 10)
        self.assertIsNone(self.ledger.get_run(status["joint"]["worker_run"] or "none"))

    def test_full_path_writes_back_only_after_final_decision(self):
        prepared = self.prepare()
        tests, report = self.run_to_report(prepared)
        self.assertEqual([t["status"] for t in tests], ["passed"])
        self.assertEqual(report["receipt"]["blockers"], [])
        self.assertIn("開發自測（不列入驗收）", report["text"])
        self.assert_source_untouched()
        tid = prepared["task_id"]
        self.assertEqual(joint_service.status(self.manager, self.storage, tid)["next"], "await_user_decision")

        applied = joint_service.apply(self.manager, self.storage, tid, decision_ref="final:accept-apply",
                                      reason="作者確認採納並套用", report_sha256=report["report_sha256"])
        self.assertEqual(applied["phase"], "applied")
        self.assertEqual((self.repo / "src/api.py").read_bytes(), b"api = 2\n")
        self.assertEqual((self.repo / "ui.py").read_bytes(), b"ui = 2\n")
        self.assertEqual((self.repo / "unselected.txt").read_bytes(), b"local\n")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.head)
        self.assertEqual(joint_service.status(self.manager, self.storage, tid)["next"], "done")
        with self.assertRaises((LedgerError, joint_report.ReportError)):
            joint_service.apply(self.manager, self.storage, tid, decision_ref="final:again", reason="重送",
                                report_sha256=report["report_sha256"])

    def test_integration_is_a_real_deterministic_run_not_a_model(self):
        prepared = self.prepare()
        self.run_to_report(prepared)
        state = json.loads((self.storage / f"pair-{prepared['task_id']}" / "service.json").read_bytes())
        run = self.ledger.get_run(state["integration_run_id"])
        self.assertEqual((run["adapter"], run["model_requested"]), ("fake", "mah-integrator"))
        receipt = json.loads((self.manager.root / run["run_id"] / "process.receipt.json").read_bytes())
        self.assertNotEqual(receipt["owner_identity"]["pid"], __import__("os").getpid())
        card = json.loads(self.ledger.get_card(state["integration_card_id"])["content_json"])
        joint = card["delivery_scope"]["joint_task"]
        self.assertEqual(joint["joint_card_id"], prepared["card_id"])
        self.assertTrue(joint["integrated"])

    def test_failed_acceptance_stops_before_report_and_apply(self):
        prepared = self.prepare(check="raise SystemExit(3)")
        tid = prepared["task_id"]
        with self.assertRaises(LedgerError):
            self.run_to_report(prepared)
        state = json.loads((self.storage / f"pair-{tid}" / "service.json").read_bytes())
        self.assertEqual([t["status"] for t in state["acceptance_tests"]], ["failed"])
        self.assertEqual(joint_service.status(self.manager, self.storage, tid)["next"], "acceptance_failed")
        with self.assertRaises(LedgerError):
            joint_service.apply(self.manager, self.storage, tid, decision_ref="final:accept-apply", reason="不應套用")
        self.assert_source_untouched()

    def test_reject_writes_nothing(self):
        prepared = self.prepare()
        _, report = self.run_to_report(prepared)
        result = joint_service.reject(self.manager, self.storage, prepared["task_id"],
                                      decision_ref="final:reject", reason="作者拒絕", report_sha256=report["report_sha256"])
        self.assertEqual(result["delivery"]["accepted"], "rejected")
        self.assertEqual(joint_service.status(self.manager, self.storage, prepared["task_id"])["next"], "rejected")
        self.assert_source_untouched()

    def test_earlier_manual_joint_card_still_requires_manual_integration_approval(self):
        with earlier_cards():
            prepared = self.prepare()
        tid = prepared["task_id"]
        self.ledger.approve(prepared["card_id"], prepared["card_sha256"], via="manual_cli",
                            evidence="interactive_terminal_confirmation")
        self.tick()
        joint_service.dispatch_worker(self.manager, self.storage, tid, task=self.task, edits={"ui.py": "ui = 2\n"})
        (Path(prepared["controller_workspace"]) / "src/api.py").write_bytes(b"api = 2\n")
        self.tick()
        joint_service.accept_worker(self.manager, self.storage, tid)
        with self.assertRaises(LedgerError) as caught:
            joint_service.integrate(self.manager, self.storage, tid)
        self.assertIn("Approve integration card", str(caught.exception))
        state = json.loads((self.storage / f"pair-{tid}" / "service.json").read_bytes())
        self.ledger.approve(state["integration_card_id"], state["integration_card_sha256"], via="manual_cli",
                            evidence="interactive_terminal_confirmation")
        self.tick()
        self.assertEqual(joint_service.integrate(self.manager, self.storage, tid)["gate"], "ready")
        again = json.loads((self.storage / f"pair-{tid}" / "service.json").read_bytes())
        self.assertEqual(again["integration_card_id"], state["integration_card_id"])

    def test_plan_validation(self):
        for plan in ([], [{"test_id": "a"}], [{"test_id": "a", "argv": []}],
                     [{"test_id": "a", "argv": ["x"]}, {"test_id": "a", "argv": ["y"]}],
                     [{"test_id": "a", "argv": ["x"], "env": {}}]):
            with self.subTest(plan=plan), self.assertRaises(LedgerError):
                joint_service.normalize_plan(plan)


class JointCliTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "source"
        (self.repo / "src").mkdir(parents=True)
        for args in (("init", "-q"), ("config", "core.autocrlf", "false"),
                     ("config", "core.hooksPath", str(self.root / "no-hooks"))):
            subprocess.check_output(["git", "-C", self.repo, *args], timeout=20)
        for name, raw in {"src/api.py": b"api = 1\n", "ui.py": b"ui = 1\n", "contract.txt": b"v1\n"}.items():
            (self.repo / name).write_bytes(raw)
        subprocess.check_output(["git", "-C", self.repo, "add", "."], timeout=20)
        subprocess.check_output(["git", "-C", self.repo, "-c", "user.name=Fixture", "-c", "user.email=test@example.com",
                                 "-c", "commit.gpgSign=false", "commit", "-qm", "base"], timeout=20)
        self.config = self.root / "harness.local.toml"
        self.config.write_text('[paths]\nstate_dir = "state"\n[approval]\nmode = "codex_prompt"\n', encoding="utf-8")
        self.files = self.root / "inputs"
        self.files.mkdir()

    def write(self, name, value):
        path = self.files / name
        path.write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode("utf-8"))
        return str(path)

    def mah(self, *args, expect=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--config", str(self.config), *args])
        self.assertEqual(code, expect, err.getvalue())
        return json.loads(out.getvalue()) if out.getvalue().strip() else None

    def test_cli_runs_the_joint_path_and_writes_only_after_apply(self):
        task = self.write("task.md", "更新 ui.py 以配合新介面".encode("utf-8"))
        plan = self.write("plan.json", [{"test_id": "joint-smoke",
                                         "argv": [sys.executable, "-I", "-B", "-c", CHECK_BOTH]}])
        prepared = self.mah("joint", "prepare", "--repo", str(self.repo), "--task-id", "cli-task",
                            "--task-file", task, "--controller-file", "src/api.py", "--worker-file", "ui.py",
                            "--shared-file", "contract.txt", "--plan-file", plan)
        self.assertIn("採納並套用", prepared["card_text"])
        self.assertEqual(self.mah("joint", "status", "--task-id", "cli-task")["next"], "await_user_approval")
        self.mah("grant", "approve", prepared["card_id"], "--sha", prepared["card_sha256"], "--via", "codex_prompt")
        self.mah("joint", "dispatch", "--task-id", "cli-task", "--task-file", task,
                 "--edits-file", self.write("edits.json", {"ui.py": "ui = 2\n"}))
        (Path(prepared["controller_workspace"]) / "src/api.py").write_bytes(b"api = 2\n")
        self.mah("joint", "accept-worker", "--task-id", "cli-task")
        self.assertEqual(self.mah("joint", "integrate", "--task-id", "cli-task")["gate"], "ready")
        self.assertEqual([t["status"] for t in self.mah("joint", "accept", "--task-id", "cli-task")["tests"]],
                         ["passed"])
        report = self.mah("joint", "report", "--task-id", "cli-task")
        self.assertEqual(report["blockers"], [])
        self.assertIn("未知", report["text"])
        self.assertEqual((self.repo / "ui.py").read_bytes(), b"ui = 1\n")
        self.assertEqual(self.mah("joint", "status", "--task-id", "cli-task")["next"], "await_user_decision")
        applied = self.mah("joint", "apply", "--task-id", "cli-task", "--decision-ref", "final:cli-1",
                           "--reason", "作者確認採納並套用", "--report-sha256", report["report_sha256"])
        self.assertEqual(applied["phase"], "applied")
        self.assertEqual((self.repo / "ui.py").read_bytes(), b"ui = 2\n")
        self.assertEqual((self.repo / "src/api.py").read_bytes(), b"api = 2\n")
        self.assertEqual(self.mah("joint", "status", "--task-id", "cli-task")["next"], "done")

    def test_cli_rejects_bad_plan_file_before_reserving(self):
        task = self.write("task.md", b"task")
        self.mah("joint", "prepare", "--repo", str(self.repo), "--task-id", "bad-plan", "--task-file", task,
                 "--controller-file", "src/api.py", "--worker-file", "ui.py",
                 "--plan-file", self.write("plan.json", []), expect=2)
        self.assertFalse((self.root / "state" / "joint" / "pair-bad-plan").exists())


if __name__ == "__main__":
    unittest.main()
