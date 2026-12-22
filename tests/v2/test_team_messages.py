"""Offline discussion, decision and retry paths through the team commands."""
from unittest.mock import patch

from mah import run_manager, team_discussion, team_plan, team_posts
from test_team_service import TeamCase


ONE, TWO = "worker-1", "worker-2"
REQUIREMENT = dict(kind="requirement", summary="順序", detail="保留資料原本的順序。", approval_ref="brief")
MESSAGE = dict(kind="message", parent="sample:2", summary="輸出沿用輸入順序")
TECHNICAL = dict(kind="technical", parent="sample:2", summary="相同鍵值怎麼排")
POSITION = dict(kind="position", parent="sample:3", summary="保留原順序")
RULING = dict(kind="ruling", parent="sample:3", summary="使用穩定排序", reason="維持相同鍵值的順序")


class TeamMessagesTests(TeamCase):
    def setUp(self):
        super().setUp()
        self.start()
        (self.controller / "main.txt").write_bytes(b"controller\n")
        self.publish(REQUIREMENT, "brief")

    def board(self):
        return self.call("status")["discussion"]

    def post_error(self, body, code=10, request_id="invalid"):
        return self.call("post", "--request-id", request_id, "--body-file", self.json_file(body), code=code)

    def round_task(self, run):
        return (self.manager.root / run / "task.md").read_text(encoding="utf-8")

    def test_targeted_message_and_technical_ruling_reach_next_round(self):
        private = MESSAGE | dict(to="controller", summary="請主控另行確認")
        self.round(1, ONE, {"one.txt": "first\n"}, posts=[MESSAGE | dict(to=TWO), private])
        run = self.dispatch(1, TWO, {"two.txt": "second\n"}, posts=[TECHNICAL])["run_id"]
        prompt = self.round_task(run)
        self.assertIn(MESSAGE["summary"], prompt)
        self.assertNotIn(private["summary"], prompt)
        self.assertIn("ambiguity", prompt)
        self.call("accept-worker", "--run-id", run)
        issue, = self.board()["open_disputes"]
        self.assertEqual(issue["status"], "pending_controller")
        self.call("integrate", code=10)
        self.publish(RULING | dict(parent=issue["ref"]), "sorting")
        self.assertEqual(self.board()["open_disputes"], [])
        run = self.dispatch(2, ONE, {"one.txt": "revised\n"})["run_id"]
        self.assertIn(RULING["summary"], self.round_task(run))
        self.assertIn(RULING["reason"], self.round_task(run))
        self.call("accept-worker", "--run-id", run)
        self.call("integrate")

    def test_only_author_can_resolve_ambiguity_and_replay_the_decision(self):
        self.round(1, ONE, {"one.txt": "first\n"}, posts=[TECHNICAL | dict(kind="ambiguity")])
        self.round(1, TWO, {"two.txt": "second\n"})
        before = self.board()
        self.assertEqual(before["open_disputes"][0]["status"], "pending_user")
        self.post_error(RULING)
        answer = dict(kind="user_decision", parent="sample:3", summary="依加入順序", approval_ref="answer")
        self.post_error(answer)
        self.assertEqual(self.board(), before)
        self.call("integrate", code=10)
        args = ("decide", "--decision-ref", "answer", "--body-file", self.json_file(answer))
        self.call(*args)
        self.call(*args)
        board = self.board()
        self.assertEqual(board["open_disputes"], [])
        self.assertEqual([r["actor"] for r in board["messages"]], ["controller", "controller", ONE, "user"])
        self.call("integrate")

    def test_invalid_second_post_withholds_batch_until_review_closed(self):
        posts = [MESSAGE, MESSAGE | dict(actor="user")]
        run = self.dispatch(1, ONE, {"one.txt": "first\n"}, posts=posts)["run_id"]
        other = self.dispatch(1, TWO, {"two.txt": "second\n"})["run_id"]
        self.assertEqual(self.board()["unprocessed"], [run, other])
        self.call("accept-worker", "--run-id", other)
        self.assertEqual(self.board()["unprocessed"], [run])
        args = ("accept-worker", "--run-id", run)
        result = self.call(*args)["posts"]
        self.assertEqual(result["issues"], [dict(index=2, code="invalid_fields")])
        self.assertEqual(result["refs"], [])
        self.assertEqual(self.board()["needs_review"], [run])
        self.assertEqual(self.board()["processed"][other]["status"], "ok")
        self.call("integrate", code=10)
        reason = "不代發缺少授權的發言"
        for _ in range(2):
            self.call(*args, "--close-reason", reason)
        self.call(*args, "--close-reason", "取代原理由", code=10)
        board = self.board()
        self.assertEqual(board["needs_review"], [])
        self.assertEqual(board["processed"][run], result | dict(status="closed", reason=reason))
        self.assertEqual(len(board["messages"]), 2)
        self.call("integrate")

    def test_late_position_preserves_ordinary_post_in_same_batch(self):
        self.round(1, ONE, {"one.txt": "first\n"}, posts=[TECHNICAL])
        mark_running = run_manager.RunManager.mark_running

        def decide_during_run(*args, **kwargs):
            owner = mark_running(*args, **kwargs)
            self.publish(RULING, "ruling")
            return owner

        with patch.object(run_manager.RunManager, "mark_running", decide_during_run):
            run = self.dispatch(1, TWO, {"two.txt": "second\n"}, posts=[POSITION, MESSAGE])["run_id"]
        result = self.call("accept-worker", "--run-id", run)["posts"]
        self.assertEqual(result["late"], [dict(index=1, code="late_position")])
        self.assertEqual(result["refs"], ["sample:5"])
        self.assertEqual(self.board()["messages"][-1]["summary"], MESSAGE["summary"])

    def test_all_late_no_change_batch_still_gets_one_receipt(self):
        self.round(1, ONE, {"one.txt": "first\n"}, posts=[TECHNICAL])
        self.round(1, TWO, {"two.txt": "second\n"})
        run = self.dispatch(2, TWO, {}, posts=[POSITION])["run_id"]
        self.publish(RULING, "ruling")
        result = self.call("accept-worker", "--run-id", run)["posts"]
        self.assertEqual(result, dict(status="ok", refs=[], issues=[], late=[dict(index=1, code="late_position")]))
        self.assertEqual(self.board()["processed"][run], result)
        self.assertEqual(self.board()["unprocessed"], [])
        self.call("integrate")

    def test_retry_reloads_after_stale_head_but_never_rechecks_a_committed_batch(self):
        self.round(1, ONE, {"one.txt": "first\n"}, posts=[TECHNICAL])
        run = self.dispatch(1, TWO, {"two.txt": "second\n"}, posts=[POSITION])["run_id"]
        self.assertEqual(self.board()["unprocessed"], [run])
        original = team_discussion.TeamDiscussion.post_worker
        attempts = []

        def interrupt_once(store, *args, **kwargs):
            receipt = original(store, *args, **kwargs)
            attempts.append(receipt.refs)
            if len(attempts) == 1:
                raise team_discussion.StaleHead("retry")
            return receipt

        args = ("accept-worker", "--run-id", run)
        with patch.object(team_discussion.TeamDiscussion, "post_worker", interrupt_once):
            result = self.call(*args)["posts"]
        self.assertEqual(attempts, [("sample:4",), ("sample:4",)])
        self.publish(RULING, "ruling")
        with (patch.object(run_manager, "read_round_output", side_effect=AssertionError("read twice")),
              patch.object(team_posts, "read_posts", side_effect=AssertionError("rechecked after ruling"))):
            self.assertEqual(self.call(*args)["posts"], result)
        self.assertEqual(result["late"], [])
        self.assertEqual(result["refs"], ["sample:4"])
        self.assertEqual(len(self.board()["messages"]), 5)

    def test_publication_retries_and_budget_check_even_for_second_reader_only(self):
        before = self.board()
        self.publish(REQUIREMENT, "brief")
        self.post_error(REQUIREMENT | dict(summary="另一種排序"), request_id="brief")
        # Wire rendering escapes each '<' to six bytes, exceeding either round's budget.
        self.post_error(REQUIREMENT | dict(readers=[TWO], detail="<" * 8192), code=16)
        self.assertEqual(self.board(), before)
        self.publish(MESSAGE, "reusable")
        self.publish(MESSAGE, "reusable")
        self.assertEqual(len(self.board()["messages"]), 3)

    def test_unused_round_card_recovers_its_original_discussion_prefix(self):
        derive = team_plan.derive_round

        def interrupt(*args, **kwargs):
            derive(*args, **kwargs)
            raise KeyboardInterrupt

        args = (1, ONE, {"one.txt": "first\n"})
        with patch.object(team_plan, "derive_round", interrupt), self.assertRaises(KeyboardInterrupt):
            self.dispatch(*args, posts=[MESSAGE])
        original, = self.call("status")["runs"]
        extra = MESSAGE | dict(summary="本輪卡片之後才發布")
        self.publish(extra, "later")
        run = self.dispatch(*args, posts=[MESSAGE])["run_id"]
        self.assertEqual(run, original["run_id"])
        self.assertNotIn(extra["summary"], self.round_task(run))
        result = self.call("accept-worker", "--run-id", run)["posts"]
        self.assertEqual(result["refs"], ["sample:4"])
        self.assertEqual(result["issues"], [])
