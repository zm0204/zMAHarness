"""Three-party candidate tests. All deliveries use the contained toy Worker."""
from dataclasses import replace
from functools import partial
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from mah import candidate_review as review, delegate_workspace as dw, delivery_artifact as da, team_stage as team
from mah.ledger import LedgerError
import test_delivery_artifact as toy


FIRST, SECOND = "worker-1", "worker-2"
FILE = "範例/下游 文件.txt"
FILES = ["a.txt", "context.txt", FILE, "shared.txt"]
EDGES = {SECOND: [FIRST]}


def modify(*paths):
    return [{"path": path, "action": "modify"} for path in paths]


class TeamStageTests(unittest.TestCase):
    def setUp(self):
        self.toy = toy.DeliveryArtifactTests()
        self.addCleanup(self.toy.doCleanups)
        self.toy.setUp()
        self.toy.put(FILE, b"old\r\n")
        self.toy.put("shared.txt", b"read only\n")
        self.toy.git("add", ".")
        self.toy.git("commit", "-qm", "more files")
        output = TemporaryDirectory()
        self.addCleanup(output.cleanup)
        self.storage = Path(output.name)
        self.options = dict(task_id="task-1", task_sha256=toy.digest(b"team"), archive_root=self.storage)
        self.controller = self.snapshot("context.txt")
        self.edit_controller(b"controller\r\n")

    def snapshot(self, name, *, sources=(), writes=None):
        return dw.prepare_snapshot(
            self.toy.repo, "run-" + uuid4().hex, FILES, writes or modify(name),
            worktree_root=self.toy.root / "workers", runs_root=self.toy.root / "runs", overlays=sources)

    def edit_controller(self, raw):
        self.toy.put("context.txt", raw, self.controller.workspace)

    def worker(self, role, number=1, sources=(), *, name=None, raw=None, scope=None, executable=False):
        name = name or ("a.txt" if role == FIRST else FILE)
        self.toy.task = f"Edit {name} in round {number}".encode()
        with patch.object(dw, "prepare_snapshot", partial(dw.prepare_snapshot, overlays=sources)):
            binding = self.toy.prepare(reads=FILES, writes=modify(*(scope or [name])))
        self.toy.execute({name: raw if raw is not None else f"{role} round {number}\r\n".encode()})
        if executable:
            (binding.workspace / name).chmod(0o755)
        sealed = self.toy.collect()
        shutil.rmtree(binding.workspace)
        return dw.OverlaySource(role, number, sealed)

    def prepare(self, dependent=False):
        self.first = self.worker(FIRST)
        self.second = self.worker(SECOND, sources=[self.first] if dependent else [])

    def seal(self, *workers, edges=None, **kwargs):
        return team.seal_team_candidate(self.controller, workers or (self.first, self.second),
                                        dependencies={} if edges is None else edges, **(self.options | kwargs))

    def rejected(self, *workers, **kwargs):
        with self.assertRaises(LedgerError):
            self.seal(*workers, **kwargs)
        self.assertFalse((self.storage / "task-1").exists())

    def test_union_patch_order_and_detached_revalidation(self):
        self.prepare(dependent=True)
        sealed = self.seal(edges=EDGES)
        reverse = self.seal(self.second, self.first, edges=EDGES, archive_root=self.storage / "other")
        self.assertEqual(reverse.receipt_sha256, sealed.receipt_sha256)
        self.assertEqual((sealed.path / "candidate" / FILE).read_bytes(), b"worker-2 round 1\r\n")
        applied = self.storage / "applied"
        shutil.copytree(sealed.path / "base", applied)
        subprocess.run([dw.TRUSTED_GIT, "-c", "core.autocrlf=false", "apply", str(sealed.path / "artifact.patch")],
                       cwd=applied, check=True, capture_output=True)
        self.assertEqual(dw.inventory(applied), dw.inventory(sealed.path / "candidate"))
        self.assertEqual((applied / "shared.txt").read_bytes(), b"read only\n")
        self.assertEqual((applied / "context.txt").read_bytes(), b"controller\r\n")
        self.assertEqual((applied / "a.txt").read_bytes(), b"worker-1 round 1\r\n")
        self.toy.temp.cleanup()
        self.assertFalse(self.toy.root.exists())
        with patch("subprocess.Popen", side_effect=AssertionError("verification launched a process")), \
                patch.object(dw, "TRUSTED_GIT", None):
            receipt = team.verify_team_candidate(team.SealedTeamCandidate(sealed.path, sealed.receipt_sha256))
        self.assertEqual(receipt["format"], "team-candidate-v1")
        self.assertEqual(receipt["task_sha256"], self.options["task_sha256"])
        self.assertEqual(receipt["candidate"]["changes"].keys(), {"context.txt", "a.txt", FILE})
        for role, path in ((FIRST, "a.txt"), (SECOND, FILE)):
            row = receipt["workers"][role]
            self.assertEqual(row["changes"].keys(), {path})
            self.assertEqual(row["task_sha256"], toy.digest((sealed.path / role / "evidence/task.md").read_bytes()))
            self.assertNotEqual(row["task_sha256"], receipt["task_sha256"])
            self.assertEqual(row["patch_sha256"], toy.digest((sealed.path / (role + ".patch")).read_bytes()))

    def test_stale_upstream_then_refresh_both_rounds(self):
        self.prepare(dependent=True)
        old = self.first
        self.first = self.worker(FIRST, 2, [old])
        with self.assertRaises(team.StaleUpstreamError) as result:
            self.seal(edges=EDGES)
        self.assertEqual((result.exception.participant, result.exception.upstream), (SECOND, FIRST))
        self.assertFalse((self.storage / "task-1").exists())
        second = self.worker(SECOND, 2, [self.second, self.first])
        for item in (old, self.second):
            shutil.rmtree(item.delivery.path)
        sealed = self.seal(self.first, second, edges=EDGES)
        receipt = team.verify_team_candidate(sealed)
        for role, name in ((FIRST, "a.txt"), (SECOND, FILE)):
            row = receipt["workers"][role]
            self.assertEqual(row["round"], 2)
            self.assertEqual(row["changes"][name]["before_sha256"], toy.digest((sealed.path / "base" / name).read_bytes()))
            self.assertNotEqual(row["patch_sha256"], row["delivery_patch_sha256"])
            self.assertIn(b"round 2", (sealed.path / (role + ".patch")).read_bytes())
            self.assertNotIn(b"round 1", (sealed.path / (role + ".patch")).read_bytes())

    def test_independent_rerun_retains_earlier_edits(self):
        scope = ["a.txt", "shared.txt"]
        first = self.worker(FIRST, scope=scope)
        second = self.worker(SECOND)
        latest = self.worker(FIRST, 2, [first], name="shared.txt", scope=scope)
        sealed = self.seal(second, latest)
        self.assertEqual((sealed.path / "candidate/a.txt").read_bytes(), b"worker-1 round 1\r\n")
        self.assertEqual((sealed.path / "candidate/shared.txt").read_bytes(), b"worker-1 round 2\r\n")
        self.assertEqual(team.verify_team_candidate(sealed)["workers"][FIRST]["changes"].keys(), set(scope))

    def test_missing_duplicate_scope_round_and_dependency_rejections(self):
        self.prepare()
        self.rejected(self.first)
        self.rejected(self.first, self.first)
        self.rejected(self.first, replace(self.second, round=True))
        self.rejected(self.first, replace(self.second, participant="controller"))
        self.rejected(self.first, replace(self.first, participant=SECOND))
        self.rejected(edges={FIRST: [SECOND], SECOND: [FIRST]})
        self.rejected(edges={SECOND: ["unknown"]})
        self.rejected(edges={FIRST: [FIRST]})
        self.rejected(task_sha256="invalid")
        with self.assertRaises(team.StaleUpstreamError):
            self.seal(edges=EDGES)
        self.rejected(self.first, self.worker(SECOND, name="a.txt"))
        self.rejected(self.first, self.worker(SECOND, name="context.txt"))
        self.rejected(self.first, self.worker(SECOND, sources=[self.first]))
        self.rejected(self.first, self.worker(SECOND, 1, [self.second], raw=b"invalid round\n"))
        self.rejected(self.first, self.worker(SECOND, 2, [self.second], raw=b"old\r\n"))

    def test_controller_scope_original_and_source_checks(self):
        self.prepare()
        self.edit_controller(b"read only\n")
        self.rejected()
        self.edit_controller(b"controller\n")
        for name, raw in (("a.txt", b"intrusion"), ("new.txt", b"extra"), ("shared.txt", None)):
            target = self.controller.workspace / name
            original = target.read_bytes() if target.exists() else None
            target.unlink() if raw is None else target.write_bytes(raw)
            self.rejected()
            target.unlink() if original is None else target.write_bytes(original)
        self.toy.put("shared.txt", b"drift\n")
        self.rejected()
        self.toy.put("shared.txt", b"read only\n")
        self.controller = self.snapshot("context.txt", sources=[self.first])
        self.edit_controller(b"controller\n")
        self.rejected()
        self.controller = self.snapshot("context.txt", writes=[dict(path="context.txt", action="delete")])
        (self.controller.workspace / "context.txt").unlink()
        self.rejected()

    def test_changed_inputs_interruption_and_verified_retry(self):
        self.prepare()
        copy = da._copy

        def mutate(*args):
            copy(*args)
            if args[0] == self.controller.workspace:
                self.edit_controller(b"late change")

        with patch.object(da, "_copy", side_effect=mutate):
            self.rejected()
        self.edit_controller(b"controller\r\n")
        rename = Path.rename
        hashes = []

        def interrupt(path, target):
            if target == self.storage / "task-1":
                hashes.append(toy.digest((path / team.RECEIPT).read_bytes()))
                raise OSError("interrupted")
            return rename(path, target)

        with patch.object(Path, "rename", interrupt), self.assertRaisesRegex(OSError, "interrupted"):
            self.seal()
        self.assertFalse(list(self.storage.iterdir()))
        sealed = self.seal()
        self.assertEqual(hashes, [sealed.receipt_sha256])
        self.assertEqual(self.seal(), sealed)
        target = sealed.path / "candidate/a.txt"
        target.write_bytes(b"replacement")
        with self.assertRaises(LedgerError):
            self.seal()
        self.assertEqual(target.read_bytes(), b"replacement")

    def test_worker_input_mutation_and_limits(self):
        self.prepare()
        original = review._copy_worker
        path = self.first.delivery.path / "candidate/a.txt"
        saved = path.read_bytes()

        def mutate(*args):
            original(*args)
            path.write_bytes(b"drift")

        with patch.object(review, "_copy_worker", side_effect=mutate):
            self.rejected()
        path.write_bytes(saved)
        self.edit_controller(b"x\n" * 1996)
        with self.assertRaisesRegex(LedgerError, "line limit"):
            self.seal()
        self.assertFalse((self.storage / "task-1").exists())

    def test_every_archive_file_bound_no_extra_entries_or_forged_marker(self):
        self.prepare(dependent=True)
        sealed = self.seal(edges=EDGES)
        for path in list(sealed.path.rglob("*")):
            if not path.is_file():
                continue
            with self.subTest(path=path.relative_to(sealed.path)):
                raw = path.read_bytes()
                path.write_bytes(raw + b"x")
                with self.assertRaises(LedgerError):
                    team.verify_team_candidate(sealed)
                path.unlink()
                with self.assertRaises((LedgerError, OSError)):
                    team.verify_team_candidate(sealed)
                path.write_bytes(raw)
        for name in ("", "base", "controller", "worker-1", "worker-2/evidence", "candidate"):
            extra = sealed.path / name / "extra"
            extra.mkdir()
            with self.assertRaises(LedgerError):
                team.verify_team_candidate(sealed)
            extra.rmdir()
        receipt = team.verify_team_candidate(sealed)
        receipt["candidate"]["changes"].pop(FILE)
        digest = dw._digest(receipt)
        (sealed.path / team.RECEIPT).write_bytes(dw.canonical(receipt))
        (sealed.path / "SEALED").write_bytes(dw.canonical({"receipt_sha256": digest}))
        for binding in (sealed, replace(sealed, receipt_sha256=digest)):
            with self.assertRaises(LedgerError):
                team.verify_team_candidate(binding)

    def test_storage_links_and_worker_pins(self):
        self.prepare()
        for root in (self.controller.workspace, self.controller.control, self.toy.repo,
                     self.first.delivery.path, self.toy.root):
            self.rejected(archive_root=root)
        link = self.controller.workspace / "link"
        link.hardlink_to(self.controller.workspace / "context.txt")
        self.rejected()
        link.unlink()
        self.rejected(self.first, replace(self.second, delivery=replace(self.second.delivery, receipt_sha256="0" * 64)))

    @unittest.skipIf(os.name == "nt", "POSIX executable mode")
    def test_executable_mode_union_and_tamper(self):
        first = self.worker(FIRST, executable=True)
        second = self.worker(SECOND, sources=[first])
        sealed = self.seal(first, second, edges=EDGES)
        self.assertEqual(team.verify_team_candidate(sealed)["candidate"]["modes"]["a.txt"], "100755")
        path = sealed.path / "candidate/a.txt"
        self.assertTrue(path.stat().st_mode & 0o111)
        path.chmod(0o644)
        with self.assertRaises(LedgerError):
            team.verify_team_candidate(sealed)

    @unittest.skipUnless(os.name == "nt", "Windows alternate data streams")
    def test_streams_in_candidate_and_archived_evidence(self):
        self.prepare()
        sealed = self.seal()
        for name in ("candidate/a.txt", "worker-1/evidence/task.md", team.RECEIPT, "artifact.patch"):
            stream = Path(str(sealed.path / name) + ":extra")
            stream.write_bytes(b"stream")
            with self.assertRaises(LedgerError):
                team.verify_team_candidate(sealed)
            stream.unlink()
