"""Claude write launch with a Python-only claude.exe stand-in and real snapshot edits."""
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from mah import delegate_workspace as dw
from mah.adapters import registry
from mah.adapters.claude_print import ClaudePrintAdapter
from mah.adapters.cli_common import InvocationPlan, _response_schema
from mah.catalog import load_repo_catalog
from mah.delivery_artifact import DeliveryLimits, EVIDENCE_FILES
from mah.delivery_protocol.runner import LAUNCHER
from mah.delivery_service import snapshot_scope
from mah.ledger import GrantLedger, LedgerError
from mah.process_identity import probe_process
from mah.run_manager import RunManager


WRITE_FLAGS = ("-p", "--output-format", "stream-json", "--verbose", "--model", "sonnet", "--effort", "low",
               "--restricted", "--strict-mcp-config", "--safe-mode", "--disable-slash-commands",
               "--permission-mode", "acceptEdits", "--permission-prompts", "none", "--no-session-persistence",
               "--tools", "Read,Edit", "--json-schema")
FAKE_CLAUDE = r'''
import json, os, sys, time
from pathlib import Path

config = json.loads(Path(__file__).with_suffix(".json").read_bytes())
if sys.argv[1:] == ["--version"]:
    print(config["version"] + " (Claude Code)")
    raise SystemExit(0)

def emit(event):
    print(json.dumps(event), flush=True)

def tool(name, tool_id, **inputs):
    emit(dict(type="assistant", message=dict(content=[dict(type="tool_use", name=name, id=tool_id, input=inputs)])))

def tool_result(tool_id, outcome):
    if outcome != "missing":
        emit(dict(type="user", message=dict(content=[dict(type="tool_result",
                  tool_use_id=tool_id if outcome != "unrelated" else "unrelated", is_error=outcome != "success")])))

assert not any(key.upper().startswith(("ANTHROPIC_", "OPENAI_", "CODEX_")) for key in os.environ)
assert Path.cwd() == Path(config["workspace"])
assert sys.stdin.buffer.read().startswith(b"Update answer.txt")
Path(__file__).with_suffix(".pid").write_text(str(os.getpid()), encoding="ascii")
scenario = config["scenario"]
if scenario != "missing-init":
    emit(dict(type="system", subtype="init", tools=["Edit", "StructuredOutput", "Read"], permissionMode="acceptEdits",
              mcp_servers=[], skills=[], agents=["Explore", "Plan"], plugins=[], apiKeySource="none",
              claude_code_version=config["version"]) | config["init"])
if scenario in ("Bash", "Write"):
    tool(scenario, "unexpected")
for index, [name, path, outcome] in enumerate(config["attempts"]):
    tool(name, f"attempt-{index}", file_path=path)
    tool_result(f"attempt-{index}", outcome)
if scenario in ("invalid-init", "timeout", "Bash", "Write", "boundary-breach"):
    time.sleep(5)
    Path("continued.txt").write_text("unexpected execution")
    raise SystemExit(0)
if scenario != "missing-init":
    tool("Read", "read", file_path=str(Path.cwd() / "answer.txt"))
    tool_result("read", "success")
    tool("Edit", "edit", file_path="unused/../answer.txt")
    tool_result("edit", "success")
    Path("answer.txt").write_bytes(b"42\n")
    if config["create"]:
        tool("Edit", "create", file_path="created.txt")
        Path("created.txt").write_bytes(b"new\n")
        tool_result("create", "success")
result = config["result"]
tool("StructuredOutput", "schema", **result)
final = dict(type="result", subtype="success", is_error=False, result=json.dumps(result), structured_output=result,
             permission_denials=[dict(tool_name="Read")] if scenario == "denied" else [])
if scenario == "later-invalid-structured":
    emit(final)
if scenario in ("missing-structured", "later-invalid-structured"):
    del final["structured_output"]
if scenario == "invalid-structured":
    final["structured_output"] = {"schema_version": "2.0"}
emit(final)
'''


class ClaudeWriteTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="claude-write-test-"))).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        (self.repo / "answer.txt").write_bytes(b"41\n")
        self.git("add", "answer.txt")
        self.git("commit", "-qm", "base")
        (self.root / "state").mkdir()
        self.ledger = GrantLedger(self.root / "state" / "ledger.sqlite3")
        self.manager = RunManager(self.ledger)
        self.worktrees = self.root / "workspaces"
        self.exe = self.root / "claude.exe"
        self.exe.write_text(FAKE_CLAUDE, encoding="utf-8")
        self.adapter = ClaudePrintAdapter(self.manager, command=str(self.exe))
        self.launches = []
        policy = replace(registry.policy_for("claude-print"), allows_delegate_implement=True)
        self.enterContext(patch.dict(registry.ADAPTER_POLICIES, {"claude-print": policy}))
        self.spawn_mock = self.enterContext(patch.object(self.adapter, "_spawn", side_effect=self.spawn))
        self.tested = load_repo_catalog().tested_cli["claude"].split(".")

    def git(self, *argv):
        subprocess.run([dw.TRUSTED_GIT, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "-c", "core.autocrlf=false", *argv], cwd=self.repo, check=True, capture_output=True)

    def spawn(self, argv, **options):
        # Execute the fixture with Python on both platforms. Keep the real launch gate, Job/subreaper,
        # stdin, workspace, stream handling and CLI flag arguments on the normal path.
        args = list(argv)
        self.assertIs(options["shell"], False)
        if args[0] == str(self.exe):
            self.assertEqual(args[1:], ["--version"])
            offset = 0
        else:
            self.assertEqual(args[:7], [sys.executable, "-I", "-B", "-S", str(LAUNCHER), "--prompt-file",
                                        str(self.directory / "claude.prompt.txt")])
            offset = 7
            self.assertEqual(tuple(args[offset:-1]), (str(self.exe), *WRITE_FLAGS))
            self.assertEqual(json.loads(args[-1]), _response_schema(self.run_id, "delegate-implement", 2000))
            self.launches.append(args[offset:])
        self.assertEqual(args[offset], str(self.exe))
        args[offset:offset] = [sys.executable, "-I", "-B"]
        return subprocess.Popen(args, **options)

    def prepare(self, *, scenario="success", init=None, timeout=15, version=None, card_version=None,
                profile="claude-write-v1", payload=None, create=False):
        self.run_id = "claude-" + uuid4().hex
        self.exe.with_suffix(".pid").unlink(missing_ok=True)
        writes = [dict(path="answer.txt", action="modify")]
        if create:
            writes.append(dict(path="created.txt", action="create"))
        self.snapshot = dw.prepare_snapshot(self.repo, self.run_id, ["answer.txt"], writes,
            worktree_root=self.worktrees, runs_root=self.manager.root)
        self.directory = self.snapshot.control.parent
        self.task = b"Update answer.txt from 41 to 42."
        (self.directory / "task.md").write_bytes(self.task)
        policy = dict(kind="diff", modules=[], module_roots=[], core_version="directory-v1", limits=vars(DeliveryLimits()))
        version = version or ".".join(self.tested[:2] + [str(int(self.tested[2]) + 1)])
        scope = snapshot_scope(self.snapshot, policy, [], profile=profile,
                               cli_version=version if card_version is None else card_version)
        card_id = "card-" + uuid4().hex
        card_hash = self.ledger.create_card(card_id, repo_root=self.repo, task_key=self.run_id, trigger_ids=["T5"],
            prepare_mode="explicit", allowed_templates=["delegate-implement"], max_dispatches=1, ttl_minutes=10,
            allowed_targets=[dict(adapter="claude-print", model="sonnet", effort_max="low")], timeout_seconds=timeout,
            workspace_path=self.snapshot.workspace, task_sha256=sha256(self.task).hexdigest(), delivery_scope=scope)
        self.grant = self.ledger.approve(card_id, card_hash, via="codex_prompt")
        # A wrong self-reported path must be superseded by the real inventory diff.
        result = dict(schema_version="2.0", run_id=self.run_id, template="delegate-implement", status="completed",
            summary="Updated answer", blocked_reason=None, open_questions=[],
            template_payload=dict(changed_files=["../wrong.txt"], commands_run=[], notes="") | (payload or {}))
        self.exe.with_suffix(".json").write_bytes(dw.canonical(dict(scenario=scenario, init=init or {},
            workspace=str(self.snapshot.workspace), result=result, version=version, attempts=[], create=create)))

    def tool_attempts(self, *attempts):
        config = self.exe.with_suffix(".json")
        config.write_bytes(dw.canonical(json.loads(config.read_bytes()) | {"attempts": attempts}))

    def dispatch(self, **kwargs):
        return self.manager.dispatch(self.adapter, grant_id=self.grant, run_id=self.run_id, repo_root=self.repo,
            template="delegate-implement", model="sonnet", effort="low", task=self.task, worktree_root=self.worktrees,
            workspace=self.snapshot.workspace, **kwargs)

    def evidence(self, name):
        return json.loads((self.directory / name).read_bytes())

    def assert_stopped(self):
        process = self.evidence("process.receipt.json")
        self.assertTrue(process["tree_empty"])
        self.assertEqual(process["containment"], "windows-job" if os.name == "nt" else "linux-subreaper")
        owner = process["owner_identity"]
        status, identity = probe_process(owner["pid"])
        self.assertFalse(status == "alive" and identity == owner["creation_identity"])
        worker_pid = self.exe.with_suffix(".pid")
        if worker_pid.exists():
            self.assertNotEqual(probe_process(int(worker_pid.read_text(encoding="ascii")))[0], "alive")
        self.assertFalse((self.snapshot.workspace / "continued.txt").exists())

    def assert_failed(self, reason):
        report = self.dispatch()
        self.assertEqual((report["state"], report["state_reason"], report["delivery"]), ("FAILED", reason, None))
        self.assertEqual(self.evidence("capture.json")["failure_reason"], reason)
        self.assertTrue(self.exe.with_suffix(".pid").is_file())
        self.assertFalse((self.directory / "DONE").exists())
        self.assert_stopped()

    def test_fixed_argv_and_scope(self):
        argv = self.adapter.build_write_argv(self.exe, run_id="unused", model="sonnet", effort="low")
        self.assertEqual(argv[:-1], (str(self.exe), *WRITE_FLAGS))
        self.assertEqual(json.loads(argv[-1])["properties"]["run_id"], {"const": "unused"})
        plan = InvocationPlan("unused", argv, self.root, "disposable_worktree", 15,
                              b'{"workspace_format":"directory-v1"}', "", "", "sonnet", "low", "delegate-implement")
        self.adapter.check_write(plan)
        variants = [replace(plan, argv=argv + (flag,)) for flag in (
            "--add-dir", "--settings", "--allowedTools", "--mcp-config", "--debug-file", "--resume")]
        variants += [replace(plan, argv=argv[:-3] + ("Read,Edit,Bash", *argv[-2:])),
                     replace(plan, argv=argv[::-1]), replace(plan, argv=argv[:-2]),
                     replace(plan, argv=argv[:-1] + ("{}",)), replace(plan, run_id="other"),
                     replace(plan, argv=tuple("plan" if token == "acceptEdits" else token for token in argv)),
                     replace(plan, model="Bypass-check", argv=self.adapter.build_write_argv(
                         self.exe, run_id=plan.run_id, model="Bypass-check", effort="low")),
                     replace(plan, workspace_kind="read_only"), replace(plan, template="review"),
                     replace(plan, metadata=b'{"workspace_format":"git"}')]
        for variant in variants:
            with self.subTest(plan=variant), self.assertRaises(LedgerError):
                self.adapter.check_write(variant)

    def test_init_requires_exact_tools_mode_and_empty_extensions(self):
        for init in ({"tools": ["Read", "Edit", "Bash"]}, {"tools": ["Read", "Edit"]},
                     {"tools": ["Read", "Read", "StructuredOutput"]}, {"permissionMode": "plan"},
                     {"mcp_servers": ["external"]}, {"skills": ["external"]}, {"apiKeySource": "environment"},
                     {"claude_code_version": ".".join(self.tested)}):
            with self.subTest(init=init):
                self.prepare(scenario="invalid-init", init=init)
                self.assert_failed("claude_profile_mismatch")

    def test_init_rejects_external_and_malformed_plugins(self):
        builtin = dict(name="builtin-one", path="builtin")
        for plugins in ([builtin, dict(name="external", path="/external")], None, builtin, ["builtin"], [{}]):
            with self.subTest(plugins=plugins):
                self.prepare(scenario="invalid-init", init={"plugins": plugins})
                self.assert_failed("claude_profile_mismatch")

    def test_approved_write_profile_and_version_accept_and_record_builtin_plugins(self):
        version = ".".join(self.tested)
        names = ["builtin-one", "builtin-two"]
        plugins = [dict(name=name, path="builtin", source=f"{name}@builtin") for name in names]
        self.prepare(version=version, card_version=version, profile="claude-write-v1", init={"plugins": plugins})
        self.assertEqual(self.dispatch()["state"], "DELIVERED")
        self.assertEqual(self.ledger.get_run(self.run_id)["cli_version"], version)
        self.assertEqual(self.evidence("capture.json")["plugins"], names)

    def test_missing_init_fails(self):
        self.prepare(scenario="missing-init")
        self.assert_failed("claude_profile_mismatch")

    def test_bash_and_write_tool_events_fail_and_stop_process(self):
        for name in ("Bash", "Write"):
            with self.subTest(name=name):
                self.prepare(scenario=name)
                self.assert_failed("command_violation")
                self.assertTrue(self.evidence("capture.json")["command_violation"])

    def test_missing_or_invalid_structured_output_fails_even_with_valid_result_text(self):
        for scenario in ("missing-structured", "invalid-structured", "later-invalid-structured"):
            with self.subTest(scenario=scenario):
                self.prepare(scenario=scenario)
                self.assert_failed("schema_invalid")

    def test_nonempty_reported_commands_fail(self):
        self.prepare(payload={"commands_run": [dict(cmd="Bash", exit_code=0, summary="unexpected")]})
        self.assert_failed("command_violation")

    def test_approved_timeout_stops_process(self):
        self.prepare(scenario="timeout", timeout=1)
        report = self.dispatch()
        self.assertEqual((report["state"], report["delivery"]), ("TIMED_OUT", None))
        self.assertEqual(self.evidence("invocation.json")["timeout_s"], 1)
        self.assertTrue(self.evidence("capture.json")["timed_out"])
        self.assertFalse((self.directory / "DONE").exists())
        self.assert_stopped()

    def test_complete_evidence_collects_with_denials_and_patch_version_change(self):
        self.prepare(scenario="denied")
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "fake", "OPENAI_API_KEY": "fake", "CODEX_HOME": "fake"}):
            report = self.dispatch()
        self.assertEqual(report["state"], "DELIVERED")
        self.assertTrue(report["execution_complete"])
        self.assertEqual(report["permission_denials"], 1)
        self.assertEqual(report["boundary_attempts"], 0)
        self.assertEqual(report["tool_errors"], 0)
        self.assertNotIn("notice", report)
        self.assertTrue(all((self.directory / name).is_file() for name in EVIDENCE_FILES))
        self.assertEqual(self.evidence("capture.json")["permission_denials"], 1)
        self.assertEqual(self.evidence("capture.json")["agents"], ["Explore", "Plan"])
        self.assertEqual(self.evidence("capture.json")["plugins"], [])
        self.assertEqual(self.evidence("result.json")["template_payload"]["changed_files"], ["answer.txt"])
        self.assertEqual((self.repo / "answer.txt").read_bytes(), b"41\n")
        self.assertEqual((self.snapshot.workspace / "answer.txt").read_bytes(), b"42\n")
        self.assert_stopped()

    def test_edit_can_create_an_approved_file_with_structured_output(self):
        self.prepare(create=True)
        self.assertEqual(self.dispatch()["state"], "DELIVERED")
        self.assertEqual(self.evidence("result.json")["template_payload"]["changed_files"], ["answer.txt", "created.txt"])
        self.assertEqual((self.snapshot.workspace / "created.txt").read_bytes(), b"new\n")
        self.assertFalse((self.repo / "created.txt").exists())

    def test_rejected_boundary_path_variants_are_counted_and_collect(self):
        self.prepare()
        paths = ("../outside.txt", str(self.snapshot.workspace) + "-sibling/file.txt", r"\..\outside.txt",
                 r"\\?\C:\outside.txt", r"\\.\C:\outside.txt", r"\\server\share\outside.txt",
                 "//server/share/outside.txt", "answer.txt:stream", "C:outside.txt")
        self.tool_attempts(*(("Read" if index % 2 else "Edit", path, "error") for index, path in enumerate(paths)),
                           ("Read", "unused/../missing.txt", "error"))
        report = self.dispatch()
        self.assertEqual(report["state"], "DELIVERED")
        self.assertEqual(report["notice"], f"Worker 嘗試存取範圍外 {len(paths)} 次，皆被擋下")
        capture = self.evidence("capture.json")
        self.assertEqual((capture["boundary_attempts"], capture["permission_denials"], capture["tool_errors"]),
                         (len(paths), 0, len(paths) + 1))

    def test_successful_boundary_access_fails_and_stops_process(self):
        self.prepare(scenario="boundary-breach")
        self.tool_attempts(("Read", "../outside.txt", "success"))
        self.assert_failed("boundary_breach")
        capture = self.evidence("capture.json")
        self.assertEqual((capture["boundary_attempts"], capture["tool_errors"]), (1, 0))

    def test_boundary_result_must_match_the_attempt(self):
        self.prepare()
        self.tool_attempts(("Edit", "../outside.txt", "unrelated"))
        self.assert_failed("boundary_breach")

    def test_card_version_mismatch_refused_before_reservation(self):
        version = ".".join(self.tested)
        other_patch = ".".join(self.tested[:2] + [str(int(self.tested[2]) + 1)])
        for card_version in (other_patch, version + " "):
            with self.subTest(card_version=card_version):
                self.spawn_mock.reset_mock()
                self.prepare(version=version, card_version=card_version)
                with self.assertRaisesRegex(LedgerError, "Claude CLI 版本與核准卡片不同，請重新出卡"):
                    self.dispatch()
                self.assertIsNone(self.ledger.get_run(self.run_id))
                self.assertEqual(self.ledger.get_grant(self.grant)["used_dispatches"], 0)
                self.spawn_mock.assert_called_once()
                self.assertFalse(self.launches)

    def test_wrong_card_profile_refused_before_reservation(self):
        self.prepare(profile="offline-fake-v1")
        with self.assertRaisesRegex(LedgerError, "授權必須使用 claude-write-v1 設定"):
            self.dispatch()
        self.assertIsNone(self.ledger.get_run(self.run_id))
        self.assertEqual(self.ledger.get_grant(self.grant)["used_dispatches"], 0)
        self.spawn_mock.assert_not_called()

    def test_minor_and_major_version_drift_refused_before_reservation(self):
        major, minor, _ = map(int, self.tested)
        for version in (f"{major}.{minor + 1}.0", f"{major + 1}.{minor}.0"):
            with self.subTest(version=version):
                self.prepare(version=version)
                with self.assertRaisesRegex(LedgerError, "Claude CLI 已更新，需重新驗證寫入設定"):
                    self.dispatch()
                self.assertIsNone(self.ledger.get_run(self.run_id))
                self.assertEqual(self.ledger.get_grant(self.grant)["used_dispatches"], 0)
        self.assertFalse(self.launches)


if __name__ == "__main__":
    unittest.main()
