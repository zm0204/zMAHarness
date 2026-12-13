from datetime import UTC, datetime, timedelta
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from mah import cli
from mah.adapters import registry
from mah.adapters.base import AdapterPolicy
from mah.catalog import effective_efforts, load_repo_catalog
from mah.config import load_config
from mah.db import transaction
from mah.ledger import GrantLedger
from mah.model_detect import (
    ListResult,
    cache_path,
    detect_adapters,
    list_agy_models,
    list_codex_models,
    models_report,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "model_catalog"
AGY_FIXTURE = (FIXTURES / "agy-1.5.12-models-redacted.txt").read_bytes()
CODEX_FIXTURE = (FIXTURES / "codex-0.169.0-debug-models-redacted.json").read_bytes()
AGY_1_5_14_FIXTURE = (FIXTURES.parent / "agy-1.5.14-models-redacted.txt").read_bytes()


def _completed(returncode=0, stdout=b"", stderr=b""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


class ApiModelDetectionTests(unittest.TestCase):
    def setUp(self):
        fixture = TemporaryDirectory(prefix="mah-api-detect-")
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.path = self.root / "harness.local.toml"
        self.path.write_text('''[paths]
state_dir = "state"
[adapters]
enabled = ["openai-api"]
[api.providers.studio]
kind = "lmstudio"
base_url = "http://127.0.0.1:1234/v1"
[api.providers.second]
kind = "lmstudio"
base_url = "http://127.0.0.1:1235/v1"
[api.providers.ollama]
kind = "ollama"
base_url = "http://127.0.0.1:11434/v1"
''', encoding="utf-8")
        self.cfg = load_config(self.path)
        self.now = datetime(2026, 12, 2, tzinfo=UTC)
        self.ids = {"studio": ["qwen:7b"], "second": ["qwen:7b"], "ollama": ["other"]}

    def request(self, provider, method, path, **kwargs):
        from mah.adapters.api_transport import TransportResult
        self.assertEqual(method, "GET")
        self.assertEqual(path, "/v1/models")
        return TransportResult("done", "exited", None, 200, {},
                               json.dumps({"data": [{"id": mid} for mid in self.ids[provider.name]]}).encode(),
                               False, False, None, 1)

    def test_api_models_without_catalog_route_and_loopback_never_cached(self):
        with patch("mah.adapters.api_transport.execute_request", side_effect=self.request) as request:
            first = models_report(self.cfg, include_all=True, now=self.now)
            self.ids["studio"] = ["changed"]
            second = models_report(self.cfg, include_all=True, now=self.now)
        self.assertIn("openai-api", first["detection"])
        self.assertEqual(request.call_count, 6)
        self.assertEqual(second["detection"]["openai-api"]["providers"]["studio"]["unclassified"], ["studio:changed"])
        from mah.model_detect import read_routing_cache
        self.assertNotIn("openai-api", read_routing_cache(cache_path(self.cfg))["detect"])

    def test_api_embedding_models_are_filtered_from_unclassified(self):
        from mah.adapters.api_providers import list_provider_models
        embeddings = ["text-embedding-nomic-embed-text-v1.5", "TEXT-EMBEDDING-3-SMALL",
                      "nomic-ai/nomic-embed-text-v1.5:latest", "Qwen/Qwen3-Embedding-0.6B"]
        self.ids["studio"].extend(embeddings)
        with patch("mah.adapters.api_transport.execute_request", side_effect=self.request):
            listed = list_provider_models(self.cfg, providers=("studio",))["studio"]
            report = models_report(self.cfg, include_all=True, now=self.now)
        self.assertEqual(listed.ids, ("studio:qwen:7b",))
        studio = report["detection"]["openai-api"]["providers"]["studio"]
        self.assertEqual(studio["unclassified"], ["studio:qwen:7b"])
        self.assertEqual(studio["unclassified_count"], 1)
        self.assertFalse(listed.undispatchable)
        for model in embeddings:
            self.assertNotIn(model, json.dumps(report))

    def test_api_embedding_only_list_is_successfully_empty(self):
        from mah.adapters.api_providers import list_provider_models
        self.ids["studio"] = ["text-embedding-nomic-embed-text-v1.5"]
        with patch("mah.adapters.api_transport.execute_request", side_effect=self.request):
            listed = list_provider_models(self.cfg, providers=("studio",))["studio"]
        self.assertEqual(listed.status, "ok")
        self.assertEqual(listed.ids, ())

    def test_api_models_expand_all_providers_and_isolate_unknown(self):
        from mah.model_detect import DetectionRecord, _format_models_section
        catalog = load_repo_catalog(FIXTURES / "api-local.toml")
        good = DetectionRecord("openai-api", "ok", "live", ids=("studio:qwen:7b",))
        record = DetectionRecord("openai-api", "unknown", "live", ids=good.ids, by_provider={
            "studio": good, "second": DetectionRecord("openai-api", "unknown", "live"),
            "ollama": DetectionRecord("openai-api", "ok", "live", ids=("ollama:other",)),
        })
        route_spec = catalog.model_by_key("qwen").routes[0]
        self.assertEqual(record.route_model_status(route_spec, "medium", config=self.cfg, provider="studio"), "available")
        self.assertEqual(record.route_model_status(route_spec, "medium", config=self.cfg, provider="second"), "unknown")
        records = {"openai-api": record}
        models = _format_models_section(catalog, records, {}, max_effort="high", config=self.cfg)
        self.assertEqual([r["ids"] for r in models[0]["routes"]], [["second:qwen:7b"], ["studio:qwen:7b"]])
        record.by_provider["studio"] = DetectionRecord("openai-api", "ok", "live", ids=())
        self.assertEqual(record.route_model_status(route_spec, "medium", config=self.cfg, provider="studio"), "missing")
        # An unknown provider must not turn a healthy provider's absent ID into available either.
        self.assertEqual(record.route_model_status(route_spec, "medium", config=self.cfg, provider="second"), "unknown")

    def test_api_cloud_cache_is_per_provider_and_doctor_never_connects_cloud(self):
        from dataclasses import replace
        from mah.model_detect import read_routing_cache
        configured = self.cfg.values["api"]["providers"]
        for name, provider in list(configured.items()):
            configured[name] = replace(provider, local=False, base_url=f"https://{name}.invalid/v1")

        def lister(config, *, providers, **kwargs):
            return {name: ListResult("ok", ids=(f"{name}:qwen",)) for name in providers}

        with patch.dict(registry.MODEL_LISTERS, {"openai-api": unittest.mock.Mock(side_effect=lister)}):
            listed = registry.MODEL_LISTERS["openai-api"]
            report = models_report(self.cfg, now=self.now)
            listed.assert_not_called()
            self.assertEqual(report["detection"]["openai-api"]["status"], "unknown")
            first = detect_adapters(self.cfg, ["openai-api"], refresh=True, now=self.now)["openai-api"]
            self.assertEqual(len(first.ids), 3)
            entries = read_routing_cache(cache_path(self.cfg))["detect"]["openai-api"]["providers"]
            self.assertEqual(set(entries), {"studio", "second", "ollama"})
            self.assertNotIn("base_url", json.dumps(entries))
            listed.reset_mock()
            cached = detect_adapters(self.cfg, ["openai-api"], now=self.now)["openai-api"]
            listed.assert_not_called()
            self.assertTrue(all(r.source == "cache" for r in cached.by_provider.values()))
            configured["studio"] = replace(configured["studio"], base_url="https://changed.invalid/v1")
            cached = detect_adapters(self.cfg, ["openai-api"], now=self.now)["openai-api"]
            self.assertEqual(cached.by_provider["studio"].status, "unknown")
            self.assertEqual(cached.by_provider["second"].status, "ok")
            listed.assert_not_called()
            detect_adapters(self.cfg, ["openai-api"], now=self.now, providers=("studio",), allow_cloud=True)
            self.assertEqual(listed.call_args.kwargs["providers"], ["studio"])

    def test_api_disabled_no_network_invalid_ids_and_secret_scan(self):
        from mah.adapters.api_providers import list_provider_models
        from mah.model_detect import read_routing_cache
        self.cfg.values["adapters"]["enabled"] = []
        with patch("mah.adapters.api_transport.execute_request", side_effect=AssertionError("network")):
            self.assertEqual(detect_adapters(self.cfg, ["openai-api"])["openai-api"].status, "disabled")
        self.cfg.values["adapters"]["enabled"] = ["openai-api"]
        from dataclasses import replace
        providers = self.cfg.values["api"]["providers"]
        providers["studio"] = replace(providers["studio"], api_key_env="TEST_DETECT_KEY")
        secret = "sk-offline-private-123"
        self.ids["studio"] += ["bad@id", secret]
        with patch.dict(os.environ, {"TEST_DETECT_KEY": secret}), patch(
                "mah.adapters.api_transport.execute_request", side_effect=self.request):
            listed = list_provider_models(self.cfg, providers=("studio",))
            report = models_report(self.cfg, include_all=True, now=self.now)
        self.assertEqual(listed["studio"].undispatchable, ("studio:bad@id",))
        self.assertEqual(report["detection"]["openai-api"]["providers"]["studio"]["undispatchable"], ["studio:bad@id"])
        self.assertNotIn(secret, json.dumps(report) + json.dumps(read_routing_cache(cache_path(self.cfg))))
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(secret.encode(), path.read_bytes())

    def test_api_models_quota_filters_local_and_disabled_api(self):
        from mah.catalog import load_catalog
        from dataclasses import replace
        catalog = load_repo_catalog(FIXTURES / "api-local.toml")
        cloud_route = replace(catalog.models[0].routes[0], quota="api:custom")
        cloud_model = replace(catalog.models[0], routes=(cloud_route,))
        catalog = replace(catalog, models=(*catalog.models, cloud_model))
        self.cfg.values["adapters"]["enabled"] = []
        with patch("mah.model_detect.load_catalog", return_value=(catalog, [])):
            report = models_report(self.cfg, now=self.now)
        self.assertFalse(any(p.startswith(("api:", "local:")) for p in report["quota"]))


class ModelListerRegistryTests(unittest.TestCase):
    def test_registry_model_listers_include_api_without_executable(self):
        self.assertEqual(set(registry.MODEL_LISTERS), {"agy-print", "codex-exec", "openai-api"})
        self.assertIsNotNone(registry.model_lister("agy-print"))
        self.assertIsNotNone(registry.model_lister("codex-exec"))
        self.assertIsNone(registry.model_lister("claude-print"))

    def test_registry_register_and_unregister_custom_model_lister(self):
        name = "test-lister-adapter"
        self.addCleanup(registry.unregister, name)
        lister = lambda config, exe: ListResult("ok", ids=("demo-1",))
        registry.register(name, AdapterPolicy(), model_lister=lister)
        self.assertIs(registry.model_lister(name), lister)
        registry.unregister(name)
        self.assertIsNone(registry.model_lister(name))


class AgyAndCodexListerTests(unittest.TestCase):
    def test_agy_lister_parses_1_5_12_fixture_and_ignores_stderr(self):
        with patch("mah.model_detect.subprocess.run",
                   return_value=_completed(0, stdout=AGY_FIXTURE, stderr=b"Fetching available models...\n")) as run:
            result = list_agy_models(None, Path("C:/tools/agy.exe"))
        self.assertEqual(result.status, "ok")
        self.assertEqual(len(result.ids), 23)
        self.assertIn("gemini-4-neon-high", result.ids)
        self.assertIn("gpt-oss-120b-medium", result.ids)
        self.assertEqual(run.call_args.args[0], [str(Path("C:/tools/agy.exe")), "models"])
        self.assertIs(run.call_args.kwargs["shell"], False)
        self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)

        catalog = load_repo_catalog()
        classified = [catalog.classify_adapter_id("agy-print", mid)[0] for mid in result.ids]
        self.assertEqual(classified.count("known"), 20)
        self.assertEqual(classified.count("refused"), 2)
        self.assertEqual(classified.count("unclassified"), 1)
        unclassified = [mid for mid in result.ids if catalog.classify_adapter_id("agy-print", mid)[0] == "unclassified"]
        self.assertEqual(unclassified, ["gpt-oss-120b-medium"])

    def test_agy_lister_failure_modes_return_unknown(self):
        cases = [
            {"return_value": _completed(1, stdout=AGY_FIXTURE)},
            {"return_value": _completed(0, stdout=b"")},
            {"return_value": _completed(0, stdout=b"Fetching available models...\nError\nno-tab-line\n\tbad\n")},
            {"side_effect": subprocess.TimeoutExpired(["agy", "models"], 10)},
            {"side_effect": OSError("cannot execute")},
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs), patch("mah.model_detect.subprocess.run", **kwargs):
                result = list_agy_models(None, Path("C:/tools/agy.exe"))
                self.assertEqual(result.status, "unknown")
                self.assertEqual(result.ids, ())

    def test_codex_lister_parses_0_169_0_fixture_filters_hide_and_handles_bom(self):
        bom_payload = b"\xef\xbb\xbf" + CODEX_FIXTURE
        with patch("mah.model_detect.subprocess.run", return_value=_completed(0, stdout=bom_payload)) as run:
            result = list_codex_models(None, Path("C:/tools/codex.exe"))
        self.assertEqual(result.status, "ok")
        self.assertEqual(len(result.ids), 10)
        self.assertNotIn("gpt-reserve", result.ids)
        self.assertNotIn("codex-auto-review", result.ids)
        self.assertIn("gpt-6.1-terra", result.ids)
        self.assertEqual(result.efforts["gpt-6.1-terra"], ("low", "medium", "high", "xhigh", "max", "ultra"))
        self.assertEqual(run.call_args.args[0], [str(Path("C:/tools/codex.exe")), "debug", "models"])
        self.assertIs(run.call_args.kwargs["shell"], False)

        catalog = load_repo_catalog()
        terra = catalog.model_by_key("gpt-6.1-terra")
        self.assertEqual(
            effective_efforts(terra, terra.routes[0], detected_efforts=result.efforts["gpt-6.1-terra"]),
            ("low", "medium", "high", "xhigh"),
        )

    def test_codex_lister_failure_modes_return_unknown(self):
        hidden_only = json.dumps({"models": [{"slug": "gpt-reserve", "visibility": "hide"}]}).encode()
        cases = [
            {"return_value": _completed(2, stdout=CODEX_FIXTURE)},
            {"return_value": _completed(0, stdout=b"not json")},
            {"return_value": _completed(0, stdout=b'{"other": []}')},
            {"return_value": _completed(0, stdout=hidden_only)},
            {"side_effect": subprocess.TimeoutExpired(["codex", "debug", "models"], 10)},
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs), patch("mah.model_detect.subprocess.run", **kwargs):
                result = list_codex_models(None, Path("C:/tools/codex.exe"))
                self.assertEqual(result.status, "unknown")
                self.assertEqual(result.ids, ())


class DetectionCacheAndModelsReportTests(unittest.TestCase):
    def setUp(self):
        fixture = TemporaryDirectory(prefix="mah-detect-")
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.tools = self.root / "tools"
        self.tools.mkdir()
        self.agy = self.tools / "agy.exe"
        self.codex = self.tools / "codex.exe"
        self.claude = self.tools / ("claude.exe" if os.name == "nt" else "claude")
        for exe in (self.agy, self.codex, self.claude):
            exe.write_bytes(b"fake-exe" if os.name == "nt" else b"\x7fELF")
            exe.chmod(0o755)
        self.config_file = self.root / "harness.local.toml"
        self.config_file.write_text(
            '[paths]\nstate_dir = "state"\n'
            f'[adapters]\n'
            f'agy_command = "{self.agy.as_posix()}"\n'
            f'codex_command = "{self.codex.as_posix()}"\n'
            f'claude_command = "{self.claude.as_posix()}"\n',
            encoding="utf-8",
        )
        self.config = load_config(self.config_file)

    def test_detect_cache_hits_when_fresh_and_invalidates_on_exe_change_or_refresh(self):
        t0 = datetime(2026, 11, 19, 8, 0, 0, tzinfo=UTC)
        agy_calls = []

        def fake_lister(config, exe):
            agy_calls.append(exe)
            return ListResult("ok", ids=("gemini-4-neon-high", "gemini-3.8-flash-low"))

        with patch.dict(registry.MODEL_LISTERS, {"agy-print": fake_lister}):
            first = detect_adapters(self.config, ["agy-print"], ttl_hours=12, now=t0)
            self.assertEqual((first["agy-print"].status, first["agy-print"].source), ("ok", "live"))
            self.assertEqual(len(agy_calls), 1)
            self.assertTrue(cache_path(self.config).is_file())

            # Fresh cache hit -> no lister call.
            second = detect_adapters(self.config, ["agy-print"], ttl_hours=12, now=t0 + timedelta(hours=2))
            self.assertEqual((second["agy-print"].status, second["agy-print"].source), ("ok", "cache"))
            self.assertEqual(len(agy_calls), 1)

            # --refresh bypasses cache.
            refreshed = detect_adapters(self.config, ["agy-print"], ttl_hours=12, refresh=True,
                                        now=t0 + timedelta(hours=2))
            self.assertEqual((refreshed["agy-print"].status, refreshed["agy-print"].source), ("ok", "live"))
            self.assertEqual(len(agy_calls), 2)

            # Changing executable mtime invalidates cache.
            stat = self.agy.stat()
            os.utime(self.agy, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
            after_upgrade = detect_adapters(self.config, ["agy-print"], ttl_hours=12, now=t0 + timedelta(hours=3))
            self.assertEqual((after_upgrade["agy-print"].status, after_upgrade["agy-print"].source), ("ok", "live"))
            self.assertEqual(len(agy_calls), 3)

    def test_expired_cache_does_not_fall_back_on_live_failure(self):
        t0 = datetime(2026, 11, 19, 8, 0, 0, tzinfo=UTC)
        with patch.dict(registry.MODEL_LISTERS, {
            "agy-print": lambda config, exe: ListResult("ok", ids=("gemini-4-neon-high",)),
        }):
            first = detect_adapters(self.config, ["agy-print"], ttl_hours=12, now=t0)
            self.assertEqual(first["agy-print"].status, "ok")

        with patch.dict(registry.MODEL_LISTERS, {
            "agy-print": lambda config, exe: ListResult("unknown", detail="offline"),
        }):
            expired = detect_adapters(self.config, ["agy-print"], ttl_hours=12, now=t0 + timedelta(hours=13))
            self.assertEqual(expired["agy-print"].status, "unknown")
            self.assertEqual(expired["agy-print"].ids, ())

    def test_cache_write_permission_error_is_ignored(self):
        with (patch.dict(registry.MODEL_LISTERS, {
                  "agy-print": lambda config, exe: ListResult("ok", ids=("gemini-4-neon-high",)),
              }),
              patch("mah.model_detect.atomic_write", side_effect=PermissionError("read-only sandbox"))):
            records = detect_adapters(self.config, ["agy-print"], ttl_hours=12)
        self.assertEqual(records["agy-print"].status, "ok")
        self.assertEqual(records["agy-print"].ids, ("gemini-4-neon-high",))

    def test_models_report_survives_os_level_cache_write_failure_without_retrying(self):
        real_open = os.open
        attempts = []

        def guarded(path, flags, mode=0o777, **kwargs):
            if Path(path).name.startswith("routing_cache.json."):
                attempts.append(Path(path).name)
                raise PermissionError(13, "sandbox denies the cache directory")
            return real_open(path, flags, mode, **kwargs)

        def fake_run(argv, **kwargs):
            if argv[1:] == ["models"]:
                return _completed(0, stdout=AGY_FIXTURE, stderr=b"Fetching available models...\n")
            if argv[1:] == ["debug", "models"]:
                return _completed(0, stdout=CODEX_FIXTURE)
            raise AssertionError(f"unexpected subprocess: {argv}")

        with (patch("mah.model_detect.subprocess.run", side_effect=fake_run),
              patch("mah.model_detect.claude_login_reasons", return_value=[]),
              patch("mah.atomic_io.os.open", side_effect=guarded)):
            report = models_report(self.config)

        self.assertEqual(report["detection"]["agy-print"]["status"], "ok")
        self.assertEqual(report["detection"]["codex-exec"]["status"], "ok")
        self.assertTrue(attempts)
        # One failed attempt per write, never the 10,000 retries tempfile would make.
        self.assertLess(len(attempts), 20)
        self.assertFalse(cache_path(self.config).exists())

    def test_models_report_classifies_fixtures_and_respects_all_flag(self):
        def fake_run(argv, **kwargs):
            if argv[1:] == ["models"]:
                return _completed(0, stdout=AGY_FIXTURE, stderr=b"Fetching available models...\n")
            if argv[1:] == ["debug", "models"]:
                return _completed(0, stdout=CODEX_FIXTURE)
            raise AssertionError(f"unexpected subprocess: {argv}")

        with (patch("mah.model_detect.subprocess.run", side_effect=fake_run),
              patch("mah.model_detect.claude_login_reasons", return_value=[])):
            default_report = models_report(self.config)
            all_report = models_report(self.config, include_all=True)

        self.assertIn("quota", default_report)
        self.assertEqual(default_report["detection"]["agy-print"]["status"], "ok")
        self.assertEqual(default_report["detection"]["agy-print"]["detected_count"], 23)
        self.assertEqual(default_report["detection"]["agy-print"]["unclassified_count"], 1)
        self.assertNotIn("unclassified", default_report["detection"]["agy-print"])
        self.assertEqual(all_report["detection"]["agy-print"]["source"], "cache")
        self.assertEqual(all_report["detection"]["agy-print"]["unclassified"], ["gpt-oss-120b-medium"])

        self.assertEqual(default_report["detection"]["codex-exec"]["status"], "ok")
        self.assertEqual(default_report["detection"]["codex-exec"]["detected_count"], 10)
        self.assertEqual(default_report["detection"]["codex-exec"]["unclassified_count"], 0)
        self.assertEqual(default_report["detection"]["claude-print"], {"status": "alias", "login": "ok", "observed": {}})

        by_key = {item["key"]: item for item in default_report["models"]}
        self.assertTrue(by_key["gemini-4-neon"]["available"])
        # Default max_effort = high filters out xhigh.
        self.assertEqual(
            by_key["gemini-4-neon"]["routes"][0]["ids"],
            ["gemini-4-neon-low", "gemini-4-neon-medium", "gemini-4-neon-high"],
        )
        self.assertFalse(by_key["gemini-pro-orchestrator"]["available"])
        self.assertEqual(by_key["gemini-pro-orchestrator"]["status"], "refused")
        self.assertEqual(
            by_key["gemini-pro-orchestrator"]["routes"][0]["matched_ids"],
            ["gemini-pro-orchestrator-neon", "gemini-pro-orchestrator-g1-pro"],
        )
        # Codex efforts intersect with CODEX_EFFORTS and max_effort=high.
        self.assertEqual(by_key["gpt-6.1-terra"]["routes"][0]["efforts"], ["low", "medium", "high"])

    def test_models_report_shows_agy_1_5_14_bare_orchestrator_as_refused(self):
        def fake_run(argv, **kwargs):
            if argv[1:] == ["models"]:
                return _completed(0, stdout=AGY_1_5_14_FIXTURE, stderr=b"Fetching available models...\n")
            if argv[1:] == ["debug", "models"]:
                return _completed(0, stdout=CODEX_FIXTURE)
            raise AssertionError(f"unexpected subprocess: {argv}")

        with (patch("mah.model_detect.subprocess.run", side_effect=fake_run),
              patch("mah.model_detect.claude_login_reasons", return_value=[])):
            report = models_report(self.config, include_all=True)

        agy = report["detection"]["agy-print"]
        self.assertEqual((agy["status"], agy["detected_count"]), ("ok", 27))
        self.assertNotIn("gemini-pro-orchestrator", agy["unclassified"])
        self.assertEqual(agy["unclassified"], ["gpt-oss-120b-medium"])
        by_key = {item["key"]: item for item in report["models"]}
        carbon = by_key["gemini-4-carbon"]
        self.assertEqual((carbon["status"], carbon["available"]), ("selectable", True))
        self.assertEqual(carbon["routes"][0]["ids"],
                         ["gemini-4-carbon-low", "gemini-4-carbon-medium", "gemini-4-carbon-high"])
        orchestrator = by_key["gemini-pro-orchestrator"]
        self.assertEqual((orchestrator["status"], orchestrator["available"]), ("refused", False))
        self.assertEqual(orchestrator["routes"][0]["matched_ids"],
                         ["gemini-pro-orchestrator-neon", "gemini-pro-orchestrator", "gemini-pro-orchestrator-argon"])

    def test_cli_mah_models_reads_claude_observed_and_never_writes_ledger(self):
        state_dir = self.config.database.parent
        state_dir.mkdir(parents=True, exist_ok=True)
        ledger = GrantLedger(self.config.database)
        with transaction(ledger.database) as db:
            db.execute(
                """INSERT INTO runs (
                    run_id, template, adapter, model_requested, effort_requested,
                    model_observed, state, repo_root, workspace_kind, workspace_path,
                    task_sha256, created_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                ("claude-" + "a" * 32, "review", "claude-print", "opus", "high",
                 "claude-opus-5-5", "SUCCEEDED", str(self.root), "read_only", str(self.root),
                 "0" * 64, "2026-11-15T01:00:00+00:00", "2026-11-15T01:02:00+00:00"),
            )
        before_hash = sha256(self.config.database.read_bytes()).hexdigest()

        def fake_run(argv, **kwargs):
            if argv[1:] == ["models"]:
                return _completed(0, stdout=AGY_FIXTURE)
            if argv[1:] == ["debug", "models"]:
                return _completed(0, stdout=CODEX_FIXTURE)
            raise AssertionError(f"unexpected subprocess: {argv}")

        with (patch("mah.model_detect.subprocess.run", side_effect=fake_run),
              patch("mah.model_detect.claude_login_reasons", return_value=[])):
            for argv in (
                ["--config", str(self.config_file), "models"],
                ["models", "--config", str(self.config_file), "--all"],
            ):
                stdout, stderr = io.StringIO(), io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    code = cli.main(argv)
                self.assertEqual(code, 0, stderr.getvalue())
                payload = json.loads(stdout.getvalue())
                self.assertEqual(payload["detection"]["claude-print"]["observed"], {"opus": "claude-opus-5-5"})

        after_hash = sha256(self.config.database.read_bytes()).hexdigest()
        self.assertEqual(before_hash, after_hash)

    def test_corrupt_cache_and_fail_open_vs_missing_executable(self):
        cpath = cache_path(self.config)
        cpath.parent.mkdir(parents=True, exist_ok=True)
        cpath.write_text("{not valid json", encoding="utf-8")

        def fail_run(argv, **kwargs):
            return _completed(1, stderr=b"offline")

        with (patch("mah.model_detect.subprocess.run", side_effect=fail_run),
              patch("mah.model_detect.claude_login_reasons", return_value=["not logged in"])):
            report = models_report(self.config)

        # Executable exists, live query failed -> unknown -> fail-open (catalog models stay available).
        self.assertEqual(report["detection"]["agy-print"]["status"], "unknown")
        self.assertEqual(report["detection"]["claude-print"]["login"], "error")
        by_key = {item["key"]: item for item in report["models"]}
        self.assertTrue(by_key["gemini-4-neon"]["available"])
        # claude-print failed login, but claude-sonnet's agy-print fallback route is still available (fail-open).
        sonnet_routes = {r["adapter"]: r["available"] for r in by_key["claude-sonnet"]["routes"]}
        self.assertEqual(sonnet_routes, {"claude-print": False, "agy-print": True})
        self.assertTrue(by_key["claude-sonnet"]["available"])

        # Remove agy.exe -> missing executable makes agy routes unavailable.
        self.agy.unlink()
        with (patch("mah.model_detect.subprocess.run", side_effect=fail_run),
              patch("mah.model_detect.claude_login_reasons", return_value=["not logged in"])):
            missing_report = models_report(self.config)
        by_key_missing = {item["key"]: item for item in missing_report["models"]}
        self.assertFalse(by_key_missing["gemini-4-neon"]["available"])
        self.assertFalse(by_key_missing["claude-sonnet"]["available"])

    def test_agy_and_codex_listers_use_config_parent_as_cwd(self):
        seen_cwds = {}

        def fake_run(argv, **kwargs):
            seen_cwds[tuple(argv[1:])] = kwargs.get("cwd")
            if argv[1:] == ["models"]:
                return _completed(0, stdout=AGY_FIXTURE)
            if argv[1:] == ["debug", "models"]:
                return _completed(0, stdout=CODEX_FIXTURE)
            raise AssertionError(f"unexpected subprocess: {argv}")

        with patch("mah.model_detect.subprocess.run", side_effect=fake_run):
            list_agy_models(self.config, self.agy)
            list_codex_models(self.config, self.codex)

        expected_cwd = str(self.config.path.parent)
        self.assertEqual(seen_cwds[("models",)], expected_cwd)
        self.assertEqual(seen_cwds[("debug", "models")], expected_cwd)


if __name__ == "__main__":
    unittest.main()
