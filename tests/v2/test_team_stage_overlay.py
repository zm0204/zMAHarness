"""Offline overlay snapshots through the existing delivery and verification paths."""
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

from mah import delegate_workspace as dw, delivery_artifact as da
from mah.delivery_service import digest, snapshot_scope
from mah.fake_adapter import FakeAdapter
from mah.ledger import LedgerError
import test_delivery_artifact as artifact
import test_delivery_service as service


FILES = ("a.txt", "context.txt")
UPSTREAM = "上游\r\n".encode()


def run_id():
    return "run-" + uuid4().hex


def modify(*names):
    return [{"path": name, "action": "modify"} for name in names]


def pin(source):
    return {"participant": source.participant, "round": source.round, "run_id": source.delivery.run_id,
            "receipt_sha256": source.delivery.receipt_sha256}


class OverlayTests(unittest.TestCase):
    def setUp(self):
        self.toy = artifact.DeliveryArtifactTests()
        self.addCleanup(self.toy.doCleanups)
        self.toy.setUp()
        self.worktrees = self.toy.root / "workers"
        self.runs = self.toy.root / "runs"

    def upstream(self, *, reads=FILES, name="a.txt", data=UPSTREAM):
        self.toy.prepare(reads=reads, writes=modify(name))
        self.toy.execute({name: data})
        return dw.OverlaySource("worker-1", 1, self.toy.collect())

    def prepare(self, *sources, reads=FILES, write="context.txt", repo=None, run=None, **options):
        return dw.prepare_snapshot(repo or self.toy.repo, run or run_id(), reads, modify(write),
                                   worktree_root=self.worktrees, runs_root=self.runs, overlays=sources, **options)

    def rejected(self, *sources, **options):
        run = run_id()
        with self.assertRaises((LedgerError, OSError)):
            self.prepare(*sources, run=run, **options)
        self.assertFalse((self.worktrees / run).exists())
        self.assertFalse((self.runs / run / "snapshot").exists())

    def test_independent_snapshots_preserve_original_receipt(self):
        left = self.toy.prepare()
        self.toy.put("a.txt", UPSTREAM, left.workspace)
        right = self.prepare()
        receipt = dw.check_snapshot(right)
        self.assertEqual((right.workspace / "a.txt").read_bytes(), b"before\n")
        self.assertEqual((left.workspace / "context.txt").read_bytes(), b"read only\n")
        self.assertEqual(set(receipt), {
            "schema_version", "run_id", "workspace_kind", "workspace_format", "workspace_path",
            "workspace_identity", "repo_path", "repo_identity", "source_manifest_sha256", "base_manifest_sha256",
            "modes", "read_scope", "write_scope", "read_scope_sha256", "write_scope_sha256", "limits",
            "limits_sha256", "exclusion_rules_sha256", "created_at"})
        self.assertEqual(receipt["workspace_format"], "directory-v1")
        self.assertEqual(receipt["schema_version"], "1.0")
        self.assertEqual(receipt["base_manifest_sha256"], dw._digest(dw.inventory(right.workspace)))

    def test_downstream_sealed_bytes_and_patch_only_own_changes(self):
        first = self.upstream()
        shutil.rmtree(self.toy.snapshot.workspace)
        second = self.prepare(first)
        receipt = dw.check_snapshot(second)
        self.assertEqual(receipt["overlay_sources"], [pin(first)])
        self.assertEqual(receipt["overlay_files"], {"a.txt": {
            "participant": "worker-1", "sha256": artifact.digest(UPSTREAM), "mode": "100644"}})
        self.assertEqual((second.workspace / "a.txt").read_bytes(), UPSTREAM)
        self.assertEqual((second.control / "base/a.txt").read_bytes(), UPSTREAM)
        original = dw.check_source(second)["files"]["a.txt"]["worktree"]
        self.assertEqual(original["sha256"], artifact.digest(b"before\n"))
        self.toy.snapshot = second
        self.toy.run["run_id"] = second.run_id
        self.toy.execute({"context.txt": b"downstream\n"})
        delivery = self.toy.collect()
        self.assertEqual([c["path"] for c in da.verify_delivery(delivery)["changes"]], ["context.txt"])
        raw = (delivery.path / "artifact.patch").read_bytes()
        self.assertNotIn(b"a.txt", raw)
        self.assertIn(b"+downstream", raw)
        self.assertEqual(json.loads((delivery.path / "snapshot.receipt.json").read_bytes()), receipt)

        # A participant's previous delivery cannot reintroduce someone else's edits.
        own = dw.OverlaySource("worker-2", 1, delivery)
        standalone = self.prepare(own)
        self.assertEqual((standalone.workspace / "context.txt").read_bytes(), b"downstream\n")
        self.assertEqual((standalone.workspace / "a.txt").read_bytes(), b"before\n")
        combined = self.prepare(own, first)
        self.assertEqual(dw.check_snapshot(combined)["overlay_sources"], [pin(first), pin(own)])
        self.assertEqual((combined.workspace / "a.txt").read_bytes(), UPSTREAM)
        self.assertEqual((combined.workspace / "context.txt").read_bytes(), b"downstream\n")

    def test_same_worker_next_round_and_original_source_guards(self):
        first = self.upstream()
        second = self.prepare(first, write="a.txt")
        self.assertEqual((second.workspace / "a.txt").read_bytes(), UPSTREAM)
        self.toy.put("a.txt", b"new source\n")
        with self.assertRaises(LedgerError):
            dw.check_snapshot(second)
        self.toy.put("a.txt", b"before\n")
        dw.check_snapshot(second)
        self.toy.put("other.txt", b"staged\n")
        self.toy.git("add", "other.txt")
        with self.assertRaises(LedgerError):
            dw.check_source(second)
        self.toy.git("restore", "--staged", "other.txt")
        dw.check_source(second)
        self.toy.git("commit", "-qm", "new head", "--allow-empty")
        with self.assertRaises(LedgerError):
            dw.check_source(second)

    def test_wrong_pin_missing_duplicate_out_of_scope_and_invalid_metadata(self):
        first = self.upstream()
        self.rejected(replace(first, delivery=replace(first.delivery, receipt_sha256="f" * 64)))
        self.rejected(first, first)
        self.rejected(first, reads=["context.txt"])
        for change in ({"participant": "controller"}, {"participant": "other"}, {"round": 0}, {"round": True}):
            with self.subTest(change=change):
                self.rejected(replace(first, **change))
        (first.delivery.path / "candidate/a.txt").unlink()
        self.rejected(first)

    def test_other_repository_and_different_original_version(self):
        first = self.upstream()
        clone = self.toy.root / "other"
        subprocess.run([dw.TRUSTED_GIT, "clone", "--no-hardlinks", "-q", str(self.toy.repo), str(clone)],
                       check=True, capture_output=True)
        self.rejected(first, repo=clone)
        self.toy.put("a.txt", b"source changed\n")
        self.rejected(first)
        self.toy.put("a.txt", b"before\n")
        self.toy.git("commit", "-qm", "new head", "--allow-empty")
        self.rejected(first)

    def test_overlay_respects_snapshot_byte_limits(self):
        first = self.upstream(data=b"x" * 32)
        self.rejected(first, limits=dw.SnapshotLimits(max_file_bytes=31))
        self.rejected(first, limits=dw.SnapshotLimits(max_bytes=32))

    def test_overlay_change_during_copy_aborts_and_same_run_can_retry(self):
        first = self.upstream()
        target = first.delivery.path / "candidate/a.txt"
        write = dw.atomic_write
        run = run_id()

        def mutate(path, raw):
            write(path, raw)
            if path.name == "a.txt":
                target.write_bytes(b"late change\n")

        with patch.object(dw, "atomic_write", side_effect=mutate), self.assertRaises(LedgerError):
            self.prepare(first, run=run)
        self.assertFalse((self.worktrees / run).exists())
        self.assertFalse((self.runs / run / "snapshot").exists())
        target.write_bytes(UPSTREAM)
        self.assertEqual(dw.check_snapshot(self.prepare(first, run=run))["overlay_sources"], [pin(first)])

    def test_partial_publication_rechecks_workspace_and_input_scopes(self):
        first = self.upstream()
        rename = Path.rename
        for change in ("workspace", "scope"):
            run = run_id()
            reads = list(FILES)
            workspace = self.worktrees / run

            def mutate(path, destination):
                result = rename(path, destination)
                if destination == workspace:
                    if change == "workspace":
                        (workspace / "a.txt").write_bytes(b"too late")
                    else:
                        reads.clear()
                return result

            with self.subTest(change=change), patch.object(Path, "rename", mutate), self.assertRaises(LedgerError):
                self.prepare(first, run=run, reads=reads)
            self.assertFalse(workspace.exists())
            self.assertFalse((self.runs / run / "snapshot").exists())

    def test_interrupted_snapshot_publication_retries_same_run(self):
        first = self.upstream()
        rename = Path.rename
        run = run_id()

        def interrupt(path, destination):
            if Path(destination).name == "snapshot":
                raise OSError("interrupted")
            return rename(path, destination)

        with patch.object(Path, "rename", interrupt), self.assertRaisesRegex(OSError, "interrupted"):
            self.prepare(first, run=run)
        self.assertFalse((self.runs / run / "snapshot").exists())
        self.assertFalse((self.worktrees / run).exists())
        self.assertEqual(dw.check_snapshot(self.prepare(first, run=run))["overlay_sources"], [pin(first)])

    @unittest.skipIf(os.name == "nt", "POSIX executable bit")
    def test_overlay_preserves_executable_mode_and_rejects_tamper(self):
        self.toy.prepare()
        self.toy.execute({"a.txt": UPSTREAM})
        (self.toy.snapshot.workspace / "a.txt").chmod(0o755)
        second = self.prepare(dw.OverlaySource("worker-1", 1, self.toy.collect()))
        self.assertEqual(dw.check_snapshot(second)["overlay_files"]["a.txt"]["mode"], "100755")
        self.assertTrue((second.control / "base/a.txt").stat().st_mode & 0o111)
        (second.workspace / "a.txt").chmod(0o644)
        with self.assertRaises(LedgerError):
            dw.check_snapshot(second)

    @unittest.skipUnless(os.name == "nt", "Windows alternate data streams")
    def test_overlay_rejects_alternate_streams(self):
        first = self.upstream()
        stream = Path(str(first.delivery.path / "candidate/a.txt") + ":extra")
        stream.write_bytes(b"data")
        self.rejected(first)
        stream.unlink()
        second = self.prepare(first)
        Path(str(second.workspace / "a.txt") + ":extra").write_bytes(b"data")
        with self.assertRaises(LedgerError):
            dw.check_snapshot(second)

    def test_overlay_dispatch_collect_gate_and_controller_verification(self):
        # The controller test requires answer.txt from the sealed upstream.
        self.toy.put("answer.txt", b"41\n")
        self.toy.put("candidate.py", b"# original\n")
        reads = ["answer.txt", "candidate.py"]
        upstream = self.upstream(reads=reads, name="answer.txt", data=b"42\n")
        harness = service.DeliveryServiceTests()
        self.addCleanup(harness.doCleanups)
        harness.setUp()
        harness.set_mode("clean")
        harness.repo = self.toy.repo
        harness.run_id = run_id()
        harness.snapshot = dw.prepare_snapshot(
            harness.repo, harness.run_id, reads, modify("candidate.py"), overlays=[upstream],
            worktree_root=harness.worktrees, runs_root=harness.manager.root)
        task = b"Edit the existing toy candidate file.\n"
        (harness.snapshot.control.parent / "task.md").write_bytes(task)
        module = dict(argv=[sys.executable, "-I", "-B", str(harness.script)], name="fixture-checker",
                      version="1.2", ruleset_sha256="a" * 64)
        policy = dict(kind="diff", modules=[module], module_roots=[str(harness.deployed)],
                      core_version="directory-v1", limits=vars(da.DeliveryLimits()))
        harness.plan = [dict(test_id="answer", argv=service.TOY_TEST, cwd_relative=".",
                             environment_policy_sha256=digest({}))]
        scope = snapshot_scope(harness.snapshot, policy, harness.plan)
        card = harness.ledger.create_card(
            "card-test", repo_root=harness.repo, task_key="toy-overlay", trigger_ids=["T5"],
            prepare_mode="explicit", allowed_templates=["delegate-implement"],
            allowed_targets=[dict(adapter="fake", model="toy", effort_max="low")], max_dispatches=1,
            ttl_minutes=10, timeout_seconds=30, workspace_path=harness.snapshot.workspace,
            task_sha256=artifact.digest(task), delivery_scope=scope)
        grant = harness.ledger.approve("card-test", card, via="codex_prompt")
        # This bundled plan modifies only candidate.py. The file is never executed.
        result = FakeAdapter(payload={}).dispatch_delivery(harness.manager, grant, harness.run_id, edit_plan="risky-code")
        self.assertEqual((result["state"], result["gate"]), ("DELIVERED", "ready"))
        sealed = harness.service.journal._seal(harness.service.show(harness.run_id))
        self.assertEqual([c["path"] for c in da.verify_delivery(sealed)["changes"]], ["candidate.py"])
        path, _ = harness.evidence()
        self.assertEqual((harness.actual / "answer.txt").read_bytes(), b"42\n")
        self.assertEqual((harness.repo / "answer.txt").read_bytes(), b"41\n")
        self.assertEqual(harness.service.verify(harness.run_id, path)["state"], "SUCCEEDED")
