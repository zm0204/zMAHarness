"""Team consent text and single-worker CLI boundaries, entirely offline."""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mah.cli import main
from mah.config import load_config
from mah.db import transaction
from mah.delegate_card import delegate_card_text
from mah.delivery_artifact import DeliveryLimits
from mah.ledger import GrantLedger, bound_scope, digest, dump


def example_card():
    workers = [
        dict(participant="worker-1", adapter="fake", model="fake-api", effort="low",
             profile="offline-joint-v1", write_scope=["api.py"], depends=[], max_rounds=2, timeout_seconds=30),
        dict(participant="worker-2", adapter="fake", model="fake-ui", effort="medium",
             profile="offline-joint-v1", write_scope=["ui.py"], depends=["worker-1"], max_rounds=3, timeout_seconds=60),
    ]
    joint = dict(version=2, kind="team", task_id="menu", task="調整選單和查詢介面", baseline="a" * 64,
                 controller=dict(run_id="controller-" + "b" * 32, receipt_sha256="c" * 64, write_scope=["app.py"]),
                 shared=["contract.txt"], workers=workers, integration_timeout_seconds=60,
                 integration_acceptance_plan=[dict(test_id="menu-test", cwd_relative=".",
                                                   argv=["python", "-B", "-m", "unittest", "test_menu"])])
    return dict(card_id="team", repo_root="/example/menu", task_key="menu", ttl_minutes=45,
                trigger_ids=["T5"], prepare_mode="explicit", max_dispatches=5, allowed_templates=["delegate-implement"],
                allowed_targets=[dict(adapter=w["adapter"], model=w["model"], effort_max=w["effort"]) for w in workers],
                delivery_scope=dict(joint_task=joint, limits=asdict(DeliveryLimits()), policy={"modules": []}))


class TeamDisplayTests(unittest.TestCase):
    def test_team_consent_text(self):
        text = delegate_card_text(example_card())
        for phrase in (
            "/example/menu", "menu · 調整選單和查詢介面", "核准後有效 45 分鐘", "主控負責】app.py",
            "【worker-1】fake · 模型 fake-api · 思考程度 low", "CLI 版本 不適用（離線替身）",
            "負責修改　api.py", "【兩位 Worker 共同唯讀】app.py、contract.txt", "另可讀不可改　ui.py",
            "不必等其他人，最多 2 輪，單輪逾時 30 秒",
            "【worker-2】fake · 模型 fake-ui · 思考程度 medium",
            "負責修改　ui.py", "另可讀不可改　api.py",
            "須等 worker-1 的成果通過驗收，最多 3 輪，單輪逾時 60 秒",
            "合計最多 5 次", "最長共 240 秒", "含本機整合最長 300 秒", "事前未知，依 CLI 回報", "額度可能共用",
            "每一輪派工和整合都不再詢問", "一輪失敗", "不會自動重試", "有歧義的需求", "變更範圍",
            "最後是否採納並套用", "由 mah 在本機執行一次", "不送任何模型",
            'menu-test（工作目錄 .）["python", "-B", "-m", "unittest", "test_menu"]',
        ):
            self.assertIn(phrase, text)

        self.assertEqual(text.count("contract.txt"), 1)

    def test_disjoint_readonly(self):
        card = example_card()
        joint = card["delivery_scope"]["joint_task"]
        joint["shared"] = []
        joint["controller"]["write_scope"] = []
        text = delegate_card_text(card)
        self.assertIn("共同唯讀】無", text)
        self.assertIn("負責修改　api.py\n另可讀不可改　ui.py", text)
        self.assertIn("負責修改　ui.py\n另可讀不可改　api.py", text)

    def test_version_and_quota_notice_depend_on_service(self):
        card = example_card()
        workers = card["delivery_scope"]["joint_task"]["workers"]
        workers[1].update(adapter="claude-print", cli_version="0.0.0-test")
        self.assertIn("CLI 版本 0.0.0-test", delegate_card_text(card))
        self.assertNotIn("額度可能共用", delegate_card_text(card))


class TeamCommandTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.config = self.root / "harness.local.toml"
        self.config.write_text('[paths]\nstate_dir = "state"\n', encoding="utf-8")
        database = load_config(self.config).database
        database.parent.mkdir()
        self.ledger = GrantLedger(database)

    def cli(self, *args, expect=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--config", str(self.config), *args])
        self.assertEqual(code, expect, err.getvalue())
        return err.getvalue() if code else out.getvalue()

    def seed(self):
        # These rows exercise the CLI card / grant / Run lookup without executing a Worker.
        team = example_card()
        with transaction(self.ledger.database) as db:
            for kind in ("team", "round", "integration"):
                card = team.copy()
                if kind != "team":
                    joint = dict(version=2, kind=kind, task_id="menu", joint_card_id="team", joint_grant_id="origin")
                    if kind == "round":
                        joint.update(participant="worker-1", round=1)
                    else:
                        joint.update(integrated=True)
                    scope = team["delivery_scope"] | dict(joint_task=joint, snapshot=dict(run_id=kind))
                    card.update(card_id=kind, delivery_scope=scope, timeout_seconds=60, workspace_path="/example/work",
                                workspace_identity=[1, 2], task_sha256="d" * 64, max_dispatches=1)
                raw = dump(card)
                db.execute("""INSERT INTO cards VALUES (?, 'time', 'repo', 'menu', '["T5"]',
                           'explicit', ?, ?, 'APPROVED')""", (kind, raw, digest(raw)))
                if kind == "team":
                    continue
                db.execute("""INSERT INTO grants (grant_id,card_id,repo_root,status,approved_at,approved_via,
                           expires_at,allowed_templates,allowed_targets,max_dispatches,used_dispatches,dispatch_scope_json)
                           VALUES (?, ?, 'repo','EXHAUSTED','time','manual_cli','future','[]','[]',1,1,?)""",
                           (kind, kind, dump(bound_scope(card, digest(raw)))))
                db.execute("""INSERT INTO runs (run_id,grant_id,template,adapter,model_requested,state,repo_root,
                           workspace_kind,workspace_path,task_sha256,created_at) VALUES (?, ?, 'delegate-implement',
                           'fake','fake-model','DELIVERED','repo','worktree','path',?,'time')""",
                           (kind, kind, card["task_sha256"]))

    def test_joint_commands_identify_team_without_taking_over(self):
        self.seed()
        team, = json.loads(self.cli("joint", "list"))["tasks"]
        self.assertEqual((team["task_id"], team["kind"], team["next"]), ("menu", "team", "team_only"))
        for args in (("status",), ("status", "--controller", "fixture"), ("takeover", "--controller", "fixture")):
            view = json.loads(self.cli("joint", *args, "--task-id", "menu"))
            self.assertEqual({k: view[k] for k in team}, team)
            self.assertIn("team status --task-id menu", view["next_step"])
        for action in ("apply", "reject"):
            extra = ("--report-sha256", "0" * 64) if action == "apply" else ()
            error = self.cli("joint", action, "--task-id", "menu", "--decision-ref", "fixture",
                             "--reason", "測試", *extra, expect=10)
            self.assertIn("團隊任務", error)
        self.assertFalse((self.ledger.database.parent / "joint-locks").exists())

    def test_team_runs_block_generic_decisions_before_reading_files(self):
        self.seed()
        path = self.root / "decision.json"
        with patch("mah.delivery_service.DeliveryService.command", side_effect=AssertionError):
            for kind in ("round", "integration"):
                for command, decision in (("reject", "reject"), ("reject-result", "reject"),
                                          ("accept", "accept"), ("accept", "accept_and_apply")):
                    with self.subTest(kind=kind, decision=decision, command=command):
                        path.write_text(dump(dict(decision=decision)), encoding="utf-8")
                        self.assertIn("團隊 Run", self.cli(command, kind, "--decision-file", str(path), expect=10))
                self.assertEqual(self.ledger.get_run(kind)["acceptance_status"], "PENDING")

    def test_derived_cards_can_be_shown_and_collect_resolves_the_run(self):
        self.seed()
        with patch("mah.delivery_service.DeliveryService.command", return_value=({"called": True}, 0)):
            for kind in ("round", "integration"):
                self.assertIn("沿用團隊卡 team 的授權 origin", self.cli("card", "show", kind))
                self.assertTrue(json.loads(self.cli("collect", kind))["called"])

    def test_generic_card_command_rejects_team(self):
        path = self.root / "card.json"
        path.write_text(dump(example_card()), encoding="utf-8")
        self.assertIn("團隊", self.cli("card", "create", "--file", str(path), expect=2))
        self.assertIsNone(self.ledger.get_card("team"))
