"""Reading several files at once must decide, record and refuse exactly what one at a time does."""
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from mah import delegate_workspace as dw, delivery_artifact as artifact
from mah.ledger import LedgerError

SECRET = "gh" + "p_" + "A" * 36


class InOrderTests(unittest.TestCase):
    def test_results_keep_their_order_and_nothing_runs_afterwards(self):
        started, gate = [], threading.Event()

        def work(number):
            started.append(number)
            if number == 0:
                gate.wait(5)
            elif len(started) > 3:
                gate.set()
            return number * 2
        self.assertEqual(list(dw.in_order(work, range(200))), [n * 2 for n in range(200)])
        self.assertTrue(gate.is_set())  # The first one was still busy while others ran.

        def broken(number):
            started.append(number)
            if number == 40:
                raise LedgerError(20, "forty")
            if number > 40:
                raise LedgerError(20, "later")
            return number
        seen, threads = [], threading.active_count()
        with self.assertRaisesRegex(LedgerError, "forty"):
            for value in dw.in_order(broken, range(10_000)):
                seen.append(value)
        self.assertEqual(seen, list(range(40)))
        started.clear()
        self.assertEqual((started, threading.active_count()), ([], threads))

    def test_a_refusal_of_the_list_itself_comes_after_the_results_before_it(self):
        def names(count, error):
            yield from range(count)
            raise error
        for count in (3, 100):
            for slow in (False, True):
                seen = []
                with self.subTest(count=count, slow=slow), self.assertRaisesRegex(LedgerError, "read" if slow else "list"):
                    def read(number):
                        if slow and number == count - 1:
                            raise LedgerError(20, "read")
                        return number
                    for value in dw.in_order(read, names(count, LedgerError(20, "list"))):
                        seen.append(value)
                self.assertEqual(seen, list(range(count - slow)))

    def test_every_number_of_cores_gives_what_a_plain_loop_gives(self):
        def collect(run, count, stop_list, stop_work):
            """Everything that came out before the end, and the error that ended it."""
            def items():
                for number in range(count):
                    if number == stop_list:
                        raise LedgerError(20, f"list {number}")
                    yield number
                if stop_list == count:
                    raise LedgerError(20, f"list {count}")

            def work(number):
                if number == stop_work:
                    raise LedgerError(20, f"work {number}")
                return number * 3
            seen = []
            try:
                for value in run(work, items()):
                    seen.append(value)
            except LedgerError as exc:
                return seen, str(exc)
            return seen, None

        def plain(function, items):
            for item in items:
                yield function(item)
        for count in (0, 1, 15, 16, 17, 200):
            places = sorted({None, 0, 1, 7, 14, 15, 16, 17, 31, 32, 33, 150, count - 1, count},
                            key=lambda n: -1 if n is None else n)
            places = [n for n in places if n is None or 0 <= n <= count]
            for stop_list in places:
                for stop_work in places:
                    wanted = collect(plain, count, stop_list, stop_work)
                    for workers in range(1, 9):
                        with self.subTest(workers=workers, count=count, stop_list=stop_list, stop_work=stop_work), \
                                patch.object(dw, "WORKERS", workers):
                            self.assertEqual(collect(dw.in_order, count, stop_list, stop_work), wanted)


class SameResultTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "project"
        for number in range(150):
            target = self.repo / f"d{number % 7}/e{number % 3}" / f"f{number:03}.txt"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(f"line {number}\r\nsame\n".encode() * (number % 5))
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        for args in (["config", "core.autocrlf", "false"], ["add", "."],
                     ["-c", "user.name=Fixture", "-c", "user.email=test@example.com", "-c", "commit.gpgSign=false",
                      "commit", "-qm", "base"]):
            subprocess.run(["git", "-C", self.repo, *args], check=True)
        self.paths = sorted(p.relative_to(self.repo).as_posix() for p in self.repo.rglob("*.txt"))
        self.tree = self.root / "tree"
        dw.write_all(self.tree, ((p, (self.repo / p).read_bytes()) for p in self.paths), dict.fromkeys(self.paths, "100644"))

    def both(self, call):
        """The result, or the refusal, with one worker and with several, after forgetting what was already checked."""
        found = []
        for workers in (1, 8):
            dw._plain.clear()
            dw._safe_path.cache_clear()
            with patch.object(dw, "WORKERS", workers):
                try:
                    found.append(call())
                except LedgerError as exc:
                    found.append((exc.code, str(exc)))
        self.assertEqual(found[0], found[1])
        return found[0]

    def test_manifests_sources_and_copies_are_byte_for_byte_the_same(self):
        source = self.both(lambda: [repr(part) for part in dw._source(self.repo, self.paths, {}, dw.SnapshotLimits())])
        self.assertIn("f149.txt", source[0])
        for options in ({}, dict(check_streams=True), dict(include_directories=True)):
            listed = self.both(lambda: repr(dw.inventory(self.tree, **options)))
            self.assertIn("f149.txt", listed)
        manifest, modes = dw.inventory(self.tree), dict.fromkeys(self.paths, "100644")
        numbers = iter(range(10))

        def copied():
            target = self.root / f"copy{next(numbers)}"
            artifact._copy(self.tree, target, manifest, modes, dw.SnapshotLimits())
            return {p.relative_to(target).as_posix(): p.read_bytes() for p in target.rglob("*") if p.is_file()}
        self.assertEqual(self.both(copied).keys(), set(self.paths))

        def rebuilt():
            root = self.root / f"git{next(numbers)}"
            store = artifact._Git(root)
            tree, _ = store.tree(self.tree, manifest, modes, "all")
            place = root / "files"
            place.mkdir()
            return tree, artifact._materialize(store, tree, place), dw.inventory(place)
        self.assertEqual(self.both(rebuilt)[2], manifest)

    def test_the_first_bad_file_is_the_one_that_is_reported(self):
        first, later = self.tree / self.paths[60], self.tree / self.paths[100]
        good = first.read_bytes()
        later.write_bytes(b"\xff\xfe binary")
        with self.assertRaises(UnicodeDecodeError):
            dw.inventory(self.tree)
        first.write_bytes(SECRET.encode())
        self.assertIn("without secrets", self.both(lambda: dw.inventory(self.tree))[1])
        first.write_bytes(b"x" * (1024 * 1024 + 1))
        self.assertIn("byte budget", self.both(lambda: dw.inventory(self.tree))[1])
        first.write_bytes(good)
        later.unlink()
        (later.parent / ".env").write_bytes(b"A=1\n")
        self.assertIn("Excluded path", self.both(lambda: dw.inventory(self.tree))[1])
        self.assertIn("aggregate budget", self.both(lambda: dw.inventory(self.tree, dict(max_files=30)))[1])
        self.assertIn("aggregate budget", self.both(lambda: dw.inventory(self.tree, dict(max_bytes=100)))[1])

    def test_a_pass_is_remembered_only_for_the_same_bytes_and_the_same_rule(self):
        path = self.paths[10]
        dw._read(self.tree, path)
        with patch.object(dw, "SECRET_TEXT", dw.re.compile("line")), self.assertRaises(LedgerError):
            dw._read(self.tree, path)
        (self.tree / path).write_bytes((self.tree / path).read_bytes() + SECRET.encode())
        for _ in range(2):  # A refusal is worked out again every time.
            with self.assertRaises(LedgerError):
                dw._read(self.tree, path)

    def test_a_link_anywhere_is_still_refused(self):
        outside = self.root / "outside"
        outside.mkdir()
        link = self.tree / "d3" / "linked"
        try:
            import _winapi
            _winapi.CreateJunction(str(outside), str(link))
        except ImportError:
            link.symlink_to(outside, target_is_directory=True)
        self.assertIn("refuses links", self.both(lambda: dw.inventory(self.tree))[1])


if __name__ == "__main__":
    unittest.main()
