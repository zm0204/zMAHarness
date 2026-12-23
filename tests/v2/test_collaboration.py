"""Local paired development, Ledger authorization, and joint workflow integration tests.

All tests run offline with deterministic local Python test doubles. No models or network.
"""
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from mah import candidate_review, delegate_workspace as dw, joint_ledger, joint_report, safe_apply
from mah.collaboration import (
    dispatch_joint_worker,
    inspect_joint_task,
    load_joint_record,
    observe_joint_worker,
    open_joint_pair,
    open_pair,
    prepare_pair,
    propose_joint_task,
    reconcile_joint_task,
    seal_joint_review,
    stage_joint_candidate,
    stage_pair,
)
from mah.delegate_card import delegate_card_text
from mah.delivery_artifact import DeliveryLimits, SealedDelivery, _authorization as artifact_authorization
from mah.delivery_service import DeliveryService, digest as service_digest, snapshot_scope
from mah.ledger import DELEGATE_TEMPLATE, GrantLedger, LedgerError, timestamp
from mah.run_manager import RunManager, _publish


class CollaborationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "source"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "core.hooksPath", str(self.root / "no-hooks"))
        (self.repo / "src").mkdir()
        self.original = {"src/api.py": b"api = 1\n", "ui.py": b"ui = 1\n",
                         "contract.txt": b"v1\n", "unselected.txt": b"local\n"}
        for name, raw in self.original.items():
            (self.repo / name).write_bytes(raw)
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=test@example.com",
                 "-c", "commit.gpgSign=false", "commit", "-qm", "base")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args], timeout=20)

    @contextmanager
    def forbid_worker_launch(self):
        real_popen = subprocess.Popen
        git_path = Path(dw.TRUSTED_GIT).resolve()

        def guarded(argv, *args, **kwargs):
            executable = Path(argv[0]).resolve()
            if executable != git_path:
                raise AssertionError(f"Unexpected worker process launch: {argv!r}")
            return real_popen(argv, *args, **kwargs)

        with patch("subprocess.Popen", side_effect=guarded):
            yield

    def pair(self, **kwargs):
        options = dict(task_id=uuid4().hex, controller_files=["src/api.py"], worker_files=["ui.py"], shared=["contract.txt"])
        return prepare_pair(self.repo, self.root / "sessions", **(options | kwargs))

    def edited(self, **kwargs):
        pair = self.pair(**kwargs)
        (pair.controller.workspace / "src/api.py").write_bytes(b"api = 2\n")
        (pair.worker.workspace / "ui.py").write_bytes(b"ui = 2\n")
        return pair

    def rejects(self, pair, **kwargs):
        with self.assertRaises(LedgerError):
            with stage_pair(pair, **kwargs):
                self.fail("Unverified candidate was exposed")

    def test_separate_copies_stage_and_leave_original_intact(self):
        pair = self.edited()
        self.assertFalse((pair.controller.workspace / "ui.py").exists())
        self.assertFalse((pair.worker.workspace / "src/api.py").exists())
        for member in (pair.controller, pair.worker):
            self.assertFalse((member.workspace / "unselected.txt").exists())
            self.assertEqual((member.workspace / "contract.txt").read_bytes(), b"v1\n")
        with stage_pair(pair) as result:
            self.assertEqual(result.controller_changes, ("src/api.py",))
            self.assertEqual(result.worker_changes, ("ui.py",))
            self.assertEqual((result.directory / "src/api.py").read_bytes(), b"api = 2\n")
            self.assertEqual((result.directory / "ui.py").read_bytes(), b"ui = 2\n")
            self.assertEqual((result.directory / "contract.txt").read_bytes(), b"v1\n")
            self.assertFalse((result.directory / "unselected.txt").exists())
            self.assertEqual(len(result.manifest_sha256), 64)
            self.assertFalse(result.directory.is_relative_to(pair.controller.runs_root))
            self.assertFalse(result.directory.is_relative_to(pair.controller.worktree_root))
            self.assertFalse(any(p.name.startswith("candidate-") for p in pair.controller.runs_root.iterdir()))
        self.assertFalse(result.directory.exists())
        for path, raw in self.original.items():
            self.assertEqual((self.repo / path).read_bytes(), raw)
        self.assertEqual(self.git("status", "--porcelain"), b"")

    def test_staging_rejects_overlapping_control_work_or_repo_roots(self):
        pair = self.edited()
        for bad_root in (pair.controller.runs_root, pair.controller.runs_root / "sub",
                         pair.controller.worktree_root, self.repo, self.repo / "sub"):
            with self.subTest(bad_root=bad_root):
                self.rejects(pair, staging_root=bad_root)
        custom = self.root / "external-staging"
        with stage_pair(pair, staging_root=custom) as result:
            self.assertTrue(result.directory.is_relative_to(custom))
        self.assertFalse(result.directory.exists())

    @unittest.skipIf(os.name == "nt", "POSIX mode bits and symlink O_NOFOLLOW")
    def test_posix_mode_check_rejects_mode_change_and_symlink_swap_without_following(self):
        pair = self.edited()
        target = pair.worker.workspace / "ui.py"
        target.chmod(0o755)
        self.rejects(pair)
        target.chmod(0o644)

        decoy = self.root / "decoy.py"
        decoy.write_bytes(b"ui = 2\n")
        decoy.chmod(0o644)
        real_inventory = dw.inventory
        swapped = {"done": False}

        def swap_after_inventory(root, *args, **kwargs):
            manifest = real_inventory(root, *args, **kwargs)
            if not swapped["done"] and Path(root).resolve() == pair.worker.workspace.resolve():
                swapped["done"] = True
                target.unlink()
                target.symlink_to(decoy)
            return manifest

        with patch.object(dw, "inventory", side_effect=swap_after_inventory):
            self.rejects(pair)
        self.assertTrue(swapped["done"])

    def test_shared_visibility_pair_preserves_disjoint_writes_and_merges_by_owner(self):
        pair = self.edited(shared_visibility=True)
        self.assertEqual((pair.controller.workspace / "ui.py").read_bytes(), b"ui = 1\n")
        self.assertEqual((pair.worker.workspace / "src/api.py").read_bytes(), b"api = 1\n")
        with stage_pair(pair) as candidate:
            self.assertEqual((candidate.directory / "src/api.py").read_bytes(), b"api = 2\n")
            self.assertEqual((candidate.directory / "ui.py").read_bytes(), b"ui = 2\n")
            self.assertEqual((candidate.directory / "contract.txt").read_bytes(), b"v1\n")
        # Modifying the other participant's read-only visible file is rejected.
        (pair.worker.workspace / "src/api.py").write_bytes(b"tampered\n")
        self.rejects(pair)

    def test_rejects_overlap_before_writing(self):
        for path in ["src/api.py", "src/API.py", "contract.txt", "../ui.py", ".env"]:
            with self.subTest(path=path), self.assertRaises(LedgerError):
                self.pair(worker_files=[path])
        self.assertFalse((self.root / "sessions").exists())

    def test_unauthorized_changes_are_not_candidates(self):
        pair = self.edited()
        path = pair.worker.workspace / "contract.txt"
        path.write_bytes(b"changed\n")
        self.rejects(pair)
        path.write_bytes(b"v1\n")
        extra = pair.worker.workspace / "extra.txt"
        extra.write_bytes(b"unlisted\n")
        self.rejects(pair)
        extra.unlink()
        (pair.worker.workspace / "ui.py").unlink()
        self.rejects(pair)

    def test_rejects_stale_source_and_preserves_new_bytes(self):
        pair = self.edited()
        path = self.repo / "ui.py"
        path.write_bytes(b"user edit\n")
        self.rejects(pair)
        self.assertEqual(path.read_bytes(), b"user edit\n")

    def test_requires_both_changes_and_matching_roles(self):
        pair = self.pair()
        (pair.worker.workspace / "ui.py").write_bytes(b"edit\n")
        self.rejects(pair)
        self.rejects(replace(pair, controller=pair.worker))
        self.rejects(replace(pair, controller=pair.worker, worker=pair.controller))

    def test_rejects_storage_in_project_and_ambiguous_input(self):
        with self.assertRaises(LedgerError):
            prepare_pair(self.repo, self.repo / "work", task_id="t1", controller_files=["src/api.py"], worker_files=["ui.py"])
        with self.assertRaises(LedgerError):
            self.pair(controller_files="src/api.py")
        self.assertFalse((self.repo / "work").exists())

    def test_source_changes_between_copies(self):
        original = dw.prepare_snapshot

        def between(*args, **kwargs):
            result = original(*args, **kwargs)
            if result.run_id.startswith("controller-"):
                (self.repo / "ui.py").write_bytes(b"new source before second copy\n")
            return result

        with patch.object(dw, "prepare_snapshot", side_effect=between), self.assertRaises(LedgerError):
            self.pair()
        self.assertEqual((self.repo / "ui.py").read_bytes(), b"new source before second copy\n")

    def test_changes_cannot_mix_separate_groups(self):
        pair, other = self.edited(), self.edited()
        self.rejects(replace(pair, worker=other.worker))

    def resume(self, pair, **kwargs):
        options = dict(task_id=pair.task_id, receipt_sha256=pair.receipt_sha256)
        return open_pair(self.repo, self.root / "sessions", **(options | kwargs))

    def test_resume_does_not_recreate_workspaces_or_discard_edits(self):
        pair = self.edited()
        with patch.object(dw, "prepare_snapshot", side_effect=AssertionError):
            resumed = self.resume(pair)
        self.assertEqual(resumed, pair)
        with stage_pair(resumed) as candidate:
            self.assertEqual((candidate.directory / "ui.py").read_bytes(), b"ui = 2\n")
        with self.assertRaises(LedgerError):
            self.pair(task_id=pair.task_id)
        self.assertEqual(self.resume(pair), pair)

    def test_resume_requires_a_trusted_matching_receipt(self):
        pair, other = self.edited(), self.edited()
        for key in ["0" * 64, other.receipt_sha256, None]:
            with self.subTest(key=key), self.assertRaises(LedgerError):
                self.resume(pair, receipt_sha256=key)
        record = pair.controller.runs_root / "pair.json"
        record.write_bytes((other.controller.runs_root / "pair.json").read_bytes())
        with self.assertRaises(LedgerError):
            self.resume(pair)
        self.rejects(pair)

    def test_incomplete_preparation_cannot_resume_or_start_again(self):
        with patch("mah.collaboration.atomic_write", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                self.pair(task_id="interrupted")
        with self.assertRaises(LedgerError):
            self.pair(task_id="interrupted")
        with self.assertRaises(LedgerError):
            open_pair(self.repo, self.root / "sessions", task_id="interrupted", receipt_sha256="0" * 64)

    def test_resume_checks_both_snapshot_bindings_and_selected_source(self):
        pair = self.edited()
        (self.repo / "ui.py").write_bytes(b"stale\n")
        with self.assertRaises(LedgerError):
            self.resume(pair)
        (self.repo / "ui.py").write_bytes(self.original["ui.py"])
        (pair.worker.control / "snapshot.receipt.json").write_bytes(b"{}")
        with self.assertRaises(LedgerError):
            self.resume(pair)

    def test_invalid_task_and_nested_repo_stop_before_source_capture(self):
        with patch.object(dw, "_source", side_effect=AssertionError):
            for task in ["../escape", "", None]:
                with self.assertRaises(LedgerError):
                    self.pair(task_id=task)
            with self.assertRaises(LedgerError):
                prepare_pair(self.repo / "src", self.root / "sessions", task_id="nested",
                             controller_files=["api.py"], worker_files=["ui.py"])
        self.assertFalse((self.root / "sessions").exists())


class JointLedgerAuthorizationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "source"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "core.hooksPath", str(self.root / "no-hooks"))
        (self.repo / "src").mkdir()
        self.original = {
            "src/api.py": b"api = 1\n",
            "ui.py": b"ui = 1\n",
            "contract.txt": b"v1\n",
            "unselected.txt": b"local\n",
        }
        for name, raw in self.original.items():
            (self.repo / name).write_bytes(raw)
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=test@example.com",
                 "-c", "commit.gpgSign=false", "commit", "-qm", "base")

        self.now = datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc)
        self.state = self.root / "state"
        self.state.mkdir()
        self.storage = self.root / "pairs"
        self.ledger = GrantLedger(self.state / "ledger.sqlite3", clock=lambda: self.now)
        self.manager = RunManager(self.ledger)
        self.task = "更新 ui.py 以配合新介面".encode("utf-8")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args], timeout=20)

    @contextmanager
    def forbid_worker_launch(self):
        real_popen = subprocess.Popen
        git_path = Path(dw.TRUSTED_GIT).resolve()

        def guarded(argv, *args, **kwargs):
            executable = Path(argv[0]).resolve()
            if executable != git_path:
                raise AssertionError(f"Unexpected worker process launch: {argv!r}")
            return real_popen(argv, *args, **kwargs)

        with patch("subprocess.Popen", side_effect=guarded):
            yield

    def prepare_and_propose(self, *, task_id=None, shared_visibility=False, approve=False):
        tid = task_id or ("joint-" + uuid4().hex[:12])
        pair = prepare_pair(
            self.repo, self.storage,
            task_id=tid,
            controller_files=["src/api.py"],
            worker_files=["ui.py"],
            shared=["contract.txt"],
            worker_runs_root=self.manager.root,
            shared_visibility=shared_visibility,
        )
        proposal = propose_joint_task(self.manager, pair, task=self.task)
        grant_id = None
        if approve:
            grant_id = self.ledger.approve(proposal.card_id, proposal.card_sha256, via="codex_prompt")
        return pair, proposal, grant_id

    def test_recoverable_pair_and_proposed_card_are_not_authorization(self):
        pair, proposal, _ = self.prepare_and_propose(approve=False)
        status = inspect_joint_task(self.manager, self.storage, card_id=proposal.card_id)
        self.assertEqual(status.action, "await_approval")
        self.assertFalse(status.authorized)
        self.assertFalse(status.can_dispatch)
        self.assertFalse(status.can_stage)

        # Card renders with existing Traditional Chinese delegate card formatter.
        card = self.ledger.get_card(proposal.card_id)
        text = delegate_card_text(json.loads(card["content_json"]))
        self.assertIn("ui.py", text)

        # Rejecting leaves zero grants and zero runs.
        self.ledger.reject_card(proposal.card_id)
        rejected = inspect_joint_task(self.manager, self.storage, card_id=proposal.card_id)
        self.assertEqual(rejected.action, "blocked")
        self.assertFalse(rejected.authorized)
        self.assertIsNone(self.ledger.get_run(pair.worker.run_id))

        # Real model adapters are refused in offline phase.
        pair2 = prepare_pair(
            self.repo, self.storage,
            task_id="real-refused",
            controller_files=["src/api.py"],
            worker_files=["ui.py"],
            shared=["contract.txt"],
            worker_runs_root=self.manager.root,
        )
        with self.assertRaises(LedgerError) as ctx:
            propose_joint_task(self.manager, pair2, task=self.task, adapter="claude-print")
        self.assertEqual(ctx.exception.code, 10)

    def test_end_to_end_offline_dispatch_handoff_and_staging_preserves_repo(self):
        pair, proposal, grant_id = self.prepare_and_propose(approve=True)
        before = inspect_joint_task(self.manager, self.storage, grant_id=grant_id)
        self.assertEqual(before.action, "ready_to_dispatch")
        self.assertTrue(before.authorized)
        self.assertTrue(before.can_dispatch)
        self.assertFalse(before.can_stage)

        # Wrong task bytes are rejected before reservation or launch.
        with self.assertRaises(LedgerError) as ctx:
            dispatch_joint_worker(self.manager, self.storage, grant_id=grant_id,
                                  task=b"different task", edits={"ui.py": "ui = 2\n"})
        self.assertEqual(ctx.exception.code, 10)
        self.assertIsNone(self.ledger.get_run(pair.worker.run_id))

        # Dispatch offline worker once.
        after_worker = dispatch_joint_worker(
            self.manager, self.storage, grant_id=grant_id,
            task=self.task, edits={"ui.py": "ui = 2\n"},
        )
        self.assertEqual(after_worker.action, "wait_for_controller")
        self.assertEqual(after_worker.worker_state, "ready")
        self.assertEqual(after_worker.worker_changes, ("ui.py",))
        self.assertFalse(after_worker.can_dispatch)
        self.assertFalse(after_worker.can_stage)

        # Replay dispatch is always refused without launching a second process.
        with self.forbid_worker_launch():
            with self.assertRaises(LedgerError):
                dispatch_joint_worker(
                    self.manager, self.storage, grant_id=grant_id,
                    task=self.task, edits={"ui.py": "ui = 3\n"},
                )

        # Fresh controller instance resumes from SQLite alone, edits controller workspace, and stages.
        fresh_ledger = GrantLedger(self.state / "ledger.sqlite3", clock=lambda: self.now)
        fresh_manager = RunManager(fresh_ledger)
        record, resumed_pair = open_joint_pair(fresh_manager, self.storage, grant_id=grant_id)
        self.assertEqual(record.task_id, pair.task_id)
        self.assertEqual(record.pair_receipt_sha256, pair.receipt_sha256)
        self.assertEqual(record.controller_run_id, pair.controller.run_id)
        self.assertEqual(record.worker_run_id, pair.worker.run_id)
        self.assertEqual(resumed_pair, pair)

        (resumed_pair.controller.workspace / "src/api.py").write_bytes(b"api = 2\n")
        ready = inspect_joint_task(fresh_manager, self.storage, grant_id=grant_id)
        self.assertEqual(ready.action, "ready_to_stage")
        self.assertTrue(ready.can_stage)

        with stage_joint_candidate(fresh_manager, self.storage, grant_id=grant_id) as candidate:
            self.assertEqual(candidate.controller_changes, ("src/api.py",))
            self.assertEqual(candidate.worker_changes, ("ui.py",))
            self.assertEqual((candidate.directory / "src/api.py").read_bytes(), b"api = 2\n")
            self.assertEqual((candidate.directory / "ui.py").read_bytes(), b"ui = 2\n")
            self.assertFalse(candidate.directory.is_relative_to(resumed_pair.controller.runs_root))
            self.assertFalse(candidate.directory.is_relative_to(fresh_manager.root))
        self.assertFalse(candidate.directory.exists())
        for name, raw in self.original.items():
            self.assertEqual((self.repo / name).read_bytes(), raw)
        self.assertEqual(self.git("status", "--porcelain"), b"")

    def test_controller_may_edit_before_worker_dispatch(self):
        pair, _, grant_id = self.prepare_and_propose(approve=True)
        (pair.controller.workspace / "src/api.py").write_bytes(b"api = 2\n")
        status = dispatch_joint_worker(
            self.manager, self.storage, grant_id=grant_id,
            task=self.task, edits={"ui.py": "ui = 2\n"},
        )
        self.assertEqual(status.action, "ready_to_stage")
        self.assertTrue(status.can_stage)
        with stage_joint_candidate(self.manager, self.storage, grant_id=grant_id) as candidate:
            self.assertEqual((candidate.directory / "src/api.py").read_bytes(), b"api = 2\n")
            self.assertEqual((candidate.directory / "ui.py").read_bytes(), b"ui = 2\n")

    def test_interrupted_and_timed_out_runs_block_staging_and_never_auto_redispatch(self):
        for scenario, expected_run_state in (("interrupted", "SUBMISSION_UNKNOWN"), ("timeout", "TIMED_OUT")):
            with self.subTest(scenario=scenario):
                pair, _, grant_id = self.prepare_and_propose(approve=True)
                (pair.controller.workspace / "src/api.py").write_bytes(b"api = 2\n")
                status = dispatch_joint_worker(
                    self.manager, self.storage, grant_id=grant_id,
                    task=self.task, edits={"ui.py": "ui = 2\n"}, scenario=scenario,
                )
                self.assertEqual(status.worker_run["state"], expected_run_state)
                self.assertEqual(status.action, "stop_and_inspect")
                self.assertEqual(status.worker_state, "uncertain")
                self.assertFalse(status.can_dispatch)
                self.assertFalse(status.can_stage)
                with self.assertRaises(LedgerError):
                    with stage_joint_candidate(self.manager, self.storage, grant_id=grant_id):
                        self.fail("Uncertain run should never stage")
                with self.forbid_worker_launch():
                    reconciled = reconcile_joint_task(self.manager, self.storage, grant_id=grant_id)
                    self.assertEqual(reconciled.action, "stop_and_inspect")
                    self.assertEqual(reconciled.worker_run["state"], expected_run_state)
                    with self.assertRaises(LedgerError):
                        dispatch_joint_worker(
                            self.manager, self.storage, grant_id=grant_id,
                            task=self.task, edits={"ui.py": "ui = 2\n"},
                        )
                # Close out the uncertain run via DeliveryService/reconcile_joint_task (CLI path)
                # and verify the Ledger is not deadlocked for the next reservation.
                closed = reconcile_joint_task(
                    self.manager, self.storage, grant_id=grant_id,
                    action="mark_failed", reason="test_cleanup",
                )
                self.assertEqual(closed.worker_run["state"], "FAILED")
                self.assertEqual(closed.action, "blocked")

    def test_live_running_worker_is_observed_never_redispatched_and_reconciles_when_gone(self):
        pair, _, grant_id = self.prepare_and_propose(approve=True)
        record = load_joint_record(self.ledger, grant_id=grant_id)
        self.ledger.check_and_reserve(
            grant_id, pair.worker.run_id,
            repo_root=self.repo, template="delegate-implement",
            adapter="fake", model=record.model, effort=record.effort,
            workspace_kind="disposable_worktree", workspace_path=pair.worker.workspace,
            task_sha256=record.task_sha256, timeout_seconds=record.timeout_seconds,
        )
        self.manager.prepare(pair.worker.run_id, self.task)
        self.manager.claim_launch(pair.worker.run_id, invocation=dw.canonical({
            "run_id": pair.worker.run_id, "task_sha256": record.task_sha256,
            "cwd": str(pair.worker.workspace), "timeout_s": record.timeout_seconds,
        }))
        sleeper = subprocess.Popen([sys.executable, "-I", "-B", "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: (sleeper.kill(), sleeper.wait()) if sleeper.poll() is None else None)
        self.manager.mark_running(pair.worker.run_id, pid=sleeper.pid)

        observed = inspect_joint_task(self.manager, self.storage, grant_id=grant_id)
        self.assertEqual(observed.action, "observe_running")
        self.assertEqual(observed.worker_state, "running")
        self.assertFalse(observed.can_dispatch)
        self.assertFalse(observed.can_stage)
        with self.forbid_worker_launch():
            still_running = reconcile_joint_task(self.manager, self.storage, grant_id=grant_id)
            self.assertEqual(still_running.action, "observe_running")
            with self.assertRaises(LedgerError):
                dispatch_joint_worker(self.manager, self.storage, grant_id=grant_id,
                                      task=self.task, edits={"ui.py": "ui = 2\n"})

        sleeper.kill()
        sleeper.wait()
        after_death = inspect_joint_task(self.manager, self.storage, grant_id=grant_id)
        self.assertEqual(after_death.action, "stop_and_inspect")
        self.assertEqual(after_death.worker_state, "uncertain")
        with self.forbid_worker_launch():
            reconciled = reconcile_joint_task(self.manager, self.storage, grant_id=grant_id)
        self.assertEqual(reconciled.worker_run["state"], "SUBMISSION_UNKNOWN")
        self.assertEqual(reconciled.action, "stop_and_inspect")

    def test_recoverable_done_after_crash_reconciles_without_relaunch(self):
        pair, _, grant_id = self.prepare_and_propose(approve=True)
        record = load_joint_record(self.ledger, grant_id=grant_id)
        (pair.controller.workspace / "src/api.py").write_bytes(b"api = 2\n")
        self.ledger.check_and_reserve(
            grant_id, pair.worker.run_id,
            repo_root=self.repo, template="delegate-implement",
            adapter="fake", model=record.model, effort=record.effort,
            workspace_kind="disposable_worktree", workspace_path=pair.worker.workspace,
            task_sha256=record.task_sha256, timeout_seconds=record.timeout_seconds,
        )
        invocation = dw.canonical({
            "run_id": pair.worker.run_id, "task_sha256": record.task_sha256,
            "cwd": str(pair.worker.workspace), "timeout_s": record.timeout_seconds,
        })
        invocation_hash = dw._hash(invocation)
        self.manager.prepare(pair.worker.run_id, self.task)
        self.manager.claim_launch(pair.worker.run_id, invocation=invocation)
        short = subprocess.Popen([sys.executable, "-I", "-B", "-c", "import time; time.sleep(5)"])
        containment = "windows-job" if os.name == "nt" else "linux-subreaper"
        owner = self.manager.mark_running(pair.worker.run_id, pid=short.pid, write_containment=containment)
        (pair.worker.workspace / "ui.py").write_bytes(b"ui = 2\n")
        raw_result = dw.canonical({
            "schema_version": "2.0", "run_id": pair.worker.run_id,
            "template": "delegate-implement", "status": "completed",
            "summary": "finished before controller crash", "blocked_reason": None,
            "open_questions": [], "template_payload": {"changed_files": ["ui.py"], "commands_run": []},
        })
        result_hash = dw._hash(raw_result)
        run_dir = self.manager._directory(pair.worker.run_id)
        _publish(run_dir / "result.json", raw_result)
        _publish(run_dir / "DONE", dw.canonical({
            "run_id": pair.worker.run_id, "result_sha256": result_hash,
            "finished_at": timestamp(self.now),
        }))
        short.kill()
        short.wait()

        before = inspect_joint_task(self.manager, self.storage, grant_id=grant_id)
        self.assertEqual(before.worker_state, "recoverable_result")
        self.assertEqual(before.action, "stop_and_inspect")
        self.assertFalse(before.can_stage)

        # Without capture.json / process.receipt.json, delegate run reconciles to COLLECTING
        # but is still rejected as incomplete execution evidence rather than falsely staging.
        with self.forbid_worker_launch():
            incomplete = reconcile_joint_task(self.manager, self.storage, grant_id=grant_id)
        self.assertEqual(incomplete.worker_run["state"], "COLLECTING")
        self.assertEqual(incomplete.worker_state, "invalid_result")
        self.assertFalse(incomplete.can_stage)

        # Once full delegate execution evidence (capture.json + process.receipt.json) is present, it is ready.
        capture = {
            "run_id": pair.worker.run_id, "invocation_sha256": invocation_hash,
            "task_sha256": record.task_sha256, "result_sha256": result_hash,
            "exit_code": 0, "termination": "exited", "capture_complete": True,
            "timed_out": False, "rate_limited": False, "cancelled": False,
            "partial": False, "truncated": False, "command_violation": False,
        }
        process_receipt = {
            "run_id": pair.worker.run_id, "invocation_sha256": invocation_hash,
            "task_sha256": record.task_sha256,
            "owner_identity": {"pid": owner["pid"], "creation_identity": owner["identity"]},
            "containment": containment, "tree_empty": True,
            "capture_complete": True, "capture_sha256": dw._digest(capture),
        }
        _publish(run_dir / "capture.json", dw.canonical(capture))
        _publish(run_dir / "process.receipt.json", dw.canonical(process_receipt))
        recovered = inspect_joint_task(self.manager, self.storage, grant_id=grant_id)
        self.assertEqual(recovered.worker_run["state"], "COLLECTING")
        self.assertEqual(recovered.action, "ready_to_stage")
        self.assertTrue(recovered.can_stage)

    def test_contradictory_and_invalid_worker_results_cannot_stage(self):
        cases = [
            ("no_change", {"ui.py": "ui = 2\n"}, "completed_no_changes", "stop_and_inspect"),
            ("wrong_changed_files", {"ui.py": "ui = 2\n"}, "invalid_result", "stop_and_inspect"),
            ("command_violation", {"ui.py": "ui = 2\n"}, "invalid_result", "stop_and_inspect"),
            ("invalid_result", {"ui.py": "ui = 2\n"}, "failed", "blocked"),
            ("failed", {"ui.py": "ui = 2\n"}, "failed", "blocked"),
            ("success", {"contract.txt": "tampered\n"}, "invalid_workspace", "stop_and_inspect"),
        ]
        for scenario, edits, expected_worker, expected_action in cases:
            with self.subTest(scenario=scenario, edits=edits):
                pair, _, grant_id = self.prepare_and_propose(approve=True)
                (pair.controller.workspace / "src/api.py").write_bytes(b"api = 2\n")
                status = dispatch_joint_worker(
                    self.manager, self.storage, grant_id=grant_id,
                    task=self.task, edits=edits, scenario=scenario,
                )
                self.assertEqual(status.worker_state, expected_worker)
                self.assertEqual(status.action, expected_action)
                self.assertFalse(status.can_stage)
                with self.assertRaises(LedgerError):
                    with stage_joint_candidate(self.manager, self.storage, grant_id=grant_id):
                        self.fail("Contradictory result should never stage")
                if status.worker_run["state"] == "COLLECTING":
                    self.manager.resolve(pair.worker.run_id, action="mark_failed", reason="test_cleanup")

    def test_partial_status_stages_with_a_visible_label(self):
        pair, _, grant_id = self.prepare_and_propose(approve=True)
        (pair.controller.workspace / "src/api.py").write_bytes(b"api = 2\n")
        status = dispatch_joint_worker(self.manager, self.storage, grant_id=grant_id, task=self.task,
                                       edits={"ui.py": "ui = 2\n"}, scenario="partial_status")
        self.assertEqual((status.worker_state, status.action), ("ready", "ready_to_stage"))
        self.assertEqual(status.worker_run["worker_report"]["status"], "partial")
        with stage_joint_candidate(self.manager, self.storage, grant_id=grant_id) as candidate:
            self.assertEqual(candidate.worker_changes, ("ui.py",))
        # A partial result is still held to every other check.
        (pair.worker.workspace / "ui.py").write_bytes(b"ui = 3\n")
        (pair.worker.workspace / "contract.txt").write_bytes(b"tampered\n")
        self.assertFalse(inspect_joint_task(self.manager, self.storage, grant_id=grant_id).can_stage)

    def test_grant_expiry_closure_stale_source_and_db_tampering_block_staging(self):
        pair, _, grant_id = self.prepare_and_propose(approve=True)
        (pair.controller.workspace / "src/api.py").write_bytes(b"api = 2\n")
        dispatch_joint_worker(self.manager, self.storage, grant_id=grant_id,
                              task=self.task, edits={"ui.py": "ui = 2\n"})

        # Stale source blocks staging and preserves user's new source edit.
        (self.repo / "ui.py").write_bytes(b"user newest\n")
        stale = inspect_joint_task(self.manager, self.storage, grant_id=grant_id)
        self.assertEqual(stale.baseline_state, "stale")
        self.assertEqual(stale.action, "stop_and_inspect")
        self.assertFalse(stale.can_stage)
        with self.assertRaises(LedgerError):
            with stage_joint_candidate(self.manager, self.storage, grant_id=grant_id):
                self.fail("Stale source should never stage")
        self.assertEqual((self.repo / "ui.py").read_bytes(), b"user newest\n")
        (self.repo / "ui.py").write_bytes(self.original["ui.py"])

        # Advancing clock past Grant TTL blocks staging with code 12.
        saved_now = self.now
        self.now = saved_now + timedelta(minutes=61)
        expired = inspect_joint_task(self.manager, self.storage, grant_id=grant_id)
        self.assertFalse(expired.authorized)
        self.assertEqual(expired.action, "blocked")
        with self.assertRaises(LedgerError) as ctx:
            with stage_joint_candidate(self.manager, self.storage, grant_id=grant_id):
                self.fail("Expired grant should never stage")
        self.assertEqual(ctx.exception.code, 12)
        self.now = saved_now

        # Tampering with stored card JSON in SQLite is detected immediately.
        conn = sqlite3.connect(self.ledger.database)
        try:
            conn.execute("UPDATE cards SET content_json = '{}' WHERE card_id = (SELECT card_id FROM grants WHERE grant_id = ?)",
                         (grant_id,))
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(LedgerError) as ctx:
            inspect_joint_task(self.manager, self.storage, grant_id=grant_id)
        self.assertEqual(ctx.exception.code, 10)

    def test_full_joint_integration_delivery_joint_ledger_and_candidate_review(self):
        pair, proposal, grant_id = self.prepare_and_propose(shared_visibility=True, approve=True)
        service = DeliveryService(self.manager)

        # 1. Open joint_ledger stream pinning baseline and worker run before launch.
        events = []
        opened = joint_ledger.prepare_append(
            events, task_id=pair.task_id, expected_seq=0, operation_id="op-open",
            kind="opened", actor="controller", ts=timestamp(self.now),
            payload={
                "task_sha256": proposal.task_sha256,
                "source_sha256": pair.baseline,
                "max_age_seconds": 300,
                "workers": {
                    "worker": {
                        "run_id": pair.worker.run_id,
                        "grant_id": grant_id,
                        "template": "delegate-implement",
                        "task_sha256": proposal.task_sha256,
                    },
                },
            },
        )
        events.append(opened)

        # 2. Dispatch offline test-double worker, then seal & gate through DeliveryService.
        dispatch_joint_worker(
            self.manager, self.storage, grant_id=grant_id,
            task=self.task, edits={"ui.py": "ui = 2\n"},
        )
        self.now += timedelta(seconds=1)
        collected = service.collect(pair.worker.run_id)
        self.assertEqual(collected["state"], "DELIVERED")
        self.assertEqual(collected["gate"], "ready")

        obs1 = observe_joint_worker(self.manager, grant_id=grant_id)
        events.append(joint_ledger.prepare_append(
            events, task_id=pair.task_id, expected_seq=len(events), operation_id="op-obs-delivered",
            kind="observed", actor="mah", ts=timestamp(self.now), payload=obs1,
        ))
        view1 = joint_ledger.project(events, now=timestamp(self.now), source_sha256=pair.baseline,
                                     task_id=pair.task_id, expected_seq=len(events))
        self.assertEqual(view1["workers"]["worker"]["action"], "verify")
        self.assertFalse(view1["can_integrate"])

        # 3. Independently verify and accept the Worker's delivery (acceptance_plan is empty).
        delivery = collected["delivery"]
        sealed_worker_dir = self.manager.root / pair.worker.run_id / "delivery" / pair.worker.run_id
        worker_receipt = json.loads((sealed_worker_dir / "delivery.receipt.json").read_bytes())
        acceptance_root = self.root / "acceptance-copy"
        shutil.copytree(sealed_worker_dir / "candidate", acceptance_root)
        evidence_path = self.root / "verify-evidence.json"
        evidence_path.write_bytes(dw.canonical({
            "run_id": pair.worker.run_id,
            "delivery_id": delivery["delivery_id"],
            "check_id": delivery["check_id"],
            "task_sha256": proposal.task_sha256,
            "result_sha256": worker_receipt["result_sha256"],
            "delivery_receipt_sha256": delivery["receipt_sha256"],
            "reviewed_patch_sha256": worker_receipt["patch_sha256"],
            "apply_base_source_sha256": worker_receipt["source_manifest_sha256"],
            "applied_manifest_sha256": worker_receipt["candidate_manifest_sha256"],
            "applied_modes_sha256": worker_receipt["candidate_modes_sha256"],
            "confirmed": True,
            "acceptance_root": str(acceptance_root),
            "tests": [],
        }))
        self.now += timedelta(seconds=1)
        verified = service.verify(pair.worker.run_id, evidence_path)
        self.assertEqual(verified["state"], "SUCCEEDED")
        verified_event = next(e["payload"] for e in reversed(service.history(delivery["delivery_id"]))
                              if e["kind"] == "verified")
        decision_path = self.root / "accept-decision.json"
        decision_path.write_bytes(dw.canonical({
            "operation_id": "accept-worker-1",
            "delivery_id": delivery["delivery_id"],
            "decision": "accept",
            "reason": "Worker edit verified",
            "approved_via": "codex_prompt",
            "decision_ref": "user-decision-1",
            "verification_receipt_sha256": verified_event["verification_receipt_sha256"],
        }))
        self.now += timedelta(seconds=1)
        service.decide(pair.worker.run_id, decision_path, accepted=True)

        # 4. Controller completes its edit and records ready checkpoint.
        (pair.controller.workspace / "src/api.py").write_bytes(b"api = 2\n")
        ctrl_manifest = dw.inventory(pair.controller.workspace, dw.SnapshotLimits(), check_streams=True)
        obs2 = observe_joint_worker(self.manager, grant_id=grant_id)
        events.append(joint_ledger.prepare_append(
            events, task_id=pair.task_id, expected_seq=len(events), operation_id="op-obs-accepted",
            kind="observed", actor="mah", ts=timestamp(self.now), payload=obs2,
        ))
        events.append(joint_ledger.prepare_append(
            events, task_id=pair.task_id, expected_seq=len(events), operation_id="op-ctrl-ready",
            kind="checkpoint", actor="controller", ts=timestamp(self.now),
            payload={"phase": "ready", "step": "controller-edit",
                     "checkpoint_sha256": service_digest(ctrl_manifest)},
        ))
        ready_view = joint_ledger.project(events, now=timestamp(self.now), source_sha256=pair.baseline,
                                          task_id=pair.task_id, expected_seq=len(events))
        self.assertTrue(ready_view["can_integrate"])
        self.assertEqual(ready_view["action"], "integrate")
        basis = ready_view["basis_sha256"]

        # 5. Record integration_started, archive via candidate_review, and record integrated.
        events.append(joint_ledger.prepare_append(
            events, task_id=pair.task_id, expected_seq=len(events), operation_id="op-int-start",
            kind="integration_started", actor="controller", ts=timestamp(self.now),
            payload={"source_sha256": pair.baseline, "basis_sha256": basis},
        ))
        archives = self.root / "review-archives"
        sealed_review = seal_joint_review(self.manager, self.storage, grant_id=grant_id, archive_root=archives)
        events.append(joint_ledger.prepare_append(
            events, task_id=pair.task_id, expected_seq=len(events), operation_id="op-int-done",
            kind="integrated", actor="controller", ts=timestamp(self.now),
            payload={"source_sha256": pair.baseline, "basis_sha256": basis,
                     "receipt_sha256": sealed_review.receipt_sha256},
        ))
        final_view = joint_ledger.project(events, now=timestamp(self.now), source_sha256=pair.baseline,
                                          task_id=pair.task_id, expected_seq=len(events))
        self.assertEqual(final_view["action"], "complete")
        self.assertEqual(final_view["receipt_sha256"], sealed_review.receipt_sha256)

        # 6. Delete source repo, both workspaces, and original C2 delivery; archive still verifies!
        def rmtree(path):
            shutil.rmtree(path, onexc=lambda fn, p, _: (os.chmod(p, 0o600), fn(p)))

        rmtree(pair.controller.workspace)
        rmtree(pair.worker.workspace)
        rmtree(sealed_worker_dir)
        rmtree(self.repo)
        review_receipt = candidate_review.verify_candidate(sealed_review)
        self.assertEqual(review_receipt["task_id"], pair.task_id)
        self.assertEqual(review_receipt["controller_run_id"], pair.controller.run_id)
        self.assertEqual(review_receipt["worker_run_id"], pair.worker.run_id)
        self.assertEqual(set(review_receipt["controller"]["changes"]), {"src/api.py"})
        self.assertEqual(set(review_receipt["worker"]["changes"]), {"ui.py"})
        self.assertEqual(set(review_receipt["candidate"]["changes"]), {"src/api.py", "ui.py"})

    def test_joint_report_and_safe_apply_integration(self):
        pair, proposal, grant_id = self.prepare_and_propose(shared_visibility=True, approve=True)
        service = DeliveryService(self.manager)
        head_before = self.git("rev-parse", "HEAD")

        dispatch_joint_worker(
            self.manager, self.storage, grant_id=grant_id,
            task=self.task, edits={"ui.py": "ui = 2\n"},
        )
        self.now += timedelta(seconds=1)
        collected = service.collect(pair.worker.run_id)
        delivery = collected["delivery"]
        sealed_worker_dir = self.manager.root / pair.worker.run_id / "delivery" / pair.worker.run_id
        worker_receipt = json.loads((sealed_worker_dir / "delivery.receipt.json").read_bytes())
        acceptance_root = self.root / "acceptance-copy-apply"
        shutil.copytree(sealed_worker_dir / "candidate", acceptance_root)
        evidence_path = self.root / "verify-evidence-apply.json"
        evidence_path.write_bytes(dw.canonical({
            "run_id": pair.worker.run_id,
            "delivery_id": delivery["delivery_id"],
            "check_id": delivery["check_id"],
            "task_sha256": proposal.task_sha256,
            "result_sha256": worker_receipt["result_sha256"],
            "delivery_receipt_sha256": delivery["receipt_sha256"],
            "reviewed_patch_sha256": worker_receipt["patch_sha256"],
            "apply_base_source_sha256": worker_receipt["source_manifest_sha256"],
            "applied_manifest_sha256": worker_receipt["candidate_manifest_sha256"],
            "applied_modes_sha256": worker_receipt["candidate_modes_sha256"],
            "confirmed": True,
            "acceptance_root": str(acceptance_root),
            "tests": [],
        }))
        self.now += timedelta(seconds=1)
        service.verify(pair.worker.run_id, evidence_path)
        history = service.history(delivery["delivery_id"])
        check_event = next(e["payload"] for e in reversed(history) if e["kind"] == "check_finished")
        verified_event = next(e["payload"] for e in reversed(history) if e["kind"] == "verified")
        decision_path = self.root / "accept-decision-apply.json"
        decision_path.write_bytes(dw.canonical({
            "operation_id": "accept-worker-apply",
            "delivery_id": delivery["delivery_id"],
            "decision": "accept",
            "reason": "Accept and apply verified edits",
            "approved_via": "codex_prompt",
            "decision_ref": "user-decision-apply",
            "verification_receipt_sha256": verified_event["verification_receipt_sha256"],
        }))
        self.now += timedelta(seconds=1)
        service.decide(pair.worker.run_id, decision_path, accepted=True)
        decision_event = service.history(delivery["delivery_id"])[-1]["payload"]

        # Pre-integration Worker 'accept' (partial joint_task, empty acceptance_plan)
        # MUST NOT authorize safe_apply directly.
        partial_approval = safe_apply.ApplyDecision(
            action="accept_and_apply",
            delivery_id=delivery["delivery_id"],
            receipt_sha256=delivery["receipt_sha256"],
            verification_receipt_sha256=verified_event["verification_receipt_sha256"],
            decision_sha256=decision_event["decision_sha256"],
        )
        with self.assertRaises(LedgerError):
            safe_apply.apply_accepted(service, pair.worker.run_id, approval=partial_approval)
        self.assertEqual((self.repo / "ui.py").read_bytes(), b"ui = 1\n")
        self.assertEqual((self.repo / "src/api.py").read_bytes(), b"api = 1\n")

        # Seal integrated candidate-review-v1.
        (pair.controller.workspace / "src/api.py").write_bytes(b"api = 2\n")
        archives = self.root / "review-archives-apply"
        sealed_review = seal_joint_review(self.manager, self.storage, grant_id=grant_id, archive_root=archives)
        review_receipt = candidate_review.verify_candidate(sealed_review)

        # Gate and independently verify the INTEGRATED Controller+Worker candidate first,
        # then build joint_report from its real gate & verification receipts.
        integrated_run_id = "integrated-" + uuid4().hex
        int_snapshot = dw.prepare_snapshot(
            self.repo, integrated_run_id, ["contract.txt"],
            [{"path": "src/api.py", "action": "modify"}, {"path": "ui.py", "action": "modify"}],
            worktree_root=self.storage / "integrated-work", runs_root=self.manager.root,
        )
        int_task = b"Apply gated integrated joint candidate."
        int_task_hash = sha256(int_task).hexdigest()
        test_argv = [
            sys.executable, "-I", "-B", "-c",
            "from pathlib import Path; assert Path('src/api.py').read_bytes()==b'api = 2\\n' "
            "and Path('ui.py').read_bytes()==b'ui = 2\\n'",
        ]
        int_plan = [{
            "test_id": "joint-smoke",
            "argv": test_argv,
            "cwd_relative": ".",
            "environment_policy_sha256": service_digest({}),
        }]
        int_policy = {
            "kind": "diff", "core_version": "directory-v1",
            "limits": vars(DeliveryLimits()), "modules": [], "module_roots": [],
        }
        int_scope = snapshot_scope(int_snapshot, int_policy, int_plan) | {
            "joint_task": {
                "version": 1,
                "task_id": pair.task_id,
                "baseline": pair.baseline,
                "shared": ["contract.txt"],
                "controller": {"write_scope": ["src/api.py"]},
                "worker": {"write_scope": ["ui.py"]},
                "integrated": True,
                "integrated_review_sha256": sealed_review.receipt_sha256,
                "integrated_task_sha256": sealed_review.task_sha256,
                "integrated_review_path": str(sealed_review.path),
            },
        }
        int_card_id = "card-int-" + uuid4().hex[:12]
        int_card_sha = self.ledger.create_card(
            int_card_id, repo_root=str(self.repo), task_key=pair.task_id,
            trigger_ids=["T5"], prepare_mode="explicit", allowed_templates=[DELEGATE_TEMPLATE],
            allowed_targets=[{"adapter": "fake", "model": "offline-double", "effort_max": "low"}],
            max_dispatches=1, ttl_minutes=60, timeout_seconds=60,
            workspace_path=str(int_snapshot.workspace), task_sha256=int_task_hash,
            delivery_scope=int_scope,
        )
        int_grant = self.ledger.approve(int_card_id, int_card_sha, via="codex_prompt")
        self.ledger.check_and_reserve(
            int_grant, integrated_run_id, repo_root=self.repo, template=DELEGATE_TEMPLATE,
            adapter="fake", model="offline-double", effort="low",
            workspace_kind="disposable_worktree", workspace_path=int_snapshot.workspace,
            task_sha256=int_task_hash, timeout_seconds=60,
        )
        int_run = self.ledger.get_run(integrated_run_id)
        int_auth = artifact_authorization(
            dict(int_run) | {
                "card_sha256": int_card_sha,
                "permission_profile_sha256": dw._digest(int_scope["profile"]),
                "delivery_limits": vars(DeliveryLimits()),
            },
            int_snapshot,
        )
        int_inv = dw.canonical({
            "run_id": integrated_run_id, "task_sha256": int_task_hash,
            "cwd": str(int_snapshot.workspace), "workspace_path": str(int_snapshot.workspace),
            "workspace_format": "directory-v1", "template": DELEGATE_TEMPLATE,
            "authorization_sha256": dw._digest(int_auth),
            "snapshot_receipt_sha256": int_snapshot.receipt_sha256,
            "timeout_s": 60, "synthetic": True,
        })
        self.manager.prepare(integrated_run_id, int_task)
        self.manager.claim_launch(integrated_run_id, invocation=int_inv)
        containment = "windows-job" if os.name == "nt" else "linux-subreaper"
        owner = self.manager.mark_running(integrated_run_id, pid=os.getpid(), write_containment=containment)
        for rel in ("src/api.py", "ui.py"):
            (int_snapshot.workspace / rel).write_bytes((sealed_review.path / "candidate" / rel).read_bytes())
        int_res_raw = dw.canonical({
            "schema_version": "2.0", "run_id": integrated_run_id, "template": DELEGATE_TEMPLATE,
            "status": "completed", "summary": "Integrated joint candidate",
            "blocked_reason": None, "open_questions": [],
            "template_payload": {"changed_files": ["src/api.py", "ui.py"], "commands_run": []},
        })
        int_cap = {
            "run_id": integrated_run_id, "invocation_sha256": dw._hash(int_inv),
            "task_sha256": int_task_hash, "result_sha256": dw._hash(int_res_raw),
            "exit_code": 0, "termination": "exited", "capture_complete": True,
            "timed_out": False, "rate_limited": False, "cancelled": False,
            "partial": False, "truncated": False, "command_violation": False,
        }
        int_proc = {
            "run_id": integrated_run_id, "invocation_sha256": dw._hash(int_inv),
            "task_sha256": int_task_hash,
            "owner_identity": {"pid": owner["pid"], "creation_identity": owner["identity"]},
            "containment": containment, "tree_empty": True,
            "capture_complete": True, "capture_sha256": dw._digest(int_cap),
        }
        int_dir = self.manager._directory(integrated_run_id)
        _publish(int_dir / "result.json", int_res_raw)
        _publish(int_dir / "capture.json", dw.canonical(int_cap))
        _publish(int_dir / "process.receipt.json", dw.canonical(int_proc))
        _publish(int_dir / "DONE", dw.canonical({
            "run_id": integrated_run_id, "result_sha256": dw._hash(int_res_raw),
            "capture_sha256": dw._digest(int_cap), "invocation_sha256": dw._hash(int_inv),
            "finished_at": timestamp(self.now),
        }))
        self.manager.record_exit(integrated_run_id, 0)
        int_collected = service.collect(integrated_run_id)
        self.assertEqual(int_collected["gate"], "ready")
        int_delivery = int_collected["delivery"]
        int_sealed_dir = int_dir / "delivery" / integrated_run_id
        int_receipt = json.loads((int_sealed_dir / "delivery.receipt.json").read_bytes())
        int_accept_root = self.root / "integrated-acceptance"
        shutil.copytree(int_sealed_dir / "candidate", int_accept_root)
        test_run = subprocess.run(test_argv, cwd=int_accept_root, capture_output=True, check=False)
        self.assertEqual(test_run.returncode, 0, test_run.stderr)
        out_log = self.root / "int-stdout.log"
        err_log = self.root / "int-stderr.log"
        out_log.write_bytes(test_run.stdout)
        err_log.write_bytes(test_run.stderr)
        int_ev_path = self.root / "int-verify.json"
        int_ev_path.write_bytes(dw.canonical({
            "run_id": integrated_run_id, "delivery_id": int_delivery["delivery_id"],
            "check_id": int_delivery["check_id"], "task_sha256": int_task_hash,
            "result_sha256": int_receipt["result_sha256"],
            "delivery_receipt_sha256": int_delivery["receipt_sha256"],
            "reviewed_patch_sha256": int_receipt["patch_sha256"],
            "apply_base_source_sha256": int_receipt["source_manifest_sha256"],
            "applied_manifest_sha256": int_receipt["candidate_manifest_sha256"],
            "applied_modes_sha256": int_receipt["candidate_modes_sha256"],
            "confirmed": True, "acceptance_root": str(int_accept_root),
            "tests": [int_plan[0] | {
                "exit_code": test_run.returncode,
                "stdout_sha256": sha256(test_run.stdout).hexdigest(),
                "stderr_sha256": sha256(test_run.stderr).hexdigest(),
                "stdout_path": str(out_log), "stderr_path": str(err_log),
            }],
        }))
        self.now += timedelta(seconds=1)
        service.verify(integrated_run_id, int_ev_path)
        int_history = service.history(int_delivery["delivery_id"])
        int_check_event = next(e["payload"] for e in reversed(int_history) if e["kind"] == "check_finished")
        int_verified = next(e["payload"] for e in reversed(int_history) if e["kind"] == "verified")

        # Build joint_report bound to the integrated candidate's real gate and verification receipts.
        subject = joint_report.subject_from_review(
            review_receipt,
            candidate_sha256=sealed_review.receipt_sha256,
            task_sha256=proposal.task_sha256,
            source_sha256=pair.baseline,
        )
        subject_sha = joint_report.digest(subject)
        plan = {"joint-smoke": joint_report.test_spec_sha256(int_plan[0])}
        gate = {
            "check": {
                "subject_sha256": subject_sha,
                "check_id": int_delivery["check_id"],
                "check_receipt_sha256": int_check_event["check_receipt_sha256"],
                "validity": "valid",
                "core_checks": int_check_event["core_checks"],
                "verdict": "READY",
                "category": None,
                "finding_ids": [],
            },
            "override": None,
        }
        acceptance = {
            "kind": "independent_acceptance",
            "frozen": True,
            "confirmed": True,
            "verified_at": timestamp(self.now),
            "expires_at": timestamp(self.now + timedelta(minutes=30)),
            "subject_sha256": subject_sha,
            "actual_manifest_sha256": subject["candidate_manifest_sha256"],
            "actual_modes_sha256": subject["candidate_modes_sha256"],
            "gate_sha256": joint_report.digest(gate),
            "plan_sha256": joint_report.digest(plan),
            "verification_receipt_sha256": int_verified["verification_receipt_sha256"],
            "tests": [{
                "test_id": "joint-smoke",
                "spec_sha256": plan["joint-smoke"],
                "status": "passed",
                "exit_code": test_run.returncode,
                "stdout_sha256": sha256(test_run.stdout).hexdigest(),
                "stderr_sha256": sha256(test_run.stderr).hexdigest(),
            }],
        }
        summary = {
            "goal": "同步更新 API 與 UI",
            "controller": {
                "goal": "更新 src/api.py",
                "changes": ["修改 src/api.py"],
                "self_tests": [{"test_id": "ctrl-unit", "status": "passed"}],
                "duration_seconds": 10,
                "total_tokens": None,
                "cost_usd": None,
            },
            "worker": {
                "goal": "更新 ui.py",
                "changes": ["修改 ui.py"],
                "self_tests": [],
            },
            "risks": [],
            "objections": [],
            "unknowns": ["尚未接入真實模型"],
        }
        report = joint_report.build_report(
            subject=subject, summary=summary, acceptance_plan=plan,
            gate=gate, acceptance=acceptance, reported_at=timestamp(self.now),
        )
        self.assertEqual(report["receipt"]["blockers"], [])
        self.assertIn("未知", report["text"])
        self.assertIn("開發自測（不列入驗收）", report["text"])
        joint_report.verify_report(report)
        (int_dir / "joint").mkdir(parents=True, exist_ok=True)
        _publish(int_dir / "joint" / f"{report['report_sha256']}.json", dw.canonical(report))

        user_reply = {
            "kind": "joint_final_decision",
            "actor": "user",
            "task_id": pair.task_id,
            "decision": "accept_and_apply",
            "decision_ref": "final:accept-apply",
            "decided_at": timestamp(self.now),
            "report_sha256": report["report_sha256"],
            "acceptance_sha256": report["receipt"]["acceptance_sha256"],
        }
        current_pins = {
            "task_id": pair.task_id,
            "report_sha256": report["report_sha256"],
            "subject_sha256": report["receipt"]["subject_sha256"],
            "plan_sha256": report["receipt"]["plan_sha256"],
            "gate_sha256": report["receipt"]["gate_sha256"],
            "acceptance_sha256": report["receipt"]["acceptance_sha256"],
        }
        validated = joint_report.validate_decision(
            report, user_reply,
            user_decision_sha256=joint_report.digest(user_reply),
            current=current_pins, prior_decisions=[], now=timestamp(self.now),
        )
        self.assertTrue(validated["can_apply"])
        self.assertEqual(validated["candidate_sha256"], sealed_review.receipt_sha256)
        with self.assertRaises(joint_report.ReportError):
            joint_report.validate_decision(
                report, user_reply,
                user_decision_sha256=joint_report.digest(user_reply),
                current=current_pins, prior_decisions=[user_reply], now=timestamp(self.now),
            )

        int_dec_path = self.root / "int-accept-apply.json"
        int_dec_path.write_bytes(dw.canonical({
            "operation_id": "accept-and-apply-integrated",
            "delivery_id": int_delivery["delivery_id"],
            "decision": "accept_and_apply",
            "reason": "Accept and apply verified integrated edits",
            "approved_via": "codex_prompt",
            "decision_ref": "final:accept-apply",
            "verification_receipt_sha256": int_verified["verification_receipt_sha256"],
            "expires_at": acceptance["expires_at"],
            "report_sha256": validated["report_sha256"],
            "acceptance_sha256": validated["acceptance_sha256"],
        }))
        service.decide(integrated_run_id, int_dec_path, accepted=True)
        int_dec_event = service.history(int_delivery["delivery_id"])[-1]["payload"]
        approval = safe_apply.ApplyDecision(
            action="accept_and_apply",
            delivery_id=int_delivery["delivery_id"],
            receipt_sha256=int_delivery["receipt_sha256"],
            verification_receipt_sha256=int_verified["verification_receipt_sha256"],
            decision_sha256=int_dec_event["decision_sha256"],
            report_sha256=validated["report_sha256"],
            acceptance_sha256=validated["acceptance_sha256"],
        )
        # Advancing clock past expires_at refuses apply.
        saved_now = self.now
        self.now = saved_now + timedelta(minutes=31)
        with self.assertRaises(LedgerError):
            safe_apply.apply_accepted(service, integrated_run_id, approval=approval)
        self.now = saved_now

        applied = safe_apply.apply_accepted(service, integrated_run_id, approval=approval)
        self.assertEqual(applied["phase"], "applied")
        self.assertEqual((self.repo / "ui.py").read_bytes(), b"ui = 2\n")
        self.assertEqual((self.repo / "src/api.py").read_bytes(), b"api = 2\n")
        self.assertEqual(self.git("rev-parse", "HEAD"), head_before)
        safe_apply.verify_backup(service, integrated_run_id)
        self.assertEqual(safe_apply.verify_result(service, integrated_run_id)["phase"], "applied")
        self.assertEqual(self.ledger.get_run(integrated_run_id)["acceptance_status"], "ACCEPTED")

    def test_redteam_joint_apply_rejects_swapped_candidate_and_extra_scope(self):
        # Cross-module review #1: integrated_run cannot swap candidate bytes or smuggle extra write_scope files.
        pair, proposal, grant_id = self.prepare_and_propose(shared_visibility=True, approve=True)
        service = DeliveryService(self.manager)
        dispatch_joint_worker(
            self.manager, self.storage, grant_id=grant_id,
            task=self.task, edits={"ui.py": "ui = 2\n"},
        )
        collected = service.collect(pair.worker.run_id)
        delivery = collected["delivery"]
        sealed_worker = self.manager.root / pair.worker.run_id / "delivery" / pair.worker.run_id
        worker_receipt = json.loads((sealed_worker / "delivery.receipt.json").read_bytes())
        w_accept = self.root / "swap-w-accept"
        shutil.copytree(sealed_worker / "candidate", w_accept)
        w_ev = self.root / "swap-w-verify.json"
        w_ev.write_bytes(dw.canonical({
            "run_id": pair.worker.run_id, "delivery_id": delivery["delivery_id"],
            "check_id": delivery["check_id"], "task_sha256": proposal.task_sha256,
            "result_sha256": worker_receipt["result_sha256"],
            "delivery_receipt_sha256": delivery["receipt_sha256"],
            "reviewed_patch_sha256": worker_receipt["patch_sha256"],
            "apply_base_source_sha256": worker_receipt["source_manifest_sha256"],
            "applied_manifest_sha256": worker_receipt["candidate_manifest_sha256"],
            "applied_modes_sha256": worker_receipt["candidate_modes_sha256"],
            "confirmed": True, "acceptance_root": str(w_accept), "tests": [],
        }))
        service.verify(pair.worker.run_id, w_ev)
        w_ver = next(e["payload"] for e in reversed(service.history(delivery["delivery_id"])) if e["kind"] == "verified")
        w_dec = self.root / "swap-w-dec.json"
        w_dec.write_bytes(dw.canonical({
            "operation_id": "swap-accept-w", "delivery_id": delivery["delivery_id"],
            "decision": "accept", "reason": "Accept worker for integration",
            "approved_via": "codex_prompt", "decision_ref": "user:swap-w",
            "verification_receipt_sha256": w_ver["verification_receipt_sha256"],
        }))
        service.decide(pair.worker.run_id, w_dec, accepted=True)
        (pair.controller.workspace / "src/api.py").write_bytes(b"api = 2\n")
        sealed_review = seal_joint_review(
            self.manager, self.storage, grant_id=grant_id, archive_root=self.root / "swap-archives",
        )
        review_receipt = candidate_review.verify_candidate(sealed_review)

        for attack in ("swapped_bytes", "extra_scope"):
            with self.subTest(attack=attack):
                slug = attack.replace("_", "-")
                int_run_id = f"int-{slug}-{uuid4().hex}"
                writes = [{"path": "src/api.py", "action": "modify"}, {"path": "ui.py", "action": "modify"}]
                if attack == "extra_scope":
                    writes.append({"path": "extra.py", "action": "create"})
                int_snap = dw.prepare_snapshot(
                    self.repo, int_run_id, ["contract.txt"], writes,
                    worktree_root=self.storage / f"work-{attack}", runs_root=self.manager.root,
                )
                int_task = b"Integrated attack test."
                int_task_hash = sha256(int_task).hexdigest()
                argv = [sys.executable, "-I", "-B", "-c", "pass"]
                plan_list = [{"test_id": "smoke", "argv": argv, "cwd_relative": ".",
                              "environment_policy_sha256": service_digest({})}]
                int_policy = {"kind": "diff", "core_version": "directory-v1",
                              "limits": vars(DeliveryLimits()), "modules": [], "module_roots": []}
                int_scope = snapshot_scope(int_snap, int_policy, plan_list) | {
                    "joint_task": {
                        "version": 1, "task_id": pair.task_id, "baseline": pair.baseline,
                        "shared": ["contract.txt"],
                        "controller": {"write_scope": ["src/api.py"]},
                        "worker": {"write_scope": ["ui.py"]},
                        "integrated": True,
                        "integrated_review_sha256": sealed_review.receipt_sha256,
                        "integrated_task_sha256": sealed_review.task_sha256,
                        "integrated_review_path": str(sealed_review.path),
                    },
                }
                cid = f"card-{attack}-{uuid4().hex[:8]}"
                csha = self.ledger.create_card(
                    cid, repo_root=str(self.repo), task_key=pair.task_id,
                    trigger_ids=["T5"], prepare_mode="explicit", allowed_templates=[DELEGATE_TEMPLATE],
                    allowed_targets=[{"adapter": "fake", "model": "offline-double", "effort_max": "low"}],
                    max_dispatches=1, ttl_minutes=60, timeout_seconds=60,
                    workspace_path=str(int_snap.workspace), task_sha256=int_task_hash,
                    delivery_scope=int_scope, override_suggestion_limit=True,
                )
                gid = self.ledger.approve(cid, csha, via="codex_prompt")
                self.ledger.check_and_reserve(
                    gid, int_run_id, repo_root=self.repo, template=DELEGATE_TEMPLATE,
                    adapter="fake", model="offline-double", effort="low",
                    workspace_kind="disposable_worktree", workspace_path=int_snap.workspace,
                    task_sha256=int_task_hash, timeout_seconds=60,
                )
                run_row = self.ledger.get_run(int_run_id)
                auth = artifact_authorization(
                    dict(run_row) | {"card_sha256": csha, "permission_profile_sha256": dw._digest(int_scope["profile"]),
                                     "delivery_limits": vars(DeliveryLimits())}, int_snap,
                )
                inv = dw.canonical({
                    "run_id": int_run_id, "task_sha256": int_task_hash, "cwd": str(int_snap.workspace),
                    "workspace_path": str(int_snap.workspace), "workspace_format": "directory-v1",
                    "template": DELEGATE_TEMPLATE, "authorization_sha256": dw._digest(auth),
                    "snapshot_receipt_sha256": int_snap.receipt_sha256, "timeout_s": 60, "synthetic": True,
                })
                self.manager.prepare(int_run_id, int_task)
                self.manager.claim_launch(int_run_id, invocation=inv)
                containment = "windows-job" if os.name == "nt" else "linux-subreaper"
                owner = self.manager.mark_running(int_run_id, pid=os.getpid(), write_containment=containment)
                (int_snap.workspace / "ui.py").write_bytes(b"ui = 2\n")
                (int_snap.workspace / "src/api.py").write_bytes(b"api = 999\n" if attack == "swapped_bytes" else b"api = 2\n")
                changed = ["src/api.py", "ui.py"]
                if attack == "extra_scope":
                    (int_snap.workspace / "extra.py").write_bytes(b"smuggled = 1\n")
                    changed.append("extra.py")
                res_raw = dw.canonical({
                    "schema_version": "2.0", "run_id": int_run_id, "template": DELEGATE_TEMPLATE,
                    "status": "completed", "summary": "Attack", "blocked_reason": None, "open_questions": [],
                    "template_payload": {"changed_files": changed, "commands_run": []},
                })
                cap = {
                    "run_id": int_run_id, "invocation_sha256": dw._hash(inv), "task_sha256": int_task_hash,
                    "result_sha256": dw._hash(res_raw), "exit_code": 0, "termination": "exited",
                    "capture_complete": True, "timed_out": False, "rate_limited": False,
                    "cancelled": False, "partial": False, "truncated": False, "command_violation": False,
                }
                proc = {
                    "run_id": int_run_id, "invocation_sha256": dw._hash(inv), "task_sha256": int_task_hash,
                    "owner_identity": {"pid": owner["pid"], "creation_identity": owner["identity"]},
                    "containment": containment, "tree_empty": True,
                    "capture_complete": True, "capture_sha256": dw._digest(cap),
                }
                rdir = self.manager._directory(int_run_id)
                _publish(rdir / "result.json", res_raw)
                _publish(rdir / "capture.json", dw.canonical(cap))
                _publish(rdir / "process.receipt.json", dw.canonical(proc))
                _publish(rdir / "DONE", dw.canonical({
                    "run_id": int_run_id, "result_sha256": dw._hash(res_raw), "capture_sha256": dw._digest(cap),
                    "invocation_sha256": dw._hash(inv), "finished_at": timestamp(self.now),
                }))
                self.manager.record_exit(int_run_id, 0)
                col = service.collect(int_run_id)
                dlv = col["delivery"]
                sdir = rdir / "delivery" / int_run_id
                rec = json.loads((sdir / "delivery.receipt.json").read_bytes())
                acc_dir = self.root / f"acc-{attack}"
                shutil.copytree(sdir / "candidate", acc_dir)
                out_f, err_f = self.root / f"{attack}.out", self.root / f"{attack}.err"
                out_f.write_bytes(b"")
                err_f.write_bytes(b"")
                ev_p = self.root / f"ev-{attack}.json"
                ev_p.write_bytes(dw.canonical({
                    "run_id": int_run_id, "delivery_id": dlv["delivery_id"], "check_id": dlv["check_id"],
                    "task_sha256": int_task_hash, "result_sha256": rec["result_sha256"],
                    "delivery_receipt_sha256": dlv["receipt_sha256"], "reviewed_patch_sha256": rec["patch_sha256"],
                    "apply_base_source_sha256": rec["source_manifest_sha256"],
                    "applied_manifest_sha256": rec["candidate_manifest_sha256"],
                    "applied_modes_sha256": rec["candidate_modes_sha256"],
                    "confirmed": True, "acceptance_root": str(acc_dir),
                    "tests": [plan_list[0] | {"exit_code": 0, "stdout_sha256": sha256(b"").hexdigest(),
                                              "stderr_sha256": sha256(b"").hexdigest(),
                                              "stdout_path": str(out_f), "stderr_path": str(err_f)}],
                }))
                service.verify(int_run_id, ev_p)
                hist = service.history(dlv["delivery_id"])
                chk = next(e["payload"] for e in reversed(hist) if e["kind"] == "check_finished")
                ver = next(e["payload"] for e in reversed(hist) if e["kind"] == "verified")
                subj = joint_report.subject_from_review(
                    review_receipt, candidate_sha256=sealed_review.receipt_sha256,
                    task_sha256=proposal.task_sha256, source_sha256=pair.baseline,
                )
                subj_sha = joint_report.digest(subj)
                jp = {"smoke": joint_report.test_spec_sha256(plan_list[0])}
                jg = {"check": {"subject_sha256": subj_sha, "check_id": dlv["check_id"],
                                "check_receipt_sha256": chk["check_receipt_sha256"], "validity": "valid",
                                "core_checks": chk["core_checks"], "verdict": "READY", "category": None,
                                "finding_ids": []}, "override": None}
                ja = {"kind": "independent_acceptance", "frozen": True, "confirmed": True,
                      "verified_at": timestamp(self.now), "expires_at": timestamp(self.now + timedelta(minutes=30)),
                      "subject_sha256": subj_sha, "actual_manifest_sha256": subj["candidate_manifest_sha256"],
                      "actual_modes_sha256": subj["candidate_modes_sha256"], "gate_sha256": joint_report.digest(jg),
                      "plan_sha256": joint_report.digest(jp),
                      "verification_receipt_sha256": ver["verification_receipt_sha256"],
                      "tests": [{"test_id": "smoke", "spec_sha256": jp["smoke"], "status": "passed",
                                 "exit_code": 0, "stdout_sha256": sha256(b"").hexdigest(),
                                 "stderr_sha256": sha256(b"").hexdigest()}]}
                rep = joint_report.build_report(
                    subject=subj,
                    summary={"goal": "t", "controller": {"goal": "c", "changes": ["src/api.py"], "self_tests": []},
                             "worker": {"goal": "w", "changes": ["ui.py"], "self_tests": []},
                             "risks": [], "objections": [], "unknowns": []},
                    acceptance_plan=jp, gate=jg, acceptance=ja, reported_at=timestamp(self.now),
                )
                (rdir / "joint").mkdir(parents=True, exist_ok=True)
                _publish(rdir / "joint" / f"{rep['report_sha256']}.json", dw.canonical(rep))
                dec_p = self.root / f"dec-{attack}.json"
                dec_p.write_bytes(dw.canonical({
                    "operation_id": f"op-{attack}", "delivery_id": dlv["delivery_id"],
                    "decision": "accept_and_apply", "reason": "Try attack", "approved_via": "codex_prompt",
                    "decision_ref": f"final:{attack}",
                    "verification_receipt_sha256": ver["verification_receipt_sha256"],
                    "expires_at": ja["expires_at"],
                    "report_sha256": rep["report_sha256"],
                    "acceptance_sha256": rep["receipt"]["acceptance_sha256"],
                }))
                with self.assertRaises(LedgerError):
                    service.decide(int_run_id, dec_p, accepted=True)
                self.assertFalse((self.repo / "extra.py").exists())
                self.assertEqual((self.repo / "src/api.py").read_bytes(), b"api = 1\n")

    def test_redteam_delivery_rejection_gate_block_and_mutable_workspace_tamper(self):
        # Finding #1: rejected delivery, unverified delivery, and post-seal workspace tampering.
        pair, proposal, grant_id = self.prepare_and_propose(shared_visibility=True, approve=True)
        service = DeliveryService(self.manager)
        dispatch_joint_worker(
            self.manager, self.storage, grant_id=grant_id,
            task=self.task, edits={"ui.py": "ui = 2\n"},
        )
        (pair.controller.workspace / "src/api.py").write_bytes(b"api = 2\n")
        collected = service.collect(pair.worker.run_id)
        delivery = collected["delivery"]

        # Unverified DELIVERED run cannot seal_joint_review.
        with self.assertRaises(LedgerError):
            seal_joint_review(self.manager, self.storage, grant_id=grant_id,
                              archive_root=self.root / "unverified-archive")

        # Post-seal tampering with mutable worker workspace cannot leak into stage_joint_candidate.
        (pair.worker.workspace / "ui.py").write_bytes(b"TAMPERED AFTER SEAL\n")
        with stage_joint_candidate(self.manager, self.storage, grant_id=grant_id) as candidate:
            self.assertEqual((candidate.directory / "ui.py").read_bytes(), b"ui = 2\n")
            self.assertEqual((candidate.directory / "src/api.py").read_bytes(), b"api = 2\n")

        # Verify then REJECT delivery (state stays SUCCEEDED, acceptance_status becomes REJECTED, validity='discarded').
        sealed_worker_dir = self.manager.root / pair.worker.run_id / "delivery" / pair.worker.run_id
        worker_receipt = json.loads((sealed_worker_dir / "delivery.receipt.json").read_bytes())
        accept_copy = self.root / "reject-accept-copy"
        shutil.copytree(sealed_worker_dir / "candidate", accept_copy)
        ev_path = self.root / "reject-verify.json"
        ev_path.write_bytes(dw.canonical({
            "run_id": pair.worker.run_id, "delivery_id": delivery["delivery_id"],
            "check_id": delivery["check_id"], "task_sha256": proposal.task_sha256,
            "result_sha256": worker_receipt["result_sha256"],
            "delivery_receipt_sha256": delivery["receipt_sha256"],
            "reviewed_patch_sha256": worker_receipt["patch_sha256"],
            "apply_base_source_sha256": worker_receipt["source_manifest_sha256"],
            "applied_manifest_sha256": worker_receipt["candidate_manifest_sha256"],
            "applied_modes_sha256": worker_receipt["candidate_modes_sha256"],
            "confirmed": True, "acceptance_root": str(accept_copy), "tests": [],
        }))
        service.verify(pair.worker.run_id, ev_path)
        rej_path = self.root / "reject-decision.json"
        rej_path.write_bytes(dw.canonical({
            "operation_id": "reject-worker-1",
            "delivery_id": delivery["delivery_id"],
            "decision": "reject",
            "reason": "User rejected worker change",
            "approved_via": "codex_prompt",
            "decision_ref": "user:reject-1",
            "verification_receipt_sha256": None,
        }))
        service.decide(pair.worker.run_id, rej_path, accepted=False)
        self.assertEqual(self.ledger.get_run(pair.worker.run_id)["state"], "SUCCEEDED")
        self.assertEqual(self.ledger.get_run(pair.worker.run_id)["acceptance_status"], "REJECTED")

        rejected_status = inspect_joint_task(self.manager, self.storage, grant_id=grant_id)
        self.assertEqual(rejected_status.action, "blocked")
        self.assertFalse(rejected_status.can_stage)
        with self.assertRaises(LedgerError):
            with stage_joint_candidate(self.manager, self.storage, grant_id=grant_id):
                self.fail("Rejected delivery must never stage")
        with self.assertRaises(LedgerError):
            seal_joint_review(self.manager, self.storage, grant_id=grant_id,
                              archive_root=self.root / "rejected-archive")

    def test_redteam_dispatch_rejects_escaping_edit_paths(self):
        # Finding #3: absolute path, parent traversal, .git, and ADS must be blocked before launch.
        pair, _, grant_id = self.prepare_and_propose(approve=True)
        bad_paths = [
            str(self.repo / "ui.py"),
            "../source/ui.py",
            "../../outside.txt",
            ".git/config",
            "ui.py:extra",
        ]
        with self.forbid_worker_launch():
            for bad in bad_paths:
                with self.subTest(bad=bad), self.assertRaises(LedgerError):
                    dispatch_joint_worker(
                        self.manager, self.storage, grant_id=grant_id,
                        task=self.task, edits={bad: "overwritten\n"},
                    )
        self.assertEqual((self.repo / "ui.py").read_bytes(), b"ui = 1\n")
        self.assertIsNone(self.ledger.get_run(pair.worker.run_id))

    def test_redteam_default_visibility_baseline_drift_and_readonly_torn_read(self):
        # Findings #4 & #6: shared_visibility=False unstaged controller drift, pure read-only
        # observe_joint_worker, wrong manager.root rejection, and torn delivery read rejection.
        pair, _, grant_id = self.prepare_and_propose(shared_visibility=False, approve=True)
        service = DeliveryService(self.manager)
        dispatch_joint_worker(
            self.manager, self.storage, grant_id=grant_id,
            task=self.task, edits={"ui.py": "ui = 2\n"},
        )
        service.collect(pair.worker.run_id)

        # Wrong manager.root is rejected.
        other_manager = RunManager(self.ledger)
        other_manager.root = (self.root / "other-runs").resolve()
        with self.assertRaises(LedgerError) as ctx:
            observe_joint_worker(other_manager, grant_id=grant_id)
        self.assertEqual(ctx.exception.code, 10)

        # Pure read-only: observe_joint_worker and inspect_joint_task never open a writable connection.
        with patch("mah.db.connect", side_effect=AssertionError("opened writable connection")):
            obs_fresh = observe_joint_worker(self.manager, grant_id=grant_id)
            self.assertEqual(obs_fresh["integrity"]["source"], "unchanged")
            inspected = inspect_joint_task(self.manager, self.storage, grant_id=grant_id)
            self.assertEqual(inspected.baseline_state, "fresh")

        # Unstaged edit to controller file in source repo MUST mark BOTH inspect and observe stale.
        (self.repo / "src/api.py").write_bytes(b"unstaged controller edit\n")
        inspected_stale = inspect_joint_task(self.manager, self.storage, grant_id=grant_id)
        self.assertEqual(inspected_stale.baseline_state, "stale")
        self.assertFalse(inspected_stale.can_stage)
        obs_stale = observe_joint_worker(self.manager, grant_id=grant_id)
        self.assertEqual(obs_stale["integrity"]["source"], "changed")
        (self.repo / "src/api.py").write_bytes(self.original["src/api.py"])

        # Torn read: audit["delivery"] with mismatched seq/verified/check_id is rejected by observation().
        status = self.manager.status(pair.worker.run_id)
        delivery = service.journal.show(pair.worker.run_id)
        from mah.audit import audit_run
        audit = audit_run(self.ledger.database, pair.worker.run_id)
        for field, bad_val in (("seq", delivery["seq"] + 1), ("verified", True), ("check_id", "stale-check")):
            torn = dict(audit, delivery=dict(audit["delivery"], **{field: bad_val}))
            with self.subTest(field=field), self.assertRaises(LedgerError):
                joint_ledger.observation(status, observed_at=timestamp(self.now), audit=torn, delivery=delivery)

    def test_redteam_result_artifact_ads_and_relative_sealed_delivery_path(self):
        # Finding #7: ADS on result.json/delivery.receipt.json rejected; relative SealedDelivery path works on Windows.
        pair, proposal, grant_id = self.prepare_and_propose(shared_visibility=True, approve=True)
        service = DeliveryService(self.manager)
        dispatch_joint_worker(
            self.manager, self.storage, grant_id=grant_id,
            task=self.task, edits={"ui.py": "ui = 2\n"},
        )
        run_dir = self.manager._directory(pair.worker.run_id)
        if os.name == "nt":
            res_ads = Path(str(run_dir / "result.json") + ":hidden")
            res_ads.write_bytes(b"ads")
            try:
                bad = inspect_joint_task(self.manager, self.storage, grant_id=grant_id)
                self.assertEqual(bad.worker_state, "invalid_result")
                self.assertFalse(bad.can_stage)
            finally:
                res_ads.unlink()

        collected = service.collect(pair.worker.run_id)
        delivery = collected["delivery"]
        sealed_dir = run_dir / "delivery" / pair.worker.run_id
        if os.name == "nt":
            deliv_ads = Path(str(sealed_dir / "delivery.receipt.json") + ":hidden")
            deliv_ads.write_bytes(b"ads")
            try:
                obs = observe_joint_worker(self.manager, grant_id=grant_id)
                self.assertEqual(obs["integrity"]["archive"], "corrupt")
            finally:
                deliv_ads.unlink()

        # Relative Path on SealedDelivery must not raise an uncaught OSError in FindFirstStreamW on Windows.
        (pair.controller.workspace / "src/api.py").write_bytes(b"api = 2\n")
        rel_sealed_path = Path(os.path.relpath(sealed_dir, Path.cwd()))
        rel_sealed = SealedDelivery(pair.worker.run_id, rel_sealed_path, delivery["receipt_sha256"])
        with stage_joint_candidate(self.manager, self.storage, grant_id=grant_id) as candidate:
            sealed_review = candidate_review.seal_candidate(
                pair.controller, rel_sealed, candidate.directory,
                task_id=pair.task_id, task_sha256=proposal.task_sha256,
                archive_root=self.root / "rel-archive",
            )
        self.assertEqual(candidate_review.verify_candidate(sealed_review)["task_id"], pair.task_id)
