import json
import os
import shutil
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from mah.cli import parser
from mah.config import ConfigError, default_config_path, load_config
from mah.fake_adapter import FakeAdapter
from mah.ledger import GrantLedger, LedgerError
from mah.run_manager import RunManager

REPO = Path(__file__).resolve().parents[2]
# The test provides synthetic terminal input. Production has no such option.
CONSOLE_FIXTURE = """
import builtins
import re
import sys
from mah.cli import main

sys.stdin.isatty = lambda: True
sys.stdout.isatty = lambda: True
if sys.argv.pop(1) == "confirm":
    builtins.input = lambda prompt: re.search(r"APPROVE [A-Za-z0-9_-]+ [A-F0-9]{8}", prompt).group()
else:
    builtins.input = lambda prompt: "decline"
raise SystemExit(main())
"""


class CliTests(unittest.TestCase):
    def setUp(self):
        fixture = TemporaryDirectory(prefix="mah CLI 中文 ", dir=REPO.parent)
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.config = self.root / "harness.local.toml"
        self.config.write_text('[paths]\nstate_dir = "本機狀態"\n', encoding="utf-8")
        self.database = self.root / "本機狀態" / "ledger.sqlite3"
        self.card_file = self.root / "測試卡.json"

    def cli(self, *args, console=None, data=None):
        command = [sys.executable, "-B"]
        command += ["-c", CONSOLE_FIXTURE, console] if console else ["-m", "mah"]
        return subprocess.run(
            [*command, "--config", str(self.config), *args],
            cwd=REPO, input=data, capture_output=True, text=True, encoding="utf-8",
            timeout=15, check=False,
        )

    def check(self, code, *args, **kwargs):
        result = self.cli(*args, **kwargs)
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        return result

    def card(self, card_id="demo-1", **changes):
        card = dict(
            card_id=card_id, repo_root=str(REPO), task_key="sample-review",
            trigger_ids=["T2"], prepare_mode="card", allowed_templates=["review"],
            allowed_targets=[{"adapter": "gui-terra", "model": "synthetic", "effort_max": "low"}],
            max_dispatches=1,
        )
        self.card_file.write_text(json.dumps(card | changes), encoding="utf-8")
        return str(self.card_file)

    def create(self, card_id="demo-1", **changes):
        result = self.check(0, "card", "create", "--file", self.card(card_id, **changes))
        return next(line.split("SHA-256 ", 1)[1] for line in result.stdout.splitlines()
                    if line.startswith("SHA-256 "))

    def approve(self, card_id="demo-1"):
        digest = self.create(card_id)
        result = self.check(0, "grant", "approve", card_id, "--sha", digest,
                            "--via", "manual_cli", console="confirm")
        return json.loads(result.stdout[result.stdout.index("\n{") + 1:])

    def test_card_output_is_eight_lines_and_reject_is_persistent(self):
        digest = self.create()
        shown = self.check(0, "card", "show", "demo-1").stdout
        self.assertLessEqual(len(shown.splitlines()), 8)
        self.assertIn("PROPOSED", shown)
        self.assertIn("gui-terra / synthetic / low", shown)
        self.assertIn(digest, shown)
        self.check(0, "card", "reject", "demo-1")
        self.assertIn("REJECTED", self.check(0, "card", "show", "demo-1").stdout)
        self.check(10, "grant", "approve", "demo-1", "--sha", digest,
                   "--via", "manual_cli", console="confirm")
        self.check(2, "card", "reject", "demo-1")

    def test_route_accepts_supported_controller_values(self):
        args = ["route", "--repo", str(REPO), "--task", "review",
                "--level", "standard", "--mode", "bundle", "--controller"]
        route_parser = parser()
        for value in ("gpt", "codex", "claude", "gemini", "other"):
            with self.subTest(controller=value):
                self.assertEqual(route_parser.parse_args([*args, value]).controller, value)

    def test_route_rejects_malformed_controller_with_usage_error(self):
        result = self.check(2, "route", "--repo", str(REPO), "--task", "review",
                            "--level", "standard", "--mode", "bundle", "--controller", "Claude Code")
        self.assertIn("argument --controller: invalid choice", result.stderr)

    def test_unknown_and_conflicting_controller(self):
        route = ["route", "--repo", str(REPO), "--task", "review", "--level", "standard",
                 "--mode", "bundle", "--controller"]
        prepare = ["delegate", "prepare", "--repo", str(REPO), "--model", "sonnet", "--effort", "low",
                   "--task-key", "test", "--task-file", "task", "--scope-file", "scope", "--output", "card",
                   "--trigger", "T4", "--controller"]
        message = "無法判斷主控家族，請改用 gpt、claude、gemini 或 other"
        report = json.loads(self.check(30, *route, "unknown").stdout)
        self.assertFalse(report["ok"])
        self.assertEqual(report["reasons"], [message])
        self.assertEqual(self.check(2, *prepare, "unknown").stderr.strip(), "錯誤：" + message)
        self.assertIn("須指定 --controller gpt 或 codex", self.check(2, *prepare, "sonnet").stderr)
        (self.root / "models.local.toml").write_text("""
schema_version = 1
[[models]]
key = "qwen-test"
display = "Qwen test"
family = "qwen"
status = "recommended"
cost = "economy"
billing = "subscription"
efforts = ["medium"]
routes = [{ adapter = "agy-print", id = "gpt-6.2-sol", quota = "agy:qwen" }]
""", encoding="utf-8")
        self.assertIn("須指定 --controller gpt 或 codex", self.check(2, *prepare, "qwen").stderr)
        for args in (route, prepare, [*prepare[:-2], "T5", "--controller"]):
            result = self.check(2, *args, "gpt-6.2-sol")
            self.assertIn("對應多個家族（gpt、qwen），請更正模型目錄", result.stderr)
            self.assertEqual(result.stdout, "")

    def test_scoped_cards_default_to_the_template_timeout(self):
        for template, timeout in (("review", 900), ("second-opinion", 900), ("research", 1200)):
            with self.subTest(template=template):
                digest = self.create(
                    template, allowed_templates=[template], task_key=template, workspace_path=str(self.root),
                    task_sha256=sha256(template.encode()).hexdigest(),
                    allowed_targets=[{"adapter": "agy-print", "model": "gemini-3.8-flash-low", "effort_max": "low"}],
                )
                approved = self.check(0, "grant", "approve", template, "--sha", digest, "--via", "codex_prompt")
                self.assertEqual(json.loads(approved.stdout)["dispatch_scope"]["timeout_seconds"], timeout)

    def test_agy_worktree_card_create_exits_17_without_card_or_grant(self):
        from mah.adapters.registry import AGY_WORKTREE_REFUSED

        self.config.write_text('[paths]\nstate_dir = "本機狀態"\n[adapters]\nenabled = ["agy-print"]\n',
                               encoding="utf-8")
        worktree = self.root / "worktree"
        worktree.mkdir()
        (worktree / ".git").write_text("gitdir: fixture\n", encoding="utf-8")
        bundle = self.root / "bundle"
        bundle.mkdir()
        scope = dict(allowed_targets=[{"adapter": "agy-print", "model": "gemini-4-neon-low", "effort_max": "low"}],
                     task_sha256=sha256(b"review").hexdigest(), timeout_seconds=60)
        for card_id, workspace, head in (("legacy-worktree", worktree, {}),
                                         ("snapshot-worktree", bundle, {"snapshot_head": "a" * 40})):
            with self.subTest(card_id=card_id):
                result = self.check(17, "card", "create", "--file", self.card(
                    card_id, workspace_path=str(workspace), **scope, **head))
                self.assertIn(AGY_WORKTREE_REFUSED, result.stderr)
                self.assertIsNone(GrantLedger(self.database).get_card(card_id))
        self.assertEqual(GrantLedger(self.database).list_grants(), [])
        self.create("bundle", workspace_path=str(bundle), **scope)

    def test_noninteractive_flag_and_pipe_cannot_approve(self):
        digest = self.create()
        args = ("grant", "approve", "demo-1", "--sha", digest)
        self.check(10, *args, "--via", "manual_cli", data="APPROVE demo-1 ABCDEFGH\n")
        self.check(10, *args, "--via", "manual_cli", console="deny")
        self.check(10, *args, "--via", "codex_prompt", console="confirm")
        self.check(2, *args, "--via", "chat_ack")
        self.assertEqual(json.loads(self.check(0, "grant", "list").stdout), [])

    def test_desktop_decision_approves_scoped_card_without_terminal(self):
        self.config.write_text('[paths]\nstate_dir = "本機狀態"\n[approval]\nmode = "codex_prompt"\n', encoding="utf-8")
        scope = dict(timeout_seconds=60, workspace_path=str(self.root), task_sha256=sha256(b"review").hexdigest())
        digest = self.create(**scope)
        args = ("grant", "approve", "demo-1", "--via", "codex_prompt")
        self.check(10, *args, "--sha", digest[:16])
        grant = json.loads(self.check(0, *args, "--sha", digest).stdout)
        self.assertEqual((grant["approved_via"], grant["approval_evidence"], grant["status"],
                          grant["max_dispatches"], grant["used_dispatches"]),
                         ("codex_prompt", "codex_desktop_decision", "ACTIVE", 1, 0))
        self.assertEqual(grant["dispatch_scope"]["card_sha256"], digest)
        self.assertEqual(grant["dispatch_scope"]["task_sha256"], scope["task_sha256"])
        self.check(10, *args, "--sha", digest)
        multi = self.create("demo-2", **scope, max_dispatches=2)
        self.check(10, "grant", "approve", "demo-2", "--via", "codex_prompt", "--sha", multi)

    def test_bad_hash_never_opens_confirmation_or_writes_grant(self):
        self.create()
        outcome = self.check(10, "grant", "approve", "demo-1", "--sha", "0" * 64,
                             "--via", "manual_cli", console="confirm")
        self.assertNotIn("APPROVE", outcome.stdout)
        self.assertEqual(json.loads(self.check(0, "grant", "list").stdout), [])

    def test_manual_approval_show_list_and_close_are_auditable(self):
        grant = self.approve()
        grant_id = grant["grant_id"]
        view = json.loads(self.check(0, "grant", "show", grant_id).stdout)
        self.assertEqual(view, grant)
        self.assertEqual(view["approval_evidence"], "interactive_terminal_confirmation")
        self.assertEqual(view["approved_via"], "manual_cli")
        self.assertEqual(view["card_id"], "demo-1")
        self.assertEqual(len(view["content_sha256"]), 64)
        self.assertEqual(view["allowed_templates"], ["review"])
        self.assertEqual(view["allowed_targets"][0]["model"], "synthetic")
        self.assertEqual(view["max_dispatches"], 1)
        self.assertGreater(view["expires_at"], view["approved_at"])
        self.assertEqual(json.loads(self.check(0, "grant", "list").stdout), [view])
        closed = json.loads(self.check(0, "grant", "close", grant_id).stdout)
        self.assertEqual(closed["status"], "CLOSED")
        self.check(12, "grant", "close", grant_id)

    def test_two_approval_processes_can_only_record_one_grant(self):
        digest = self.create()
        args = ("grant", "approve", "demo-1", "--sha", digest, "--via", "manual_cli")
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(self.cli, *args, console="confirm") for _ in range(2)]
            results = [job.result() for job in jobs]
        self.assertEqual(sorted(item.returncode for item in results), [0, 10])
        self.assertEqual(len(json.loads(self.check(0, "grant", "list").stdout)), 1)

    def test_expired_and_exhausted_grants_are_visible_to_cli(self):
        grant = self.approve()
        grant_id = grant["grant_id"]
        clock = lambda: datetime.fromisoformat(grant["expires_at"])
        GrantLedger(self.database, clock=clock).get_grant(grant_id)
        self.assertEqual(json.loads(self.check(0, "grant", "show", grant_id).stdout)["status"], "EXPIRED")
        self.check(12, "grant", "close", grant_id)
        current = self.approve("demo-2")["grant_id"]
        ledger = GrantLedger(self.database)
        run = ledger.check_and_reserve(
            current, f"sample-review-{uuid4().hex}", repo_root=REPO,
            template="review", adapter="gui-terra", model="synthetic", effort="low",
            workspace_kind="read_only", workspace_path=REPO,
            task_sha256=sha256(b"synthetic").hexdigest(),
        )
        for old, new in (("RESERVED", "PREPARED"), ("PREPARED", "LAUNCHING"),
                         ("LAUNCHING", "SUBMISSION_UNKNOWN"), ("SUBMISSION_UNKNOWN", "ABANDONED")):
            ledger.transition(run, old, new)
        shown = json.loads(self.check(0, "grant", "show", current).stdout)
        self.assertEqual((shown["status"], shown["used_dispatches"]), ("EXHAUSTED", 1))
        self.check(12, "grant", "close", current)

    def desktop_fixture(self):
        self.desktop_run = f"desktop-run-{uuid4().hex}"
        source = self.root / "synthetic-source"
        source.mkdir()
        source.joinpath("sample.txt").write_bytes(b"synthetic source\n")
        self.database.parent.mkdir()
        ledger = GrantLedger(self.database)
        digest = ledger.create_card(
            "desktop-1", repo_root=source, task_key="desktop-review", trigger_ids=["T5"],
            prepare_mode="explicit", allowed_templates=["review"],
            allowed_targets=[{"adapter": "fake", "model": "synthetic", "effort_max": "low"}],
            max_dispatches=1, ttl_minutes=5,
        )
        adapter = FakeAdapter(payload={"findings": []})
        return source, ledger, adapter, digest

    def desktop_dispatch(self, adapter, ledger, source, grant_id, run_id=None, **overrides):
        request = dict(repo_root=source, template="review", model="synthetic", effort="low",
                       task="合成 Desktop 審查任務".encode())
        return adapter.dispatch(RunManager(ledger), grant_id, run_id or self.desktop_run, **(request | overrides))

    def test_desktop_decline_and_unscoped_approval_cannot_dispatch(self):
        source, ledger, adapter, digest = self.desktop_fixture()
        args = ("grant", "approve", "desktop-1", "--sha", digest)
        self.check(10, *args, "--via", "manual_cli", console="deny")
        self.check(10, *args, "--via", "codex_prompt", console="confirm")
        for claim, code in (("user_accepted_in_desktop", 2), ("codex_desktop_decision", 10)):
            with self.subTest(claim=claim), self.assertRaises(LedgerError) as untrusted:
                ledger.approve("desktop-1", digest, via="codex_prompt", evidence=claim)
            self.assertEqual(untrusted.exception.code, code)
        self.assertEqual(ledger.get_card("desktop-1")["status"], "PROPOSED")
        self.assertEqual(ledger.list_grants(), [])
        with patch.object(adapter, "launch", side_effect=AssertionError("no approval")):
            with self.assertRaises(LedgerError) as denied:
                self.desktop_dispatch(adapter, ledger, source, "forged-grant")
        self.assertEqual(denied.exception.code, 10)
        self.assertIsNone(ledger.get_run(self.desktop_run))

    def test_desktop_expired_grant_never_launches_fake_worker(self):
        source, ledger, adapter, digest = self.desktop_fixture()
        args = ("grant", "approve", "desktop-1", "--sha", digest, "--via", "manual_cli")
        self.check(0, *args, console="confirm")
        grant, = ledger.list_grants()
        expired = GrantLedger(self.database, clock=lambda: datetime.fromisoformat(grant["expires_at"]))
        with patch.object(adapter, "launch", side_effect=AssertionError("expired approval")):
            with self.assertRaises(LedgerError) as error:
                self.desktop_dispatch(adapter, expired, source, grant["grant_id"])
        self.assertEqual(error.exception.code, 12)
        self.assertEqual(expired.get_grant(grant["grant_id"])["used_dispatches"], 0)
        self.assertIsNone(expired.get_run(self.desktop_run))

    def test_desktop_single_approval_and_independent_fake_review(self):
        source, ledger, adapter, digest = self.desktop_fixture()
        args = ("grant", "approve", "desktop-1", "--sha", digest, "--via", "manual_cli")
        self.check(10, "grant", "approve", "desktop-1", "--sha", digest[:12], "--via", "manual_cli", console="confirm")
        self.check(10, "grant", "approve", "another-card", "--sha", digest, "--via", "manual_cli", console="confirm")
        self.assertEqual(ledger.list_grants(), [])
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(self.cli, *args, console="confirm") for _ in range(2)]
            self.assertEqual(sorted(result.result().returncode for result in attempts), [0, 10])
        grant, = ledger.list_grants()
        self.assertEqual((grant["card_id"], grant["content_sha256"], grant["max_dispatches"]),
                         ("desktop-1", digest, 1))
        with patch.object(adapter, "launch", side_effect=AssertionError("out of scope")):
            for overrides in ({"template": "research"}, {"model": "other"}, {"effort": "high"}):
                with self.subTest(overrides=overrides), self.assertRaises(LedgerError) as mismatch:
                    self.desktop_dispatch(adapter, ledger, source, grant["grant_id"], **overrides)
                self.assertEqual(mismatch.exception.code, 10)
        self.assertEqual(ledger.get_grant(grant["grant_id"])["used_dispatches"], 0)

        view = self.desktop_dispatch(adapter, ledger, source, grant["grant_id"])
        self.assertEqual(view["state"], "COLLECTING")
        self.check(30, "collect", self.desktop_run)
        pending = json.loads(self.check(30, "verify", self.desktop_run).stdout)
        self.assertEqual(pending["verification"]["reason"], "controller_evidence_missing")
        directory = self.database.parent / "runs" / self.desktop_run
        task = (directory / "task.md").read_bytes()
        result = (directory / "result.json").read_bytes()
        self.assertEqual(task, "合成 Desktop 審查任務".encode())
        self.assertEqual(json.loads(result)["template_payload"], {"findings": []})
        self.assertEqual((source / "sample.txt").read_bytes(), b"synthetic source\n")
        proof = {"run_id": self.desktop_run, "task_sha256": sha256(task).hexdigest(),
                 "result_sha256": sha256(result).hexdigest(), "confirmed": True,
                 "workspace_changed": False, "reviewed_findings": 0}
        evidence = self.root / "controller-evidence.json"
        evidence.write_text(json.dumps(proof | {"result_sha256": "0" * 64}), encoding="utf-8")
        self.check(30, "verify", self.desktop_run, "--evidence-file", str(evidence))
        self.assertEqual(ledger.get_run(self.desktop_run)["state"], "COLLECTING")
        evidence.write_text(json.dumps(proof), encoding="utf-8")
        verified = json.loads(self.check(0, "verify", self.desktop_run, "--evidence-file", str(evidence)).stdout)
        self.assertEqual((verified["state"], verified["acceptance_status"]), ("SUCCEEDED", "PENDING"))
        self.assertEqual(ledger.get_grant(grant["grant_id"])["used_dispatches"], 1)
        second_run = f"second-desktop-run-{uuid4().hex}"
        with patch.object(adapter, "launch", side_effect=AssertionError("already used")):
            with self.assertRaises(LedgerError) as replay:
                self.desktop_dispatch(adapter, ledger, source, grant["grant_id"], run_id=second_run)
        self.assertEqual(replay.exception.code, 11)
        self.assertIsNone(ledger.get_run(second_run))

    def test_config_clamps_concurrency_and_enforces_limits(self):
        with self.config.open("a", encoding="utf-8") as file:
            file.write("\n[limits]\nmax_dispatches_per_grant = 1\nmax_concurrency = 3\n")
        result = self.check(16, "card", "create", "--file", self.card(max_dispatches=2))
        self.assertIn("max_concurrency", result.stderr)
        shown = self.check(0, "card", "create", "--file", self.card()).stdout
        self.assertIn("併發 1", shown)

    def test_invalid_config_and_git_or_sync_paths_fail_closed(self):
        for content in (
            "[limits\n",
            "[limits]\nmax_concurrency = true\n",
            '[approval]\nmode = "chat_ack"\n',
            '[paths]\nstate_dir = "OneDrive - Fixture/private"\n',
            f"[paths]\nstate_dir = {json.dumps(str(REPO / 'state'))}\n",
        ):
            with self.subTest(content=content):
                self.config.write_text(content, encoding="utf-8")
                self.check(2, "grant", "list")
                self.assertFalse(self.database.exists())

    def test_card_create_refuses_bare_agy_orchestrator_id(self):
        with self.config.open("a", encoding="utf-8") as settings:
            settings.write('\n[adapters]\nenabled = ["agy-print"]\n')
        for model in ("gemini-pro-orchestrator", "Gemini-Pro-Orchestrator"):
            with self.subTest(model=model):
                target = {"adapter": "agy-print", "model": model, "effort_max": "high"}
                result = self.check(2, "card", "create", "--file", self.card(allowed_targets=[target]))
                self.assertIn(f"Orchestrator 模型 {model}", result.stderr)
                self.check(2, "card", "show", "demo-1")

    def test_invalid_card_and_missing_trigger_return_usage_error(self):
        self.check(2, "card", "create", "--file", self.card(trigger_ids=[]))
        self.card_file.write_text('{"card_id":"one","card_id":"two"}', encoding="utf-8")
        self.check(2, "card", "create", "--file", str(self.card_file))
        self.check(2, "card", "show", "missing")

    def test_third_card_needs_an_explicit_override(self):
        self.create("demo-1")
        self.create("demo-2")
        path = self.card("demo-3")
        outcome = self.check(2, "card", "create", "--file", path)
        self.assertIn("--override-suggestion-limit", outcome.stderr)
        self.check(0, "card", "create", "--file", path, "--override-suggestion-limit")

    def test_default_paths_are_external_and_example_can_be_loaded(self):
        base = self.root / "AppData"
        env = os.environ | {"LOCALAPPDATA": str(base), "XDG_STATE_HOME": str(base)}
        command = [sys.executable, "-B", "-m", "mah"]
        result = subprocess.run(
            [*command, "grant", "list"], cwd=REPO, env=env,
            capture_output=True, text=True, encoding="utf-8", timeout=15, check=False,
        )
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "[]"), result.stderr)
        local = base / "zMAHarness"
        self.assertTrue((local / "state" / "ledger.sqlite3").is_file())
        self.assertFalse((local / "harness.local.toml").exists())
        self.config.write_bytes((REPO / "harness.local.example.toml").read_bytes())
        self.check(0, "grant", "list")

    def test_default_config_prefers_brand_path_and_falls_back_to_existing_legacy_file(self):
        base = self.root / "LocalAppData"
        new = base / "zMAHarness" / "harness.local.toml"
        legacy = base / "MultiAgentHarness" / "harness.local.toml"
        with patch.dict(os.environ, {"LOCALAPPDATA": str(base), "XDG_STATE_HOME": str(base)}):
            self.assertEqual(default_config_path(), new)
            legacy.parent.mkdir(parents=True)
            legacy.write_text('[paths]\nstate_dir = "既有狀態"\n', encoding="utf-8")
            self.assertEqual(load_config().database, legacy.parent / "既有狀態" / "ledger.sqlite3")
            new.parent.mkdir()
            new.write_text("", encoding="utf-8")
            self.assertEqual(load_config().path, new)

    def test_cli_help_and_card_use_zmaharness_brand(self):
        self.assertIn("zMAHarness 派工與授權", self.check(0, "--help").stdout)
        self.create()
        self.assertIn("【zMAHarness 協作建議】", self.check(0, "card", "show", "demo-1").stdout)

    def test_defaults_enable_agy_and_codex_prompt_without_local_config(self):
        missing_config = self.root / "missing.toml"
        with patch("mah.config.default_config_path", return_value=missing_config):
            values = load_config().values
        self.assertEqual(values["adapters"]["enabled"], ["codex-exec", "gui-terra", "agy-print", "claude-print"])
        self.assertEqual(values["approval"]["mode"], "codex_prompt")
        for template in ("review", "second_opinion", "research"):
            self.assertEqual(values["defaults"][template],
                             {"adapter": "agy-print", "model": "gemini-4-hydrogen-low", "effort": "low"})
        self.assertEqual(values["defaults"]["delegate_implement"],
                         {"adapter": "claude-print", "model": "sonnet", "effort": "low"})
        self.assertFalse(missing_config.exists())

    def test_switching_default_adapter_does_not_inherit_a_gemini_model(self):
        with self.config.open("a", encoding="utf-8") as settings:
            settings.write('\n[defaults.review]\nadapter = "codex-exec"\n')
        self.assertEqual(load_config(self.config).values["defaults"]["review"]["model"], "")

    def test_controller_config_defaults_and_partial_override(self):
        defaults = {"light_models": [], "suggested_controller": "Codex Sol High"}
        self.assertEqual(load_config(self.config).values["controller"], defaults)
        self.config.write_text('[controller]\nlight_models = ["gpt-5.6-luna"]\n', encoding="utf-8")
        self.assertEqual(load_config(self.config).values["controller"],
                         defaults | {"light_models": ["gpt-5.6-luna"]})
        self.config.write_text('[controller]\nsuggested_controller = "Claude Code"\n', encoding="utf-8")
        self.assertEqual(load_config(self.config).values["controller"],
                         defaults | {"suggested_controller": "Claude Code"})

    def test_controller_config_rejects_invalid_types_and_empty_name(self):
        for setting in ('light_models = "gpt-5.6-luna"', 'light_models = [1]', 'light_models = [" "]',
                        'suggested_controller = false', 'suggested_controller = ""', 'suggested_controller = "  "'):
            with self.subTest(setting=setting):
                self.config.write_text(f"[controller]\n{setting}\n", encoding="utf-8")
                with self.assertRaisesRegex(ConfigError, r"controller\."):
                    load_config(self.config)

    def test_duplicate_card_id_and_disabled_adapter(self):
        with self.config.open("a", encoding="utf-8") as settings:
            settings.write('\n[adapters]\nenabled = ["codex-exec", "gui-terra"]\n')
        self.create()
        self.check(2, "card", "create", "--file", self.card())
        self.check(14, "card", "create", "--file", self.card("other", allowed_targets=[
            {"adapter": "agy-print", "model": "synthetic", "effort_max": "low"}
        ]))


@unittest.skipUnless(os.name == "nt" and shutil.which("powershell.exe"), "requires Windows PowerShell")
class SkillInstallationTests(unittest.TestCase):
    def setUp(self):
        fixture = TemporaryDirectory(prefix="mah-skill-", dir=REPO.parent)
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.engine = self.root / "engine"
        for name in ("setup.ps1", "doctor.ps1", "harness-config.ps1", "harness.local.example.toml",
                     "config/defaults.json", "config/local.example.json"):
            dest = self.engine / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / name, dest)
        self.relative_skill = Path(".agents/skills/zmaharness")
        self.source = self.engine / self.relative_skill
        shutil.copytree(REPO / self.relative_skill, self.source)
        shutil.copytree(REPO / "mah", self.engine / "mah", ignore=shutil.ignore_patterns("__pycache__"))
        profile, local, roaming = (self.root / name for name in ("profile", "local", "roaming"))
        for directory in (profile, local, roaming):
            directory.mkdir()
        self.codex_skill = profile / self.relative_skill
        self.claude_skill = profile / ".claude/skills/zmaharness"
        # The pre-rename install locations that setup.ps1 migrates.
        self.legacy_skills = (profile / ".agents/skills/harness", profile / ".claude/skills/harness")
        self.env = os.environ | {"USERPROFILE": str(profile), "LOCALAPPDATA": str(local), "APPDATA": str(roaming),
                                 "PYTHONUSERBASE": str(self.root / "user-site")}
        for name in ("PYTHONPATH", "PYTHONHOME", "PYTHONNOUSERSITE", "VIRTUAL_ENV"):
            self.env.pop(name, None)

    def run_script(self, name, expected_code=0):
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "RemoteSigned", "-Command",
             f"[Console]::OutputEncoding = [Text.Encoding]::UTF8; & ./{name}; exit $LASTEXITCODE"],
            cwd=self.engine, env=self.env, capture_output=True, encoding="utf-8", errors="replace", timeout=45,
        )
        self.assertEqual(result.returncode, expected_code, (result.stdout, result.stderr))
        return result.stdout

    def test_setup_installs_both_skill_trees_including_dispatch_reference(self):
        self.run_script("setup.ps1")
        for relative in ("SKILL.md", "references/dispatch.md"):
            with self.subTest(file=relative):
                expected = (self.source / relative).read_bytes()
                self.assertEqual((self.codex_skill / relative).read_bytes(), expected)
                self.assertEqual((self.claude_skill / relative).read_bytes(), expected)
        # Hosted Windows CI uses Server, which Doctor correctly rejects as a desktop host.
        server = sys.getwindowsversion().product_type in (2, 3)
        output = self.run_script("doctor.ps1", expected_code=1 if server else 0)
        failures = [line for line in output.splitlines() if line.startswith("[失敗]")]
        if server:
            self.assertEqual(len(failures), 1, output)
            self.assertTrue(failures[0].startswith("[失敗] Windows 11"), output)
        else:
            self.assertEqual(failures, [], output)
        self.assertIn("[通過] Codex 使用者技能", output)
        self.assertIn("[通過] Claude Code 使用者技能", output)

    def test_doctor_reports_a_missing_reference_and_an_inconsistent_skill(self):
        self.run_script("setup.ps1")
        (self.claude_skill / "references/dispatch.md").unlink()
        (self.codex_skill / "SKILL.md").write_bytes(b"different skill")
        output = self.run_script("doctor.ps1", expected_code=1)
        self.assertIn("[失敗] Claude Code 使用者技能", output)
        self.assertIn("dispatch.md", output)
        self.assertIn("[失敗] Codex 使用者技能", output)

    def write_legacy_skill(self, root, skill_text):
        (root / "references").mkdir(parents=True)
        (root / "SKILL.md").write_bytes(skill_text.encode("utf-8"))
        (root / "references/dispatch.md").write_bytes("## 背景派工與驗收\n".encode("utf-8"))

    def assert_doctor_passes(self):
        # Hosted Windows CI uses Server, which Doctor correctly rejects as a desktop host.
        server = sys.getwindowsversion().product_type in (2, 3)
        output = self.run_script("doctor.ps1", expected_code=1 if server else 0)
        failures = [line for line in output.splitlines() if line.startswith("[失敗]")]
        expected = 1 if server else 0
        self.assertEqual(len(failures), expected, output)
        return output

    def test_setup_removes_this_projects_legacy_harness_skill(self):
        project_skill = ("﻿---\r\nname: harness\r\ndescription: 用 zMAHarness 提議唯讀分析。\r\n---\r\n\r\n"
                         "# zMAHarness 協作\r\n")
        for root in self.legacy_skills:
            self.write_legacy_skill(root, project_skill)
        output = self.run_script("setup.ps1")
        for root in self.legacy_skills:
            with self.subTest(root=root):
                self.assertFalse(root.exists(), output)
                self.assertIn(f"[通過] 已移除本專案的舊版技能：{root}", output)
        self.assertTrue((self.codex_skill / "SKILL.md").is_file())
        self.assertTrue((self.claude_skill / "references/dispatch.md").is_file())
        self.assertNotIn("舊版技能", self.assert_doctor_passes())

    def test_setup_keeps_foreign_harness_skills_untouched(self):
        foreign = {
            # Same name, but not this project.
            self.legacy_skills[0]: "---\nname: harness\ndescription: Someone else's test harness.\n---\n\n# Harness\n",
            # Mentions zMAHarness, but the frontmatter name is different.
            self.legacy_skills[1]: "---\nname: harness-tools\ndescription: Notes about zMAHarness.\n---\n",
        }
        for root, text in foreign.items():
            self.write_legacy_skill(root, text)
        before = {path: path.read_bytes() for root in foreign for path in root.rglob("*") if path.is_file()}
        output = self.run_script("setup.ps1")
        after = {path: path.read_bytes() for root in foreign for path in root.rglob("*") if path.is_file()}
        self.assertEqual(after, before)
        for root in foreign:
            self.assertIn(f"[警告] 保留非本專案的 harness 技能，未做任何變更：{root}", output)
        self.assertNotIn("已移除", output)
        self.assertTrue((self.codex_skill / "SKILL.md").is_file())
        self.assertTrue((self.claude_skill / "SKILL.md").is_file())
        self.assertNotIn("舊版技能", self.assert_doctor_passes())

    def test_setup_without_legacy_skill_installs_normally(self):
        output = self.run_script("setup.ps1")
        self.assertNotIn("[警告]", output)
        self.assertNotIn("舊版技能", output)
        for root in self.legacy_skills:
            self.assertFalse(root.exists())
        for target in (self.codex_skill, self.claude_skill):
            self.assertEqual((target / "SKILL.md").read_bytes(), (self.source / "SKILL.md").read_bytes())

    def test_doctor_warns_but_passes_when_project_legacy_skill_remains(self):
        self.run_script("setup.ps1")
        self.write_legacy_skill(self.legacy_skills[1], "---\nname: harness\n---\n\n# zMAHarness 協作\n")
        output = self.assert_doctor_passes()
        self.assertIn(f"[警告] 舊版技能：本專案的舊版 harness 技能仍在：{self.legacy_skills[1]}", output)
        self.assertNotIn(str(self.legacy_skills[0]), output)
        self.assertTrue(self.legacy_skills[1].exists())

    def test_skill_frontmatter_uses_the_new_name(self):
        text = (self.source / "SKILL.md").read_text(encoding="utf-8")
        self.assertRegex(text, r"\A---\r?\nname: zmaharness\r?\n")
