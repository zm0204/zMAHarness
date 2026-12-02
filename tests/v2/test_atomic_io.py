import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mah.atomic_io import atomic_write


class AtomicWriteTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory(prefix="mah-atomic-")
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        self.target = self.directory / "value.json"

    def leftovers(self):
        return sorted(item.name for item in self.directory.iterdir() if item.name != self.target.name)

    def test_publishes_bytes_and_replaces_an_existing_file_without_leftovers(self):
        atomic_write(self.target, b"first")
        self.assertEqual(self.target.read_bytes(), b"first")
        atomic_write(str(self.target), b"second\r\nline")
        self.assertEqual(self.target.read_bytes(), b"second\r\nline")
        self.assertEqual(self.leftovers(), [])

    def test_permission_error_is_raised_after_a_single_attempt(self):
        self.target.write_bytes(b"keep")
        with patch("mah.atomic_io.os.open", side_effect=PermissionError(13, "denied")) as opened:
            with self.assertRaises(PermissionError):
                atomic_write(self.target, b"new")
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(self.target.read_bytes(), b"keep")
        self.assertEqual(self.leftovers(), [])

    def test_temporary_file_is_created_exclusively_with_a_random_same_directory_name(self):
        real_open = os.open
        seen = []

        def spy(path, flags, mode=0o777, **kwargs):
            seen.append((Path(path), flags))
            return real_open(path, flags, mode, **kwargs)

        with patch("mah.atomic_io.os.open", side_effect=spy):
            atomic_write(self.target, b"one")
            atomic_write(self.target, b"two")
        self.assertEqual(len(seen), 2)
        for path, flags in seen:
            self.assertEqual(path.parent, self.directory)
            self.assertTrue(path.name.startswith("value.json.") and path.name.endswith(".tmp"))
            for flag in (os.O_CREAT, os.O_EXCL, os.O_WRONLY, getattr(os, "O_BINARY", 0)):
                self.assertEqual(flags & flag, flag)
        self.assertNotEqual(seen[0][0].name, seen[1][0].name)

    def test_failed_replace_removes_the_temporary_file_and_keeps_the_old_content(self):
        self.target.write_bytes(b"keep")
        with patch("pathlib.Path.replace", side_effect=OSError("replace failed")):
            with self.assertRaises(OSError):
                atomic_write(self.target, b"new")
        self.assertEqual(self.target.read_bytes(), b"keep")
        self.assertEqual(self.leftovers(), [])

    def test_failed_fsync_removes_the_temporary_file(self):
        with patch("mah.atomic_io.os.fsync", side_effect=OSError("fsync failed")):
            with self.assertRaises(OSError):
                atomic_write(self.target, b"new")
        self.assertFalse(self.target.exists())
        self.assertEqual(self.leftovers(), [])


if __name__ == "__main__":
    unittest.main()
