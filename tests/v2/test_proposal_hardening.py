"""Regression tests for proposal Workers with offline fixtures."""
from datetime import timedelta
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from mah.cleanup import cleanup
from mah.config import load_config
from mah.run_manager import RunManager
import test_proposal_flows as flows
from test_proposal_flows import ONE, edit
from mah import proposal


class ByteTests(unittest.TestCase):
    def test_delete_cannot_strip_outside_match(self):
        plan, bad = proposal.plan_edits([edit("a", ("b", ""))], {"a": b"a\r\n\r\n\r\nb"}, {"a"})
        self.assertEqual(plan, {})
        self.assertIn("檔尾", bad[0]["problem"])

    def test_context_and_bom(self):
        for raw, old, new, want in [
                (b"a\r\nb\nc\r\nd", "a\nb\nc", "A\nb\nC", b"A\r\nb\nC\r\nd"),
                (b"a\r\nb\nc\r\nd", "a\nb\nc\nd", "A\nb\nd", b"A\r\nb\nd"),
                ("\ufeff甲\r\n中\r\n乙".encode(), "中", "文", "\ufeff甲\r\n文\r\n乙".encode()),
                (b"a\r\nb\nc\r\nd", "a\nb\nc", "A\nextra\nb\nC", b"A\r\nextra\r\nb\nC\r\nd")]:
            with self.subTest(raw=raw):
                self.assertEqual(proposal.plan_edits([edit("a", (old, new))], {"a": raw}, {"a"}),
                                 ({"a": want}, []))


class TeamTests(flows.StandInCase):
    mixed = flows.TeamProposalTests.mixed
    send = flows.TeamProposalTests.send
    receive = flows.TeamProposalTests.receive

    def cleaned(self):
        with patch.object(self.ledger, "clock", return_value=self.ledger.clock() + timedelta(days=60)):
            entry, = cleanup(self.manager, load_config(self.config), apply=True)["tasks"]
        self.assertEqual(entry["action"], "deleted", entry)

    def deny(self, adapter):
        self.mixed(first=adapter)
        name = "oracle_final.py"
        source = self.repo / name
        source.write_bytes(b"print('CANARY_INITIAL')")
        plan = [dict(test_id="oracle", argv=[sys.executable, "-I", "-B", name])]
        self.prepare = lambda *_: self.call(
            "prepare", "--repo", self.repo, "--task-file", self.task, "--controller-file", "main.txt",
            "--workers-file", self.json_file(self.workers), "--plan-file", self.json_file(plan),
            "--acceptance-only-file", name)
        self.start()
        release = RunManager.mark_write_releasing
        runs = []

        def change(manager, rid, process):
            runs.append(rid)
            source.write_bytes(b"print('CANARY_CHANGED')")
            return release(manager, rid, process)

        with patch.object(RunManager, "mark_write_releasing", change):
            self.assertIn("來源已變動", self.send(ONE, code=10)["error"])
        self.assertEqual(self.launched(), [])
        run = self.ledger.get_run(runs[0])
        self.assertEqual((run["state"], run["state_reason"], run["dispatch_consumed"]),
                         ("CANCELLED", "write_release_denied", 0))
        self.assertEqual(self.ledger.get_grant(run["grant_id"])["used_dispatches"], 0)
        self.cleaned()

    def test_refusal_leaves_unrecognized_content_alone(self):
        self.mixed()
        self.start()
        extra = []

        def refuse(*args, snapshot, **kwargs):
            extra.append(snapshot.workspace / "foreign.txt")
            extra[0].write_bytes(b"CANARY")
            raise flows.LedgerError(16, "CANARY")

        with patch.object(flows.team_plan, "derive_round", refuse):
            self.send(ONE, code=16)
        self.assertEqual(extra[0].read_bytes(), b"CANARY")
        self.assertEqual((extra[0].parent / "one.txt").read_bytes(), b"base\n")

    def test_second_preflight_refunded(self):
        self.mixed()
        self.start()
        self.reply(ONE, edits=[edit("one.txt", ("base", "ok"))])
        self.cli_double.login.side_effect = [None, flows.LedgerError(17, "CANARY")]
        self.send(ONE, code=17)
        status = self.call("status")
        self.assertEqual((self.launched(), status["workers"][ONE]["used"]), ([], 0))
        run = self.ledger.get_run(status["runs"][0]["run_id"])
        self.assertEqual((run["state"], run["dispatch_consumed"]), ("CANCELLED", 0))
        self.assertEqual(self.ledger.get_grant(run["grant_id"])["used_dispatches"], 0)
        self.cli_double.login.side_effect = None
        rid = self.send(ONE)["run_id"]
        self.assertEqual(self.send(ONE)["run_id"], rid)
        self.assertEqual(self.launched(), [rid])
        self.assertEqual(self.call("status")["workers"][ONE]["used"], 1)

    def test_oversize_leaves_no_snapshot(self):
        self.mixed(rounds=2)
        self.start()
        self.reply(ONE, edits=[edit("one.txt", ("base", "x" * 3000))])
        rid = self.send(ONE)["run_id"]
        self.receive(rid)
        kept = self.manager.root / rid / flows.worker_result.OUTPUT_FILE
        self.assertTrue(kept.is_file())
        roots = [self.manager.root, self.controller.parent]
        before = [set(root.iterdir()) for root in roots]
        with patch.object(proposal, "MAX_PROMPT_BYTES", 3000), patch.object(
                proposal.dw, "_publish_snapshot", wraps=proposal.dw._publish_snapshot) as publish:
            for _ in range(2):
                self.send(ONE, 2, code=16)
            publish.assert_not_called()
        with patch.object(flows.team_plan, "derive_round", side_effect=flows.LedgerError(16, "CANARY")):
            self.send(ONE, 2, code=16)
        self.assertEqual([set(root.iterdir()) for root in roots], before)
        self.reply(ONE, edits=[edit("one.txt", ("absent", "x"))])
        self.send(ONE, 2, code=30)
        self.cleaned()
        self.assertFalse(kept.exists())

    def test_team_post_instructions(self):
        self.mixed()
        self.start()
        self.reply(ONE, edits=[edit("one.txt", ("base", "ok"))])
        prompt = self.prompt(self.send(ONE)["run_id"])
        self.assertIn("沒有留言時 posts 填空陣列", prompt)
        self.assertNotIn("省略 posts", prompt)

    def test_codex_release(self):
        self.deny("codex-exec")

    def test_claude_release(self):
        self.deny("claude-print")


class AnswerTests(flows.JointCase):
    def answers(self, conflict):
        self.approve()
        rid = self.worker_run()
        edits = [edit("one.txt", ("base", "Later"))]
        first = dict(schema_version="2.0", run_id=rid, template="delegate-implement", status="completed",
                     summary="Updated", blocked_reason=None, open_questions=[],
                     template_payload=dict(changed_files=[], commands_run=[], notes="沒有執行測試"),
                     edits=[edit("one.txt", ("base", "Earlier"))] if conflict else edits)
        messages = ["正在看檔案", '{"progress": 2}', json.dumps(first, sort_keys=True)]
        self.reply("worker", edits=edits, events=[
            dict(type="item.completed", item=dict(type="agent_message", text=text)) for text in messages])
        run = self.send()["worker_run"]
        if conflict:
            self.assertEqual((run["state"], run["state_reason"]), ("FAILED", "structured_output_conflict"))
            self.assertEqual(self.workspace()["one.txt"], b"base\n")
        else:
            self.assertEqual(run["state"], "DELIVERED")

    def test_duplicate_completion_never_counts_or_applies(self):
        capture, run = flows.JointProposalTests.assert_refused(
            self, "stream_invalid", events=[dict(type="turn.completed", usage=dict(input_tokens=12, output_tokens=2))],
            edits=[edit("one.txt", ("base", "ignored"))])
        self.assertNotIn("total_tokens", capture)
        self.assertEqual(capture["completion_events"], 2)
        self.assertIn("worker_output_sha256", capture)
        self.assertEqual(flows.worker_result.usage(self.manager.root / run["run_id"], run)["total_tokens"], "未知")

    def test_successful_proposal_is_only_a_masked_audit_copy(self):
        edits = [edit("one.txt", ("base", "password: CANARY_FOR_MASKING")),
                 edit("two.txt", ("base", "x" * 3000))]
        self.reply("worker", edits=edits)
        self.approve()
        self.assertEqual(self.send()["worker_run"]["state"], "DELIVERED")
        rid = self.worker_run()
        view = json.loads(self.cli("audit", rid, "--json"))["proposal"]
        self.assertEqual(view["edits"], 2)
        path = Path(view["path"])
        self.assertEqual(path, self.manager.root / rid / flows.worker_result.OUTPUT_FILE)
        self.assertIn("提案 2 筆", self.cli("audit", rid))
        self.assertIn(str(path), self.cli("audit", rid))
        kept = json.loads(path.read_bytes())
        self.assertTrue(kept["truncated"])
        self.assertNotIn("CANARY_FOR_MASKING", str(kept))
        self.assertEqual(kept["edits"][0]["replacements"][0]["old_text"], "base")
        self.assertNotIn("edits", self.evidence(rid, "result.json"))
        path.write_bytes(b"{}")
        self.assertNotIn("path", json.loads(self.cli("audit", rid, "--json"))["proposal"])

    def test_two_answers(self):
        self.answers(True)

    def test_progress_and_identical_answer(self):
        self.answers(False)


class CardTests(flows.JointCase):
    def test_invalid_card_rejected_before_insertion(self):
        create = flows.GrantLedger.create_card

        def malformed(ledger, card_id, **args):
            scope = args["delivery_scope"]
            joint = scope["joint_task"]
            for key, value in [("empty", {}), ("version", joint | dict(version=3)),
                               ("role", joint | dict(controller={})), ("task", joint | dict(task_id="")),
                               ("worker", joint | dict(worker=joint["worker"] | dict(write_scope=[]))),
                               ("snapshot", joint | dict(worker=joint["worker"] | dict(receipt_sha256="0" * 64)))]:
                with self.subTest(key=key):
                    args["delivery_scope"] = scope | dict(joint_task=value)
                    with self.assertRaises(flows.LedgerError):
                        create(ledger, key, **args)
                    self.assertIsNone(ledger.get_card(key))
            args["delivery_scope"] = scope
            return create(ledger, card_id, **args)

        with patch.object(flows.GrantLedger, "create_card", malformed):
            self.approve()

    def test_incomplete_legacy_grant_cannot_launch(self):
        self.approve()
        grant = dict(self.ledger.get_grant(self.grant))
        scope = json.loads(grant["dispatch_scope_json"])
        scope["delivery_scope"]["joint_task"] = {}
        grant["dispatch_scope_json"] = json.dumps(scope)
        adapter = flows.CodexExecAdapter(self.manager)
        with patch.object(self.ledger, "get_grant", return_value=grant), self.assertRaises(flows.LedgerError) as error:
            self.manager.dispatch(adapter, grant_id=self.grant, run_id=self.worker_run(), repo_root=self.repo,
                                  template="delegate-implement", model="gpt-5.6-luna", effort="low",
                                  task=self.task.read_bytes(), workspace=scope["workspace_path"],
                                  worktree_root=self.root / "worktrees")
        self.assertEqual(error.exception.code, 10)
        self.assert_unspent()

    def test_joint_size_below_cli(self):
        self.commit(two_txt=b"x" * proposal.MAX_PROMPT_BYTES)
        with patch("mah.joint_service.check_prompt_size"):
            self.propose(code=16)
        self.no_cards()

    def test_team_size_below_cli(self):
        flows.TeamProposalTests.mixed(self)
        self.commit(two_txt=b"x" * 230000)
        with patch("mah.team_service.check_prompt_size"):
            self.prepare(code=16)
        self.no_cards()

    def no_cards(self):
        with flows.transaction(load_config(self.config).database) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cards").fetchone()[0], 0)
