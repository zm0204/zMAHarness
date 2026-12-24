"""Candidate review using directory snapshots and the contained offline toy Worker."""
from dataclasses import replace
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from mah import candidate_review as review, delegate_workspace as dw, delivery_artifact as da
from mah.ledger import LedgerError
import test_delivery_artifact as c2


def files(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


class CandidateReviewTests(unittest.TestCase):
    def setUp(self):
        self.toy = c2.DeliveryArtifactTests()
        self.addCleanup(self.toy.doCleanups)
        self.toy.setUp()
        self.root = self.toy.root
        self.archives = self.root / "reviews"
        self.staged = self.root / "staged"
        self.options = dict(task_id="task-1", task_sha256=c2.digest(self.toy.task), archive_root=self.archives)

    def snapshot(self, writes):
        return dw.prepare_snapshot(
            self.toy.repo, "controller-" + uuid4().hex, ["a.txt", "context.txt"],
            [{"path": name, "action": action} for name, action in writes.items()],
            worktree_root=self.root / "workers", runs_root=self.root / "runs")

    def prepare(self, *, overlap=False):
        self.toy.prepare()
        name = "a.txt" if overlap else "context.txt"
        self.controller = self.snapshot({name: "modify"})
        self.toy.execute()
        self.worker = self.toy.collect()
        shutil.copytree(self.worker.path / "candidate", self.staged)
        self.toy.put(name, b"controller\r\n", self.controller.workspace)
        self.toy.put(name, b"combined\n" if overlap else b"controller\r\n", self.staged)

    def seal(self, **kwargs):
        return review.seal_candidate(self.controller, self.worker, self.staged, **(self.options | kwargs))

    def rejected(self, **kwargs):
        with self.assertRaises(LedgerError):
            self.seal(**kwargs)
        self.assertFalse((self.archives / "task-1").exists())

    def test_self_contained_after_removing_all_inputs_and_no_source_writes(self):
        self.toy.put("a.txt", b"index\n")
        self.toy.git("add", "a.txt")
        self.toy.put("a.txt", b"dirty\r\n")
        self.prepare()
        before = files(self.toy.repo)
        worker = files(self.worker.path)
        # Delivery verification alone is sufficient for this side even at seal time.
        shutil.rmtree(self.toy.snapshot.workspace)
        archive = TemporaryDirectory()
        self.addCleanup(archive.cleanup)
        sealed = self.seal(archive_root=Path(archive.name))
        self.assertEqual(files(self.toy.repo), before)
        self.assertEqual(files(self.worker.path), worker)
        self.assertEqual(files(sealed.path / "worker"), worker)
        self.toy.temp.cleanup()
        self.assertFalse(self.root.exists())
        saved = files(sealed.path)
        with patch("subprocess.Popen", side_effect=AssertionError("offline verification spawned a process")):
            receipt = review.verify_candidate(sealed)
        self.assertEqual(files(sealed.path), saved)
        self.assertEqual(saved["worker/evidence/task.md"], self.toy.task)
        self.assertEqual(saved["worker/base/a.txt"], b"dirty\r\n")
        self.assertEqual(receipt["controller_snapshot_sha256"], self.controller.receipt_sha256)
        self.assertEqual(receipt["worker_receipt_sha256"], self.worker.receipt_sha256)
        self.assertEqual(set(receipt["controller"]["changes"]), {"context.txt"})
        self.assertEqual(set(receipt["worker"]["changes"]), {"a.txt"})
        self.assertEqual(set(receipt["candidate"]["changes"]), {"a.txt", "context.txt"})
        self.assertIn(b"+controller\r\n", saved["controller.patch"])
        self.assertIn(b"+after\n", saved["worker/artifact.patch"])
        self.assertIn(b"+controller\r\n", saved["artifact.patch"])
        self.assertIn(b"+after\n", saved["artifact.patch"])
        self.assertFalse({"verified", "accepted", "gate"} & receipt.keys())

    def test_create_delete_bom_and_candidate_code_is_inert(self):
        name = "範例/測試 程式.py"
        marker = self.root / "executed"
        raw = ("\ufefffrom pathlib import Path\r\nPath(" + repr(str(marker)) + ").touch()\r\n").encode()
        self.toy.prepare(writes=[dict(path="a.txt", action="delete")])
        self.controller = self.snapshot({name: "create"})
        self.toy.execute({"a.txt": None})
        self.worker = self.toy.collect()
        shutil.copytree(self.worker.path / "candidate", self.staged)
        for folder in (self.controller.workspace, self.staged):
            self.toy.put(name, raw, folder)
        popen = subprocess.Popen

        def only_git(*args, **kwargs):
            self.assertEqual(args[0][0], dw.TRUSTED_GIT)
            self.assertFalse(kwargs.get("shell"))
            return popen(*args, **kwargs)

        with patch("subprocess.Popen", side_effect=only_git):
            sealed = self.seal()
        changes = review.verify_candidate(sealed)["candidate"]["changes"]
        self.assertEqual(changes[name]["action"], "create")
        self.assertEqual(changes["a.txt"]["action"], "delete")
        self.assertEqual((sealed.path / "candidate" / name).read_bytes(), raw)
        self.assertFalse(marker.exists())

    def test_overlap_requires_exact_resolution_and_retains_both_inputs(self):
        self.prepare(overlap=True)
        self.rejected()
        self.rejected(merged={"a.txt": "0" * 64})
        merged = {"a.txt": c2.digest(b"combined\n")}
        self.rejected(merged=merged | {"context.txt": "1" * 64})
        sealed = self.seal(merged=merged)
        receipt = review.verify_candidate(sealed)
        self.assertEqual(receipt["merged"], merged)
        self.assertEqual((sealed.path / "worker/candidate/a.txt").read_bytes(), b"after\n")
        self.assertEqual((sealed.path / "controller/a.txt").read_bytes(), b"controller\r\n")
        self.assertEqual((sealed.path / "candidate/a.txt").read_bytes(), b"combined\n")

    def test_wrong_task_run_snapshot_and_delivery_pins(self):
        self.prepare()
        for task_id in ("", "../escape", "NUL", "x:y", "a/b"):
            with self.subTest(task_id=task_id):
                self.rejected(task_id=task_id)
        self.rejected(task_sha256="1" * 64)
        self.rejected(task_sha256=None)
        for attr in ("controller", "worker"):
            binding = getattr(self, attr)
            for change in ({"receipt_sha256": "f" * 64}, {"run_id": "run-" + uuid4().hex}):
                with self.subTest(attr=attr, change=change), patch.object(self, attr, replace(binding, **change)):
                    with self.assertRaises((LedgerError, OSError)):
                        self.seal()
        (self.worker.path / "evidence/task.md").write_bytes(b"replacement")
        self.rejected()

    def test_distinct_bases_and_same_bytes_with_different_index(self):
        self.prepare()
        self.toy.put("a.txt", b"different\n")
        self.controller = self.snapshot({"context.txt": "modify"})
        self.toy.put("context.txt", b"controller\r\n", self.controller.workspace)
        with self.assertRaisesRegex(LedgerError, "different snapshot base"):
            self.seal()
        self.toy.git("add", "a.txt")
        self.toy.put("a.txt", b"before\n")
        self.controller = self.snapshot({"context.txt": "modify"})
        self.toy.put("context.txt", b"controller\r\n", self.controller.workspace)
        with self.assertRaisesRegex(LedgerError, "history or index"):
            self.seal()

    def test_stale_source_damaged_base_and_controller_scope(self):
        self.prepare()
        self.toy.put("a.txt", b"unauthorized\n", self.controller.workspace)
        self.rejected()
        self.toy.put("a.txt", b"before\n", self.controller.workspace)
        self.toy.put("a.txt", b"stale\n")
        self.rejected()
        self.toy.put("a.txt", b"before\n")
        self.toy.put("a.txt", b"tamper\n", self.controller.control / "base")
        self.rejected()

    def test_candidate_cannot_drop_either_side_or_smuggle_unrelated_bytes(self):
        self.prepare()
        for name, raw in (("a.txt", b"before\n"), ("context.txt", b"read only\n"),
                          ("a.txt", b"forged\n"), ("context.txt", b"controller\n"),
                          (".hidden", b"x"), ("extra.txt", b"extra"), (".env", b"x")):
            with self.subTest(name=name, raw=raw):
                path = self.staged / name
                original = path.read_bytes() if path.exists() else None
                path.write_bytes(raw)
                self.rejected()
                if original is None:
                    path.unlink()
                else:
                    path.write_bytes(original)
        (self.staged / "empty").mkdir()
        self.rejected()

    def test_worker_only_create_must_still_be_absent_in_source(self):
        name = "new/worker.txt"
        self.toy.prepare(writes=[dict(path=name, action="create")])
        self.controller = self.snapshot({"context.txt": "modify"})
        self.toy.execute({name: b"worker\n"})
        self.worker = self.toy.collect()
        shutil.copytree(self.worker.path / "candidate", self.staged)
        for root in (self.controller.workspace, self.staged):
            self.toy.put("context.txt", b"controller\n", root)
        occupied = self.toy.put(name, b"untracked\n")
        self.rejected()
        self.assertEqual(occupied.read_bytes(), b"untracked\n")
        occupied.unlink()
        self.assertEqual(review.verify_candidate(self.seal())["worker"]["changes"][name]["action"], "create")

    def test_combined_line_budget_applies_even_when_each_side_fits(self):
        self.prepare()
        # Controller adds 1,998 and deletes one. Worker adds and deletes one.
        for root in (self.controller.workspace, self.staged):
            self.toy.put("context.txt", b"line\n" * 1998, root)
        with self.assertRaisesRegex(LedgerError, r"超過行數上限，現在 \d+ 個檔案共 200\d 行.*上限 2000 行。context\.txt \+1998 −1；") as caught:
            self.seal()
        self.assertNotIn("換行格式", str(caught.exception))
        self.assertFalse((self.archives / "task-1").exists())

    def test_every_archived_file_is_bound_and_extra_entries_rejected(self):
        self.prepare()
        sealed = self.seal()
        for name, raw in files(sealed.path).items():
            with self.subTest(name=name):
                path = sealed.path / name
                path.write_bytes(raw + b" ")
                with self.assertRaises(LedgerError):
                    review.verify_candidate(sealed)
                path.write_bytes(raw)
        for prefix in ("", "worker", "controller", "candidate"):
            path = sealed.path / prefix / "extra"
            path.mkdir()
            with self.assertRaises(LedgerError):
                review.verify_candidate(sealed)
            path.rmdir()
        self.assertEqual(review.verify_candidate(sealed)["task_id"], "task-1")

    def test_external_pin_and_semantic_revalidation_even_with_rewritten_marker(self):
        self.prepare()
        sealed = self.seal()
        for changes in ({"task_id": "swapped"}, {"task_sha256": "a" * 64}, {"receipt_sha256": "0" * 64}):
            with self.assertRaises(LedgerError):
                review.verify_candidate(replace(sealed, **changes))
        receipt = review.verify_candidate(sealed)
        for raw in (b'{"id":1,"id":1}', b'{"v":NaN}', dw.canonical(receipt) + b"\n",
                    dw.canonical(receipt | {"worker": {}}), dw.canonical(receipt | {"accepted": True})):
            digest = c2.digest(raw)
            (sealed.path / review.RECEIPT).write_bytes(raw)
            (sealed.path / "SEALED").write_bytes(dw.canonical({"receipt_sha256": digest}))
            with self.assertRaises(LedgerError):
                review.verify_candidate(sealed)
            with self.assertRaises(LedgerError):
                review.verify_candidate(replace(sealed, receipt_sha256=digest))

    def test_no_overlapping_storage_links_or_hardlinks(self):
        self.prepare()
        for root in (self.toy.repo / "archive", self.staged / "archive", self.worker.path,
                     self.toy.snapshot.workspace / "archive",
                     self.controller.workspace, self.controller.control, self.root):
            self.rejected(archive_root=root)
        for folder in (self.staged, self.controller.workspace, self.toy.snapshot.workspace):
            with self.subTest(folder=folder), patch.object(dw, "TRUSTED_GIT", str(folder / "git")), \
                    patch("subprocess.Popen", side_effect=AssertionError("untrusted Git launched")):
                with self.assertRaisesRegex(LedgerError, "unsafe Git"):
                    self.seal()
        outside = self.root / "outside"
        canary = self.toy.put("canary", b"untouched", outside)
        link = self.staged / "link"
        link.hardlink_to(canary)
        self.rejected()
        link.unlink()
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True)
        else:
            link.symlink_to(outside, target_is_directory=True)
        try:
            self.rejected()
            self.rejected(archive_root=link / "archive")
        finally:
            link.rmdir() if os.name == "nt" else link.unlink()
        self.assertEqual(files(outside), {"canary": b"untouched"})

    def test_roundtrip_failure_never_publishes(self):
        self.prepare()
        original = da._diff
        with patch.object(da, "_diff", side_effect=lambda *a: original(*a).replace(b"+after", b"+wrong")):
            self.rejected()
        self.assertFalse(list(self.archives.iterdir()))

    def test_mutation_during_copy_fails_closed_and_preserves_diagnostics(self):
        self.prepare()
        original = da._copy

        def mutate(*args):
            original(*args)
            if args[0] == self.staged:
                self.toy.put("a.txt", b"late change", self.staged)

        with patch.object(da, "_copy", side_effect=mutate):
            self.rejected()
        pending = self.archives / ".pending-task-1"
        self.assertFalse((pending / "SEALED").exists())
        saved = files(pending)
        self.toy.put("a.txt", b"after\n", self.staged)
        self.rejected()
        self.assertEqual(files(pending), saved)

    def test_retry_after_rename_failure_and_never_overwrite_a_published_result(self):
        self.prepare()
        rename = Path.rename

        def interrupted(path, target):
            if path.name == ".pending-task-1":
                raise OSError("interrupted")
            return rename(path, target)

        with patch.object(Path, "rename", interrupted), self.assertRaisesRegex(OSError, "interrupted"):
            self.seal()
        self.assertFalse((self.archives / "task-1").exists())
        pending = self.archives / ".pending-task-1"
        saved = files(pending)
        (pending / "SEALED").write_bytes(dw.canonical({"receipt_sha256": "0" * 64}))
        self.rejected()
        (pending / "SEALED").write_bytes(saved["SEALED"])
        sealed = self.seal()
        self.assertEqual(self.seal(), sealed)
        self.assertEqual(files(sealed.path), saved)
        for folder in (self.staged, self.controller.workspace):
            self.toy.put("context.txt", b"other", folder)
        with self.assertRaises(LedgerError):
            self.seal()
        self.assertEqual(files(sealed.path), saved)

    @unittest.skipUnless(os.name == "nt", "Windows alternate data streams")
    def test_ads_in_inputs_and_archive(self):
        self.prepare()
        for root in (self.staged, self.controller.workspace, self.worker.path / "base"):
            stream = Path(str(root / "a.txt") + ":extra")
            stream.write_bytes(b"metadata")
            self.rejected()
            stream.unlink()
        sealed = self.seal()
        for name in ("controller/a.txt", "candidate/context.txt", "worker/evidence/DONE", review.RECEIPT):
            stream = Path(str(sealed.path / name) + ":extra")
            stream.write_bytes(b"metadata")
            with self.assertRaises(LedgerError):
                review.verify_candidate(sealed)
            stream.unlink()

    @unittest.skipIf(os.name == "nt", "POSIX executable bit")
    def test_mode_only_controller_change_and_archived_mode_tamper(self):
        self.prepare()
        for folder in (self.controller.workspace, self.staged):
            self.toy.put("context.txt", b"read only\n", folder).chmod(0o755)
        sealed = self.seal()
        receipt = review.verify_candidate(sealed)
        self.assertEqual(receipt["candidate"]["modes"]["context.txt"], "100755")
        (sealed.path / "controller/context.txt").chmod(0o644)
        with self.assertRaises(LedgerError):
            review.verify_candidate(sealed)
