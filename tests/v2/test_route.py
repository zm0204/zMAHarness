from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mah import cli
from mah.adapters import registry
from mah.adapters.base import AdapterPolicy
from mah.catalog import load_catalog
from mah.config import load_config
from mah.ledger import GrantLedger
from mah.model_detect import DetectionRecord, ListResult
from mah.preflight import adapter_checks, common_checks, preflight
from mah.quota import QuotaState, QuotaWindow
from mah.route import _default_family, route

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "model_catalog"
AGY_FIXTURE = (FIXTURES / "agy-1.5.12-models-redacted.txt").read_bytes()
CODEX_FIXTURE = (FIXTURES / "codex-0.169.0-debug-models-redacted.json").read_bytes()


def _completed(returncode=0, stdout=b"", stderr=b""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


class WorkspaceSupportAndPreflightSplitTests(unittest.TestCase):
    def test_workspace_support_registry_and_custom_registration(self):
        self.assertEqual(registry.workspace_support("codex-exec"), frozenset({"bundle"}))
        self.assertEqual(registry.workspace_support("agy-print"), frozenset({"bundle"}))
        self.assertEqual(registry.workspace_support("claude-print"), frozenset({"bundle", "worktree"}))
        self.assertEqual(registry.workspace_support("unregistered-x"), frozenset({"bundle", "worktree"}))

        name = "test-ws-adapter"
        self.addCleanup(registry.unregister, name)
        registry.register(name, AdapterPolicy(), workspace_support={"bundle"})
        self.assertEqual(registry.workspace_support(name), frozenset({"bundle"}))
        registry.unregister(name)
        self.assertNotIn(name, registry.WORKSPACE_SUPPORT)

    def test_preflight_common_and_adapter_checks_split_matches_preflight(self):
        with TemporaryDirectory(prefix="mah-pf-split-") as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            agy = root / "bin" / "agy.exe"
            agy.parent.mkdir()
            agy.write_bytes(b"fake")
            agy.chmod(0o755)
            cfg = root / "harness.local.toml"
            cfg.write_text(
                f'[paths]\nstate_dir = "state"\n[adapters]\nenabled = ["agy-print"]\n'
                f'agy_command = {json.dumps(agy.as_posix())}\n',
                encoding="utf-8",
            )
            with patch("mah.preflight.git_toplevel", return_value=(str(repo), None)):
                common = common_checks(repo, cfg)
                checked = adapter_checks(common.config, "agy-print", common.repo_root)
                full = preflight(repo, "agy-print", cfg)
            self.assertTrue(common.ok)
            self.assertTrue(checked.ok)
            self.assertTrue(full["ok"])
            self.assertEqual(full["repo_root"], common.repo_root)
            self.assertEqual(full["adapter_executable_found"], checked.executable_found)


class ApiRouteTests(unittest.TestCase):
    def setUp(self):
        self.env = RouteTests()
        self.env.setUp()
        self.addCleanup(self.env.doCleanups)
        text = self.env.cfg_path.read_text(encoding="utf-8").replace(
            "[adapters]\n", '[adapters]\nenabled = ["agy-print", "openai-api"]\n')
        self.env.cfg_path.write_text(text + '''
[api.providers.zstudio]
kind = "lmstudio"
base_url = "http://127.0.0.1:1234/v1"
[api.providers.astudio]
kind = "lmstudio"
base_url = "http://127.0.0.1:1235/v1"
[api.providers.ollama]
kind = "ollama"
base_url = "http://127.0.0.1:11434/v1"
''', encoding="utf-8")
        self.calls = []
        self.failed = set()
        self.ids = {"astudio": ["qwen:7b"], "zstudio": ["qwen:7b"], "ollama": ["other"]}

    def request(self, provider, method, path, **kwargs):
        from mah.adapters.api_transport import TransportResult
        self.calls.append((provider.name, method, path))
        failed = provider.name in self.failed
        return TransportResult(
            stage="connect" if failed else "done", termination="not_started" if failed else "exited",
            launch_error="request_not_sent" if failed else None, http_status=None if failed else 200,
            headers={}, body=json.dumps({"data": [{"id": mid} for mid in self.ids[provider.name]]}).encode(),
            response_too_large=False, redacted=False,
            error_detail={"errno": 10061, "winerror": 10061} if failed else None, wall_milliseconds=1,
        )

    def run_route(self, **kwargs):
        args = dict(task="review", level="standard", mode="bundle", controller="other",
                    repo_catalog_path=FIXTURES / "api-local.toml")
        args.update(kwargs)
        with patch("mah.adapters.api_transport.execute_request", side_effect=self.request):
            result = self.env._run_route(**args)
        self.assertIsNone(result["fallback"], result)
        return result

    def test_api_three_paths_expand_and_select_first_provider(self):
        result = self.run_route(verbose=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["recommended"]["model"], "astudio:qwen:7b")
        self.assertEqual(result["alternate"]["model"], "ollama:other")
        self.assertIsNone(result["recommended"]["billing_notice"])
        self.assertIsNone(result["alternate"]["billing_notice"])
        self.assertEqual(result["provider_selection"]["lmstudio"]["names"], ["astudio", "zstudio"])
        self.assertNotIn("zstudio", [c[0] for c in self.calls])
        for card in ("low", "high"):
            result = self.run_route(override="local-qwen", card_effort=card)
            self.assertEqual((result["recommended"]["model"], result["recommended"]["effort"]),
                             ("astudio:qwen:7b", "medium"))
            result = self.run_route(override="astudio:qwen:7b", adapter="openai-api", card_effort=card)
            self.assertEqual(result["recommended"]["effort"], "medium")
        # Explicit full IDs preserve the selected non-first provider.
        self.assertEqual(self.run_route(override="zstudio:qwen:7b", adapter="openai-api")
                         ["recommended"]["model"], "zstudio:qwen:7b")
        self.ids["astudio"].append("unclassified")
        result = self.run_route(override="astudio:unclassified", adapter="openai-api", card_effort="high")
        self.assertEqual((result["recommended"]["model"], result["recommended"]["effort"],
                          result["recommended"]["billing"]), ("astudio:unclassified", "medium", "local"))

    def test_api_provider_names_that_differ_only_by_case_are_rejected(self):
        from mah.config import ConfigError
        with self.env.cfg_path.open("a", encoding="utf-8") as cfg:
            cfg.write('[api.providers.ASTUDIO]\nkind = "lmstudio"\nbase_url = "http://127.0.0.1:9876/v1"\n')
        with self.assertRaisesRegex(ConfigError, "astudio、ASTUDIO"):
            load_config(self.env.cfg_path)

    def test_api_embedding_override_and_card_are_refused(self):
        from mah.ledger import LedgerError
        target = "astudio:text-embedding-nomic-embed-text-v1.5"
        self.ids["astudio"].append(target.split(":", 1)[1])
        for hint in (None, "openai-api"):
            result = self.run_route(override=target, adapter=hint)
            self.assertFalse(result["ok"], result)
            self.assertIsNone(result["recommended"])
            self.assertIn("embedding", result["reasons"][0])
        self.assertEqual(self.calls, [])
        ledger = GrantLedger(self.env.root / "embedding.sqlite3")
        with self.assertRaisesRegex(LedgerError, "embedding"):
            ledger.create_card(
                "embedding-card", repo_root=str(self.env.repo), task_key="test", trigger_ids=["T5"],
                prepare_mode="card", max_dispatches=1, ttl_minutes=10,
                allowed_templates=["review"],
                allowed_targets=[{"adapter": "openai-api", "model": target, "effort_max": "medium"}],
            )

    def test_api_embedding_catalog_candidate_is_never_recommended(self):
        catalog, _warnings = load_catalog(repo_path=FIXTURES / "api-local.toml")
        qwen = catalog.model_by_key("qwen")
        embedding = replace(qwen, routes=(replace(qwen.routes[0], id_template="text-embedding-nomic-embed-text-v1.5"),))
        catalog = replace(catalog, models=(embedding,))
        with patch("mah.route.load_catalog", return_value=(catalog, [])):
            result = self.run_route()
        self.assertFalse(result["ok"], result)
        self.assertIsNone(result["recommended"])
        self.assertEqual(self.calls, [])

    def test_api_override_provider_resolution_prefers_exact_and_rejects_ambiguous(self):
        original_checks = common_checks

        def add_conflicting_provider(*args):
            report = original_checks(*args)
            providers = report.config.values["api"]["providers"]
            providers["ASTUDIO"] = replace(providers["astudio"], name="ASTUDIO", port=9876,
                                          base_url="http://127.0.0.1:9876/v1")
            return report

        self.ids["ASTUDIO"] = ["qwen:7b"]
        self.ids["astudio"].append("new")
        with patch("mah.route.common_checks", side_effect=add_conflicting_provider):
            exact = self.run_route(override="astudio:qwen:7b", adapter="openai-api")
            self.assertEqual(exact["recommended"]["model"], "astudio:qwen:7b")
            self.assertEqual({name for name, _, _ in self.calls}, {"astudio"})
            ambiguous = self.run_route(override="AsTuDiO:qwen:7b", adapter="openai-api")
            self.assertFalse(ambiguous["card"])
        unique = self.run_route(override="AsTuDiO:new", adapter="openai-api")
        self.assertEqual(unique["recommended"]["model"], "astudio:new")

    def test_api_catalog_paths_require_preflight_to_confirm_exact_model(self):
        from mah.model_detect import ListResult

        def unknown(config, *, providers, **kwargs):
            return {name: ListResult("unknown", detail="models_request_failed") for name in providers}

        self.ids = {name: [] for name in self.ids}
        with patch.dict(registry.MODEL_LISTERS, {"openai-api": unknown}):
            for override in (None, "local-qwen", "astudio:qwen:7b", "astudio:unclassified"):
                with self.subTest(override=override):
                    args = {"override": override, "verbose": True}
                    if override and ":" in override:
                        args["adapter"] = "openai-api"
                    result = self.run_route(**args)
                    self.assertFalse(result["card"], result)
                    self.assertIn("/models 清單找不到模型", json.dumps(result, ensure_ascii=False))

    def test_api_refused_prefix_applies_to_provider_qualified_unclassified_override(self):
        local = self.env.cfg_path.parent / "models.local.toml"
        local.write_text("""
schema_version = 1

[[models]]
key = "blocked-family"
display = "Blocked"
family = "blocked"
status = "refused"
billing = "local"
routes = [{adapter = "openai-api", provider_kind = "lmstudio", prefix = "blocked-", quota = "local:lmstudio"}]
""", encoding="utf-8")
        self.ids["astudio"].append("blocked-model")
        self.ids["ollama"].append("blocked-model")
        for hint in (None, "openai-api"):
            for target in ("blocked-family", "ASTUDIO:blocked-model"):
                result = self.run_route(override=target, adapter=hint)
                self.assertFalse(result["card"], result)
                self.assertIn("不接受模型", result["reasons"][0])
        self.assertEqual(self.calls, [])
        allowed = self.run_route(override="ollama:blocked-model", adapter="openai-api")
        self.assertEqual(allowed["recommended"]["model"], "ollama:blocked-model")

    def test_disabled_api_warns_when_all_local_cell_candidates_are_disabled(self):
        local = self.env.cfg_path.parent / "models.local.toml"
        local.write_bytes((FIXTURES / "api-local.toml").read_bytes())
        self.env.cfg_path.write_text(self.env.cfg_path.read_text(encoding="utf-8").replace(
            'enabled = ["agy-print", "openai-api"]', 'enabled = ["agy-print"]'), encoding="utf-8")
        result = self.run_route(repo_catalog_path=None, controller="codex", verbose=True)
        self.assertFalse(result["card"])
        self.assertIn("本機目錄的候選都需要已停用的 Adapter", result["warnings"])
        self.assertEqual({item["reason"] for item in result["skipped"]}, {"adapter_disabled"})
        self.assertEqual(self.calls, [])

    def test_api_provider_failures_and_missing_are_isolated(self):
        self.failed.add("astudio")
        result = self.run_route(verbose=True)
        self.assertEqual(result["recommended"]["model"], "ollama:other")
        self.assertFalse(self.run_route(override="local-qwen")["card"])
        self.assertFalse(self.run_route(override="astudio:unclassified", adapter="openai-api")["card"])
        text = self.env.cfg_path.read_text(encoding="utf-8")
        self.env.cfg_path.write_text(text[:text.index("[api.providers.zstudio]")], encoding="utf-8")
        result = self.run_route(verbose=True)
        self.assertFalse(result["card"])
        self.assertTrue(any(s["reason"] == "provider_missing:lmstudio" for s in result["skipped"]))
        missing_alias = self.run_route(override="local-qwen", verbose=True)
        self.assertFalse(missing_alias["card"])
        self.assertTrue(any(s["reason"] == "provider_missing:lmstudio" for s in missing_alias["skipped"]))

    def test_api_single_provider_reasoning_effort_and_targeted_detection(self):
        text = self.env.cfg_path.read_text(encoding="utf-8")
        begin = text.index("[api.providers.zstudio]")
        end = text.index("[api.providers.astudio]")
        text = text[:begin] + text[end:]
        text = text.replace('[api.providers.astudio]\n', '[api.providers.astudio]\nreasoning_effort = true\n')
        self.env.cfg_path.write_text(text, encoding="utf-8")
        self.assertEqual(self.run_route()["recommended"]["model"], "astudio:qwen:7b")
        self.ids["astudio"].append("new")
        self.calls.clear()
        result = self.run_route(override="astudio:new", card_effort="high")
        self.assertEqual(result["recommended"]["effort"], "high")
        self.assertEqual({name for name, _method, _path in self.calls}, {"astudio"})
        # A full prefixed ID may be entered with case-insensitive catalog matching.
        self.assertEqual(self.run_route(override="ASTUDIO:QWEN:7B")["recommended"]["model"], "astudio:qwen:7b")

    def test_api_rule6_uses_runtime_billing_and_note(self):
        from mah.catalog import CellSpec, PickSpec, load_repo_catalog
        catalog = load_repo_catalog(FIXTURES / "api-local.toml")
        subscription = load_repo_catalog().model_by_key("gemini-4-neon")
        # Deliberately bypass parsing to distinguish runtime billing from catalog billing.
        # The parser independently rejects API subscription metadata.
        qwen = replace(catalog.models[0], billing="subscription")
        picks = (PickSpec("qwen", "medium"), PickSpec(subscription.key, "medium"))
        catalog = replace(catalog, models=(qwen, subscription), cells=(CellSpec("review", "standard", picks),), option3={})
        with patch("mah.route.load_catalog", return_value=(catalog, [])):
            result = self.run_route()
        self.assertEqual(result["recommended"]["adapter"], "agy-print")
        self.assertIsNone(result["recommended"]["billing_notice"])
        self.failed.clear()
        with patch("mah.route.load_catalog", return_value=(replace(catalog, cells=(
                CellSpec("review", "standard", (PickSpec("qwen", "medium"),)),)), [])):
            result = self.run_route()
        self.assertEqual(result["recommended"]["billing"], "local")
        self.assertEqual(result["note_data"]["kind"], "non_subscription")

    def test_api_route_secret_never_in_output_or_cache(self):
        import os
        secret = "sk-route-private-offline-123"
        text = self.env.cfg_path.read_text(encoding="utf-8").replace(
            '[api.providers.astudio]\n', '[api.providers.astudio]\napi_key_env = "TEST_ROUTE_KEY"\n')
        self.env.cfg_path.write_text(text, encoding="utf-8")
        self.ids["astudio"].append(secret)
        with patch.dict(os.environ, {"TEST_ROUTE_KEY": secret}):
            result = self.run_route(verbose=True)
        self.assertNotIn(secret, json.dumps(result))
        for path in self.env.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(secret.encode(), path.read_bytes())

    def test_api_effort_rejection_matches_prepare_invocation_rule(self):
        from mah.adapters.openai_api import OpenAIApiAdapter
        from mah.ledger import LedgerError
        cfg = load_config(self.env.cfg_path)
        provider = cfg.values["api"]["providers"]["astudio"]
        # prepare_invocation validates effort before reading task/bundle metadata.
        adapter = OpenAIApiAdapter.from_config(None, cfg)
        for effort in ("low", "high", "xhigh", "max", "ultra"):
            self.assertNotIn(effort, provider.allowed_efforts())
            result = self.run_route(override="astudio:unclassified", adapter="openai-api", effort=effort)
            self.assertFalse(result["card"], result)
            with self.assertRaises(LedgerError):
                adapter.prepare_invocation(run_id="test", repo_root=self.env.repo, template="review",
                                           model="astudio:unclassified", effort=effort, task=b"test",
                                           workspace=None, worktree_root=self.env.root, timeout_s=900, requirements={})

    def test_api_route_effort_is_accepted_by_prepare_invocation(self):
        from mah.adapters.openai_api import OpenAIApiAdapter
        from types import SimpleNamespace
        workspace = self.env.root / "worker"
        workspace.mkdir()
        manager = SimpleNamespace(_directory=lambda run_id: self.env.root / "state" / run_id,
                                  max_summary_chars=2000)
        for reasoning in (False, True):
            text = self.env.cfg_path.read_text(encoding="utf-8")
            if reasoning:
                self.env.cfg_path.write_text(text.replace('[api.providers.astudio]\n',
                    '[api.providers.astudio]\nreasoning_effort = true\n'), encoding="utf-8")
            self.ids["astudio"].append("new")
            recommendation = self.run_route(override="astudio:new", adapter="openai-api", card_effort="high")["recommended"]
            adapter = OpenAIApiAdapter.from_config(manager, load_config(self.env.cfg_path))
            # Bundle validation has its own tests; exercise the real effort gate and request builder here.
            with patch("mah.adapters.openai_api.bundle_manifest", return_value=({"version": 2}, "0" * 64)), \
                    patch.object(adapter, "_bundle_directory"):
                plan = adapter.prepare_invocation(run_id="api-" + "a" * 32, repo_root=self.env.repo,
                    template="review", model=recommendation["model"], effort=recommendation["effort"], task=b"test",
                    workspace=workspace, worktree_root=self.env.root, timeout_s=900, requirements={})
            body = json.loads(plan.request_bytes)
            self.assertEqual(body["model"], "new")
            self.assertEqual(body.get("reasoning_effort"), "high" if reasoning else None)

    def test_route_survives_os_level_cache_write_failure(self):
        real_open = os.open
        attempts = []

        def guarded(path, flags, mode=0o777, **kwargs):
            if Path(path).name.startswith("routing_cache.json."):
                attempts.append(Path(path).name)
                raise PermissionError(13, "sandbox denies the cache directory")
            return real_open(path, flags, mode, **kwargs)

        with patch("mah.atomic_io.os.open", side_effect=guarded):
            result = self.run_route()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["recommended"]["model"], "astudio:qwen:7b")
        self.assertLess(len(attempts), 20)

    def test_api_local_pools_never_query_quota(self):
        from mah.route import POOL_LABELS, _parallel_probe
        with patch("mah.route.get_quota_states", side_effect=AssertionError("local quota queried")):
            _parallel_probe(load_config(self.env.cfg_path), None, [], ["local:lmstudio", "local:ollama"],
                            repo_root=self.env.repo, refresh=False, now=self.env.now)
        self.assertTrue(self.run_route()["card"])
        self.assertEqual(POOL_LABELS["local:lmstudio"], "本機 LM Studio")
        self.assertEqual(POOL_LABELS["local:ollama"], "本機 Ollama")

    def test_local_api_cooldown_skips_only_affected_pool_without_live_quota(self):
        pool = "local:lmstudio"
        reset = self.env.now + timedelta(minutes=2)
        cooling = QuotaState(pool, "cooling", until=reset.isoformat())
        with patch("mah.quota.derive_worker_cooldowns", return_value={pool: cooling}):
            result = self.run_route()
            self.assertEqual(result["recommended"]["model"], "ollama:other")
            self.assertIsNone(result["alternate"])
            self.env.now = reset
            self.assertEqual(self.run_route()["recommended"]["model"], "astudio:qwen:7b")

    def test_api_runtime_billing_notice_and_mismatch_for_both_options(self):
        real_common = common_checks

        def fake_common(*args):
            report = real_common(*args)
            providers = report.config.values["api"]["providers"]
            for name, provider in list(providers.items()):
                providers[name] = replace(provider, local=False)
            return report

        with patch("mah.route.common_checks", side_effect=fake_common):
            result = self.run_route()
            alias = self.run_route(override="local-qwen")
            self.ids["astudio"].append("new")
            raw = self.run_route(override="astudio:new", adapter="openai-api")
        for candidate in (result["recommended"], result["alternate"], alias["recommended"], raw["recommended"]):
            self.assertEqual(candidate["billing"], "cloud_api")
            self.assertEqual(candidate["billing_notice"], f'會使用你的 API 額度計費（{candidate["model"].split(":")[0]}）')
        self.assertEqual(len(result["warnings"]), 2)

    def test_api_disabled_override_and_default_snapshot_bytes(self):
        self.env.cfg_path.write_text(self.env.cfg_path.read_text(encoding="utf-8").replace(
            'enabled = ["agy-print", "openai-api"]', 'enabled = ["agy-print"]'), encoding="utf-8")
        result = self.run_route(override="astudio:unclassified", adapter="openai-api")
        self.assertFalse(result["card"])
        self.assertTrue(any("未在本機設定啟用" in r for r in result["reasons"]))
        self.assertEqual(self.calls, [])
        # These snapshots originated on main 7b0f6c9 and track built-in catalog changes.
        baseline = json.loads((FIXTURES / "route-disabled-7b0f6c9.json").read_text(encoding="utf-8"))
        original = RouteTests()
        original.setUp()
        self.addCleanup(original.doCleanups)
        for case in baseline:
            with self.subTest(args=case["args"]):
                actual = original._run_route(**case["args"])
                with redirect_stdout(io.StringIO()) as output:
                    cli.output(actual)
                self.assertEqual(output.getvalue().encode("utf-8"), case["stdout"].encode("utf-8"))


class RouteTests(unittest.TestCase):
    def setUp(self):
        fixture = TemporaryDirectory(prefix="mah-route-")
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.tools = self.root / "tools"
        self.tools.mkdir()
        self.agy = self.tools / "agy.exe"
        self.codex = self.tools / "codex.exe"
        self.claude = self.tools / ("claude.exe" if os.name == "nt" else "claude")
        for exe in (self.agy, self.codex, self.claude):
            exe.write_bytes(b"fake" if os.name == "nt" else b"\x7fELF")
            exe.chmod(0o755)
        self.cfg_path = self.root / "harness.local.toml"
        self.cfg_path.write_text(
            '[paths]\nstate_dir = "state"\n[adapters]\n'
            f'agy_command = "{self.agy.as_posix()}"\n'
            f'codex_command = "{self.codex.as_posix()}"\n'
            f'claude_command = "{self.claude.as_posix()}"\n',
            encoding="utf-8",
        )
        self.now = datetime(2026, 11, 19, 8, 0, 0, tzinfo=UTC)

    def _all_ok_env(self, *, quota_overrides=None, agy_ids=None, claude_login=None, codex_login=None):
        """Context helper mocking git, logins, detection, and quota with zero real CLI calls."""
        default_quotas = {
            "agy:gemini": QuotaState(pool="agy:gemini", state="unknown", source="none"),
            "agy:claude": QuotaState(pool="agy:claude", state="unknown", source="none"),
            "claude": QuotaState(pool="claude", state="ok", source="claude_usage", fetched_at=self.now.isoformat()),
            "chatgpt": QuotaState(pool="chatgpt", state="ok", source="app_server", fetched_at=self.now.isoformat()),
        }
        if quota_overrides:
            default_quotas.update(quota_overrides)

        def fake_run(argv, **kwargs):
            if argv[1:] == ["models"]:
                if agy_ids is not None:
                    lines = "\n".join(f"{mid}\t{mid}" for mid in agy_ids).encode("utf-8")
                    return _completed(0, stdout=lines)
                return _completed(0, stdout=AGY_FIXTURE)
            if argv[1:] == ["debug", "models"]:
                return _completed(0, stdout=CODEX_FIXTURE)
            raise AssertionError(f"unexpected subprocess.run: {argv}")

        def fake_quotas(config, catalog=None, pools=None, **kwargs):
            requested = pools if pools is not None else list(default_quotas)
            return {p: default_quotas.get(p, QuotaState(pool=p, state="unknown")) for p in requested}, []

        def fake_login(adapter, exe, **kwargs):
            if adapter == "claude-print" and claude_login is not None:
                return list(claude_login)
            if adapter == "codex-exec" and codex_login is not None:
                return list(codex_login)
            return []

        return (
            patch("mah.preflight.git_toplevel", return_value=(str(self.repo), None)),
            patch("mah.preflight.login_reasons", side_effect=fake_login),
            patch("mah.preflight.codex_login_reasons", return_value=list(codex_login or [])),
            patch("mah.model_detect.subprocess.run", side_effect=fake_run),
            patch("mah.route.get_quota_states", side_effect=fake_quotas),
        )

    def _run_route(self, *, quota_overrides=None, agy_ids=None, claude_login=None, codex_login=None, **kwargs):
        patches = self._all_ok_env(
            quota_overrides=quota_overrides, agy_ids=agy_ids, claude_login=claude_login, codex_login=codex_login,
        )
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            return route(self.repo, config_path=self.cfg_path, now=self.now, **kwargs)

    def _run_defaults_fallback(self, kind, *, catalog=None, **kwargs):
        if catalog is None:
            catalog, _warnings = load_catalog()
        if kind == "no_catalog":
            catalog = None
        elif kind == "missing_cell":
            catalog = replace(catalog, cells=())
        error = RuntimeError("boom after catalog load") if kind == "exception" else None
        with (patch("mah.route.load_catalog", return_value=(catalog, [])),
              patch("mah.route.cached_cli_version_warnings", return_value=[], side_effect=error)):
            result = self._run_route(task="review", level="standard", mode="bundle", **kwargs)
        self.assertEqual(result["fallback"], "defaults")
        if kind == "missing_cell":
            self.assertIn("目錄缺少 review.standard 規則，已退回預設", result["warnings"])
        elif kind == "exception":
            self.assertTrue(any("RuntimeError: boom after catalog load" in w for w in result["warnings"]))
        return result

    def test_controller_models_match_family_routes(self):
        for family, value in (("gemini", "gemini-4-neon-medium"), ("claude", "sonnet"),
                              ("claude", "claude-sonnet-5-5-medium"), ("gpt", "gpt-6.2-sol")):
            for override in (None, "sonnet"):
                with self.subTest(value=value, override=override):
                    options = dict(task="review", level="standard", mode="worktree", override=override)
                    expected = self._run_route(controller=family, **options)
                    self.assertEqual(self._run_route(controller=value, **options), expected)

    def test_unknown_controller_never_falls_back_or_probes(self):
        with (patch("mah.route._legacy_defaults") as defaults, patch("mah.route._parallel_probe") as probe):
            for path in (None, self.root / "missing.toml"):
                for value in ("invalid", "gpt-typo") if path is None else ("gpt-6.2-sol",):
                    result = self._run_route(task="review", level="standard", mode="bundle",
                                             controller=value, repo_catalog_path=path)
                    self.assertFalse(result["ok"])
                    self.assertIsNone(result["recommended"])
                    self.assertIn("無法判斷主控家族", result["reasons"][0])
            defaults.assert_not_called()
            probe.assert_not_called()

    def test_golden_table_every_row(self):
        # Spec §2.5 golden table (all controller × task × level × mode rows).
        cases = [
            # (controller, task, level, mode, expected_opt2_display, expected_opt2_adapter, expected_opt3_display)
            ("codex", "review", "standard", "bundle", "gemini-4-neon-medium · medium", "agy-print",
             "gemini-4-hydrogen-low · low"),
            ("codex", "review", "standard", "worktree", "sonnet · medium", "claude-print", "sonnet · low"),
            ("codex", "review", "deep", "bundle", "gemini-4-neon-high · high", "agy-print",
             "gemini-4-hydrogen-low · low"),
            ("codex", "review", "deep", "worktree", "opus · high", "claude-print", "sonnet · low"),
            ("codex", "second_opinion", "deep", "bundle", "gemini-4-neon-high · high", "agy-print",
             "gemini-4-hydrogen-low · low"),
            ("codex", "second_opinion", "deep", "worktree", "opus · high", "claude-print", "sonnet · low"),
            ("codex", "research", "light", "bundle", "gemini-4-hydrogen-low · low", "agy-print",
             "gemini-4-neon-high · high"),
            ("codex", "review", "light", "worktree", "sonnet · low", "claude-print", None),
            ("codex", "research", "standard", "bundle", "gemini-4-hydrogen-medium · medium", "agy-print",
             "gemini-4-neon-high · high"),
            ("claude", "review", "standard", "bundle", "gpt-6.2-sol · medium", "codex-exec",
             "gemini-4-neon-high · high"),
            ("claude", "second_opinion", "deep", "bundle", "gpt-6.2-sol · high", "codex-exec",
             "gemini-4-neon-high · high"),
            ("claude", "review", "standard", "worktree", None, None, None),
            ("claude", "second_opinion", "deep", "worktree", None, None, None),
            ("claude", "research", "light", "bundle", "gemini-4-hydrogen-low · low", "agy-print",
             "gemini-4-neon-high · high"),
            ("claude", "review", "light", "bundle", "gemini-4-hydrogen-low · low", "agy-print",
             "gemini-4-neon-high · high"),
        ]
        for controller, task, level, mode, exp2, exp_adapter, exp3 in cases:
            with self.subTest(controller=controller, task=task, level=level, mode=mode):
                res = self._run_route(task=task, level=level, mode=mode, controller=controller)
                self.assertEqual((res["ok"], res["card"]), (exp2 is not None,) * 2, res)
                self.assertEqual((res["recommended"] or {}).get("display"), exp2)
                self.assertEqual((res["recommended"] or {}).get("adapter"), exp_adapter)
                self.assertEqual((res["alternate"] or {}).get("display"), exp3)
                self.assertIsNone(res["note"])

    def test_no_candidates_suggests_available_mode_without_switching(self):
        result = self._run_route(task="research", level="light", mode="worktree", controller="claude")
        self.assertFalse(result["ok"])
        self.assertFalse(result["card"])
        self.assertIsNone(result["recommended"])
        self.assertIsNone(result["alternate"])
        self.assertIn("mode=worktree", result["reasons"][0])
        self.assertEqual(result["reasons"][1],
                         "改用 --mode bundle 可用 agy-print（gemini-4-hydrogen-low · low）")

    def test_mode_hint_requires_available_models_login_and_quota(self):
        args = dict(task="research", level="light", mode="worktree", controller="claude")
        until = (self.now + timedelta(hours=1)).isoformat()
        exhausted = {pool: QuotaState(pool=pool, state="exhausted",
                                      windows=(QuotaWindow("weekly", 100, until),))
                     for pool in ("agy:gemini", "chatgpt")}
        for env in (
            dict(agy_ids=["unrelated-model"], codex_login=["not logged in"]),
            dict(agy_ids=["unrelated-model"], quota_overrides=exhausted),
            dict(quota_overrides=exhausted),
        ):
            with self.subTest(env=env):
                result = self._run_route(**args, **env)
                self.assertFalse(result["ok"])
                self.assertFalse(any("改用 --mode" in reason for reason in result["reasons"]), result)

    def test_no_mode_hint_when_only_same_family_or_disabled_workers_exist(self):
        with self.cfg_path.open("a", encoding="utf-8") as config:
            config.write('\nenabled = ["claude-print"]\n')
        result = self._run_route(task="research", level="light", mode="worktree", controller="claude")
        self.assertFalse(result["ok"])
        self.assertEqual(len(result["reasons"]), 1)

    def test_mode_hint_probe_failure_preserves_original_result(self):
        with patch("mah.route._parallel_probe", side_effect=RuntimeError("probe failed")):
            result = self._run_route(task="research", level="light", mode="worktree", controller="claude")
        self.assertFalse(result["ok"])
        self.assertIsNone(result["fallback"])
        self.assertIsNone(result["recommended"])
        self.assertEqual(len(result["reasons"]), 1)
        self.assertIn("mode=worktree", result["reasons"][0])

    def test_worktree_route_excludes_agy_for_gemini_and_claude_models(self):
        args = dict(task="review", level="deep", controller="other", verbose=True)
        worktree = self._run_route(mode="worktree", **args)
        self.assertEqual(worktree["recommended"]["adapter"], "claude-print")
        self.assertNotEqual((worktree["alternate"] or {}).get("adapter"), "agy-print")
        self.assertNotIn("agy-print", worktree["detection"])
        for family in ("gemini-4-neon", "claude-opus"):
            with self.subTest(family=family):
                manual = self._run_route(mode="worktree", override=family, adapter="agy-print", **args)
                self.assertFalse(manual["card"], manual)
                self.assertIn("agy-print 不支援 worktree 模式", manual["reasons"])
                bundle = self._run_route(mode="bundle", override=family, adapter="agy-print", **args)
                self.assertTrue(bundle["card"], bundle)
                self.assertEqual(bundle["recommended"]["adapter"], "agy-print")
        unknown = self._run_route(mode="worktree", override="new-model", **args)
        self.assertNotIn("agy-print", {option["adapter"] for option in unknown["choices"]})

    def test_rule1_never_recommends_same_family_and_other_allows_all(self):
        for controller, forbidden in (("gpt", "gpt"), ("claude", "claude"), ("gemini", "gemini")):
            for task in ("review", "second_opinion", "research"):
                for level in ("light", "standard", "deep"):
                    for mode in ("bundle", "worktree"):
                        res = self._run_route(task=task, level=level, mode=mode, controller=controller)
                        if mode == "worktree" and controller == "claude":
                            self.assertFalse(res["card"])
                            self.assertIsNone(res["recommended"])
                            continue
                        self.assertTrue(res["ok"])
                        self.assertNotEqual(res["recommended"]["family"], forbidden)
                        if res["alternate"]:
                            self.assertFalse(res["alternate"]["model"].startswith(forbidden))
        other = self._run_route(task="review", level="standard", mode="bundle", controller="other", verbose=True)
        self.assertEqual(other["recommended"]["model"], "gpt-6.2-sol")
        self.assertFalse(any(item["reason"].startswith("same_family:") for item in other["skipped"]))

    def test_codex_is_an_alias_for_gpt(self):
        args = dict(task="review", level="standard", mode="bundle", refresh=True, verbose=True)
        settings = self.cfg_path.read_text(encoding="utf-8")
        for config in ('["agy-print", "codex-exec", "claude-print"]', '["codex-exec"]'):
            with self.subTest(enabled_adapters=config):
                self.cfg_path.write_text(f"{settings}enabled = {config}\n", encoding="utf-8")
                self.assertEqual(
                    self._run_route(controller="gpt", **args),
                    self._run_route(controller="codex", **args),
                )

    def test_quota_reroute_appendix_c_d7_save_alternates(self):
        until = (self.now + timedelta(hours=59, minutes=5, seconds=41)).isoformat(timespec="seconds")
        cooling = {"agy:gemini": QuotaState(pool="agy:gemini", state="cooling", until=until, source="agy_429")}

        # Codex T2 Review + Gemini cooling -> Sonnet medium + option3 Sonnet low (Appendix C D7!).
        codex_res = self._run_route(task="review", level="standard", mode="bundle", controller="codex",
                                    quota_overrides=cooling)
        self.assertTrue(codex_res["ok"] and codex_res["card"])
        self.assertEqual(codex_res["recommended"]["adapter"], "claude-print")
        self.assertEqual(codex_res["recommended"]["display"], "sonnet · medium")
        self.assertIsNotNone(codex_res["alternate"])
        self.assertEqual(codex_res["alternate"]["display"], "sonnet · low")
        self.assertEqual(codex_res["alternate"]["purpose"], "save")
        self.assertIn("Gemini 額度冷卻中", codex_res["note"])
        self.assertIn("59 小時", codex_res["note"])
        self.assertEqual(codex_res["note_data"]["kind"], "rerouted")
        self.assertEqual(codex_res["note_data"]["pool"], "agy:gemini")

        # Claude T2 Review (bundle) + Gemini cooling -> 6.2 Sol medium + option3 gpt-6-luna low (Appendix C D7!).
        claude_res = self._run_route(task="review", level="standard", mode="bundle", controller="claude",
                                     quota_overrides=cooling)
        self.assertEqual(claude_res["recommended"]["display"], "gpt-6.2-sol · medium")
        self.assertIsNotNone(claude_res["alternate"])
        self.assertEqual(claude_res["alternate"]["display"], "gpt-6-luna · low")
        self.assertEqual(claude_res["alternate"]["purpose"], "save")

    def test_quota_tight_reroutes_and_all_tight_keeps_first_with_stale_note(self):
        future = (self.now + timedelta(hours=3)).isoformat(timespec="seconds")
        tight_gemini = QuotaState(
            pool="agy:gemini", state="tight", source="agy_429",
            windows=(QuotaWindow("weekly", 93, future),), stale=True, age_seconds=7200,
        )
        tight_claude = QuotaState(
            pool="claude", state="tight", source="claude_usage",
            windows=(QuotaWindow("weekly", 95, future),),
        )
        tight_agy_claude = QuotaState(
            pool="agy:claude", state="tight", source="agy_429",
            windows=(QuotaWindow("weekly", 92, future),),
        )
        # First tight (Gemini), second ok (Claude) -> reroutes to Claude with note mentioning stale data time.
        rerouted = self._run_route(
            task="review", level="standard", mode="bundle", controller="codex",
            quota_overrides={"agy:gemini": tight_gemini},
        )
        self.assertEqual(rerouted["recommended"]["display"], "sonnet · medium")
        self.assertIn("2 小時前的資料", rerouted["note"])
        self.assertEqual(rerouted["note_data"]["kind"], "rerouted")

        # All available pools tight -> picks first (Gemini Neon) and emits tight note.
        all_tight = self._run_route(
            task="review", level="standard", mode="bundle", controller="codex",
            quota_overrides={"agy:gemini": tight_gemini, "claude": tight_claude, "agy:claude": tight_agy_claude},
        )
        self.assertEqual(all_tight["recommended"]["display"], "gemini-4-neon-medium · medium")
        self.assertIn("仍建議", all_tight["note"])
        self.assertEqual(all_tight["note_data"]["kind"], "tight")

    def test_all_excluded_by_quota_returns_ok_true_card_false(self):
        until = (self.now + timedelta(hours=4)).isoformat(timespec="seconds")
        all_out = {
            "agy:gemini": QuotaState(pool="agy:gemini", state="cooling", until=until, source="agy_429"),
            "agy:claude": QuotaState(pool="agy:claude", state="cooling", until=until, source="agy_429"),
            "claude": QuotaState(pool="claude", state="exhausted", until=until, source="claude_usage",
                                 windows=(QuotaWindow("weekly", 100, until),)),
        }
        res = self._run_route(task="review", level="standard", mode="bundle", controller="codex",
                              quota_overrides=all_out)
        self.assertTrue(res["ok"])
        self.assertFalse(res["card"])
        self.assertIsNone(res["recommended"])
        self.assertTrue(res["reasons"] and "冷卻或額度已用完" in res["reasons"][0])

    def test_unknown_quota_identical_to_ok(self):
        ok_res = self._run_route(task="review", level="standard", mode="bundle", controller="codex")
        all_unknown = {
            p: QuotaState(pool=p, state="unknown", source="none")
            for p in ("agy:gemini", "agy:claude", "claude", "chatgpt")
        }
        unk_res = self._run_route(task="review", level="standard", mode="bundle", controller="codex",
                                  quota_overrides=all_unknown)
        self.assertEqual(ok_res, unk_res)

    def test_detection_failure_fail_open_and_missing_model_no_note(self):
        # agy detection failure (timeout) -> fail-open, identical to all available.
        with (patch("mah.preflight.git_toplevel", return_value=(str(self.repo), None)),
              patch("mah.preflight.login_reasons", return_value=[]),
              patch("mah.preflight.codex_login_reasons", return_value=[]),
              patch("mah.model_detect.subprocess.run", side_effect=subprocess.TimeoutExpired(["agy"], 10)),
              patch("mah.route.get_quota_states", return_value=({}, []))):
            fail_open = route(self.repo, task="review", level="standard", mode="bundle",
                              controller="codex", config_path=self.cfg_path, now=self.now)
        self.assertEqual(fail_open["recommended"]["display"], "gemini-4-neon-medium · medium")
        self.assertIsNone(fail_open["note"])

        # Detection succeeds but account lacks gemini-4-neon -> falls back to sonnet with NO note.
        no_neon = self._run_route(
            task="review", level="standard", mode="bundle", controller="codex",
            agy_ids=["gemini-3.8-flash-low", "claude-sonnet-5-5-medium"], verbose=True,
        )
        self.assertEqual(no_neon["recommended"]["display"], "sonnet · medium")
        self.assertIsNone(no_neon["note"])
        self.assertTrue(any(s["reason"] == "not_in_account_models" for s in no_neon["skipped"]))

    def test_claude_route_order_falls_back_to_agy_when_claude_print_login_fails(self):
        until = (self.now + timedelta(hours=5)).isoformat(timespec="seconds")
        res = self._run_route(
            task="review", level="standard", mode="bundle", controller="codex",
            quota_overrides={"agy:gemini": QuotaState(pool="agy:gemini", state="cooling", until=until, source="agy_429")},
            claude_login=["Claude CLI 尚未登入"],
        )
        self.assertTrue(res["ok"] and res["card"])
        self.assertEqual(res["recommended"]["adapter"], "agy-print")
        self.assertEqual(res["recommended"]["model"], "claude-sonnet-5-5-medium")

    def test_max_effort_high_never_recommends_xhigh(self):
        local = self.root / "models.local.toml"
        local.write_text("""
schema_version = 1
[[cells]]
task = "review"
level = "deep"
picks = [
  { model = "gemini-4-neon", effort = "xhigh" },
  { model = "gemini-4-neon", effort = "high" },
]
""", encoding="utf-8")
        res = self._run_route(task="review", level="deep", mode="bundle", controller="codex")
        self.assertEqual(res["recommended"]["effort"], "high")
        self.assertEqual(res["recommended"]["model"], "gemini-4-neon-high")

    def test_manual_override_cases(self):
        # Alias 4argon -> gemini-4-argon-high (uses alias_effort=high over card_effort=medium).
        argon = self._run_route(task="review", level="standard", mode="bundle", controller="codex",
                                override="4argon", card_effort="medium")
        self.assertTrue(argon["ok"] and argon["resolved"])
        self.assertEqual(argon["recommended"]["model"], "gemini-4-argon-high")
        self.assertEqual(argon["recommended"]["effort"], "high")

        # Bare effort override (--override high) keeps cell top model with high effort.
        bare = self._run_route(task="review", level="standard", mode="bundle", controller="codex",
                               override="high")
        self.assertTrue(bare["ok"] and bare["resolved"])
        self.assertEqual(bare["recommended"]["model"], "gemini-4-neon-high")
        self.assertEqual(bare["recommended"]["effort"], "high")

        # Unclassified but detected (gpt-oss-120b-medium on agy-print).
        unclassified = self._run_route(task="research", level="light", mode="bundle", controller="codex",
                                       override="gpt-oss-120b-medium")
        self.assertTrue(unclassified["ok"] and unclassified["resolved"])
        self.assertEqual(unclassified["recommended"]["adapter"], "agy-print")
        self.assertEqual(unclassified["recommended"]["status"], "unclassified")

        # Completely unknown ID with --adapter allowed; without --adapter returns resolved=False.
        with_adapter = self._run_route(task="review", level="standard", mode="bundle", controller="codex",
                                       override="brand-new-99", adapter="codex-exec", effort="medium")
        self.assertTrue(with_adapter["ok"] and with_adapter["resolved"])
        self.assertEqual(with_adapter["recommended"]["model"], "brand-new-99")
        self.assertEqual(with_adapter["recommended"]["status"], "unclassified")

        no_adapter = self._run_route(task="review", level="standard", mode="bundle", controller="codex",
                                     override="brand-new-99")
        self.assertTrue(no_adapter["ok"])
        self.assertFalse(no_adapter["resolved"])
        self.assertTrue(no_adapter["choices"])

        # Ambiguous token ("sol" matches multiple GPT Sol models) -> resolved=False + choices.
        ambig = self._run_route(task="review", level="standard", mode="bundle", controller="codex",
                                override="sol")
        self.assertTrue(ambig["ok"])
        self.assertFalse(ambig["resolved"])
        self.assertGreaterEqual(len(ambig["choices"]), 2)

        # Orchestrator refused with exact registry message.
        orch = self._run_route(task="review", level="standard", mode="bundle", controller="codex",
                               override="gemini-pro-orchestrator-neon")
        self.assertFalse(orch["ok"])
        self.assertEqual(orch["reasons"], [registry.refused_model_reason("agy-print", "gemini-pro-orchestrator-neon")])

        # Same-family manual override allowed (Codex controller manually requesting terra) + cooling only warns.
        until = (self.now + timedelta(hours=3)).isoformat(timespec="seconds")
        same_fam = self._run_route(
            task="review", level="standard", mode="bundle", controller="codex",
            override="terra", card_effort="medium",
            quota_overrides={"chatgpt": QuotaState(pool="chatgpt", state="exhausted", until=until,
                                                   source="app_server", ordinary_usage_allowed=False)},
        )
        self.assertTrue(same_fam["ok"] and same_fam["card"])
        self.assertEqual(same_fam["recommended"]["model"], "gpt-6.1-terra")
        self.assertIn("你指定的 gpt-6.1-terra", same_fam["note"])
        # Terra is no longer the default but stays selectable, never refused.
        self.assertEqual(same_fam["recommended"]["status"], "selectable")
        self.assertIsNone(registry.refused_model_reason("codex-exec", "gpt-6.1-terra"))

    def test_only_needed_adapters_and_quota_pools_are_queried(self):
        seen_detect = []
        seen_pools = []

        def fake_detect(config, adapters, **kwargs):
            seen_detect.extend(adapters)
            return {a: DetectionRecord(adapter=a, status="unknown", source="none") for a in adapters}

        def fake_quotas(config, catalog=None, pools=None, **kwargs):
            seen_pools.extend(pools or ())
            return {p: QuotaState(pool=p, state="unknown") for p in (pools or ())}, []

        with (patch("mah.preflight.git_toplevel", return_value=(str(self.repo), None)),
              patch("mah.preflight.login_reasons", return_value=[]),
              patch("mah.preflight.codex_login_reasons", return_value=[]),
              patch("mah.route.detect_adapters", side_effect=fake_detect),
              patch("mah.route.get_quota_states", side_effect=fake_quotas)):
            # Codex controller T2 must NOT query codex-exec or chatgpt pool.
            route(self.repo, task="review", level="standard", mode="bundle", controller="codex",
                  config_path=self.cfg_path, now=self.now)
            self.assertNotIn("codex-exec", seen_detect)
            self.assertNotIn("chatgpt", seen_pools)

            seen_detect.clear()
            seen_pools.clear()
            # Claude controller T2 must NOT query claude-print or claude pool.
            route(self.repo, task="review", level="standard", mode="bundle", controller="claude",
                  config_path=self.cfg_path, now=self.now)
            self.assertNotIn("claude-print", seen_detect)
            self.assertNotIn("claude", seen_pools)

    def test_catalog_load_failure_and_unexpected_exception_fall_back_to_defaults(self):
        bad_repo = self.root / "bad_catalog.toml"
        bad_repo.write_text('schema_version = 999\nupdated = "2026-11-19"\n', encoding="utf-8")
        res = self._run_route(task="review", level="standard", mode="bundle", controller="codex",
                              repo_catalog_path=bad_repo)
        self.assertTrue(res["ok"] and res["card"])
        self.assertEqual(res["fallback"], "defaults")
        self.assertEqual(res["recommended"]["adapter"], "agy-print")
        self.assertEqual(res["recommended"]["model"], "gemini-4-hydrogen-low")
        self.assertEqual(res["recommended"]["family"], "gemini")
        self.assertIsNone(res["alternate"])

        with (patch("mah.preflight.git_toplevel", return_value=(str(self.repo), None)),
              patch("mah.preflight.login_reasons", return_value=[]),
              patch("mah.route.load_catalog", side_effect=RuntimeError("boom"))):
            crashed = route(self.repo, task="review", level="standard", mode="bundle",
                            controller="codex", config_path=self.cfg_path, now=self.now)
        self.assertTrue(crashed["ok"] and crashed["card"])
        self.assertEqual(crashed["fallback"], "defaults")
        self.assertEqual(crashed["recommended"]["family"], "gemini")
        self.assertTrue(crashed["warnings"])

    def test_defaults_fallback_excludes_same_family_and_other_allows_it(self):
        for kind in ("no_catalog", "missing_cell", "exception"):
            for controller in ("gemini", "other"):
                with self.subTest(fallback=kind, controller=controller):
                    res = self._run_defaults_fallback(kind, controller=controller)
                    if controller == "gemini":
                        self.assertFalse(res["ok"])
                        self.assertFalse(res["card"])
                        self.assertIsNone(res["recommended"])
                        self.assertEqual(res["reasons"], [
                            "本機預設 gemini-4-hydrogen-low 與主控同家族，不推薦",
                        ])
                    else:
                        self.assertTrue(res["ok"] and res["card"])
                        self.assertEqual(res["reasons"], [])
                        self.assertEqual(res["recommended"]["family"], "gemini")

    def test_defaults_fallback_allows_different_family(self):
        with self.cfg_path.open("a", encoding="utf-8") as settings:
            settings.write('\n[defaults.review]\nadapter = "claude-print"\nmodel = "sonnet"\neffort = "low"\n')
        for kind in ("no_catalog", "missing_cell", "exception"):
            with self.subTest(fallback=kind):
                res = self._run_defaults_fallback(kind, controller="gemini")
                self.assertTrue(res["ok"] and res["card"])
                self.assertEqual(res["recommended"]["model"], "sonnet")
                self.assertEqual(res["recommended"]["family"], "claude")

    def test_defaults_fallback_unknown_family_warns_unless_controller_is_other(self):
        with self.cfg_path.open("a", encoding="utf-8") as settings:
            settings.write('\n[defaults.review]\nadapter = "agy-print"\nmodel = "brand-new-99"\neffort = "low"\n')
        warning = "無法確認本機預設模型的家族，未套用同家族排除"
        for kind in ("no_catalog", "missing_cell", "exception"):
            for controller in ("gemini", "other"):
                with self.subTest(fallback=kind, controller=controller):
                    res = self._run_defaults_fallback(kind, controller=controller)
                    self.assertTrue(res["ok"] and res["card"])
                    self.assertEqual(res["recommended"]["model"], "brand-new-99")
                    self.assertIsNone(res["recommended"]["family"])
                    if controller == "other":
                        self.assertNotIn(warning, res["warnings"])
                    else:
                        self.assertIn(warning, res["warnings"])

    def test_defaults_fallback_uses_catalog_family_even_after_unexpected_exception(self):
        catalog, _warnings = load_catalog()
        catalog = replace(catalog, models=tuple(
            replace(model, family="claude") if model.key == "gemini-4-hydrogen" else model
            for model in catalog.models
        ))
        for kind in ("missing_cell", "exception"):
            for controller in ("gemini", "claude"):
                with self.subTest(fallback=kind, controller=controller):
                    res = self._run_defaults_fallback(kind, catalog=catalog, controller=controller)
                    if controller == "gemini":
                        self.assertTrue(res["ok"] and res["card"])
                        self.assertEqual(res["recommended"]["family"], "claude")
                    else:
                        self.assertFalse(res["ok"])
                        self.assertFalse(res["card"])
                        self.assertIn("與主控同家族，不推薦", res["reasons"][0])

    def test_defaults_fallback_excludes_same_family_when_catalog_loading_raises(self):
        with patch("mah.route.load_catalog", side_effect=RuntimeError("boom")):
            res = self._run_route(task="review", level="standard", mode="bundle", controller="gemini")
        self.assertFalse(res["ok"])
        self.assertFalse(res["card"])
        self.assertEqual(res["fallback"], "defaults")
        self.assertEqual(res["reasons"], ["本機預設 gemini-4-hydrogen-low 與主控同家族，不推薦"])

    def test_defaults_fallback_handles_catalog_lookup_failure_after_routing_error(self):
        catalog, _warnings = load_catalog()
        with (patch("mah.route.load_catalog", return_value=(catalog, [])),
              patch("mah.route.cached_cli_version_warnings", return_value=[]),
              patch("mah.route._route_normal", side_effect=RuntimeError("routing failed")) as normal,
              patch.object(type(catalog), "classify_adapter_id",
                           side_effect=RuntimeError("catalog lookup failed")) as classify):
            res = self._run_route(task="review", level="standard", mode="bundle", controller="gemini")
        normal.assert_called_once()
        classify.assert_called_once_with("agy-print", "gemini-4-hydrogen-low")
        self.assertFalse(res["ok"])
        self.assertFalse(res["card"])
        self.assertIsNone(res["recommended"])
        self.assertEqual(res["fallback"], "defaults")
        self.assertEqual(res["reasons"], ["本機預設 gemini-4-hydrogen-low 與主控同家族，不推薦"])
        self.assertTrue(any("RuntimeError: routing failed" in w for w in res["warnings"]))

    def test_default_family_adapter_rules_do_not_guess_for_other_adapters(self):
        cases = [
            ("claude-print", "brand-new-99", "claude"),
            ("codex-exec", "brand-new-99", "gpt"),
            ("agy-print", "gemini-future-low", "gemini"),
            ("agy-print", "claude-future-medium", "claude"),
            ("agy-print", "sonnet", "claude"),
            ("agy-print", "opus-future", "claude"),
            ("agy-print", "gpt-future", "gpt"),
            ("agy-print", "Gemini-Future", "gemini"),
            ("agy-print", "brand-new-99", None),
            ("openai-api", "gpt-future", None),
            ("custom-adapter", "claude-future", None),
        ]
        for adapter, model_id, expected in cases:
            with self.subTest(adapter=adapter, model=model_id):
                self.assertEqual(_default_family(None, adapter, model_id), expected)

    def test_default_family_uses_catalog_keys_and_aliases_before_adapter_rules(self):
        catalog, _warnings = load_catalog()
        for model_id in ("gemini-4-neon", "4neon"):
            with self.subTest(model=model_id):
                self.assertEqual(_default_family(catalog, "claude-print", model_id), "gemini")

    def test_invalid_controller_raises_before_checks_or_defaults_fallback(self):
        with (patch("mah.route.common_checks") as checks,
              patch("mah.route._legacy_defaults") as defaults):
            for controller in ("invalid id", "", None, "gpt\t"):
                with self.subTest(controller=controller), self.assertRaisesRegex(ValueError, "controller"):
                    route(self.repo, task="review", level="standard", mode="bundle", controller=controller)
            checks.assert_not_called()
            defaults.assert_not_called()

    def test_cli_mah_route_compact_output_under_2kb_exit_codes_and_never_writes_ledger(self):
        cfg = load_config(self.cfg_path)
        cfg.database.parent.mkdir(parents=True, exist_ok=True)
        GrantLedger(cfg.database)
        before_hash = sha256(cfg.database.read_bytes()).hexdigest()

        patches = self._all_ok_env()
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = cli.main([
                    "route", "--repo", str(self.repo), "--task", "review", "--level", "standard",
                    "--mode", "bundle", "--controller", "codex", "--config", str(self.cfg_path),
                ])
            self.assertEqual(code, 0, stderr.getvalue())
            raw = stdout.getvalue()
            self.assertLessEqual(len(raw.encode("utf-8")), 2048)
            payload = json.loads(raw)
            self.assertEqual(payload["recommended"]["display"], "gemini-4-neon-medium · medium")

            # Refused override exits with code 30.
            out_err = io.StringIO()
            with redirect_stdout(out_err), redirect_stderr(io.StringIO()):
                bad_code = cli.main([
                    "--config", str(self.cfg_path), "route", "--repo", str(self.repo),
                    "--task", "review", "--level", "standard", "--mode", "bundle",
                    "--controller", "codex", "--override", "gemini-pro-orchestrator-neon",
                ])
            self.assertEqual(bad_code, 30)
            self.assertFalse(json.loads(out_err.getvalue())["ok"])

            no_candidates = io.StringIO()
            with redirect_stdout(no_candidates), redirect_stderr(io.StringIO()):
                code = cli.main([
                    "--config", str(self.cfg_path), "route", "--repo", str(self.repo),
                    "--task", "research", "--level", "light", "--mode", "worktree", "--controller", "claude",
                ])
            payload = json.loads(no_candidates.getvalue())
            self.assertEqual(code, 30)
            self.assertFalse(payload["ok"])
            self.assertIsNone(payload["recommended"])
            self.assertIn("改用 --mode bundle 可用 agy-print", payload["reasons"][1])

        after_hash = sha256(cfg.database.read_bytes()).hexdigest()
        self.assertEqual(before_hash, after_hash)


if __name__ == "__main__":
    unittest.main()
