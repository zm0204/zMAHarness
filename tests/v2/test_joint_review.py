"""Consent, evidence recovery and progress for offline joint tasks."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import timedelta
from hashlib import sha256
import io
import json
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import patch

import test_joint_service
from mah import cli, joint_report, joint_service as joint
from mah.delivery_service import DeliveryService
from mah.ledger import LedgerError


class JointReviewTests(unittest.TestCase):
    def setUp(self):
        self.f = f = test_joint_service.JointServiceTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.storage = f.ledger.database.parent / "joint"
        self.args = f.manager, f.storage, "review"
        self.config = f.root / "harness.local.toml"
        self.service = DeliveryService(f.manager)
        self.enterContext(patch.object(cli, "GrantLedger", return_value=f.ledger))
        self.enterContext(patch("mah.cleanup.utc_now", side_effect=f.ledger.clock))

    def command(self, *args, mode="codex_prompt", terminal=None, expect=0):
        self.config.write_text(f'[paths]\nstate_dir = "state"\n[approval]\nmode = "{mode}"\n', encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        out.isatty = lambda: terminal is not None

        def respond(prompt):
            self.assertIsNotNone(terminal)
            if terminal == "deny":
                return "no"
            return re.search(r"(APPROVE|APPLY|REJECT) [\w-]+ [0-9A-F]{8}", prompt).group()

        with (redirect_stdout(out), redirect_stderr(err), patch("sys.stdin.isatty", return_value=out.isatty()),
              patch("builtins.input", side_effect=respond)):
            code = cli.main(["--config", str(self.config), *map(str, args)])
        self.assertEqual(code, expect, (out.getvalue(), err.getvalue()))
        return out.getvalue().strip()

    def earlier(self):
        with test_joint_service.earlier_cards():
            return self.prepare()

    def prepare(self, argv=None, cwd="."):
        f = self.f
        return joint.prepare(f.manager, f.storage, f.repo, task_id="review", task=f.task,
                             controller_files=["src/api.py"], worker_files=["ui.py"], shared=["contract.txt"],
                             acceptance_plan=[dict(test_id="smoke", cwd_relative=cwd,
                                                   argv=argv or [sys.executable, "-I", "-B", "-c", "pass"])])

    def approve(self, card, via="codex_prompt"):
        return self.f.ledger.approve(card["card_id"], card["card_sha256"], via=via,
                                     evidence="interactive_terminal_confirmation" if via == "manual_cli" else None)

    def worker(self, card, via="codex_prompt"):
        self.approve(card, via)
        joint.dispatch_worker(*self.args, task=self.f.task, edits={"ui.py": "ui = 2\n"})
        (Path(card["controller_workspace"]) / "src/api.py").write_bytes(b"api = 2\n")
        joint.accept_worker(*self.args)

    def integrate(self, argv=None):
        self.worker(self.prepare(argv))
        self.run_id = joint.integrate(*self.args)["run_id"]

    def report(self):
        self.integrate()
        joint.accept(*self.args)
        return joint.report(*self.args)

    def history(self):
        return self.service.history(self.service.result(self.run_id)["delivery"]["delivery_id"])

    def decide(self, action, report=None, **options):
        pin = ("--report-sha256", report["report_sha256"]) if report else ()
        return self.command("joint", action, "--task-id", "review", "--decision-ref", "final:reviewed",
                            "--reason", "author decision", *pin, **options)

    def test_card_prepare_show_and_terminal_are_identical(self):
        card = self.prepare(cwd="src")
        shown = self.command("card", "show", card["card_id"])
        manual = self.command("grant", "approve", card["card_id"], "--sha", card["card_sha256"],
                              "--via", "manual_cli", mode="manual_cli", terminal="deny", expect=10)
        self.assertEqual(shown, card["card_text"])
        self.assertEqual(manual, shown)
        for text in (str(self.f.repo).lower(), "核准後有效 120 分鐘", "Worker 逾時】60 秒",
                     "主控負責】src/api.py", "Worker 負責】ui.py", "工作目錄 src", "共用唯讀】contract.txt"):
            self.assertIn(text.lower(), shown.lower())
        self.assertNotRegex(shown, r"【唯讀檔案】.*src/api.py")
        self.assertEqual(self.f.ledger.list_grants(), [])

    def test_approval_mode_tightened_before_integration_of_an_earlier_card(self):
        self.worker(self.earlier())
        self.command("joint", "integrate", "--task-id", "review", mode="manual_cli", expect=10)
        self.assertEqual(len(self.f.ledger.list_grants()), 1)
        state = joint._load(self.f.storage, "review")
        self.assertIsNone(self.f.ledger.get_run(state["integration_run_id"]))
        self.command("grant", "approve", state["integration_card_id"], "--sha", state["integration_card_sha256"],
                     "--via", "manual_cli", mode="manual_cli", terminal="confirm")
        self.command("joint", "integrate", "--task-id", "review", mode="manual_cli")

    def test_original_manual_grant_blocks_weaker_integration(self):
        self.worker(self.earlier(), via="manual_cli")
        self.command("joint", "integrate", "--task-id", "review", expect=10)
        state = joint._load(self.f.storage, "review")
        self.command("grant", "approve", state["integration_card_id"], "--sha", state["integration_card_sha256"],
                     "--via", "codex_prompt", expect=10)
        self.assertIsNone(self.f.ledger.get_run(state["integration_run_id"]))

    def test_manual_apply_requires_typed_confirmation_and_records_mode(self):
        report = self.report()
        for terminal in (None, "deny"):
            self.decide("apply", report, mode="manual_cli", terminal=terminal, expect=10)
            self.assertEqual(self.history()[-1]["kind"], "verified")
            self.f.assert_source_untouched()
        out = self.decide("apply", report, mode="manual_cli", terminal="confirm")
        self.assertIn(report["text"], out)
        self.assertIn(report["report_sha256"], out)
        self.assertEqual(self.history()[-1]["payload"]["approved_via"], "manual_cli")
        self.assertEqual((self.f.repo / "ui.py").read_bytes(), b"ui = 2\n")

    def test_manual_reject_requires_typed_confirmation_and_records_mode(self):
        report = self.report()
        for terminal in (None, "deny"):
            self.decide("reject", report, mode="manual_cli", terminal=terminal, expect=10)
            self.assertEqual(self.history()[-1]["kind"], "verified")
        out = self.decide("reject", report, mode="manual_cli", terminal="confirm")
        self.assertIn(report["text"], out)
        self.assertEqual(self.history()[-2]["payload"]["approved_via"], "manual_cli")
        self.f.assert_source_untouched()

    def test_first_report_requires_exact_hash_and_cannot_extend_expired_approval(self):
        report = self.report()
        with self.assertRaises(SystemExit) as missing_sha:
            self.decide("apply")
        self.assertEqual(missing_sha.exception.code, 2)
        self.decide("apply", {"report_sha256": "0" * 64}, expect=10)
        self.f.now += timedelta(hours=6)
        self.command("joint", "report", "--task-id", "review", expect=10)
        self.decide("apply", report, expect=2)
        self.assertEqual(self.history()[-1]["kind"], "verified")
        self.f.assert_source_untouched()

    def test_rebuilt_report_with_false_test_hash_fails_independent_pins(self):
        original = self.report()
        receipt = original["receipt"]
        receipt["acceptance"]["tests"][0]["stdout_sha256"] = "7" * 64
        keys = ("subject", "summary", "acceptance_plan", "gate", "acceptance", "reported_at")
        forged = joint_report.build_report(**{key: receipt[key] for key in keys})
        folder = self.f.manager.root / self.run_id / "joint"
        (folder / (forged["report_sha256"] + ".json")).write_text(json.dumps(forged), encoding="utf-8")
        state = joint._load(self.f.storage, "review")
        state.update(report_sha256=forged["report_sha256"],
                     report_acceptance_sha256=forged["receipt"]["acceptance_sha256"])
        joint._save(self.f.storage, "review", state)
        view = self.service.result(self.run_id)["delivery"]
        self.service.journal.record_joint_report(view, forged)
        with patch.object(DeliveryService, "decide", side_effect=AssertionError("stale pins")):
            with self.assertRaises((LedgerError, joint_report.ReportError)):
                joint.apply(*self.args, report_sha256=forged["report_sha256"], decision_ref="final:bad", reason="bad")
        self.f.assert_source_untouched()

    def check_execution_failure(self, status):
        tests = joint.accept(*self.args)
        self.assertEqual(tests[0]["status"], status)
        self.assertIsNone(tests[0]["exit_code"])
        event = self.history()[-1]
        self.assertEqual(event["kind"], "discarded")
        self.assertEqual(event["payload"]["reason"], "verification_failed")
        directory = self.f.storage / "pair-review" / "acceptance"
        evidence = next(p.read_bytes() for p in directory.glob("*/evidence.json") if json.loads(p.read_bytes())["tests"])
        self.assertEqual(sha256(evidence).hexdigest(), event["payload"]["observation_sha256"])
        self.assertEqual(json.loads(evidence)["tests"][0]["execution_error"], status)
        self.assertEqual(joint.status(*self.args)["next"], "acceptance_failed")
        with self.assertRaises(LedgerError):
            joint.accept(*self.args)
        with self.assertRaises(LedgerError):
            joint.report(*self.args)
        self.f.assert_source_untouched()

    def test_timed_out_acceptance_recorded_once(self):
        self.integrate([sys.executable, "-I", "-B", "-c", "import time; time.sleep(10)"])
        with patch.object(joint, "TEST_TIMEOUT_SECONDS", 0.1):
            self.check_execution_failure("timed_out")

    def test_missing_executable_recorded_once(self):
        self.integrate([str(self.f.root / "missing-test-command")])
        self.check_execution_failure("error")

    def test_verified_before_state_save_recovers_without_reexecution(self):
        self.integrate()
        with patch.object(joint, "_save", side_effect=OSError("lost write")), self.assertRaises(OSError):
            joint.accept(*self.args)
        self.assertEqual(self.history()[-1]["kind"], "verified")
        with patch.object(joint, "_run_tests", side_effect=AssertionError("already verified")):
            self.assertEqual(joint.status(*self.args)["next"], "report")
            first = joint.report(*self.args)
            restored = joint.accept(*self.args)
            self.assertIsNotNone(restored)
            self.assertEqual(restored[0]["status"], "passed")
            state = joint._load(self.f.storage, "review")
            state["acceptance_tests"] = [dict(status="failed", test_id="invented")]
            joint._save(self.f.storage, "review", state)
            self.assertEqual(joint.status(*self.args)["integration"]["acceptance_tests"], restored)
            self.assertEqual(joint.report(*self.args)["receipt"]["acceptance"], first["receipt"]["acceptance"])

    def test_status_stops_for_interrupted_offline_worker(self):
        self.approve(self.prepare())
        joint.dispatch_worker(*self.args, task=self.f.task, edits={"ui.py": "ui = 2\n"}, scenario="interrupted")
        self.assertEqual(joint.status(*self.args)["next"], "stop_and_inspect")

    def test_status_stops_before_dispatch_if_source_changed(self):
        self.approve(self.prepare())
        (self.f.repo / "ui.py").write_bytes(b"changed\n")
        self.assertEqual(joint.status(*self.args)["next"], "stop_and_inspect")

    def test_status_blocks_rejected_card(self):
        self.f.ledger.reject_card(self.prepare()["card_id"])
        self.assertEqual(joint.status(*self.args)["next"], "blocked")

    def test_status_blocks_expired_grant(self):
        self.approve(self.prepare())
        self.f.now += timedelta(hours=3)
        self.assertEqual(joint.status(*self.args)["next"], "blocked")
