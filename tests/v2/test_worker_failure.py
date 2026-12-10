"""Offline classification using two existing native fixtures and synthetic variants."""
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mah.catalog import load_repo_catalog
from mah.db import connect_read_only, transaction
from mah.ledger import GrantLedger
from mah.worker_failure import (
    AGY_MAX_COOLDOWN, AGY_STDERR_MAX_BYTES, API_MAX_RETRY_AFTER, CODEX_STDOUT_MAX_BYTES,
    WorkerFailure, classify_worker_failure,
)


FIXTURES = Path(__file__).resolve().parent / "fixtures"
AGY_NATIVE = FIXTURES / "model_catalog/agy-1.5.12-429-stderr-redacted.txt"
CODEX_NATIVE = FIXTURES / "codex-0.169.0-usage-limit-redacted.jsonl"
FINISHED = datetime(2026, 12, 9, 6, 30, tzinfo=UTC)
SYNTHETIC_AGY_429 = b'AGY_ERROR: {"error_code":429,"short_error":"Too many requests"}\n'
SYNTHETIC_LIMIT = "You've hit your usage limit. Try again at 3:27 AM."


class WorkerFailureTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="mah-worker-failure-"))).resolve()
        self.run_id = "run-" + "a" * 32
        self.directory = self.root / "runs" / self.run_id
        self.directory.mkdir(parents=True)
        self.traps = dict(network=0, real_cli=0)
        self.catalog = load_repo_catalog()

        def trap(kind):
            def fail(*args, **kwargs):
                self.traps[kind] += 1
                raise AssertionError(f"unexpected {kind}")
            return fail

        for target in ("socket.socket.connect", "socket.socket.connect_ex", "socket.create_connection"):
            self.enterContext(patch(target, side_effect=trap("network")))
        for target in ("subprocess.Popen", "mah.adapters.registry.create_adapter"):
            self.enterContext(patch(target, side_effect=trap("real_cli")))
        self.addCleanup(self.assertEqual, self.traps, dict(network=0, real_cli=0))

    def run_row(self, adapter, model="gemini-4-neon-high", **overrides):
        return dict(run_id=self.run_id, adapter=adapter, state="FAILED", state_reason="process_failed",
                    finished_at=FINISHED.isoformat(), model_requested=model) | overrides

    def classify(self, run, catalog=None):
        return classify_worker_failure(run, self.directory, catalog=self.catalog if catalog is None else catalog)

    def write_json(self, name, payload):
        (self.directory / name).write_text(json.dumps(payload), encoding="utf-8")

    def write_codex_events(self, *events):
        (self.directory / "codex.stdout.json").write_bytes(
            b"".join(json.dumps(event).encode() + b"\n" for event in events))

    def synthetic_api(self, headers, *, status=429, name="synthetic-proxy", kind="custom", **process_fields):
        self.write_json("invocation.json", dict(run_id=self.run_id, provider=name, provider_kind=kind))
        process = dict(run_id=self.run_id, http_status=status, stage="done", termination="exited",
                       response_too_large=False, headers=headers) | process_fields
        self.write_json("api.process.json", process)
        return self.run_row("openai-api", f"{name}:toy:tag", state_reason="api_rate_limited")

    def test_native_agy_failure_and_family_pools(self):
        (self.directory / "agy.stderr.txt").write_bytes(AGY_NATIVE.read_bytes())
        reset = (FINISHED + timedelta(hours=59, minutes=5, seconds=41)).isoformat()
        for model, pool in (("gemini-4-neon-high", "agy:gemini"), ("gemini-3.8-flash-low", "agy:gemini"),
                            ("claude-sonnet-5-5-medium", "agy:claude"), ("claude-opus-5-5-high", "agy:claude")):
            with self.subTest(model=model):
                self.assertEqual(self.classify(self.run_row("agy-print", model)),
                                 WorkerFailure("quota_exhausted", pool, reset, "worker_reported",
                                               "agy:RESOURCE_EXHAUSTED"))

    def test_native_codex_failure_and_synthetic_event_subsets(self):
        run = self.run_row("codex-exec", "gpt-6.2-sol")
        raw = CODEX_NATIVE.read_bytes()
        expected = WorkerFailure("quota_exhausted", "chatgpt", None, None, "codex:usage_limit")
        path = self.directory / "codex.stdout.json"
        path.write_bytes(raw)
        self.assertEqual(self.classify(run), expected)
        for event in (line for line in raw.splitlines() if json.loads(line)["type"] in ("turn.failed", "error")):
            with self.subTest(synthetic_subset=json.loads(event)["type"]):
                path.write_bytes(event + b"\n")
                self.assertEqual(self.classify(run), expected)

    def test_synthetic_agy_estimate_unknown_model_and_catalog_override(self):
        (self.directory / "agy.stderr.txt").write_bytes(SYNTHETIC_AGY_429)
        run = self.run_row("agy-print", "toy-unknown")
        expected = WorkerFailure("rate_limited", "agy:id:toy-unknown",
                                 (FINISHED + timedelta(minutes=60)).isoformat(), "estimated", "http:429")
        self.assertEqual(self.classify(run), expected)
        catalog = replace(self.catalog, routing=replace(self.catalog.routing, agy_unknown_cooldown_minutes=17))
        self.assertEqual(self.classify(run, catalog),
                         replace(expected, reset_at=(FINISHED + timedelta(minutes=17)).isoformat()))

    def test_synthetic_agy_narrow_fallback_and_cap(self):
        (self.directory / "agy.stderr.txt").write_bytes(
            b"error: RESOURCE_EXHAUSTED (code 429): Resets in 999h0m0s.\n")
        self.assertEqual(self.classify(self.run_row("agy-print")),
                         WorkerFailure("rate_limited", "agy:gemini", (FINISHED + AGY_MAX_COOLDOWN).isoformat(),
                                       "worker_reported", "agy:RESOURCE_EXHAUSTED"))

    def test_synthetic_agy_native_quota_line_requires_structured_error(self):
        path = self.directory / "agy.stderr.txt"
        detail = b"error: Individual quota reached. Resets in 2m.\n"
        run = self.run_row("agy-print")
        path.write_bytes(detail)
        self.assertIsNone(self.classify(run))
        path.write_bytes(detail + b'AGY_ERROR: {"status":"RESOURCE_EXHAUSTED"}\n')
        self.assertEqual(self.classify(run), WorkerFailure(
            "quota_exhausted", "agy:gemini", (FINISHED + timedelta(minutes=2)).isoformat(),
            "worker_reported", "agy:RESOURCE_EXHAUSTED"))

    def test_synthetic_api_retry_after(self):
        later = FINISHED + timedelta(minutes=3)
        for label, headers, reset in (
            ("seconds", {"retry-after": "75"}, FINISHED + timedelta(seconds=75)),
            ("http-date", {"retry-after": format_datetime(later, usegmt=True)}, later),
            ("absent", {}, None),
            ("unlisted", {"x-retry-after": "30"}, None),
            ("invalid", {"retry-after": "tomorrow"}, None),
            ("expired", {"retry-after": format_datetime(FINISHED - timedelta(seconds=1), usegmt=True)}, None),
            ("seconds capped", {"retry-after": "9" * 5000}, FINISHED + API_MAX_RETRY_AFTER),
            ("date capped", {"retry-after": "Fri, 11 Dec 2026 06:30:00 GMT"}, FINISHED + API_MAX_RETRY_AFTER),
        ):
            with self.subTest(label=label):
                self.assertEqual(self.classify(self.synthetic_api(headers)),
                                 WorkerFailure("rate_limited", "api:synthetic-proxy", reset.isoformat() if reset else None,
                                               "retry_after" if reset else None, "http:429"))

    def test_synthetic_api_pools_use_provider_configuration(self):
        for name, kind, pool in (("toy-alias", "lmstudio", "local:lmstudio"),
                                 ("toy-alias", "ollama", "local:ollama"),
                                 ("lmstudio", "custom", "api:lmstudio"),
                                 ("other-proxy", "custom", "api:other-proxy")):
            with self.subTest(name=name, kind=kind):
                self.assertEqual(self.classify(self.synthetic_api({}, name=name, kind=kind)).pool, pool)

    def test_synthetic_api_other_status_incomplete_or_missing_receipt(self):
        run = self.synthetic_api({"retry-after": "20"}, status=402)
        self.assertIsNone(self.classify(run | {"state_reason": "api_insufficient_balance"}))
        self.assertIsNone(self.classify(run))  # Inconsistent HTTP status and ledger reason.
        self.assertIsNone(self.classify(self.synthetic_api({}, response_too_large=True)))
        self.assertIsNone(self.classify(self.synthetic_api({}, stage="recv", termination="interrupted")))
        (self.directory / "api.process.json").unlink()
        self.assertIsNone(self.classify(run))

    def test_synthetic_ordinary_exit_and_authentication_error(self):
        (self.directory / "agy.stderr.txt").write_bytes(b"Exited with status 1. Authentication failed.\n")
        self.assertIsNone(self.classify(self.run_row("agy-print", exit_code=1)))
        self.write_codex_events(dict(type="error", message="Authentication required"))
        self.assertIsNone(self.classify(self.run_row("codex-exec", exit_code=1)))

    def test_synthetic_success_timeout_interrupt_and_truncation(self):
        (self.directory / "agy.stderr.txt").write_bytes(SYNTHETIC_AGY_429)
        self.write_codex_events(dict(type="error", message=SYNTHETIC_LIMIT))
        for adapter in ("agy-print", "codex-exec"):
            for state, reason in (("SUCCEEDED", "process_failed"), ("TIMED_OUT", "process_timed_out"),
                                  ("CANCELLED", "cancelled"), ("FAILED", "capture_truncated"),
                                  ("FAILED", "output_truncated"), ("FAILED_PRE_SUBMIT", "auth_missing")):
                with self.subTest(adapter=adapter, state=state, reason=reason):
                    self.assertIsNone(self.classify(self.run_row(adapter, state=state, state_reason=reason)))
        with (self.directory / "codex.stdout.json").open("ab") as stream:
            stream.write(b'{"type":"turn.fai')
        self.assertIsNone(self.classify(self.run_row("codex-exec")))

    def test_synthetic_task_tool_and_assistant_text_are_ignored(self):
        (self.directory / "task.md").write_bytes(SYNTHETIC_AGY_429 + SYNTHETIC_LIMIT.encode())
        (self.directory / "agy.stdout.json").write_bytes(SYNTHETIC_AGY_429)
        (self.directory / "agy.stderr.txt").write_bytes(
            b'Model wrote "RESOURCE_EXHAUSTED (code 429)"\nTool copied AGY_ERROR: {"error_code":429}\n')
        self.assertIsNone(self.classify(self.run_row("agy-print")))
        for item_type in ("agent_message", "command_execution", "mcp_tool_call", "error"):
            with self.subTest(item_type=item_type):
                self.write_codex_events(dict(type="item.completed", item=dict(
                    type=item_type, text=SYNTHETIC_LIMIT, aggregated_output=SYNTHETIC_LIMIT,
                    message=SYNTHETIC_LIMIT)))
                self.assertIsNone(self.classify(self.run_row("codex-exec")))

    def test_synthetic_claude_s9_success_notice_and_non_native_workers(self):
        s9 = dict(type="result", subtype="error_during_execution", is_error=True, status_code=429,
                  error=dict(type="rate_limit_error", message="Synthetic retry response"))
        self.write_json("claude.stdout.json", s9)
        self.write_json("capture.json", dict(rate_limited=False, failure="nonzero_exit"))
        self.assertIsNone(self.classify(self.run_row("claude-print", state_reason="nonzero_exit")))
        self.write_json("claude.stdout.json", dict(type="rate_limit_event", status="allowed_warning"))
        self.assertIsNone(self.classify(self.run_row("claude-print", state="SUCCEEDED")))
        for adapter in ("gui-terra", "fake"):
            self.assertIsNone(self.classify(self.run_row(adapter)))

    def test_synthetic_missing_and_oversized_receipts(self):
        for adapter, name, data, limit in (
            ("agy-print", "agy.stderr.txt", SYNTHETIC_AGY_429, AGY_STDERR_MAX_BYTES),
            ("codex-exec", "codex.stdout.json", CODEX_NATIVE.read_bytes(), CODEX_STDOUT_MAX_BYTES),
        ):
            with self.subTest(adapter=adapter):
                run = self.run_row(adapter)
                self.assertIsNone(self.classify(run))
                (self.directory / name).write_bytes(data.ljust(limit + 1, b" "))
                self.assertIsNone(self.classify(run))

    def test_synthetic_linked_receipt_is_refused(self):
        outside = self.root / "outside.txt"
        outside.write_bytes(SYNTHETIC_AGY_429)
        receipt = self.directory / "agy.stderr.txt"
        try:
            receipt.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable on this host")
        self.assertIsNone(self.classify(self.run_row("agy-print")))

    def test_synthetic_hard_linked_receipt_is_refused(self):
        outside = self.root / "outside.txt"
        outside.write_bytes(SYNTHETIC_AGY_429)
        try:
            (self.directory / "agy.stderr.txt").hardlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("hard links unavailable on this host")
        self.assertIsNone(self.classify(self.run_row("agy-print")))

    def test_read_only_repeatable_classification_from_sqlite_row(self):
        run = self.run_row("agy-print")
        (self.directory / "agy.stderr.txt").write_bytes(SYNTHETIC_AGY_429)
        db_path = GrantLedger(self.root / "ledger.sqlite3").database
        with transaction(db_path) as db:
            db.execute("""INSERT INTO runs (run_id, adapter, state, state_reason, finished_at, model_requested,
                          template, repo_root, workspace_kind, workspace_path, task_sha256, created_at)
                          VALUES (:run_id, :adapter, :state, :state_reason, :finished_at, :model_requested,
                          'review', :root, 'read_only', :root, :digest, :finished_at)""",
                       run | dict(root=str(self.root), digest="0" * 64))
        with closing(connect_read_only(db_path)) as db:
            row = db.execute("SELECT * FROM runs").fetchone()
            self.assertIsInstance(row, sqlite3.Row)
        before = {p.relative_to(self.root): sha256(p.read_bytes()).hexdigest()
                  for p in self.root.rglob("*") if p.is_file()}
        first = self.classify(row)
        self.assertEqual(first.reset_at, (FINISHED + timedelta(hours=1)).isoformat())
        self.assertEqual(self.classify(row), first)
        self.assertEqual({p.relative_to(self.root): sha256(p.read_bytes()).hexdigest()
                          for p in self.root.rglob("*") if p.is_file()}, before)
