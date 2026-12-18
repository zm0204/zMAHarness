from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mah import cli
from mah.catalog import PickSpec, load_repo_catalog
from mah.config import load_config
from mah.delegate_card import LIMITS
from mah.ledger import GrantLedger
from mah.model_detect import cache_path, write_routing_cache
from mah.quota import QuotaState
from mah.route import route


class DelegateRouteTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="mah-delegate-route-"))).resolve()
        self.repo = self.root / "source"
        self.repo.mkdir()
        self.claude = self.root / ("claude.exe" if os.name == "nt" else "claude")
        self._write_claude()
        self.config = self.root / "harness.local.toml"
        self.configure()
        self.catalog = load_repo_catalog()
        major, minor, build = self.catalog.tested_cli["claude"].split(".")
        self.version = f"{major}.{minor}.{int(build) + 1}"
        self.wrong_minor = f"{major}.{int(minor) + 1}.{build}"
        self.now = datetime(2026, 12, 9, 1, tzinfo=UTC)
        self.logged_in = True
        self.probes = []
        self.traps = dict(network=0, real_cli=0)
        self.addCleanup(self.assertEqual, self.traps, dict(network=0, real_cli=0))

        def network(*args, **kwargs):
            self.traps["network"] += 1
            raise AssertionError("unexpected network")

        def real_cli(*args, **kwargs):
            self.traps["real_cli"] += 1
            raise AssertionError("unexpected real CLI")

        for name in ("socket.socket.connect", "socket.socket.connect_ex", "socket.create_connection",
                     "mah.route.get_quota_states"):
            self.enterContext(patch(name, side_effect=network))
        self.enterContext(patch("subprocess.Popen", side_effect=real_cli))
        self.enterContext(patch("mah.preflight.git_toplevel", return_value=(str(self.repo), None)))
        self.enterContext(patch("mah.adapters.claude_print.claude_environment", return_value={}))
        self.enterContext(patch("mah.adapters.claude_print.run_contained", side_effect=self.version_status))
        self.enterContext(patch("mah.login_status._status", side_effect=self.auth_status))

    def _write_claude(self):
        self.claude.write_bytes(b"test only" if os.name == "nt" else b"\x7fELF")
        self.claude.chmod(0o755)

    def configure(self, enabled=("claude-print", "agy-print", "codex-exec", "gui-terra"), defaults=""):
        self.config.write_text(
            '[paths]\nstate_dir = "state"\n[adapters]\n'
            f'enabled = {json.dumps(list(enabled))}\nclaude_command = {json.dumps(self.claude.as_posix())}\n'
            + defaults, encoding="utf-8",
        )

    def version_status(self, argv, **kwargs):
        self.assertEqual(argv, [self.claude, "--version"])
        self.probes.append("version")
        return CompletedProcess(argv, 0, stdout=f"{self.version} (Claude Code)\n".encode())

    def auth_status(self, argv, environment):
        self.assertEqual(argv, [self.claude, "auth", "status", "--json"])
        self.probes.append("auth")
        receipt = dict(loggedIn=self.logged_in, authMethod="claude.ai", apiProvider="firstParty")
        return CompletedProcess(argv, 0, stdout=json.dumps(receipt).encode())

    def run_route(self, **kwargs):
        options = dict(task="delegate_implement", level="standard", mode="worktree",
                       controller="codex", config_path=self.config, now=self.now)
        return route(self.repo, **(options | kwargs))

    def run_cli(self, controller):
        out = StringIO()
        with redirect_stdout(out):
            code = cli.main([
                "route", "--repo", str(self.repo), "--config", str(self.config), "--task", "delegate_implement",
                "--level", "standard", "--mode", "worktree", "--controller", controller,
            ])
        return code, json.loads(out.getvalue())

    def recommended(self, result):
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["card"])
        target = result["recommended"]
        self.assertEqual((target["adapter"], target["model"], target["effort"]), ("claude-print", "sonnet", "low"))
        self.assertEqual(result["template"], "delegate-implement")
        self.assertEqual(result["workspace_format"], "directory-v1")
        self.assertIsNone(result["alternate"])

    def refused(self, result, reason):
        self.assertFalse(result["ok"], result)
        self.assertFalse(result["card"])
        self.assertIsNone(result["recommended"])
        self.assertIsNone(result["alternate"])
        self.assertIn(reason, "\n".join(result["reasons"]))

    def exhausted_snapshot(self):
        cached = cache_path(load_config(self.config))
        self.assertTrue(write_routing_cache(cached, {"quota": {"claude": {
            "fetched_at": self.now.isoformat(), "state": "ok", "windows": [{
                "name": "session", "used_percent": 100,
                "resets_at": (self.now + timedelta(hours=1)).isoformat(),
            }],
        }}}))

    def t4_cache(self, percent, *, age=timedelta(), reset=timedelta(hours=1),
                 source="app_server", pool="chatgpt", other_windows=(), worker_quota=None):
        state = cache_path(load_config(self.config))
        snapshot = dict(source=source, state="ok", fetched_at=(self.now - age).isoformat(), windows=[
            dict(name="five_hour", used_percent=percent, resets_at=(self.now + reset).isoformat()),
            *other_windows,
        ])
        quota = {pool: snapshot}
        if worker_quota is not None:
            quota["claude"] = {"source": "claude_usage", "fetched_at": self.now.isoformat(), **worker_quota}
        self.assertTrue(write_routing_cache(state, {"quota": quota}))
        return state

    def test_t4_route_rejects_exhausted_or_cooling_worker_even_on_override(self):
        self.configure(defaults="[triggers]\nt4_delegate_enabled = true\n")
        reset = (self.now + timedelta(hours=1)).isoformat()
        session = dict(name="session", used_percent=100, resets_at=reset)
        for quota, reason in (
            (dict(state="ok", windows=[session]), "額度已用完"),
            (dict(state="ok", windows=[session | {"used_percent": 20},
                                      session | {"name": "weekly", "applies_to": "sonnet"}]), "額度已用完"),
            (dict(state="cooling", until=reset), "冷卻中"),
        ):
            self.t4_cache(90, worker_quota=quota)
            for options in ({}, {"override": "sonnet", "effort": "low"}):
                with self.subTest(quota=quota, options=options):
                    result = self.run_route(**options)
                    if not options:
                        self.assertIsNone(result["recommended"])
                    signal = result["t4"]
                    self.assertFalse(signal["eligible"], signal)
                    self.assertTrue(any("Worker" in message and reason in message for message in signal["reasons"]))

    def test_t4_route_keeps_threshold_when_worker_quota_is_unknown(self):
        self.configure(defaults="[triggers]\nt4_delegate_enabled = true\n")
        for percent, eligible in ((69, False), (90, True)):
            with self.subTest(percent=percent):
                self.t4_cache(percent, worker_quota={"state": "unknown"})
                for options in ({}, {"override": "sonnet", "effort": "low"}):
                    result = self.run_route(**options)
                    self.recommended(result)
                    self.assertEqual(result["t4"]["eligible"], eligible)

    def test_controller_id_t4_and_explicit_t5(self):
        self.t4_cache(90)
        for family, value in (("gpt", "gpt-6.2-sol"), ("gemini", "gemini-4-neon-medium"),
                              ("claude", "claude-sonnet-5-5-medium")):
            with self.subTest(value=value):
                self.assertEqual(self.run_route(controller=value), self.run_route(controller=family))
        result = self.run_route(controller="gpt-missing")
        self.refused(result, "無法判斷主控家族")
        self.assertFalse(result["t4"]["eligible"])
        config = load_config(self.config)
        args = SimpleNamespace(controller="gpt-6.2-sol", trigger="T4", repo=self.repo, model="sonnet", effort="low")
        with patch("mah.cli.utc_now", return_value=self.now):
            self.assertEqual(cli.delegate_trigger_fields(args, config)["trigger_ids"], ["T4"])
        args.trigger = "T5"
        for value in ("claude", "sonnet", "claude-sonnet-5-5-medium"):
            args.controller = value
            fields = cli.delegate_trigger_fields(args, config)
            self.assertEqual(fields["controller"], "claude")
            card = dict(fields, allowed_targets=[dict(model="sonnet")], delivery_scope=dict(
                write_scope={}, read_scope=[], limits=dict.fromkeys(LIMITS, 1), policy=dict(modules=[])))
            self.assertIn("同家族、同額度池", cli.delegate_card_text(card))
        for value in (None, "other", "gpt-6.2-sol"):
            args.controller = value
            self.assertNotIn("controller", cli.delegate_trigger_fields(args, config))

        args.controller = "claude-typo"
        with redirect_stderr(StringIO()) as warnings:
            self.assertNotIn("controller", cli.delegate_trigger_fields(args, config))
        self.assertIn("無法判斷主控家族", warnings.getvalue())

    def test_t4_boundary_and_highest_unreset_window(self):
        self.configure(defaults="[triggers]\nt4_delegate_enabled = true\n")
        reset_window = dict(name="weekly", used_percent=100, resets_at=self.now.isoformat())
        for used, eligible in ((69, False), (70, True)):
            with self.subTest(used=used):
                state = self.t4_cache(used, other_windows=(reset_window,))
                before = state.read_bytes()
                result = self.run_route(refresh=True)
                self.recommended(result)
                signal = result["t4"]
                self.assertEqual(signal, dict(eligible=eligible,
                    reasons=[] if eligible else ["Codex 已用 69%，低於 T4 門檻 70%"], threshold=70,
                    controller_pool="chatgpt", worker_pool="claude", snapshot=dict(source="app_server",
                        fetched_at=self.now.isoformat(), stale=False, window="five_hour", used_percent=used,
                        resets_at=(self.now + timedelta(hours=1)).isoformat())))
                self.assertEqual(state.read_bytes(), before)
        self.assertTrue(self.run_route(controller="gpt", override="sonnet", effort="low")["t4"]["eligible"])
        self.configure(defaults="[triggers]\nt4_delegate_enabled = true\nt4_codex_used_percent = 71\n")
        signal = self.run_route(controller="gpt", override="sonnet", effort="low")["t4"]
        self.assertEqual(signal["threshold"], 71)
        self.assertFalse(signal["eligible"])

    def test_t4_requires_trusted_unreset_cache_and_applies_existing_stale_exception(self):
        self.configure(defaults="[triggers]\nt4_delegate_enabled = true\n")
        for changes in (dict(source="claude_usage"), dict(pool="claude"),
                        dict(reset=timedelta()), dict(age=timedelta(hours=1), reset=-timedelta(seconds=1)),
                        dict(age=timedelta(hours=24, seconds=1))):
            with self.subTest(changes=changes):
                self.t4_cache(100, **changes)
                signal = self.run_route()["t4"]
                self.assertFalse(signal["eligible"])
                self.assertIsNone(signal["snapshot"])
                self.assertTrue(signal["reasons"])
        self.t4_cache(89, age=timedelta(hours=1))
        self.assertFalse(self.run_route()["t4"]["eligible"])
        self.t4_cache(90, age=timedelta(hours=24))
        signal = self.run_route()["t4"]
        self.assertTrue(signal["eligible"], signal)
        self.assertTrue(signal["snapshot"]["stale"])

    def test_t4_requires_enabled_setting_and_heterogeneous_worker_pool(self):
        before = self.config.read_bytes()
        self.t4_cache(70)
        self.assertTrue(self.run_route()["t4"]["eligible"])
        self.assertEqual(self.config.read_bytes(), before)
        self.configure(defaults="[triggers]\nt4_delegate_enabled = false\n")
        self.t4_cache(100)
        signal = self.run_route()["t4"]
        self.assertFalse(signal["eligible"])
        self.assertIn("t4_delegate_enabled", " ".join(signal["reasons"]))
        self.configure(defaults="[triggers]\nt4_delegate_enabled = true\n")
        self.t4_cache(70)
        sonnet = self.catalog.model_by_key("claude-sonnet")
        same_pool = replace(sonnet, routes=(replace(sonnet.routes[0], quota="chatgpt"),))
        with patch("mah.route.load_catalog", return_value=(replace(self.catalog, models=(same_pool,)), [])):
            result = self.run_route()
        self.recommended(result)
        signal = result["t4"]
        self.assertEqual(signal["worker_pool"], "chatgpt")
        self.assertFalse(signal["eligible"])
        self.assertIn("共用 ChatGPT 額度池", " ".join(signal["reasons"]))

    def test_t4_excludes_non_chatgpt_controllers_even_at_100_percent(self):
        self.configure(defaults="[triggers]\nt4_delegate_enabled = true\n")
        self.t4_cache(100)
        for controller in ("claude", "gemini", "other"):
            with self.subTest(controller=controller):
                result = self.run_route(controller=controller)
                self.assertFalse(result["t4"]["eligible"])
                self.assertIn(controller, " ".join(result["t4"]["reasons"]))
                if controller == "claude":
                    self.refused(result, "同家族、同額度池")

    def test_native_version_and_login_for_every_level(self):
        for level in ("light", "standard", "deep"):
            with self.subTest(level=level):
                cell = self.catalog.find_cell("delegate_implement", level)
                self.assertEqual(cell.picks, (PickSpec("claude-sonnet", "low"),))
                result = self.run_route(level=level, verbose=True)
                self.recommended(result)
                self.assertIsNone(result["fallback"])
                self.assertTrue(any(row["adapter"] == "agy-print" and "此 Worker 無法寫入" in row["reason"]
                                    for row in result["skipped"]))
        self.assertEqual(self.probes, ["version", "auth"] * 3)

    def test_claude_controller_is_refused_even_if_pool_is_exhausted(self):
        self.configure(defaults="[triggers]\nt4_delegate_enabled = true\n")
        for exhausted in (False, True):
            with self.subTest(exhausted=exhausted):
                if exhausted:
                    self.exhausted_snapshot()
                result = self.run_route(controller="claude")
                self.assertFalse(result["t4"]["eligible"])
                self.refused(result, "同家族、同額度池，不省主控額度，也沒有異質視角")
                self.refused(result, "使用者明確要求交給 Claude 實作時，主控可以改用 mah delegate prepare")
        self.refused(self.run_route(refresh=True), "額度已用完")

    def test_disabled_missing_executable_and_minor_mismatch(self):
        self.configure(enabled=("agy-print", "codex-exec"))
        self.refused(self.run_route(), "claude-print 未在本機設定啟用")
        self.configure()
        self.claude.unlink()
        self.refused(self.run_route(), "找不到 claude 的原生執行檔")
        self.assertEqual(self.probes, [])
        self._write_claude()
        self.version = self.wrong_minor
        self.refused(self.run_route(), "需重新驗證寫入設定")
        self.refused(self.run_route(override="sonnet"), "需重新驗證寫入設定")
        self.assertEqual(self.probes, ["version", "version"])

    def test_subscription_required_and_bundle_refused_without_probes(self):
        self.refused(self.run_route(mode="bundle", override="sonnet"), "不支援 bundle")
        self.assertEqual(self.probes, [])
        self.logged_in = False
        self.refused(self.run_route(), "尚未登入")

    def test_missing_exact_cell_and_only_fake(self):
        cells = tuple(c for c in self.catalog.cells if (c.task, c.level) != ("delegate_implement", "standard"))
        with patch("mah.route.load_catalog", return_value=(replace(self.catalog, cells=cells), [])):
            self.refused(self.run_route(), "目錄缺少 delegate_implement.standard")
        sonnet = self.catalog.model_by_key("claude-sonnet")
        fake = replace(sonnet, routes=(replace(sonnet.routes[0], adapter="fake"),))
        catalog = replace(self.catalog, models=(fake,))
        with patch("mah.route.load_catalog", return_value=(catalog, [])):
            self.refused(self.run_route(), "fake 沒有正式寫入路線")
        self.assertEqual(self.probes, [])

    def test_missing_or_damaged_catalog_checks_legacy_default(self):
        missing = self.root / "missing.toml"
        broken = self.root / "broken.toml"
        broken.write_text("[broken", encoding="utf-8")
        for path in (missing, broken):
            with self.subTest(path=path.name):
                result = self.run_route(repo_catalog_path=path)
                self.recommended(result)
                self.assertEqual(result["fallback"], "defaults")
                self.assertTrue(result["warnings"])
                self.refused(self.run_route(repo_catalog_path=path, override="sonnet"), "無法確認手打模型")
                with patch("mah.catalog.REPO_CATALOG_PATH", path):
                    result = self.run_route()
                    self.refused(result, "無法讀取 tested_cli")
                    self.assertEqual(result["fallback"], "defaults")
        self.configure(defaults='[defaults]\ndelegate_implement = { adapter = "codex-exec", effort = "medium" }\n')
        self.assertEqual(load_config(self.config).values["defaults"]["delegate_implement"]["model"], "")
        old_config = self.config.read_bytes()
        result = self.run_route(repo_catalog_path=broken)
        self.refused(result, "此 Worker 無法寫入：codex-exec")
        self.assertEqual(result["fallback"], "defaults")
        self.assertEqual(self.config.read_bytes(), old_config)

    def test_legacy_settings_preserve_bytes_and_never_recommend_read_only_defaults(self):
        broken = self.root / "broken.toml"
        broken.write_text("[invalid", encoding="utf-8")
        for defaults in ("", '[defaults]\ndelegate_implement = { adapter = "codex-exec", effort = "low" }\n'):
            self.configure(defaults=defaults)
            before = self.config.read_bytes()
            self.recommended(self.run_route())
            for path in (self.root / "missing.toml", broken):
                with self.subTest(defaults=defaults, path=path.name):
                    result = self.run_route(repo_catalog_path=path)
                    if defaults:
                        self.refused(result, "此 Worker 無法寫入：codex-exec")
                    else:
                        self.recommended(result)
                    self.logged_in = False
                    self.refused(self.run_route(repo_catalog_path=path),
                                 "此 Worker 無法寫入" if defaults else "尚未登入")
                    self.logged_in = True
                    self.assertEqual(self.config.read_bytes(), before)

    def test_worker_cooldown_blocks_all_delegate_routes_until_reset(self):
        self.configure(defaults="[triggers]\nt4_delegate_enabled = true\n")
        self.t4_cache(80)
        reset = self.now + timedelta(minutes=1)
        cooling = QuotaState("claude", "cooling", until=reset.isoformat())
        with patch("mah.quota.derive_worker_cooldowns", return_value={"claude": cooling}):
            for options in ({}, {"override": "sonnet", "effort": "low"},
                            {"repo_catalog_path": self.root / "missing.toml"}):
                with self.subTest(options=options):
                    denied = self.run_route(**options)
                    self.refused(denied, "冷卻中")
                    self.assertFalse(denied["t4"]["eligible"])
                    restored = self.run_route(now=reset, **options)
                    self.recommended(restored)
                    self.assertTrue(restored["t4"]["eligible"])

    def test_unreadable_ledger_does_not_block_delegation(self):
        with patch("mah.quota.connect_read_only", side_effect=PermissionError) as read:
            result = self.run_route(verbose=True)
            read.assert_called()
        self.recommended(result)
        self.assertEqual(result["quota"]["claude"]["state"], "unknown")

    def test_override_rejects_non_writable_routes_and_unknown_models(self):
        for model, adapter in (
            ("claude-sonnet-5-5-low", None), ("sonnet", "agy-print"), ("gpt-6.2-sol", None),
            ("gemini-pro-orchestrator", None), ("unclassified", "claude-print"),
            ("sonnet", "openai-api"), ("sonnet", "gui-terra"),
        ):
            with self.subTest(model=model, adapter=adapter):
                self.refused(self.run_route(override=model, adapter=adapter), "此 Worker 無法寫入")
        self.assertEqual(self.probes, [])
        self.recommended(self.run_route(override="sonnet", effort="low"))
        self.refused(self.run_route(override="sonnet", controller="claude"), "同家族、同額度池")

    def test_alternate_omitted_even_with_custom_picks(self):
        picks = (PickSpec("claude-sonnet", "low", option3=(PickSpec("claude-opus", "low"),)),)
        cells = tuple(replace(c, picks=picks) if c.task == "delegate_implement" else c for c in self.catalog.cells)
        with patch("mah.route.load_catalog", return_value=(replace(self.catalog, cells=cells), [])):
            self.recommended(self.run_route())

    def test_cli_read_only_with_and_without_existing_state(self):
        config = load_config(self.config)
        state = config.database.parent
        self.assertFalse(state.exists())
        code, result = self.run_cli("codex")
        self.assertEqual(code, 0)
        self.recommended(result)
        self.assertFalse(state.exists())

        state.mkdir()
        GrantLedger(config.database)
        before = {p.relative_to(state): sha256(p.read_bytes()).hexdigest() for p in state.rglob("*") if p.is_file()}
        self.assertIn(Path("ledger.sqlite3"), before)
        code, result = self.run_cli("claude")
        self.assertEqual(code, 30)
        self.refused(result, "同家族、同額度池")
        self.recommended(self.run_route(refresh=True))
        self.assertEqual(before, {p.relative_to(state): sha256(p.read_bytes()).hexdigest()
                                  for p in state.rglob("*") if p.is_file()})
        self.assertFalse(config.values["paths"]["worktree_root"].exists())
