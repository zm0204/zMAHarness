"""Imported excerpts in managed replies and synthetic team rounds."""
from datetime import timedelta
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from mah import joint_service, worker_result
from mah.cleanup import cleanup
from mah.import_echo import Excerpts
from test_import_context import ImportContextCase
import test_joint_claude
import test_worker_result_flows


TEXT = "CANARY sample reference for testing"
MARK = "【匯入1#1】"
REMINDER = "這是提醒，不是錯誤，不影響能不能採納"
WIDE = "ＣＡＮＡＲＹ\nsample  referencefor testing"


class EchoTests(ImportContextCase):
    def bind(self, case):
        self.config = case.fixture.root / "harness.local.toml"
        self.state = case.ledger.database.parent
        self.db = self.state / "external-import/reviews.sqlite3"
        return self.review(data="Goal: " + TEXT)

    def test_managed_reply_sealed_and_reported_only_by_reference(self):
        case = test_joint_claude.JointClaudeTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        card = case.prepare(import_refs=[self.bind(case)])
        case.configure_worker(card, status="partial")
        config = json.loads(case.settings.read_bytes())
        reply = config["result"]
        reply.update(summary="before " + TEXT, blocked_reason=TEXT, open_questions=[WIDE])
        reply["template_payload"]["notes"] = TEXT + " after"
        case.settings.write_text(json.dumps(config), encoding="utf-8")
        case.approve(card)

        def spawn(argv, **options):
            if argv[0] == str(case.fixture.exe):
                return case.fixture.spawn(argv, **options)
            args = list(argv)
            self.assertIn(TEXT.encode(), Path(args[args.index("--prompt-file") + 1]).read_bytes())
            index = args.index(str(case.fixture.exe))
            args[index:index + 1] = [sys.executable, "-I", "-B", str(case.fixture.script)]
            return subprocess.Popen(args, **options)

        case.spawn.side_effect = spawn
        case.dispatch()
        (Path(card["controller_workspace"]) / "api.txt").write_bytes(b"new\n")
        received = joint_service.accept_worker(*case.args)
        joint_service.integrate(*case.args)
        joint_service.accept(*case.args)
        report = joint_service.report(*case.args)
        self.assert_private(TEXT)
        self.assert_private("ＣＡＮＡＲＹ")
        statement = received["worker_self_report"]
        self.assertEqual(statement["summary"], "before " + MARK)
        self.assertEqual(statement["risks"], MARK + " after")
        self.assertEqual(statement["open_questions"], [MARK])
        self.assertIn(MARK, report["text"])
        folder = case.fixture.directory
        for path in (folder / "result.json", folder / "delivery" / case.fixture.run_id / "evidence/result.json"):
            self.assertEqual(json.loads(path.read_bytes())["blocked_reason"], MARK)

    def test_team_posts_and_intentional_file_edit(self):
        ref = self.review(data="Goal: " + TEXT)
        self.approve(self.propose(ref))
        self.publish(dict(kind="requirement", summary="Check", detail="Check", approval_ref="approved"), "spec")
        post = dict(kind="message", parent="sample:1", summary=TEXT, detail=WIDE)
        received = self.round(1, "worker-1", {"one.txt": TEXT}, posts=[post])
        self.assertTrue(received["received"])
        folder = self.manager.root / received["run_id"]
        saved = json.loads((folder / "posts.json").read_bytes())["posts"][0]
        self.assertEqual((saved["summary"], saved["detail"]), (MARK, MARK))
        self.assertEqual(received["import_file_matches"], [{"path": "one.txt", "reference": MARK}])
        self.assertEqual((Path(received["patch_path"]).parent / "candidate/one.txt").read_text(), TEXT)
        self.assertNotIn(TEXT.encode(), self.ledger.database.read_bytes())

    def team_until_report(self):
        self.approve(self.propose(self.review(data="Goal: " + TEXT)))
        self.controller = Path(self.call("status")["controller_workspace"])
        self.round(1, "worker-1", {"one.txt": "see " + WIDE + "\n"})
        self.round(1, "worker-2", {"two.txt": "clean\n"})
        (self.controller / "main.txt").write_bytes(b"main\n")
        self.call("integrate")
        self.call("accept")

    def apply_team(self, report):
        self.call("apply", "--report-sha256", report["report_sha256"], "--decision-ref", "final:yes", "--reason", "同意")
        self.assertEqual((self.repo / "two.txt").read_bytes(), b"clean\n")

    def test_team_report_names_the_file_and_reference_without_blocking(self):
        self.team_until_report()
        report = self.call("report")
        first, second = report["text"].split("【worker-1（fake）】")[1].split("【worker-2（fake）】")
        self.assertIn(REMINDER, first)
        self.assertIn(f"one.txt　{MARK}", first)
        self.assertNotIn("匯入原文", second.split("【討論摘要】")[0])
        self.assertNotIn(TEXT, report["text"])
        self.assertEqual(report["blockers"], [])
        self.assertEqual(report, self.call("report"))
        # A pinned report stays readable and adoptable even if the originals cannot be compared again.
        with patch("mah.import_echo.file_matches", side_effect=AssertionError("compared again")):
            self.assertEqual(report["text"], self.call("report")["text"])
            self.apply_team(report)
        self.assert_private_records()

    def assert_private_records(self):
        self.assertNotIn(TEXT.encode(), self.ledger.database.read_bytes())
        for path in self.manager.root.glob("*/joint/*.json"):
            self.assertNotIn(TEXT, path.read_text(encoding="utf-8"))

    def test_only_text_left_in_the_final_file_is_reported(self):
        self.workers[0]["max_rounds"] = 2
        self.approve(self.propose(self.review(data="Goal: " + TEXT)))
        self.controller = Path(self.call("status")["controller_workspace"])
        self.assertIn("import_file_matches", self.round(1, "worker-1", {"one.txt": TEXT}))
        self.assertNotIn("import_file_matches", self.round(2, "worker-1", {"one.txt": "rewritten"}))
        self.round(1, "worker-2", {"two.txt": "clean"})
        (self.controller / "main.txt").write_bytes(b"main\n")
        self.call("integrate")
        self.call("accept")
        self.assertNotIn(REMINDER, self.call("report")["text"])

    def test_earlier_team_report_is_returned_unchanged(self):
        self.team_until_report()
        with patch("mah.import_echo.file_matches", return_value={}):
            old = self.call("report")
        self.assertNotIn(REMINDER, old["text"])
        self.assertEqual(old, self.call("report"))
        self.apply_team(old)

    def joint(self, action, *args):
        output = self.cli("joint", action, "--task-id", "sample", *args)
        return json.loads(output) if output else None

    def joint_until_report(self):
        card = self.propose(self.review(data="Goal: " + TEXT), team=False)
        self.approve(card)
        self.joint("dispatch", "--task-file", self.task, "--edits-file", self.json_file({"one.txt": TEXT + "\n"}))
        self.assertEqual(self.joint("accept-worker")["import_file_matches"], [dict(path="one.txt", reference=MARK)])
        (Path(card["controller_workspace"]) / "main.txt").write_bytes(b"main\n")
        self.joint("integrate")
        self.joint("accept")

    def test_single_worker_report_names_the_file_and_stays_adoptable(self):
        self.joint_until_report()
        report = self.joint("report")
        section = report["text"].split("【Worker】")[1].split("【本機整合】")[0]
        self.assertIn(REMINDER, section)
        self.assertIn(f"one.txt　{MARK}", section)
        self.assertNotIn(TEXT, report["text"])
        self.assertEqual(report["blockers"], [])
        self.assertEqual(report["report_sha256"], self.joint("report")["report_sha256"])
        self.joint("apply", "--report-sha256", report["report_sha256"], "--decision-ref", "final:yes", "--reason", "同意")
        self.assertEqual((self.repo / "one.txt").read_text(), TEXT + "\n")
        self.assert_private_records()

    def test_earlier_single_worker_report_is_returned_unchanged(self):
        self.joint_until_report()
        with patch("mah.import_echo.file_matches", return_value={}):
            old = self.joint("report")
        again = self.joint("report")
        self.assertEqual((old["text"], old["report_sha256"]), (again["text"], again["report_sha256"]))
        self.assertNotIn(REMINDER, old["text"])
        # A new summary is a new report, so it uses the current format.
        stored, = self.manager.root.glob("*/joint/*.json")
        summary = json.loads(stored.read_bytes())["receipt"]["summary"] | dict(risks=["新風險"])
        self.assertIn(REMINDER, self.joint("report", "--summary-file", self.json_file(summary))["text"])

    def test_short_phrases_and_duplicate_keys(self):
        excerpts = Excerpts([["short phrase"], ["ordinary", TEXT]])
        self.assertEqual(excerpts.text("short phrase " + WIDE), "short phrase 【匯入2#2】")
        duplicate = b'{"posts":[],"posts":[' + json.dumps(WIDE).encode() + b']}'
        frame = excerpts.frame(duplicate)
        self.assertEqual(frame.count(b'"posts"'), 2)
        self.assertIn("【匯入2#2】".encode(), frame)
        self.assertNotIn(TEXT.encode(), excerpts.frame(b"bad " + TEXT.encode()))

    def test_managed_failed_round_keeps_only_references_through_cleanup(self):
        team = test_worker_result_flows.ManagedTeam()
        self.addCleanup(team.doCleanups)
        team.setUp()
        ref = self.bind(team.joint)
        command = team.command
        with patch.object(team, "command", side_effect=lambda *a: command(*a, "--import-ref", ref)):
            team.start()
        post = dict(kind="message", parent="managed:1", summary=TEXT)
        team.dispatch("worker-1", 1, code=30, status="failed", changes=dict(blocked_reason=TEXT, posts=[post]))
        manager, run = team.f.manager, team.launched[-1]
        kept = json.loads((manager.root / run / worker_result.OUTPUT_FILE).read_bytes())
        self.assert_private(TEXT)
        self.assertEqual(kept["content"]["blocked_reason"], MARK)
        self.assertEqual(kept["unpublished_posts"][0]["summary"], MARK)
        with patch.object(manager.ledger, "clock", return_value=manager.ledger.clock() + timedelta(days=60)):
            entry, = cleanup(manager, team.joint.config, apply=True)["tasks"]
        self.assertEqual(entry["action"], "deleted")
        self.assertNotIn(TEXT, str(entry))
        self.assert_private(TEXT)
