"""Local paired development with a deterministic contributor. No models or network."""
from dataclasses import replace
from pathlib import Path
from uuid import uuid4
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from mah.collaboration import open_pair, prepare_pair, stage_pair
from mah.ledger import LedgerError
from mah import delegate_workspace as dw


class CollaborationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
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

    def pair(self, **kwargs):
        options = dict(task_id=uuid4().hex, controller_files=["src/api.py"], worker_files=["ui.py"], shared=["contract.txt"])
        return prepare_pair(self.repo, self.root / "sessions", **(options | kwargs))

    def edited(self):
        pair = self.pair()
        (pair.controller.workspace / "src/api.py").write_bytes(b"api = 2\n")
        (pair.worker.workspace / "ui.py").write_bytes(b"ui = 2\n")
        return pair

    def rejects(self, pair):
        with self.assertRaises(LedgerError):
            with stage_pair(pair):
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
        self.assertFalse(result.directory.exists())
        for path, raw in self.original.items():
            self.assertEqual((self.repo / path).read_bytes(), raw)
        self.assertEqual(self.git("status", "--porcelain"), b"")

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
