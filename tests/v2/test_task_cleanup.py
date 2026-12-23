"""Whole-task retention using local fixtures, real journals and offline writers."""
from contextlib import closing
from datetime import datetime, timedelta
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import DEFAULT, patch

from mah import collaboration, isolated_staging, joint_service, safe_apply, task_cleanup, team_dev_tests
from mah.audit import audit_run, format_audit
from mah.cleanup import cleanup, read_only_manager
from mah.config import load_config
from mah.db import connect_read_only, transaction
from mah.ledger import digest, dump, timestamp
from mah.run_manager import RunManager
from mah.team_discussion import TeamDiscussion
import test_joint_service
from test_team_handoff_protection import transfer
from test_team_service import TeamCase


def files(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


class TeamCleanup(TeamCase):
    def clean(self, apply=True, at=None):
        instant = at or self.ledger.clock() + timedelta(days=60)
        with patch.object(self.ledger, "clock", return_value=instant):
            return cleanup(self.manager, load_config(self.config), apply=apply)

    def task_entry(self, **kwargs):
        return next(t for t in self.clean(**kwargs)["tasks"] if t["task_id"] == "sample")

    def integrated(self, plan=None):
        self.start(plan)
        (self.controller / "main.txt").write_bytes(b"new\n")
        self.first = self.round(1, "worker-1", {"one.txt": "one\n"})["run_id"]
        self.round(1, "worker-2", {"two.txt": "two\n"})
        self.rid = self.call("integrate")["run_id"]

    def reported(self):
        self.call("accept")
        self.report = self.call("report")
        self.decision = ("--decision-ref", "final:yes", "--reason", "reviewed",
                         "--report-sha256", self.report["report_sha256"])

    def test_boundary_preview_decision_replays_and_discussion(self):
        self.integrated()
        self.reported()
        self.assertEqual(self.task_entry()["reason"], "awaiting_acceptance_or_decision")
        self.call("apply", *self.decision)
        board = TeamDiscussion(self.manager.database, "sample", self.prepared["card_sha256"])
        original = board.audit()
        self.assertTrue(original.records)
        with closing(connect_read_only(self.manager.database)) as db:
            end = datetime.fromisoformat(db.execute("SELECT max(ts) FROM run_events").fetchone()[0])
        state = self.manager.database.parent
        before, project = files(state), files(self.repo)
        for day in (29, 30):
            self.assertEqual(self.task_entry(at=end + timedelta(days=day))["reason"], "not_expired")
        instant = end + timedelta(days=30, microseconds=1)
        preview = self.clean(False, instant)
        self.assertEqual(preview["tasks"][0]["action"], "delete", preview)
        self.assertEqual(files(state), before)
        after = self.clean(True, instant)
        self.assertEqual(after["summary"], preview["summary"], after)
        self.assertEqual(after["summary"]["runs"], 3)
        self.assertEqual(len(before) - len(files(state)), preview["tasks"][0]["files"])
        self.assertFalse(self.controller.exists())
        self.assertFalse((state / "safe-apply" / self.rid).exists())
        self.assertEqual(self.clean()["tasks"], [])
        self.assertEqual(self.call("status")["decision"]["decision_ref"], "final:yes")
        self.assertEqual(self.call("report")["text"], self.report["text"])
        self.assertEqual(self.manager.status(self.first)["cleanup"], "cleaned")
        self.assertIn("已清理", format_audit(audit_run(self.manager.database, self.rid)))
        for action, args in (("apply", self.decision), ("reject", self.decision), ("integrate", ()),
                             ("accept-worker", ("--run-id", self.first)), ("accept", ())):
            self.assertIn("已清理", self.call(action, *args, code=10)["error"])
        self.assertIn("已清理", self.dispatch(1, "worker-1", {}, code=10)["error"])
        retained = board.audit()
        self.assertEqual((retained.head, retained.records), (original.head, original.records))
        self.assertTrue(retained.cleaned_refs)
        self.assertFalse(retained.missing_refs)
        self.assertEqual(files(self.repo), project)
        self.assertFalse(any(self.manager.root.iterdir()))

    def test_handoff_rejection_and_interrupted_delete(self):
        self.integrated()
        transfer(self)
        self.reported()
        self.call("reject", *self.decision)
        original = task_cleanup.remove_tree

        def stop(root, tree):
            original(root, tree)
            raise KeyboardInterrupt

        with patch.object(task_cleanup, "remove_tree", stop), self.assertRaises(KeyboardInterrupt):
            self.clean()
        self.assertEqual(self.call("status")["cleanup"], "pending")
        self.assertEqual(self.call("report")["text"], self.report["text"])
        with patch.object(Path, "unlink", side_effect=PermissionError("locked")):
            self.assertIn("locked", self.task_entry()["delete_error"])
        self.assertEqual(self.task_entry()["action"], "deleted")
        self.assertEqual(self.call("status")["stage"], "rejected")
        self.assertEqual(self.call("report")["text"], self.report["text"])

    def test_unknown_nested_files_and_disposable_workspace(self):
        self.integrated()
        self.reported()
        self.call("reject", *self.decision)
        run = self.manager.root / self.rid
        task = self.controller.parent.parent
        logs = next((task / "pair-sample" / "acceptance").glob("*/logs"))
        for folder in (run / "joint", run / "checks", logs, run / "delivery", run / "verification",
                       run / "snapshot", run / "collector"):
            with self.subTest(folder=folder):
                folder.mkdir(exist_ok=True)
                note = folder / "personal-note.txt"
                note.write_text("foreign")
                for apply in (False, True):
                    entry = self.task_entry(apply=apply)
                    self.assertEqual(entry["action"], "keep", entry)
                    self.assertIn(note.relative_to(run if run in note.parents else task).as_posix(), entry["reason"])
                    self.assertTrue(self.controller.exists())
                    self.assertTrue(note.exists())
                note.unlink()
        before = self.task_entry(apply=False)
        self.assertEqual(before["action"], "delete", before)
        workspace = Path(self.manager.status(self.first)["workspace_path"])
        (workspace / "generated.tmp").write_bytes(b"extra")
        preview = self.task_entry(apply=False)
        self.assertEqual(preview["snapshot_extra_files"], before["snapshot_extra_files"] + 1)
        self.assertEqual(self.task_entry()["action"], "deleted")

    def test_failed_acceptance(self):
        flag = self.root / "stop"
        check = f"from pathlib import Path; assert not Path({str(flag)!r}).exists()"
        self.integrated([dict(test_id="smoke", argv=[sys.executable, "-I", "-B", "-c", check])])
        flag.touch()
        self.call("accept", code=30)
        entry = self.task_entry()
        self.assertEqual(entry["action"], "deleted", entry)
        self.assertEqual(entry["stage"], "acceptance_failed")

    def test_interrupted_write_then_rollback(self):
        self.integrated()
        self.reported()
        with (patch.object(safe_apply, "_install", wraps=safe_apply._install, side_effect=[DEFAULT, KeyboardInterrupt]),
              patch.object(safe_apply, "_rollback", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt)):
            self.call("apply", *self.decision)
        self.assertEqual(self.task_entry()["reason"], "writeback_pending")
        self.assertEqual(self.call("recover")["stage"], "rolled_back")
        entry = self.task_entry()
        self.assertEqual(entry["action"], "deleted", entry)
        self.assertEqual(entry["stage"], "rolled_back")

    def test_failed_round_and_process_guards(self):
        self.start()
        writer = collaboration._run_offline_writer

        def fail(*args, **kwargs):
            return writer(*args, **(kwargs | dict(scenario="failed")))

        with patch.object(collaboration, "_run_offline_writer", fail):
            self.dispatch(1, "worker-1", {}, code=30)
        rid = self.call("status")["runs"][0]["run_id"]
        for state in ("RUNNING", "SUBMISSION_UNKNOWN", "TIMED_OUT", "unexpected"):
            with transaction(self.manager.database) as db:
                db.execute("UPDATE runs SET state=?", (state,))
            self.assertEqual(self.task_entry()["reason"], "run_not_finished")
        now = timestamp(self.ledger.clock())
        with transaction(self.manager.database) as db:
            db.execute("UPDATE runs SET state='FAILED'")
            team_dev_tests.initialize(db)
            db.execute("INSERT INTO team_dev_containers VALUES (?,?,?,?,?,?,?,?,?,NULL)",
                       ("container", rid, "test", "a", "b", "image", "lead", 0, now))
            fields = (rid, "test", "a", "b", "image", "container", "lead", 0, now, dump({"output_tail": "detail"}))
            db.execute("INSERT INTO team_dev_results VALUES (?,?,?,?,?,?,?,?,?,?,?)", (*fields, digest(dump(fields))))
        self.assertEqual(self.task_entry()["reason"], "container_removal_unconfirmed")
        with transaction(self.manager.database) as db:
            db.execute("UPDATE team_dev_containers SET removed_at=?", (now,))
        entry = self.task_entry()
        self.assertEqual(entry["action"], "deleted", entry)
        self.assertEqual(entry["stage"], "round_failed")
        with closing(connect_read_only(self.manager.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM team_dev_results").fetchone()[0], 0)

    def test_expiry_proposal_and_superseded_next_to_active_task(self):
        self.start()
        old = self.controller
        self.assertEqual(self.task_entry(at=self.ledger.clock())["reason"], "task_in_progress")
        self.assertEqual(self.task_entry(apply=False)["stage"], "expired")
        self.common[1] = "next"
        next_card = self.prepare()
        self.assertEqual(self.clean(False)["tasks"][0]["action"], "keep")
        self.cli("grant", "approve", next_card["card_id"], "--sha", next_card["card_sha256"], "--via", "codex_prompt")
        release = RunManager.mark_write_releasing
        observed = []

        def during_run(manager, rid, owner):
            release(manager, rid, owner)
            self.assertEqual(manager.ledger.get_run(rid)["state"], "RUNNING")
            observed.append(self.clean())

        with patch.object(RunManager, "mark_write_releasing", during_run):
            self.round(1, "worker-1", {"one.txt": "working"})
        result, = observed
        self.assertEqual(result["tasks"][0]["reason"], "run_not_finished", result)
        self.assertEqual(result["tasks"][1]["stage"], "superseded", result)
        self.assertFalse(old.exists())
        self.assertTrue(Path(next_card["controller_workspace"]).is_dir())
        self.assertEqual(self.clean()["tasks"][0]["action"], "deleted")

    def test_message_summary_survives_without_temporary_text(self):
        self.start()
        self.call("status")
        self.publish(dict(kind="message", parent="sample:1", summary="brief", detail="temporary detail"), "message")
        self.ledger.close(self.call("status")["grant_id"])
        self.assertEqual(self.task_entry()["action"], "deleted")
        messages = self.call("status")["discussion"]["messages"]
        self.assertEqual(messages[-1]["summary"], "brief")
        self.assertNotIn("temporary detail", str(messages))
        with closing(connect_read_only(self.manager.database)) as db:
            self.assertFalse(db.execute("SELECT 1 FROM team_discussion_payloads").fetchone())

    def test_proposed_card_requires_rejection_and_new_window(self):
        proposal = self.prepare()
        config = load_config(self.config)
        self.manager = read_only_manager(config)
        self.ledger = self.manager.ledger
        self.assertEqual(self.task_entry()["reason"], "approval_pending_or_end_unknown")
        self.cli("card", "reject", proposal["card_id"])
        self.assertEqual(self.task_entry(at=self.ledger.clock())["reason"], "not_expired")
        self.assertEqual(self.task_entry()["action"], "deleted")
        self.assertEqual(self.call("status")["card_status"], "REJECTED")

    def test_closed_foreign_and_linked_copy(self):
        self.start()
        self.ledger.close(self.call("status")["grant_id"])
        self.assertEqual(self.task_entry(apply=False)["stage"], "closed")
        marker = self.controller.parent.parent / "foreign"
        marker.write_bytes(b"keep")
        self.assertEqual(self.task_entry()["action"], "keep")
        marker.unlink()
        link = self.controller / "extra.txt"
        os.link(self.repo / "main.txt", link)
        self.assertEqual(self.task_entry()["action"], "keep")
        link.unlink()
        moved = self.controller.with_name("old")
        self.controller.rename(moved)
        try:
            if os.name == "nt":
                subprocess.run(["cmd", "/c", "mklink", "/J", self.controller, self.repo], check=True,
                               capture_output=True)
            else:
                self.controller.symlink_to(self.repo, target_is_directory=True)
            before = files(self.repo)
            self.assertEqual(self.task_entry()["action"], "keep")
            self.assertEqual(files(self.repo), before)
        finally:
            if os.name == "nt":
                self.controller.rmdir()
            else:
                self.controller.unlink()
            moved.rename(self.controller)
        self.assertEqual(self.task_entry()["action"], "deleted")


class JointCleanup(unittest.TestCase):
    def test_single_worker_apply(self):
        fixture = test_joint_service.JointServiceTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        manager = fixture.manager
        fixture.storage = manager.database.parent / "joint"
        prepared = fixture.prepare(task_id="single")
        _, report = fixture.run_to_report(prepared)
        joint_service.apply(manager, fixture.storage, "single", decision_ref="final:apply", reason="reviewed",
                            report_sha256=report["report_sha256"])
        config = fixture.root / "fixture.toml"
        config.write_text('[paths]\nstate_dir="state"\nworktree_root="worktrees"\n')
        fixture.now += timedelta(days=60)
        result = cleanup(manager, load_config(config), apply=True)
        self.assertEqual(result["tasks"][0]["action"], "deleted", result)
        self.assertEqual(joint_service.status(manager, fixture.storage, "single")["cleanup"], "cleaned")
        self.assertFalse(Path(prepared["controller_workspace"]).exists())


class StagingCleanup(unittest.TestCase):
    def test_hard_exit_and_concurrent_lease(self):
        with TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            script = """from mah.isolated_staging import staging
from pathlib import Path
import os,sys
with staging(Path(sys.argv[1])) as root:
    (root/'work').mkdir()
    (root/'work'/'copy').write_bytes(b'input')
    os._exit(7)
"""
            with isolated_staging.staging(parent) as active:
                self.assertEqual(subprocess.run([sys.executable, "-B", "-c", script, str(parent)]).returncode, 7)
                preview = isolated_staging.sweep(parent, apply=False)
                self.assertCountEqual([r["action"] for r in preview], ["keep", "delete"])
                self.assertTrue(next(parent.rglob("copy")).exists())
                with isolated_staging.staging(parent):
                    self.assertFalse(list(parent.rglob("copy")))
                    self.assertTrue(active.is_dir())
            self.assertFalse(list(parent.iterdir()))
