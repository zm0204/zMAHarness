"""Phase 5b C1 Snapshot fixtures; local toy repositories, no model/network calls."""
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from mah import delegate_workspace as dw
from mah.ledger import LedgerError


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "source"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Snapshot Test")
        self.git("config", "user.email", "snapshot@example.invalid")
        self.git("config", "core.autocrlf", "false")
        self.put("a.txt", b"HEAD\n")
        self.put("other.txt", b"unselected\n")
        self.put(".gitignore", b"ignored.txt\n")
        self.git("add", ".")
        self.git("commit", "-qm", "initial")

    def git(self, *args, data=None):
        result = subprocess.run(["git", "-C", str(self.repo), *args], input=data, capture_output=True,
                              check=False, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        return result.stdout

    def put(self, path, raw):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        return target

    def prepare(self, reads=("a.txt",), writes=(), **kwargs):
        return dw.prepare_snapshot(self.repo, "run-" + uuid4().hex, reads, writes,
                                   worktree_root=self.root / "workers", runs_root=self.root / "runs", **kwargs)

    def load(self, binding, name):
        return json.loads((binding.control / name).read_bytes())

    @unittest.skipUnless(os.name == "nt", "Windows alternate data streams")
    def test_snapshot_checks_streams_on_selected_source_files_only(self):
        Path(str(self.repo / "other.txt") + ":metadata").write_bytes(b"unselected")
        binding = self.prepare()
        self.assertEqual((binding.workspace / "a.txt").read_bytes(), b"HEAD\n")
        for scope in ({"reads": ("a.txt",)}, {"reads": (), "writes": [{"path": "a.txt", "action": "modify"}]}):
            stream = Path(str(self.repo / "a.txt") + ":附加資料")
            stream.write_bytes(b"")
            with self.subTest(scope=scope), self.assertRaisesRegex(LedgerError, "ADS"):
                self.prepare(**scope)
            self.assertEqual(list(binding.worktree_root.iterdir()), [binding.workspace])
            stream.unlink()

    def test_dirty_head_index_worktree_bytes_and_source_unchanged(self):
        self.put("a.txt", b"INDEX\n")
        self.git("add", "a.txt")
        self.put("a.txt", b"WORKTREE\r\n")
        before = {p.relative_to(self.repo).as_posix(): p.read_bytes()
                  for p in self.repo.rglob("*") if p.is_file()}
        binding = self.prepare(writes=[{"path": "a.txt", "action": "modify"}])
        receipt = dw.check_snapshot(binding)
        source = self.load(binding, "source.manifest.json")["files"]["a.txt"]
        for key, raw in (("head", b"HEAD\n"), ("index", b"INDEX\n"), ("worktree", b"WORKTREE\r\n")):
            self.assertEqual(source[key]["sha256"], sha256(raw).hexdigest())
        self.assertEqual((binding.workspace / "a.txt").read_bytes(), b"WORKTREE\r\n")
        self.assertEqual((binding.control / "base/a.txt").read_bytes(), b"WORKTREE\r\n")
        after = {p.relative_to(self.repo).as_posix(): p.read_bytes()
                 for p in self.repo.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        self.assertEqual(receipt["workspace_format"], "directory-v1")
        self.assertEqual(receipt["workspace_kind"], "disposable_worktree")
        self.assertEqual(sorted(p.name for p in binding.workspace.iterdir()), ["a.txt"])
        self.assertFalse((binding.control / "source.guard.json").exists())

    def test_named_untracked_and_deleted_tracked_files(self):
        self.put("named.txt", b"named\n")
        (self.repo / "a.txt").unlink()
        binding = self.prepare(["a.txt", "named.txt"])
        dw.check_snapshot(binding)
        source = self.load(binding, "source.manifest.json")["files"]
        self.assertIsNone(source["a.txt"]["worktree"])
        self.assertIsNone(source["named.txt"]["index"])
        self.assertEqual(set(dw.inventory(binding.workspace)["files"]), {"named.txt"})

    def test_scope_actions_and_duplicate_actions(self):
        self.put("named.txt", b"named")
        bad = [[{"path": "named.txt", "action": "create"}], [{"path": "a.txt", "action": "create"}],
               [{"path": "absent.txt", "action": "modify"}], [{"path": "absent.txt", "action": "delete"}],
               [{"path": "a.txt", "action": "modify"}, {"path": "a.txt", "action": "delete"}],
               [{"path": "a.txt", "action": "rename"}], [{"path": "a.txt", "action": "modify", "extra": 1}]]
        for writes in bad:
            with self.subTest(writes=writes), self.assertRaises((LedgerError, OSError)):
                self.prepare(writes=writes)
        binding = self.prepare(writes=[{"path": "new.txt", "action": "create"}, {"path": "a.txt", "action": "delete"}])
        dw.check_snapshot(binding)
        self.assertFalse((binding.workspace / "new.txt").exists())
        self.assertIsNone(self.load(binding, "source.manifest.json")["files"]["new.txt"]["worktree"])

    def test_deduplicate_read_scope_and_sort(self):
        binding = self.prepare(["other.txt", "a.txt", "a.txt"])
        self.assertEqual(dw.check_snapshot(binding)["read_scope"], ["a.txt", "other.txt"])

    def test_chinese_spaces_bom_crlf_and_line_counts(self):
        raw = b"\xef\xbb\xbf" + "中文\r\n第二行".encode()
        self.put("資料/空 白.txt", raw)
        self.put("empty.txt", b"")
        binding = self.prepare(["資料/空 白.txt", "empty.txt"])
        manifest = dw.inventory(binding.workspace)
        self.assertEqual(manifest["files"]["資料/空 白.txt"], {"sha256": sha256(raw).hexdigest(), "bytes": len(raw), "lines": 2})
        self.assertEqual(manifest["files"]["empty.txt"]["lines"], 0)
        dw.check_snapshot(binding)

    def test_excluded_ignored_tracked_secrets_and_ai_configuration(self):
        names = ["ignored.txt", ".env", ".environment", ".aws/x", ".ssh/x", ".codex/x", ".agents/x", ".agent/x",
                 ".claude/x", ".gemini/x", ".antigravity/x", ".cursor/rules/x", ".windsurf/rules/x", ".cursorrules",
                 ".windsurfrules", "AGENTS.extra.md", "CLAUDE.extra.md", "GEMINI.md", ".mcp.json", "local.json", "x.pem"]
        for name in names:
            self.put(name, b"private")
            self.git("add", "-f", "--", name)
            with self.subTest(name=name), self.assertRaises(LedgerError):
                self.prepare([name])
        binding = self.prepare()
        self.assertEqual(set(dw.inventory(binding.workspace)["files"]), {"a.txt"})

    def test_utf8_nul_lfs_and_content_secrets(self):
        for raw in (b"\xff", b"a\0b", b"version https://git-lfs.github.com/spec/v1\noid sha256:abc\n",
                    b"-----BEGIN RSA PRIVATE KEY-----", b"ghp_" + b"x" * 32):
            self.put("bad.txt", raw)
            with self.subTest(raw=raw[:15]), self.assertRaises((LedgerError, UnicodeError)):
                self.prepare(["bad.txt"])

    def test_unsafe_paths(self):
        for path in ("", ".", "..", "/a", "../a", "x/../a", "x//a", "C:/a", "a\\b", "a:stream", ".git/config",
                     "GIT~1/config", ".git~1/x", "a.", "a ", "CON.txt", "aux", "x\u200by", "x\x01y", "x%20y",
                     "a#b", "a?b", "*.py", "a" * 1025):
            with self.subTest(path=path), self.assertRaises(LedgerError):
                self.prepare([path])
        with self.assertRaises(LedgerError):
            self.prepare(["."])
        with self.assertRaises(LedgerError):
            self.prepare(["missing"])
        with self.assertRaises(LedgerError):
            self.prepare(["a.txt/child"])

    def test_reserved_device_names_are_platform_independent(self):
        for name in ("CON", "prn.txt", "Aux .log", "nul", "CONIN$", "conout$.txt",
                     "COM1", "com9.txt", "LPT1", "lpt9.log", "COM¹", "LPT².txt", "COM³"):
            with self.subTest(name=name):
                self.assertTrue(dw._reserved_name(name))
                with self.assertRaises(LedgerError):
                    dw._path("parent/" + name + "/file.txt")
        for name in ("console.txt", "COM0", "COM10", "LPT0", "LPT10", "company", "auxiliary"):
            with self.subTest(name=name):
                self.assertFalse(dw._reserved_name(name))
                self.assertEqual(dw._path(name), name)

    def test_case_unicode_and_file_directory_collisions(self):
        for paths in (["a.txt", "A.TXT"], ["Src/a", "src/b"], ["é/a", "e\u0301/b"], ["x", "x/y"]):
            with self.subTest(paths=paths), self.assertRaises(LedgerError):
                dw._paths(paths)

    def test_index_conflicts_intent_to_add_hidden_and_sparse(self):
        for option in ("--assume-unchanged", "--skip-worktree"):
            self.git("update-index", option, "a.txt")
            with self.subTest(option=option), self.assertRaises(LedgerError):
                self.prepare()
            self.git("update-index", "--no" + option[1:], "a.txt")
        self.put("new.txt", b"new")
        self.git("add", "-N", "new.txt")
        with self.assertRaises(LedgerError):
            self.prepare()
        self.git("reset", "--", "new.txt")
        oid = self.git("rev-parse", "HEAD:a.txt").strip()
        self.git("update-index", "--index-info", data=b"0 " + b"0" * 40 + b"\ta.txt\n100644 " + oid + b" 1\ta.txt\n100644 " + oid + b" 2\ta.txt\n")
        with self.assertRaises(LedgerError):
            self.prepare()
        self.git("reset", "--", "a.txt")
        self.git("config", "core.sparseCheckout", "true")
        with self.assertRaises(LedgerError):
            self.prepare()

    def test_git_link_and_submodule_modes(self):
        oid = self.git("rev-parse", "HEAD:a.txt").strip()
        self.git("update-index", "--add", "--cacheinfo", b"120000," + oid + b",alias")
        with self.assertRaises(LedgerError):
            self.prepare(["alias"])
        self.git("update-index", "--force-remove", "alias")
        head = self.git("rev-parse", "HEAD").strip()
        self.git("update-index", "--add", "--cacheinfo", b"160000," + head + b",sub")
        with self.assertRaises(LedgerError):
            self.prepare(["sub"])

    def test_source_byte_head_and_index_drift_are_stale(self):
        binding = self.prepare()
        self.put("a.txt", b"drift")
        with self.assertRaises(LedgerError):
            dw.check_source(binding)
        self.put("a.txt", b"HEAD\n")
        dw.check_source(binding)
        self.put("other.txt", b"unstaged unselected")
        dw.check_source(binding)
        self.git("add", "other.txt")
        with self.assertRaises(LedgerError):
            dw.check_source(binding)
        self.git("reset", "--", "other.txt")
        self.git("commit", "--allow-empty", "-qm", "head moved")
        with self.assertRaises(LedgerError):
            dw.check_source(binding)

    def test_selected_create_existence_drift(self):
        binding = self.prepare(writes=[{"path": "new.txt", "action": "create"}])
        self.put("new.txt", b"new")
        with self.assertRaises(LedgerError):
            dw.check_source(binding)

    def test_workspace_and_base_tamper(self):
        for area in ("workspace", "base"):
            binding = self.prepare()
            target = binding.workspace if area == "workspace" else binding.control / "base"
            (target / "a.txt").write_bytes(b"tampered")
            with self.subTest(area=area), self.assertRaises(LedgerError):
                dw.check_snapshot(binding)

    def test_manifest_receipt_tamper_and_strict_json(self):
        for name in ("snapshot.receipt.json", "source.manifest.json", "base.manifest.json"):
            binding = self.prepare()
            path = binding.control / name
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
            self.assertFalse(raw.endswith(b"\n"))
            self.assertEqual(dw.canonical(json.loads(raw)), raw)
            for bad in (raw + b"\n", b'{"files":{},"files":{}}', b'{"x":NaN}', raw.replace(b'"1.0"', b'"9.0"') if b'"1.0"' in raw else b'{}'):
                path.write_bytes(bad)
                with self.subTest(name=name, bad=bad[:20]), self.assertRaises((LedgerError, ValueError, KeyError)):
                    dw.check_snapshot(binding)
            path.write_bytes(raw)
            dw.check_snapshot(binding)

    def test_budgets_equal_and_one_over(self):
        self.put("a.txt", b"abcde")
        dw.check_snapshot(self.prepare(limits=dw.SnapshotLimits(1, 5, 5)))
        for limits in (dw.SnapshotLimits(1, 4, 5), dw.SnapshotLimits(1, 5, 4)):
            with self.subTest(limits=limits), self.assertRaises(LedgerError):
                self.prepare(limits=limits)
        with self.assertRaises(LedgerError):
            self.prepare(["a.txt", "other.txt"], limits=dw.SnapshotLimits(1))
        for limits in (dw.SnapshotLimits(10_001), dw.SnapshotLimits(max_bytes=100 * 1024 * 1024 + 1),
                       dw.SnapshotLimits(max_file_bytes=1024 * 1024 + 1), dw.SnapshotLimits(True), dw.SnapshotLimits(0)):
            with self.subTest(limits=limits), self.assertRaises(LedgerError):
                self.prepare(limits=limits)

    def test_inventory_includes_hidden_ignored_and_refuses_extra_empty_dirs(self):
        binding = self.prepare()
        (binding.workspace / ".hidden").write_bytes(b"hidden")
        (binding.workspace / "ignored.txt").write_bytes(b"not ignored by inventory")
        self.assertEqual(set(dw.inventory(binding.workspace)["files"]), {"a.txt", ".hidden", "ignored.txt"})
        (binding.workspace / "empty").mkdir()
        with self.assertRaises(LedgerError):
            dw.inventory(binding.workspace)

    def test_incomplete_inventory_is_rejected(self):
        binding = self.prepare()
        real = os.scandir
        def denied(path):
            if Path(path) == binding.workspace:
                raise PermissionError("fixture cannot enumerate")
            return real(path)
        with patch.object(dw.os, "scandir", side_effect=denied), self.assertRaises(OSError):
            dw.inventory(binding.workspace)

    def test_hardlinks_source_and_worker_rejected(self):
        outside = self.root / "canary"
        outside.write_bytes(b"keep")
        os.link(outside, self.repo / "linked.txt")
        with self.assertRaises(LedgerError):
            self.prepare(["linked.txt"])
        binding = self.prepare()
        os.link(outside, binding.workspace / "linked.txt")
        with self.assertRaises(LedgerError):
            dw.inventory(binding.workspace)
        with self.assertRaises(LedgerError):
            dw.cleanup_snapshot(binding, apply=True, state="FAILED", expired=True, tree_empty=True)
        self.assertEqual(outside.read_bytes(), b"keep")

    def test_symlinks_at_root_and_depth_rejected_without_skips(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "canary.txt").write_bytes(b"keep")
        for relative, directory in (("file-link", False), ("deep-link", True), ("d/deep-link", True)):
            alias = self.repo / relative
            alias.parent.mkdir(exist_ok=True)
            alias.symlink_to(outside if directory else outside / "canary.txt", target_is_directory=directory)
            with self.subTest(relative=relative), self.assertRaises(LedgerError):
                self.prepare([relative + "/canary.txt" if directory else relative])
        alias = self.root / "source-alias"
        alias.symlink_to(self.repo, target_is_directory=True)
        with self.assertRaises(LedgerError):
            dw.prepare_snapshot(alias, "run-" + uuid4().hex, ["a.txt"], [],
                                worktree_root=self.root / "w2", runs_root=self.root / "r2")
        binding = self.prepare()
        (binding.workspace / "link").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(LedgerError):
            dw.cleanup_snapshot(binding, apply=True, state="FAILED", expired=True, tree_empty=True)
        self.assertEqual((outside / "canary.txt").read_bytes(), b"keep")

    @unittest.skipUnless(os.name == "nt", "Windows junction fixture")
    def test_junctions_at_source_root_and_depth_and_cleanup(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "canary.txt").write_bytes(b"keep")
        def junction(alias, target):
            alias.parent.mkdir(exist_ok=True)
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(target)],
                           capture_output=True, check=True, timeout=10)
        for relative in ("junction", "d/junction"):
            junction(self.repo / relative, outside)
            with self.assertRaises(LedgerError):
                self.prepare([relative + "/canary.txt"])
        junction(self.root / "source-alias", self.repo)
        with self.assertRaises(LedgerError):
            dw.prepare_snapshot(self.root / "source-alias", "run-" + uuid4().hex, ["a.txt"], [],
                                worktree_root=self.root / "w2", runs_root=self.root / "r2")
        binding = self.prepare()
        junction(binding.workspace / "junction", outside)
        with self.assertRaises(LedgerError):
            dw.cleanup_snapshot(binding, apply=True, state="FAILED", expired=True, tree_empty=True)
        self.assertEqual((outside / "canary.txt").read_bytes(), b"keep")
        run_id = "run-" + uuid4().hex
        junction(binding.runs_root / run_id, outside)
        with self.assertRaises(LedgerError):
            dw.prepare_snapshot(self.repo, run_id, ["a.txt"], [],
                                worktree_root=binding.worktree_root, runs_root=binding.runs_root)
        self.assertFalse((outside / "snapshot.pending").exists())
        self.assertFalse((outside / "snapshot").exists())

    def test_git_metadata_nested_repo_and_storage_boundaries(self):
        self.put("nested/.git", b"not a directory either")
        self.put("nested/a.txt", b"data")
        with self.assertRaises(LedgerError):
            self.prepare(["nested/a.txt"])
        binding = self.prepare()
        (binding.workspace / ".git").mkdir()
        with self.assertRaises(LedgerError):
            dw.inventory(binding.workspace)
        for worker, runs in ((self.repo / "workers", self.root / "runs2"),
                             (self.root / "x", self.root / "x/runs")):
            with self.assertRaises(LedgerError):
                dw.prepare_snapshot(self.repo, "run-" + uuid4().hex, ["a.txt"], [], worktree_root=worker, runs_root=runs)

    def test_source_change_during_copy_prevents_receipt_publication(self):
        real = dw.atomic_write
        def mutate(path, raw):
            real(path, raw)
            if Path(path).name == "a.txt":
                self.put("a.txt", b"changed")
        with patch.object(dw, "atomic_write", side_effect=mutate), self.assertRaises(LedgerError):
            self.prepare()
        self.assertEqual(list((self.root / "runs").rglob("snapshot.receipt.json")), [])

    def test_cleanup_retention_dry_run_and_no_git_commands(self):
        binding = self.prepare()
        eligible = {"state": "FAILED", "expired": True, "tree_empty": True}
        for changes in ({"state": "DELIVERED"}, {"state": "RUNNING"}, {"state": "SUCCEEDED"},
                        {"expired": False}, {"tree_empty": False}, {"active_checks": True}, {"quarantined": True}):
            self.assertFalse(dw.cleanup_snapshot(binding, apply=True, **(eligible | changes))["eligible"])
            self.assertTrue(binding.workspace.exists())
        with patch.object(dw, "_git", side_effect=AssertionError("cleanup cannot call Git")):
            self.assertEqual(dw.cleanup_snapshot(binding, **eligible), {"eligible": True, "removed": False})
            self.assertTrue(binding.workspace.exists())
            # Partial prior deletion may leave empty directories; still safely resumable.
            (binding.workspace / "partially-deleted/empty").mkdir(parents=True)
            self.assertTrue(dw.cleanup_snapshot(binding, apply=True, **eligible)["removed"])
            self.assertEqual(dw.cleanup_snapshot(binding, apply=True, **eligible), {"eligible": True, "removed": False})
        self.assertFalse(binding.workspace.exists())
        self.assertTrue(binding.control.exists())

    def test_workspace_identity_and_binding_paths(self):
        binding = self.prepare()
        with self.assertRaises((LedgerError, OSError)):
            dw.check_snapshot(replace(binding, run_id="run-" + uuid4().hex))
        binding.workspace.rename(binding.workspace.with_suffix(".old"))
        binding.workspace.mkdir()
        with self.assertRaises(LedgerError):
            dw.cleanup_snapshot(binding, apply=True, state="FAILED", expired=True, tree_empty=True)

    def test_inherited_git_environment_is_cleared_and_filters_hooks_not_run(self):
        trap = self.root / "trap"
        self.git("config", "filter.trap.clean", "echo should-not-run > " + str(trap))
        self.put(".gitattributes", b"*.txt filter=trap\n")
        with patch.object(dw.os, "environ", dict(os.environ, GIT_INDEX_FILE=str(self.root / "missing-index"),
                                                GIT_DIR=str(self.root / "missing-git"))):
            dw.check_snapshot(self.prepare())
        self.assertFalse(trap.exists())

    def test_whole_project_expansion_union_and_exclusion_records(self):
        self.put("staged.txt", b"staged")
        self.put("untracked.txt", b"untracked")
        self.put(".env", b"not copied")
        self.git("add", "staged.txt")
        self.git("add", "-f", ".env")
        self.git("rm", "--cached", "other.txt")
        reads, excluded = dw.expand_read_scope(self.repo)
        self.assertIn("other.txt", reads)  # HEAD union index, not index alone
        self.assertIn("staged.txt", reads)
        self.assertNotIn("untracked.txt", reads)
        self.assertEqual(excluded, [{"path": ".env", "reason": "private_or_ai_configuration"}])
        binding = self.prepare(reads, excluded=excluded)
        dw.check_snapshot(binding)
        self.assertEqual(self.load(binding, "source.manifest.json")["excluded"], excluded)

    def test_ignore_rules_changes_invalidate_even_when_selection_stays_allowed(self):
        binding = self.prepare()
        self.put(".gitignore", b"ignored.txt\n# changed rules\n")
        with self.assertRaises(LedgerError):
            dw.check_source(binding)
        self.put(".gitignore", b"ignored.txt\n")
        dw.check_source(binding)
        (self.repo / ".git/info/exclude").write_bytes(b"# changed local excludes\n")
        with self.assertRaises(LedgerError):
            dw.check_source(binding)

    def test_mode_map_and_reparse_attribute(self):
        self.git("update-index", "--chmod=+x", "a.txt")
        if os.name != "nt":
            (self.repo / "a.txt").chmod(0o755)
        binding = self.prepare()
        self.assertEqual(dw.check_snapshot(binding)["modes"]["a.txt"], "100755")
        if os.name != "nt":
            (binding.workspace / "a.txt").chmod(0o644)
            with self.assertRaises(LedgerError):
                dw.check_snapshot(binding)
        from types import SimpleNamespace
        info = (self.repo / "a.txt").stat()
        fake = SimpleNamespace(st_mode=info.st_mode, st_ino=info.st_ino, st_nlink=1, st_file_attributes=0x400)
        with patch.object(Path, "lstat", return_value=fake), self.assertRaises(LedgerError):
            dw._info(self.repo / "a.txt")

    def test_existing_snapshot_and_invalid_ids_do_not_overwrite(self):
        binding = self.prepare()
        receipt = (binding.control / "snapshot.receipt.json").read_bytes()
        with self.assertRaises(LedgerError):
            dw.prepare_snapshot(self.repo, binding.run_id, ["a.txt"], [],
                                worktree_root=binding.worktree_root, runs_root=binding.runs_root)
        self.assertEqual((binding.control / "snapshot.receipt.json").read_bytes(), receipt)
        with self.assertRaises(LedgerError):
            dw.prepare_snapshot(self.repo, "../escape", ["a.txt"], [],
                                worktree_root=binding.worktree_root, runs_root=binding.runs_root)

    def test_windows_short_root_names_are_canonicalized_after_link_checks(self):
        source = self.repo
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            short_name = ctypes.windll.kernel32.GetShortPathNameW
            short_name.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
            short_name.restype = wintypes.DWORD
            output = ctypes.create_unicode_buffer(32768)
            self.assertGreater(short_name(str(source), output, len(output)), 0)
            source = Path(output.value)
        binding = dw.prepare_snapshot(source, "run-" + uuid4().hex, ["a.txt"], [],
                                      worktree_root=self.root / "workers", runs_root=self.root / "runs")
        self.assertEqual(binding.repo, self.repo.resolve())
        self.assertEqual(binding.worktree_root, (self.root / "workers").resolve())
        dw.check_snapshot(binding)


if __name__ == "__main__":
    unittest.main()
