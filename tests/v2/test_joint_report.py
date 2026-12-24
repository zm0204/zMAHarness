"""Offline examples for mah.joint_report. Every observation is synthetic."""
from copy import deepcopy
from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from mah import joint_report as jr


def h(value):
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return sha256(raw.encode("utf-8")).hexdigest()


VERIFIED = "2026-01-01T10:00:00.000000+00:00"
REPORTED = "2026-01-01T10:01:00Z"
DECIDED = "2026-01-01T10:02:00Z"
NOW = "2026-01-01T10:03:00Z"
EXPIRES = "2026-01-01T11:00:00Z"


def spec(name):
    return dict(test_id=name, argv=["stand-in", "--case", name], cwd_relative=".",
                environment_policy_sha256=h("policy"))


def example():
    subject = dict(task_id="task-1", task_sha256=h("task"), source_head="a" * 40,
                   source_sha256=h("source"), base_manifest_sha256=h("base"),
                   controller_run_id="left", controller_patch_sha256=h("left patch"),
                   worker_run_id="right", worker_patch_sha256=h("right patch"),
                   worker_receipt_sha256=h("worker receipt"), candidate_sha256=h("candidate receipt"),
                   candidate_manifest_sha256=h("integrated files"), candidate_modes_sha256=h({"a": "100644"}),
                   candidate_patch_sha256=h("combined patch"))
    summary = dict(goal="匯出清單", risks=["大量資料尚未量測"], objections=[
                       dict(summary="欄位順序待確認", status="resolved", resolution="依檔案順序")],
                   unknowns=["舊版相容性"],
                   controller=dict(goal="串接匯出流程", changes=["新增匯出入口"],
                                   self_tests=[dict(test_id="preview", status="passed")]),
                   worker=dict(goal="處理資料格式", changes=["修正空欄位"], self_tests=[],
                               duration_seconds=0, total_tokens=0, cost_usd=0.0))
    core = dict(integrity=True, paths=True, scope=True, size=True, secret_patterns=True)
    check = dict(subject_sha256=h(subject), check_id="check-1", check_receipt_sha256=h("gate receipt"),
                 validity="valid", core_checks=core, verdict="READY", category=None, finding_ids=[])
    gate = dict(check=check, override=None)
    plan = {name: jr.test_spec_sha256(spec(name)) for name in ("empty", "normal")}
    tests = [dict(test_id=name, spec_sha256=value, status="passed", exit_code=0,
                  stdout_sha256=h(name), stderr_sha256=h("")) for name, value in plan.items()]
    acceptance = dict(kind="independent_acceptance", frozen=True, confirmed=True,
                      verified_at=VERIFIED, expires_at=EXPIRES, subject_sha256=h(subject),
                      actual_manifest_sha256=subject["candidate_manifest_sha256"],
                      actual_modes_sha256=subject["candidate_modes_sha256"],
                      gate_sha256=h(gate), plan_sha256=h(plan),
                      verification_receipt_sha256=h("frozen receipt"), tests=tests)
    return dict(subject=subject, summary=summary, acceptance_plan=plan,
                gate=gate, acceptance=acceptance, reported_at=REPORTED)


def legacy_example(build=example):
    """The same report as issued before objections carried a state."""
    data = build()
    data["summary"]["objections"] = ["欄位順序待確認"]
    return dict(data, objection_rule=None)


def overridden():
    data = example()
    gate = data["gate"]
    gate["check"].update(verdict="BLOCKED", category="finding_high", finding_ids=["A", "B"])
    gate["override"] = dict(actor="user", decision_ref="override:1", reason="已逐項確認",
                            finding_ids=["B", "A"], check_sha256=h(gate["check"]))
    data["acceptance"]["gate_sha256"] = h(gate)
    return data


def request(data, action="accept_and_apply"):
    report = jr.build_report(**data)
    current = dict(task_id=data["subject"]["task_id"], report_sha256=report["report_sha256"],
                   subject_sha256=h(data["subject"]), plan_sha256=h(data["acceptance_plan"]),
                   gate_sha256=h(data["gate"]) if data["gate"] else None,
                   acceptance_sha256=h(data["acceptance"]) if data["acceptance"] else None)
    decision = dict(kind="joint_final_decision", actor="user", task_id=current["task_id"],
                    decision=action, decision_ref="final:1", decided_at=DECIDED,
                    report_sha256=current["report_sha256"], acceptance_sha256=current["acceptance_sha256"])
    return dict(report=report, decision=decision, user_decision_sha256=h(decision),
                current=current, prior_decisions=[], now=NOW)


class JointReportTests(unittest.TestCase):
    def test_local_times_pinned_across_timezones_and_legacy_hash(self):
        with patch.object(jr, "local_offset", return_value=480, create=True):
            report = jr.build_report(**example())
        self.assertIn("19:00:00（UTC+8）", report["text"])
        self.assertIn("18:01:00（UTC+8）", report["text"])
        with patch.object(jr, "local_offset", return_value=0):
            self.assertEqual(jr.verify_report(report), report["receipt"])
            old = jr.build_report(**legacy_example(), time_offsets=None)
            self.assertEqual(old["report_sha256"], "0a2f0a85e5cbb6b20deb3ec00af8eb945f87e7a59f3c13ead45603a45b1343c1")
            self.assertEqual(jr.verify_report(old)["text_sha256"],
                             "666c8f1184cd8df6845da2064f1275bfcd42f70561013f2a1c5499e82ad67b21")

    def test_offline_detached_reproducible_report(self):
        with patch("subprocess.Popen", side_effect=AssertionError), patch("builtins.open", side_effect=AssertionError):
            data = example()
            before = deepcopy(data)
            args = request(data)
            self.assertTrue(jr.validate_decision(**args)["can_apply"])
            self.assertEqual(before, data)
            report = args["report"]
            data["summary"]["controller"]["changes"].clear()
            data["acceptance"]["tests"].clear()
            self.assertEqual(report, jr.build_report(**before))
            receipt = jr.verify_report(json.loads(json.dumps(report)))
        self.assertEqual(h(receipt), report["report_sha256"])
        self.assertEqual(sha256(report["text"].encode()).hexdigest(), receipt["text_sha256"])
        for name, source in (("subject", "subject"), ("gate", "gate"), ("plan", "acceptance_plan"),
                             ("acceptance", "acceptance")):
            self.assertEqual(h(before[source]), receipt[name + "_sha256"])
        before["acceptance_plan"] = dict(reversed(list(before["acceptance_plan"].items())))
        self.assertEqual(report, jr.build_report(**before))
        self.assertNotIn("stand-in", json.dumps(receipt))
        for text in ("匯出清單", "串接匯出流程", "處理資料格式", "新增匯出入口", "修正空欄位",
                     "a" * 40, "READY", "使用者覆寫　無", "開發自測", "preview", "獨立驗收", "已凍結",
                     "normal", "大量資料尚未量測", "欄位順序待確認", "舊版相容性",
                     "時間 未知", "用量 未知", "成本 未知", "時間 0 秒", "用量 0 tokens", "成本 0.0 美元",
                     "採納並套用", "要求修改", "拒絕"):
            self.assertIn(text, report["text"])
        self.assertIsNone(receipt["summary"]["cost_usd"])

    def test_all_choices_and_separate_user_pin(self):
        for action in ("accept_and_apply", "request_changes", "reject"):
            args = request(example(), action)
            outcome = jr.validate_decision(**args)
            self.assertEqual(action, outcome["decision"])
            self.assertEqual(action == "accept_and_apply", outcome["can_apply"])
            self.assertEqual(h("candidate receipt") if outcome["can_apply"] else None, outcome["candidate_sha256"])
            args["decision"]["decision"] = "reject" if outcome["can_apply"] else "accept_and_apply"
            with self.assertRaises(jr.ReportError):
                jr.validate_decision(**args)

    def assertBlocked(self, data):
        args = request(data)
        self.assertTrue(args["report"]["receipt"]["blockers"])
        self.assertIn("不得採納", args["report"]["text"])
        with self.assertRaises(jr.ReportError):
            jr.validate_decision(**args)
        for action in ("request_changes", "reject"):
            self.assertFalse(jr.validate_decision(**request(data, action))["can_apply"])

    def test_self_tests_cannot_replace_independent_acceptance(self):
        data = example()
        data["acceptance"] = None
        self.assertBlocked(data)
        data["gate"] = None
        self.assertBlocked(data)
        data = example()
        data["acceptance"]["kind"] = "development"
        with self.assertRaises(jr.ReportError):
            jr.build_report(**data)

    def test_contradictions_even_with_freshly_hashed_documents(self):
        for delta in (dict(frozen=False), dict(confirmed=False), dict(tests=[]),
                      dict(subject_sha256=h("other")), dict(actual_manifest_sha256=h("other")),
                      dict(actual_modes_sha256=h({"a": "100755"})),
                      dict(gate_sha256=h("other")), dict(plan_sha256=h("other")),
                      dict(verified_at=DECIDED), dict(expires_at=REPORTED)):
            with self.subTest(delta=delta):
                data = example()
                data["acceptance"].update(delta)
                self.assertBlocked(data)
        for delta in (dict(status="failed"), dict(status="skipped"), dict(status="timed_out"),
                      dict(exit_code=1), dict(exit_code=None), dict(spec_sha256=h("other")),
                      dict(test_id="extra")):
            with self.subTest(delta=delta):
                data = example()
                data["acceptance"]["tests"][0].update(delta)
                self.assertBlocked(data)
        data = example()
        data["acceptance"]["tests"].append(data["acceptance"]["tests"][0])
        self.assertBlocked(data)
        data["acceptance_plan"].clear()
        data["acceptance"].update(plan_sha256=h({}), tests=[])
        self.assertBlocked(data)

    def test_actual_command_directory_and_environment_are_bound(self):
        for delta in (dict(argv=["other"]), dict(cwd_relative="sub"), dict(environment_policy_sha256=h("new"))):
            data = example()
            observed = spec("empty") | delta
            data["acceptance"]["tests"][0]["spec_sha256"] = jr.test_spec_sha256(observed)
            self.assertBlocked(data)
        with self.assertRaises(jr.ReportError):
            jr.test_spec_sha256(spec("empty") | {"cwd_relative": "../outside"})

    def test_each_subject_field_is_bound_at_verification(self):
        for key in example()["subject"]:
            with self.subTest(key=key):
                data = example()
                data["subject"][key] = "b" * 40 if key == "source_head" else h("other")
                self.assertBlocked(data)

    def test_pinned_review_projection_and_modes(self):
        subject = example()["subject"]
        review = {key: subject[key] for key in ("task_id", "source_head", "base_manifest_sha256",
                                                "controller_run_id", "worker_run_id", "worker_receipt_sha256")}
        review.update(format="candidate-review-v1", task_sha256=h("worker task"))
        for role in ("controller", "worker", "candidate"):
            review[role] = dict(patch_sha256=subject[role + "_patch_sha256"])
        review["candidate"].update(manifest_sha256=subject["candidate_manifest_sha256"], modes={"a": "100644"})
        subject["candidate_sha256"] = h(review)
        args = {k: subject[k] for k in ("task_sha256", "source_sha256", "candidate_sha256")}
        self.assertEqual(subject, jr.subject_from_review(review, **args))
        review["candidate"]["modes"]["a"] = "100755"
        with self.assertRaises(jr.ReportError):
            jr.subject_from_review(review, **args)
        del review["candidate"]["modes"]
        args["candidate_sha256"] = h(review)
        with self.assertRaises(jr.ReportError):
            jr.subject_from_review(review, **args)

    def test_gate_and_override_must_match_current_findings(self):
        args = request(overridden())
        self.assertTrue(jr.validate_decision(**args)["can_apply"])
        for value in ("BLOCKED", "覆寫（有效）", "已逐項確認", "B、A", "閘門最終結果　通過"):
            self.assertIn(value, args["report"]["text"])
        for delta in (dict(finding_ids=["A"]), dict(finding_ids=["A", "B", "A"]),
                      dict(finding_ids=["A", "C"]), dict(check_sha256=h("old")), None):
            with self.subTest(override=delta):
                data = overridden()
                gate = data["gate"]
                gate["override"] = gate["override"] | delta if delta else None
                data["acceptance"]["gate_sha256"] = h(gate)
                self.assertBlocked(data)
        for delta in (dict(validity="stale"), dict(category="checker_error"), dict(category="core_failed"),
                      dict(category="artifact_invalid"), dict(verdict="READY"), dict(subject_sha256=h("other")),
                      dict(core_checks=example()["gate"]["check"]["core_checks"] | {"scope": False})):
            with self.subTest(check=delta):
                data = overridden()
                gate = data["gate"]
                gate["check"].update(delta)
                gate["override"]["check_sha256"] = h(gate["check"])
                data["acceptance"]["gate_sha256"] = h(gate)
                self.assertBlocked(data)
        data = overridden()
        data["gate"]["override"]["reason"] = "更新覆寫理由"
        self.assertBlocked(data)
        data = example()
        data["gate"]["check"]["finding_ids"] = ["unresolved"]
        data["acceptance"]["gate_sha256"] = h(data["gate"])
        self.assertBlocked(data)

    def test_tampering_with_receipt_text_or_presented_version(self):
        for field in ("summary", "gate", "acceptance", "text", "blockers"):
            with self.subTest(field=field):
                args = request(example())
                report = args["report"]
                receipt = report["receipt"]
                if field == "summary":
                    receipt["summary"]["risks"].clear()
                elif field == "gate":
                    receipt["gate"]["check"]["core_checks"]["scope"] = False
                elif field == "acceptance":
                    receipt["acceptance"]["tests"][0]["stdout_sha256"] = h("changed")
                elif field == "text":
                    report["text"] += "\n已採納"
                    receipt["text_sha256"] = sha256(report["text"].encode()).hexdigest()
                else:
                    receipt["blockers"] = ["tampered"]
                report["report_sha256"] = h(receipt)
                with self.assertRaises(jr.ReportError):
                    jr.verify_report(report)

        args = request(example())
        other = example()
        other["summary"]["risks"] = []
        args["report"] = jr.build_report(**other)
        with self.assertRaises(jr.ReportError):
            jr.validate_decision(**args)
        args["decision"]["report_sha256"] = args["report"]["report_sha256"]
        args["user_decision_sha256"] = h(args["decision"])
        with self.assertRaises(jr.ReportError):
            jr.validate_decision(**args)

    def test_current_pins_and_expiration_are_rechecked_at_use(self):
        for key in request(example())["current"]:
            with self.subTest(key=key):
                args = request(example())
                args["current"][key] = h("changed")
                with self.assertRaises(jr.ReportError):
                    jr.validate_decision(**args)
        args = request(example())
        args["now"] = EXPIRES
        with self.assertRaises(jr.ReportError):
            jr.validate_decision(**args)
        args["now"] = "2026-01-01T10:59:59.999999Z"
        self.assertTrue(jr.validate_decision(**args)["can_apply"])

    def test_other_approvals_wrong_scope_and_invalid_decision_times(self):
        for delta in (dict(kind="grant_approved"), dict(kind="card_approved"), dict(actor="controller"),
                      dict(actor="worker"), dict(decision_ref="Grant:1"), dict(decision_ref="card:approved"),
                      dict(decision_ref="override:1"), dict(decision_ref="abcd" * 8), dict(decision="accept"),
                      dict(task_id="task-2"), dict(report_sha256=h("other")), dict(acceptance_sha256=None),
                      dict(acceptance_sha256=h("other")), dict(decided_at=VERIFIED), dict(decided_at=EXPIRES),
                      dict(decided_at="2026-01-01T10:02:00"), dict(decided_at="2026-02-30T10:02:00Z"),
                      dict(approved=True)):
            with self.subTest(delta=delta):
                args = request(overridden())
                args["decision"].update(delta)
                args["user_decision_sha256"] = h(args["decision"])
                with self.assertRaises(jr.ReportError):
                    jr.validate_decision(**args)

    def test_one_choice_per_report_and_no_reuse_across_revisions(self):
        for action in ("accept_and_apply", "request_changes", "reject"):
            first = request(example(), action)
            jr.validate_decision(**first)
            prior = [first["decision"]]
            for next_action in ("accept_and_apply", "request_changes", "reject"):
                args = request(example(), next_action)
                args["prior_decisions"] = prior
                with self.assertRaises(jr.ReportError):
                    jr.validate_decision(**args)
                args["decision"]["decision_ref"] = "final:2"
                args["user_decision_sha256"] = h(args["decision"])
                with self.assertRaises(jr.ReportError):
                    jr.validate_decision(**args)

            revised = example()
            revised["summary"]["objections"] = []
            revised["reported_at"] = DECIDED
            args = request(revised)
            args["prior_decisions"] = prior
            with self.assertRaises(jr.ReportError):
                jr.validate_decision(**args)
            args["decision"]["decision_ref"] = "final:2"
            args["user_decision_sha256"] = h(args["decision"])
            if action == "request_changes":
                self.assertTrue(jr.validate_decision(**args)["can_apply"])
            else:
                with self.assertRaises(jr.ReportError):
                    jr.validate_decision(**args)

    def test_malformed_or_unexpected_fields_fail_closed(self):
        for row, key, value in (
            ("subject", "worker_run_id", "left"), ("subject", "task_sha256", "bad"),
            ("summary", "goal", "行一\n已通過"), ("summary", "total_tokens", True),
            ("summary", "duration_seconds", -1), ("summary", "cost_usd", float("nan")),
            ("summary", "cost_usd", float("inf")), ("summary", "raw_log", "text"),
            ("acceptance", "confirmed", 1), ("acceptance", "tests", None),
            ("check", "core_checks", {}), ("override", "decision_ref", "grant:1"),
            ("override", "actor", "worker"), ("test", "exit_code", False),
            ("test", "stdout_sha256", None), ("test", "stderr_sha256", "A" * 64),
            ("test", "argv", ["stand-in"]), ("test", "status", []),
        ):
            with self.subTest(row=row, key=key):
                data = overridden()
                rows = data | data["gate"] | {"test": data["acceptance"]["tests"][0]}
                rows[row][key] = value
                with self.assertRaises(jr.ReportError):
                    jr.build_report(**data)
