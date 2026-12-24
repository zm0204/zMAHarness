"""Claude write launch with a Python-only claude.exe stand-in and real snapshot edits."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import errno
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from uuid import uuid4

from mah import cli, delegate_workspace as dw
from mah.adapters import registry
from mah.adapters.claude_print import ClaudePrintAdapter
from mah.adapters.cli_common import InvocationPlan, _response_schema
from mah.catalog import load_repo_catalog
from mah.config import load_config
from mah.db import transaction
from mah.delivery_artifact import DeliveryLimits, EVIDENCE_FILES, verify_delivery
from mah.delivery_protocol import runner
from mah.delivery_service import DeliveryService, digest, snapshot_scope
from mah.ledger import GrantLedger, LedgerError, dump
from mah.model_detect import CACHE_FILENAME, cache_path, write_routing_cache
from mah.process_identity import probe_process
from mah.quota import QuotaState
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
    if scenario == "interrupted":
        time.sleep(20)
        Path("continued.txt").write_text("unexpected execution")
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
        self.exe = self.root / ("claude.exe" if os.name == "nt" else "claude")
        self.script = self.root / "claude.py"
        self.script.write_text(FAKE_CLAUDE, encoding="utf-8")
        self.exe.write_bytes(b"stand-in" if os.name == "nt" else b"\x7fELF")
        self.exe.chmod(0o755)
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
            self.assertEqual(args[:5], [sys.executable, "-I", "-B", "-S", str(runner.LAUNCHER)])
            offset = 5
            if sys.platform == "linux":
                self.assertEqual(args[offset], "--tree-empty-file")
                self.assertEqual(Path(args[offset + 1]).name, "tree-empty")
                offset += 2
            self.assertEqual(args[offset:offset + 2], ["--prompt-file", str(self.directory / "claude.prompt.txt")])
            offset += 2
            self.assertEqual(tuple(args[offset:-1]), (str(self.exe), *WRITE_FLAGS))
            self.assertEqual(json.loads(args[-1]), _response_schema(self.run_id, "delegate-implement", 2000))
            self.launches.append(args[offset:])
        self.assertEqual(args[offset], str(self.exe))
        args[offset:offset + 1] = [sys.executable, "-I", "-B", str(self.script)]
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

    def cli(self, *args, t4_enabled=False):
        config = self.root / "harness.local.toml"
        config.write_text(f'[paths]\nstate_dir = {json.dumps(self.ledger.database.parent.as_posix())}\n'
                          f'worktree_root = {json.dumps(self.worktrees.as_posix())}\n'
                          f'[adapters]\nenabled = ["claude-print"]\n'
                          f'claude_command = {json.dumps(self.exe.as_posix())}\n'
                          + ('[triggers]\nt4_delegate_enabled = true\n' if t4_enabled else ''), encoding="utf-8")
        with redirect_stdout(StringIO()) as stdout, redirect_stderr(StringIO()) as stderr:
            code = cli.main(["--config", str(config), *map(str, args)])
        return code, stdout.getvalue(), stderr.getvalue()

    def interrupt_after_edit(self, *args, **kwargs):
        if kwargs.get("eof"):
            return
        deadline = monotonic() + 5
        while (self.snapshot.workspace / "answer.txt").read_bytes() != b"42\n":
            if monotonic() >= deadline:
                self.fail("Fake Claude did not make its first edit")
            sleep(0.01)
        raise KeyboardInterrupt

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

    def assert_launch_state(self, state, *, used, active):
        run = self.ledger.get_run(self.run_id)
        self.assertEqual(run["state"] if run else None, state)
        self.assertEqual(self.ledger.get_grant(self.grant)["used_dispatches"], used)
        self.assertEqual([run["run_id"] for run in self.manager.status()], [self.run_id] if active else [])

    def cli_dispatch(self, run_id=None, *, automatic=False, template="delegate-implement"):
        with (patch.object(cli, "create_adapter", return_value=self.adapter),
              patch.object(cli, "RunManager", return_value=self.manager)):
            return self.cli("dispatch", "--grant", self.grant,
                *([] if automatic else ["--run-id", run_id or self.run_id]),
                "--template", template, "--adapter", "claude-print", "--model", "sonnet",
                "--effort", "low", "--task-file", self.directory / "task.md", "--workspace", self.snapshot.workspace)

    def assert_unreserved(self, status="ACTIVE", used=0):
        grant = self.ledger.get_grant(self.grant)
        self.assertEqual((grant["status"], grant["used_dispatches"]), (status, used))
        with transaction(self.ledger.database) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM runs").fetchone()[0], 0)
        self.spawn_mock.assert_not_called()

    def test_dispatch_uses_snapshot_run_id(self):
        self.prepare()
        code, output, error = self.cli_dispatch(automatic=True)
        self.assertEqual(code, 30, error)
        self.assertEqual(json.loads(output)["run_id"], self.run_id, error)
        self.assertEqual(self.ledger.get_run(self.run_id)["state"], "DELIVERED")

    def test_wrong_run_id_leaves_grant_available(self):
        self.prepare()
        with patch.object(self.adapter, "resolve_executable") as resolve:
            code, _, error = self.cli_dispatch("claude-" + uuid4().hex)
            self.assertEqual(code, 10)
            self.assertIn("核准沒有用掉", error)
            self.assertIn("--run-id", error)
            resolve.assert_not_called()
        self.assert_unreserved()
        self.cli_dispatch(self.run_id)
        self.assertEqual(self.ledger.get_run(self.run_id)["state"], "DELIVERED")

    def test_wrong_run_id_reports_grant_failure_first(self):
        self.prepare()
        expires_at = self.ledger.get_grant(self.grant)["expires_at"]
        past = "2000-01-01T00:00:00+00:00"
        for status, used, expiry, code, reason in (
            ("CLOSED", 0, expires_at, 12, "Grant has expired or closed"),
            ("ACTIVE", 0, past, 12, "Grant has expired or closed"),
            ("SUPERSEDED", 0, expires_at, 10, "An active grant for this repository is required"),
            ("EXHAUSTED", 1, expires_at, 11, "Grant has no remaining dispatches"),
            ("ACTIVE", 1, expires_at, 11, "Grant has no remaining dispatches"),
        ):
            with self.subTest(status=status, used=used, expiry=expiry):
                with transaction(self.ledger.database) as db:
                    db.execute("UPDATE grants SET status=?, used_dispatches=?, expires_at=? WHERE grant_id=?",
                               (status, used, expiry, self.grant))
                with patch.object(self.adapter, "resolve_executable") as resolve:
                    actual, _, error = self.cli_dispatch("claude-" + uuid4().hex)
                    self.assertEqual(actual, code, error)
                    self.assertIn(reason, error)
                    self.assertNotIn("核准沒有用掉", error)
                    resolve.assert_not_called()
                self.assert_unreserved("EXPIRED" if expiry == past else status, used)

    def test_snapshot_directories_checked_before_probe(self):
        self.prepare()
        scope = json.loads(self.ledger.get_grant(self.grant)["dispatch_scope_json"])
        for field in ("runs_root", "worktree_root"):
            with self.subTest(field=field):
                binding = scope["delivery_scope"]["snapshot"]
                original = binding[field]
                binding[field] = str(self.root / "other")
                with transaction(self.ledger.database) as db:
                    db.execute("UPDATE grants SET dispatch_scope_json=? WHERE grant_id=?", (dump(scope), self.grant))
                self.assertEqual(self.cli_dispatch()[0], 10)
                self.assert_unreserved()
                binding[field] = original

    def test_missing_snapshot_refused_before_reservation(self):
        self.prepare()
        scope = json.loads(self.ledger.get_grant(self.grant)["dispatch_scope_json"])
        del scope["delivery_scope"]["snapshot"]
        with transaction(self.ledger.database) as db:
            db.execute("UPDATE grants SET dispatch_scope_json=? WHERE grant_id=?", (dump(scope), self.grant))
        for automatic in (True, False):
            self.assertEqual(self.cli_dispatch(automatic=automatic)[0], 10)
            self.assert_unreserved()

    def test_read_only_dispatch_generates_fresh_id(self):
        self.prepare()
        with (patch.object(self.manager, "dispatch", return_value={"state": "SUCCEEDED"}) as dispatch,
              patch("mah.quota.refresh_routing_cache_best_effort")):
            self.assertEqual(self.cli_dispatch(automatic=True, template="review")[0], 0)
        generated = dispatch.call_args.kwargs["run_id"]
        self.assertRegex(generated, r"^claude-[0-9a-f]{32}$")
        self.assertNotEqual(generated, self.run_id)

    def fail_launcher_spawn(self, error):
        def spawn(argv, **options):
            if argv[0] == str(self.exe):
                return self.spawn(argv, **options)
            raise error
        return patch.object(self.adapter, "_spawn", side_effect=spawn)

    def launch_details(self, state):
        with transaction(self.manager.database) as db:
            return [json.loads(row[0]) for row in db.execute(
                "SELECT detail_json FROM run_events WHERE run_id=? AND to_state=? ORDER BY id", (self.run_id, state))]

    def test_rejection_before_reservation_and_cancellation_before_claim(self):
        self.prepare(card_version="0.0.0")
        self.assertEqual(self.cli_dispatch()[0], 10)
        self.assert_launch_state(None, used=0, active=False)
        for method in ("prepare", "claim_launch"):
            with self.subTest(method=method):
                self.prepare()
                with patch.object(self.manager, method, side_effect=OSError(errno.EIO, "before claim")):
                    self.assertEqual(self.cli_dispatch()[0], 2)
                self.assert_launch_state("CANCELLED", used=0, active=False)
                self.assertFalse(self.launch_details("LAUNCHING"))
        self.assertEqual(self.launches, [])
        self.assertFalse(self.exe.with_suffix(".pid").exists())

    def test_definite_spawn_errors_close_without_collecting_or_refunding(self):
        for number, winerror in [(value, None) for value in (errno.ENOENT, errno.EACCES, errno.ENOEXEC)] + [
                (None, value) for value in (2, 3, 5, 193)]:
            with self.subTest(errno=number, winerror=winerror):
                self.prepare()
                error = OSError(number, "definite spawn failure")
                error.winerror = winerror
                with self.fail_launcher_spawn(error):
                    code, stdout, stderr = self.cli_dispatch()
                self.assertEqual(code, 20, stderr)
                self.assertEqual(json.loads(stdout)["state_reason"], "process_not_started")
                self.assert_launch_state("FAILED", used=1, active=False)
                self.assertEqual(self.ledger.get_grant(self.grant)["status"], "EXHAUSTED")
                receipt = self.directory / "termination.receipt.json"
                self.assertEqual(json.loads(receipt.read_bytes()), dict(run_id=self.run_id, termination="not_started",
                    invocation_sha256=sha256((self.directory / "invocation.json").read_bytes()).hexdigest(),
                    errno=number, winerror=winerror))
                self.assertEqual(self.launch_details("FAILED")[0]["termination_receipt_sha256"],
                                 sha256(receipt.read_bytes()).hexdigest())
                self.assertFalse(self.launch_details("COLLECTING"))
                self.assertEqual(self.cli_dispatch("claude-" + uuid4().hex)[0], 11)
        self.assertEqual(self.launches, [])
        self.assertFalse(self.exe.with_suffix(".pid").exists())

    def test_ambiguous_spawn_error_keeps_active(self):
        self.prepare()
        with self.fail_launcher_spawn(OSError(errno.EIO, "ambiguous spawn failure")):
            self.assertEqual(self.cli_dispatch()[0], 21)
        self.assert_launch_state("SUBMISSION_UNKNOWN", used=1, active=True)
        self.assertFalse((self.directory / "termination.receipt.json").exists())
        self.assertEqual(self.launches, [])
        self.assertFalse(self.exe.with_suffix(".pid").exists())
        with self.assertRaisesRegex(LedgerError, "缺少 launcher") as raised:
            self.resolve_failure()
        self.assertEqual(raised.exception.code, 20)

    def test_definite_errno_outside_spawn_does_not_prove_no_process(self):
        self.prepare()
        responses = [self.adapter.worker_environment(), OSError(errno.EACCES, "before spawn")]
        with patch.object(self.adapter, "worker_environment", side_effect=responses):
            self.assertEqual(self.cli_dispatch()[0], 21)
        self.assert_launch_state("SUBMISSION_UNKNOWN", used=1, active=True)
        self.assertFalse((self.directory / "termination.receipt.json").exists())
        self.assertEqual(self.launches, [])

    def test_termination_receipt_recovers_rolled_back_transition(self):
        self.prepare()
        change = self.manager._change

        def rollback(db, run, state, **details):
            if state == "FAILED":
                raise RuntimeError("controller stopped before committing FAILED")
            return change(db, run, state, **details)

        with (self.fail_launcher_spawn(OSError(errno.ENOENT, "not started")),
              patch.object(self.manager, "_change", side_effect=rollback), self.assertRaises(RuntimeError)):
            self.dispatch()
        self.assert_launch_state("LAUNCHING", used=1, active=True)
        path = self.directory / "termination.receipt.json"
        raw = path.read_bytes()
        path.write_bytes(dw.canonical(json.loads(raw) | {"invocation_sha256": "0" * 64}))
        with self.assertRaisesRegex(LedgerError, "缺少 launcher"):
            self.resolve_failure()
        path.write_bytes(raw)
        self.assertEqual(self.resolve_failure()["state_reason"], "process_not_started")
        self.assert_launch_state("FAILED", used=1, active=False)

    def resolve_failure(self):
        return DeliveryService(self.manager).resolve(self.run_id, action="mark_failed", reason="操作者中斷")

    def stop_before_release(self, method="mark_write_releasing", error=None):
        launchers = []

        def track(argv, **options):
            process = self.spawn(argv, **options)
            if argv[0] != str(self.exe):
                launchers.append(process)
            return process

        def interrupt(*args, **kwargs):
            self.assertIsNone(launchers[0].poll())
            self.assertFalse(self.exe.with_suffix(".pid").exists())
            raise error or runner.ProtocolError("injected before release")

        with (patch.object(self.adapter, "_spawn", side_effect=track),
              patch.object(self.manager, method, side_effect=interrupt),
              self.assertRaises(type(error) if error else LedgerError) as raised):
            self.dispatch()
        if error is None:
            self.assertEqual(raised.exception.code, 21)
        self.assertIsNotNone(launchers[0].poll())
        self.assertFalse(self.exe.with_suffix(".pid").exists())
        return launchers[0].pid

    def test_controller_disappears_between_spawn_and_mark_running(self):
        self.prepare()
        self.stop_before_release("mark_running", BaseException("controller gone"))
        self.assert_launch_state("LAUNCHING", used=1, active=True)
        self.assertFalse(self.launch_details("RUNNING"))
        with (patch.object(self.manager, "process_probe", return_value=("gone", None)),
              self.assertRaisesRegex(LedgerError, "主控程序消失") as raised):
            self.resolve_failure()
        self.assertEqual(raised.exception.code, 20)
        self.assert_launch_state("LAUNCHING", used=1, active=True)

    def test_waiting_launcher_requires_creation_identity_and_unsealed_run(self):
        self.prepare()
        pid = self.stop_before_release()
        self.assert_launch_state("SUBMISSION_UNKNOWN", used=1, active=True)
        detail, = self.launch_details("RUNNING")
        self.assertEqual(detail["write_launch"]["stage"], "waiting")
        self.assertEqual(detail["process"]["pid"], pid)
        for status in (("alive", "reused"), ("gone", "mismatched"), ("unknown", None)):
            with (self.subTest(status=status), patch.object(self.manager, "process_probe", return_value=status),
                  self.assertRaisesRegex(LedgerError, "無法確認已結束")):
                self.resolve_failure()
        with (patch.object(self.manager, "process_probe", side_effect=PermissionError),
              self.assertRaisesRegex(LedgerError, "無法確認已結束")):
            self.resolve_failure()
        with transaction(self.manager.database) as db:
            db.execute("UPDATE run_events SET detail_json=? WHERE run_id=? AND to_state='RUNNING'",
                       (dump(detail | {"process": {"pid": pid}}), self.run_id))
        with self.assertRaisesRegex(LedgerError, "無法確認已結束"):
            self.resolve_failure()
        with transaction(self.manager.database) as db:
            db.execute("UPDATE run_events SET detail_json=? WHERE run_id=? AND to_state='RUNNING'",
                       (dump(detail), self.run_id))
        sealed = self.directory / "delivery" / self.run_id
        sealed.mkdir(parents=True)
        with self.assertRaisesRegex(LedgerError, "已有封存交付"):
            self.resolve_failure()
        self.assert_launch_state("SUBMISSION_UNKNOWN", used=1, active=True)
        sealed.rmdir()
        self.assertEqual(self.resolve_failure()["state"], "FAILED")
        self.assert_launch_state("FAILED", used=1, active=False)

    def test_parallel_resolve_closes_waiting_launcher_once(self):
        self.prepare()
        self.stop_before_release()
        barrier = Barrier(2)

        def resolve():
            barrier.wait(timeout=10)
            try:
                return self.resolve_failure()["state"]
            except LedgerError as exc:
                return exc.code, str(exc)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: resolve(), range(2)))
        self.assertCountEqual(outcomes, ["FAILED", (20, "Run 已結案")])
        self.assertEqual(len(self.launch_details("FAILED")), 1)
        self.assert_launch_state("FAILED", used=1, active=False)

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
        with patch("mah.fake_adapter.FakeAdapter.dispatch_delivery", side_effect=AssertionError("synthetic dispatch")):
            self.assertEqual(self.dispatch()["state"], "DELIVERED")
        self.assertFalse(self.evidence("invocation.json").get("synthetic"))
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
        for scenario, reason in (("missing-structured", "result_missing"),
                                 ("invalid-structured", "result_fields_mismatch"),
                                 ("later-invalid-structured", "result_missing")):
            with self.subTest(scenario=scenario):
                self.prepare(scenario=scenario)
                self.assert_failed(reason)

    def test_nonempty_reported_commands_fail(self):
        self.prepare(payload={"commands_run": [dict(cmd="Bash", exit_code=0, summary="unexpected")]})
        self.assert_failed("command_violation")

    def test_approved_timeout_stops_process(self):
        self.prepare(scenario="timeout", timeout=1)
        report = self.dispatch()
        self.assertEqual((report["state"], report["state_reason"], report["delivery"]), ("FAILED", "timeout", None))
        self.assertEqual(self.evidence("invocation.json")["timeout_s"], 1)
        self.assertTrue(self.evidence("capture.json")["timed_out"])
        self.assertFalse((self.directory / "DONE").exists())
        self.assert_stopped()
        self.assertEqual(self.manager.status(), [])
        self.assertIsNotNone(report["finished_at"])
        self.assertEqual(self.ledger.get_grant(self.grant)["status"], "EXHAUSTED")

    def test_timeout_cli_and_cleanup_retention(self):
        self.prepare(scenario="timeout", timeout=1)
        code, stdout, stderr = self.cli_dispatch()
        self.assertEqual(code, 20, stderr)
        self.assertEqual(json.loads(stdout)["state_reason"], "timeout")
        self.assertEqual(stderr.splitlines(), ["Worker 逾時，程序已全部結束；沒有交付，這次核准已用掉。"])
        self.assertEqual(self.cli("collect", self.run_id)[0], 20)
        self.assertEqual(self.cli("delivery", "export", self.run_id, "--output", self.root / "out.patch")[0], 20)
        self.assertFalse((self.root / "out.patch").exists())
        code, stdout, stderr = self.cli("cleanup", "--older-than-days", 30)
        self.assertEqual(code, 0, stderr)
        entry, = json.loads(stdout)["runs"]
        self.assertEqual((entry["action"], entry["reason"]), ("keep", "not_expired"), entry)
        code0, _, stderr0 = self.cli("cleanup", "--older-than-days", 0)
        self.assertEqual(code0, 2)
        self.assertIn("retain_run_dirs_days", stderr0)
        with patch("mah.cleanup.utc_now", return_value=datetime.now(UTC) + timedelta(days=2)):
            code, stdout, stderr = self.cli("cleanup", "--older-than-days", 1)
            self.assertEqual(code, 0, stderr)
            entry, = json.loads(stdout)["runs"]
            self.assertEqual(entry["action"], "delete", entry)

    def legacy_timeout(self):
        self.prepare(scenario="timeout", timeout=1)

        def record(run_id, exit_code, termination, failure):
            self.assertEqual(termination, "timeout")
            with transaction(self.manager.database) as db:
                self.manager._change(db, self.manager._run(db, run_id), "TIMED_OUT",
                                     reason=termination, exit_code=exit_code)

        with patch.object(self.manager, "record_write_exit", side_effect=record):
            self.assertEqual(self.dispatch()["state"], "TIMED_OUT")
        return ("resolve", self.run_id, "--mark-failed", "--reason", "舊逾時結案")

    def test_resolve_legacy_timeout(self):
        command = self.legacy_timeout()
        self.assertEqual(self.cli(*command[:-2])[0], 20)
        code, stdout, stderr = self.cli(*command)
        self.assertEqual(code, 0, stderr)
        report = json.loads(stdout)
        self.assertEqual((report["state"], report["state_reason"], report["delivery"]), ("FAILED", "舊逾時結案", None))
        self.assertEqual(self.ledger.get_grant(self.grant)["status"], "EXHAUSTED")

    def test_legacy_timeout_requires_bound_tree_and_capture(self):
        command = self.legacy_timeout()
        receipt = self.directory / "process.receipt.json"
        original = self.evidence(receipt.name)
        receipt.unlink()
        for changes, message in ((None, "缺少 process.receipt.json"), (dict(run_id="other"), "與本 Run 不符"),
                                 (dict(tree_empty=False), "程序樹"), (dict(tree_empty=1), "程序樹"),
                                 (dict(invocation_sha256="0" * 64), "派工雜湊不符"),
                                 (dict(capture_sha256="0" * 64), "雜湊不符")):
            with self.subTest(changes=changes):
                if changes:
                    receipt.write_bytes(dw.canonical(original | changes))
                code, _, stderr = self.cli(*command)
                self.assertEqual(code, 20)
                self.assertIn(message, stderr)
                self.assertEqual(self.ledger.get_run(self.run_id)["state"], "TIMED_OUT")

        receipt.write_bytes(dw.canonical(original))
        (self.directory / "capture.json").unlink()
        code, _, stderr = self.cli(*command)
        self.assertEqual(code, 20)
        self.assertIn("缺少 capture.json", stderr)
        self.assertEqual(self.ledger.get_run(self.run_id)["state"], "TIMED_OUT")

    def test_legacy_timeout_refuses_sealed_delivery(self):
        command = self.legacy_timeout()
        for path in (self.directory / ".pending" / ("delivery-" + self.run_id), self.directory / "delivery" / self.run_id):
            path.mkdir(parents=True, exist_ok=True)
            (path / "SEALED").touch()
            code, _, stderr = self.cli(*command)
            self.assertEqual(code, 20)
            self.assertIn("已有封存交付", stderr)
            (path / "SEALED").unlink()
            path.rmdir()
        with transaction(self.manager.database) as db:
            db.execute("INSERT INTO deliveries VALUES (?,?,?,?)", ("sealed", self.run_id, "2026-01-01", "a" * 64))
        code, _, stderr = self.cli(*command)
        self.assertEqual(code, 20)
        self.assertIn("已有封存交付", stderr)
        self.assertEqual(self.ledger.get_run(self.run_id)["state"], "TIMED_OUT")

    def test_confirmed_interrupt_fails_without_refund_or_delivery(self):
        self.prepare(scenario="interrupted")
        with patch.object(self.adapter, "_audit_write_output", side_effect=self.interrupt_after_edit):
            report = self.dispatch()
        self.assertEqual((report["state"], report["state_reason"], report["delivery"]), ("FAILED", "interrupted", None))
        self.assertTrue(self.evidence("capture.json")["partial"])
        self.assert_stopped()
        self.assertFalse((self.directory / "DONE").exists())
        self.assertEqual((self.repo / "answer.txt").read_bytes(), b"41\n")
        self.assertEqual(json.loads(self.cli("status", "--active")[1]), [])
        grant = self.ledger.get_grant(self.grant)
        self.assertEqual((grant["status"], grant["used_dispatches"]), ("EXHAUSTED", 1))

    def test_released_interrupt_without_receipt_requires_whole_tree_evidence(self):
        self.prepare(scenario="interrupted")
        stop = runner._stop

        def stop_without_confirmation(process, job):
            stop(process, job)
            raise runner.ProtocolError("missing cleanup confirmation")

        with (patch.object(self.adapter, "_audit_write_output", side_effect=self.interrupt_after_edit),
              patch.object(runner, "_stop", side_effect=stop_without_confirmation),
              self.assertRaisesRegex(LedgerError, "無法封存") as raised):
            self.dispatch()
        self.assertEqual(raised.exception.code, 21)
        self.assert_launch_state("SUBMISSION_UNKNOWN", used=1, active=True)
        waiting, released = self.launch_details("RUNNING")
        self.assertEqual(released["process"], waiting["process"])
        self.assertEqual(released["write_launch"]["stage"], "release_pending")
        self.assertEqual(probe_process(released["process"]["pid"])[0], "gone")
        self.assertEqual(probe_process(int(self.exe.with_suffix(".pid").read_text(encoding="ascii")))[0], "gone")
        self.assertFalse((self.directory / "process.receipt.json").exists())
        self.assertNotEqual(self.cli("collect", self.run_id)[0], 0)
        cli_args = ("resolve", self.run_id, "--mark-failed", "--reason", "操作者中斷")
        sealed = self.directory / ".pending" / ("delivery-" + self.run_id) / "SEALED"
        sealed.parent.mkdir(parents=True)
        sealed.touch()
        self.assertIn("已有封存交付", self.cli(*cli_args)[2])
        sealed.unlink()
        if sys.platform == "linux":
            marker = self.directory / "tree-empty"
            saved = marker.rename(self.directory / "tree-empty.saved")
            with self.assertRaisesRegex(LedgerError, "整棵程序樹") as denied:
                self.resolve_failure()
            saved.rename(marker)
            report = self.resolve_failure()
        else:
            owner = self.launch_details("LAUNCHING")[0]["process"]["pid"]
            self.assertEqual(owner, os.getpid())
            with self.assertRaisesRegex(LedgerError, "整棵程序樹") as denied:
                self.resolve_failure()
            with patch.object(self.manager, "process_probe", side_effect=lambda pid: (
                    ("alive", "reused-owner") if pid == owner else probe_process(pid))):
                with self.assertRaisesRegex(LedgerError, "整棵程序樹"):
                    self.resolve_failure()
            with patch.object(self.manager, "process_probe", side_effect=lambda pid: (
                    ("gone", None) if pid == owner else probe_process(pid))):
                report = self.resolve_failure()
        self.assertEqual(denied.exception.code, 20)
        self.assertEqual((report["state"], report["state_reason"], report["delivery"]), ("FAILED", "操作者中斷", None))
        self.assertEqual(self.manager.status(), [])
        self.assertEqual(self.ledger.get_grant(self.grant)["used_dispatches"], 1)
        self.assertFalse((self.directory / "DONE").exists())
        self.assertEqual((self.repo / "answer.txt").read_bytes(), b"41\n")

    def test_mark_failed_refuses_live_unknown_and_reused_launch_identity(self):
        self.prepare(scenario="interrupted")

        def resolve_while_running(*args, **kwargs):
            if kwargs.get("eof"):
                return
            pid = self.ledger.get_run(self.run_id)["pid"]
            self.assertEqual(probe_process(pid)[0], "alive")
            command = ("resolve", self.run_id, "--mark-failed", "--reason", "操作中斷")
            code, _, stderr = self.cli(*command)
            self.assertEqual(code, 20)
            self.assertIn("啟動程序仍存在", stderr)
            for status in (("unknown", None), ("alive", "other-creation-identity")):
                with patch.object(cli, "RunManager", side_effect=lambda ledger, **options: RunManager(
                        ledger, process_probe=lambda pid: status, **options)):
                    code, _, stderr = self.cli(*command)
                    self.assertEqual(code, 20)
                    self.assertIn("無法確認已結束", stderr)
            self.assertEqual(self.ledger.get_run(self.run_id)["state"], "RUNNING")
            raise KeyboardInterrupt

        with patch.object(self.adapter, "_audit_write_output", side_effect=resolve_while_running):
            self.assertEqual(self.dispatch()["state"], "FAILED")

    def test_prepare_warns_only_for_mixed_write_files_without_changing_card(self):
        _, card, command = self.t4_worker_quota_fixture(trigger="T5")
        for name, data in (("answer.txt", b"a\r\nb\n"), ("windows.txt", b"a\r\nb\r\n"),
                           ("unix.txt", b"a\nb\n"), ("notes.txt", b"a\nb\r\n")):
            (self.repo / name).write_bytes(data)
        self.git("add", ".")
        self.git("commit", "-qm", "line endings")
        writes = [dict(path=name, action="modify") for name in ("answer.txt", "windows.txt", "unix.txt")]
        writes.append(dict(path="new.txt", action="create"))
        (self.root / "scope.json").write_bytes(dw.canonical(dict(
            read_scope=["notes.txt"], write_scope=writes, acceptance_plan=[])))
        run_id = "claude-" + uuid4().hex
        snapshot = dw.prepare_snapshot(self.repo, run_id, ["notes.txt"], writes,
            worktree_root=self.worktrees, runs_root=self.manager.root)
        command += ("--model", "sonnet", "--effort", "low", "--run-id", run_id)
        with patch.object(dw, "prepare_snapshot", return_value=snapshot), patch.object(cli, "uuid4", return_value=uuid4()):
            code, rendered, warning = self.cli(*command)
            self.assertEqual(code, 0, warning)
            self.assertEqual(len(warning.splitlines()), 1)
            self.assertIn("answer.txt", warning)
            self.assertIn("先統一換行", warning)
            self.assertIn("max_changed_lines", warning)
            original = card.read_bytes()
            card.unlink()
            with patch.object(cli, "warn_mixed_line_endings"):
                self.assertEqual(self.cli(*command), (0, rendered, ""))
            self.assertEqual(card.read_bytes(), original)

    def test_delegate_prepare_binds_snapshot_and_creates_no_grant_or_model(self):
        version = ".".join(self.tested[:2] + [str(int(self.tested[2]) + 1)])
        self.exe.with_suffix(".json").write_bytes(dw.canonical({"version": version}))
        task_file = self.root / "task.md"
        task_file.write_bytes(b"Update answer.txt")
        (self.repo / "notes.txt").write_bytes(b"read-only\n")
        self.git("add", "notes.txt")
        self.git("commit", "-qm", "read-only input")
        scope_file, card_file = self.root / "scope.json", self.root / "card.json"
        plan = [dict(test_id="answer", argv=[sys.executable, "-V"], cwd_relative=".",
                     environment_policy_sha256=digest({}))]
        module = dict(argv=[sys.executable], name="fixture", version="1", ruleset_sha256="a" * 64)
        scope_file.write_bytes(dw.canonical(dict(read_scope=["notes.txt"], write_scope=[
            dict(path="answer.txt", action="modify"), dict(path="new.txt", action="create")],
            limits={"max_changed_lines": 12}, module_roots=[str(self.root)], modules=[module], acceptance_plan=plan)))
        command = ("delegate", "prepare", "--repo", self.repo, "--task-file", task_file, "--scope-file", scope_file,
                   "--output", card_file, "--model", "sonnet", "--effort", "low", "--task-key", "answer",
                   "--ttl-minutes", 30, "--timeout", 180)
        disabled = replace(registry.policy_for("claude-print"), allows_delegate_implement=False)
        with (patch.dict(registry.ADAPTER_POLICIES, {"claude-print": disabled}),
              patch.object(ClaudePrintAdapter, "_spawn", side_effect=self.spawn) as spawn):
            code, rendered, stderr = self.cli(*command)
            self.assertEqual(code, 0, stderr)
            self.assertEqual(spawn.call_count, 1)
            self.assertEqual(list(map(str, spawn.call_args.args[0])), [str(self.exe), "--version"])
            self.assertEqual(self.cli("card", "create", "--file", card_file)[0], 2)
        self.assertEqual(rendered, f"""【zMAHarness 委派實作】
【觸發原因】T5 · 使用者明確要求
【寫入檔案】修改 answer.txt、新增 new.txt
【唯讀檔案】notes.txt
【規模上限】20 個變更檔案、12 行新增與刪除合計、1,048,576 位元組每檔、5,242,880 位元組變更檔案合計、1,048,576 位元組修補檔
【檢查政策】核心檢查。外掛程式分析（fixture）
【模型】sonnet
【Claude CLI 版本】{version}
【授權限制】僅派工 1 次
Worker 只能讀寫這些檔案，不能執行指令或連網；測試由主控跑
""")
        card = json.loads(card_file.read_bytes())
        binding = card["delivery_scope"]
        self.assertEqual((card["trigger_ids"], card["prepare_mode"], card["max_dispatches"]), (["T5"], "explicit", 1))
        self.assertFalse({"trigger_evidence", "controller"} & card.keys())
        self.assertEqual((card["ttl_minutes"], card["timeout_seconds"]), (30, 180))
        self.assertEqual(card["task_sha256"], sha256(task_file.read_bytes()).hexdigest())
        self.assertEqual(binding["profile"], "claude-write-v1")
        self.assertEqual(binding["acceptance_plan"], plan)
        self.assertEqual(binding["limits"]["max_changed_lines"], 12)
        self.assertEqual(binding["policy"]["limits"], binding["limits"])
        self.assertEqual(binding["policy"]["modules"], [module])
        self.assertEqual(binding["write_scope"], {"answer.txt": "modify", "new.txt": "create"})
        self.assertEqual((Path(card["workspace_path"]) / "notes.txt").read_bytes(), b"read-only\n")
        self.assertEqual(self.cli("card", "create", "--file", card_file), (0, rendered, ""))
        stored = json.loads(self.cli("card", "show", card["card_id"], "--json")[1])
        self.assertEqual(stored["content_sha256"], self.ledger.get_card(card["card_id"])["content_sha256"])
        self.assertEqual(self.ledger.list_grants(), [])
        self.assertFalse(self.exe.with_suffix(".pid").exists())

    def test_t4_prepare_and_card_create_recheck_cache_without_grant_or_launch(self):
        now = datetime(2026, 12, 10, 1, tzinfo=UTC)
        version = ".".join(self.tested)
        self.exe.with_suffix(".json").write_bytes(dw.canonical({"version": version}))
        task_file, scope_file, card_file = (self.root / name for name in ("task.md", "scope.json", "card.json"))
        task_file.write_bytes(b"Update answer.txt")
        scope_file.write_bytes(dw.canonical(dict(read_scope=[],
            write_scope=[dict(path="answer.txt", action="modify")], acceptance_plan=[])))
        t5 = ("delegate", "prepare", "--repo", self.repo, "--task-file", task_file, "--scope-file", scope_file,
              "--output", card_file, "--model", "sonnet", "--effort", "low", "--task-key", "answer")
        prepare = (*t5, "--trigger", "T4")
        create = ("card", "create", "--file", card_file)

        def cache(percent, *, fetched=now, reset=now + timedelta(hours=1)):
            config = load_config(self.root / "harness.local.toml")
            self.assertTrue(write_routing_cache(cache_path(config), {"quota": {"chatgpt": dict(
                state="ok", source="app_server", fetched_at=fetched.isoformat(), windows=[
                    dict(name="five_hour", used_percent=percent, resets_at=reset.isoformat())])}}))

        with (patch("mah.cli.utc_now", return_value=now), patch("mah.route.login_reasons", return_value=[]),
              patch.object(ClaudePrintAdapter, "check_write_version", return_value=version)):
            for controller in ((), ("--controller", "claude"), ("--controller", "gemini"), ("--controller", "other")):
                with self.subTest(controller=controller):
                    code, _, error = self.cli(*prepare, *controller, t4_enabled=True)
                    self.assertEqual(code, 2)
                    self.assertIn("--controller gpt 或 codex", error)
            cache(69)
            prepare = (*prepare, "--controller", "codex")
            code, _, error = self.cli(*prepare, t4_enabled=True)
            self.assertEqual(code, 2)
            self.assertIn("低於 T4 門檻", error)
            self.assertFalse(card_file.exists())
            self.assertFalse(self.worktrees.exists())

            cache(70)
            code, rendered, error = self.cli(*prepare, t4_enabled=True)
            self.assertEqual(code, 0, error)
            self.assertIn(f"【觸發原因】T4 · 主控額度吃緊（Codex 已用 70%，視窗 five_hour，快照時間 {now.isoformat()}）",
                          rendered)
            card = json.loads(card_file.read_bytes())
            self.assertEqual((card["trigger_ids"], card["prepare_mode"]), (["T4"], "card"))
            self.assertEqual(card["trigger_evidence"], dict(controller_pool="chatgpt", worker_pool="claude", threshold=70,
                evaluated_at=now.isoformat(timespec="microseconds"), snapshot=dict(source="app_server", stale=False,
                    window="five_hour", used_percent=70, fetched_at=now.isoformat(),
                    resets_at=(now + timedelta(hours=1)).isoformat())))
            for percent, changes in ((69, {}), (100, {"reset": now}),
                                     (100, {"fetched": now - timedelta(hours=25)})):
                with self.subTest(percent=percent, changes=changes):
                    cache(percent, **changes)
                    code, _, error = self.cli(*create, t4_enabled=True)
                    self.assertEqual(code, 2)
                    self.assertIn("python -B -m mah", error)
                    self.assertIn("delegate prepare", error)
                    self.assertIsNone(self.ledger.get_card(card["card_id"]))
            later = now + timedelta(hours=2)
            cache(100, fetched=later, reset=later + timedelta(hours=1))
            with patch("mah.cli.utc_now", return_value=later):
                code, _, error = self.cli(*create, t4_enabled=True)
            self.assertEqual(code, 2)
            self.assertIn("卡片綁定的額度視窗已重設", error)
            cache(70)
            self.assertEqual(self.cli(*create, t4_enabled=True), (0, rendered, ""))
            stored = self.ledger.get_card(card["card_id"])
            self.assertEqual(self.cli("card", "show", card["card_id"]), (0, rendered, ""))
            tampered = json.loads(stored["content_json"])
            tampered["trigger_evidence"]["snapshot"]["used_percent"] = 71
            with transaction(self.ledger.database) as db:
                db.execute("UPDATE cards SET content_json = ? WHERE card_id = ?",
                           (dump(tampered), card["card_id"]))
            code, _, error = self.cli("grant", "approve", card["card_id"], "--sha", stored["content_sha256"],
                                      "--via", "codex_prompt")
            self.assertEqual(code, 10)
            self.assertIn("Card hash does not match", error)
            self.assertEqual(self.cli("card", "reject", card["card_id"])[0], 0)
            self.assertEqual(self.ledger.get_card(card["card_id"])["status"], "REJECTED")
            card_file.unlink()
            code, same_family, error = self.cli(*t5, "--controller", "claude")
            self.assertEqual(code, 0, error)
            self.assertIn("【額度與視角】同家族、同額度池，不省主控額度、沒有異質視角\n", same_family)
            self.assertEqual(self.cli(*create), (0, same_family, ""))
        self.assertEqual(self.ledger.list_grants(), [])
        with transaction(self.ledger.database) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM runs").fetchone()[0], 0)
        self.assertEqual(self.launches, [])
        self.assertFalse(self.exe.with_suffix(".pid").exists())

    def test_delegate_prepare_refuses_untested_version_before_publishing(self):
        self.exe.with_suffix(".json").write_bytes(dw.canonical({"version": f"{int(self.tested[0]) + 1}.0.0"}))
        task_file, scope_file, card_file = (self.root / name for name in ("task.md", "scope.json", "card.json"))
        task_file.write_bytes(b"Update answer.txt")
        scope_file.write_bytes(dw.canonical(dict(read_scope=[],
            write_scope=[dict(path="answer.txt", action="modify")], acceptance_plan=[])))
        with patch.object(ClaudePrintAdapter, "_spawn", side_effect=self.spawn) as spawn:
            code, _, stderr = self.cli("delegate", "prepare", "--repo", self.repo, "--task-file", task_file,
                                      "--scope-file", scope_file, "--output", card_file, "--model", "sonnet",
                                      "--effort", "low", "--task-key", "answer")
        self.assertEqual(code, 14, stderr)
        self.assertEqual(spawn.call_count, 1)
        self.assertFalse(card_file.exists())
        self.assertFalse(self.worktrees.exists())
        self.assertEqual(self.ledger.list_grants(), [])

    def t4_worker_quota_fixture(self, trigger="T4"):
        now = datetime(2026, 12, 10, 1, tzinfo=UTC)
        self.enterContext(patch("mah.cli.utc_now", return_value=now))
        self.enterContext(patch("mah.route.login_reasons", return_value=[]))
        self.enterContext(patch.object(ClaudePrintAdapter, "check_write_version", return_value=".".join(self.tested)))
        task, scope, card = (self.root / name for name in ("task.md", "scope.json", "card.json"))
        task.write_bytes(b"Update answer.txt")
        scope.write_bytes(dw.canonical(dict(read_scope=[],
            write_scope=[dict(path="answer.txt", action="modify")], acceptance_plan=[])))
        prepare = ("delegate", "prepare", "--repo", self.repo, "--task-file", task, "--scope-file", scope,
                   "--output", card, "--task-key", "answer", "--trigger", trigger, "--controller", "codex")
        return now, card, prepare

    def cache_t4_worker_quota(self, now, state):
        reset = (now + timedelta(hours=1)).isoformat()
        quota = {
            "chatgpt": dict(state="ok", source="app_server", fetched_at=now.isoformat(), windows=[
                dict(name="five_hour", used_percent=90, resets_at=reset)]),
            "claude": dict(state="unknown", source="claude_usage", fetched_at=now.isoformat()),
        }
        if state == "exhausted":
            quota["claude"].update(state="ok", windows=[dict(name="session", used_percent=100, resets_at=reset)])
        elif state == "cooling":
            quota["claude"].update(state="cooling", until=reset)
        self.assertTrue(write_routing_cache(self.ledger.database.with_name(CACHE_FILENAME), {"quota": quota}))

    def test_t4_prepare_refuses_unavailable_worker_and_requires_recommended_target(self):
        now, card, prepare = self.t4_worker_quota_fixture()
        for state, reason in (("exhausted", "額度已用完"), ("cooling", "冷卻中")):
            with self.subTest(state=state):
                self.cache_t4_worker_quota(now, state)
                code, _, error = self.cli(*prepare, "--model", "sonnet", "--effort", "low", t4_enabled=True)
                self.assertEqual(code, 2, error)
                self.assertIn("Worker", error)
                self.assertIn(reason, error)
        self.cache_t4_worker_quota(now, "unknown")
        for model, effort in (("sonnet", "medium"), ("opus", "low")):
            with self.subTest(model=model, effort=effort):
                code, _, error = self.cli(*prepare, "--model", model, "--effort", effort, t4_enabled=True)
                self.assertEqual(code, 2, error)
                self.assertIn("claude-print / sonnet · low", error)
        self.assertFalse(card.exists())
        self.assertFalse(self.worktrees.exists())

    def test_t4_card_create_refuses_worker_quota_that_changed_after_prepare(self):
        now, card, prepare = self.t4_worker_quota_fixture()
        self.cache_t4_worker_quota(now, "unknown")
        code, rendered, error = self.cli(*prepare, "--model", "sonnet", "--effort", "low", t4_enabled=True)
        self.assertEqual(code, 0, error)
        card_id = json.loads(card.read_bytes())["card_id"]
        for state, reason in (("exhausted", "額度已用完"), ("cooling", "額度池冷卻中")):
            with self.subTest(state=state):
                self.cache_t4_worker_quota(now, state)
                code, _, error = self.cli("card", "create", "--file", card, t4_enabled=True)
                self.assertEqual(code, 2)
                self.assertIn("python -B -m mah", error)
                self.assertIn("delegate prepare", error)
                self.assertIn(f"Worker（Claude）{reason}", error)
                self.assertIsNone(self.ledger.get_card(card_id))
        self.cache_t4_worker_quota(now, "unknown")
        self.assertEqual(self.cli("card", "create", "--file", card, t4_enabled=True), (0, rendered, ""))
        self.assertEqual(self.ledger.list_grants(), [])

    def check_delegate_flow(self, trigger, approve):
        now, path, prepare = self.t4_worker_quota_fixture(trigger)
        if trigger == "T4":
            self.cache_t4_worker_quota(now, "unknown")
        self.run_id = run_id = "claude-" + uuid4().hex
        self.directory = self.manager.root / run_id
        argv = [sys.executable, "-I", "-B", "-c",
                "from pathlib import Path; assert Path('answer.txt').read_bytes() == b'42\\n'"]
        plan = dict(test_id="answer", argv=argv, cwd_relative=".", environment_policy_sha256=digest({}))
        scope = self.root / "scope.json"
        scope.write_bytes(dw.canonical(json.loads(scope.read_bytes()) | {"acceptance_plan": [plan]}))
        self.enterContext(patch("mah.route.get_quota_states", side_effect=AssertionError("live probe")))
        refresh = self.enterContext(patch("mah.quota.refresh_routing_cache_best_effort"))
        self.addCleanup(refresh.assert_not_called)
        self.enterContext(patch.object(ClaudePrintAdapter, "_spawn", side_effect=self.spawn))

        def command(*args, expected=0):
            code, stdout, stderr = self.cli(*args, t4_enabled=trigger == "T4")
            self.assertEqual(code, expected, stderr)
            return stdout

        with patch("mah.route.datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            routed = json.loads(command("route", "--repo", self.repo, "--task", "delegate_implement",
                "--level", "standard", "--mode", "worktree", "--controller", "codex"))
        self.assertEqual(routed["t4"]["eligible"], trigger == "T4")
        worker = routed["recommended"]
        self.assertEqual(worker["adapter"], "claude-print")
        target = ("--model", worker["model"], "--effort", worker["effort"])
        prepare = (*prepare, *target, "--run-id", run_id)
        create = ("card", "create", "--file", path)
        blocked = QuotaState("claude", "cooling", until=(now + timedelta(minutes=1)).isoformat())
        expired = replace(blocked, until=now.isoformat())
        with patch("mah.quota.derive_worker_cooldowns", return_value={"claude": blocked}) as cooldown:
            code, _, error = self.cli(*prepare, t4_enabled=True)
            self.assertEqual(code, 2)
            self.assertIn("冷卻中", error)
            self.assertFalse(path.exists())
            self.assertFalse(self.worktrees.exists())
            cooldown.return_value = {"claude": expired}
            rendered = command(*prepare)
            card = json.loads(path.read_bytes())
            card_id = card["card_id"]
            self.assertEqual(card["trigger_ids"], [trigger])
            cooldown.return_value = {"claude": blocked}
            code, _, error = self.cli(*create, t4_enabled=True)
            self.assertEqual(code, 2)
            self.assertIn("冷卻中", error)
            self.assertIsNone(self.ledger.get_card(card_id))
            if trigger == "T4":
                altered = card | {"trigger_evidence": card["trigger_evidence"] | {"worker_pool": "other"}}
                path.write_bytes(dw.canonical(altered))
                code, _, error = self.cli(*create, t4_enabled=True)
                self.assertEqual(code, 2)
                self.assertIn("額度池不符", error)
                self.assertIsNone(self.ledger.get_card(card_id))
                path.write_bytes(dw.canonical(card))
            cooldown.return_value = {"claude": expired}
            self.assertEqual(command(*create), rendered)
        stored = self.ledger.get_card(card_id)
        self.assertEqual(stored["status"], "PROPOSED")
        self.assertEqual(self.ledger.list_grants(), [])
        self.assertEqual(self.launches, [])
        consent = ("grant", "approve", card_id, "--sha", stored["content_sha256"], "--via", "codex_prompt")
        if not approve:
            command("card", "reject", card_id)
            self.assertEqual(self.ledger.get_card(card_id)["status"], "REJECTED")
            command(*consent, expected=10)
            self.assertEqual(self.ledger.list_grants(), [])
            self.assertIsNone(self.ledger.get_run(run_id))
            self.assertEqual(self.launches, [])
            return

        summary = json.loads(command(*consent))
        self.assertNotIn("dispatch_scope", summary)
        grant = json.loads(command("grant", "show", summary["grant_id"]))
        self.assertEqual((grant["max_dispatches"], grant["used_dispatches"]), (1, 0))
        self.assertEqual(len(self.ledger.list_grants()), 1)
        self.assertEqual(self.launches, [])
        result = dict(schema_version="2.0", run_id=run_id, template="delegate-implement", status="completed",
            summary="Updated answer", blocked_reason=None, open_questions=[],
            template_payload=dict(changed_files=["answer.txt"], commands_run=[], notes=""))
        self.exe.with_suffix(".json").write_bytes(dw.canonical(dict(scenario="success", init={}, attempts=[],
            workspace=card["workspace_path"], result=result, version=".".join(self.tested), create=False)))
        dispatch = ("dispatch", "--grant", grant["grant_id"], "--run-id", run_id, "--template",
                    routed["template"], "--adapter", worker["adapter"], *target,
                    "--task-file", self.root / "task.md", "--workspace", card["workspace_path"])
        report = json.loads(command(*dispatch, expected=30))
        self.assertEqual((report["state"], report["delivery"]["gate"]), ("DELIVERED", "ready"))
        self.assertEqual(self.ledger.get_grant(grant["grant_id"])["used_dispatches"], 1)
        self.assertNotEqual(self.cli(*dispatch)[0], 0)
        self.assertEqual(len(self.launches), 1)
        self.verify_and_accept(command, report, plan)

    def verify_and_accept(self, command, report, plan):
        run_id = self.run_id
        service = DeliveryService(self.manager)
        sealed = service.journal._seal(report["delivery"])
        receipt = verify_delivery(sealed)
        actual = self.root / "acceptance"
        shutil.copytree(sealed.path / "candidate", actual)
        self.assertEqual((actual / "answer.txt").read_bytes(), b"42\n")
        self.assertEqual((self.repo / "answer.txt").read_bytes(), b"41\n")
        env = {k: v for k, v in os.environ.items() if k.upper() in {"SYSTEMROOT", "WINDIR"}}
        checked = subprocess.run(plan["argv"], cwd=actual, env=env, capture_output=True, check=True)
        out, err = self.root / "stdout", self.root / "stderr"
        out.write_bytes(checked.stdout)
        err.write_bytes(checked.stderr)
        test = plan | dict(exit_code=checked.returncode, stdout_path=str(out), stderr_path=str(err),
                           stdout_sha256=sha256(checked.stdout).hexdigest(),
                           stderr_sha256=sha256(checked.stderr).hexdigest())
        evidence = self.root / "verify.json"
        evidence.write_bytes(dw.canonical(dict(run_id=run_id, delivery_id=run_id,
            check_id=report["delivery"]["check_id"], task_sha256=receipt["task_sha256"],
            result_sha256=receipt["result_sha256"], delivery_receipt_sha256=sealed.receipt_sha256,
            reviewed_patch_sha256=receipt["patch_sha256"], apply_base_source_sha256=receipt["source_manifest_sha256"],
            applied_modes_sha256=digest(receipt["candidate_modes"]), applied_manifest_sha256=digest(dw.inventory(actual)),
            tests=[test], confirmed=True, difference_reason="", acceptance_root=str(actual))))
        verified = json.loads(command("verify", run_id, "--evidence-file", evidence))
        self.assertEqual((verified["state"], verified["acceptance_status"]), ("SUCCEEDED", "PENDING"))
        last = service.history(run_id)[-1]
        self.assertEqual(last["kind"], "verified")
        decision = self.root / "decision.json"
        decision.write_bytes(dw.canonical(dict(operation_id="decision", delivery_id=run_id, decision="accept",
            verification_receipt_sha256=last["payload"]["verification_receipt_sha256"],
            reason="確認修改符合要求", approved_via="codex_prompt", decision_ref="chat:final-reply")))
        accepted = json.loads(command("accept", run_id, "--decision-file", decision))
        self.assertEqual(accepted["acceptance_status"], "ACCEPTED")
        self.assertEqual(len(self.launches), 1)

    def test_t4_reject_before_grant(self):
        self.check_delegate_flow("T4", False)

    def test_t5_reject_before_grant(self):
        self.check_delegate_flow("T5", False)

    def test_t4_approve_once_through_final_decision(self):
        self.check_delegate_flow("T4", True)

    def test_t5_approve_once_through_final_decision(self):
        self.check_delegate_flow("T5", True)

    def test_cli_delegate_dispatch_runs_only_version_check_and_approved_launch(self):
        self.prepare()
        command = ("dispatch", "--grant", self.grant, "--run-id", self.run_id, "--template", "delegate-implement",
                   "--adapter", "claude-print", "--model", "sonnet", "--effort", "low",
                   "--task-file", self.directory / "task.md", "--workspace", self.snapshot.workspace)
        with (patch.object(ClaudePrintAdapter, "_spawn", side_effect=self.spawn) as spawn,
              patch("mah.quota.refresh_routing_cache_best_effort") as refresh):
            code, stdout, stderr = self.cli(*command)
            self.assertEqual((code, json.loads(stdout)["state"]), (30, "DELIVERED"), stderr)
            self.assertEqual(spawn.call_count, 2)
            self.assertEqual(len(self.launches), 1)
            self.assertNotEqual(self.cli(*command)[0], 0)
            self.assertEqual(len(self.launches), 1)
            refresh.assert_not_called()

    def test_verify_diagnoses_only_line_ending_conversion_and_requires_exact_bytes(self):
        self.prepare(create=True)
        report = self.dispatch()
        service = DeliveryService(self.manager)
        sealed = service.journal._seal(report["delivery"])
        receipt = verify_delivery(sealed)
        acceptance = self.root / "acceptance"
        shutil.copytree(sealed.path / "candidate", acceptance)
        changed, created = acceptance / "answer.txt", acceptance / "created.txt"
        path = self.root / "verify.json"
        data = dict(run_id=self.run_id, delivery_id=self.run_id, check_id=report["delivery"]["check_id"],
                    task_sha256=receipt["task_sha256"], result_sha256=receipt["result_sha256"],
                    delivery_receipt_sha256=sealed.receipt_sha256, reviewed_patch_sha256=receipt["patch_sha256"],
                    apply_base_source_sha256=receipt["source_manifest_sha256"],
                    applied_modes_sha256=digest(receipt["candidate_modes"]), tests=[], confirmed=True,
                    acceptance_root=str(acceptance))

        def verify(*, reason=""):
            path.write_bytes(dw.canonical(data | dict(difference_reason=reason,
                applied_manifest_sha256=digest(dw.inventory(acceptance)))))
            return self.cli("verify", self.run_id, "--evidence-file", path)

        changed.write_bytes(b"42\r\n")
        created.write_bytes(b"new\r\n")
        code, _, stderr = verify(reason="主控確認")
        self.assertEqual(code, 20)
        self.assertIn("驗收目錄的換行被 Git 轉換（core.autocrlf），請以 core.autocrlf=false 重新建立驗收目錄", stderr)
        self.assertEqual(self.ledger.get_run(self.run_id)["state"], "DELIVERED")
        self.assertFalse((self.directory / "verification").exists())
        created.write_bytes(b"different\n")
        code, _, stderr = verify()
        self.assertEqual(code, 20)
        self.assertIn("請說明主控修改", stderr)
        self.assertNotIn("core.autocrlf", stderr)
        changed.write_bytes(b"42\n")
        created.write_bytes(b"new\n")
        code, stdout, stderr = verify()
        self.assertEqual((code, json.loads(stdout)["state"]), (0, "SUCCEEDED"), stderr)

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
