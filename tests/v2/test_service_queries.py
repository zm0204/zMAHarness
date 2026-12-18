from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
import importlib
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from mah import cli
from mah.config import load_config
from mah.ledger import LedgerError
from mah.preflight import NOT_A_GIT_REPOSITORY
from mah.service import api
import test_route


class QueryTests(unittest.TestCase):
    def setUp(self):
        env = test_route.RouteTests()
        env.setUp()
        self.addCleanup(env.doCleanups)
        subprocess.run(["git", "init", "-q", str(env.repo)], check=True)
        self.cfg = env.cfg_path
        self.repo = env.repo
        self.bad = env.root / "bad.toml"
        self.bad.write_text("[", encoding="utf-8")
        self.db = load_config(self.cfg).database
        self.db.parent.mkdir(exist_ok=True)
        with sqlite3.connect(self.db) as db:
            db.execute("CREATE TABLE sentinel (id INTEGER)")
        db.close()
        self.original = self.db.read_bytes()
        self.addCleanup(lambda: self.assertEqual(self.db.read_bytes(), self.original))

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return env.now

        patches = env._all_ok_env()
        self.git = self.enterContext(patches[0])
        for mock in patches[1:-1]:
            self.enterContext(mock)
        quotas = self.enterContext(patches[-1])
        self.enterContext(patch("mah.quota.get_quota_states", quotas))
        self.enterContext(patch("mah.route.login_reasons", return_value=[]))
        self.enterContext(patch("mah.model_detect.claude_login_reasons", return_value=[]))
        self.enterContext(patch("mah.model_detect.query_cli_version", return_value="unknown"))
        for module in ("mah.route", "mah.model_detect"):
            self.enterContext(patch(module + ".datetime", Clock))
        for target in ("socket.socket.connect", "socket.getaddrinfo", "subprocess.Popen"):
            blocked = self.enterContext(patch(target, side_effect=AssertionError(target)))
            self.addCleanup(blocked.assert_not_called)
        self.check = ["preflight", "--repo", str(self.repo), "--adapter", "agy-print"]
        self.route = ["route", "--repo", str(self.repo), "--task", "review", "--level", "standard",
                      "--mode", "bundle", "--controller", "codex"]
        self.none = ["route", "--repo", str(self.repo), "--task", "research", "--level", "light",
                     "--mode", "worktree", "--controller", "claude"]
        self.agy = env.agy

    def invoke(self, args, config=None):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--config", str(config or self.cfg), *args])
        return code, out.getvalue(), err.getvalue()

    def test_success_reports_and_single_query(self):
        config = load_config(self.cfg)
        cases = [
            (self.check, "preflight", "mah.preflight.preflight",
             lambda: api.preflight(self.repo, "agy-print", self.cfg)),
            (self.route, "route", "mah.route.route",
             lambda: api.route(self.repo, task="review", level="standard", mode="bundle",
                               controller="codex", config_path=self.cfg)),
            (["models", "--refresh", "--all"], "models", "mah.model_detect.models_report",
             lambda: api.models(config, refresh=True, include_all=True)),
        ]
        for args, name, core, query in cases:
            with self.subTest(name=name):
                with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                    report = query()
                self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))
                self.assertIsInstance(report, dict)
                module, function = core.rsplit(".", 1)
                implementation_fn = getattr(importlib.import_module(module), function)
                with (patch.object(api, name, wraps=getattr(api, name)) as service,
                      patch(core, wraps=implementation_fn) as implementation):
                    code, stdout, stderr = self.invoke(args)
                service.assert_called_once()
                implementation.assert_called_once()
                self.assertEqual((code, json.loads(stdout), stderr), (0, report, ""))
                if name == "models":
                    self.assertEqual(implementation.call_args.kwargs, {"refresh": True, "include_all": True})

    def test_route_options_are_forwarded(self):
        options = ["--override", "example", "--effort", "high", "--card-effort", "medium",
                   "--adapter", "agy-print", "--refresh", "--verbose"]
        with patch("mah.route.route", return_value={"ok": False}) as core:
            self.assertEqual(self.invoke(self.route + options), (30, '{"ok": false}\n', ""))
        core.assert_called_once_with(
            self.repo, task="review", level="standard", mode="bundle", controller="codex",
            config_path=self.cfg, override="example", effort="high", card_effort="medium",
            adapter="agy-print", refresh=True, verbose=True,
        )

    def test_failure_reports(self):
        for args, config in [(self.check, self.bad), (self.route, self.bad), (self.none, self.cfg)]:
            with self.subTest(args=args):
                code, stdout, stderr = self.invoke(args, config)
                self.assertEqual((code, stderr), (30, ""))
                self.assertFalse(json.loads(stdout)["ok"])
        self.git.return_value = (None, NOT_A_GIT_REPOSITORY)
        code, stdout, stderr = self.invoke(self.check)
        self.assertEqual((code, stderr), (30, ""))
        self.assertIn(NOT_A_GIT_REPOSITORY, json.loads(stdout)["reasons"])
        self.git.return_value = (str(self.repo), None)
        self.agy.unlink()
        code, stdout, stderr = self.invoke(self.check)
        self.assertEqual((code, stderr), (30, ""))
        self.assertFalse(json.loads(stdout)["adapter_executable_found"])

    def test_models_config_errors_and_warnings(self):
        self.assertEqual(self.invoke(["models"], self.bad),
                         (2, "", "錯誤：無法讀取設定檔，請檢查 UTF-8 與 TOML 語法\n"))
        with patch("mah.cli.load_config") as load, patch("mah.model_detect.models_report", return_value={}):
            load.return_value.warnings = ["first", "second"]
            self.assertEqual(self.invoke(["models"]), (0, "{}\n", "警告：first\n警告：second\n"))
            load.assert_called_once_with(self.cfg)

    def test_exceptions_reach_cli_unchanged(self):
        for exc, code in [(LedgerError(17, "example"), 17), (ValueError("example"), 2)]:
            with patch("mah.preflight.preflight", side_effect=exc):
                with self.assertRaises(type(exc)) as caught:
                    api.preflight(self.repo, "agy-print", self.cfg)
                self.assertIs(caught.exception, exc)
                self.assertEqual(self.invoke(self.check), (code, "", "錯誤：example\n"))


class ImportTests(unittest.TestCase):
    def test_cold_import_is_lazy(self):
        script = """
import sys
from unittest.mock import patch
with patch("sqlite3.connect") as connect, patch("subprocess.Popen") as popen:
    import mah.service.api
    connect.assert_not_called()
    popen.assert_not_called()
    assert not {"mah.cli", "mah.route", "mah.preflight", "mah.model_detect"}.intersection(sys.modules)
"""
        result = subprocess.run([sys.executable, "-B", "-c", script], capture_output=True,
                                cwd=Path(__file__).resolve().parents[2])
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""))
