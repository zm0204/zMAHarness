"""Offline scenarios with synthetic participants, excerpts and a fixed clock."""
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, timezone
import json
import unittest
from unittest.mock import patch

from mah.shared_discussion import Discussion, DiscussionError


AT = datetime(2026, 1, 1, 9, tzinfo=UTC)
TASK = "example"
LEAD = "lead"
WORKERS = ("one", "two", "three")
ORIGINAL = "  逐行傳回結果。\r\n保留輸入順序。\n"
REQUIREMENT = dict(kind="requirement", summary="輸出順序", detail=ORIGINAL, approval_ref="approval-1")


class DiscussionTests(unittest.TestCase):
    def setUp(self):
        self.empty = Discussion(TASK, LEAD, WORKERS)
        self.thread = self.empty.post(TASK, LEAD, AT, REQUIREMENT)
        self.root = self.thread.records[-1].ref

    def post(self, actor, kind, parent, summary="摘要", **fields):
        body = dict(kind=kind, parent=parent, summary=summary, **fields)
        self.thread = self.thread.post(TASK, actor, AT, body)
        return self.thread.records[-1].ref

    def view(self, actor="one"):
        return self.thread.summaries(TASK, actor)

    def plan(self, **overrides):
        args = dict(accepted=True, finished_at=AT, now=AT + timedelta(days=31),
                    needs_handoff=False, recovery_pending=False)
        return self.thread.cleanup_plan(TASK, LEAD, **(args | overrides))

    def test_approved_excerpts_and_progress_are_summary_first(self):
        for kind in ("constraint", "contract"):
            body = dict(kind=kind, summary=kind, detail="line one\nline two", approval_ref="approval-2")
            self.thread = self.thread.post(TASK, LEAD, AT, body)
        progress = self.post("one", "progress", self.root, "測試完成", detail="共 12 項")
        for reader in (LEAD, *WORKERS):
            rows = self.view(reader)
            self.assertEqual([r["kind"] for r in rows], ["requirement", "constraint", "contract", "progress"])
            self.assertTrue(all(not {"detail", "reason", "approval_ref"} & r.keys() for r in rows))
            self.assertEqual(self.thread.detail(TASK, reader, self.root)["detail"], ORIGINAL)
            self.assertEqual(self.thread.detail(TASK, reader, progress)["detail"], "共 12 項")
        self.assertEqual(self.empty.records, ())
        rows[0]["summary"] = "changed"
        self.assertEqual(self.view()[0]["summary"], REQUIREMENT["summary"])
        with self.assertRaises(FrozenInstanceError):
            self.thread.records[0].actor = "two"

    def test_only_controller_can_publish_and_approval_is_required(self):
        for actor, body in (
            ("one", REQUIREMENT), ("user", REQUIREMENT),
            (LEAD, {k: v for k, v in REQUIREMENT.items() if k != "approval_ref"}),
            (LEAD, REQUIREMENT | dict(approval_ref="../outside")),
            (LEAD, REQUIREMENT | dict(detail=None)), (LEAD, REQUIREMENT | dict(readers=[])),
            (LEAD, REQUIREMENT | dict(readers=["two", "other"])),
        ):
            with self.subTest(actor=actor), self.assertRaises(DiscussionError):
                self.empty.post(TASK, actor, AT, body)

    def test_nonsecret_task_prefix_and_exact_long_unmasked_excerpt(self):
        task = "task-12345678"
        excerpt = "（Ａ）" + "z" * 32765
        empty = Discussion(task, LEAD, WORKERS)
        thread = empty.post(task, LEAD, AT, REQUIREMENT | dict(detail=excerpt))
        self.assertEqual(thread.detail(task, "one", thread.records[0].ref)["detail"], excerpt)
        with self.assertRaises(DiscussionError):
            empty.post(task, LEAD, AT, REQUIREMENT | dict(detail=excerpt + "z"))

    def test_roster_is_closed_and_unambiguous(self):
        for roster in ([], (), ["one"], ("one", "one"), (LEAD,), ("user",), ("../two",), (123,)):
            with self.subTest(roster=roster), self.assertRaises(DiscussionError):
                Discussion(TASK, LEAD, roster)
        with self.assertRaises(DiscussionError):
            Discussion(TASK, "user", WORKERS)

    def test_peer_reply_needs_no_controller_turn_and_cannot_be_forwarded(self):
        first = self.post("one", "message", self.root, "順序穩定嗎？", to="two", detail="第 3 列有重複值")
        second = self.post("two", "message", first, "用索引比對", to="one")
        third = self.post("one", "message", second, "確認相符")
        for actor in ("one", "two", LEAD):
            self.assertEqual([r["ref"] for r in self.view(actor)], [self.root, first, second, third])
            self.assertEqual(self.view(actor)[-2]["parent"], first)
            self.assertEqual(self.view(actor)[-2]["to"], "one")
        self.assertEqual([r["ref"] for r in self.view("three")], [self.root])
        with self.assertRaises(DiscussionError):
            self.thread.detail(TASK, "three", first)
        for actor, recipient in (("one", "three"), ("one", "external"), ("three", "one"), (LEAD, "three")):
            with self.subTest(actor=actor), self.assertRaises(DiscussionError):
                self.post(actor, "message", first, to=recipient)

    def test_restricted_context_and_disputes_inherit_the_same_boundary(self):
        readers = ["one", "two"]
        self.thread = self.empty.post(TASK, LEAD, AT, REQUIREMENT | dict(readers=readers))
        readers.append("three")
        question = self.post("two", "technical", self.root)
        self.post("one", "position", question)
        self.post(LEAD, "ruling", question, reason="測試通過")
        self.assertEqual(self.view("three"), [])
        for r in self.thread.records:
            with self.assertRaises(DiscussionError):
                self.thread.detail(TASK, "three", r.ref)
        with self.assertRaises(DiscussionError):
            self.post("three", "progress", self.root)
        with self.assertRaises(DiscussionError):
            self.post("one", "message", self.root, to="three")

    def test_foreign_task_outsider_and_arbitrary_references_fail_closed(self):
        for task_id, actor in (("other", "one"), (TASK, "unknown"), (TASK, "user")):
            with self.assertRaises(DiscussionError):
                self.thread.summaries(task_id, actor)
            with self.assertRaises(DiscussionError):
                self.thread.detail(task_id, actor, self.root)
            with self.assertRaises(DiscussionError):
                self.thread.post(task_id, actor, AT, REQUIREMENT)
        foreign = Discussion("other", LEAD, WORKERS).post("other", LEAD, AT, REQUIREMENT)
        for parent in (foreign.records[0].ref, "file:///source", "../other", TASK + ":99", None):
            with self.assertRaises(DiscussionError):
                self.post("one", "message", parent)
            with self.assertRaises(DiscussionError):
                self.thread.detail(TASK, "one", parent)

    def test_no_control_plane_or_identity_in_worker_data(self):
        for kind in ("approve", "authorize", "grant", "dispatch", "assign", "delegate", "command", "invite"):
            with self.subTest(kind=kind), self.assertRaises(DiscussionError):
                self.post("one", kind, self.root, to="two")
        for key in ("task_id", "actor", "controller", "workers", "approved", "readers", "grant_id",
                    "dispatch", "assign", "reason", "command", "approval_ref", "tool_call", "status"):
            with self.subTest(key=key), self.assertRaises(DiscussionError):
                self.thread.post(TASK, "one", AT, dict(kind="message", parent=self.root,
                                                      summary="test", **{key: LEAD}))
        self.assertEqual(len(self.thread.records), 1)

    def test_technical_dissent_is_append_only_and_controller_must_give_reason(self):
        proposal = self.post(LEAD, "message", self.root, "平行輸出")
        issue = self.post("one", "technical", proposal, "反對", detail="完成時間不一定同序")
        self.assertEqual(self.view()[-1]["status"], "pending_controller")
        self.post("two", "position", issue, "贊成", detail="可以先緩衝")
        self.post("three", "position", issue, "保留意見", detail="記憶體有限")
        for actor, fields in (("two", {"reason": "同意"}), (LEAD, {}), (LEAD, {"reason": " "})):
            with self.assertRaises(DiscussionError):
                self.post(actor, "ruling", issue, **fields)
        with self.assertRaises(DiscussionError):
            self.post("user", "user_decision", issue, approval_ref="answer-1")
        decision = self.post(LEAD, "ruling", issue, "分批處理", reason="限制緩衝區大小")
        rows = self.view("two")
        self.assertEqual(rows[2]["status"], "decided")
        self.assertEqual(rows[2]["outcome"], decision)
        self.assertEqual([r["actor"] for r in rows[2:]], ["one", "two", "three", LEAD])
        self.assertEqual(self.thread.detail(TASK, "one", decision)["reason"], "限制緩衝區大小")
        audit, temporary = self.thread.records[2].partition()
        self.assertEqual(audit["challenged"]["summary"], "平行輸出")
        self.assertEqual(temporary, {})
        self.assertEqual(audit["parent"], proposal)
        with self.assertRaises(DiscussionError):
            self.post(LEAD, "ruling", issue, reason="改判")
        with self.assertRaises(DiscussionError):
            self.post("one", "position", issue)
        self.post("one", "technical", decision, "仍有溢位風險")
        self.assertEqual(self.view()[-1]["status"], "pending_controller")
        self.assertEqual(self.view()[2], rows[2])

    def test_ambiguity_waits_for_separate_user_decision(self):
        issue = self.post("one", "ambiguity", self.root, "空行要保留嗎？")
        self.post("two", "position", issue, "建議保留")
        self.assertEqual(self.view(LEAD)[1]["status"], "pending_user")
        with self.assertRaises(DiscussionError):
            self.post(LEAD, "ruling", issue, reason="自行判斷")
        for actor in (LEAD, "one", "two"):
            with self.assertRaises(DiscussionError):
                self.post(actor, "user_decision", issue, approval_ref="answer-1")
        with self.assertRaises(DiscussionError):
            self.post("user", "user_decision", issue)
        self.assertEqual(self.plan().hold, "open_dispute")
        decision = self.post("user", "user_decision", issue, "保留空行", approval_ref="answer-1")
        self.assertEqual(self.view()[1]["outcome"], decision)
        self.assertEqual(self.thread.records[-1].partition()[0]["approval_ref"], "answer-1")
        with self.assertRaises(DiscussionError):
            self.post("user", "user_decision", issue, approval_ref="answer-2")
        self.assertEqual(self.plan().eligible, (self.root,))

    def test_private_material_is_rejected_including_nested_and_disguised_fields(self):
        for key in ("private_chat", "transcript", "messages", "thinking", "chain_of_thought", "reasoning"):
            with self.subTest(key=key), self.assertRaises(DiscussionError):
                self.post("one", "message", self.root, **{key: "synthetic"})
        for value in ("<think>synthetic</think>", "私人對話全文", "模型內部推理", "chain-of-thought",
                      "User: hello\nAssistant: sample", "使用者：範例\n助理：回答", '{"role":"assistant"}',
                      "<thi\u200bnk>sample", "reasoning: trace",
                      {"messages": []}, ["trace"], " ", "a\0b", "\ud800"):
            with self.subTest(value=value), self.assertRaises(DiscussionError):
                self.post("one", "message", self.root, detail=value)
        with self.assertRaises(DiscussionError):
            self.thread.post(TASK, LEAD, AT, REQUIREMENT | dict(detail="private chat"))
        with self.assertRaises(DiscussionError):
            self.post("one", "message", self.root, "x" * 513)

    def test_redact_before_projection_partition_or_diagnostics(self):
        marker = "SyntheticValue123456789"
        for sample in ("Authorization: Bearer " + marker, "api_key=" + marker,
                       '{"password": "' + marker + '"}', "token：" + marker, "api_\u200bkey=" + marker,
                       "sk-demo-" + marker, "Cookie: id=" + marker, "Bearer " + marker,
                       "https://demo:" + marker + "@example.invalid",
                       "-----BEGIN PRIVATE KEY-----\n" + marker + "\n-----END PRIVATE KEY-----",
                       marker + "@example.invalid", "C:\\Users\\" + marker + "\\demo"):
            with self.subTest(prefix=sample[:4]):
                self.thread = self.empty.post(TASK, LEAD, AT, REQUIREMENT | dict(detail=sample))
                issue = self.post("one", "technical", self.root, "請核對 " + sample, detail=sample)
                ruling = self.post(LEAD, "ruling", issue, "結論", reason="依據 " + sample)
                self.assertNotIn(marker, repr(self.thread.records))
                self.assertNotIn(marker, repr(self.view()))
                reason = self.thread.detail(TASK, "two", ruling)["reason"]
                self.assertIn("[REDACTED]", reason)
                self.assertTrue(reason.startswith("依據 "))
                self.assertNotIn(marker, json.dumps([r.partition() for r in self.thread.records]))
        with self.assertRaises(DiscussionError) as caught:
            self.thread.post(TASK, LEAD, AT, REQUIREMENT | dict(approval_ref="sk-demo-" + marker))
        self.assertNotIn(marker, str(caught.exception))

    def test_control_sequences_rejected_and_multiline_fields_masked(self):
        for control in ("\x1b[31m", "\x1b]title\a", "\x9b31m"):
            with self.subTest(control=control), self.assertRaises(DiscussionError):
                self.post("one", "message", self.root, detail="pass" + control + "word=hidden")
        for detail in ("token =\n\nhidden", "password=hidden", "--token\nhidden",
                       "pass\x85word=hidden", "Bearer\x85hidden"):
            ref = self.post("one", "message", self.root, detail=detail)
            self.assertEqual(self.thread.detail(TASK, "one", ref)["detail"], "[REDACTED]")
            self.assertNotIn("hidden", repr(self.thread.records))

    def test_a_completely_masked_reason_cannot_close_a_dispute(self):
        issue = self.post("one", "technical", self.root)
        with self.assertRaises(DiscussionError):
            self.post(LEAD, "ruling", issue, reason="password=synthetic")
        self.assertEqual(self.view()[-1]["status"], "pending_controller")

    def test_only_the_disputed_message_is_quoted_in_the_durable_record(self):
        first = self.post("one", "message", self.root, "一般討論", to="two")
        second = self.post("two", "message", first, "建議跳過", detail="依據 token=synthetic")
        issue = self.post("one", "technical", second, "反對", detail="會漏掉空行")
        self.post(LEAD, "ruling", issue, "保留", reason="符合合約")
        audit, _ = self.thread.records[3].partition()
        self.assertEqual(audit["challenged"], {"summary": "建議跳過", "detail": "依據 [REDACTED]"})
        self.assertNotIn("一般討論", repr(audit))
        self.assertEqual(self.plan().eligible, (self.root, first, second))
        self.assertEqual([r["ref"] for r in self.view("three")], [self.root])

    def test_only_temporary_payloads_expire_and_all_dissent_survives(self):
        chat = self.post("one", "message", self.root, "暫時訊息", detail="更多訊息")
        progress = self.post("two", "progress", chat, "進度回報")
        issue = self.post("two", "technical", self.root, "反對", detail="順序不穩")
        self.post("three", "position", issue, "同意", detail="可重現")
        self.assertEqual(self.plan().hold, "open_dispute")
        self.post(LEAD, "ruling", issue, "排序", reason="順序必須穩定")
        audit, temporary = zip(*(r.partition() for r in self.thread.records))
        self.assertEqual(audit[0]["approval_ref"], "approval-1")
        self.assertNotIn("detail", audit[0])
        self.assertNotIn("summary", audit[1])
        self.assertEqual(temporary[0]["detail"], ORIGINAL)
        self.assertEqual(temporary[1], {"ref": chat, "summary": "暫時訊息", "detail": "更多訊息"})
        self.assertEqual(temporary[3:], ({}, {}, {}))
        self.assertEqual([r["detail"] for r in audit[3:5]], ["順序不穩", "可重現"])
        self.assertEqual(audit[-1]["reason"], "順序必須穩定")
        self.assertEqual(self.plan().eligible, (self.root, chat, progress))
        self.assertEqual(self.thread.detail(TASK, "one", chat)["detail"], "更多訊息")

    def test_replay_json_pairs_resumes_without_relaying_or_reopening_disputes(self):
        chat = self.post("one", "message", self.root, "依序再輸出", to="two", detail="token=synthetic")
        issue = self.post("two", "technical", chat, "等待過久")
        self.post("one", "position", issue, "維持順序")
        self.post(LEAD, "ruling", issue, "先排序", reason="不會遺漏")
        question = self.post("three", "ambiguity", self.root, "是否保留空行")
        self.post("user", "user_decision", question, "保留", approval_ref="answer")
        pairs = json.loads(json.dumps([r.partition() for r in self.thread.records]))
        resumed = self.empty.replay(pairs[:2]).replay(pairs[2:])
        self.assertEqual(resumed, self.thread)
        self.assertEqual(resumed.summaries(TASK, "three"), self.view("three"))
        with self.assertRaises(DiscussionError):
            resumed.post(TASK, LEAD, AT, dict(kind="ruling", parent=issue, summary="改判", reason="無"))

    def test_replay_rejects_missing_mispaired_or_out_of_scope_data(self):
        self.post("one", "message", self.root, "例甲", to="two")
        self.post("two", "message", self.root, "例乙", to="one")
        first, (second, details), (third, other) = [r.partition() for r in self.thread.records]
        for pair in ((second, {}), (third, other), (second, other), (second | dict(at="bad"), details),
                     (second | dict(audience=[LEAD, *WORKERS]), details), (second | dict(actor="three"), details)):
            with self.subTest(pair=pair), self.assertRaises(DiscussionError):
                self.empty.replay([first, pair])
        with self.assertRaises(DiscussionError):
            Discussion("other", LEAD, WORKERS).replay([first])
        self.assertEqual(self.empty.records, ())

    def test_retention_holds_cannot_be_overridden_by_age_or_unknown_flags(self):
        for key, values in (("accepted", (None, False, 1, "true")),
                            ("needs_handoff", (True, None, 0)), ("recovery_pending", (True, None, 0)),
                            ("finished_at", (None, AT - timedelta(seconds=1)))):
            for value in values:
                with self.subTest(key=key, value=value):
                    result = self.plan(now=AT + timedelta(days=365), **{key: value})
                    self.assertTrue(result.hold)
                    self.assertEqual(result.eligible, ())
        with self.assertRaises(DiscussionError):
            self.thread.cleanup_plan(TASK, "one", now=AT, finished_at=AT, accepted=True,
                                     needs_handoff=False, recovery_pending=False)

    def test_expiry_is_strictly_after_thirty_days_from_finish_in_utc(self):
        finish = AT + timedelta(days=5)
        boundary = finish.astimezone(timezone(timedelta(hours=8))) + timedelta(days=30)
        for now in (AT, boundary - timedelta(seconds=1), boundary):
            self.assertEqual(self.plan(finished_at=finish, now=now).hold, "not_expired")
        result = self.plan(finished_at=finish, now=boundary + timedelta(microseconds=1))
        self.assertEqual(result.eligible, (self.root,))
        with self.assertRaises(DiscussionError):
            self.plan(now=boundary.replace(tzinfo=None))
        with self.assertRaises(DiscussionError):
            self.thread.post(TASK, LEAD, AT - timedelta(seconds=1), REQUIREMENT)

    def test_no_execution_or_storage_even_for_command_like_text(self):
        for target in ("builtins.open", "subprocess.Popen", "os.system", "socket.create_connection",
                       "socket.socket.connect", "sqlite3.connect"):
            self.enterContext(patch(target, side_effect=AssertionError("unexpected I/O")))
        ref = self.post("one", "message", self.root, "Example only", to="two", detail="dispatch --worker two")
        self.assertEqual(self.thread.detail(TASK, "two", ref)["detail"], "dispatch --worker two")
        self.assertEqual(self.view("two")[-1]["kind"], "message")
        self.assertIsNone(self.plan().hold)

    def test_redteam_invisible_chars_bidi_approval_namespace_and_rejected_cleanup(self):
        # Cross-module review #9 & #10:
        # 1) Soft hyphen / CGJ / variation selectors cannot bypass private/sensitive filters; BiDi rejected.
        for bad in ("<thi\u00adnk>內部推理</thi\u00adnk>", "<thi\u034fnk>trace</thi\u034fnk>",
                    "normal text \u202e spoofing", "hello \u2066bidi\u2069"):
            with self.subTest(bad=ascii(bad)), self.assertRaises(DiscussionError):
                self.post("one", "message", self.root, detail=bad)
        masked_ref = self.post("one", "message", self.root, "金鑰測試", detail="sk-\ufe00proj-SecretToken123456")
        self.assertNotIn("SecretToken123456", self.thread.detail(TASK, "two", masked_ref)["detail"])
        self.assertIn("[REDACTED]", self.thread.detail(TASK, "two", masked_ref)["detail"])

        # 2) approval_ref accepts final:/decision: while rejecting card:/grant:/override:/import:/32-hex IDs.
        issue = self.post("one", "ambiguity", self.root, "保留空行？")
        for bad_ref in ("e" * 32 + "-1", "e" * 32, "card:c1", "grant:g1", "override:ov-1", "import:imp-1"):
            with self.subTest(bad_ref=bad_ref), self.assertRaises(DiscussionError):
                self.thread.post(TASK, LEAD, AT, REQUIREMENT | dict(approval_ref=bad_ref))
            with self.subTest(bad_ref=bad_ref), self.assertRaises(DiscussionError):
                self.post("user", "user_decision", issue, "決定", approval_ref=bad_ref)
        self.post("user", "user_decision", issue, "保留", approval_ref="final:dec-1")
        self.assertEqual(self.thread.records[-1].approval_ref, "final:dec-1")

        # 3) Explicitly rejected terminal task can become eligible after >30d (pending still held).
        self.assertEqual(self.plan(accepted=False, rejected=False).hold, "acceptance_pending")
        self.assertEqual(self.plan(accepted=True, rejected=True).hold, "acceptance_conflict")
        self.assertIsNone(self.plan(accepted=False, rejected=True).hold)


if __name__ == "__main__":
    unittest.main()
