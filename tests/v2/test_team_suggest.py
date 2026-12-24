"""Worker suggestions from the catalog, local settings and stored quota evidence. No program is ever started."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mah.cli import main
from mah.config import load_config
from mah.ledger import LedgerError
from mah.model_detect import CACHE_VERSION, cache_path
from mah.quota import QuotaState
from mah.team_suggest import suggest

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)


class SuggestCase(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.configure()
        for change in (patch("subprocess.Popen", side_effect=AssertionError("suggest must not start a program")),
                       patch("mah.team_suggest.ON_WINDOWS", True)):
            change.start()
            self.addCleanup(change.stop)

    def configure(self, enabled=("claude-print", "codex-exec"), extra=""):
        path = self.root / "harness.toml"
        path.write_text('[paths]\nstate_dir="state"\nworktree_root="worktrees"\n[adapters]\n'
                        f'enabled={json.dumps(list(enabled))}\n{extra}', encoding="utf-8")
        self.config = load_config(path)

    def suggest(self, **values):
        given = dict(controller="claude", parts=3, solo_minutes=40, parallel_minutes=15, now=NOW) | values
        return suggest(self.config, **given)

    def quota(self, *, age=1, **used):
        """Store what an earlier query recorded: {pool: used percent}."""
        path = cache_path(self.config)
        path.parent.mkdir(exist_ok=True)
        fetched = (NOW - timedelta(minutes=age)).isoformat()
        reset = (NOW + timedelta(hours=2)).isoformat()
        path.write_text(json.dumps(dict(version=CACHE_VERSION, quota={pool: dict(
            state="ok", fetched_at=fetched, windows=[dict(name="five_hour", used_percent=percent, resets_at=reset)])
            for pool, percent in used.items()})), encoding="utf-8")

    def adapters(self, result):
        return [worker["adapter"] for worker in result["workers"]]


class GainTests(SuggestCase):
    def test_every_cost_counts_and_no_gain_stays_local(self):
        for values, gain, action in ((dict(overhead_minutes=8, verify_minutes=7), 10, "propose"),
                                     (dict(overhead_minutes=14, verify_minutes=11), 0, "controller"),
                                     (dict(solo_minutes=26), 1, "propose"),
                                     (dict(parts=0), 15, "controller"), (dict(parts=1), 15, "controller")):
            with self.subTest(values=values):
                result = self.suggest(**values)
                self.assertEqual((result["gain_minutes"], result["action"]), (gain, action))
                self.assertEqual(bool(result["workers"]), action == "propose")
                self.assertTrue(result["reasons"] and result["message"])

    def test_invalid_estimates_are_refused(self):
        for values in (dict(parts=-1), dict(solo_minutes=-5), dict(parallel_minutes=1.5), dict(verify_minutes=True),
                       dict(overhead_minutes=None), dict(effort="extreme")):
            with self.subTest(values=values), self.assertRaises(LedgerError) as caught:
                self.suggest(**values)
            self.assertEqual(caught.exception.code, 2)


class QuotaTests(SuggestCase):
    def test_missing_expired_or_damaged_records_are_unknown(self):
        def states():
            return {worker["quota"] for worker in self.suggest()["workers"]}

        self.assertEqual(states(), {"unknown"})
        self.quota(claude=5, chatgpt=5, age=60)
        self.assertEqual(states(), {"unknown"})
        cache_path(self.config).write_text("{broken", encoding="utf-8")
        self.assertEqual(states(), {"unknown"})

    def test_known_quota_comes_before_a_separate_pool(self):
        self.quota(claude=10)
        result = self.suggest()
        # The second Worker does not move to a pool whose quota nobody has seen.
        self.assertEqual(self.adapters(result), ["claude-print", "claude-print"])
        self.assertEqual({(w["quota"], w["shared_pool"]) for w in result["workers"]}, {("ok", True)})

        self.quota(claude=10, chatgpt=20)
        self.assertEqual(self.adapters(self.suggest()), ["codex-exec", "claude-print"])
        self.quota(claude=10, chatgpt=95)
        self.assertEqual(self.adapters(self.suggest()), ["claude-print", "claude-print"])

    def test_tight_quota_is_offered_with_a_notice(self):
        self.quota(claude=95, chatgpt=95)
        for worker in self.suggest()["workers"]:
            self.assertEqual(worker["quota"], "tight")
            self.assertTrue(any("吃緊" in notice for notice in worker["notices"]))

    def test_used_up_pool_is_never_offered(self):
        self.quota(chatgpt=100)
        result = self.suggest()
        self.assertEqual(set(self.adapters(result)), {"claude-print"})
        self.assertTrue(any("已用完" in reason for reason in result["reasons"]))
        self.quota(claude=100, chatgpt=100, age=60)  # Still blocked: the recorded reset time has not come.
        result = self.suggest()
        self.assertEqual((result["action"], result["workers"]), ("controller", []))

    def test_a_cooling_pool_is_never_offered(self):
        until = (NOW + timedelta(minutes=30)).isoformat()
        cooling = {"chatgpt": QuotaState("chatgpt", "cooling", until=until, source="worker_failure")}
        with patch("mah.quota.derive_worker_cooldowns", return_value=cooling):
            result = self.suggest()
        self.assertEqual(set(self.adapters(result)), {"claude-print"})
        self.assertTrue(any("冷卻中" in reason for reason in result["reasons"]))

    def test_model_specific_limit_does_not_block_the_other_model(self):
        self.quota(claude=10)
        path = cache_path(self.config)
        data = json.loads(path.read_text(encoding="utf-8"))
        data["quota"]["claude"]["windows"].append(dict(
            name="weekly", used_percent=100, applies_to="sonnet", resets_at=(NOW + timedelta(days=2)).isoformat()))
        path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual({w["model"] for w in self.suggest(controller="gpt")["workers"]}, {"opus"})
        self.assertEqual(self.suggest(worker="sonnet")["action"], "controller")


class NamedTests(SuggestCase):
    def test_named_worker_uses_only_that_model(self):
        for name, adapter, model in (("Sonnet", "claude-print", "sonnet"), ("claude-opus", "claude-print", "opus"),
                                     ("GPT 6.1 Terra", "codex-exec", "gpt-6.1-terra"),
                                     ("terra", "codex-exec", "gpt-6.1-terra")):
            with self.subTest(name=name):
                result = self.suggest(worker=name)
                self.assertEqual([(w["adapter"], w["model"]) for w in result["workers"]], [(adapter, model)] * 2)

    def test_a_family_uses_its_recommended_model(self):
        self.assertEqual({w["model"] for w in self.suggest(worker="gpt")["workers"]}, {"gpt-6.2-sol"})

    def test_models_that_must_be_named_are_never_chosen(self):
        for controller in ("claude", "gpt", "gemini"):
            models = {w["model"] for w in self.suggest(controller=controller)["workers"]}
            self.assertEqual(models, {"sonnet", "gpt-6.2-sol"})

    def test_unusable_named_worker_is_not_replaced(self):
        # The last one is a Claude model, but that ID belongs to an adapter that cannot write.
        for name in ("neon", "gemini", "gemini-pro-orchestrator", "claude-sonnet-5-5-high"):
            with self.subTest(name=name):
                result = self.suggest(worker=name)
                self.assertEqual((result["action"], result["workers"]), ("controller", []))
                self.assertIn(name, result["message"])
                self.assertTrue(any("不能寫檔" in reason for reason in result["reasons"]))
        self.configure(["claude-print"])
        result = self.suggest(worker="terra")
        self.assertEqual((result["action"], result["workers"]), ("controller", []))
        self.assertTrue(any("沒有在本機設定啟用" in reason for reason in result["reasons"]))

    def test_unknown_names_ask_instead_of_guessing(self):
        for values, name in ((dict(worker="sonnet-99"), "sonnet-99"), (dict(worker=""), "「」"),
                             (dict(controller="mystery"), "mystery")):
            with self.subTest(values=values):
                result = self.suggest(**values)
                self.assertEqual((result["action"], result["workers"]), ("clarify", []))
                self.assertIn(name, result["message"])

    def test_effort_follows_the_request_the_catalog_and_the_local_limit(self):
        chosen = {w["adapter"]: w["effort"] for w in self.suggest()["workers"]}
        self.assertEqual(chosen, {"claude-print": "low", "codex-exec": "medium"})
        self.assertEqual({w["effort"] for w in self.suggest(effort="high")["workers"]}, {"high"})
        result = self.suggest(effort="xhigh")  # Above the default limits.max_effort.
        self.assertEqual((result["action"], result["workers"]), ("controller", []))
        self.assertTrue(any("xhigh" in reason for reason in result["reasons"]))
        self.configure(extra='[limits]\nmax_effort="low"\n')
        self.assertEqual({w["effort"] for w in self.suggest()["workers"]}, {"low"})


class CatalogTests(SuggestCase):
    def test_local_catalog_is_respected(self):
        path = self.root / "models.local.toml"
        path.write_text('schema_version = 1\n[[models]]\nkey = "claude-sonnet"\ndisplay = "Claude Sonnet"\n'
                        'family = "claude"\nstatus = "selectable"\ncost = "premium"\nbilling = "subscription"\n'
                        'efforts = ["low"]\naliases = ["sonnet"]\n'
                        'routes = [{ adapter = "claude-print", id = "sonnet", quota = "claude" }]\n', encoding="utf-8")
        self.assertEqual({w["model"] for w in self.suggest(controller="gpt", parts=2)["workers"]}, {"opus"})
        path.write_text("schema_version = 99\n", encoding="utf-8")
        self.assertTrue(any("models.local.toml" in reason for reason in self.suggest()["reasons"]))

    def test_an_id_with_an_effort_keeps_that_effort(self):
        (self.root / "models.local.toml").write_text(
            'schema_version = 1\n[[models]]\nkey = "claude-lab"\ndisplay = "Claude Lab"\nfamily = "claude"\n'
            'status = "recommended"\ncost = "premium"\nbilling = "subscription"\nefforts = ["low", "medium", "high"]\n'
            'routes = [{ adapter = "claude-print", id = "claude-lab-{effort}", quota = "claude" }]\n', encoding="utf-8")
        self.assertEqual({(w["model"], w["effort"]) for w in self.suggest(worker="claude-lab-high")["workers"]},
                         {("claude-lab-high", "high")})
        self.assertEqual(self.suggest(worker="claude-lab-high", effort="low")["workers"], [])


class CommandTests(SuggestCase):
    def cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = main(["--config", str(self.config.path), "team", "suggest", *args])
        return code, json.loads(out.getvalue())

    def test_command_defaults_and_no_side_effects(self):
        before = sorted(self.root.rglob("*"))
        code, result = self.cli("--controller", "claude", "--parts", "2", "--solo-minutes", "40",
                                "--parallel-minutes", "15")
        self.assertEqual((code, result["action"], result["gain_minutes"]), (0, "propose", 15))
        self.assertEqual(result.keys(), {"action", "gain_minutes", "workers", "reasons", "message", "next_step"})
        self.assertEqual(result["workers"][0].keys(), {"adapter", "model", "effort", "display", "pool", "quota",
                                                       "shared_pool", "notices"})
        self.assertIn("team prepare", result["next_step"])
        self.assertEqual(sorted(self.root.rglob("*")), before)

    def test_bad_arguments_are_refused(self):
        whole = ["--controller", "claude", "--parts", "2", "--solo-minutes", "40", "--parallel-minutes", "15"]
        for args in (whole[:6], [*whole, "--effort", "extreme"], [*whole, "--overhead-minutes", "-1"],
                     [*whole, "--parts", "two"]):
            with self.subTest(args=args):
                code, result = self.cli(*args)
                self.assertEqual(code, 2)
                self.assertTrue(result["error"])


if __name__ == "__main__":
    unittest.main()
