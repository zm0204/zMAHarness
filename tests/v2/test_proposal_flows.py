"""codex-exec as a proposal Worker through the public joint and team commands. No real model is called.

The stand-in prints the same JSONL events as `codex exec --json` and is started by the real launcher,
inside the real process containment. Only the installed CLI's own feature and login probes are replaced.
"""
from contextlib import contextmanager, redirect_stderr
from datetime import timedelta
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mah import cli, proposal, team_plan, worker_result
from mah.adapters import codex_probe
from mah.adapters.claude_print import ClaudePrintAdapter
from mah.adapters.codex_exec import DISABLED_FEATURES, LAST_MESSAGE_FILE, SCHEMA_FILE, CodexExecAdapter
from mah.catalog import load_repo_catalog
from mah.cleanup import cleanup
from mah.config import load_config
from mah.db import transaction
from mah.ledger import GrantLedger, LedgerError
from mah.run_manager import RunManager
from test_import_context import ImportContextCase
from test_team_dev_tests import DevelopmentCase, TEST
from test_team_service import TeamCase

VERSION = "0.169.0"
CLAUDE_VERSION = load_repo_catalog().tested_cli["claude"]
ONE, TWO = team_plan.WORKERS
USAGE = dict(input_tokens=900, cached_input_tokens=400, output_tokens=100, reasoning_output_tokens=60)

COMMON = r'''
import json, os, sys, time
from pathlib import Path
root = Path(sys.argv[1])
argv = sys.argv[2:]

def start(run_id):
    """Record the launch, then optionally hold until the peer has started too."""
    reply = json.loads((root / "replies" / (run_id.rpartition("-")[0] + ".json")).read_bytes())
    (root / "launched" / run_id).mkdir()
    (root / "launched" / run_id / "prompt").write_bytes(sys.stdin.buffer.read())
    if "peer" in reply:
        deadline = time.monotonic() + 40
        while not any(p.name.startswith(reply["peer"]) for p in (root / "launched").iterdir()):
            assert time.monotonic() < deadline
            time.sleep(0.02)
    return reply

def result(run_id, reply):
    return dict(schema_version="2.0", run_id=run_id, template="delegate-implement", status="completed",
                summary="Updated", blocked_reason=None, open_questions=[],
                template_payload=dict(changed_files=[], commands_run=[], notes="沒有執行測試")) | reply.get("result", {})

def emit(event):
    print(json.dumps(event), flush=True)
'''
CODEX = COMMON + r'''
assert not any(key.upper().startswith("OPENAI_") for key in os.environ)
assert argv[0] == "exec" and argv[-1] == "-" and argv[argv.index("-s") + 1] == "read-only"
cwd = Path.cwd()
assert Path(argv[argv.index("-C") + 1]).samefile(cwd) and not any(cwd.iterdir())
schema = json.loads(Path(argv[argv.index("--output-schema") + 1]).read_bytes())

def strict(node):
    for option in node.get("anyOf", []):
        strict(option)
    if node.get("type") == "object":
        assert node["additionalProperties"] is False and set(node["required"]) == set(node["properties"])
        for child in node["properties"].values():
            strict(child)
    if node.get("type") == "array":
        strict(node["items"])

strict(schema)
run_id = schema["properties"]["run_id"]["enum"][0]
reply = start(run_id)
answer = result(run_id, reply) | dict(edits=reply.get("edits", []))
if "posts" in schema["properties"]:
    answer["posts"] = reply.get("posts", [])
for key in reply.get("drop", []):
    del answer[key]
text = reply.get("text", json.dumps(answer, ensure_ascii=False))
emit({"type": "thread.started", "thread_id": "0199a213-81c0-7800-8aa1-bbab2a035a53"})
emit({"type": "turn.started"})
emit({"type": "item.completed", "item": {"id": "item_0", "type": "reasoning", "text": "**Planning**"}})
for event in reply.get("events", []):
    emit(event)
if "line" in reply:
    print(reply["line"], flush=True)
if reply.get("hang"):
    time.sleep(20)
if not reply.get("silent"):
    emit({"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": text}})
    last = reply.get("last", text)
    if last is not None:
        Path(argv[argv.index("-o") + 1]).write_text(last, encoding="utf-8")
    emit({"type": "turn.completed", "usage": reply["usage"]})
raise SystemExit(reply.get("exit", 0))
'''
CLAUDE = COMMON + r'''
if argv == ["--version"]:
    print((root / "claude.version").read_text() + " (Claude Code)")
    raise SystemExit(0)
run_id = json.loads(argv[-1])["properties"]["run_id"]["const"]
reply = start(run_id)
emit(dict(type="system", subtype="init", tools=["Edit", "StructuredOutput", "Read"], permissionMode="acceptEdits",
          mcp_servers=[], skills=[], agents=[], plugins=[], apiKeySource="none",
          claude_code_version=(root / "claude.version").read_text()))
for name, content in reply.get("write", {}).items():
    Path(name).write_bytes(content.encode())
answer = result(run_id, reply)
if "posts" in reply:
    answer["posts"] = reply["posts"]
emit(dict(type="result", subtype="success", is_error=False, result=json.dumps(answer), structured_output=answer,
          usage=dict(total_tokens=321), total_cost_usd=0.05, modelUsage={"sonnet": {}}, permission_denials=[]))
'''


@contextmanager
def stand_ins(root):
    """Replace both executables and the Codex CLI's own probes. Everything is read from root, so a child
    process can use the same stand-ins."""
    def run(argv, **options):
        args = [str(token) for token in argv]
        for name in ("codex", "claude"):
            exe = str(executable(root, name))
            if exe in args:
                index = args.index(exe)
                args[index:index + 1] = [sys.executable, "-I", "-B", str(root / (name + ".py")), str(root)]
        return subprocess.Popen(args, **options)

    model = {"source": "subscription_models_cache", "source_cache_sha256": "1" * 64, "model_entry_sha256": "2" * 64}
    states = {"code_mode_host": ["experimental", False], "shell_tool": ["stable", False]}
    observed = dict(tools=["functions.exec", "functions.wait"], copy_sha256="1" * 64, served_cache_sha256="1" * 64,
                    model_entry_sha256="2" * 64, models_endpoint="/v1/models", endpoint="/v1/responses",
                    metadata_tools=[])
    flags = CodexExecAdapter(None).flags_for("read_only")
    with (patch.object(CodexExecAdapter, "_spawn", side_effect=run) as spawn,
          patch.object(ClaudePrintAdapter, "_spawn", side_effect=run),
          patch.object(CodexExecAdapter, "probe", return_value=dict(
              available=True, cli_version="codex-cli " + VERSION, flags=flags)) as probe,
          patch.object(codex_probe, "verify_no_system_overrides"),
          patch.object(codex_probe, "feature_profile", return_value=((*DISABLED_FEATURES, "new_flag"), states)),
          patch.object(codex_probe, "fresh_subscription_model", return_value=(b"cache", dict(model))),
          patch.object(codex_probe, "subscription_model", return_value=(b"cache", dict(model))),
          patch.object(codex_probe, "verify_subscription") as login,
          patch.object(codex_probe, "capture_declarations", return_value=observed)):
        yield SimpleNamespace(spawn=spawn, probe=probe, login=login)


def executable(root, name):
    return root / (name + (".exe" if name == "codex" or os.name == "nt" else ""))


def child(root, *args):
    with stand_ins(Path(root)):
        return cli.main(list(args))


def edit(path, *pieces):
    return dict(path=path, replacements=[dict(old_text=old, new_text=new) for old, new in pieces])


class StandInCase(TeamCase):
    """A mixin over TeamCase: same project and commands, with codex-exec available."""

    def setUp(self):
        super().setUp()
        self.root.joinpath("replies").mkdir()
        self.root.joinpath("launched").mkdir()
        for name, script in (("codex", CODEX), ("claude", CLAUDE)):
            executable(self.root, name).write_bytes(b"stand-in" if os.name == "nt" else b"\x7fELF")
            executable(self.root, name).chmod(0o755)
            (self.root / (name + ".py")).write_text(script, encoding="utf-8")
        (self.root / "claude.version").write_text(CLAUDE_VERSION, encoding="utf-8")
        with self.config.open("a", encoding="utf-8") as config:
            config.write('[adapters]\nenabled = ["codex-exec", "claude-print"]\n'
                         + "".join(f"{name}_command = {json.dumps(executable(self.root, name).as_posix())}\n"
                                   for name in ("codex", "claude")))
        self.cli_double = self.enterContext(stand_ins(self.root))

    def reply(self, role, **reply):
        path = self.root / "replies" / (role + ".json")
        path.write_text(json.dumps(dict(usage=USAGE) | reply), encoding="utf-8")

    def launched(self, role=""):
        return sorted(p.name for p in (self.root / "launched").iterdir() if p.name.startswith(role))

    def prompt(self, run_id):
        return (self.root / "launched" / run_id / "prompt").read_text(encoding="utf-8")

    def evidence(self, run_id, name="capture.json"):
        return json.loads((self.root / "state/runs" / run_id / name).read_bytes())

    def commit(self, **files):
        for name, raw in files.items():
            (self.repo / name.replace("_", ".")).write_bytes(raw)
        subprocess.run(["git", "-C", self.repo, "add", "."], check=True, timeout=20)
        subprocess.run(["git", "-C", self.repo, "-c", "user.name=Fixture", "-c", "user.email=test@example.com",
                        "commit", "-qm", "inputs"], check=True, timeout=20)


class JointCase(StandInCase):
    def joint(self, action, *args, code=0):
        text = self.cli("joint", action, "--task-id", "sample", *args, code=code)
        return json.loads(text) if text else None

    def proposal(self):
        plan = [dict(test_id="smoke", argv=[sys.executable, "-I", "-B", "-c", "pass"])]
        return ("--repo", self.repo, "--task-file", self.task, "--plan-file", self.json_file(plan),
                "--controller-file", "main.txt", "--worker-file", "one.txt", "--worker-file", "two.txt",
                "--worker-adapter", "codex-exec", "--worker-model", "gpt-5.6-luna", "--worker-effort", "low")

    def propose(self, *extra, code=0):
        return self.joint("prepare", *self.proposal(), *extra, code=code)

    def approve(self, *extra):
        self.card = self.propose(*extra)
        self.grant = json.loads(self.cli("grant", "approve", self.card["card_id"], "--sha", self.card["card_sha256"],
                                         "--via", "codex_prompt"))["grant_id"]
        self.ledger = GrantLedger(load_config(self.config).database)
        self.manager = RunManager(self.ledger)

    def send(self, *extra, code=0):
        return self.joint("dispatch", "--task-file", self.task, "--worker-adapter", "codex-exec", *extra, code=code)

    def worker_run(self):
        content = json.loads(self.ledger.get_card(self.card["card_id"])["content_json"])
        return content["delivery_scope"]["snapshot"]["run_id"]

    def workspace(self):
        root = Path(json.loads(self.ledger.get_card(self.card["card_id"])["content_json"])["workspace_path"])
        return {p.name: p.read_bytes() for p in root.iterdir()}

    def assert_unspent(self):
        self.assertEqual(self.ledger.get_grant(self.grant)["used_dispatches"], 0)
        self.assertEqual(self.launched(), [])


class JointProposalTests(JointCase):
    def test_two_files_from_the_card_to_the_project(self):
        self.commit(one_txt=b"alpha\r\nbeta\r\ngamma", two_txt="標題\n內文\n".encode())
        self.reply("worker", edits=[edit("one.txt", ("beta\n", "BETA\nextra\n")), edit("two.txt", ("內文", "正文"))],
                   result=dict(status="partial", blocked_reason="還缺說明"))
        self.approve()
        text = self.card["card_text"]
        for words in ("codex-exec / gpt-5.6-luna / low", "【Codex CLI 版本】" + VERSION, "【提案式 Worker】",
                      "只收到卡上列出的檔案內容", "不能執行指令", "修改由 mah 檢查後套用", "OpenAI"):
            self.assertIn(words, text)
        self.assertNotIn("Claude", text)
        sent = self.send()
        run = self.worker_run()
        self.assertEqual((sent["worker_state"], sent["worker_run"]["state"]), ("ready", "DELIVERED"))
        self.assertEqual(sent["worker_run"]["worker_report"]["status"], "partial")
        # The model got the approved task and the listed files, and nothing about where they are.
        prompt = self.prompt(run)
        self.assertTrue(prompt.startswith(self.task.read_text(encoding="utf-8")))
        self.assertIn("one.txt（可修改，檔尾沒有換行）\nalpha\nbeta\ngamma\n", prompt)
        self.assertIn("main.txt（唯讀）\nbase\n", prompt)
        self.assertNotIn(str(self.root), prompt)
        self.assertNotIn(self.root.as_posix(), prompt)
        self.assertEqual(self.workspace(), {"one.txt": b"alpha\r\nBETA\r\nextra\r\ngamma", "main.txt": b"base\n",
                                            "two.txt": "標題\n正文\n".encode()})
        # Same evidence as any write Worker. The recorded arguments name no temporary path.
        invocation, capture = self.evidence(run, "invocation.json"), self.evidence(run)
        self.assertEqual((invocation["cli_version"], invocation["stdin_file"], invocation["launch_profile"]),
                         (VERSION, None, "proposal-write-v1"))
        self.assertEqual(invocation["argv"][-4:], [str(Path("<temporary>") / SCHEMA_FILE), "-o",
                                                   str(Path("<temporary>") / LAST_MESSAGE_FILE), "-"])
        self.assertIn("new_flag", invocation["argv"])
        self.assertEqual((capture["total_tokens"], capture["models_observed"], capture["boundary_attempts"]), (1000, [], 0))
        self.assertNotIn("cost_usd", capture)
        self.assertEqual(capture["proposal"]["edits"], 2)
        self.assertEqual(self.evidence(run, "result.json")["template_payload"]["changed_files"], ["one.txt", "two.txt"])
        self.assertFalse(list((self.root / "state/runs" / run).glob("codex.*")))
        self.assertEqual(self.send(code=20), None)
        (Path(self.card["controller_workspace"]) / "main.txt").write_bytes(b"controller\n")
        for action in ("accept-worker", "integrate", "accept"):
            self.joint(action)
        report = self.joint("report")
        for words in ("提案式 Worker", "mah 檢查後套用", "Codex CLI 回報模型 未知", "1000 tokens", "成本 未知",
                      "還缺說明"):
            self.assertIn(words, report["text"])
        audit = self.cli("audit", run)
        self.assertIn("提案式", audit)
        self.joint("apply", "--report-sha256", report["report_sha256"], "--decision-ref", "final:yes", "--reason", "採納")
        self.assertEqual(self.joint("status")["next"], "done")
        self.assertEqual((self.repo / "one.txt").read_bytes(), b"alpha\r\nBETA\r\nextra\r\ngamma")
        self.assertEqual((self.repo / "two.txt").read_bytes(), "標題\n正文\n".encode())
        self.assertEqual(self.launched(), [run])

    def assert_refused(self, reason, *words, **reply):
        self.reply("worker", **reply)
        self.approve()
        before = self.workspace()
        sent = self.send()
        run = self.worker_run()
        self.assertEqual((sent["worker_run"]["state"], sent["worker_run"]["state_reason"]), ("FAILED", reason))
        self.assertEqual(self.workspace(), before)
        self.assertFalse((self.root / "state/runs" / run / "DONE").exists())
        self.assertTrue(self.evidence(run, "process.receipt.json")["tree_empty"])
        status = self.joint("status")
        self.assertEqual(status["next"], "blocked")
        for text in words:
            self.assertIn(text, status["next_instruction"])
        self.send(code=20)
        self.assertEqual(self.launched(), [run])
        return self.evidence(run), self.ledger.get_run(run)

    def test_one_bad_edit_discards_the_whole_round_and_is_named(self):
        edits = [edit("one.txt", ("base", "changed")), edit("main.txt", ("base", "stolen"))]
        capture, _ = self.assert_refused("proposal_rejected", "整輪都沒有寫入", "第 2 筆修改 main.txt", "只能讀", edits=edits)
        self.assertEqual(capture["total_tokens"], 1000)
        kept = self.evidence(self.worker_run(), worker_result.OUTPUT_FILE)
        self.assertEqual((kept["reason"], kept["content"]["edits"]), ("proposal_rejected", edits))

    def test_any_tool_item_is_a_boundary_breach(self):
        started = monotonic()
        capture, _ = self.assert_refused(
            "boundary_breach", "command_execution", hang=True, edits=[edit("one.txt", ("base", "changed"))],
            events=[{"type": "item.started", "item": {"id": "item_9", "type": "command_execution", "command": "dir"}}])
        self.assertEqual(capture["boundary_attempts"], 1)
        self.assertLess(monotonic() - started, 18)  # Stopped at once, not after the stand-in's 20 seconds.

    def test_unknown_item_after_the_answer_still_fails(self):
        self.assert_refused("boundary_breach", "future_tool", edits=[edit("one.txt", ("base", "changed"))],
                            events=[{"type": "item.completed", "item": {"id": "item_9", "type": "future_tool"}}])

    def test_unreadable_event_line_is_named(self):
        self.assert_refused("stream_invalid", "輸出第 4 行", line='{"type": "turn.completed", "type": "x"}')

    def test_conflicting_last_message_is_refused(self):
        self.assert_refused("structured_output_conflict", last="{}", edits=[edit("one.txt", ("base", "changed"))])

    def test_missing_last_message_is_refused(self):
        self.assert_refused("result_missing", last=None, edits=[edit("one.txt", ("base", "changed"))])

    def test_missing_edits_field_is_named(self):
        self.assert_refused("result_fields_mismatch", "edits 缺少", drop=["edits"])

    def test_answer_that_is_not_json_is_refused(self):
        self.assert_refused("result_value_invalid", text="Sorry, I cannot do that.")

    def test_nonzero_exit_is_refused(self):
        self.assert_refused("nonzero_exit", "結束碼 3", exit=3, edits=[edit("one.txt", ("base", "changed"))])

    def test_turn_without_completion_is_refused(self):
        self.assert_refused("cli_reported_error", "turn.completed", silent=True)

    def test_usage_limit_is_explained_and_cools_the_pool(self):
        message = "You've hit your usage limit. Try again later."
        _, run = self.assert_refused("cli_reported_error", "hit your usage limit", silent=True, exit=1, events=[
            {"type": "error", "message": message}, {"type": "turn.failed", "error": {"message": message}}])
        with transaction(self.ledger.database) as db:
            detail, = db.execute("SELECT detail_json FROM run_events WHERE run_id=? AND to_state='FAILED'",
                                 (run["run_id"],)).fetchone()
        self.assertEqual(json.loads(detail)["worker_failure"]["pool"], "chatgpt")
        with redirect_stderr(StringIO()) as error:
            code = cli.main(["--config", str(self.config), "joint", "prepare", "--task-id", "next",
                             *map(str, self.proposal())])
        self.assertEqual((code, "Worker（ChatGPT）額度池冷卻中" in error.getvalue()), (2, True))

    def test_worker_that_reports_failure_changes_nothing(self):
        self.assert_refused("worker_failed", result=dict(status="failed"), edits=[edit("one.txt", ("base", "x"))])

    def test_empty_edits_follow_the_no_change_rule(self):
        # A single joint Worker without changes fails collection, whichever Worker it is. A team round may
        # confirm without changes; see test_growth_is_refused_before_the_next_round_card.
        self.reply("worker")
        self.approve()
        self.send(code=30)
        run = self.ledger.get_run(self.worker_run())
        self.assertEqual((run["state"], run["state_reason"]), ("FAILED", "delivery_collection_failed"))
        self.assertEqual(self.workspace(), dict.fromkeys(("main.txt", "one.txt", "two.txt"), b"base\n"))

    def test_timeout_never_applies(self):
        self.reply("worker", hang=True, edits=[edit("one.txt", ("base", "changed"))])
        self.approve("--worker-timeout", 3)
        self.assertEqual(self.send()["worker_run"]["state_reason"], "timeout")
        self.assertEqual(self.workspace()["one.txt"], b"base\n")

    def interrupt(self, error):
        """Stop mah after the first of two files was written."""
        self.reply("worker", edits=[edit("one.txt", ("base", "1")), edit("two.txt", ("base", "2"))])
        self.approve()
        write = proposal._write

        def stop(path, raw):
            write(path, raw)
            raise error

        with patch.object(proposal, "_write", stop):
            yield
        self.assertEqual((self.workspace()["one.txt"], self.workspace()["two.txt"]), (b"1\n", b"base\n"))
        run = self.worker_run()
        for name in ("DONE", "result.json", "capture.json"):
            self.assertFalse((self.root / "state/runs" / run / name).exists())
        self.cli("status", "--active")  # Scans the ledger.
        self.assertIn(self.ledger.get_run(run)["state"], ("RUNNING", "SUBMISSION_UNKNOWN"))
        self.assertIn(self.joint("status")["next"], ("stop_and_inspect", "observe_running"))
        self.send(code=20)
        self.joint("accept-worker", code=30)
        self.assertEqual(self.launched(), [run])

    def test_interrupted_apply_is_unknown_and_never_sent_again(self):
        for _ in self.interrupt(KeyboardInterrupt()):
            self.send(code=21)
        self.assertEqual(self.ledger.get_run(self.worker_run())["state"], "SUBMISSION_UNKNOWN")

    def test_mah_killed_while_applying_is_never_collected(self):
        class Killed(BaseException):
            pass

        for _ in self.interrupt(Killed()):
            with self.assertRaises(Killed):
                self.send()

    def test_oversized_files_are_refused_before_a_card_exists(self):
        self.commit(two_txt=b"x" * proposal.MAX_PROMPT_BYTES)
        with redirect_stderr(StringIO()) as error:
            code = cli.main(["--config", str(self.config), "joint", "prepare", "--task-id", "sample",
                             *map(str, self.proposal())])
        self.assertEqual(code, 16)
        self.assertRegex(error.getvalue(), r"最多會到 26\d,\d{3} 位元組，上限 262,144 位元組")
        self.assertFalse((self.root / "state/joint").exists())

    def test_preflight_failures_do_not_spend_the_dispatch(self):
        self.approve()
        self.cli_double.login.side_effect = LedgerError(17, "not a subscription")
        self.send(code=17)
        self.assert_unspent()
        self.cli_double.login.side_effect = None
        self.cli_double.probe.return_value = self.cli_double.probe.return_value | dict(cli_version="codex-cli 0.170.0")
        self.send(code=10)
        self.assert_unspent()
        self.send("--edits-file", self.json_file({}), code=2)
        self.joint("dispatch", "--task-file", self.task, "--worker-adapter", "claude-print", code=10)
        self.assert_unspent()

    def test_card_refuses_a_disallowed_target(self):
        for extra in (["--worker-effort", "max"], ["--worker-effort", "ultra"], ["--worker-model", "bad id"]):
            with self.subTest(extra=extra):
                self.propose(*extra, code=2)
        self.cli_double.probe.return_value = self.cli_double.probe.return_value | dict(cli_version="codex 1")
        self.propose(code=17)
        self.cli_double.probe.return_value = dict(available=False, cli_version=None, flags=set())
        self.propose(code=14)
        self.config.write_text(self.config.read_text(encoding="utf-8").replace('"codex-exec", ', ""), encoding="utf-8")
        self.propose(code=14)
        self.assertEqual(self.launched(), [])


class TeamProposalTests(StandInCase):
    def mixed(self, *, rounds=1, first="codex-exec"):
        real = {"codex-exec": dict(adapter="codex-exec", model="gpt-5.6-luna", effort="low", max_rounds=rounds),
                "claude-print": dict(adapter="claude-print", model="sonnet", effort="low", max_rounds=rounds)}
        self.workers[0].update(real[first])
        self.workers[1].update(real["claude-print"])

    def send(self, role, number=1, code=0, instructions=""):
        return self.call("dispatch", "--worker", role, "--round", number, "--instructions", instructions, code=code)

    def receive(self, run, code=0):
        return self.call("accept-worker", "--run-id", run, code=code)

    def background(self, role):
        code = "import sys, test_proposal_flows as t; sys.exit(t.child(*sys.argv[1:]))"
        env = os.environ | dict(PYTHONPATH=os.pathsep.join(map(str, (Path(__file__).parent, Path(cli.__file__).parents[1]))),
                                PYTHONIOENCODING="utf-8")
        return subprocess.Popen([sys.executable, "-B", "-c", code, str(self.root), "--config", str(self.config), "team",
                                 "dispatch", *self.common, "--worker", role, "--round", "1"],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")

    def finish(self):
        (self.controller / "main.txt").write_bytes(b"controller\n")
        self.assertEqual(self.call("integrate")["gate"], "ready")
        self.call("accept")
        return self.call("report")

    def test_acceptance_only_file_is_neither_sent_nor_counted(self):
        self.mixed()
        name, secret = "oracle_final.py", "PRIVATE_CHECK_78345"
        (self.repo / name).write_text(f"# {'x' * proposal.MAX_PROMPT_BYTES}\nprint({secret!r})\n", encoding="utf-8")
        plan = [dict(test_id="oracle", argv=[sys.executable, "-I", "-B", name])]
        self.prepare = lambda *_: self.call(
            "prepare", "--repo", self.repo, "--task-file", self.task, "--controller-file", "main.txt", "--workers-file",
            self.json_file(self.workers), "--plan-file", self.json_file(plan), "--acceptance-only-file", name)
        self.start()
        self.reply(ONE, edits=[edit("one.txt", ("base", "codex"))])
        prompt = self.prompt(self.send(ONE)["run_id"])
        self.assertIn("另有獨立驗收", prompt)
        self.assertNotIn(name, prompt)
        self.assertNotIn(secret, prompt)

    def test_claude_and_codex_run_at_the_same_time_and_are_adopted(self):
        self.mixed()
        self.reply(ONE, edits=[edit("one.txt", ("base", "codex"))], peer=TWO)
        self.reply(TWO, write={"two.txt": "claude\n"}, peer=ONE)
        self.start()
        text = self.prepared["card_text"]
        self.assertIn("可以同時執行", text)
        self.assertNotIn("額度可能共用", text)
        self.assertEqual(text.count("【提案式 Worker】"), 1)
        # Each stand-in waits for the other one, so both succeed only when they overlap.
        jobs = {role: self.background(role) for role in (ONE, TWO)}
        for role, job in jobs.items():
            out, err = job.communicate(timeout=90)
            self.assertEqual(job.returncode, 0, (role, out, err))
            received = self.receive(json.loads(out)["run_id"])
            self.assertEqual(received["cost_usd"], "未知" if role == ONE else 0.05)
        state = self.call("status")
        self.assertEqual((state["usage"]["total_tokens"], state["usage"]["unknown_cost_runs"]), (1321, 1))
        report = self.finish()
        for words in ("worker-1（codex-exec）", "worker-2（claude-print）", "提案式 Worker", "Claude CLI 回報模型 sonnet"):
            self.assertIn(words, report["text"])
        self.assertNotIn("額度可能共用", report["text"])
        self.assertEqual(report["report_sha256"], self.call("report")["report_sha256"])
        self.call("apply", "--report-sha256", report["report_sha256"], "--decision-ref", "final:yes", "--reason", "採納")
        self.assertEqual([(self.repo / n).read_bytes() for n in ("main.txt", "one.txt", "two.txt")],
                         [b"controller\n", b"codex\n", b"claude\n"])

    def test_second_round_sees_accepted_work_and_the_discussion(self):
        self.mixed(rounds=2)
        self.start()
        self.publish(dict(kind="contract", summary="介面", detail="沿用"), "spec")
        note = "請沿用這個欄位名稱"
        self.reply(TWO, write={"two.txt": "claude\n"},
                   posts=[dict(kind="message", to=ONE, parent="sample:1", summary=note)])
        self.reply(ONE, edits=[edit("one.txt", ("base", "first"))],
                   posts=[dict(kind="technical", parent="sample:1", summary="換行要用哪一種")])
        first = self.receive(self.send(ONE)["run_id"])
        self.assertEqual(first["posts"]["issues"], [])
        self.receive(self.send(TWO)["run_id"])
        state = self.call("status")["discussion"]
        dispute, = state["open_disputes"]
        self.publish(dict(kind="ruling", parent=dispute["ref"], summary="LF", reason="原檔"), "newline")
        self.reply(ONE, edits=[edit("one.txt", ("first", "second"))])
        run = self.send(ONE, 2, instructions="核對名稱")["run_id"]
        prompt = self.prompt(run)
        self.assertIn("one.txt（可修改）\nfirst\n", prompt)
        self.assertNotIn("one.txt（可修改）\nbase\n", prompt)
        for words in (note, "核對名稱"):
            self.assertIn(words, prompt)
        self.receive(run)
        self.assertEqual(self.finish()["blockers"], [])

    def test_growth_is_refused_before_the_next_round_card(self):
        self.mixed(rounds=2)
        self.start()
        self.reply(ONE, edits=[edit("one.txt", ("base", "x" * 3000))])
        self.receive(self.send(ONE)["run_id"])
        before = self.call("status")
        with patch.object(proposal, "MAX_PROMPT_BYTES", 3000):
            self.assertIn("上限 3,000 位元組", self.send(ONE, 2, code=16)["error"])
        after = self.call("status")
        self.assertEqual((after["runs"], after["stopped"]), (before["runs"], False))
        self.reply(ONE)
        self.assertTrue(self.receive(self.send(ONE, 2)["run_id"])["no_change"])

    def test_oversized_team_is_refused_before_a_card_exists(self):
        self.mixed()
        self.commit(two_txt=b"x" * 230_000)
        # The files alone would fit. The card must also leave room for the longest task it allows.
        error = self.prepare(code=16)["error"]
        self.assertIn("worker-1", error)
        self.assertIn("262,144", error)
        self.call("status", code=2)

    def test_interrupted_reservation_resumes_with_one_launch(self):
        self.mixed()
        self.reply(ONE, edits=[edit("one.txt", ("base", "codex"))])
        self.start()
        for cls, name in ((GrantLedger, "check_and_reserve"), (RunManager, "prepare")):
            original = getattr(cls, name)

            def interrupted(*args, **kwargs):
                original(*args, **kwargs)
                raise KeyboardInterrupt

            with patch.object(cls, name, interrupted), self.assertRaises(KeyboardInterrupt):
                self.send(ONE)
            self.assertEqual(self.launched(), [])
        run = self.send(ONE)["run_id"]
        self.assertEqual(self.send(ONE)["run_id"], run)
        self.assertEqual(self.launched(), [run])
        self.assertEqual(self.call("status")["workers"][ONE]["used"], 1)

    def test_bad_edit_stops_the_team_and_the_task_can_be_cleaned_up(self):
        self.mixed()
        self.start()
        self.reply(ONE, edits=[edit("one.txt", ("absent", "x"))])
        error = self.send(ONE, code=30)["error"]
        for words in ("proposal_rejected", "第 1 筆修改 one.txt 第 1 段", "找不到"):
            self.assertIn(words, error)
        state = self.call("status")
        self.assertEqual((state["stopped"], state["failures"][0]["reason"]), (True, "proposal_rejected"))
        self.send(TWO, code=10)
        with patch.object(self.ledger, "clock", return_value=self.ledger.clock() + timedelta(days=60)):
            entry, = cleanup(self.manager, load_config(self.config), apply=True)["tasks"]
        self.assertEqual((entry["action"], entry["stage"]), ("deleted", "round_failed"), entry)

    def test_worker_settings_follow_the_codex_limits(self):
        for bad in (dict(effort="max"), dict(effort="ultra"), dict(model="bad id")):
            with self.subTest(bad=bad):
                self.mixed()
                self.workers[0].update(bad)
                self.prepare(code=2)
        self.mixed()
        self.start()
        self.dispatch(1, ONE, {}, code=2)
        self.assertEqual(self.launched(), [])

    def test_new_controller_continues_with_codex_and_finished_task_is_cleaned(self):
        self.mixed()
        self.reply(ONE, edits=[edit("one.txt", ("base", "codex"))])
        self.reply(TWO, write={"two.txt": "claude\n"})
        self.start()
        self.receive(self.send(TWO)["run_id"])
        sent = self.call("handoff", "--to", "second", "--operation-id", "move")
        self.common = ["--task-id", "sample", "--controller-id", "second"]
        self.assertNotIn("--edits-file", self.call("takeover")["next_step"])
        self.common += ["--lease", sent["lease"]]
        self.receive(self.send(ONE)["run_id"])
        (self.controller / "main.txt").write_bytes(b"controller\n")
        view = self.call("takeover")
        self.call("integrate", "--confirm-controller-sha256", view["controller_review_sha256"])
        self.call("accept")
        report = self.call("report")
        self.call("apply", "--report-sha256", report["report_sha256"], "--decision-ref", "final:yes", "--reason", "採納")
        with patch.object(self.ledger, "clock", return_value=self.ledger.clock() + timedelta(days=60)):
            entry, = cleanup(self.manager, load_config(self.config), apply=True)["tasks"]
        self.assertEqual(entry["action"], "deleted", entry)


class ProposalDevelopmentTests(StandInCase, DevelopmentCase):
    def test_self_test_result_reaches_the_next_prompt_and_the_report(self):
        self.workers[0].update(adapter="codex-exec", model="gpt-5.6-luna", effort="low", max_rounds=2)
        self.start()
        self.reply(ONE, edits=[edit("one.txt", ("base", "first"))])
        self.output, self.code = b"synthetic assertion failed\n", 10
        first = self.receive(self.call("dispatch", "--worker", ONE, "--round", 1)["run_id"])
        self.assertEqual(first["dev_tests"][0]["status"], "failed")
        self.assertEqual(self.engines[0].files["one.txt"], b"first\n")
        self.output, self.code = b"", 0
        self.reply(ONE, edits=[edit("one.txt", ("first", "second"))])
        run = self.call("dispatch", "--worker", ONE, "--round", 2)["run_id"]
        self.assertIn("synthetic assertion failed", self.prompt(run))
        self.assertIn("one.txt（可修改）\nfirst\n", self.prompt(run))
        result, = self.receive(run)["dev_tests"]
        self.assertGreaterEqual(result.pop("duration_seconds"), 0)
        self.assertEqual(result, TEST | dict(status="passed", reason=None))
        self.integrate()
        self.call("accept")
        self.assertIn("mah 在隔離容器執行", self.call("report")["text"])


class ProposalImportTests(StandInCase, ImportContextCase):
    def test_approved_references_reach_the_prompt_but_not_the_run_directory(self):
        ref = self.review()
        self.workers[0].update(adapter="codex-exec", model="gpt-5.6-luna", effort="low")
        card = self.propose(ref)
        self.approve(card)
        self.reply(ONE, edits=[edit("one.txt", ("base", "codex"))])
        run = self.call("dispatch", "--worker", ONE, "--round", 1)["run_id"]
        self.assertIn(card["reference_text"], self.prompt(run))
        self.assert_private()
        self.assertEqual(self.call("accept-worker", "--run-id", run)["changes"][0]["path"], "one.txt")

    def test_quoted_reference_becomes_a_marker_and_changed_files_are_reported(self):
        quote = "Sample history reference one"
        ref = self.review(data="Goal: " + quote)
        for worker in self.workers:
            worker.update(adapter="codex-exec", model="gpt-5.6-luna", effort="low")
        self.approve(self.propose(ref))
        payload = dict(changed_files=[], commands_run=[], notes="see " + quote)
        self.reply(ONE, edits=[edit("one.txt", ("base", quote))],
                   result=dict(summary=quote, template_payload=payload))
        run = self.call("dispatch", "--worker", ONE, "--round", 1)["run_id"]
        received = self.call("accept-worker", "--run-id", run)
        self.assertEqual(received["import_file_matches"], [dict(path="one.txt", reference="【匯入1#1】")])
        self.assertEqual(self.evidence(run, "result.json")["summary"], "【匯入1#1】")
        self.assertNotIn(quote, (self.root / "state/runs" / run / "result.json").read_text(encoding="utf-8"))
        kept = self.evidence(run, worker_result.OUTPUT_FILE)
        self.assertEqual(kept["edits"][0]["replacements"][0]["new_text"], "【匯入1#1】")
        self.assertNotIn(quote, str(kept))
        # A refused edit keeps the answer for the reader, without the imported text.
        self.reply(TWO, edits=[edit("two.txt", (quote, "new"))])
        failed = self.call("dispatch", "--worker", TWO, "--round", 1, code=30)
        self.assertIn(proposal.REJECTED, failed["error"])
        kept = (self.root / "state/runs" / self.launched(TWO)[0] / worker_result.OUTPUT_FILE).read_text(encoding="utf-8")
        self.assertIn("【匯入1#1】", kept)
        self.assertNotIn(quote, kept)


if __name__ == "__main__":
    unittest.main()
