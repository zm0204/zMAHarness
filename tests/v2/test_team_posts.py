"""Synthetic offline round trips with no Worker invocation."""
from datetime import UTC, datetime, timedelta
import json
import unittest
from unittest.mock import patch

from mah.adapters.cli_common import STRICT_UNSUPPORTED, strict_output_schema
from mah.shared_discussion import Discussion
from mah.team_posts import MAX_POSTS, Batch, Notice, posts_schema, read_posts, render_discussion


TASK, LEAD, ONE, TWO = "example", "controller", "worker-1", "worker-2"
AT = datetime(2026, 1, 1, 9, tzinfo=UTC)
ROOT = dict(kind="requirement", summary="輸出順序", detail="保留原始順序。", approval_ref="demo")
MESSAGE = dict(kind="message", parent="example:1", summary="核對順序")


class WorkerPostsTests(unittest.TestCase):
    def setUp(self):
        self.board = Discussion(TASK, LEAD, (ONE, TWO)).post(TASK, LEAD, AT, ROOT)
        self.dispatch()

    def dispatch(self, budget=32768):
        count = len(self.board.records)
        section = render_discussion(self.board, ONE, record_count=count, max_bytes=budget)
        self.card = dict(record_count=count, max_bytes=budget, sha256=section.sha256)
        return section

    def receive(self, *posts):
        return read_posts(self.board, ONE, AT, {"posts": list(posts)}, **self.card)

    def publish(self, batch):
        self.assertEqual(batch.status, "ok")
        for body in batch.posts:
            self.board = self.board.post(TASK, ONE, AT, body)

    def test_addressed_message_reaches_next_round_only_for_readers(self):
        direct = MESSAGE | dict(to=TWO, detail="甲\n乙")
        private = MESSAGE | dict(to=LEAD, summary="僅交給主控")
        self.publish(self.receive(direct, private))
        section = render_discussion(self.board, TWO, record_count=3, max_bytes=32768)
        self.assertEqual(section.refs, ("example:1", "example:2"))
        self.assertNotIn(private["summary"], section.data.decode())
        received = json.loads(section.data.splitlines()[2])
        self.assertEqual(received["actor"], ONE)
        self.assertEqual({k: received[k] for k in direct}, direct)

    def test_absent_or_empty_posts_are_normal(self):
        for output in ({"summary": "合成"}, {"posts": []}):
            result = read_posts(self.board, ONE, AT, output, **self.card)
            self.assertEqual(result, Batch())
            self.assertEqual(result.status, "ok")

    def test_reserved_kinds_fields_and_wrong_recipients(self):
        for kind in ("ruling", "requirement", "user_decision", "constraint", "contract", "other"):
            with self.subTest(kind=kind):
                result = self.receive(MESSAGE, MESSAGE | dict(kind=kind))
                self.assertEqual(result, Batch(issues=(Notice(2, "invalid_kind"),)))
        for key in ("actor", "at", "audience", "readers", "approval_ref", "reason", "task_id", "ref"):
            with self.subTest(key=key):
                result = self.receive(MESSAGE | {key: "synthetic"})
                self.assertEqual(result, Batch(issues=(Notice(1, "invalid_fields"),)))
        for changes in (dict(to=ONE), dict(to="outsider"), dict(kind="progress", to=TWO)):
            self.assertEqual(self.receive(MESSAGE | changes).status, "needs_review")

    def test_bad_second_post_withholds_entire_batch_without_echo(self):
        original = self.board
        bad = MESSAGE | dict(detail="synthetic-only", actor="synthetic-actor")
        result = self.receive(MESSAGE, bad, MESSAGE)
        self.assertEqual(result.status, "needs_review")
        self.assertEqual(result, Batch(issues=(Notice(2, "invalid_fields"),)))
        self.assertNotIn("synthetic", repr(result))
        self.assertNotIn(MESSAGE["summary"], repr(result))
        self.assertIs(self.board, original)
        self.assertEqual(len(self.board.records), 1)

    def test_missing_hidden_new_omitted_and_same_batch_refs_are_indistinguishable(self):
        budget = len(self.dispatch().data)
        self.board = self.board.post(TASK, LEAD, AT, ROOT | dict(readers=[TWO]))
        self.board = self.board.post(TASK, TWO, AT, MESSAGE)
        section = self.dispatch(budget)
        self.assertEqual(section.refs, ("example:1",))
        self.assertEqual(section.omitted, 1)
        self.board = self.board.post(TASK, TWO, AT, MESSAGE)
        for number in (999, 2, 4, 3, 5):
            with self.subTest(number=number):
                result = self.receive(MESSAGE, MESSAGE | dict(parent=f"{TASK}:{number}"))
                self.assertEqual(result, Batch(issues=(Notice(2, "unavailable_reference"),)))

    def test_decided_issue_summary_does_not_allow_references(self):
        self.board = self.board.post(TASK, TWO, AT, MESSAGE | dict(kind="technical"))
        issue = self.board.records[-1].ref
        ruling_body = dict(kind="ruling", parent=issue, summary="保留", reason="相容")
        self.board = self.board.post(TASK, LEAD, AT, ruling_body)
        ruling = self.board.records[-1].ref
        section = self.dispatch()
        self.assertEqual(json.loads(section.data.splitlines()[-2])["issue_summary"], MESSAGE["summary"])
        self.assertNotIn(issue, section.refs)
        rejected = self.receive(MESSAGE | dict(kind="technical", parent=issue))
        self.assertEqual(rejected, Batch(issues=(Notice(1, "unavailable_reference"),)))
        reply = MESSAGE | dict(parent=ruling)
        self.assertEqual(self.receive(reply), Batch(posts=(reply,)))

    def test_only_valid_positions_overtaken_by_a_decision_are_late(self):
        for issue, actor, decision in (
            ("technical", LEAD, dict(kind="ruling", reason="依合成測試")),
            ("ambiguity", "user", dict(kind="user_decision", approval_ref="answer")),
        ):
            with self.subTest(issue=issue):
                self.board = self.board.post(TASK, TWO, AT, MESSAGE | dict(kind=issue))
                parent = self.board.records[-1].ref
                self.dispatch()
                position = dict(kind="position", parent=parent, summary="建議保留")
                self.assertEqual(self.receive(position).posts, (position,))
                self.board = self.board.post(TASK, actor, AT, decision | dict(parent=parent, summary="保留"))
                result = self.receive(position, MESSAGE)
                self.assertEqual(result, Batch(posts=(MESSAGE,), late=(Notice(1, "late_position"),)))
                self.publish(result)
                self.assertEqual(self.board.records[-1].kind, "message")
                for bad in (dict(to=TWO), dict(detail="<think>synthetic"), dict(summary="  ")):
                    rejected = self.receive(position | bad, MESSAGE)
                    self.assertEqual(rejected, Batch(issues=(Notice(1, "discussion_rejected"),)))
                mixed = self.receive(position, MESSAGE, MESSAGE | dict(to=ONE))
                self.assertEqual(mixed, Batch(issues=(Notice(3, "discussion_rejected"),),
                                              late=(Notice(1, "late_position"),)))
                self.dispatch()
                old = self.receive(position, MESSAGE)
                self.assertEqual(old.status, "needs_review")
                self.assertEqual((old.posts, old.late), ((), ()))

    def test_batch_bounds_and_non_recursive_type_checks(self):
        nested = "synthetic"
        for _ in range(2000):
            nested = [nested]
        for value in (None, True, 1, "[]", {}):
            result = read_posts(self.board, ONE, AT, dict(posts=value), **self.card)
            self.assertEqual(result, Batch(issues=(Notice(0, "invalid_posts"),)))
        for post in (True, None, [], {}, {1: "wrong key"}, MESSAGE | dict(detail=nested),
                     MESSAGE | dict(kind=[]), MESSAGE | dict(parent=True), MESSAGE | dict(detail=None),
                     MESSAGE | dict(summary=False), MESSAGE | dict(to={}), MESSAGE | dict(summary="\ud800")):
            result = self.receive(MESSAGE, post)
            self.assertEqual(result.status, "needs_review")
            self.assertEqual(result.posts, ())
            self.assertEqual(result.issues[0].index, 2)
        longest = MESSAGE | dict(summary="文" * 512, detail="文" * 2048)
        self.assertEqual(self.receive(*[longest] * MAX_POSTS).posts, (longest,) * MAX_POSTS)
        self.assertEqual(self.receive(*[MESSAGE] * (MAX_POSTS + 1)),
                         Batch(issues=(Notice(MAX_POSTS + 1, "too_many_posts"),)))
        for key, length in (("summary", 513), ("detail", 2049), ("parent", 149), ("to", 11)):
            self.assertEqual(self.receive(MESSAGE | {key: "文" * length}),
                             Batch(issues=(Notice(1, "invalid_length"),)))

    def test_tokens_masked_and_private_material_rejected_without_echo(self):
        marker = "SyntheticOnly123456"
        result = self.receive(MESSAGE | dict(summary="token=" + marker, detail="Bearer " + marker))
        self.assertEqual(result.posts, (MESSAGE | dict(summary="[REDACTED]", detail="[REDACTED]"),))
        self.publish(result)
        private = self.receive(MESSAGE | dict(detail="<thi\u200bnk>" + marker))
        self.assertEqual(private, Batch(issues=(Notice(1, "discussion_rejected"),)))
        self.assertNotIn(marker, repr((result, private)))
        section = self.dispatch()
        self.assertNotIn(marker.encode(), section.data)
        self.assertIn(b"[REDACTED]", section.data)

    def test_masked_detail_must_still_fit(self):
        boundary = "文" * 2040 + " token=x"
        self.assertEqual(len(boundary), 2048)
        self.assertEqual(self.receive(MESSAGE | dict(detail=boundary)),
                         Batch(issues=(Notice(1, "invalid_length"),)))

    def test_round_binding_rejects_inconsistent_metadata(self):
        for changes in (dict(sha256="0" * 64), dict(record_count=0), dict(record_count=2),
                        dict(record_count=True), dict(max_bytes=True), dict(max_bytes=1)):
            result = read_posts(self.board, ONE, AT, dict(posts=[MESSAGE]), **(self.card | changes))
            self.assertEqual(result, Batch(issues=(Notice(0, "invalid_round"),)))
        for worker in (TWO, LEAD, "other"):
            result = read_posts(self.board, worker, AT, dict(posts=[MESSAGE]), **self.card)
            self.assertEqual(result, Batch(issues=(Notice(0, "invalid_round"),)))

    def test_sequence_and_clock_checked_by_discussion(self):
        applied = []
        original = Discussion.post

        def observe(board, task, actor, at, post):
            applied.append((len(board.records), actor, post["kind"]))
            return original(board, task, actor, at, post)

        kinds = ("progress", "technical", "ambiguity", "message")
        with patch.object(Discussion, "post", observe):
            result = self.receive(*(MESSAGE | dict(kind=k) for k in kinds))
        self.assertEqual(result.status, "ok")
        self.assertEqual(applied, [(i, ONE, k) for i, k in enumerate(kinds, 1)])
        for at in (AT - timedelta(seconds=1), AT.replace(tzinfo=None), True):
            result = read_posts(self.board, ONE, at, dict(posts=[MESSAGE]), **self.card)
            self.assertEqual(result, Batch(issues=(Notice(1, "discussion_rejected"),)))

    def test_strict_schema_has_closed_bounded_alternatives(self):
        fragment = posts_schema()
        self.assertEqual(fragment["maxItems"], MAX_POSTS)
        strict = strict_output_schema(fragment)
        self.assertEqual(fragment, posts_schema())
        for key in STRICT_UNSUPPORTED:
            self.assertNotIn(f'"{key}":', json.dumps(strict))
        alternatives = fragment["items"]["anyOf"]
        self.assertEqual(len(alternatives), 4)
        for shape in alternatives:
            fields = shape["properties"]
            self.assertFalse(shape["additionalProperties"])
            self.assertEqual(set(shape["required"]), set(fields))
            self.assertTrue(all(f["type"] == "string" and f["maxLength"] > 0 for f in fields.values()))
            if "to" in fields:
                self.assertEqual(fields["kind"]["enum"], ["message"])
            else:
                self.assertCountEqual(fields["kind"]["enum"],
                                      ("message", "technical", "ambiguity", "position", "progress"))
