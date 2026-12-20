"""Process-tree containment and crash-recovery tests for the offline writer."""
from datetime import datetime, timedelta, timezone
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

from mah import collaboration, joint_service
from mah.collaboration import (
    dispatch_joint_worker,
    inspect_joint_task,
    prepare_pair,
    propose_joint_task,
    reconcile_joint_task,
)
from mah.db import transaction
from mah.delivery_protocol import runner as contained_runner
from mah.delivery_service import DeliveryService
from mah.ledger import GrantLedger, LedgerError
from mah.process_identity import probe_process
from mah.run_manager import RunManager


def _descendant_worker_script(marker_path, mode):
    return f"""
import json, os, pathlib, subprocess, sys, time

scenario = sys.argv[1]
payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
marker_path = pathlib.Path({str(marker_path)!r})
child_code = (
    "import os, pathlib, sys, time; "
    "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()), encoding='ascii'); "
    "time.sleep(60)"
)
spawn_options = (
    {{"creationflags": subprocess.DETACHED_PROCESS}}
    if os.name == "nt"
    else {{"start_new_session": True}}
)
subprocess.Popen(
    [sys.executable, "-I", "-B", "-c", child_code, str(marker_path)],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    **spawn_options,
)
deadline = time.monotonic() + 10
while not marker_path.is_file() or not marker_path.read_text(encoding="ascii").strip():
    if time.monotonic() >= deadline:
        raise SystemExit(92)
    time.sleep(0.01)
if {mode!r} == "timeout_after_spawn":
    time.sleep(60)
workspace = pathlib.Path(payload["workspace"]).resolve()
for rel, text in payload["edits"].items():
    target = workspace / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text.encode("utf-8"))
sys.stdout.buffer.write(json.dumps(payload["result"], ensure_ascii=False).encode("utf-8"))
"""


def _kill_pid_best_effort(pid):
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5,
            )
        else:
            import signal
            os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


class OfflineWriterContainmentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="writer-containment-")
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
        self.now = datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc)
        self.state = self.root / "state"
        self.state.mkdir()
        self.storage = self.root / "pairs"
        self.ledger = GrantLedger(self.state / "ledger.sqlite3", clock=lambda: self.now)
        self.manager = RunManager(self.ledger)
        self.task = "更新 ui.py 以配合新介面".encode("utf-8")
        self.expected_containment = "windows-job" if os.name == "nt" else "linux-subreaper"

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.repo, *args], timeout=20)

    def fresh_manager(self):
        state = self.root / ("state-" + uuid4().hex[:8])
        state.mkdir()
        ledger = GrantLedger(state / "ledger.sqlite3", clock=lambda: self.now)
        return ledger, RunManager(ledger)

    def prepare_approved(self, *, timeout_seconds=60, manager=None):
        target_manager = self.manager if manager is None else manager
        pair = prepare_pair(
            self.repo,
            self.storage,
            task_id="wc-" + uuid4().hex[:12],
            controller_files=["src/api.py"],
            worker_files=["ui.py"],
            shared=["contract.txt"],
            worker_runs_root=target_manager.root,
            shared_visibility=True,
        )
        proposal = propose_joint_task(
            target_manager,
            pair,
            task=self.task,
            timeout_seconds=timeout_seconds,
        )
        grant_id = target_manager.ledger.approve(proposal.card_id, proposal.card_sha256, via="codex_prompt")
        return pair, proposal, grant_id

    def event_details(self, run_id, state, *, manager=None):
        target_manager = self.manager if manager is None else manager
        with transaction(target_manager.database) as db:
            rows = db.execute(
                "SELECT detail_json FROM run_events WHERE run_id = ? AND to_state = ? ORDER BY id",
                (run_id, state),
            ).fetchall()
        return [json.loads(row[0]) for row in rows if row[0]]

    def read_evidence(self, run_id, name, *, manager=None):
        target_manager = self.manager if manager is None else manager
        return json.loads((target_manager._directory(run_id) / name).read_bytes())

    def assert_not_collectable(self, run_id, *, manager=None):
        target_manager = self.manager if manager is None else manager
        run_dir = target_manager._directory(run_id)
        self.assertFalse((run_dir / "DONE").exists())
        self.assertFalse((run_dir / "result.json").exists())
        receipt_path = run_dir / "process.receipt.json"
        if receipt_path.exists():
            self.assertNotIsInstance(json.loads(receipt_path.read_bytes()).get("tree_empty"), bool)
            self.fail("process.receipt.json must not be published when containment is unconfirmed")
        run = target_manager.ledger.get_run(run_id)
        self.assertNotIn(run["state"], ("COLLECTING", "DELIVERED", "SUCCEEDED"))
        with self.assertRaises(LedgerError):
            DeliveryService(target_manager).collect(run_id)

    def test_success_records_real_launcher_containment_and_release_stage(self):
        pair, _, grant_id = self.prepare_approved()
        spawned_argvs = []
        real_spawn = collaboration._spawn_offline_writer

        def record_spawn(argv, **options):
            spawned_argvs.append((list(argv), options))
            return real_spawn(argv, **options)

        with patch.object(collaboration, "_spawn_offline_writer", side_effect=record_spawn):
            status = dispatch_joint_worker(
                self.manager, self.storage, grant_id=grant_id,
                task=self.task, edits={"ui.py": "ui = 2\n"},
            )
        self.assertEqual(status.worker_state, "ready")
        self.assertEqual(len(spawned_argvs), 1)
        argv, options = spawned_argvs[0]
        self.assertIs(options["shell"], False)
        self.assertEqual(argv[:5], [sys.executable, "-I", "-B", "-S", str(contained_runner.LAUNCHER)])
        offset = 5
        run_dir = self.manager._directory(pair.worker.run_id)
        if sys.platform == "linux":
            self.assertEqual(argv[offset:offset + 2], ["--tree-empty-file", str(run_dir / "tree-empty")])
            offset += 2
            marker = run_dir / "tree-empty"
            self.assertTrue(marker.is_file() and not marker.is_symlink())
            self.assertEqual(marker.lstat().st_size, 0)
        self.assertEqual(argv[offset], "--prompt-file")

        running_events = self.event_details(pair.worker.run_id, "RUNNING")
        self.assertEqual(len(running_events), 2)
        waiting, released = running_events
        self.assertEqual(waiting["write_launch"], {"containment": self.expected_containment, "stage": "waiting"})
        self.assertEqual(released["write_launch"], {"containment": self.expected_containment, "stage": "release_pending"})
        self.assertEqual(released["process"], waiting["process"])
        self.assertNotEqual(waiting["process"]["pid"], os.getpid())

        receipt = self.read_evidence(pair.worker.run_id, "process.receipt.json")
        self.assertEqual(receipt["containment"], self.expected_containment)
        self.assertIs(receipt["tree_empty"], True)
        self.assertIs(receipt["capture_complete"], True)
        self.assertEqual(
            receipt["owner_identity"],
            {"pid": waiting["process"]["pid"], "creation_identity": waiting["process"]["identity"]},
        )

        collected = DeliveryService(self.manager).collect(pair.worker.run_id)
        self.assertEqual((collected["state"], collected["gate"]), ("DELIVERED", "ready"))

    def test_joint_integration_uses_contained_launcher_and_release_stages(self):
        check = ("from pathlib import Path; "
                 "assert Path('src/api.py').read_bytes() == b'api = 2\\n' "
                 "and Path('ui.py').read_bytes() == b'ui = 2\\n'")
        prepared = joint_service.prepare(
            self.manager, self.storage, self.repo,
            task_id="ji-" + uuid4().hex[:12],
            task=self.task,
            controller_files=["src/api.py"],
            worker_files=["ui.py"],
            shared=["contract.txt"],
            acceptance_plan=[{"test_id": "smoke", "argv": [sys.executable, "-I", "-B", "-c", check]}],
        )
        tid = prepared["task_id"]
        self.ledger.approve(prepared["card_id"], prepared["card_sha256"], via="codex_prompt")
        self.now += timedelta(seconds=1)
        joint_service.dispatch_worker(self.manager, self.storage, tid, task=self.task, edits={"ui.py": "ui = 2\n"})
        (Path(prepared["controller_workspace"]) / "src/api.py").write_bytes(b"api = 2\n")
        self.now += timedelta(seconds=1)
        joint_service.accept_worker(self.manager, self.storage, tid)
        self.now += timedelta(seconds=1)
        integrated = joint_service.integrate(self.manager, self.storage, tid)
        self.assertEqual((integrated["state"], integrated["gate"]), ("DELIVERED", "ready"))

        run_id = integrated["run_id"]
        running_events = self.event_details(run_id, "RUNNING")
        self.assertEqual([e["write_launch"]["stage"] for e in running_events], ["waiting", "release_pending"])
        self.assertEqual(running_events[-1]["write_launch"]["containment"], self.expected_containment)
        receipt = self.read_evidence(run_id, "process.receipt.json")
        self.assertEqual(receipt["containment"], self.expected_containment)
        self.assertIs(receipt["tree_empty"], True)
        self.assertNotEqual(receipt["owner_identity"]["pid"], os.getpid())

    def test_lingering_descendant_is_terminated_before_receipt_is_written(self):
        pair, _, grant_id = self.prepare_approved()
        marker = self.root / "descendant-exit.pid"
        observed_before_receipt = {}
        real_publish = collaboration._publish

        def check_before_receipt(path, content):
            if path.name == "process.receipt.json":
                self.assertTrue(marker.is_file(), "Descendant did not start")
                child_pid = int(marker.read_text(encoding="ascii").strip())
                observed_before_receipt["pid"] = child_pid
                observed_before_receipt["status"] = probe_process(child_pid)[0]
            return real_publish(path, content)

        def cleanup_child():
            if marker.is_file():
                text = marker.read_text(encoding="ascii").strip()
                if text.isdigit():
                    _kill_pid_best_effort(int(text))

        self.addCleanup(cleanup_child)
        worker_script = _descendant_worker_script(marker, "exit_after_spawn")
        with (patch.object(collaboration, "_OFFLINE_JOINT_WORKER", worker_script),
              patch.object(collaboration, "_publish", side_effect=check_before_receipt)):
            status = dispatch_joint_worker(
                self.manager, self.storage, grant_id=grant_id,
                task=self.task,
                edits={"ui.py": "ui = 2\n"},
            )
        self.assertEqual(status.worker_state, "ready")
        self.assertIn("pid", observed_before_receipt)
        self.assertNotEqual(observed_before_receipt["status"], "alive")
        receipt = self.read_evidence(pair.worker.run_id, "process.receipt.json")
        self.assertEqual(receipt["containment"], self.expected_containment)
        self.assertIs(receipt["tree_empty"], True)
        collected = DeliveryService(self.manager).collect(pair.worker.run_id)
        self.assertEqual((collected["state"], collected["gate"]), ("DELIVERED", "ready"))

    def test_timeout_terminates_descendant_tree_and_writes_timeout_receipt(self):
        pair, _, grant_id = self.prepare_approved(timeout_seconds=2)
        marker = self.root / "descendant-timeout.pid"
        observed_before_receipt = {}
        real_publish = collaboration._publish

        def check_before_receipt(path, content):
            if path.name == "process.receipt.json":
                self.assertTrue(marker.is_file(), "Descendant did not start before timeout")
                child_pid = int(marker.read_text(encoding="ascii").strip())
                observed_before_receipt["pid"] = child_pid
                observed_before_receipt["status"] = probe_process(child_pid)[0]
            return real_publish(path, content)

        def cleanup_child():
            if marker.is_file():
                text = marker.read_text(encoding="ascii").strip()
                if text.isdigit():
                    _kill_pid_best_effort(int(text))

        self.addCleanup(cleanup_child)
        worker_script = _descendant_worker_script(marker, "timeout_after_spawn")
        with (patch.object(collaboration, "_OFFLINE_JOINT_WORKER", worker_script),
              patch.object(collaboration, "_publish", side_effect=check_before_receipt)):
            status = dispatch_joint_worker(
                self.manager, self.storage, grant_id=grant_id,
                task=self.task,
                edits={"ui.py": "ui = 2\n"},
                scenario="success",
            )
        self.assertEqual(status.worker_run["state"], "TIMED_OUT")
        self.assertEqual(status.action, "stop_and_inspect")
        self.assertFalse(status.can_stage)
        self.assertIn("pid", observed_before_receipt)
        self.assertNotEqual(observed_before_receipt["status"], "alive")

        run_dir = self.manager._directory(pair.worker.run_id)
        self.assertFalse((run_dir / "DONE").exists())
        self.assertFalse((run_dir / "result.json").exists())
        capture = self.read_evidence(pair.worker.run_id, "capture.json")
        self.assertEqual(capture["termination"], "timeout")
        self.assertIs(capture["timed_out"], True)
        self.assertIs(capture["capture_complete"], False)
        receipt = self.read_evidence(pair.worker.run_id, "process.receipt.json")
        self.assertEqual(receipt["containment"], self.expected_containment)
        self.assertIs(receipt["tree_empty"], True)
        self.assertIs(receipt["capture_complete"], False)

        closed = reconcile_joint_task(
            self.manager, self.storage, grant_id=grant_id,
            action="mark_failed", reason="timeout_closed",
        )
        self.assertEqual(closed.worker_run["state"], "FAILED")

    def test_existing_offline_scenarios_keep_expected_run_states(self):
        cases = (
            ("interrupted", "SUBMISSION_UNKNOWN", None),
            ("failed", "FAILED", "worker_exited_nonzero"),
            ("invalid_result", "FAILED", "schema_invalid"),
            ("timeout", "TIMED_OUT", None),
            ("no_change", "COLLECTING", "process_exited"),
            ("wrong_changed_files", "COLLECTING", "process_exited"),
            ("command_violation", "COLLECTING", "process_exited"),
            ("partial_status", "COLLECTING", "process_exited"),
        )
        for scenario, expected_state, expected_reason in cases:
            with self.subTest(scenario=scenario):
                pair, _, grant_id = self.prepare_approved()
                status = dispatch_joint_worker(
                    self.manager, self.storage, grant_id=grant_id,
                    task=self.task, edits={"ui.py": "ui = 2\n"}, scenario=scenario,
                )
                self.assertEqual(status.worker_run["state"], expected_state)
                if expected_reason is not None:
                    self.assertEqual(status.worker_run["state_reason"], expected_reason)
                running = self.event_details(pair.worker.run_id, "RUNNING")
                self.assertEqual([e["write_launch"]["stage"] for e in running], ["waiting", "release_pending"])
                self.assertEqual(running[-1]["write_launch"]["containment"], self.expected_containment)
                if scenario in ("interrupted", "timeout", "no_change", "wrong_changed_files",
                                "command_violation", "partial_status"):
                    closed = reconcile_joint_task(
                        self.manager, self.storage, grant_id=grant_id,
                        action="mark_failed", reason=f"{scenario}_cleanup",
                    )
                    self.assertEqual(closed.worker_run["state"], "FAILED")

    def test_unconfirmed_cleanup_never_writes_receipt_or_done_and_blocks_collect(self):
        pair, _, grant_id = self.prepare_approved()
        real_stop = contained_runner._stop

        def stop_without_confirmation(process, job):
            real_stop(process, job)
            raise contained_runner.ProtocolError("injected unconfirmed cleanup")

        with (patch.object(contained_runner, "_stop", side_effect=stop_without_confirmation),
              self.assertRaises(LedgerError) as raised):
            dispatch_joint_worker(
                self.manager, self.storage, grant_id=grant_id,
                task=self.task, edits={"ui.py": "ui = 2\n"},
            )
        self.assertEqual(raised.exception.code, 21)
        self.assertEqual(self.ledger.get_run(pair.worker.run_id)["state"], "SUBMISSION_UNKNOWN")
        self.assert_not_collectable(pair.worker.run_id)
        inspected = inspect_joint_task(self.manager, self.storage, grant_id=grant_id)
        self.assertEqual(inspected.action, "stop_and_inspect")
        self.assertEqual(inspected.worker_state, "uncertain")
        self.assertFalse(inspected.can_stage)
        unknown_events = self.event_details(pair.worker.run_id, "SUBMISSION_UNKNOWN")
        self.assertFalse(any(event.get("tree_empty") is True for event in unknown_events))
        if os.name == "nt":
            with self.assertRaisesRegex(LedgerError, "整棵程序樹"):
                DeliveryService(self.manager).resolve(pair.worker.run_id, action="mark_failed", reason="未確認")

    @unittest.skipUnless(os.name == "nt", "Windows Job containment failure checks")
    def test_windows_job_assign_and_stop_failures_stop_without_fake_evidence(self):
        pair1, _, grant1 = self.prepare_approved()
        with (patch.object(contained_runner.process_scope.WindowsJob, "assign", side_effect=OSError("assign denied")),
              self.assertRaises(LedgerError) as raised1):
            dispatch_joint_worker(
                self.manager, self.storage, grant_id=grant1,
                task=self.task, edits={"ui.py": "ui = 2\n"},
            )
        self.assertEqual(raised1.exception.code, 21)
        self.assertEqual(self.ledger.get_run(pair1.worker.run_id)["state"], "SUBMISSION_UNKNOWN")
        self.assertEqual(self.event_details(pair1.worker.run_id, "RUNNING"), [])
        self.assertEqual((pair1.worker.workspace / "ui.py").read_bytes(), b"ui = 1\n")
        self.assert_not_collectable(pair1.worker.run_id)

        ledger2, manager2 = self.fresh_manager()
        pair2, _, grant2 = self.prepare_approved(manager=manager2)
        real_stop = contained_runner.process_scope.WindowsJob.stop

        def stop_timeout(job_self):
            real_stop(job_self)
            raise TimeoutError("Windows job did not empty")

        with (patch.object(contained_runner.process_scope.WindowsJob, "stop", autospec=True, side_effect=stop_timeout),
              self.assertRaises(LedgerError) as raised2):
            dispatch_joint_worker(
                manager2, self.storage, grant_id=grant2,
                task=self.task, edits={"ui.py": "ui = 2\n"},
            )
        self.assertEqual(raised2.exception.code, 21)
        self.assertEqual(ledger2.get_run(pair2.worker.run_id)["state"], "SUBMISSION_UNKNOWN")
        self.assert_not_collectable(pair2.worker.run_id, manager=manager2)

    @unittest.skipUnless(sys.platform == "linux", "Linux subreaper tree-empty marker checks")
    def test_linux_missing_or_preexisting_tree_empty_marker_blocks_collection(self):
        pair1, _, grant1 = self.prepare_approved()
        with (patch.object(collaboration, "_write_tree_is_empty", return_value=False),
              self.assertRaises(LedgerError) as raised1):
            dispatch_joint_worker(
                self.manager, self.storage, grant_id=grant1,
                task=self.task, edits={"ui.py": "ui = 2\n"},
            )
        self.assertEqual(raised1.exception.code, 21)
        self.assertEqual(self.ledger.get_run(pair1.worker.run_id)["state"], "SUBMISSION_UNKNOWN")
        self.assert_not_collectable(pair1.worker.run_id)

        ledger2, manager2 = self.fresh_manager()
        pair2, _, grant2 = self.prepare_approved(manager=manager2)
        run_dir = manager2._directory(pair2.worker.run_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "tree-empty").touch()
        with self.assertRaises(LedgerError) as raised2:
            dispatch_joint_worker(
                manager2, self.storage, grant_id=grant2,
                task=self.task, edits={"ui.py": "ui = 2\n"},
            )
        self.assertEqual(raised2.exception.code, 21)
        self.assertEqual(ledger2.get_run(pair2.worker.run_id)["state"], "SUBMISSION_UNKNOWN")
        self.assertEqual(self.event_details(pair2.worker.run_id, "RUNNING", manager=manager2), [])
        self.assertEqual((pair2.worker.workspace / "ui.py").read_bytes(), b"ui = 1\n")
        self.assert_not_collectable(pair2.worker.run_id, manager=manager2)

    def test_unsupported_platform_is_refused_without_spawning(self):
        pair, _, grant_id = self.prepare_approved()
        with (patch.object(collaboration.sys, "platform", "darwin"),
              patch.object(collaboration, "_spawn_offline_writer", side_effect=AssertionError("should not spawn")),
              self.assertRaises(LedgerError) as raised):
            dispatch_joint_worker(
                self.manager, self.storage, grant_id=grant_id,
                task=self.task, edits={"ui.py": "ui = 2\n"},
            )
        self.assertEqual(raised.exception.code, 17)
        self.assertEqual(self.ledger.get_run(pair.worker.run_id)["state"], "SUBMISSION_UNKNOWN")
        self.assert_not_collectable(pair.worker.run_id)

    def test_controller_crash_before_mark_running_and_before_release_matches_claude_recovery(self):
        # 1. Controller disappears between spawn and mark_running: Run stays LAUNCHING and cannot mark_failed.
        pair1, _, grant1 = self.prepare_approved()
        with (patch.object(self.manager, "mark_running", side_effect=BaseException("controller gone")),
              self.assertRaises(BaseException)):
            dispatch_joint_worker(
                self.manager, self.storage, grant_id=grant1,
                task=self.task, edits={"ui.py": "ui = 2\n"},
            )
        self.assertEqual(self.ledger.get_run(pair1.worker.run_id)["state"], "LAUNCHING")
        self.assertEqual(self.event_details(pair1.worker.run_id, "RUNNING"), [])
        self.assertEqual((pair1.worker.workspace / "ui.py").read_bytes(), b"ui = 1\n")
        with (patch.object(self.manager, "process_probe", return_value=("gone", None)),
              self.assertRaisesRegex(LedgerError, "主控程序消失") as denied):
            DeliveryService(self.manager).resolve(pair1.worker.run_id, action="mark_failed", reason="中斷")
        self.assertEqual(denied.exception.code, 20)

        # 2. Failure before mark_write_releasing: stage is 'waiting', worker never started,
        # recovery requires launcher gone and then closes cleanly.
        ledger2, manager2 = self.fresh_manager()
        pair2, _, grant2 = self.prepare_approved(manager=manager2)
        with (patch.object(manager2, "mark_write_releasing",
                           side_effect=contained_runner.ProtocolError("stopped before release")),
              self.assertRaises(LedgerError) as raised):
            dispatch_joint_worker(
                manager2, self.storage, grant_id=grant2,
                task=self.task, edits={"ui.py": "ui = 2\n"},
            )
        self.assertEqual(raised.exception.code, 21)
        self.assertEqual(ledger2.get_run(pair2.worker.run_id)["state"], "SUBMISSION_UNKNOWN")
        self.assertEqual((pair2.worker.workspace / "ui.py").read_bytes(), b"ui = 1\n")
        waiting_events = self.event_details(pair2.worker.run_id, "RUNNING", manager=manager2)
        self.assertEqual(len(waiting_events), 1)
        self.assertEqual(waiting_events[0]["write_launch"]["stage"], "waiting")
        for bad_probe in (("alive", "reused"), ("unknown", None)):
            with (patch.object(manager2, "process_probe", return_value=bad_probe),
                  self.assertRaisesRegex(LedgerError, "無法確認已結束")):
                DeliveryService(manager2).resolve(pair2.worker.run_id, action="mark_failed", reason="中斷")
        closed = DeliveryService(manager2).resolve(pair2.worker.run_id, action="mark_failed", reason="中斷")
        self.assertEqual(closed["state"], "FAILED")

    def test_controller_disappears_after_release_matches_claude_recovery_judgment(self):
        pair, _, grant_id = self.prepare_approved()
        run_id = pair.worker.run_id
        run_dir = self.manager._directory(run_id)
        marker = self.root / "crash-after-release.pid"
        worker_script = _descendant_worker_script(marker, "timeout_after_spawn")

        def crash_while_running(_duration):
            deadline = monotonic() + 10
            while not marker.is_file() or not marker.read_text(encoding="ascii").strip():
                if monotonic() >= deadline:
                    self.fail("Worker did not start after release")
                sleep(0.01)
            raise BaseException("simulated controller disappearance after release")

        def cleanup_child():
            if marker.is_file():
                text = marker.read_text(encoding="ascii").strip()
                if text.isdigit():
                    _kill_pid_best_effort(int(text))

        self.addCleanup(cleanup_child)
        with (patch.object(collaboration, "_OFFLINE_JOINT_WORKER", worker_script),
              patch.object(collaboration, "sleep", side_effect=crash_while_running),
              self.assertRaises(BaseException)):
            dispatch_joint_worker(
                self.manager, self.storage, grant_id=grant_id,
                task=self.task, edits={"ui.py": "ui = 2\n"},
            )

        self.assertEqual(self.ledger.get_run(run_id)["state"], "RUNNING")
        self.assert_not_collectable(run_id)
        running_events = self.event_details(run_id, "RUNNING")
        self.assertEqual([e["write_launch"]["stage"] for e in running_events], ["waiting", "release_pending"])
        launcher_pid = running_events[-1]["process"]["pid"]
        self.assertEqual(probe_process(launcher_pid)[0], "gone")
        child_pid = int(marker.read_text(encoding="ascii").strip())
        self.assertNotEqual(probe_process(child_pid)[0], "alive")

        # Even after reconciling RUNNING -> SUBMISSION_UNKNOWN, tree_empty was never confirmed.
        reconciled = reconcile_joint_task(self.manager, self.storage, grant_id=grant_id)
        self.assertEqual(reconciled.worker_run["state"], "SUBMISSION_UNKNOWN")

        # A sealed delivery marker always blocks mark_failed.
        sealed = run_dir / ".pending" / ("delivery-" + run_id) / "SEALED"
        sealed.parent.mkdir(parents=True)
        sealed.touch()
        with self.assertRaisesRegex(LedgerError, "已有封存交付"):
            DeliveryService(self.manager).resolve(run_id, action="mark_failed", reason="主控當機")
        sealed.unlink()

        if sys.platform == "linux":
            tree_marker = run_dir / "tree-empty"
            self.assertTrue(tree_marker.is_file() and not tree_marker.is_symlink())
            saved = tree_marker.rename(run_dir / "tree-empty.saved")
            with self.assertRaisesRegex(LedgerError, "整棵程序樹") as denied:
                DeliveryService(self.manager).resolve(run_id, action="mark_failed", reason="主控當機")
            self.assertEqual(denied.exception.code, 20)
            saved.rename(tree_marker)
            report = DeliveryService(self.manager).resolve(run_id, action="mark_failed", reason="主控當機")
        else:
            owner_pid = self.event_details(run_id, "LAUNCHING")[0]["process"]["pid"]
            self.assertEqual(owner_pid, os.getpid())
            with self.assertRaisesRegex(LedgerError, "整棵程序樹") as denied:
                DeliveryService(self.manager).resolve(run_id, action="mark_failed", reason="主控當機")
            self.assertEqual(denied.exception.code, 20)
            with patch.object(
                self.manager,
                "process_probe",
                side_effect=lambda pid: ("alive", "reused-owner") if pid == owner_pid else probe_process(pid),
            ):
                with self.assertRaisesRegex(LedgerError, "整棵程序樹"):
                    DeliveryService(self.manager).resolve(run_id, action="mark_failed", reason="主控當機")
            with patch.object(
                self.manager,
                "process_probe",
                side_effect=lambda pid: ("gone", None) if pid == owner_pid else probe_process(pid),
            ):
                report = DeliveryService(self.manager).resolve(run_id, action="mark_failed", reason="主控當機")

        self.assertEqual((report["state"], report["state_reason"], report["delivery"]), ("FAILED", "主控當機", None))
        self.assertFalse((run_dir / "DONE").exists())


if __name__ == "__main__":
    unittest.main()
