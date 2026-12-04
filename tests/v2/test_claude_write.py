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
from mah.adapters.cli_common import InvocationPlan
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
               "--tools", "Read,Edit")
FAKE_CLAUDE = r'''
import json, os, sys, time
from pathlib import Path

config = json.loads(Path(__file__).with_suffix(".json").read_bytes())
if sys.argv[1:] == ["--version"]:
    print(config["version"] + " (Claude Code)")
    raise SystemExit(0)

def emit(event):
    print(json.dumps(event), flush=True)

assert not any(key.upper().startswith(("ANTHROPIC_", "OPENAI_", "CODEX_")) for key in os.environ)
assert Path.cwd() == Path(config["workspace"])
assert sys.stdin.buffer.read().startswith(b"Update answer.txt")
Path(__file__).with_suffix(".pid").write_text(str(os.getpid()), encoding="ascii")
scenario = config["scenario"]
if scenario != "missing-init":
    emit(dict(type="system", subtype="init", tools=["Edit", "Read"], permissionMode="acceptEdits",
              mcp_servers=[], skills=[]) | config["init"])
if scenario == "bash":
    emit(dict(type="assistant", message=dict(content=[dict(type="tool_use", name="Bash")])))
if config["init"] or scenario in ("timeout", "bash"):
    time.sleep(5)
    Path("continued.txt").write_text("unexpected execution")
    raise SystemExit(0)
if scenario != "missing-init":
    for name in ("Read", "Edit"):
        emit(dict(type="assistant", message=dict(content=[dict(type="tool_use", name=name)])))
    Path("answer.txt").write_bytes(b"42\n")
result = config["result"]
result_text = "bad json" if scenario == "invalid-json" else json.dumps(result)
final = dict(type="result", subtype="success", is_error=False, result=result_text,
             permission_denials=[dict(tool_name="Read")] if scenario == "denied" else [])
if scenario == "assistant-final":
    emit(dict(type="assistant", message=dict(content=[dict(type="text", text=result_text)])))
    del final["result"]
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
        self.enterContext(patch.object(self.adapter, "_spawn", side_effect=self.spawn))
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
            self.assertEqual(tuple(args[offset:]), (str(self.exe), *WRITE_FLAGS))
            self.launches.append(args[offset:])
        self.assertEqual(args[offset], str(self.exe))
        args[offset:offset] = [sys.executable, "-I", "-B"]
        return subprocess.Popen(args, **options)

    def prepare(self, *, scenario="success", init=None, timeout=15, version=None, payload=None):
        self.run_id = "claude-" + uuid4().hex
        self.exe.with_suffix(".pid").unlink(missing_ok=True)
        self.snapshot = dw.prepare_snapshot(self.repo, self.run_id, ["answer.txt"],
            [dict(path="answer.txt", action="modify")], worktree_root=self.worktrees, runs_root=self.manager.root)
        self.directory = self.snapshot.control.parent
        self.task = b"Update answer.txt from 41 to 42."
        (self.directory / "task.md").write_bytes(self.task)
        policy = dict(kind="diff", modules=[], module_roots=[], core_version="directory-v1", limits=vars(DeliveryLimits()))
        scope = snapshot_scope(self.snapshot, policy, []) | {"profile": "claude-write-v1"}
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
        version = version or ".".join(self.tested[:2] + [str(int(self.tested[2]) + 1)])
        self.exe.with_suffix(".json").write_bytes(dw.canonical(dict(scenario=scenario, init=init or {},
            workspace=str(self.snapshot.workspace), result=result, version=version)))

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
        argv = self.adapter.build_write_argv(self.exe, model="sonnet", effort="low")
        self.assertEqual(argv, (str(self.exe), *WRITE_FLAGS))
        plan = InvocationPlan("unused", argv, self.root, "disposable_worktree", 15,
                              b'{"workspace_format":"directory-v1"}', "", "", "sonnet", "low", "delegate-implement")
        self.adapter.check_write(plan)
        variants = [replace(plan, argv=argv + (flag,)) for flag in (
            "--add-dir", "--settings", "--allowedTools", "--mcp-config", "--debug-file", "--resume")]
        variants += [replace(plan, argv=argv[:-1] + ("Read,Edit,Bash",)), replace(plan, argv=argv[::-1]),
                     replace(plan, argv=tuple("plan" if token == "acceptEdits" else token for token in argv)),
                     replace(plan, model="Bypass-check", argv=self.adapter.build_write_argv(
                         self.exe, model="Bypass-check", effort="low")),
                     replace(plan, workspace_kind="read_only"), replace(plan, template="review"),
                     replace(plan, metadata=b'{"workspace_format":"git"}')]
        for variant in variants:
            with self.subTest(plan=variant), self.assertRaises(LedgerError):
                self.adapter.check_write(variant)

    def test_init_requires_exact_tools_mode_and_empty_extensions(self):
        for init in ({"tools": ["Read", "Edit", "Bash"]}, {"tools": ["Read", "Read"]},
                     {"permissionMode": "plan"}, {"mcp_servers": ["external"]}, {"skills": ["external"]}):
            with self.subTest(init=init):
                self.prepare(init=init)
                self.assert_failed("claude_profile_mismatch")

    def test_missing_init_fails(self):
        self.prepare(scenario="missing-init")
        self.assert_failed("claude_profile_mismatch")

    def test_bash_tool_event_fails_and_stops_process(self):
        self.prepare(scenario="bash")
        self.assert_failed("command_violation")
        self.assertTrue(self.evidence("capture.json")["command_violation"])

    def test_invalid_final_result_fails(self):
        self.prepare(scenario="invalid-json")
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
        self.assertEqual(report["notice"], "Worker 嘗試存取範圍外 1 次，皆被拒絕")
        self.assertTrue(all((self.directory / name).is_file() for name in EVIDENCE_FILES))
        self.assertEqual(self.evidence("capture.json")["permission_denials"], 1)
        self.assertEqual(self.evidence("result.json")["template_payload"]["changed_files"], ["answer.txt"])
        self.assertEqual((self.repo / "answer.txt").read_bytes(), b"41\n")
        self.assertEqual((self.snapshot.workspace / "answer.txt").read_bytes(), b"42\n")
        self.assert_stopped()

    def test_assistant_text_supplies_the_final_json(self):
        self.prepare(scenario="assistant-final")
        self.assertEqual(self.dispatch()["state"], "DELIVERED")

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
