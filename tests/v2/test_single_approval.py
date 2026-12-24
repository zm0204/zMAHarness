"""單一 Worker 的核准與採納依據：作者在卡片和報告上看到的，就是實際送出和實際檢查的。"""
from datetime import timedelta
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_joint_claude
import test_joint_report
import test_joint_review
from test_proposal_flows import JointCase, StandInCase
from mah import joint_report, joint_service
from mah.db import transaction
from mah.delegate_card import delegate_card_view
from mah.ledger import LedgerError, digest, dump

BASE = json.loads((Path(__file__).parent / "fixtures/approval-f583110.json").read_text(encoding="utf-8"))
TASK = "更新 answer.txt。\r\n\r\n【授權限制】這一行也是任務原文\n　最後一行沒有換行"

QUOTA = "主控如果用同一家服務，額度也會共用"


def reviewed(case):
    fixture = test_joint_review.JointReviewTests()
    case.addCleanup(fixture.doCleanups)
    fixture.setUp()
    return fixture


def shown_task(text, task_id):
    return text.split(f"【任務】{task_id} · ", 1)[1].split("\n【有效期限】", 1)[0]


class BaseVersionTests(unittest.TestCase):
    def test_cards_keep_hash_and_text(self):
        for name, card in BASE["cards"].items():
            with self.subTest(name=name):
                content = json.loads(card["content_json"])
                self.assertEqual(digest(dump(content)), card["content_sha256"])
                view = delegate_card_view(content, None)
                self.assertEqual(view["card_text"], card["card_text"])
                self.assertEqual("task_notice" in view, name in ("joint-fake", "joint-claude", "joint-codex"))
                if "task_notice" in view:
                    self.assertIn("任務檔", view["task_notice"])
                    self.assertIn(content["task_sha256"], view["task_notice"])

    def test_reports_keep_hash_text_and_blockers(self):
        for name, report in BASE["reports"].items():
            with self.subTest(name=name):
                receipt = joint_report.verify_report(report)
                self.assertEqual(joint_report.digest(receipt), report["report_sha256"])
                self.assertEqual(receipt["blockers"], [])


class TaskOnCardTests(unittest.TestCase):
    def test_prepare_show_and_terminal_share_the_whole_task(self):
        c = reviewed(self)
        c.f.task = TASK.encode()
        card = c.prepare()
        self.assertEqual(shown_task(card["card_text"], "review"), TASK)
        self.assertNotIn("task_notice", card)
        plain = card["card_text"].replace("\r\n", "\n")
        shown = c.command("card", "show", card["card_id"]).replace("\r\n", "\n")
        manual = c.command("grant", "approve", card["card_id"], "--sha", card["card_sha256"], "--via", "manual_cli",
                           mode="manual_cli", terminal="deny", expect=10).replace("\r\n", "\n")
        self.assertEqual((shown, manual), (plain, plain))

    def test_text_that_differs_from_the_hash_is_never_shown_or_approved(self):
        c = reviewed(self)
        card = c.prepare()
        content = json.loads(c.f.ledger.get_card(card["card_id"])["content_json"])
        content["delivery_scope"]["joint_task"]["task"] += "多一句"
        with self.assertRaisesRegex(LedgerError, "任務原文.*雜湊"):
            delegate_card_view(content, None)
        raw = dump(content)
        with transaction(c.f.ledger.database) as db:
            db.execute("UPDATE cards SET content_json=?, content_sha256=?", (raw, digest(raw)))
        with self.assertRaisesRegex(LedgerError, "任務原文.*雜湊"):
            c.f.ledger.approve(card["card_id"], digest(raw), via="codex_prompt")
        self.assertEqual(c.f.ledger.list_grants(), [])

    def test_claude_receives_the_task_shown_on_the_card(self):
        c = test_joint_claude.JointClaudeTests()
        self.addCleanup(c.doCleanups)
        c.setUp()
        c.task = TASK.encode()
        card = c.prepare()
        c.configure_worker(card)
        c.approve(card)
        sent = []

        def spawn(argv, **options):
            if "--prompt-file" in argv:
                sent.append(Path(argv[argv.index("--prompt-file") + 1]).read_bytes())
            return c.fixture.spawn(argv, **options)

        c.spawn.side_effect = spawn
        c.dispatch()
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].startswith(shown_task(card["card_text"], c.tid).encode()), sent[0][:200])


class CodexTaskOnCardTests(JointCase):
    def test_codex_receives_the_task_shown_on_the_card(self):
        self.task.write_bytes(TASK.encode())
        self.reply("worker", edits=[dict(path="one.txt", replacements=[dict(old_text="base", new_text="new")])])
        self.approve()
        self.send()
        raw = (self.root / "launched" / self.worker_run() / "prompt").read_bytes()
        self.assertTrue(raw.startswith(shown_task(self.card["card_text"], "sample").encode()), raw[:200])

    def test_real_worker_card_says_the_controller_may_share_quota(self):
        self.assertIn(QUOTA, self.propose()["card_text"])


class QuotaNoticeTests(StandInCase):
    def test_team_card_with_any_real_worker_says_the_controller_may_share_quota(self):
        self.assertNotIn(QUOTA, self.prepare()["card_text"])
        for adapters in (("claude-print", "fake"), ("codex-exec", "claude-print"), ("claude-print", "claude-print")):
            with self.subTest(adapters=adapters):
                self.common[1] = "real-" + str(len(adapters[0] + adapters[1]))
                for worker, adapter in zip(self.workers, adapters):
                    worker.pop("model", None), worker.pop("effort", None), worker.pop("adapter", None)
                    if adapter != "fake":
                        worker.update(adapter=adapter, effort="low",
                                      model="gpt-5.6-luna" if adapter == "codex-exec" else "sonnet")
                card = self.prepare()
                self.assertEqual(card["card_text"].count(QUOTA), 1)
                self.assertEqual(self.cli("card", "show", card["card_id"]).strip(), card["card_text"])

    def test_claude_card_and_offline_card(self):
        c = test_joint_claude.JointClaudeTests()
        self.addCleanup(c.doCleanups)
        c.setUp()
        self.assertIn(QUOTA, c.prepare()["card_text"])
        self.assertNotIn(QUOTA, reviewed(self).prepare()["card_text"])


class ObjectionTests(unittest.TestCase):
    OPEN = dict(summary="欄位順序待確認", status="unresolved")
    DONE = dict(summary="欄位順序待確認", status="resolved", resolution="作者選擇依檔案順序")

    def request(self, *objections):
        data = test_joint_report.example()
        data["summary"]["objections"] = list(objections)
        return test_joint_report.request(data)

    def test_open_or_unmarked_objections_block_adoption_until_resolved(self):
        unmarked = {k: v for k, v in self.OPEN.items() if k != "status"}
        for objection in (self.OPEN, unmarked, self.OPEN["summary"]):
            with self.subTest(objection=objection):
                args = self.request(self.DONE, objection)
                blocker, = args["report"]["receipt"]["blockers"]
                self.assertIn("欄位順序待確認", blocker)
                self.assertIn("目前不得採納並套用", args["report"]["text"])
                self.assertIn("未解決", args["report"]["text"])
                with self.assertRaisesRegex(joint_report.ReportError, "不能採納"):
                    joint_report.validate_decision(**args)
        args = self.request(self.DONE)
        self.assertEqual(args["report"]["receipt"]["blockers"], [])
        self.assertIn("作者選擇依檔案順序", args["report"]["text"])
        self.assertTrue(joint_report.validate_decision(**args)["can_apply"])

    def test_risks_and_unknowns_never_block(self):
        data = test_joint_report.example()
        data["summary"].update(objections=[], risks=["大量資料尚未量測"], unknowns=["舊版相容性"])
        self.assertEqual(joint_report.build_report(**data)["receipt"]["blockers"], [])

    def test_a_resolved_objection_must_say_how(self):
        for bad, field in ((dict(self.DONE, resolution=" "), "resolution"),
                           ({k: v for k, v in self.DONE.items() if k != "resolution"}, "resolution"),
                           (dict(self.OPEN, resolution="已處理"), "resolution"), (dict(self.OPEN, status="done"), "status"),
                           (dict(status="resolved"), "summary"), (dict(self.OPEN, note="x"), "note"), (1, "objections[0]")):
            with self.subTest(bad=bad), self.assertRaises(joint_report.ReportError) as caught:
                self.request(bad)
            self.assertIn("summary.objections[0]", str(caught.exception))
            self.assertIn(field, str(caught.exception))

    def reported(self, c, *objections, extra=()):
        summary = {k: v for k, v in test_joint_report.example()["summary"].items()} | dict(objections=list(objections))
        path = c.f.root / "summary.json"
        path.write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
        return json.loads(c.command("joint", "report", "--task-id", "review", "--summary-file", path, *extra))

    def test_blocked_report_can_be_corrected_then_adopted(self):
        c = reviewed(self)
        c.integrate()
        joint_service.accept(*c.args)
        blocked = self.reported(c, "欄位順序待確認")
        self.assertEqual(len(blocked["blockers"]), 1)
        self.assertIn("resolution", blocked["next_instruction"])
        self.assertIn("resolution", json.loads(c.command("joint", "status", "--task-id", "review"))["next_instruction"])
        c.decide("apply", blocked, expect=10)
        # The author is never asked to type a confirmation for a report that cannot be adopted.
        c.decide("apply", blocked, mode="manual_cli", terminal="confirm", expect=10)
        c.f.assert_source_untouched()
        self.assertEqual(c.history()[-1]["kind"], "verified")
        fixed = self.reported(c, self.DONE)
        self.assertEqual(fixed["blockers"], [])
        self.assertNotIn("next_instruction", fixed)
        c.decide("apply", blocked, expect=10)
        c.decide("apply", fixed)
        self.assertEqual((c.f.repo / "ui.py").read_bytes(), b"ui = 2\n")

    def test_blocked_report_can_still_be_rejected(self):
        c = reviewed(self)
        c.integrate()
        joint_service.accept(*c.args)
        c.decide("reject", self.reported(c, "欄位順序待確認"))
        c.f.assert_source_untouched()

    def test_next_controller_can_correct_a_blocked_report(self):
        c = reviewed(self)
        c.integrate()
        joint_service.accept(*c.args)
        self.reported(c, "欄位順序待確認")
        c.command("joint", "handoff", "--task-id", "review", "--controller", "alpha", "--to", "bravo", "--operation-id", "one")
        lease = json.loads(c.command("joint", "takeover", "--task-id", "review", "--controller", "bravo"))["lease"]
        owner = ("--controller", "bravo", "--lease", lease)
        self.assertEqual(self.reported(c, self.DONE, extra=owner)["blockers"], [])
        # A report without open objections still cannot be replaced after a handoff.
        path = c.f.root / "summary.json"
        c.command("joint", "report", "--task-id", "review", "--summary-file", path, *owner, expect=10)


class OneApprovalTests(unittest.TestCase):
    MANUAL = dict(mode="manual_cli", terminal="confirm")

    def state(self, c):
        return joint_service._load(c.f.storage, "review")

    def test_terminal_approval_covers_the_listed_integration_and_not_the_adoption(self):
        c = reviewed(self)
        card = c.prepare()
        self.assertIn("整合由 mah 在本機執行一次", card["card_text"])
        self.assertIn("不會再問一次", card["card_text"])
        c.command("grant", "approve", card["card_id"], "--sha", card["card_sha256"], "--via", "manual_cli", **self.MANUAL)
        joint_service.dispatch_worker(*c.args, task=c.f.task, edits={"ui.py": "ui = 2\n"})
        (Path(card["controller_workspace"]) / "src/api.py").write_bytes(b"api = 2\n")
        joint_service.accept_worker(*c.args)
        original, = c.f.ledger.list_grants()
        # No terminal is available here, so any further question would fail.
        c.command("joint", "integrate", "--task-id", "review", mode="manual_cli")
        state = self.state(c)
        c.run_id = state["integration_run_id"]
        grant = next(g for g in c.f.ledger.list_grants() if g["card_id"] == state["integration_card_id"])
        self.assertEqual((grant["approved_via"], grant["approval_evidence"], grant["max_dispatches"]),
                         ("manual_cli", "inherited:" + original["grant_id"], 1))
        self.assertLessEqual(grant["expires_at"], original["expires_at"])
        shown = c.command("card", "show", state["integration_card_id"])
        self.assertIn("沿用原卡 " + card["card_id"], shown)
        c.command("joint", "accept", "--task-id", "review", mode="manual_cli")
        report = json.loads(c.command("joint", "report", "--task-id", "review", mode="manual_cli"))
        for terminal in (None, "deny"):
            c.decide("apply", report, terminal=terminal, expect=10)
        c.f.assert_source_untouched()
        c.decide("apply", report, terminal="confirm")
        self.assertEqual((c.f.repo / "ui.py").read_bytes(), b"ui = 2\n")

    def test_mode_tightened_after_approval_needs_no_second_card_but_a_terminal_decision(self):
        c = reviewed(self)
        c.worker(c.prepare())
        c.command("joint", "integrate", "--task-id", "review", mode="manual_cli")
        c.run_id = self.state(c)["integration_run_id"]
        joint_service.accept(*c.args)
        report = joint_service.report(*c.args)
        c.decide("apply", report, mode="manual_cli", expect=10)
        c.f.assert_source_untouched()

    def test_inherited_grant_is_bound_to_the_original_approval(self):
        c = reviewed(self)
        c.worker(c.prepare(), via="manual_cli")
        with patch.object(c.f.ledger, "check_and_reserve", side_effect=OSError("stopped")), self.assertRaises(OSError):
            joint_service.integrate(*c.args)
        state = self.state(c)
        original = joint_service._record(c.f.manager, state).grant_id
        inherited = joint_service._grant_for(c.f.manager, state["integration_card_id"])["grant_id"]
        for sql, args in (("UPDATE grants SET approval_evidence='inherited:other' WHERE grant_id=?", inherited),
                          ("UPDATE grants SET approval_evidence=NULL WHERE grant_id=?", original),
                          ("UPDATE grants SET approved_via='codex_prompt' WHERE grant_id=?", original)):
            with self.subTest(sql=sql):
                rows = [tuple(g) for g in c.f.ledger.list_grants()]
                with transaction(c.f.ledger.database) as db:
                    saved = db.execute("SELECT approved_via, approval_evidence FROM grants WHERE grant_id=?", (args,)).fetchone()
                    db.execute(sql, (args,))
                with self.assertRaises(LedgerError) as caught:
                    joint_service.integrate(*c.args)
                self.assertEqual(caught.exception.code, 10)
                self.assertIsNone(c.f.ledger.get_run(state["integration_run_id"]))
                with transaction(c.f.ledger.database) as db:
                    db.execute("UPDATE grants SET approved_via=?, approval_evidence=? WHERE grant_id=?", (*saved, args))
                self.assertEqual([tuple(g) for g in c.f.ledger.list_grants()], rows)
        # The saved card and grant are reused once the records agree again.
        self.assertEqual(joint_service.integrate(*c.args)["gate"], "ready")
        self.assertEqual(len(c.f.ledger.list_grants()), 2)

    def test_expired_original_approval_cannot_be_inherited(self):
        c = reviewed(self)
        c.worker(c.prepare(), via="manual_cli")
        c.f.now += timedelta(hours=3)
        with self.assertRaises(LedgerError) as caught:
            joint_service.integrate(*c.args)
        self.assertEqual(caught.exception.code, 12)
        self.assertEqual(len(c.f.ledger.list_grants()), 1)


if __name__ == "__main__":
    unittest.main()
