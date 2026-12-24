"""End-to-end team commands with local Git projects and synthetic processes only."""
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import re
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_claude_write
import test_joint_claude
from test_team_service import TeamCase
from mah.cli import main
from mah.config import load_config
from mah.ledger import dump


DECISION = ("--decision-ref", "final:reviewed", "--reason", "作者確認")


class ManagedTeamCommands(unittest.TestCase):
    def test_two_fake_claude_writers_report_each_round_then_apply(self):
        joint = test_joint_claude.JointClaudeTests()
        self.addCleanup(joint.doCleanups)
        joint.setUp()
        f = joint.fixture
        paths = {"worker-1": "answer.txt", "worker-2": "local.txt"}
        rounds = [("worker-1", 1, "draft\n", 101, 0.01),
                  ("worker-1", 2, "42\n", 202, 0.02),
                  ("worker-2", 1, "42\n", 303, 0.03)]
        launched = []
        # Feed each round's file and measured usage through the Python stand-in's
        # event stream. The real adapter must seal those metrics before reporting.
        script = test_claude_write.FAKE_CLAUDE.replace('"answer.txt"', 'config["path"]')
        script = script.replace('"unused/../answer.txt"', '"unused/../" + config["path"]')
        script = script.replace(r'b"42\n"', 'config["value"].encode()')
        script = script.replace('\nemit(final)', '\nfinal.update(config["billing"])\nemit(final)')
        f.script.write_text(script, encoding="utf-8")

        def spawn(argv, **options):
            if argv[0] == str(f.exe):
                return f.spawn(argv, **options)  # The version request also runs only the Python stand-in.
            args = list(argv)
            self.assertIs(options["shell"], False)
            index = args.index(str(f.exe))
            self.assertEqual(tuple(args[index + 1:-1]), test_claude_write.WRITE_FLAGS)
            run = json.loads(args[-1])["properties"]["run_id"]["const"]
            role, number, value, tokens, cost = rounds[len(launched)]
            launched.append(run)
            result = dict(schema_version="2.0", run_id=run, template="delegate-implement", status="completed",
                          summary=f"{role} revision {number}", blocked_reason=None, open_questions=["Upgrade?"],
                          template_payload=dict(changed_files=[paths[role]], commands_run=[], notes="legacy format"))
            settings = dict(scenario="success", init={}, attempts=[], result=result, workspace=str(options["cwd"]),
                            version=joint.version, create=False, path=paths[role], value=value,
                            billing=dict(usage=dict(total_tokens=tokens), total_cost_usd=cost))
            joint.settings.write_text(dump(settings), encoding="utf-8")
            args[index:index + 1] = [sys.executable, "-I", "-B", str(f.script)]
            return subprocess.Popen(args, **options)

        def command(action, *args):
            code, out, err = f.cli("team", action, "--task-id", "managed", "--controller-id", "lead", *args)
            self.assertEqual(code, 0, (action, out, err))
            return json.loads(out)

        joint.spawn.side_effect = spawn
        task, plan, workers = (f.root / name for name in ("task.md", "plan.json", "workers.json"))
        task.write_bytes(joint.task)
        joint.plan.append(dict(test_id="local", argv=[sys.executable, "-I", "-B", "-c",
                          "from pathlib import Path; assert Path('local.txt').read_bytes() == b'42\\n'"]))
        for check in joint.plan:
            check["argv"][-1] += (f"; import sys; print('first'); print('skip\\n' * 50); "
                                  f"print('done-{check['test_id']}'); print('trace-{check['test_id']}', file=sys.stderr)")
        plan.write_text(dump(joint.plan), encoding="utf-8")
        workers.write_text(dump([dict(participant=role, write_scope=[path], adapter="claude-print",
                                      model="sonnet", effort="low", max_rounds=2)
                                 for role, path in paths.items()]), encoding="utf-8")
        proposal = command("prepare", "--repo", f.repo, "--task-file", task, "--plan-file", plan,
                           "--workers-file", workers, "--controller-file", "api.txt", "--shared-file", "shared.txt")
        joint.cli("grant", "approve", proposal["card_id"], "--sha", proposal["card_sha256"], "--via", "codex_prompt")
        for role, number, *_ in rounds:
            run = command("dispatch", "--worker", role, "--round", number)["run_id"]
            self.assertEqual(launched[-1], run)
            received = command("accept-worker", "--run-id", run)
            self.assertIn(run, command("status")["review_reminder"])
            self.assertEqual((received["total_tokens"], received["cost_usd"]), rounds[len(launched) - 1][3:])
            self.assertEqual(received["boundary_attempts"], 0)
            statement = received["worker_statement"]
            self.assertEqual(statement["source"], "Worker 自述")
            self.assertEqual(statement["summary"], f"{role} revision {number}")
            self.assertIn("legacy format", statement["risks"])
            self.assertEqual(statement["open_questions"], ["Upgrade?"])
            self.assertEqual(statement["boundary_attempts"], 0)
        (Path(proposal["controller_workspace"]) / "api.txt").write_bytes(b"new\n")
        with self.subTest("整合前提醒"):
            guidance = command("status")
            self.assertIn("integrate", guidance["next_step"])
            self.assertIn("Worker 自述", guidance.get("message", ""))
        self.assertEqual(command("integrate")["gate"], "ready")
        tests = command("accept")["tests"]
        self.assertEqual([t["test_id"] for t in tests], ["both", "local"])
        for test in tests:
            self.assertEqual(test["status"], "passed")
            for stream, marker in (("stdout", "done-"), ("stderr", "trace-")):
                log = Path(test[stream + "_path"])
                self.assertTrue(log.is_absolute())
                self.assertEqual(sha256(log.read_bytes()).hexdigest(), test[stream + "_sha256"])
                self.assertIn(marker + test["test_id"], test[stream + "_tail"])
            self.assertNotIn("first", test["stdout_tail"])
        report = command("report")
        self.assertIn("Worker 自述（不算驗收）", report["text"])
        self.assertIn("沒有正式異議，Worker 自述另有 6 則，見各輪", report["text"])
        self.assertIn("風險：legacy format", report["text"])
        self.assertIn("未解問題：Upgrade?", report["text"])
        self.assertGreaterEqual(report["text"].count("+1 / -1 行"), 3)
        artifact = Path(report["patch_path"])
        self.assertTrue(artifact.is_absolute())
        self.assertIn(sha256(artifact.read_bytes()).hexdigest(), report["text"])
        self.assertNotIn(str(artifact), report["text"])
        lines = [line for line in report["text"].splitlines() if " tokens" in line]
        self.assertEqual(len(lines), len(rounds))
        for line, (_, number, _, tokens, cost) in zip(lines, rounds):
            self.assertIn(f"第 {number} 輪", line)
            self.assertIn(f"{tokens} tokens", line)
            self.assertIn(f"{cost} 美元", line)
        joint.assert_source()
        command("apply", "--report-sha256", report["report_sha256"], *DECISION)
        expected = joint.original | {"api.txt": b"new\n", "answer.txt": b"42\n", "local.txt": b"42\n"}
        self.assertEqual({p.name: p.read_bytes() for p in f.repo.iterdir() if p.is_file()}, expected)
        self.assertEqual(command("status")["stage"], "completed")
        self.assertEqual(len(launched), len(rounds))


class Terminal(StringIO):
    def isatty(self):
        return True


class TeamCommandTests(TeamCase):
    def test_joint_help_explains_options_without_opening_a_ledger(self):
        for action, words in (("prepare", ("專案根目錄", "任務原文", "有效分鐘數")),
                              ("handoff", ("接手主控", "交接的唯一代號")),
                              ("takeover", ("共同開發任務代號",)), ("reject", ("決定理由",))):
            with self.subTest(action=action), redirect_stdout(StringIO()) as out:
                with self.assertRaises(SystemExit) as stop:
                    main(["--config", str(self.config), "joint", action, "--help"])
                self.assertEqual(stop.exception.code, 0)
                for word in words:
                    self.assertIn(word, out.getvalue())
        self.assertFalse(load_config(self.config).database.exists())

    def terminal(self, *args, challenge, report=None, wrong=False):
        output, errors = Terminal(), Terminal()

        def reply(prompt):
            if report:
                shown = output.getvalue() + errors.getvalue()
                self.assertIn(str(self.repo).casefold(), shown.casefold())
                self.assertIn(report["text"], shown)
                self.assertIn(report["report_sha256"], shown)
            match = re.search(re.escape(challenge) + r" [A-F0-9]{8}", prompt)
            self.assertIsNotNone(match, prompt)
            return "incorrect" if wrong else match.group()

        with (redirect_stdout(output), redirect_stderr(errors), patch("sys.stdin", Terminal()),
              patch("builtins.input", side_effect=reply) as answer):
            code = main(["--config", str(self.config), *args])
        answer.assert_called_once()
        self.assertEqual(code, 10 if wrong else 0, (output.getvalue(), errors.getvalue()))

    def manual_config(self):
        with self.config.open("a", encoding="utf-8") as handle:
            handle.write('[approval]\nmode="manual_cli"\n')

    def ready(self, manual_card=False):
        original = self.config.read_bytes()
        if manual_card:
            self.manual_config()
        proposal = self.prepare()
        approve = ("grant", "approve", proposal["card_id"], "--sha", proposal["card_sha256"], "--via")
        if manual_card:
            self.terminal(*approve, "manual_cli", challenge="APPROVE " + proposal["card_id"])
            self.config.write_bytes(original)
        else:
            self.cli(*approve, "codex_prompt")
        self.round(1, "worker-1", {"one.txt": "one\n"})
        self.round(1, "worker-2", {"two.txt": "two\n"})
        (Path(proposal["controller_workspace"]) / "main.txt").write_bytes(b"main\n")
        self.call("integrate")
        self.call("accept")
        return self.call("report")

    def assert_project(self, applied=False):
        for name in ("one", "two", "main"):
            self.assertEqual((self.repo / (name + ".txt")).read_bytes(), (name + "\n").encode() if applied else b"base\n")

    def check_terminal(self, manual_card, choice):
        report = self.ready(manual_card)
        if not manual_card:
            self.manual_config()
        args = (*DECISION, "--report-sha256", report["report_sha256"])
        for action in ("apply", "reject"):
            with self.subTest(action=action), patch("sys.stdin", StringIO()):
                self.assertIn("終端", self.call(action, *args, code=10)["error"])
                self.terminal("team", action, *self.common, *args, challenge=action.upper() + " sample",
                              report=report, wrong=True)
                self.assertEqual(self.call("status")["stage"], "awaiting_decision")
                self.assert_project()
        self.terminal("team", choice, *self.common, *args, challenge=choice.upper() + " sample", report=report)
        self.assertEqual(self.call("status")["stage"], "completed" if choice == "apply" else "rejected")
        self.assert_project(applied=choice == "apply")

    def test_original_manual_card_requires_terminal_even_after_config_change(self):
        self.check_terminal(True, "apply")

    def test_current_manual_config_requires_terminal_even_for_prompt_card(self):
        self.check_terminal(False, "reject")

    def test_missing_wrong_and_superseded_report_show_the_latest_hash(self):
        old = self.ready()["report_sha256"]
        notes = self.json_file({"controller": [dict(test_id="local", status="passed")]})
        latest = self.call("report", "--self-tests-file", notes)["report_sha256"]
        self.assertNotEqual(old, latest)
        self.assertEqual(self.call("report")["report_sha256"], latest)
        self.assertEqual(self.call("report", "--self-tests-file", notes)["report_sha256"], latest)
        for action in ("apply", "reject"):
            for value in (None, "0" * 64, latest[:12], old):
                with self.subTest(action=action, value=value):
                    args = () if value is None else ("--report-sha256", value)
                    expected = 2 if action == "apply" and value is None else 10
                    result = self.call(action, *args, *DECISION, code=expected)
                    if expected == 10:
                        self.assertIn(latest, dump(result))
                    self.assertEqual(self.call("status")["stage"], "awaiting_decision")
                    self.assert_project()
        self.call("reject", "--report-sha256", latest, *DECISION)
        self.assertEqual(self.call("status")["stage"], "rejected")
        self.assert_project()

    def test_each_delivery_command_checks_the_original_controller(self):
        self.start()
        for action in ("accept", "report", "apply", "reject", "recover"):
            extra = (*DECISION, "--report-sha256", "0" * 64) if action in ("apply", "reject") else ()
            with self.subTest(action=action):
                error = self.call(action, "--controller-id", "stranger", *extra, code=10)["error"]
                self.assertIn("主控", error)
        self.assertFalse(self.call("status")["runs"])

    def test_sandbox_redirect_blocks_before_opening_the_ledger(self):
        with patch("mah.preflight.sandbox_redirect_detected", return_value=True):
            for action in ("accept", "apply", "recover"):
                extra = (*DECISION, "--report-sha256", "0" * 64) if action == "apply" else ()
                with self.subTest(action=action):
                    self.assertIn("沙盒", self.call(action, *extra, code=14)["error"])
                    self.assertFalse(load_config(self.config).database.exists())

    def test_wrong_command_family_identifies_the_correct_task_kind(self):
        self.prepare()
        with redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()):
            code = main(["--config", str(self.config), "joint", "accept", "--task-id", "sample"])
        self.assertEqual(code, 10)
        self.assertIn("團隊", err.getvalue())
        self.assertEqual(json.loads(self.cli("joint", "status", "--task-id", "sample"))["next"], "team_only")
        plan = self.json_file([dict(test_id="smoke", argv=[sys.executable, "-I", "-B", "-c", "pass"])])
        self.cli("joint", "prepare", "--task-id", "pair", "--repo", self.repo, "--task-file", self.task,
                 "--plan-file", plan, "--controller-file", "main.txt", "--worker-file", "one.txt")
        error = self.cli("team", "accept", "--task-id", "pair", "--controller-id", "lead", code=10)
        self.assertIn("mah joint", error["error"])

    def test_json_diagnostics_name_the_field_and_expected_value(self):
        with patch.dict(self.workers[0]):
            del self.workers[0]["write_scope"]
            self.assertIn("write_scope", self.prepare(code=2)["error"])
        bad = self.prepare(plan=[dict(test_id="check", argv="not a list")], code=2)
        self.assertIn("argv", bad["error"])
        self.assertRegex(bad["error"], "list|陣列|清單")
        self.start()
        body = self.json_file(dict(kind="requirement", detail="Keep ordering", approval_ref="brief"))
        self.assertIn("summary", self.call("post", "--request-id", "brief", "--body-file", body, code=2)["error"])
        self.assertEqual(self.call("status")["discussion"]["messages"], [])
        bad = self.json_file({"controller": [dict(test_id="check", status="ok")]})
        error = self.call("report", "--self-tests-file", bad, code=2)["error"]
        self.assertIn("status", error)
        self.assertIn("passed", error)

    def test_invalid_edit_and_reader_fields_never_reserve_a_run(self):
        self.start()
        for data in (b"null", b'{"one.txt":"\\ud800"}', b'{"one.txt":"a","one.txt":"b"}'):
            path = self.json_file({})
            path.write_bytes(data)
            error = self.call("dispatch", "--worker", "worker-1", "--round", 1, "--edits-file", path, code=2)
            self.assertRegex(error["error"], "one.txt|edits-file")
        body = dict(kind="contract", summary="Index", detail="One entry per row", readers="worker-1",
                    approval_ref="brief")
        error = self.call("post", "--request-id", "spec", "--body-file", self.json_file(body), code=2)
        self.assertIn("readers", error["error"])
        self.assertEqual(self.call("status")["runs"], [])
