"""Joint CLI regression checks using only temporary repositories and Python stand-ins."""
from contextlib import closing
from datetime import datetime, timedelta
import json
import os
import shlex
from pathlib import Path
import unittest
from unittest.mock import patch

import test_joint_claude
import test_joint_service
from mah import joint_service as joint
from mah.adapters.claude_print import ClaudeWriteAudit
from mah.db import connect
from mah.delivery_service import DeliveryService
from mah.ledger import DELEGATE_TEMPLATE, TEMPLATE_TIMEOUTS, LedgerError


def cli_quote(path):
    return f"'{path}'" if os.name == "nt" else shlex.quote(str(path))


class WorkerSettingsTests(unittest.TestCase):
    def setUp(self):
        self.case = case = test_joint_claude.JointClaudeTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.task = case.fixture.root / "task.md"
        self.task.write_bytes(case.task)
        self.plan = case.fixture.root / "plan.json"
        self.plan.write_text(json.dumps(case.plan), encoding="utf-8")

    def command(self, action, *args, **kwargs):
        return self.case.cli("joint", action, "--task-id", self.case.tid, *args, **kwargs)

    def prepare(self, *args, fake=False, **kwargs):
        target = () if fake else ("--worker-adapter", "claude-print", "--worker-model", "sonnet",
                                  "--worker-effort", "low")
        return self.command("prepare", "--repo", self.case.repo, "--task-file", self.task, "--plan-file", self.plan,
                            "--controller-file", "api.txt", "--worker-file", "answer.txt", "--shared-file", "shared.txt",
                            *target, *args, **kwargs)

    def check_card(self, prepared, seconds):
        card = self.case.ledger.get_card(prepared["card_id"])
        self.assertEqual(json.loads(card["content_json"])["timeout_seconds"], seconds)
        self.assertIn(f"【Worker 逾時】{seconds} 秒", prepared["card_text"])

    def test_cli_timeout_defaults_and_maximum(self):
        limit = TEMPLATE_TIMEOUTS[DELEGATE_TEMPLATE]
        self.check_card(self.prepare(), 180)
        self.case.tid = "offline"
        self.check_card(self.prepare(fake=True), 60)
        self.case.tid = "maximum"
        self.check_card(self.prepare("--worker-timeout", limit), limit)
        self.assertEqual(self.case.fixture.launches, [])

    def test_bad_timeout_rejected_before_probe_or_reservation(self):
        for value in (0, -1, TEMPLATE_TIMEOUTS[DELEGATE_TEMPLATE] + 1):
            with self.subTest(value=value):
                self.prepare("--worker-timeout", value, expect=2)
        with self.assertRaises(SystemExit) as error:
            self.prepare("--worker-timeout", "1.5")
        self.assertEqual(error.exception.code, 2)
        for value in (True, 1.5):
            with self.assertRaises(LedgerError):
                self.case.prepare(timeout_seconds=value)
        self.prepare("--worker-timeout", 0, fake=True, expect=2)
        self.assertFalse((self.case.storage / ("pair-" + self.case.tid)).exists())
        self.case.spawn.assert_not_called()

    def run_to_report(self):
        case = self.case
        prepared = self.prepare("--worker-timeout", 300)
        self.check_card(prepared, 300)
        case.configure_worker(prepared)
        case.cli("grant", "approve", prepared["card_id"], "--sha", prepared["card_sha256"], "--via", "codex_prompt")
        self.command("dispatch", "--task-file", self.task, "--worker-adapter", "claude-print")
        case.assert_managed_worker()
        invocation = json.loads((case.fixture.directory / "invocation.json").read_bytes())
        self.assertEqual(invocation["timeout_s"], 300)
        (Path(prepared["controller_workspace"]) / "api.txt").write_bytes(b"new\n")
        self.command("accept-worker")
        run = self.command("integrate")
        self.command("accept")
        return run, self.command("report")

    def test_cli_durations_unknown_usage_and_expired_report_renewal(self):
        case = self.case
        run, first = self.run_to_report()
        folder = case.manager.root / run["run_id"] / "joint"
        doc = json.loads((folder / (first["report_sha256"] + ".json")).read_bytes())
        summary = doc["receipt"]["summary"]
        for role, run_id in (("worker", case.fixture.run_id), ("integration", run["run_id"])):
            row = case.ledger.get_run(run_id)
            seconds = (datetime.fromisoformat(row["finished_at"]) - datetime.fromisoformat(row["launched_at"]))
            self.assertEqual(summary[role]["duration_seconds"], seconds.total_seconds())
            self.assertIn(f"時間 {seconds.total_seconds()} 秒　用量 未知　成本 未知", first["text"])
        self.assertIsNone(summary["controller"]["duration_seconds"])
        self.assertGreaterEqual(summary["duration_seconds"], summary["worker"]["duration_seconds"])
        self.assertIsNone(summary["total_tokens"])
        self.assertIsNone(summary["cost_usd"])
        self.plan.write_bytes(b"[]")
        now = datetime.fromisoformat(doc["receipt"]["acceptance"]["expires_at"]) + timedelta(hours=4)
        case.ledger.clock = lambda: now
        with patch("mah.cli.GrantLedger", return_value=case.ledger), patch("mah.cleanup.utc_now", return_value=now):
            status = self.command("status")
            self.assertEqual(status["next"], "accept")
            config = case.fixture.root / "harness.local.toml"
            for action in ("accept", "report"):
                self.assertIn(f"python -B -m mah --config {cli_quote(config)} joint {action} --task-id {case.tid}",
                              status["next_instruction"])
            self.command("report", expect=10)
            decide = ("--decision-ref", "final:reviewed", "--reason", "採納並套用")
            self.command("apply", *decide, "--report-sha256", first["report_sha256"], expect=2)
            case.assert_source()
            self.assertEqual(self.command("accept")["tests"][0]["status"], "passed")
            self.assertEqual(self.command("status")["next"], "report")
            second = self.command("report")
            self.assertNotEqual(first["report_sha256"], second["report_sha256"])
            self.command("apply", *decide, "--report-sha256", first["report_sha256"], expect=10)
            with self.assertRaises(SystemExit) as missing_sha:
                self.command("apply", *decide)
            self.assertEqual(missing_sha.exception.code, 2)
            case.assert_source()
            self.command("apply", *decide, "--report-sha256", second["report_sha256"])
            case.assert_source(applied=True)
            self.assertEqual(len(case.fixture.launches), 1)

    def test_only_cli_result_metadata_supplies_usage_and_cost(self):
        script = self.case.fixture.script
        source = script.read_text(encoding="utf-8")
        script.write_text(source.replace("emit(final)", "emit(dict(final, usage=dict(input_tokens=10, "
                                         "output_tokens=3, cache_creation_input_tokens=4, "
                                         "cache_read_input_tokens=2), total_cost_usd=0.012))"), encoding="utf-8")
        _, result = self.run_to_report()
        self.assertIn("用量 19 tokens　成本 0.012 美元", result["text"])
        audit = ClaudeWriteAudit(self.case.repo, self.case.version)
        for value in (-5, True, "10", None, float("inf")):
            audit.final = dict(usage=dict(input_tokens=1, output_tokens=value), total_cost_usd=value,
                               structured_output=dict(total_cost_usd=42, usage=dict(total_tokens=400)))
            self.assertEqual(audit.metrics(), {})
        audit.final = dict(usage=dict(total_tokens=0), total_cost_usd=0.0)
        self.assertEqual(audit.metrics(), {"total_tokens": 0, "cost_usd": 0.0})


class JointRenewalTests(unittest.TestCase):
    def setUp(self):
        self.case = f = test_joint_service.JointServiceTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.args = f.manager, f.storage, "renew"
        self.service = DeliveryService(f.manager)

    def start(self, check=test_joint_service.CHECK_BOTH):
        f = self.case
        _, doc = f.run_to_report(f.prepare(task_id="renew", check=check))
        self.run_id = joint.status(*self.args)["integration"]["run_id"]
        self.delivery = self.service.result(self.run_id)["delivery"]["delivery_id"]
        self.expiry = datetime.fromisoformat(doc["receipt"]["acceptance"]["expires_at"])
        return doc

    def counts(self):
        with closing(connect(self.case.ledger.database)) as db:
            return tuple(db.execute("SELECT count(*) FROM " + table).fetchone()[0]
                         for table in ("runs", "cards", "grants", "deliveries"))

    def test_expiry_runs_frozen_plan_on_fresh_copy_without_new_runs_or_cards(self):
        f = self.case
        first = self.start()
        before = self.counts()
        old = first["receipt"]["acceptance"]
        self.assertEqual(self.expiry, datetime.fromisoformat(old["verified_at"]) + timedelta(minutes=30))
        with patch.object(joint, "_run_tests", wraps=joint._run_tests) as execute:
            f.now = self.expiry - timedelta(microseconds=1)
            joint.accept(*self.args)
            execute.assert_not_called()
            self.assertEqual(joint.report(*self.args)["receipt"]["acceptance"], old)
            f.now = self.expiry
            with self.assertRaises(LedgerError):
                joint.report(*self.args)
            joint.accept(*self.args)
            execute.assert_called_once()
        events = [e["payload"] for e in self.service.history(self.delivery) if e["kind"] == "verified"]
        self.assertEqual(len(events), 2)
        self.assertEqual(events[1]["previous_verification_sha256"], events[0]["verification_receipt_sha256"])
        self.assertEqual(events[0]["actual_tree"], events[1]["actual_tree"])
        self.assertNotEqual(events[0]["review_sha256"], events[1]["review_sha256"])
        second = joint.report(*self.args)
        new = second["receipt"]["acceptance"]
        self.assertEqual(new["verified_at"], old["expires_at"])
        self.assertGreater(new["expires_at"], old["expires_at"])
        self.assertNotEqual(new["verification_receipt_sha256"], old["verification_receipt_sha256"])
        for key in ("subject_sha256", "plan_sha256", "gate_sha256"):
            self.assertEqual(first["receipt"][key], second["receipt"][key])
        self.assertEqual(before, self.counts())
        f.assert_source_untouched()

    def test_expired_grant_stops_before_integration_without_handoff(self):
        f = self.case
        card = f.prepare(task_id="renew")
        f.ledger.approve(card["card_id"], card["card_sha256"], via="codex_prompt")
        joint.dispatch_worker(*self.args, task=f.task, edits={"ui.py": "ui = 2\n"})
        f.now += timedelta(hours=6)
        before = self.counts()
        self.assertEqual(joint.status(*self.args)["next"], "blocked")
        with self.assertRaises(LedgerError):
            joint.accept_worker(*self.args)
        with self.assertRaises(LedgerError):
            joint.integrate(*self.args)
        self.assertEqual(self.counts(), before)
        f.assert_source_untouched()

    def test_replaced_report_cannot_be_restored_even_before_expiry(self):
        f = self.case
        first = self.start()
        saved = joint._load(f.storage, "renew")
        f.tick()
        self.assertEqual(first, joint.report(*self.args))
        second = joint.report(*self.args, summary=first["receipt"]["summary"] | {"goal": "更新目標"})
        self.assertNotEqual(first["report_sha256"], second["report_sha256"])
        joint._save(f.storage, "renew", saved)
        with self.assertRaises(LedgerError):
            joint.apply(*self.args, report_sha256=first["report_sha256"], decision_ref="final:old", reason="old")
        decision = dict(operation_id="old-report", decision="accept_and_apply", delivery_id=self.delivery,
                        reason="old", decision_ref="final:old", approved_via="codex_prompt",
                        verification_receipt_sha256=first["receipt"]["acceptance"]["verification_receipt_sha256"],
                        expires_at=saved["report_expires_at"], report_sha256=first["report_sha256"],
                        acceptance_sha256=first["receipt"]["acceptance_sha256"])
        with self.assertRaisesRegex(LedgerError, "Latest joint report"):
            self.service.decide(self.run_id, joint._decision_file(f.storage, "renew", decision), accepted=True)
        f.assert_source_untouched()

    def test_changed_source_stops_before_retest_and_no_report(self):
        f = self.case
        self.start()
        f.now = self.expiry
        (f.repo / "contract.txt").write_bytes(b"changed\n")
        with patch.object(joint, "_run_tests") as execute, self.assertRaises(LedgerError):
            joint.accept(*self.args)
        execute.assert_not_called()
        self.assertEqual(self.service.journal.show(self.delivery)["validity"], "stale")
        with self.assertRaises(LedgerError):
            joint.report(*self.args)
        self.assertEqual((f.repo / "contract.txt").read_bytes(), b"changed\n")
        self.assertEqual((f.repo / "ui.py").read_bytes(), b"ui = 1\n")

    def test_failed_renewal_cannot_reuse_success(self):
        f = self.case
        marker = f.root / "first-run"
        first = self.start(f"from pathlib import Path; Path({str(marker)!r}).touch(exist_ok=False)")
        f.now = self.expiry
        self.assertEqual(joint.accept(*self.args)[0]["status"], "failed")
        self.assertEqual(joint.status(*self.args)["next"], "acceptance_failed")
        with self.assertRaises(LedgerError):
            joint.report(*self.args)
        with self.assertRaises(LedgerError):
            joint.apply(*self.args, report_sha256=first["report_sha256"], decision_ref="final:old", reason="old")
        f.assert_source_untouched()
