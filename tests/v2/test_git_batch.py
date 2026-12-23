"""Batched Git queries: same results and refusals, without one process per file."""
from hashlib import sha1, sha256
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from mah import delegate_workspace as dw, delivery_artifact as da
from mah.ledger import LedgerError

LIMITS = dw.SnapshotLimits()
NAMES = ("plain.txt", "有 空白/中文 檔名.txt", "é/nested name.txt")


class Pipe:
    """Record how much a check takes from Git's output."""
    def __init__(self, pipe, taken):
        self.pipe, self.taken = pipe, taken

    def __getattr__(self, name):
        return getattr(self.pipe, name)

    def readline(self, size):
        line = self.pipe.readline(size)
        self.taken.append(("header", len(line)))
        return line

    def read(self, size=-1):
        raw = self.pipe.read(size)
        self.taken.append(("content", len(raw)))
        return raw


class RepoCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(ignore_cleanup_errors=True))).resolve()
        self.repo = self.init("source")

    def init(self, name, *options):
        repo = self.root / name
        repo.mkdir()
        self.git("init", "-q", *options, repo=repo)
        for key, value in (("user.name", "Batch Test"), ("user.email", "batch@example.invalid"),
                           ("core.autocrlf", "false"), ("commit.gpgSign", "false"), ("gc.auto", "0")):
            self.git("config", key, value, repo=repo)
        return repo

    def git(self, *args, data=None, repo=None):
        result = subprocess.run(["git", "-C", str(repo or self.repo), *args], input=data, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        return result.stdout

    def put(self, path, raw, repo=None):
        target = (repo or self.repo) / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)

    def commit(self, files, repo=None):
        for path, raw in files.items():
            self.put(path, raw, repo)
        self.git("add", "-A", repo=repo)
        self.git("commit", "-qm", "change", repo=repo)

    def source(self, paths, writes=None, repo=None, limits=LIMITS):
        return dw._source(repo or self.repo, paths, writes or {}, limits)

    def object_file(self, raw):
        oid = self.git("hash-object", "--stdin", data=raw).decode().strip()
        path = self.repo / ".git/objects" / oid[:2] / oid[2:]
        path.chmod(0o644)
        return path

    def count(self, function, *args):
        """Every Git process, started through run() or Popen()."""
        popen, started = subprocess.Popen, []

        class Counted(popen):
            def __init__(self, argv, *args, **kwargs):
                started.append(argv)
                super().__init__(argv, *args, **kwargs)

        with patch("subprocess.Popen", Counted):
            result = function(*args)
        return len(started), result

    def per_file(self, paths, repo=None):
        """What one Git command per question reports; the reference for the batched answer."""
        repo = repo or self.repo
        ask = lambda *args: self.git(*args, repo=repo)
        tables = {"head": {}, "index": {}}
        for row in ask("ls-tree", "-rz", "--full-tree", "HEAD").split(b"\0")[:-1]:
            meta, name = row.split(b"\t", 1)
            mode, _, oid = meta.decode().split()
            tables["head"][name.decode()] = {"mode": mode, "oid": oid}
        for row in ask("ls-files", "--stage", "-z").split(b"\0")[:-1]:
            meta, name = row.split(b"\t", 1)
            mode, oid, _ = meta.decode().split()
            tables["index"][name.decode()] = {"mode": mode, "oid": oid}
        state = {"source_head": ask("rev-parse", "--verify", "HEAD").decode().strip(),
                 "head_tree": ask("rev-parse", "HEAD^{tree}").decode().strip(),
                 "index_tree_sha256": dw._digest(tables["index"]),
                 "git_object_format": ask("rev-parse", "--show-object-format").decode().strip()}
        files = {}
        for path in paths:
            files[path] = {}
            for label, table in tables.items():
                item = table.get(path)
                if item:
                    blob = ask("cat-file", "blob", item["oid"])
                    self.assertEqual(len(blob), int(ask("cat-file", "-s", item["oid"])))
                    item = item | {"sha256": sha256(blob).hexdigest(), "bytes": len(blob)}
                files[path][label] = item
        return state, files

    def assert_same(self, paths, writes=None, repo=None):
        observed, _, _ = self.source(paths, writes, repo)
        state, files = self.per_file([*paths, *(writes or {})], repo)
        self.assertEqual({key: observed[key] for key in state}, state)
        self.assertEqual({p: {k: r[k] for k in ("head", "index")} for p, r in observed["files"].items()}, files)
        return observed


class SourceBatchTests(RepoCase):
    def test_process_count_does_not_grow_with_files(self):
        self.commit({f"file{n}.txt": f"committed {n}\n".encode() for n in range(200)})
        for n in range(0, 200, 2):
            self.put(f"file{n}.txt", f"staged {n}\n".encode())
        self.git("add", "-A")
        counts = [self.count(self.source, [f"file{n}.txt" for n in range(size)])[0] for size in (3, 30, 200)]
        self.assertEqual(len(set(counts)), 1, counts)
        self.assertLessEqual(counts[0], 7)  # One more when a global core.excludesFile is configured.

    def test_whole_project_selection_does_not_grow_with_files(self):
        self.commit({f"file{n}.txt": b"x\n" for n in range(40)} | {"logs/old.log": b"tracked\n", "CLAUDE.md": b"x\n"})
        self.commit({".gitignore": b"*.log\n"})
        count, (included, excluded) = self.count(dw.expand_read_scope, self.repo)
        self.assertLessEqual(count, 6)
        self.assertEqual(included, sorted([".gitignore", *(f"file{n}.txt" for n in range(40))]))
        self.assertEqual(excluded, [{"path": "CLAUDE.md", "reason": "private_or_ai_configuration"},
                                    {"path": "logs/old.log", "reason": "ignored"}])

    def test_same_as_one_command_per_file(self):
        self.commit(dict.fromkeys(NAMES, b"same\n") | {
            "empty.txt": b"", "no newline.txt": b"\xef\xbb\xbfa\r\nb", "both.txt": b"head\n", "head only.txt": b"gone\n"})
        self.git("rm", "-q", "--cached", "head only.txt")
        self.put("index only.txt", b"new\n")
        self.git("add", "index only.txt")
        self.put("both.txt", b"index\n")
        self.git("add", "both.txt")
        self.put("both.txt", b"worktree\n")
        self.put("neither.txt", b"untracked\n")
        paths = [*NAMES, "empty.txt", "no newline.txt", "both.txt", "head only.txt", "index only.txt", "neither.txt"]
        files = self.assert_same(paths, {"created.txt": "create"})["files"]
        self.assertIsNone(files["head only.txt"]["index"])
        self.assertIsNone(files["index only.txt"]["head"])
        self.assertNotEqual(files["both.txt"]["head"], files["both.txt"]["index"])
        self.assertEqual(files["neither.txt"]["head"], files["neither.txt"]["index"])
        self.assertEqual(files["created.txt"], dict(included=False, reason="absent", worktree=None, head=None, index=None))

    def test_unselected_tab_and_newline_names(self):
        self.commit({"plain.txt": b"x\n"})
        self.git("config", "core.protectNTFS", "false")  # Lets Windows Git hold these names in its index.
        oid = self.git("hash-object", "-w", "--stdin", data=b"odd\n").decode().strip()
        odd = ("tab\tname.txt", "line\nbreak.txt")
        self.git("update-index", "-z", "--index-info", data="".join(f"100644 {oid}\t{p}\0" for p in odd).encode())
        self.git("commit", "-qm", "odd names")
        self.assert_same(["plain.txt"])
        included, excluded = dw.expand_read_scope(self.repo)
        self.assertEqual(included, ["plain.txt"])
        self.assertEqual(excluded, [{"path": p, "reason": "unsafe_path"} for p in sorted(odd)])
        for path in odd:
            with self.assertRaisesRegex(LedgerError, "Unsafe snapshot path"):
                self.source([path])

    def test_sha256_repository(self):
        probe = subprocess.run(["git", "init", "-q", "--object-format=sha256", str(self.root / "probe")],
                               capture_output=True, timeout=30)
        if probe.returncode:
            self.skipTest("Git without SHA-256 repositories")
        repo = self.init("sha256", "--object-format=sha256")
        self.commit(dict.fromkeys(NAMES, b"text\n"), repo)
        self.put("plain.txt", b"staged\n", repo)
        self.git("add", "plain.txt", repo=repo)
        observed = self.assert_same(NAMES, repo=repo)
        self.assertEqual(observed["git_object_format"], "sha256")
        self.assertEqual(len(observed["files"]["plain.txt"]["index"]["oid"]), 64)

    def test_every_check_reads_current_state(self):
        self.commit({"plain.txt": b"one\n"})
        binding = dw.prepare_snapshot(self.repo, "run-" + uuid4().hex, ["plain.txt"], [],
                                      worktree_root=self.root / "workers", runs_root=self.root / "runs")
        excludes = self.root / "excludes"
        excludes.write_bytes(b"*.unrelated\n")
        changes = {
            "worktree": (lambda: self.put("plain.txt", b"two\n"), lambda: self.put("plain.txt", b"one\n")),
            "index": (lambda: self.git("update-index", "--cacheinfo", "100644", self.git(
                "hash-object", "-w", "--stdin", data=b"two\n").decode().strip(), "plain.txt"),
                lambda: self.git("reset", "-q")),
            "head": (lambda: self.git("commit", "-q", "--allow-empty", "-m", "moved"),
                     lambda: self.git("reset", "-q", "--soft", "HEAD~1")),
            "exclude": (lambda: self.put(".git/info/exclude", b"*.other\n"), None),
            "excludesFile": (lambda: self.git("config", "core.excludesFile", str(excludes)),
                             lambda: self.git("config", "--unset", "core.excludesFile")),
            "sparse": (lambda: self.git("config", "core.sparseCheckout", "yes"),
                       lambda: self.git("config", "core.sparseCheckout", "no"))}
        exclude = self.repo / ".git/info/exclude"
        original = exclude.read_bytes() if exclude.exists() else None
        for name, (change, undo) in changes.items():
            with self.subTest(name):
                dw.check_source(binding)
                change()
                with self.assertRaises(LedgerError):
                    dw.check_source(binding)
                if undo:
                    undo()
                elif original is None:
                    exclude.unlink()
                else:
                    exclude.write_bytes(original)
                dw.check_source(binding)

    def test_missing_and_corrupt_objects_stop_the_check(self):
        committed = {"a.txt": b"first\n", "b.txt": b"second\n" * 400}
        self.commit(committed)
        self.source(list(committed))
        for path, raw in committed.items():
            target = self.object_file(raw)
            stored = target.read_bytes()
            for damage in (None, b"", stored[:-8], stored[:len(stored) // 2], b"garbage"):
                with self.subTest(path=path, damage=damage and len(damage)):
                    target.unlink()
                    if damage is not None:
                        target.write_bytes(damage)
                    with self.assertRaisesRegex(LedgerError, "Git query failed"):
                        self.source(list(committed))
                    if damage is not None:
                        target.unlink()
                    target.write_bytes(stored)
            self.source(list(committed))

    def test_valid_blob_under_wrong_id_is_refused(self):
        for fmt in ("sha1", "sha256"):
            with self.subTest(fmt=fmt):
                self.repo = self.init(fmt, "--object-format=" + fmt)
                self.commit({"a": b"alpha", "b": b"bravo"})
                self.source(["a"])
                self.object_file(b"alpha").write_bytes(self.object_file(b"bravo").read_bytes())
                with self.assertRaisesRegex(LedgerError, "Git query failed"):
                    self.source(["a"])

    def test_head_moves_before_listing(self):
        self.commit({"a": b"old"})
        head, tree, oid = self.git("rev-parse", "HEAD", "HEAD^{tree}", "HEAD:a").decode().splitlines()
        query = dw._git

        def move(repo, *args, **kwargs):
            if args[0] == "ls-tree":
                self.commit({"a": b"new"})
                self.assertEqual(args[-1], tree)
            return query(repo, *args, **kwargs)

        with patch.object(dw, "_git", move):
            observed, _, _ = self.source(["a"])
        self.assertNotEqual(head, self.git("rev-parse", "HEAD").decode().strip())
        self.assertEqual((observed["source_head"], observed["head_tree"]), (head, tree))
        self.assertEqual(observed["files"]["a"]["head"]["oid"], oid)

    def test_non_blob_object_is_refused(self):
        self.commit({"a.txt": b"x\n"})
        tree = self.git("rev-parse", "HEAD^{tree}").decode().strip()
        argv, env = dw._git_command(self.repo, "cat-file", "--batch")
        with self.assertRaisesRegex(LedgerError, "Git query failed"), dw._Blobs(argv, env) as objects:
            objects.read(tree, 1024)

    def test_size_limit_is_checked_before_content(self):
        limit = 100_000
        self.commit({"exact.txt": b"e" * limit, "over.txt": b"o" * (limit + 1), "last.txt": b"l\n"})
        for path in ("exact.txt", "over.txt"):
            self.put(path, b"small\n")
        popen, taken = subprocess.Popen, []

        class Watched(popen):
            def __init__(self, argv, *args, **kwargs):
                super().__init__(argv, *args, **kwargs)
                if "--batch" in argv:
                    self.stdout = Pipe(self.stdout, taken)

        limits = dw.SnapshotLimits(max_file_bytes=limit)
        with patch("subprocess.Popen", Watched):
            observed = self.source(["exact.txt"], limits=limits)[0]["files"]["exact.txt"]
            self.assertEqual((observed["head"]["bytes"], observed["index"]["bytes"]), (limit, limit))
            self.assertEqual(sum(n for kind, n in taken if kind == "content"), limit + 1)  # Trailing LF.
            self.assertLessEqual(max(n for _, n in taken), 65536)
            taken.clear()
            with self.assertRaisesRegex(LedgerError, "exceeds snapshot file budget"):
                self.source(["last.txt", "over.txt"], limits=limits)
        # Nothing is read after the header that reports the oversized blob.
        self.assertEqual([kind for kind, _ in taken].count("header"), 2)
        self.assertEqual(taken[-1][0], "header")

    def test_replacement_objects_are_ignored(self):
        self.commit({"a.txt": b"real\n"})
        real = self.git("rev-parse", "HEAD:a.txt").decode().strip()
        fake = self.git("hash-object", "-w", "--stdin", data=b"fake\n").decode().strip()
        self.git("replace", real, fake)
        self.assertEqual(self.git("cat-file", "blob", real), b"fake\n")
        self.assertEqual(self.source(["a.txt"])[0]["files"]["a.txt"]["head"]["sha256"], sha256(b"real\n").hexdigest())


class BlobProcessTests(unittest.TestCase):
    OID = sha1(b"blob 3\0abc", usedforsecurity=False).hexdigest()

    def read(self, script, limit=100, count=1):
        script = "import sys, time\nout = sys.stdout.buffer\nask = sys.stdin.buffer.readline\n" + script
        with dw._Blobs([sys.executable, "-I", "-c", script], None) as objects:
            self.objects = objects
            return [objects.read(self.OID, limit) for _ in range(count)]

    def test_replies_must_be_complete_and_exact(self):
        header = f"{self.OID} blob 3\\n"
        good = f"ask(); out.write(b'{header}abc\\n'); out.flush()\n"
        self.assertEqual(self.read(good * 2 + "ask()", count=2), [b"abc", b"abc"])
        for script in ("ask()", f"ask(); out.write(b'{self.OID} missing\\n')", f"ask(); out.write(b'{header}ab')",
                       f"ask(); out.write(b'{header}abc')", f"ask(); out.write(b'{header}abcd')",
                       f"ask(); out.write(b'{'b' * 40} blob 3\\nabc\\n')", f"ask(); out.write(b'{self.OID} blob -1\\n')",
                       good + "ask(); sys.exit(1)"):
            with self.subTest(script=script), self.assertRaisesRegex(LedgerError, "Git query failed"):
                self.read(script)
            self.assertIsNotNone(self.objects.process.returncode)

    def test_timeout_stops_the_check(self):
        for script in ("time.sleep(60)", f"ask(); out.write(b'{self.OID} blob 3\\na'); out.flush(); time.sleep(60)",
                       f"ask(); out.write(b'{self.OID} blob 3\\nabc\\n'); out.flush(); time.sleep(60)"):
            with self.subTest(script=script), patch.object(dw, "GIT_TIMEOUT", 1):
                started = time.monotonic()
                with self.assertRaises(subprocess.TimeoutExpired):
                    self.read(script)
                self.assertLess(time.monotonic() - started, 20)
                self.assertIsNotNone(self.objects.process.returncode)

    def test_source_check_does_not_hide_a_timeout(self):
        case = RepoCase()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.commit({"a.txt": b"x\n"})
        command = dw._git_command

        def stuck(repo, *args):
            argv, env = command(repo, *args)
            return ([sys.executable, "-I", "-c", "import time; time.sleep(60)"] if args[0] == "cat-file" else argv), env

        original = dw._Blobs.read

        def read(objects, *args):
            with patch.object(dw, "GIT_TIMEOUT", 1):
                return original(objects, *args)

        with patch.object(dw, "_git_command", stuck), patch.object(dw._Blobs, "read", read), \
             self.assertRaises(subprocess.TimeoutExpired):
            case.source(["a.txt"])


class PrivateStoreBatchTests(RepoCase):
    # Looks like import commands, to prove lengths and not content delimit a blob.
    FILES = {"a.txt": b"text\n", "same.txt": b"text\n", "empty.txt": b"", "crlf.txt": b"a\r\nb",
             "commands.txt": b"\ndone\nblob\nmark :1\ndata 3\nget-mark :9\n", "中文/有 空白.txt": "內容\n".encode()}

    def archive(self, files, name="files"):
        root = self.root / name
        for path, raw in files.items():
            self.put(path, raw, root)
        return root, {"files": {p: dw._entry(raw) for p, raw in files.items()}}, dict.fromkeys(files, "100644")

    def test_tree_is_the_one_git_builds_from_the_same_files(self):
        self.commit(self.FILES)
        store = da._Git(self.root / "store")
        tree, _ = store.tree(*self.archive(self.FILES), "base")
        self.assertEqual(tree, self.git("rev-parse", "HEAD^{tree}").decode().strip())
        for path, raw in self.FILES.items():
            oid = self.git("rev-parse", "HEAD:" + path).decode().strip()
            self.assertEqual(store.run("cat-file", "blob", oid), raw)
        root, manifest, modes = self.archive({"later.txt": b"later\n"}, "later")
        reused, _ = store.tree(root, manifest, modes, "base")
        self.assertEqual(reused, da._Git(self.root / "fresh").tree(root, manifest, modes, "base")[0])
        empty, _ = store.tree(self.root, {"files": {}}, {}, "nothing")
        self.assertEqual(empty, store.env["GIT_ATTR_SOURCE"])

    def roundtrip(self, files, name):
        root, manifest, modes = self.archive(files, name)
        store = da._Git(self.root / (name + "-store"))
        base, _ = store.tree(root, manifest, modes, "base")
        changed = files | {"a.txt": b"changed\n"}
        target_root, target, _ = self.archive(changed, name + "-changed")
        tree, _ = store.tree(target_root, target, modes, "candidate")
        patch_bytes = da._diff(store, base, tree, {"a.txt": {}}, da.DeliveryLimits())
        return da._roundtrip(self.root / (name + "-roundtrip"), root, manifest, target, modes, modes, patch_bytes, tree)

    def test_roundtrip_process_count_does_not_grow_with_files(self):
        few, result = self.count(self.roundtrip, self.FILES, "few")
        self.assertTrue(result["verified"])
        many, result = self.count(self.roundtrip, self.FILES | {f"{n}.txt": b"%d\n" % n for n in range(40)}, "many")
        self.assertTrue(result["verified"])
        self.assertEqual(few, many)

    def test_changed_or_missing_bytes_stop_the_import(self):
        root, manifest, modes = self.archive(self.FILES)
        store = da._Git(self.root / "store")
        self.put("same.txt", b"other\n", root)
        with self.assertRaisesRegex(LedgerError, "changed before Git import"):
            store.tree(root, manifest, modes, "base")
        (root / "same.txt").unlink()
        with self.assertRaisesRegex(LedgerError, "changed before Git import"):
            store.tree(root, manifest, modes, "base")

    def test_incomplete_import_and_stuck_read_fail_closed(self):
        root, manifest, modes = self.archive(self.FILES)
        store = da._Git(self.root / "store")
        blobs = da._Git._blobs
        for change in (lambda rows: rows[:-1], lambda rows: rows[1:]):
            with patch.object(da._Git, "_blobs", side_effect=lambda *args: change(list(blobs(*args)))), \
                 self.assertRaisesRegex(LedgerError, "Git"):
                store.tree(root, manifest, modes, "base")
        with patch.object(dw._Blobs, "read", side_effect=subprocess.TimeoutExpired("git", 30)), \
             self.assertRaisesRegex(LedgerError, "private Git timed out"):
            self.roundtrip(self.FILES, "stuck")


if __name__ == "__main__":
    unittest.main()
