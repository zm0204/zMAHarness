"""Offline audit integration through the CLI and synthetic Workers."""
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from mah import cli, delegate_workspace as dw
from mah.db import SCHEMA, connect_read_only, transaction
from mah.delivery_artifact import DeliveryLimits
from mah.delivery_protocol import runner
from mah.delivery_service import DeliveryService, snapshot_scope
from mah.fake_adapter import FakeAdapter, WORKER
from mah.ledger import GrantLedger
from mah.run_manager import RunManager
from mah.verifier import VerificationEvidence, Verifier
import test_claude_write
from test_delivery_service import CHECKER, FIXTURES

class AuditTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="mah-audit-"))).resolve()
        self.state = self.root / "中文 state"
        self.state.mkdir()
        self.database = self.state / "ledger.sqlite3"
        self.config = self.root / "harness.local.toml"
        self.config.write_text(f"[paths]\nstate_dir = {json.dumps(str(self.state))}\n", encoding="utf-8")
        self.repo = self.root / "source"
        self.repo.mkdir()
        self.run_id = "run-" + uuid4().hex
        self.task = b"Update the test fixture."
        self.traps = dict(network=0, real_cli=0)
        self.timeout_worker = None
        popen = subprocess.Popen

        def offline_popen(argv, *args, **kwargs):
            executable = Path(argv[0]).resolve()
            if executable != Path(dw.TRUSTED_GIT).resolve() and not (
                executable == Path(sys.executable).resolve()
                and (str(runner.LAUNCHER) in argv or WORKER in argv or self.timeout_worker in argv)
            ):
                self.traps["real_cli"] += 1
                raise AssertionError("unexpected external CLI")
            return popen(argv, *args, **kwargs)

        def network(*args, **kwargs):
            self.traps["network"] += 1
            raise AssertionError("unexpected network")

        self.enterContext(patch("subprocess.Popen", side_effect=offline_popen))
        for name in ("socket.socket.connect", "socket.socket.connect_ex", "socket.create_connection"):
            self.enterContext(patch(name, side_effect=network))
        self.addCleanup(lambda: self.assertEqual(self.traps, dict(network=0, real_cli=0)))

    def initialize(self):
        self.ledger = GrantLedger(self.database, clock=lambda: datetime(2026, 12, 8, 4, tzinfo=UTC))
        self.manager = RunManager(self.ledger)
        self.service = DeliveryService(self.manager)
        self.directory = self.manager.root / self.run_id

    def git(self, *args):
        subprocess.run([dw.TRUSTED_GIT, "-c", "core.autocrlf=false", "-c", "user.name=Fixture",
                        "-c", "user.email=fixture@example.invalid", *args], cwd=self.repo, check=True, capture_output=True)

    def approve(self, template, **scope):
        card_hash = self.ledger.create_card("card-audit", repo_root=self.repo, task_key="audit-fixture",
            trigger_ids=["T5" if template == "delegate-implement" else "T2"], prepare_mode="explicit",
            allowed_templates=[template], allowed_targets=[dict(adapter="fake", model="toy", effort_max="low")],
            max_dispatches=1, ttl_minutes=10, **scope)
        return self.ledger.approve("card-audit", card_hash, via="codex_prompt" if scope else "manual_cli")

    def dispatch_delivery(self, *, blocked=False):
        self.initialize()
        self.git("init", "-q")
        (self.repo / "answer.txt").write_bytes(b"41\n")
        (self.repo / "obsolete.txt").write_bytes(b"old\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        writes = [dict(path="answer.txt", action="modify"), dict(path="created.txt", action="create"),
                  dict(path="obsolete.txt", action="delete")]
        snapshot = dw.prepare_snapshot(self.repo, self.run_id, ["answer.txt", "obsolete.txt"], writes,
                                       worktree_root=self.root / "workspaces", runs_root=self.manager.root)
        (self.directory / "task.md").write_bytes(self.task)
        modules, roots = [], []
        if blocked:
            deployed = self.root / "checker"
            deployed.mkdir()
            script = deployed / "checker.py"
            script.write_text(CHECKER, encoding="utf-8")
            report = json.loads((FIXTURES.parent.parent / "delivery_protocol/fixtures/valid/high.sarif").read_bytes())
            report["runs"][0]["results"][0]["locations"][0]["physicalLocation"] = dict(
                artifactLocation=dict(uri="answer.txt"), region=dict(startLine=1))
            (deployed / "mode.json").write_bytes(dw.canonical(dict(mode="high", report=report)))
            modules.append(dict(argv=[sys.executable, "-I", "-B", str(script)], name="fixture-checker",
                                version="1.2", ruleset_sha256="a" * 64))
            roots.append(str(deployed))
        policy = dict(kind="diff", modules=modules, module_roots=roots, core_version="directory-v1",
                      limits=vars(DeliveryLimits()))
        grant = self.approve("delegate-implement", timeout_seconds=30, workspace_path=snapshot.workspace,
                             task_sha256=sha256(self.task).hexdigest(), delivery_scope=snapshot_scope(snapshot, policy, []))
        return FakeAdapter(payload={}).dispatch_delivery(self.manager, grant, self.run_id)

    def dispatch_review(self):
        self.initialize()
        grant = self.approve("review")
        return FakeAdapter(payload=dict(findings=[])).dispatch(
            self.manager, grant, self.run_id, repo_root=self.repo, template="review", model="toy", effort="low",
            task=self.task)

    def snapshot(self):
        files = {p.relative_to(self.state) for p in self.state.rglob("*")}
        if not self.database.exists():
            return None, {}, files
        digest = sha256(self.database.read_bytes()).hexdigest()
        with closing(connect_read_only(self.database)) as db:
            counts = {name: db.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
                      for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return digest, counts, files

    def audit(self, *, as_json=True, code=0, run_id=None):
        before = self.snapshot()
        stdout, stderr = StringIO(), StringIO()
        argv = ["--config", str(self.config), "audit", run_id or self.run_id]
        if as_json:
            argv.append("--json")
        with (
            redirect_stdout(stdout), redirect_stderr(stderr),
            patch("mah.cli.GrantLedger", side_effect=AssertionError("opened a writable Ledger")),
            patch.object(RunManager, "scan", side_effect=AssertionError("scanned live Runs")),
            patch.object(DeliveryService, "_observe", side_effect=AssertionError("observed through DeliveryService")),
            patch("mah.delivery_ledger.DeliveryLedger.show", side_effect=AssertionError("opened writable delivery view")),
        ):
            actual = cli.main(argv)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(actual, code, stderr.getvalue())
        if code:
            self.assertEqual(stdout.getvalue(), "")
            return stderr.getvalue()
        self.assertEqual(stderr.getvalue(), "")
        return json.loads(stdout.getvalue()) if as_json else stdout.getvalue()

    def test_ready_text_and_json_keys(self):
        self.assertEqual(self.dispatch_delivery()["gate"], "ready")
        data = self.audit()
        self.assertEqual(set(data), {"run", "card", "grant", "delivery", "timeline", "integrity", "capture_counts"})
        self.assertEqual(data["integrity"], dict(archive="consistent", source="unchanged", result=None))
        self.assertEqual(data["grant"]["approved_via"], "codex_prompt")
        self.assertEqual(data["grant"]["used_dispatches"], 1)
        self.assertIsNone(data["capture_counts"])
        events = data["timeline"]
        self.assertEqual([e["ts"] for e in events], sorted(e["ts"] for e in events))
        for e in events:
            self.assertEqual(set(e), {"ts", "actor", "kind", "message", "from_state", "to_state"})
        self.assertEqual([e["kind"] for e in events[-5:]],
                         ["sealed", "check_started", "check_finished", "run_state", "grant_deadline"])
        text = self.audit(as_json=False)
        for phrase in ("合成 Worker", "帳本紀錄的狀態", "閘門 READY", "封存一致，來源未變", "目前已使用 1/1 次"):
            self.assertIn(phrase, text)

    def test_blocked_includes_findings(self):
        self.assertEqual(self.dispatch_delivery(blocked=True)["gate"], "blocked")
        data = self.audit()
        self.assertEqual(data["delivery"]["gate"], "blocked")
        check = next(e for e in data["timeline"] if e["kind"] == "check_finished")
        self.assertIn("發現 1 項（高 1）", check["message"])

    def test_rejected_preserves_recorded_decision(self):
        self.dispatch_delivery()
        decision = self.root / "decision.json"
        decision.write_bytes(dw.canonical(dict(operation_id="reject-audit", delivery_id=self.run_id, decision="reject",
            verification_receipt_sha256=None, reason="使用者拒絕", approved_via="codex_prompt", decision_ref="chat:reject")))
        self.service.decide(self.run_id, decision, accepted=False)
        data = self.audit()
        self.assertEqual((data["delivery"]["accepted"], data["delivery"]["validity"]), ("rejected", "discarded"))
        self.assertEqual(next(e["actor"] for e in data["timeline"] if e["kind"] == "decision"), "user")

    def test_tampered_seal_preserves_projection(self):
        self.dispatch_delivery()
        (self.directory / "delivery" / self.run_id / "artifact.patch").write_bytes(b"tampered\n")
        data = self.audit()
        self.assertEqual(data["delivery"]["validity"], "valid")
        self.assertEqual(data["integrity"], dict(archive="corrupt", source="skipped", result=None))
        self.assertIn("封存損毀", self.audit(as_json=False))

    def test_stale_source_preserves_projection(self):
        self.dispatch_delivery()
        (self.repo / "answer.txt").write_bytes(b"stale\n")
        data = self.audit()
        self.assertEqual(data["delivery"]["validity"], "valid")
        self.assertEqual(data["integrity"], dict(archive="consistent", source="changed", result=None))
        self.assertIn("來源已變動", self.audit(as_json=False))

    def test_timeout_and_optional_capture_counts(self):
        fixture = test_claude_write.ClaudeWriteTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.timeout_worker = str(fixture.script)
        fixture.prepare(scenario="timeout", timeout=1)
        report = fixture.dispatch()
        self.assertEqual((report["state"], report["state_reason"]), ("FAILED", "timeout"))
        self.run_id, self.database = fixture.run_id, fixture.ledger.database
        self.state = self.database.parent
        self.config.write_text(f"[paths]\nstate_dir = {json.dumps(str(self.state))}\n", encoding="utf-8")
        data = self.audit()
        self.assertIsNone(data["delivery"])
        self.assertEqual((data["run"]["state"], data["run"]["state_reason"]), ("FAILED", "timeout"))
        capture = fixture.evidence("capture.json")
        self.assertEqual(data["capture_counts"], {key: capture[key] for key in
                         ("boundary_attempts", "permission_denials", "tool_errors")})
        self.assertIn("越界嘗試 0 次，權限拒絕 0 次，工具錯誤 0 次", self.audit(as_json=False))

    def test_read_only_compares_all_three_hashes(self):
        self.dispatch_review()
        self.assertEqual(self.audit()["integrity"]["result"], "unrecorded")
        result = self.directory / "result.json"
        evidence = VerificationEvidence(task_sha256=sha256(self.task).hexdigest(),
            result_sha256=sha256(result.read_bytes()).hexdigest(), confirmed=True, workspace_changed=False,
            reviewed_findings=0)
        self.assertEqual(Verifier(self.manager).verify(self.run_id, evidence=evidence)["state"], "SUCCEEDED")
        self.assertEqual(self.audit()["integrity"]["result"], "consistent")
        done = self.directory / "DONE"
        original = done.read_bytes()
        done.write_bytes(dw.canonical(json.loads(original) | dict(result_sha256="0" * 64)))
        self.assertEqual(self.audit()["integrity"]["result"], "mismatch")
        done.write_bytes(original)
        with transaction(self.database) as db:
            db.execute("UPDATE runs SET result_sha256=? WHERE run_id=?", ("0" * 64, self.run_id))
        self.assertEqual(self.audit()["integrity"]["result"], "mismatch")

    def test_missing_run(self):
        self.initialize()
        self.assertIn("找不到 Run", self.audit(code=2))

    def test_missing_database(self):
        self.state.rmdir()
        self.assertIn("找不到帳本", self.audit(code=2))
        self.assertFalse(self.state.exists())

    def test_ledger_requires_upgrade(self):
        with transaction(self.database) as db:
            for statement in SCHEMA:
                db.execute(statement)
            db.execute("INSERT INTO schema_meta VALUES ('ledger_schema_version', '3')")
        self.assertIn("帳本需要升級，請先用一般指令升級", self.audit(code=2))
