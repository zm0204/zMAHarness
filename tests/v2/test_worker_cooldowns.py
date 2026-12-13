"""Offline coverage of Worker collect, FAILED events and cooldown derivation."""
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from mah.adapters.agy_print import AgyCapture, AgyPrintAdapter
from mah.adapters.cli_worker import CliCapture
from mah.adapters.codex_exec import CodexExecAdapter
from mah.adapters.openai_api import ApiCapture, OpenAIApiAdapter
from mah.catalog import load_repo_catalog
from mah.config import load_config
from mah.db import connect_read_only, transaction
from mah.ledger import GrantLedger, event
from mah.model_detect import cache_path
from mah.quota import QuotaState, derive_agy_cooldowns, derive_worker_cooldowns, get_quota_states
from mah.run_manager import RunManager, _bytes
from mah.worker_failure import classify_worker_failure

FINISHED = datetime(2026, 12, 10, 3, 0, tzinfo=UTC)
GEMINI, CLAUDE = "gemini-4-neon-high", "claude-sonnet-5-5-medium"
AGY_429 = b'AGY_ERROR: {"error_code":429,"short_error":"Resets in 2h; synthetic receipt text"}\n'
AGY_NO_RESET = b'AGY_ERROR: {"error_code":429}\n'
FIXTURES = Path(__file__).resolve().parent / "fixtures"


class WorkerCooldownTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        path = self.root / "harness.local.toml"
        path.write_text('[paths]\nstate_dir = "state"\n[adapters]\nenabled = []\n', encoding="utf-8")
        self.config = load_config(path)
        self.config.database.parent.mkdir()
        self.clock = FINISHED
        self.ledger = GrantLedger(self.config.database, clock=lambda: self.clock)
        self.catalog = load_repo_catalog()
        self.manager = RunManager(self.ledger)

    def seed(self, adapter="agy-print", model=GEMINI, *, task=b"Review source", state="RUNNING", finished=None, **extra):
        run_id = f"run-{uuid4().hex}"
        directory = self.manager.root / run_id
        directory.mkdir(parents=True)
        digest = sha256(task).hexdigest()
        invocation = _bytes(dict(run_id=run_id, task_sha256=digest, verification_requirements={}) | extra)
        (directory / "task.md").write_bytes(task)
        (directory / "invocation.json").write_bytes(invocation)
        with transaction(self.ledger.database) as db:
            db.execute("""INSERT INTO runs (run_id, template, adapter, model_requested, state, repo_root,
                          workspace_kind, workspace_path, task_sha256, created_at, finished_at)
                          VALUES (?, 'review', ?, ?, ?, ?, 'disposable_worktree', ?, ?, ?, ?)""",
                       (run_id, adapter, model, state, str(self.root), str(self.root), digest,
                        self.clock.isoformat(), finished))
        return directory, (run_id, digest, sha256(invocation).hexdigest())

    def agy(self, model=GEMINI, *, stderr=AGY_429, task=b"Review source", response="synthetic result", **kwargs):
        directory, bound = self.seed(model=model, task=task)
        stdout = _bytes(dict(conversation_id=str(uuid4()), status="SUCCESS", num_turns=1, response=response))
        capture = AgyCapture(*bound, stdout=stdout, stderr=stderr, **({"exit_code": 1} | kwargs))
        return directory, AgyPrintAdapter(self.manager).collect(bound[0], capture)

    def failed_events(self, run_id):
        with closing(connect_read_only(self.ledger.database)) as db:
            return [(row["ts"], json.loads(row["detail_json"])) for row in db.execute(
                "SELECT ts, detail_json FROM run_events WHERE run_id = ? AND to_state = 'FAILED'", (run_id,),
            )]

    def derive(self, now=FINISHED, catalog=None):
        return derive_worker_cooldowns(self.config, catalog or self.catalog, now=now)

    def test_three_collectors_record_one_failed_event_with_closed_evidence_codes(self):
        directory, agy = self.agy()
        _, bound = self.seed("codex-exec", "gpt-6.2-sol")
        codex_capture = CliCapture(*bound, (FIXTURES / "codex-0.169.0-usage-limit-redacted.jsonl").read_bytes(), b"", 1)
        codex = CodexExecAdapter(self.manager).collect(bound[0], codex_capture)
        api_dir, bound = self.seed("openai-api", "toy-proxy:synth", provider="toy-proxy", provider_kind="custom",
                                   request_sha256="f" * 64)
        api_adapter = OpenAIApiAdapter(self.manager)
        api_capture = ApiCapture(*bound, "f" * 64, b'{"error":"synthetic receipt text"}',
                                 "done", 429, {"retry-after": "120"})
        receipt = api_adapter.process_record(SimpleNamespace(started_at=FINISHED.isoformat()), api_capture)
        (api_dir / "api.process.json").write_bytes(_bytes(receipt))
        api = api_adapter.collect(bound[0], api_capture)

        for view, kind, pool, reset, source, evidence in (
            (agy, "rate_limited", "agy:gemini", FINISHED + timedelta(hours=2), "worker_reported", "http:429"),
            (codex, "quota_exhausted", "chatgpt", None, None, "codex:usage_limit"),
            (api, "rate_limited", "api:toy-proxy", FINISHED + timedelta(minutes=2), "retry_after", "http:429"),
        ):
            with self.subTest(pool=pool):
                self.assertEqual(view["state"], "FAILED")
                [(ts, detail)] = self.failed_events(view["run_id"])
                self.assertEqual(ts, self.ledger.get_run(view["run_id"])["finished_at"])
                self.assertEqual(detail["worker_failure"], dict(
                    kind=kind, pool=pool, reset_at=reset.isoformat() if reset else None, reset_source=source,
                    evidence=evidence, classifier="worker-failure-v1",
                ))
                self.assertNotIn("synthetic receipt text", json.dumps(detail))
        (directory / "agy.stderr.txt").unlink()
        self.assertEqual(set(self.derive()), {"agy:gemini", "chatgpt", "api:toy-proxy"})

        self.clock += timedelta(minutes=1)
        before = self.failed_events(codex["run_id"])
        with patch("mah.worker_failure.classify_worker_failure") as classify:
            CodexExecAdapter(self.manager).collect(codex["run_id"], codex_capture)
            classify.assert_not_called()
        self.assertEqual(self.failed_events(codex["run_id"]), before)
        self.assertEqual(self.derive(self.clock)["chatgpt"].until, (FINISHED + timedelta(hours=1)).isoformat())
        pools = ["chatgpt", "agy:gemini", "api:toy-proxy"]
        snapshots, _warnings = get_quota_states(self.config, self.catalog, pools, now=self.clock)
        self.assertEqual(snapshots, self.derive(self.clock))
        self.assertEqual(set(snapshots), set(pools))
        snapshots, _warnings = get_quota_states(self.config, self.catalog, pools, now=FINISHED + timedelta(hours=1))
        self.assertEqual(snapshots["chatgpt"].state, "unknown")
        self.assertEqual(snapshots["api:toy-proxy"].state, "unknown")
        self.assertEqual(snapshots["agy:gemini"].state, "cooling")
        self.assertFalse(cache_path(self.config).exists())

    def test_query_uses_latest_provider_reset_and_isolates_other_pools(self):
        for seconds in (300, 120):
            _, bound = self.seed("openai-api", "toy:synth", state="FAILED", finished=FINISHED.isoformat())
            failure = dict(kind="rate_limited", pool="api:toy", reset_source="retry_after",
                           reset_at=(FINISHED + timedelta(seconds=seconds)).isoformat(),
                           evidence="http:429", classifier="worker-failure-v1")
            with transaction(self.ledger.database) as db:
                event(db, bound[0], FINISHED.isoformat(), "COLLECTING", "FAILED", {"worker_failure": failure})
        pools = ["api:toy", "api:other", "chatgpt"]
        reset = FINISHED + timedelta(minutes=5)
        states, _ = get_quota_states(self.config, self.catalog, pools, now=FINISHED)
        self.assertEqual(states["api:toy"].until, reset.isoformat())
        self.assertEqual([states[p].state for p in pools], ["cooling", "unknown", "unknown"])
        self.assertEqual(set(get_quota_states(self.config, self.catalog, ["chatgpt"], now=FINISHED)[0]), {"chatgpt"})
        states, _ = get_quota_states(self.config, self.catalog, pools, now=reset)
        self.assertEqual(states["api:toy"].state, "unknown")

    def test_non_quota_and_non_failed_collects_and_manual_failure(self):
        for stderr, kwargs, state in (
            (AGY_429, {"exit_code": None, "termination": "timeout"}, "TIMED_OUT"),
            (AGY_429, {"exit_code": None, "termination": "interrupted"}, "SUBMISSION_UNKNOWN"),
            (b"Authentication failed", {}, "FAILED"),
            (b"Exited with status 1", {}, "FAILED"),
            (b"", {"task": AGY_429, "response": AGY_429.decode()}, "FAILED"),
            (b"", {"exit_code": 0, "response": "Documentation mentions HTTP 429"}, "COLLECTING"),
        ):
            with self.subTest(stderr=stderr, kwargs=kwargs):
                _, view = self.agy(stderr=stderr, **kwargs)
                self.assertEqual(view["state"], state)
                for _ts, detail in self.failed_events(view["run_id"]):
                    self.assertNotIn("worker_failure", detail)
        directory, bound = self.seed(state="COLLECTING")
        (directory / "agy.stderr.txt").write_bytes(AGY_429)
        view = self.manager.resolve(bound[0], action="mark_failed", reason="synthetic resolution")
        self.assertEqual(view["state_reason"], "user_marked_failed")
        [(_ts, detail)] = self.failed_events(bound[0])
        self.assertNotIn("worker_failure", detail)
        self.assertEqual(self.derive(), {})

    def test_classification_error_cannot_abort_transition(self):
        observations = []

        def fail(run, directory, *, catalog):
            committed = self.ledger.get_run(run["run_id"])
            observations.append((run["state"], committed["state"], (directory / "agy.stderr.txt").is_file()))
            raise RuntimeError("synthetic classifier failure")

        with patch("mah.worker_failure.classify_worker_failure", side_effect=fail) as classify:
            _, view = self.agy()
        classify.assert_called_once()
        self.assertEqual(observations, [("FAILED", "RUNNING", True)])
        [(ts, detail)] = self.failed_events(view["run_id"])
        self.assertEqual(view["state"], "FAILED")
        self.assertEqual(classify.call_args.args[0]["finished_at"], ts)
        self.assertNotIn("worker_failure", detail)
        self.assertEqual(self.derive(), {})

    def test_reset_is_anchored_to_the_transition_clock(self):
        ticks = (FINISHED + timedelta(seconds=offset) for offset in range(15))
        self.ledger.clock = lambda: next(ticks)
        _, view = self.agy()
        [(ts, detail)] = self.failed_events(view["run_id"])
        expected = datetime.fromisoformat(ts) + timedelta(hours=2)
        self.assertEqual(detail["worker_failure"]["reset_at"], expected.isoformat())

    def test_latest_shared_family_and_configured_estimate(self):
        self.agy("gemini-4-argon-high")
        self.clock += timedelta(minutes=10)
        self.agy(GEMINI, stderr=AGY_NO_RESET)
        catalog = replace(self.catalog, routing=replace(self.catalog.routing, agy_unknown_cooldown_minutes=180))
        fetched = self.clock.isoformat()
        self.assertEqual(self.derive(self.clock, catalog), {
            "agy:gemini": QuotaState("agy:gemini", "cooling", until=(self.clock + timedelta(hours=3)).isoformat(),
                                     source="worker_failure_estimated", fetched_at=fetched),
        })
        self.assertNotIn(self.catalog.classify_adapter_id("agy-print", CLAUDE)[3].quota, self.derive(self.clock))
        self.assertEqual(self.derive(FINISHED + timedelta(minutes=71))["agy:gemini"].source, "worker_failure")
        self.assertEqual(self.derive(FINISHED + timedelta(hours=2)), {})

    def test_legacy_agy_parity(self):
        for model, stderr in ((GEMINI, AGY_NO_RESET), (CLAUDE, AGY_429), ("custom-model", AGY_429)):
            directory, _bound = self.seed(model=model, state="FAILED", finished=FINISHED.isoformat())
            (directory / "agy.stderr.txt").write_bytes(stderr)
        with patch("mah.worker_failure.classify_worker_failure", wraps=classify_worker_failure) as classify:
            expected = derive_agy_cooldowns(self.config, self.catalog, now=FINISHED)
            self.assertEqual(self.derive(), expected)
            self.assertEqual(get_quota_states(self.config, self.catalog, list(expected), now=FINISHED)[0], expected)
            self.assertEqual(len(expected), 3)
            classify.assert_not_called()

    def test_corrupt_rows_outside_horizon_and_unavailable_database(self):
        valid = dict(kind="rate_limited", pool="agy:gemini", reset_at=(FINISHED + timedelta(hours=1)).isoformat(),
                     reset_source="worker_reported", evidence="http:429", classifier="worker-failure-v1")
        for raw in ("{invalid", "[]", '{"worker_failure":null}', b"\xff", *(
            json.dumps({"worker_failure": valid | change}) for change in (
                {"classifier": "unknown"}, {"kind": []}, {"pool": "chatgpt"}, {"evidence": "receipt text"},
                {"reset_at": "2026-12-10T04:00:00"}, {"reset_source": "none"},
                {"reset_at": (FINISHED + timedelta(days=8, seconds=1)).isoformat()},
            )
        )):
            directory, bound = self.seed(state="FAILED", finished=FINISHED.isoformat())
            (directory / "agy.stderr.txt").write_bytes(AGY_429)
            with transaction(self.ledger.database) as db:
                db.execute("INSERT INTO run_events (run_id, ts, to_state, actor, detail_json) VALUES (?, ?, ?, ?, ?)",
                           (bound[0], FINISHED.isoformat(), "FAILED", "mah", raw))
        for adapter, model, finished, failure in (
            ("openai-api", "proxy:toy", FINISHED,
             valid | dict(pool="api:proxy", reset_source="retry_after",
                          reset_at=(FINISHED + timedelta(hours=24, seconds=1)).isoformat())),
            ("agy-print", GEMINI, FINISHED - timedelta(days=2), valid),
        ):
            _, bound = self.seed(adapter, model, state="FAILED", finished=finished.isoformat())
            with transaction(self.ledger.database) as db:
                event(db, bound[0], finished.isoformat(), "COLLECTING", "FAILED", {"worker_failure": failure})
        shorter = replace(self.catalog, routing=replace(self.catalog.routing, agy_cooldown_horizon_days=1))
        self.assertEqual(self.derive(catalog=shorter), {})
        self.agy(CLAUDE)
        self.assertEqual(set(self.derive(catalog=shorter)), {"agy:claude"})
        self.config.database.unlink()
        self.assertEqual(self.derive(), {})
        self.assertFalse(self.config.database.exists())
        self.config.database.write_bytes(b"not SQLite")
        self.assertEqual(self.derive(), {})
        pools = ["chatgpt", "claude", "agy:gemini", "api:toy"]
        states, _ = get_quota_states(self.config, self.catalog, pools, now=FINISHED)
        self.assertEqual([states[p].state for p in pools], ["unknown"] * len(pools))
