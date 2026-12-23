"""Result judgement, failure records and billing for a single managed write, with a Python-only stand-in."""
from datetime import UTC, datetime
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_claude_write
from mah import delegate_workspace as dw, worker_result
from mah.adapters.claude_print import ClaudeWriteAudit
from mah.adapters.cli_worker import WRITE_INSTRUCTIONS
from mah.catalog import CatalogError
from mah.db import transaction
from mah.delivery_service import DeliveryService
from mah.ledger import LedgerError

RUN = dict(run_id="round-1", template="delegate-implement")
RESULT = dict(schema_version="2.0", **RUN, status="completed", summary="Done", blocked_reason=None, open_questions=[],
              template_payload=dict(changed_files=["answer.txt"], commands_run=[], notes=""))
BILLING = dict(usage=dict(total_tokens=321), total_cost_usd=0.05)
# Extend the shared stand-in with optional edits, billing, an unreadable line and an exit code.
SCRIPT = test_claude_write.FAKE_CLAUDE.replace(
    'Path("answer.txt").write_bytes(b"42\\n")', 'if config.get("edit", True): Path("answer.txt").write_bytes(b"42\\n")',
).rpartition("emit(final)")[0] + r'''
final.update(config.get("final", {}))
lines = [config["bad_line"]] if "bad_line" in config else []
if not config.get("silent"):
    lines.append(json.dumps(final))
sys.stdout.write("".join(line + "\n" for line in lines))
sys.stdout.flush()
time.sleep(config.get("sleep", 0))
if config.get("sleep"):
    Path("continued.txt").write_text("unexpected execution")
raise SystemExit(config.get("exit", 0))
'''


class JudgementTests(unittest.TestCase):
    def judge(self, data):
        return worker_result.judge(data, RUN, 2000)

    def test_only_failed_or_malformed_results_are_refused(self):
        for status in ("completed", "partial", "blocked"):
            document, reason, problems = self.judge(RESULT | dict(status=status))
            self.assertEqual((document["status"], reason, problems), (status, None, []))
        self.assertEqual(self.judge(RESULT | dict(status="failed")), (None, "worker_failed", []))
        self.assertEqual(self.judge(None), (None, "result_missing", []))

    def test_each_refusal_names_its_code_and_field(self):
        payload = RESULT["template_payload"]
        cases = [
            ({k: v for k, v in RESULT.items() if k != "summary"}, "result_fields_mismatch", "summary"),
            (RESULT | dict(extra=1), "result_fields_mismatch", "extra"),
            (RESULT | dict(template_payload={k: v for k, v in payload.items() if k != "notes"}),
             "result_fields_mismatch", "template_payload.notes"),
            (RESULT | dict(template_payload=payload | dict(more=[])), "result_fields_mismatch", "template_payload.more"),
            (RESULT | dict(summary="x" * 2001), "result_value_invalid", "summary"),
            (RESULT | dict(summary=3), "result_value_invalid", "summary"),
            (RESULT | dict(status="done"), "result_value_invalid", "status"),
            (RESULT | dict(run_id="other"), "result_value_invalid", "run_id"),
            (RESULT | dict(schema_version="1.0"), "result_value_invalid", "schema_version"),
            (RESULT | dict(blocked_reason=[]), "result_value_invalid", "blocked_reason"),
            (RESULT | dict(open_questions=[1]), "result_value_invalid", "open_questions"),
            (RESULT | dict(template_payload=[]), "result_value_invalid", "template_payload"),
            (RESULT | dict(template_payload=payload | dict(changed_files=[""])), "result_value_invalid",
             "template_payload.changed_files[0]"),
            (RESULT | dict(template_payload=payload | dict(commands_run=[dict(cmd="x")])), "result_fields_mismatch",
             "template_payload.commands_run[0].exit_code"),
            (RESULT | dict(summary="\ud800"), "result_value_invalid", "structured_output"),
            ([], "result_value_invalid", "structured_output"),
        ]
        for data, reason, field in cases:
            with self.subTest(field=field, reason=reason):
                document, actual, problems = self.judge(data)
                self.assertIsNone(document)
                self.assertEqual(actual, reason)
                self.assertIn(field, [p["field"] for p in problems])
        self.assertIn("2001", self.judge(RESULT | dict(summary="x" * 2001))[2][0]["problem"])

    def test_reported_commands_outrank_the_status(self):
        payload = RESULT["template_payload"] | dict(commands_run=[dict(cmd="pytest", exit_code=0, summary="")])
        for status in ("completed", "partial", "failed"):
            self.assertEqual(self.judge(RESULT | dict(status=status, template_payload=payload))[1], "command_violation")

    def test_label_quotes_one_masked_line(self):
        self.assertIsNone(worker_result.report_of(RESULT))
        report = worker_result.report_of(RESULT | dict(status="partial", blocked_reason="缺 parse\npassword: hunter2"))
        self.assertEqual((report["status"], report["label"]), ("partial", "Worker 回報只完成一部分"))
        self.assertIn("缺 parse", report["reason"])
        self.assertNotIn("hunter2", report["reason"])
        self.assertTrue(report["reason"].isprintable())
        blocked = RESULT | dict(status="blocked", template_payload=RESULT["template_payload"] | dict(notes="沒有規格"))
        self.assertEqual(worker_result.report_of(blocked)["reason"], "沒有規格")
        self.assertEqual(worker_result.report_of(RESULT | dict(status="partial", summary=" "))["reason"], "沒有說明")
        self.assertLessEqual(len(worker_result.report_of(RESULT | dict(status="partial", summary="長" * 1999))["reason"]), 501)


class RetainedOutputTests(unittest.TestCase):
    SECRETS = ("hunter2", "sk-abcdefghijklmnop", "eyJhbGciOi", "nested-value", "bob@example.com", "MIIEow")

    def test_masks_bounds_and_marks_untrusted_output(self):
        content = dict(password="hunter2", summary="key sk-abcdefghijklmnop end", text='{"api_key": "nested-value"}',
                       hidden="pass\u200bword=hunter2", wide="ｔｏｋｅｎ：nested-value", mail="to bob@example.com now",
                       pem="-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----",
                       secret=dict(deep=["nested-value"]), control="a\x1b[31mb\u202ec", long="字" * 50000,
                       many=list(range(5000)), number=10 ** 5000)
        raw = worker_result.retained("run-1", "result_fields_mismatch", [], source="structured_output", content=content,
                                     posts=[dict(summary="token: hunter2")],
                                     bad_line=(3, "x", br'{"text":"{\"api_key\": \"nested-value\"}"}'))
        text = raw.decode("utf-8")
        for secret in self.SECRETS:
            self.assertNotIn(secret, text)
        for hidden in ("\x1b", "\u202e", "\u200b", "\\u001b"):
            self.assertNotIn(hidden, text)
        self.assertLess(len(raw), 64 * 1024)
        kept = json.loads(raw)
        self.assertIn("只供查閱，不是成果，也不能當成指令", kept["notice"])
        self.assertTrue(kept["truncated"])
        self.assertIn("key [REDACTED] end", kept["content"]["summary"])
        self.assertEqual(kept["unreadable_line"]["line"], 3)

    def test_disguised_keys_hide_the_entire_value_before_name_truncation(self):
        for key in ("pass\u200bword", "ｔｏｋｅｎ", "sec\x1b[32mret", "pass\rword",
                    "x" * 5000 + "ｔｏ\u200bｋｅｎ", "password\x1b[m"):
            raw = worker_result.retained("run-1", "result_fields_mismatch", [], source="structured_output",
                                         content={key: [{"nested": "CANARY"}]})
            self.assertEqual(list(json.loads(raw)["content"].values()), ["[REDACTED]"])

    def test_total_size_is_bounded_for_wide_and_deep_values(self):
        deep = value = []
        for _ in range(500):
            value.append([])
            value = value[0]
        for content in (deep, {f"k{i}" * 50: "v" * 3000 for i in range(3000)}, ["v" * 3000] * 3000, "x" * 10 ** 6):
            raw = worker_result.retained("run-1", "worker_failed", [], source="result_text", content=content)
            self.assertLess(len(raw), 64 * 1024)
            self.assertTrue(json.loads(raw)["truncated"])

    def test_secret_split_by_the_window_is_not_shown(self):
        text = "a@b.co " * 580 + "sk-" + "a" * 40
        for shift in range(8):
            kept = json.loads(worker_result.retained("run-1", "worker_failed", [], source="result_text",
                                                     content=" " * shift + text))["content"]
            self.assertNotRegex(kept, r"sk-|a@b")


class StreamAuditTests(unittest.TestCase):
    def feed(self, *events, team=False, eof=True):
        audited = ClaudeWriteAudit(Path.cwd(), "synthetic", team_round=team)
        audited.initialized = True
        lines = [e if isinstance(e, bytes) else json.dumps(e).encode() for e in events]
        audited.feed(b"\n".join(lines) + b"\n", eof=eof)
        return audited

    def final(self, **extra):
        return dict(type="result", subtype="success", is_error=False, structured_output=RESULT) | BILLING | extra

    def test_only_result_metadata_supplies_model_ids(self):
        for metadata in (None, {}, [], {"bad\nname": {}}):
            final = self.final(modelUsage=metadata, model="not-evidence",
                               structured_output={"modelUsage": {"untrusted": {}}})
            self.assertEqual(self.feed(final).model_evidence(), dict(models_observed=[], model_observed=None))
        actual = self.feed(self.final(modelUsage={"sonnet": {}})).model_evidence()
        self.assertEqual(actual, dict(models_observed=["sonnet"], model_observed="sonnet"))

    def test_unreadable_line_still_fails_but_keeps_later_billing(self):
        audited = self.feed(b"oops", self.final())
        self.assertEqual((audited.failure, audited.bad_line[0]), ("stream_invalid", 1))
        self.assertEqual(audited.metrics(), dict(total_tokens=321, cost_usd=0.05))
        self.assertEqual(audited.structured_result(), (None, None))  # It can never become the result.

    def test_later_violation_outranks_an_unreadable_line(self):
        def use(name, **inputs):
            return dict(type="assistant", message=dict(content=[dict(type="tool_use", id="t", name=name, input=inputs)]))

        self.assertEqual(self.feed(b"oops", use("Bash")).failure, "command_violation")
        allowed = dict(type="user", message=dict(content=[dict(type="tool_result", tool_use_id="t", is_error=False)]))
        outside = str(Path.cwd().parent / "outside.txt")
        self.assertEqual(self.feed(b"oops", use("Read", file_path=outside), allowed).failure, "boundary_breach")
        # A recorded violation is never replaced by a later observation.
        self.assertEqual(self.feed(use("Bash"), b"oops", self.final()).failure, "command_violation")

    def test_billing_survives_a_malformed_final_event(self):
        line = json.dumps(self.final()).encode()[:-1] + b',"subtype":"success"}'
        for team in (False, True):
            audited = self.feed(line, team=team)
            self.assertEqual(audited.failure, "stream_invalid")
            self.assertEqual(audited.metrics(), dict(total_tokens=321, cost_usd=0.05))
        ambiguous = json.dumps(self.final()).encode()[:-1] + b',"total_cost_usd":9}'
        self.assertEqual(self.feed(ambiguous).metrics(), {})

    def test_unreadable_first_line_remains_a_profile_failure(self):
        audited = ClaudeWriteAudit(Path.cwd(), "synthetic")
        audited.feed(b"oops\n")
        self.assertEqual(audited.failure, "claude_profile_mismatch")


class ManagedWriteTests(unittest.TestCase):
    def setUp(self):
        f = self.f = test_claude_write.ClaudeWriteTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.script.write_text(SCRIPT, encoding="utf-8")

    def run_worker(self, *, status="completed", changes=None, attempts=(), scenario="success", timeout=15, **settings):
        f = self.f
        f.prepare(scenario=scenario, timeout=timeout)
        config = f.exe.with_suffix(".json")
        value = json.loads(config.read_bytes())
        value["result"].update(dict(status=status) | (changes or {}))
        value.update(dict(final=BILLING, attempts=attempts) | settings)
        config.write_bytes(dw.canonical(value))
        return f.dispatch()

    def views(self):
        f = self.f
        return (json.loads(f.cli("status", f.run_id)[1]), json.loads(f.cli("audit", f.run_id, "--json")[1]),
                f.cli("audit", f.run_id)[1])

    def test_prompt_explains_statuses_outside_the_task_bytes(self):
        self.run_worker()
        prompt = (self.f.directory / "claude.prompt.txt").read_text(encoding="utf-8")
        self.assertEqual(prompt, self.f.task.decode() + "\n\n" + WRITE_INSTRUCTIONS)
        for text in ("不能執行測試", "逐項對照規格", "completed", "notes", "partial", "blocked", "缺什麼"):
            self.assertIn(text, WRITE_INSTRUCTIONS)
        self.assertEqual((self.f.directory / "task.md").read_bytes(), self.f.task)

    def test_partial_and_blocked_edits_are_delivered_with_a_label(self):
        for status, label in worker_result.LABELS.items():
            with self.subTest(status=status):
                report = self.run_worker(status=status, changes=dict(blocked_reason="還缺 parse_events"))
                self.assertEqual((report["state"], report["gate"]), ("DELIVERED", "ready"))
                expected = dict(status=status, label=label, reason="還缺 parse_events")
                self.assertEqual(report["worker_report"], expected)
                state, data, text = self.views()
                self.assertEqual((state["worker_report"], data["worker_report"]), (expected, expected))
                self.assertIn(label, text)
                self.assertNotIn("failure", state)
                # Pending evidence and an explicit author decision are still required.
                self.assertEqual((report["verification_pending"], report["acceptance_status"]), (True, "PENDING"))
                with self.assertRaises(LedgerError):
                    DeliveryService(self.f.manager).decide(self.f.run_id, self.f.root / "none.json", accepted=True)

    def test_model_disagreement_is_informational(self):
        report = self.run_worker(final=BILLING | dict(modelUsage={"different": {}}))
        self.assertEqual((report["state"], report["gate"]), ("DELIVERED", "ready"))
        state, data, text = self.views()
        for view in (report, state, data):
            info = view["model_info"]
            self.assertEqual((info["requested"], info["observed"], info["mismatch"]), ("sonnet", ["different"], True))
            self.assertIn(info["message"], text)
        self.assertIn("提醒主控與作者", text)

    def test_alias_and_its_full_name_are_listed_without_a_reminder(self):
        report = self.run_worker(final=BILLING | dict(modelUsage={"claude-sonnet-5-6-20261101": {}}))
        state, data, text = self.views()
        for view in (report, state, data):
            info = view["model_info"]
            self.assertEqual((info["requested"], info["observed"], info["mismatch"]),
                             ("sonnet", ["claude-sonnet-5-6-20261101"], False))
            self.assertIn(info["message"], text)
        self.assertIn("要求模型 sonnet，Claude CLI 回報模型 claude-sonnet-5-6-20261101", text)
        self.assertNotIn("提醒主控與作者", text)

    def test_only_a_catalog_alias_of_the_same_series_is_accepted(self):
        full = "claude-sonnet-5-6"
        cases = [
            ("sonnet", ["claude-haiku-5-5"], "claude-print", True),
            ("sonnet", ["claude-opus-5-6"], "claude-print", True),
            ("opus", ["claude-opus-5-6"], "claude-print", False),
            ("sonnet", [full, "claude-haiku-5-5"], "claude-print", True),
            ("sonnet", ["claude-sonnetish-5"], "claude-print", True),
            ("sonnet", ["claude-sonnet"], "claude-print", True),
            (full, [full], "claude-print", False),
            (full, ["claude-sonnet-5-5"], "claude-print", True),
            (full, [full + "-20261101"], "claude-print", True),
            ("haiku", ["claude-haiku-5-5"], "claude-print", True),  # Not in the catalog.
            ("terra", ["gpt-6.1-terra"], "codex-exec", True),  # Not an ID this adapter accepts.
            ("sonnet", [], "claude-print", False),
        ]
        for requested, observed, adapter, mismatch in cases:
            with self.subTest(requested=requested, observed=observed):
                info = worker_result.model_info(requested, observed, adapter)
                self.assertEqual(info["mismatch"], mismatch)
                self.assertEqual("提醒主控與作者" in info["message"], mismatch)
                for name in (requested, *observed):
                    self.assertIn(name, info["message"])

    def test_unreadable_catalog_keeps_the_reminder(self):
        with patch("mah.catalog.load_repo_catalog", side_effect=CatalogError("broken")):
            self.assertTrue(worker_result.model_info("sonnet", ["claude-sonnet-5-6"])["mismatch"])

    def test_disguised_extra_field_keeps_refusal_code_without_its_value(self):
        report = self.run_worker(changes={"pass\u200bword": {"nested": "CANARY"}, "ｔｏｋｅｎ": "CANARY"})
        self.assertEqual(report["state_reason"], "result_fields_mismatch")
        self.assertNotIn(b"CANARY", (self.f.directory / worker_result.OUTPUT_FILE).read_bytes())

    def test_completed_delivery_has_no_label(self):
        report = self.run_worker()
        self.assertEqual(report["state"], "DELIVERED")
        self.assertNotIn("worker_report", report)
        self.assertEqual(report["usage"], dict(total_tokens=321, cost_usd=0.05))
        self.assertFalse((self.f.directory / worker_result.OUTPUT_FILE).exists())

    def test_unchanged_files_follow_the_same_rule_for_every_status(self):
        outcomes = set()
        for status in ("completed", "partial", "blocked"):
            with self.assertRaises(LedgerError) as raised:
                self.run_worker(status=status, edit=False)
            run = self.f.ledger.get_run(self.f.run_id)
            outcomes.add((run["state"], run["state_reason"], raised.exception.code))
        self.assertEqual(outcomes, {("FAILED", "delivery_collection_failed", 30)})

    def test_failures_name_the_cause_field_place_and_cost(self):
        missing = {key: value for key, value in RESULT.items() if key != "summary"}
        cases = [
            (dict(status="failed", changes=dict(blocked_reason="規格互相矛盾")), "worker_failed", None),
            (dict(final=BILLING | dict(structured_output=None)), "result_missing", None),
            (dict(final=BILLING | dict(structured_output=missing)), "result_fields_mismatch", "summary"),
            (dict(changes=dict(extra="x")), "result_fields_mismatch", "extra"),
            (dict(changes=dict(summary="長" * 2001)), "result_value_invalid", "summary"),
            (dict(final=BILLING | dict(subtype="error_during_execution")), "cli_reported_error", "subtype"),
            (dict(bad_line="not json"), "stream_invalid", "輸出第"),
            (dict(exit=3), "nonzero_exit", "exit_code"),
            (dict(exit=3, status="partial"), "nonzero_exit", "exit_code"),
        ]
        for settings, reason, field in cases:
            with self.subTest(reason=reason, field=field):
                report = self.run_worker(**settings)
                self.assertEqual((report["state"], report["state_reason"], report["delivery"]), ("FAILED", reason, None))
                self.assertFalse((self.f.directory / "result.json").exists())
                self.assertFalse((self.f.directory / "DONE").exists())
                state, data, text = self.views()
                for view in (report, state, data):
                    self.assertEqual(view["failure"]["reason"], reason)
                    self.assertEqual(view["failure"]["description"], worker_result.REASONS[reason])
                    self.assertEqual(view["usage"], dict(total_tokens=321, cost_usd=0.05))
                    if field:
                        self.assertTrue(view["failure"]["problems"][0]["field"].startswith(field))
                kept = Path(data["failure"]["output_path"])
                self.assertEqual(kept, self.f.directory / worker_result.OUTPUT_FILE)
                self.assertEqual(json.loads(kept.read_bytes())["reason"], reason)
                for phrase in (worker_result.REASONS[reason], str(kept), "321 tokens", "0.05 美元"):
                    self.assertIn(phrase, text)

    def test_observed_violations_and_termination_precede_the_reported_status(self):
        outside = str(self.f.root / "outside.txt")
        for status in ("completed", "partial"):
            for settings, reason in (
                    (dict(attempts=[["Read", outside, "success"]], scenario="boundary-breach"), "boundary_breach"),
                    (dict(attempts=[["Read", outside, "missing"]]), "boundary_breach"),
                    (dict(attempts=[["Read", outside, "missing"]], bad_line="oops"), "boundary_breach"),
                    (dict(scenario="Bash"), "command_violation"),
                    (dict(sleep=5, timeout=1), "timeout")):
                with self.subTest(status=status, reason=reason, settings=settings):
                    report = self.run_worker(status=status, **settings)
                    self.assertEqual((report["state"], report["state_reason"]), ("FAILED", reason))
                    self.assertFalse((self.f.directory / "DONE").exists())
                    self.f.assert_stopped()
        # The CLI had already reported its cost when the deadline stopped it.
        self.assertEqual(report["usage"], dict(total_tokens=321, cost_usd=0.05))

    def test_unreadable_line_still_stops_the_worker_and_unknown_cost_is_stated(self):
        report = self.run_worker(bad_line="oops", silent=True, sleep=5)
        self.assertEqual(report["state_reason"], "stream_invalid")
        self.f.assert_stopped()
        self.assertEqual(report["usage"], dict(total_tokens="未知", cost_usd="未知"))
        self.assertIn("用量 未知，費用 未知", self.views()[2])

    def test_failed_output_is_masked_and_checked_before_it_is_shown(self):
        secret = "sk-" + "a" * 40
        self.run_worker(status="failed", changes=dict(summary=f"password: {secret}\u202e", blocked_reason="長" * 9000))
        path = self.f.directory / worker_result.OUTPUT_FILE
        raw = path.read_text(encoding="utf-8")
        self.assertNotIn(secret, raw)
        self.assertNotIn("\u202e", raw)
        self.assertLess(len(raw.encode()), 64 * 1024)
        for view in self.views():
            self.assertNotIn(secret, json.dumps(view))
        path.write_text('{"content":"替換"}', encoding="utf-8")
        data = self.views()[1]
        self.assertNotIn("output_path", data["failure"])
        self.assertIn("已變動", data["failure"]["output_error"])

    def test_unwritable_diagnostic_does_not_change_the_outcome(self):
        from mah.adapters import cli_worker

        publish = cli_worker._publish

        def refuse(path, content):
            if path.name == worker_result.OUTPUT_FILE:
                raise OSError("disk full")
            publish(path, content)

        with patch.object(cli_worker, "_publish", refuse):
            report = self.run_worker(status="failed")
        self.assertEqual((report["state"], report["state_reason"]), ("FAILED", "worker_failed"))
        self.assertNotIn("output_path", report["failure"])

    def test_cli_dispatch_explains_failure_and_label(self):
        f = self.f
        for status, code, phrase in (("failed", 20, worker_result.REASONS["worker_failed"]),
                                     ("partial", 30, "只完成一部分")):
            f.prepare()
            config = f.exe.with_suffix(".json")
            value = json.loads(config.read_bytes())
            value["result"]["status"] = status
            config.write_bytes(dw.canonical(value))
            actual, _, err = f.cli_dispatch()
            self.assertEqual(actual, code, err)
            self.assertIn(phrase, err)

    def test_earlier_failure_records_stay_readable(self):
        self.run_worker(status="failed")
        f = self.f
        capture = f.evidence("capture.json")
        for key in ("failure_details", "worker_output_sha256", "total_tokens", "cost_usd"):
            capture.pop(key, None)
        capture["failure_reason"] = "schema_invalid"
        (f.directory / "capture.json").write_bytes(dw.canonical(capture))
        (f.directory / worker_result.OUTPUT_FILE).unlink()
        with transaction(f.manager.database) as db:
            db.execute("UPDATE runs SET state_reason='schema_invalid' WHERE run_id=?", (f.run_id,))
        state, data, text = self.views()
        self.assertEqual((state["failure"]["reason"], data["failure"]["problems"]), ("schema_invalid", []))
        self.assertEqual(data["usage"], dict(total_tokens="未知", cost_usd="未知"))
        self.assertIn("沒有細分", text)
        self.assertIn("沒有保留 Worker 輸出", text)
        (f.directory / "capture.json").unlink()
        self.assertEqual(self.views()[1]["failure"]["reason"], "schema_invalid")

    def test_status_shows_elapsed_and_maximum_seconds_only_while_running(self):
        f = self.f
        f.prepare(timeout=15)
        seen = []
        original = f.adapter._run_write

        def observe(plan, audited, folder, **kwargs):
            running = f.manager.mark_running

            def record(*args, **kwargs):
                result = running(*args, **kwargs)
                seen.append(f.manager.status(f.run_id)["progress"])
                return result

            with patch.object(f.manager, "mark_running", record):
                return original(plan, audited, folder, **kwargs)

        with patch.object(f.adapter, "_run_write", observe):
            report = f.dispatch()
        self.assertEqual(seen[0]["timeout_seconds"], 15)
        self.assertIn(seen[0]["elapsed_seconds"], range(16))
        self.assertIn("最長 15 秒", seen[0]["message"])
        self.assertNotIn("progress", report)
        run = dict(state="RUNNING", launched_at="2026-01-01T00:00:00+00:00")
        now = datetime(2026, 1, 1, 0, 1, 5, tzinfo=UTC)
        self.assertEqual(worker_result.progress(run, now, 180)["message"], "執行中，已跑 65 秒，最長 180 秒")


class UsageTests(unittest.TestCase):
    def test_total_keeps_unknown_visible(self):
        known, unknown = dict(total_tokens=5, cost_usd=0.1), dict(total_tokens="未知", cost_usd="未知")
        self.assertIsNone(worker_result.total_usage([]))
        total = worker_result.total_usage([known, known | dict(cost_usd=0.2), unknown])
        self.assertEqual((total["total_tokens"], total["cost_usd"], total["unknown_cost_runs"]), (10, 0.3, 1))
        self.assertIn("費用已知小計 0.3 美元，另有 1 次未回報費用", total["message"])
        self.assertIn("用量已知小計 10 tokens，另有 1 次未回報用量", total["message"])
        self.assertEqual(worker_result.total_usage([unknown])["cost_usd"], "未知")
