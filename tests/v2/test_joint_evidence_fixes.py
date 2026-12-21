"""Regression tests for sealed worker boundary evidence and write-launch reattachment."""
from datetime import UTC, datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_claude_write
from mah import collaboration, delegate_workspace as dw, delivery_artifact as artifact, joint_service as joint
from mah.adapters.claude_print import ClaudePrintAdapter
from mah.config import load_config
from mah.delivery_service import DeliveryService
from mah.ledger import DELEGATE_TEMPLATE, GrantLedger, LedgerError, dump
from mah.process_identity import probe_process
from mah.run_manager import RunManager


class SealedWorkerBoundaryEvidenceTests(unittest.TestCase):
    def setUp(self):
        f = self.fixture = test_claude_write.ClaudeWriteTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.spawn = self.enterContext(patch.object(ClaudePrintAdapter, "_spawn", side_effect=f.spawn))
        self.enterContext(patch("mah.quota.get_quota_states", side_effect=AssertionError("live probe")))
        self.manager, self.ledger, self.repo = f.manager, f.ledger, f.repo
        self.storage = f.ledger.database.parent / "joint"
        self.original = {
            "answer.txt": b"41\n",
            "api.txt": b"old\n",
            "shared.txt": b"fixed\n",
        }
        for path, data in self.original.items():
            (self.repo / path).write_bytes(data)
        f.git("add", ".")
        f.git("commit", "-qm", "joint inputs")
        self.task = b"Update answer.txt from 41 to 42."
        self.plan = [dict(
            test_id="both",
            argv=[
                sys.executable, "-I", "-B", "-c",
                "from pathlib import Path; assert Path('api.txt').read_bytes() == b'new\\n'"
                " and Path('answer.txt').read_bytes() == b'42\\n'",
            ],
        )]
        self.version = ".".join(f.tested)
        self.settings = f.exe.with_suffix(".json")
        self.settings.write_text(dump({"version": self.version}), encoding="utf-8")
        config_path = f.root / "harness.local.toml"
        config_path.write_text(
            '[paths]\nstate_dir = "state"\nworktree_root = "workspaces"\n'
            '[adapters]\nenabled = ["claude-print"]\n'
            f'claude_command = {json.dumps(f.exe.as_posix())}\n',
            encoding="utf-8",
        )
        self.config = load_config(config_path)

    def prepare_and_configure(self, task_id, *, attempts=()):
        prepared = joint.prepare(
            self.manager, self.storage, self.repo,
            task_id=task_id, task=self.task,
            controller_files=["api.txt"], worker_files=["answer.txt"], shared=["shared.txt"],
            acceptance_plan=self.plan, config=self.config,
            worker_adapter="claude-print", worker_model="sonnet", worker_effort="low",
        )
        content = json.loads(self.ledger.get_card(prepared["card_id"])["content_json"])
        run_id = content["delivery_scope"]["snapshot"]["run_id"]
        self.fixture.run_id = run_id
        self.fixture.directory = self.manager.root / run_id
        result = dict(
            schema_version="2.0", run_id=run_id, template=DELEGATE_TEMPLATE, status="completed",
            summary="Update answer", blocked_reason=None, open_questions=[],
            template_payload=dict(changed_files=["answer.txt"], commands_run=[], notes=""),
        )
        self.settings.write_text(
            dump(dict(
                scenario="success", init={}, attempts=list(attempts), result=result,
                workspace=content["workspace_path"], version=self.version, create=False,
            )),
            encoding="utf-8",
        )
        grant_id = self.ledger.approve(prepared["card_id"], prepared["card_sha256"], via="codex_prompt")
        return prepared, grant_id, run_id

    def test_denied_boundary_attempt_remains_blocked_when_unsealed_capture_is_edited(self):
        prepared, grant_id, run_id = self.prepare_and_configure(
            "boundary-tamper",
            attempts=[["Read", "../outside.txt", "error"]],
        )
        (Path(prepared["controller_workspace"]) / "api.txt").write_bytes(b"new\n")
        dispatched = joint.dispatch_worker(
            self.manager, self.storage, "boundary-tamper",
            task=self.task, worker_adapter="claude-print", config=self.config,
        )
        self.assertEqual(dispatched["worker_state"], "invalid_result")
        self.assertEqual(dispatched["action"], "stop_and_inspect")
        self.assertFalse(dispatched["can_stage"])

        run_dir = self.manager.root / run_id
        capture = json.loads((run_dir / "capture.json").read_bytes())
        self.assertEqual(capture["boundary_attempts"], 1)
        capture["boundary_attempts"] = 0
        forged_capture = dw.canonical(capture)
        forged_capture_sha = sha256(forged_capture).hexdigest()
        (run_dir / "capture.json").write_bytes(forged_capture)

        receipt = json.loads((run_dir / "process.receipt.json").read_bytes())
        receipt["capture_sha256"] = forged_capture_sha
        (run_dir / "process.receipt.json").write_bytes(dw.canonical(receipt))

        # Even before touching DONE, and even if DONE is also rewritten to match forged capture,
        # the sealed delivery archive must keep the run in stop_and_inspect and block integration.
        for rewrite_done in (False, True):
            if rewrite_done:
                done = json.loads((run_dir / "DONE").read_bytes())
                done["capture_sha256"] = forged_capture_sha
                (run_dir / "DONE").write_bytes(dw.canonical(done))
            with self.subTest(rewrite_done=rewrite_done):
                inspected = collaboration.inspect_joint_task(self.manager, self.storage, grant_id=grant_id)
                self.assertEqual(inspected.worker_state, "invalid_result")
                self.assertEqual(inspected.action, "stop_and_inspect")
                self.assertFalse(inspected.can_stage)
                with self.assertRaises(LedgerError):
                    with collaboration.stage_joint_candidate(self.manager, self.storage, grant_id=grant_id):
                        self.fail("Tampered unsealed boundary evidence must never stage")
                with self.assertRaises(LedgerError):
                    joint.accept_worker(self.manager, self.storage, "boundary-tamper")
                with self.assertRaises(LedgerError):
                    joint.integrate(self.manager, self.storage, "boundary-tamper")

    def test_clean_claude_worker_delivery_integrates_and_detects_unsealed_drift(self):
        prepared, grant_id, run_id = self.prepare_and_configure("clean-claude")
        (Path(prepared["controller_workspace"]) / "api.txt").write_bytes(b"new\n")
        dispatched = joint.dispatch_worker(
            self.manager, self.storage, "clean-claude",
            task=self.task, worker_adapter="claude-print", config=self.config,
        )
        self.assertEqual(dispatched["worker_state"], "ready")
        self.assertEqual(dispatched["action"], "ready_to_stage")
        self.assertTrue(dispatched["can_stage"])

        # Modifying unsealed capture on an otherwise clean delivery must force inspection,
        # while restoring the intact bytes allows normal accept_worker and integrate.
        run_dir = self.manager.root / run_id
        original_capture = (run_dir / "capture.json").read_bytes()
        original_receipt = (run_dir / "process.receipt.json").read_bytes()
        tampered = json.loads(original_capture)
        tampered["tool_errors"] = 99
        tampered_raw = dw.canonical(tampered)
        (run_dir / "capture.json").write_bytes(tampered_raw)
        tampered_receipt = json.loads(original_receipt)
        tampered_receipt["capture_sha256"] = sha256(tampered_raw).hexdigest()
        (run_dir / "process.receipt.json").write_bytes(dw.canonical(tampered_receipt))

        drifted = collaboration.inspect_joint_task(self.manager, self.storage, grant_id=grant_id)
        self.assertEqual(drifted.worker_state, "invalid_result")
        self.assertEqual(drifted.action, "stop_and_inspect")
        self.assertFalse(drifted.can_stage)

        (run_dir / "capture.json").write_bytes(original_capture)
        (run_dir / "process.receipt.json").write_bytes(original_receipt)
        restored = collaboration.inspect_joint_task(self.manager, self.storage, grant_id=grant_id)
        self.assertEqual(restored.worker_state, "ready")
        self.assertTrue(restored.can_stage)
        joint.accept_worker(self.manager, self.storage, "clean-claude")
        integrated = joint.integrate(self.manager, self.storage, "clean-claude")
        self.assertEqual(integrated["gate"], "ready")

    def test_overlapping_collectors_report_in_progress_without_failing_worker_delivery(self):
        prepared, grant_id, run_id = self.prepare_and_configure("overlap-collect")
        (Path(prepared["controller_workspace"]) / "api.txt").write_bytes(b"new\n")
        real_atomic_write = artifact.atomic_write
        contender_errors = []

        def pause_at_operation(path, content):
            real_atomic_write(path, content)
            if path.name == "operation.json" and path.parent.name == f"delivery-{run_id}":
                for contender in (
                    lambda: joint.accept_worker(self.manager, self.storage, "overlap-collect"),
                    lambda: DeliveryService(self.manager).collect(run_id),
                ):
                    with self.assertRaises(LedgerError) as ctx:
                        contender()
                    self.assertEqual(ctx.exception.code, 30)
                    self.assertIn("收集進行中", str(ctx.exception))
                    contender_errors.append(str(ctx.exception))
                self.assertEqual(self.ledger.get_run(run_id)["state"], "COLLECTING")

        with patch.object(artifact, "atomic_write", side_effect=pause_at_operation):
            dispatched = joint.dispatch_worker(
                self.manager, self.storage, "overlap-collect",
                task=self.task, worker_adapter="claude-print", config=self.config,
            )

        self.assertEqual(len(contender_errors), 2)
        self.assertEqual(self.ledger.get_run(run_id)["state"], "DELIVERED")
        self.assertEqual(dispatched["worker_state"], "ready")
        self.assertEqual(self.ledger.get_grant(grant_id)["used_dispatches"], 1)
        self.assertEqual(len(self.fixture.launches), 1)
        recollected = DeliveryService(self.manager).collect(run_id)
        self.assertEqual((recollected["state"], recollected["gate"]), ("DELIVERED", "ready"))
        joint.accept_worker(self.manager, self.storage, "overlap-collect")
        integrated = joint.integrate(self.manager, self.storage, "overlap-collect")
        self.assertEqual((integrated["state"], integrated["gate"]), ("DELIVERED", "ready"))


class UnsealedDoneAndReattachRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="joint-evidence-fixes-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "source"
        (self.repo / "src").mkdir(parents=True)
        self.git("init", "-q")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "core.hooksPath", str(self.root / "no-hooks"))
        for name, raw in {
            "src/api.py": b"api = 1\n",
            "ui.py": b"ui = 1\n",
            "contract.txt": b"v1\n",
        }.items():
            (self.repo / name).write_bytes(raw)
        self.git("add", ".")
        self.git(
            "-c", "user.name=Fixture",
            "-c", "user.email=test@example.com",
            "-c", "commit.gpgSign=false",
            "commit", "-qm", "base",
        )
        self.now = datetime(2026, 12, 21, 0, 0, tzinfo=UTC)
        self.state = self.root / "state"
        self.state.mkdir()
        self.storage = self.root / "pairs"
        self.ledger = GrantLedger(self.state / "ledger.sqlite3", clock=lambda: self.now)
        self.manager = RunManager(self.ledger)
        self.task = "更新 ui.py 以配合新介面".encode("utf-8")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args], timeout=20)

    def prepare_approved_pair(self, *, manager=None):
        target_manager = self.manager if manager is None else manager
        pair = collaboration.prepare_pair(
            self.repo, self.storage,
            task_id="ev-" + uuid4().hex[:12],
            controller_files=["src/api.py"],
            worker_files=["ui.py"],
            shared=["contract.txt"],
            worker_runs_root=target_manager.root,
            shared_visibility=True,
        )
        proposal = collaboration.propose_joint_task(target_manager, pair, task=self.task)
        grant_id = target_manager.ledger.approve(proposal.card_id, proposal.card_sha256, via="codex_prompt")
        return pair, proposal, grant_id

    def test_unsealed_done_or_invocation_hash_mismatch_blocks_staging(self):
        pair, _, grant_id = self.prepare_approved_pair()
        (pair.controller.workspace / "src/api.py").write_bytes(b"api = 2\n")
        status = collaboration.dispatch_joint_worker(
            self.manager, self.storage, grant_id=grant_id,
            task=self.task, edits={"ui.py": "ui = 2\n"},
        )
        self.assertEqual(status.worker_run["state"], "COLLECTING")
        self.assertIsNone(DeliveryService(self.manager)._find(pair.worker.run_id))
        self.assertTrue(status.can_stage)

        run_dir = self.manager._directory(pair.worker.run_id)
        orig_capture = (run_dir / "capture.json").read_bytes()
        orig_receipt = (run_dir / "process.receipt.json").read_bytes()
        orig_done = (run_dir / "DONE").read_bytes()
        orig_invocation = (run_dir / "invocation.json").read_bytes()

        # 1. capture.json + process.receipt.json modified so DONE.capture_sha256 mismatches.
        cap1 = json.loads(orig_capture)
        cap1["rate_limited"] = False
        cap1["extra_note"] = "tampered"
        cap1_raw = dw.canonical(cap1)
        rec1 = json.loads(orig_receipt)
        rec1["capture_sha256"] = sha256(cap1_raw).hexdigest()
        (run_dir / "capture.json").write_bytes(cap1_raw)
        (run_dir / "process.receipt.json").write_bytes(dw.canonical(rec1))

        bad_done_match = collaboration.inspect_joint_task(self.manager, self.storage, grant_id=grant_id)
        self.assertEqual(bad_done_match.worker_state, "invalid_result")
        self.assertEqual(bad_done_match.action, "stop_and_inspect")
        self.assertFalse(bad_done_match.can_stage)
        with self.assertRaises(LedgerError):
            with collaboration.stage_joint_candidate(self.manager, self.storage, grant_id=grant_id):
                self.fail("Mismatched DONE.capture_sha256 must never stage")

        # 2. Stripping capture_sha256 and invocation_sha256 from DONE cannot bypass the check.
        stripped_done = json.loads(orig_done)
        stripped_done.pop("capture_sha256", None)
        stripped_done.pop("invocation_sha256", None)
        (run_dir / "DONE").write_bytes(dw.canonical(stripped_done))
        bad_stripped = collaboration.inspect_joint_task(self.manager, self.storage, grant_id=grant_id)
        self.assertEqual(bad_stripped.worker_state, "invalid_result")
        self.assertFalse(bad_stripped.can_stage)

        # 3. Forged invocation_sha256 across capture, process.receipt, and DONE mismatches invocation.json.
        fake_inv_sha = sha256(b"forged-invocation").hexdigest()
        cap3 = json.loads(orig_capture)
        cap3["invocation_sha256"] = fake_inv_sha
        cap3_raw = dw.canonical(cap3)
        cap3_sha = sha256(cap3_raw).hexdigest()
        rec3 = json.loads(orig_receipt)
        rec3["invocation_sha256"] = fake_inv_sha
        rec3["capture_sha256"] = cap3_sha
        done3 = json.loads(orig_done)
        done3["invocation_sha256"] = fake_inv_sha
        done3["capture_sha256"] = cap3_sha
        (run_dir / "capture.json").write_bytes(cap3_raw)
        (run_dir / "process.receipt.json").write_bytes(dw.canonical(rec3))
        (run_dir / "DONE").write_bytes(dw.canonical(done3))

        bad_inv = collaboration.inspect_joint_task(self.manager, self.storage, grant_id=grant_id)
        self.assertEqual(bad_inv.worker_state, "invalid_result")
        self.assertEqual(bad_inv.action, "stop_and_inspect")
        self.assertFalse(bad_inv.can_stage)
        with self.assertRaises(LedgerError):
            with collaboration.stage_joint_candidate(self.manager, self.storage, grant_id=grant_id):
                self.fail("Mismatched invocation.json digest must never stage")

        # Restore original files and confirm staging succeeds again.
        (run_dir / "capture.json").write_bytes(orig_capture)
        (run_dir / "process.receipt.json").write_bytes(orig_receipt)
        (run_dir / "DONE").write_bytes(orig_done)
        (run_dir / "invocation.json").write_bytes(orig_invocation)
        restored = collaboration.inspect_joint_task(self.manager, self.storage, grant_id=grant_id)
        self.assertEqual(restored.worker_state, "ready")
        self.assertTrue(restored.can_stage)

    def _start_reattached_write_run(self, containment, *, release=True):
        state_dir = self.root / ("state-" + uuid4().hex[:8])
        state_dir.mkdir()
        procs = {
            10001: ("alive", "owner-identity-1"),
            20002: ("alive", "launcher-identity-2"),
        }
        ledger = GrantLedger(state_dir / "ledger.sqlite3", clock=lambda: self.now)
        manager = RunManager(ledger, process_probe=lambda pid: procs.get(pid, ("gone", None)))
        pair, proposal, grant_id = self.prepare_approved_pair(manager=manager)
        run_id = pair.worker.run_id
        ledger.check_and_reserve(
            grant_id, run_id,
            repo_root=self.repo, template=DELEGATE_TEMPLATE,
            adapter="fake", model="offline-double", effort="low",
            workspace_kind="disposable_worktree", workspace_path=pair.worker.workspace,
            task_sha256=proposal.task_sha256, timeout_seconds=60,
        )
        manager.prepare(run_id, self.task)
        invocation = dw.canonical({
            "run_id": run_id,
            "task_sha256": proposal.task_sha256,
            "cwd": str(pair.worker.workspace),
            "timeout_s": 60,
        })
        with patch("mah.run_manager.getpid", return_value=10001):
            manager.claim_launch(run_id, invocation=invocation)
        launcher = manager.mark_running(run_id, pid=20002, write_containment=containment)
        if release:
            manager.mark_write_releasing(run_id, launcher)
        manager.mark_write_submission_unknown(run_id)
        self.assertEqual(ledger.get_run(run_id)["state"], "SUBMISSION_UNKNOWN")

        # Reattach observation while the launcher process is still alive.
        reattached = collaboration.reconcile_joint_task(manager, self.storage, grant_id=grant_id, action=None)
        self.assertEqual(reattached.worker_run["state"], "RUNNING")
        self.assertEqual(reattached.action, "observe_running")
        return manager, ledger, grant_id, run_id, procs

    def test_reattached_windows_write_run_requires_owner_gone_then_marks_failed(self):
        manager, ledger, grant_id, run_id, procs = self._start_reattached_write_run("windows-job", release=True)

        # Launcher is still alive: mark_failed must be refused.
        with self.assertRaisesRegex(LedgerError, "啟動程序仍存在"):
            collaboration.reconcile_joint_task(
                manager, self.storage, grant_id=grant_id, action="mark_failed", reason="still_alive",
            )

        # Launcher ended, but Windows job owner (controller) is still alive / reused / unknown: MUST refuse.
        procs[20002] = ("gone", None)
        for owner_probe in (("alive", "owner-identity-1"), ("alive", "reused-owner"), ("unknown", None)):
            procs[10001] = owner_probe
            with self.subTest(owner_probe=owner_probe):
                with self.assertRaisesRegex(LedgerError, "整棵程序樹"):
                    collaboration.reconcile_joint_task(
                        manager, self.storage, grant_id=grant_id, action="mark_failed", reason="owner_not_gone",
                    )
                self.assertNotEqual(ledger.get_run(run_id)["state"], "FAILED")

        # Reconcile RUNNING -> SUBMISSION_UNKNOWN while owner is still alive: mark_failed STILL refused.
        procs[10001] = ("alive", "owner-identity-1")
        reconciled = collaboration.reconcile_joint_task(manager, self.storage, grant_id=grant_id, action=None)
        self.assertEqual(reconciled.worker_run["state"], "SUBMISSION_UNKNOWN")
        with self.assertRaisesRegex(LedgerError, "整棵程序樹"):
            collaboration.reconcile_joint_task(
                manager, self.storage, grant_id=grant_id, action="mark_failed", reason="owner_still_alive",
            )

        # Once both launcher AND Windows job owner are confirmed gone, mark_failed succeeds
        # and unblocks subsequent reservations on the same Ledger.
        procs[10001] = ("gone", None)
        closed = collaboration.reconcile_joint_task(
            manager, self.storage, grant_id=grant_id, action="mark_failed", reason="controller_and_launcher_gone",
        )
        self.assertEqual(closed.worker_run["state"], "FAILED")
        self.assertEqual(closed.worker_run["state_reason"], "controller_and_launcher_gone")

        next_pair, next_prop, next_grant = self.prepare_approved_pair(manager=manager)
        reserved = ledger.check_and_reserve(
            next_grant, next_pair.worker.run_id,
            repo_root=self.repo, template=DELEGATE_TEMPLATE,
            adapter="fake", model="offline-double", effort="low",
            workspace_kind="disposable_worktree", workspace_path=next_pair.worker.workspace,
            task_sha256=next_prop.task_sha256, timeout_seconds=60,
        )
        self.assertEqual(reserved, next_pair.worker.run_id)

    def test_reattached_linux_write_run_requires_tree_empty_marker_then_marks_failed(self):
        manager, ledger, grant_id, run_id, procs = self._start_reattached_write_run("linux-subreaper", release=True)
        run_dir = manager._directory(run_id)
        marker = run_dir / "tree-empty"

        # Launcher and owner both gone, but tree-empty marker is missing: MUST refuse.
        procs[20002] = ("gone", None)
        procs[10001] = ("gone", None)
        reconciled = collaboration.reconcile_joint_task(manager, self.storage, grant_id=grant_id, action=None)
        self.assertEqual(reconciled.worker_run["state"], "SUBMISSION_UNKNOWN")
        with self.assertRaisesRegex(LedgerError, "整棵程序樹"):
            collaboration.reconcile_joint_task(
                manager, self.storage, grant_id=grant_id, action="mark_failed", reason="missing_marker",
            )

        # Non-empty tree-empty file is also invalid and must be refused.
        marker.write_bytes(b"not-empty")
        with self.assertRaisesRegex(LedgerError, "整棵程序樹"):
            collaboration.reconcile_joint_task(
                manager, self.storage, grant_id=grant_id, action="mark_failed", reason="nonempty_marker",
            )
        marker.unlink()

        # Empty regular tree-empty marker confirms subreaper cleanup and allows mark_failed.
        marker.touch()
        closed = collaboration.reconcile_joint_task(
            manager, self.storage, grant_id=grant_id, action="mark_failed", reason="subreaper_confirmed",
        )
        self.assertEqual(closed.worker_run["state"], "FAILED")
        self.assertEqual(closed.worker_run["state_reason"], "subreaper_confirmed")

    def test_reattached_waiting_stage_closes_once_launcher_is_gone(self):
        manager, ledger, grant_id, run_id, procs = self._start_reattached_write_run("windows-job", release=False)
        # Child was never released; once launcher itself is gone, mark_failed succeeds even with live owner.
        procs[20002] = ("gone", None)
        closed = collaboration.reconcile_joint_task(
            manager, self.storage, grant_id=grant_id, action="mark_failed", reason="stopped_before_release",
        )
        self.assertEqual(closed.worker_run["state"], "FAILED")
        self.assertEqual(ledger.get_run(run_id)["state"], "FAILED")

    def test_terminated_collector_releases_lock_and_subsequent_collection_decides_from_evidence(self):
        repo_root = Path(__file__).resolve().parents[2]
        child_script = """
import pathlib, sys, time
from mah import delivery_artifact as artifact
from mah.delivery_service import DeliveryService
from mah.ledger import GrantLedger
from mah.run_manager import RunManager

db_path, run_id, checkpoint, stage = sys.argv[1:]
service = DeliveryService(RunManager(GrantLedger(db_path)))
if stage == "before_pending":
    orig = artifact.collect_candidate
    def hold(*args, **kwargs):
        pathlib.Path(checkpoint).write_text("locked", encoding="ascii")
        time.sleep(60)
        return orig(*args, **kwargs)
    artifact.collect_candidate = hold
else:
    orig_write = artifact.atomic_write
    def hold_after_op(path, content):
        orig_write(path, content)
        if path.name == "operation.json" and path.parent.name == "delivery-" + run_id:
            pathlib.Path(checkpoint).write_text("pending", encoding="ascii")
            time.sleep(60)
    artifact.atomic_write = hold_after_op
service.collect(run_id)
"""
        for stage, expected_state in (("before_pending", "DELIVERED"), ("after_operation", "FAILED")):
            with self.subTest(stage=stage):
                pair, _, grant_id = self.prepare_approved_pair()
                run_id = pair.worker.run_id
                status = collaboration.dispatch_joint_worker(
                    self.manager, self.storage, grant_id=grant_id,
                    task=self.task, edits={"ui.py": "ui = 2\n"},
                )
                self.assertEqual(status.worker_run["state"], "COLLECTING")
                checkpoint = self.root / f"collector-{stage}.ready"
                child = subprocess.Popen(
                    [sys.executable, "-B", "-c", child_script,
                     str(self.ledger.database), run_id, str(checkpoint), stage],
                    cwd=repo_root,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )

                def stop_child(proc=child):
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait(timeout=5)

                self.addCleanup(stop_child)
                deadline = monotonic() + 20
                while not checkpoint.is_file():
                    self.assertIsNone(child.poll(), "Child collector exited prematurely")
                    self.assertLess(monotonic(), deadline, "Child collector did not reach lock checkpoint")
                    sleep(0.02)

                # While the first collector process is still alive, contender reports collection in progress
                # and leaves the Run in COLLECTING.
                with self.assertRaises(LedgerError) as busy_ctx:
                    DeliveryService(self.manager).collect(run_id)
                self.assertEqual(busy_ctx.exception.code, 30)
                self.assertIn("收集進行中", str(busy_ctx.exception))
                self.assertEqual(self.ledger.get_run(run_id)["state"], "COLLECTING")

                # Terminate the collector mid-flight and confirm OS lock release + evidence-based outcome.
                child.kill()
                child.wait(timeout=10)
                deadline = monotonic() + 10
                while probe_process(child.pid)[0] != "gone":
                    self.assertLess(monotonic(), deadline, "Killed collector process still reported alive")
                    sleep(0.02)

                if expected_state == "DELIVERED":
                    recovered = DeliveryService(self.manager).collect(run_id)
                    self.assertEqual((recovered["state"], recovered["gate"]), ("DELIVERED", "ready"))
                else:
                    with self.assertRaises(LedgerError) as failed_ctx:
                        DeliveryService(self.manager).collect(run_id)
                    self.assertEqual(failed_ctx.exception.code, 30)
                    run_after = self.ledger.get_run(run_id)
                    self.assertEqual(
                        (run_after["state"], run_after["state_reason"]),
                        ("FAILED", "delivery_collection_failed"),
                    )

    def test_general_scan_observes_live_dispatch_and_integration_before_exit_is_recorded(self):
        check = (
            "from pathlib import Path; "
            "assert Path('src/api.py').read_bytes() == b'api = 2\\n' "
            "and Path('ui.py').read_bytes() == b'ui = 2\\n'"
        )
        prepared = joint.prepare(
            self.manager, self.storage, self.repo,
            task_id="scan-live",
            task=self.task,
            controller_files=["src/api.py"],
            worker_files=["ui.py"],
            shared=["contract.txt"],
            acceptance_plan=[{"test_id": "joint-check", "argv": [sys.executable, "-I", "-B", "-c", check]}],
        )
        self.ledger.approve(prepared["card_id"], prepared["card_sha256"], via="codex_prompt")

        real_record_exit = self.manager.record_exit
        scanned_before_exit = []

        def scan_then_record_exit(run_id, exit_code, **kwargs):
            external_scanner = RunManager(GrantLedger(self.ledger.database, clock=lambda: self.now))
            scanned = {item["run_id"]: item for item in external_scanner.scan()}
            self.assertIn(run_id, scanned)
            self.assertEqual(scanned[run_id]["state"], "RUNNING")
            self.assertEqual(scanned[run_id]["completion_evidence"], "verified")
            self.assertEqual(self.ledger.get_run(run_id)["state"], "RUNNING")
            self.assertIsNone(self.ledger.get_run(run_id)["exit_code"])
            scanned_before_exit.append(run_id)
            return real_record_exit(run_id, exit_code, **kwargs)

        with patch.object(self.manager, "record_exit", side_effect=scan_then_record_exit):
            dispatched = joint.dispatch_worker(
                self.manager, self.storage, "scan-live",
                task=self.task, edits={"ui.py": "ui = 2\n"},
            )
            self.assertEqual(dispatched["worker_state"], "ready")
            worker_run_id = dispatched["worker_run"]["run_id"]
            worker_row = self.ledger.get_run(worker_run_id)
            self.assertEqual((worker_row["state"], worker_row["exit_code"], worker_row["state_reason"]),
                             ("COLLECTING", 0, "process_exited"))

            (Path(prepared["controller_workspace"]) / "src/api.py").write_bytes(b"api = 2\n")
            joint.accept_worker(self.manager, self.storage, "scan-live")
            integrated = joint.integrate(self.manager, self.storage, "scan-live")

        self.assertEqual(len(scanned_before_exit), 2)
        int_row = self.ledger.get_run(integrated["run_id"])
        self.assertEqual((int_row["state"], int_row["exit_code"]), ("DELIVERED", 0))
        self.assertEqual(integrated["gate"], "ready")

    def test_scan_takeover_closes_out_only_when_owner_ended_and_containment_confirmed(self):
        for containment in ("windows-job", "linux-subreaper"):
            with self.subTest(containment=containment):
                state_dir = self.root / f"scan-takeover-{containment}-{uuid4().hex[:6]}"
                state_dir.mkdir()
                procs = {
                    10001: ("alive", "owner-identity-1"),
                    20002: ("alive", "launcher-identity-2"),
                }
                ledger = GrantLedger(state_dir / "ledger.sqlite3", clock=lambda: self.now)
                manager = RunManager(ledger, process_probe=lambda pid: procs.get(pid, ("gone", None)))
                pair, proposal, grant_id = self.prepare_approved_pair(manager=manager)
                run_id = pair.worker.run_id
                ledger.check_and_reserve(
                    grant_id, run_id,
                    repo_root=self.repo, template=DELEGATE_TEMPLATE,
                    adapter="fake", model="offline-double", effort="low",
                    workspace_kind="disposable_worktree", workspace_path=pair.worker.workspace,
                    task_sha256=proposal.task_sha256, timeout_seconds=60,
                )
                run_row = ledger.get_run(run_id)
                card_row = ledger.get_card(proposal.card_id)
                scope = json.loads(card_row["content_json"])["delivery_scope"]
                auth = artifact._authorization(
                    dict(run_row) | {
                        "card_sha256": proposal.card_sha256,
                        "permission_profile_sha256": dw._digest(scope["profile"]),
                        "delivery_limits": scope["limits"],
                    },
                    pair.worker,
                )
                invocation = dw.canonical({
                    "run_id": run_id,
                    "task_sha256": proposal.task_sha256,
                    "cwd": str(pair.worker.workspace),
                    "workspace_path": str(pair.worker.workspace),
                    "workspace_format": "directory-v1",
                    "template": DELEGATE_TEMPLATE,
                    "authorization_sha256": dw._digest(auth),
                    "snapshot_receipt_sha256": pair.worker.receipt_sha256,
                    "timeout_s": 60,
                    "synthetic": True,
                })
                inv_hash = sha256(invocation).hexdigest()
                manager.prepare(run_id, self.task)
                with patch("mah.run_manager.getpid", return_value=10001):
                    manager.claim_launch(run_id, invocation=invocation)
                launcher = manager.mark_running(run_id, pid=20002, write_containment=containment)
                manager.mark_write_releasing(run_id, launcher)
                (pair.worker.workspace / "ui.py").write_bytes(b"ui = 2\n")
                run_dir = manager._directory(run_id)
                res_raw = dw.canonical({
                    "schema_version": "2.0",
                    "run_id": run_id,
                    "template": DELEGATE_TEMPLATE,
                    "status": "completed",
                    "summary": "Completed before controller termination",
                    "blocked_reason": None,
                    "open_questions": [],
                    "template_payload": {"changed_files": ["ui.py"], "commands_run": []},
                })
                res_hash = sha256(res_raw).hexdigest()
                cap_raw = dw.canonical({
                    "run_id": run_id,
                    "invocation_sha256": inv_hash,
                    "task_sha256": proposal.task_sha256,
                    "result_sha256": res_hash,
                    "exit_code": 0,
                    "termination": "exited",
                    "capture_complete": True,
                    "timed_out": False,
                    "rate_limited": False,
                    "cancelled": False,
                    "partial": False,
                    "truncated": False,
                    "command_violation": False,
                })
                cap_hash = sha256(cap_raw).hexdigest()
                proc_raw = dw.canonical({
                    "run_id": run_id,
                    "invocation_sha256": inv_hash,
                    "task_sha256": proposal.task_sha256,
                    "owner_identity": {"pid": launcher["pid"], "creation_identity": launcher["identity"]},
                    "containment": containment,
                    "tree_empty": True,
                    "capture_complete": True,
                    "capture_sha256": cap_hash,
                })
                done_raw = dw.canonical({
                    "run_id": run_id,
                    "result_sha256": res_hash,
                    "capture_sha256": cap_hash,
                    "invocation_sha256": inv_hash,
                    "finished_at": "2026-12-21T00:00:05.000000+00:00",
                })
                for name, raw in (
                    ("result.json", res_raw),
                    ("capture.json", cap_raw),
                    ("process.receipt.json", proc_raw),
                    ("DONE", done_raw),
                ):
                    (run_dir / name).write_bytes(raw)

                # Launcher ended, but controller (10001) is still alive or unknown: scan() MUST only observe.
                procs[20002] = ("gone", None)
                for live_owner in (("alive", "owner-identity-1"), ("unknown", None)):
                    procs[10001] = live_owner
                    observed = manager.scan()
                    self.assertEqual(observed[0]["state"], "RUNNING")
                    self.assertEqual(ledger.get_run(run_id)["state"], "RUNNING")
                    self.assertIsNone(ledger.get_run(run_id)["exit_code"])

                if containment == "linux-subreaper":
                    # Owner and launcher both gone, but tree-empty marker missing: MUST NOT close out to COLLECTING.
                    procs[10001] = ("gone", None)
                    unconfirmed = manager.scan()
                    self.assertEqual(unconfirmed[0]["state"], "SUBMISSION_UNKNOWN")
                    self.assertNotEqual(ledger.get_run(run_id)["state"], "COLLECTING")
                    (run_dir / "tree-empty").touch()
                else:
                    # Reused owner PID on Windows does not prove the job closed: MUST NOT close out to COLLECTING.
                    procs[10001] = ("alive", "reused-owner")
                    unconfirmed = manager.scan()
                    self.assertEqual(unconfirmed[0]["state"], "SUBMISSION_UNKNOWN")
                    self.assertNotEqual(ledger.get_run(run_id)["state"], "COLLECTING")
                    procs[10001] = ("gone", None)

                # Once owner is confirmed gone AND containment is confirmed, scan() atomically writes
                # COLLECTING, exit_code=0, result_sha256, and evidence in a single transaction.
                recovered = manager.scan()
                self.assertEqual(recovered[0]["state"], "COLLECTING")
                final_row = ledger.get_run(run_id)
                self.assertEqual(
                    (final_row["state"], final_row["exit_code"], final_row["result_sha256"], final_row["state_reason"]),
                    ("COLLECTING", 0, res_hash, "process_exited"),
                )
                delivered = DeliveryService(manager).collect(run_id)
                self.assertEqual((delivered["state"], delivered["gate"]), ("DELIVERED", "ready"))


if __name__ == "__main__":
    unittest.main()
