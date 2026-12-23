"""Team-only Worker results and independent delivery/post evidence."""
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_claude_write
import test_team_plan_flow
from mah import collaboration, run_manager, team_posts
from mah.adapters.claude_print import ClaudeWriteAudit
from mah.adapters.cli_common import InvocationPlan, _response_schema
from mah.db import transaction
from mah.ledger import LedgerError


RESULT = dict(schema_version="2.0", run_id="round-1", template="delegate-implement",
              status="completed", summary="Done", blocked_reason=None, open_questions=[],
              template_payload=dict(changed_files=["answer.txt"], commands_run=[]))


class RoundCaptureTests(unittest.TestCase):
    def test_only_round_writes_allow_optional_posts(self):
        fixture = test_claude_write.ClaudeWriteTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        adapter = fixture.adapter
        options = dict(run_id="round-1", model="sonnet", effort="low")
        single = adapter.build_write_argv(fixture.exe, **options)
        team = adapter.build_write_argv(fixture.exe, team_round=True, **options)
        self.assertEqual(single[:-1], team[:-1])
        schema = json.loads(team[-1])
        self.assertNotIn("posts", schema["required"])
        self.assertEqual(schema["properties"].pop("posts"), team_posts.posts_schema())
        self.assertEqual(schema, json.loads(single[-1]))
        self.assertNotIn("posts", _response_schema("round-1", "review", 2000)["properties"])
        plan = InvocationPlan("round-1", team, fixture.root, "disposable_worktree", 15,
                              b'{"workspace_format":"directory-v1"}', "", "", "sonnet", "low", "delegate-implement")
        adapter.check_write(plan, team_round=True)
        with self.assertRaises(LedgerError):
            adapter.check_write(plan)
        with self.assertRaises(LedgerError):
            adapter.check_write(replace(plan, argv=single), team_round=True)

    def audit(self, fields, *, team=True):
        audit = ClaudeWriteAudit(Path.cwd(), "synthetic", team_round=team)
        audit.initialized = True
        result = json.dumps(RESULT).encode()[:-1] + fields + b"}"
        event = b'{"type":"result","subtype":"success","is_error":false,"structured_output":' + result + b"}"
        audit.feed(event[:21])
        audit.feed(event[21:], eof=True)
        return audit

    def document(self, audit):
        data, error = audit.structured_result()
        self.assertIsNone(error)
        return run_manager._result_document(json.dumps(data).encode(), RESULT, 2000)

    def test_invalid_or_duplicate_posts_preserve_delivery_and_original_bytes(self):
        for fields, expected in [
                (b',"posts":[{"kind":"technical","kind":"message"}]', (1, "duplicate_key")),
                (b',"posts":[],"posts":[]', (0, "duplicate_key")),
                (b',"posts":[{},{"detail":{"text":1,"text":2}}]', (2, "duplicate_key")),
                (b',"posts":NaN', (0, "invalid_posts"))]:
            with self.subTest(expected=expected):
                audit = self.audit(fields)
                self.assertIsNone(audit.failure)
                self.assertEqual(self.document(audit), RESULT)
                self.assertEqual(audit.posts_raw, b"{" + fields[1:] + b"}")
                output, issues = run_manager._decode_round_posts(audit.posts_raw)
                self.assertEqual((output, issues), ({}, (team_posts.Notice(*expected),)))
        # The interpreter's JSON nesting limit varies. Splitting the result must be independent of it.
        deep = self.audit(b',"posts":' + b"[" * 5000 + b"]" * 5000)
        self.assertEqual(self.document(deep), RESULT)

    def test_envelope_stays_strict_and_single_writer_does_not_accept_posts(self):
        self.assertEqual(self.audit(b',"summary":"other","posts":[]').failure, "stream_invalid")
        self.assertEqual(self.audit(b',"posts":[],"posts":[]', team=False).failure, "stream_invalid")
        ordinary = self.audit(b',"posts":[]', team=False)
        self.assertIsNone(self.document(ordinary))
        self.assertIsNone(ordinary.posts_raw)
        self.assertEqual(self.audit(b"").posts_raw, b"{}")
        value = br'[{"summary": "escaped \" } , []", "kind":"message","parent":"ref:1"}]'
        team = self.audit(br',"po\u0073ts":' + value)
        self.assertEqual(team.posts_raw, b'{"posts":' + value + b"}")
        self.assertEqual(run_manager._decode_round_posts(team.posts_raw), ({"posts": json.loads(value)}, ()))

    def test_posts_match_delivery_seal_and_no_change_execution_event(self):
        f = test_team_plan_flow.TeamDeliveryTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        manager = f.f.manager
        writer = collaboration._run_offline_writer

        def read(run_id):
            with transaction(manager.database) as db:
                return run_manager.read_round_output(manager, run_id, db=db)

        for edits, posts in [({"ui.py": "ui = 2\n"}, b'[{"kind":"message","kind":"progress"}]'),
                             ({}, b"not-json")]:
            with self.subTest(edits=bool(edits)), patch.object(
                    collaboration, "_run_offline_writer", lambda *a, **kw: writer(*a, **kw, posts_raw=posts)):
                run_id = f.launch("worker-1", edits)
                result = f.service.collect(run_id)
                if edits:
                    self.assertEqual(result["gate"], "ready")
                    f.verify(run_id)
                else:
                    self.assertEqual(result["state_reason"], "no_change")
                directory = manager._directory(run_id)
                raw = (directory / "posts.json").read_bytes()
                self.assertEqual(raw, b'{"posts":' + posts + b'}')
                capture = json.loads((directory / "capture.json").read_bytes())
                self.assertEqual(capture["posts_sha256"], sha256(raw).hexdigest())
                self.assertNotIn("posts", json.loads((directory / "result.json").read_bytes()))
                issue = team_posts.Notice(1, "duplicate_key") if edits else team_posts.Notice(0, "invalid_posts")
                self.assertEqual(read(run_id), ({}, (issue,)))
                (directory / "posts.json").write_bytes(b"{}")
                capture["posts_sha256"] = sha256(b"{}").hexdigest()
                (directory / "capture.json").write_text(json.dumps(capture), encoding="utf-8")
                with self.assertRaises(LedgerError):
                    read(run_id)
