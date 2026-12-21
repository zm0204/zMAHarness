"""Joint development through the managed Claude writer with a Python-only stand-in."""
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import test_claude_write
from mah import collaboration, joint_service as joint
from mah.adapters import registry
from mah.adapters.claude_print import ClaudePrintAdapter
from mah.config import load_config
from mah.db import transaction
from mah.ledger import LedgerError, digest, dump
from mah.quota import QuotaState


class JointClaudeTests(unittest.TestCase):
    def setUp(self):
        # Reuse the real launcher assertions and the fake CLI from the write-path tests.
        f = self.fixture = test_claude_write.ClaudeWriteTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.spawn = self.enterContext(patch.object(ClaudePrintAdapter, "_spawn", side_effect=f.spawn))
        self.enterContext(patch("mah.quota.get_quota_states", side_effect=AssertionError("live probe")))
        self.manager, self.ledger, self.repo = f.manager, f.ledger, f.repo
        self.storage = f.ledger.database.parent / "joint"
        self.original = {"answer.txt": b"41\n", "api.txt": b"old\n", "shared.txt": b"fixed\n", "local.txt": b"other\n"}
        for path, data in self.original.items():
            (self.repo / path).write_bytes(data)
        f.git("add", ".")
        f.git("commit", "-qm", "joint inputs")
        self.task = b"Update answer.txt from 41 to 42."
        self.plan = [dict(test_id="both", argv=[sys.executable, "-I", "-B", "-c",
            "from pathlib import Path; assert Path('api.txt').read_bytes() == b'new\\n'"
            " and Path('answer.txt').read_bytes() == b'42\\n'"])]
        self.tid = "joint-test"
        self.version = ".".join(f.tested)
        self.settings = f.exe.with_suffix(".json")
        self.settings.write_text(dump({"version": self.version}), encoding="utf-8")
        config_path = f.root / "harness.local.toml"
        config_path.write_text('[paths]\nstate_dir = "state"\nworktree_root = "workspaces"\n'
                               '[adapters]\nenabled = ["claude-print"]\n'
                               f'claude_command = {json.dumps(f.exe.as_posix())}\n', encoding="utf-8")
        self.config = load_config(config_path)
        self.args = (self.manager, self.storage, self.tid)
        self.target = dict(worker_adapter="claude-print", worker_model="sonnet", worker_effort="low")

    def prepare(self, **overrides):
        return joint.prepare(self.manager, self.storage, self.repo, task_id=self.tid, task=self.task,
                             controller_files=["api.txt"], worker_files=["answer.txt"], shared=["shared.txt"],
                             acceptance_plan=self.plan, config=self.config, **(self.target | overrides))

    def approve(self, prepared):
        return self.ledger.approve(prepared["card_id"], prepared["card_sha256"], via="codex_prompt")

    def dispatch(self, **overrides):
        params = dict(task=self.task, worker_adapter="claude-print", config=self.config)
        return joint.dispatch_worker(*self.args, **(params | overrides))

    def cli(self, *args, expect=0):
        code, stdout, stderr = self.fixture.cli(*args)
        self.assertEqual(code, expect, stderr)
        return json.loads(stdout) if stdout else None

    def configure_worker(self, prepared, *, attempts=(), scenario="success", status="completed"):
        f = self.fixture
        content = json.loads(self.ledger.get_card(prepared["card_id"])["content_json"])
        scope = content["delivery_scope"]
        self.assertEqual(content["allowed_targets"], [dict(adapter="claude-print", model="sonnet", effort_max="low")])
        self.assertEqual((scope["profile"], scope["cli_version"]), ("claude-write-v1", self.version))
        self.assertIn("claude-print / sonnet / low", prepared["card_text"])
        self.assertIn(self.version, prepared["card_text"])
        f.run_id = scope["snapshot"]["run_id"]
        self.assertTrue(f.run_id.startswith("worker-"))
        f.directory = self.manager.root / f.run_id
        result = dict(schema_version="2.0", run_id=f.run_id, template="delegate-implement", status=status,
                      summary="Update answer", blocked_reason=None, open_questions=[],
                      template_payload=dict(changed_files=["answer.txt"], commands_run=[], notes=""))
        self.settings.write_text(dump(dict(scenario=scenario, init={}, attempts=attempts, result=result,
                                           workspace=content["workspace_path"], version=self.version, create=False)),
                                 encoding="utf-8")

    def assert_source(self, applied=False):
        expected = self.original.copy()
        if applied:
            expected.update({"api.txt": b"new\n", "answer.txt": b"42\n"})
        self.assertEqual({p.name: p.read_bytes() for p in self.repo.iterdir() if p.name != ".git"}, expected)

    def assert_managed_worker(self):
        f = self.fixture
        run = self.ledger.get_run(f.run_id)
        self.assertEqual((run["adapter"], run["model_requested"], run["effort_requested"], run["cli_version"]),
                         ("claude-print", "sonnet", "low", self.version))
        self.assertEqual(run["state"], "DELIVERED")
        capture, receipt = f.evidence("capture.json"), f.evidence("process.receipt.json")
        self.assertTrue(capture["capture_complete"] and receipt["tree_empty"])
        self.assertEqual(receipt["containment"], "windows-job" if os.name == "nt" else "linux-subreaper")
        self.assertEqual(receipt["capture_sha256"], sha256((f.directory / "capture.json").read_bytes()).hexdigest())
        self.assertEqual(capture["invocation_sha256"], sha256((f.directory / "invocation.json").read_bytes()).hexdigest())
        self.assertEqual(f.evidence("invocation.json")["cli_version"], self.version)
        self.assertEqual(self.spawn.call_count, 3)  # two version probes, one managed launch
        self.assertEqual(len(f.launches), 1)

    def test_card_and_managed_worker_through_apply(self):
        def step(expected):
            self.assertEqual(joint.status(*self.args)["next"], expected)
            self.assert_source(applied=expected == "done")

        prepared = self.prepare()
        self.configure_worker(prepared)
        step("await_user_approval")
        with self.assertRaises(LedgerError):
            self.dispatch()
        self.assertEqual(self.spawn.call_count, 1)
        self.assertEqual(self.ledger.list_grants(), [])
        grant = self.approve(prepared)
        step("dispatch_worker")
        with patch.object(self.manager, "dispatch", wraps=self.manager.dispatch) as dispatch:
            self.assertEqual(self.dispatch()["worker_state"], "ready")
            dispatch.assert_called_once()
        self.assert_managed_worker()
        step("controller_edit_then_accept_worker_and_integrate")
        self.assertEqual(self.ledger.get_grant(grant)["used_dispatches"], 1)
        with self.assertRaises(LedgerError):
            self.dispatch()
        (Path(prepared["controller_workspace"]) / "api.txt").write_bytes(b"new\n")
        step("accept_worker")
        joint.accept_worker(*self.args)
        step("integrate")
        integrated = joint.integrate(*self.args)
        self.assertEqual(integrated["gate"], "ready")
        self.assertEqual(self.ledger.get_run(integrated["run_id"])["model_requested"], "mah-integrator")
        step("accept")
        self.assertEqual(joint.accept(*self.args)[0]["status"], "passed")
        step("report")
        report = joint.report(*self.args)
        self.assertEqual(report["receipt"]["blockers"], [])
        step("await_user_decision")
        joint.apply(*self.args, decision_ref="final:accepted", reason="採納並套用",
                    report_sha256=report["report_sha256"])
        step("done")
        self.assertEqual(len(self.fixture.launches), 1)

    def test_cli_managed_worker_through_apply(self):
        def command(action, *args, **kwargs):
            return self.cli("joint", action, "--task-id", self.tid, *args, **kwargs)

        def step(expected):
            self.assertEqual(command("status")["next"], expected)
            self.assert_source(applied=expected == "done")

        task, plan = self.fixture.root / "task.md", self.fixture.root / "plan.json"
        task.write_bytes(self.task)
        plan.write_text(dump(self.plan), encoding="utf-8")
        worker = ("--worker-adapter", "claude-print")
        prepared = command("prepare", "--repo", self.repo, "--task-file", task, "--plan-file", plan,
                           "--controller-file", "api.txt", "--worker-file", "answer.txt", "--shared-file", "shared.txt",
                           *worker, "--worker-model", "sonnet", "--worker-effort", "low")
        self.configure_worker(prepared)
        step("await_user_approval")
        self.cli("grant", "approve", prepared["card_id"], "--sha", prepared["card_sha256"], "--via", "codex_prompt")
        step("dispatch_worker")
        command("dispatch", "--task-file", task, *worker, "--edits-file", plan, expect=2)
        command("dispatch", "--task-file", task, "--edits-file", plan, expect=10)
        self.assertEqual(self.ledger.list_grants()[0]["used_dispatches"], 0)
        command("dispatch", "--task-file", task, *worker)
        self.assert_managed_worker()
        step("controller_edit_then_accept_worker_and_integrate")
        (Path(prepared["controller_workspace"]) / "api.txt").write_bytes(b"new\n")
        step("accept_worker")
        command("accept-worker")
        step("integrate")
        self.assertEqual(command("integrate")["gate"], "ready")
        step("accept")
        self.assertEqual(command("accept")["tests"][0]["status"], "passed")
        step("report")
        report = command("report")
        self.assertEqual(report["blockers"], [])
        step("await_user_decision")
        command("apply", "--decision-ref", "final:accepted", "--reason", "採納並套用",
                "--report-sha256", report["report_sha256"])
        step("done")
        self.assertEqual(len(self.fixture.launches), 1)

    def assert_unreserved(self, grant):
        self.assertEqual(self.ledger.get_grant(grant)["used_dispatches"], 0)
        record = collaboration.load_joint_record(self.ledger, grant_id=grant)
        self.assertIsNone(self.ledger.get_run(record.worker_run_id))
        self.assertEqual(self.fixture.launches, [])

    def test_version_drift_before_reservation(self):
        grant = self.approve(self.prepare())
        major, minor, patch_number = map(int, self.fixture.tested)
        version = f"{major}.{minor}.{patch_number + 1}"
        self.settings.write_text(dump({"version": version}), encoding="utf-8")
        with self.assertRaisesRegex(LedgerError, "版本與核准卡片不同"):
            self.dispatch()
        self.assert_unreserved(grant)
        self.assertEqual(self.spawn.call_count, 2)

    def test_claude_refuses_fake_inputs_before_reservation(self):
        grant = self.approve(self.prepare())
        for inputs in (dict(worker_adapter="fake"), dict(edits={}), dict(edits={"answer.txt": "changed"}),
                       dict(scenario="failed"), dict(task=b"other")):
            with self.subTest(inputs=inputs), self.assertRaises(LedgerError):
                self.dispatch(**inputs)
        self.assert_unreserved(grant)
        self.assertEqual(self.spawn.call_count, 1)

    def test_fake_refuses_claude_before_reservation(self):
        self.target = {}
        grant = self.approve(self.prepare())
        with self.assertRaises(LedgerError):
            self.dispatch()
        with self.assertRaises(LedgerError):
            collaboration.dispatch_joint_worker(self.manager, self.storage, grant_id=grant, task=self.task,
                                                adapter=self.fixture.adapter)
        self.assert_unreserved(grant)
        self.spawn.assert_not_called()

    def test_load_refuses_mismatched_worker_bindings_even_with_valid_digest(self):
        prepared = self.prepare()
        cid = prepared["card_id"]
        card = json.loads(self.ledger.get_card(cid)["content_json"])
        for adapter, profile, version in (
            ("fake", "claude-write-v1", self.version), ("fake", "offline-joint-v1", self.version),
            ("claude-print", "offline-joint-v1", self.version), ("claude-print", "claude-write-v1", None),
            ("claude-print", "claude-write-v1", " "), ("claude-print", "claude-write-v1", 1),
            ("claude-print", "claude-write-v1", "invalid"), ("other", "offline-joint-v1", None),
        ):
            with self.subTest(adapter=adapter, profile=profile, version=version):
                card["allowed_targets"][0]["adapter"] = adapter
                scope = card["delivery_scope"]
                scope["profile"] = profile
                if version is None:
                    scope.pop("cli_version", None)
                else:
                    scope["cli_version"] = version
                raw = dump(card)
                with transaction(self.ledger.database) as db:
                    db.execute("UPDATE cards SET content_json=?, content_sha256=? WHERE card_id=?",
                               (raw, digest(raw), cid))
                with self.assertRaisesRegex(LedgerError, "adapter, profile"):
                    collaboration.load_joint_record(self.ledger, card_id=cid)

    def assert_no_card(self):
        with transaction(self.ledger.database) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM cards").fetchone()[0], 0)
        self.assertFalse((self.storage / ("pair-" + self.tid)).exists())

    def test_prepare_refuses_invalid_target_or_disabled_adapter(self):
        with patch.dict(registry.REFUSED_MODELS, {"claude-print": (("denied",), None)}):
            for bad in (dict(worker_model="denied-model"), dict(worker_model="bad id"), dict(worker_model=None),
                        dict(worker_effort="ultra"), dict(worker_effort="max"), dict(worker_effort=None),
                        dict(worker_adapter="fake"), dict(worker_adapter="unknown")):
                with self.subTest(bad=bad), self.assertRaises(LedgerError):
                    self.prepare(**bad)
        with patch.dict(self.config.values["adapters"], enabled=[]), self.assertRaises(LedgerError):
            self.prepare()
        with patch.dict(self.config.values["limits"], max_task_bytes=1), self.assertRaises(LedgerError):
            self.prepare()
        self.spawn.assert_not_called()
        self.assert_no_card()

    def test_prepare_refuses_protected_executable_before_probe(self):
        for root in (self.repo, self.storage, self.manager.root, self.fixture.worktrees):
            with self.subTest(root=root):
                exe = root / self.fixture.exe.name
                exe.parent.mkdir(parents=True, exist_ok=True)
                exe.write_bytes(self.fixture.exe.read_bytes())
                exe.chmod(0o755)
                with (patch.dict(self.config.values["adapters"], claude_command=str(exe)),
                      self.assertRaisesRegex(LedgerError, "執行檔位於")):
                    self.prepare()
        self.spawn.assert_not_called()
        self.assert_no_card()

    def test_prepare_refuses_unsupported_cli_version(self):
        self.settings.write_text(dump({"version": "0.0.0"}), encoding="utf-8")
        with self.assertRaisesRegex(LedgerError, "重新驗證寫入設定"):
            self.prepare()
        self.spawn.assert_called_once()
        self.assert_no_card()

    def test_prepare_checks_cooldown_at_ledger_time_before_probe(self):
        now = datetime(2025, 1, 1, tzinfo=UTC)
        cooling = QuotaState("claude", "cooling", until=(now + timedelta(minutes=1)).isoformat())
        with (patch.object(self.ledger, "clock", return_value=now),
              patch("mah.quota.derive_worker_cooldowns", return_value={"claude": cooling}),
              self.assertRaisesRegex(LedgerError, "冷卻中")):
            self.prepare()
        self.spawn.assert_not_called()
        self.assert_no_card()

    def check_blocked_worker(self, **config):
        prepared = self.prepare()
        self.configure_worker(prepared, **config)
        self.approve(prepared)
        (Path(prepared["controller_workspace"]) / "api.txt").write_bytes(b"new\n")
        result = self.dispatch()
        self.assertIn(result["action"], ("stop_and_inspect", "blocked"))
        self.assertEqual(joint.status(*self.args)["next"], result["action"])
        with self.assertRaises(LedgerError):
            joint.accept_worker(*self.args)
        with self.assertRaises(LedgerError):
            joint.integrate(*self.args)
        self.assertIsNone(joint.status(*self.args)["integration"])
        self.assert_source()

    def test_denied_boundary_attempt_stops_joint_staging(self):
        self.check_blocked_worker(attempts=[["Read", "../outside.txt", "error"]])
        self.assertEqual(self.fixture.evidence("capture.json")["boundary_attempts"], 1)
        self.assertEqual(self.ledger.get_run(self.fixture.run_id)["state"], "DELIVERED")

    def test_boundary_breach_blocks_integration(self):
        self.check_blocked_worker(attempts=[["Read", "../outside.txt", "success"]], scenario="boundary-breach")
        self.assertEqual(self.fixture.evidence("capture.json")["failure_reason"], "boundary_breach")

    def test_failed_worker_blocks_integration(self):
        self.check_blocked_worker(status="failed")

    def test_invalid_schema_blocks_integration(self):
        self.check_blocked_worker(scenario="invalid-structured")


if __name__ == "__main__":
    unittest.main()
