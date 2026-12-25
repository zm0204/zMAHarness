"""A writeback changes contents only. Who may use a file is read with the system's own tools before and after."""
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from mah import delegate_workspace as dw, safe_apply as sa
from mah.ledger import LedgerError
import test_safe_apply as base

WINDOWS = os.name == "nt"
USERS, GUESTS = "*S-1-5-11", "*S-1-5-32-546"  # Authenticated Users and the built-in Guests group.
ACCESS, DEFAULT = "system.posix_acl_access", "system.posix_acl_default"


def icacls(path, *args):
    done = subprocess.run(["icacls", str(path), *args], capture_output=True, timeout=30)
    if done.returncode:
        raise AssertionError(done.stdout + done.stderr)
    return done.stdout


def listed(path):
    """What icacls prints for one path, without the path itself."""
    text = icacls(path).decode("mbcs")
    return sorted(line.strip() for line in text.replace(str(path), "", 1).splitlines()[:-2] if line.strip())


def sddl(path):
    """The complete access list as text, inherited marks and protection included, as icacls saves it."""
    with tempfile.TemporaryDirectory() as folder:
        icacls(path, "/save", str(Path(folder, "saved")))
        name, text = Path(folder, "saved").read_bytes().decode("utf-16-le").split("\r\n")[:2]
    assert name.endswith(path.name) and text.startswith("D:"), (name, text)
    return text


def attribute(path, name):
    try:
        return os.getxattr(path, name)
    except OSError:
        return None


def access(path):
    if WINDOWS:
        return listed(path), sddl(path), not path.stat().st_mode & 0o200
    info = path.stat()
    return oct(info.st_mode), info.st_uid, info.st_gid, attribute(path, ACCESS), attribute(path, DEFAULT)


def acl(owner, named, group, mask, other):
    """The kernel's own format: version 2, then (tag, permissions, id) for the owner, one more user and the rest."""
    none = 0xFFFFFFFF
    rows = ((1, owner, none), (2, named[1], named[0]), (4, group, none), (16, mask, none), (32, other, none))
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *row) for row in rows)


class Case(base.SafeApplyTests):
    def setUp(self):
        super().setUp()
        self.addCleanup(lambda: [path.chmod(0o644) for path in self.root.rglob("*") if path.is_file()])

    def tools(self):
        """The fixture allows no other program to start. Reading permissions is not part of what it watches."""
        return patch("subprocess.Popen", self.fx.original_popen)

    def seen(self, *paths):
        with self.tools():
            return {path.relative_to(self.repo).as_posix(): access(path) for path in paths}

    def same_as_made_by_hand(self, path):
        """Compare with a file or folder that the author makes right beside it."""
        beside = path.with_name("beside-" + path.name)
        beside.mkdir() if path.is_dir() else beside.write_bytes(b"x")
        with self.tools():
            self.assertEqual(access(path), access(beside))
        beside.rmdir() if path.is_dir() else beside.unlink()

    def open_project(self):
        """The project lets more people in than the state folder does, with one special rule on each file."""
        if WINDOWS:
            with self.tools():
                icacls(self.repo, "/grant", USERS + ":(OI)(CI)(M)")
                icacls(self.answer, "/grant", GUESTS + ":(R)")
                icacls(self.obsolete, "/inheritance:d")
                icacls(self.obsolete, "/deny", GUESTS + ":(W)")
        else:
            self.repo.chmod(0o755)
            self.answer.chmod(0o664)
            self.obsolete.chmod(0o604)

    def nested(self, path):
        """Install one new file below folders that do not exist yet, with the real primitives."""
        folder = self.root / "state" / "control"
        folder.mkdir(mode=0o700)
        plan = dict(repo=str(self.repo), identity=dw._identity(self.repo), parents={}, files=[])
        sa._stage_parents(folder, self.repo, path, plan["parents"])
        after = sa._stage_file(folder, 0, None, None, "100644", b"data", sa._destination(folder, self.repo, path, plan))
        plan["files"].append(dict(path=path, before=None, after=after,
                                  access=[None, sa.file_access.digest(folder / "new-0")]))
        self.assertEqual(sorted(p.name for p in folder.iterdir()),
                         sorted(["new-0", *(p["stage"] for p in plan["parents"].values() if p["stage"])]))
        sa._install(folder, plan, 0)


# Only the fixture is wanted here, not a second run of its tests.
for name in [name for name in dir(Case) if name.startswith("test_")]:
    setattr(Case, name, None)


class WritebackAccessTests(Case):
    def test_changed_files_keep_their_access_and_new_ones_get_what_the_author_would_get(self):
        self.open_project()
        self.prepare()
        before = self.seen(self.repo, self.answer)
        self.assertEqual(self.apply()["phase"], "applied")
        self.assertEqual(self.answer.read_bytes(), b"42\n")
        self.assertEqual(self.seen(self.repo, self.answer), before)
        self.same_as_made_by_hand(self.created)

    def test_a_protected_list_and_a_read_only_file_stay_as_they_are(self):
        self.open_project()
        if WINDOWS:
            with self.tools():
                icacls(self.answer, "/inheritance:d")
                icacls(self.answer, "/remove", USERS)
        self.answer.chmod(0o444)
        self.prepare()
        before = self.seen(self.answer)
        self.assertEqual(self.apply()["phase"], "applied")
        self.assertEqual(self.answer.read_bytes(), b"42\n")
        self.assertEqual(self.seen(self.answer), before)

    def test_undoing_brings_the_old_access_back(self):
        self.open_project()
        self.prepare()
        before = self.seen(self.repo, self.answer, self.obsolete)
        self.crash(2)  # Right after the changed file arrived. Its access is already the right one.
        self.assertEqual(self.answer.read_bytes(), b"42\n")
        self.assertEqual(self.seen(self.answer), {"answer.txt": before["answer.txt"]})
        self.assertEqual(self.recover()["phase"], "rolled_back")
        self.assertEqual(self.seen(self.repo, self.answer, self.obsolete), before)
        self.original()

    def test_undoing_after_the_last_file_brings_the_old_access_back(self):
        self.open_project()
        self.prepare()
        before = self.seen(self.repo, self.answer, self.obsolete)
        self.crash(4)
        self.same_as_made_by_hand(self.created)
        self.assertEqual(self.recover()["phase"], "rolled_back")
        self.assertEqual(self.seen(self.repo, self.answer, self.obsolete), before)
        self.original()

    def test_access_that_cannot_be_kept_stops_before_anything_is_written(self):
        from mah import file_access

        self.open_project()
        self.prepare()
        before = self.seen(self.repo, self.answer, self.obsolete)
        with patch.object(file_access, "_put" if WINDOWS else "_set", side_effect=PermissionError("denied")), \
                self.assertRaisesRegex(LedgerError, "存取權限"):
            self.apply()
        self.assertEqual(self.status()["phase"], "aborted")
        self.original()
        self.assertEqual(self.seen(self.repo, self.answer, self.obsolete), before)

    def test_access_that_went_wrong_on_the_way_is_undone_and_never_called_a_success(self):
        self.open_project()
        self.prepare()
        before = self.seen(self.repo, self.answer, self.obsolete)
        move = sa._move

        def wrong(source, destination):
            move(source, destination)
            if destination == self.answer and source.name == "new-0":
                if WINDOWS:
                    with self.tools():
                        icacls(self.answer, "/remove", GUESTS)
                else:
                    self.answer.chmod(0o600)
        with patch.object(sa, "_move", side_effect=wrong), self.assertRaises(LedgerError):
            self.apply()
        # A changed mode is somebody else's change on Linux, exactly as before. The writeback did not succeed.
        self.assertEqual(self.status()["phase"], "rolled_back" if WINDOWS else "recovery_required")
        if WINDOWS:
            self.original()
            self.assertEqual(self.seen(self.repo, self.answer, self.obsolete), before)

    def test_access_changed_by_the_author_during_the_writeback_is_not_reverted(self):
        self.open_project()
        self.prepare()
        guard, seen = sa._guard, []

        def late(plan, source, count):
            guard(plan, source, count)
            if not seen:
                seen.append(True)
                if WINDOWS:
                    with self.tools():
                        icacls(self.answer, "/remove", GUESTS)
                else:
                    os.setxattr(self.answer, ACCESS, acl(6, (4242, 4), 6, 6, 4))
        with patch.object(sa, "_guard", side_effect=late), self.assertRaises(LedgerError):
            self.apply()
        self.assertEqual(self.status()["phase"], "rolled_back")
        self.original()

    def test_new_folders_get_what_the_author_would_get(self):
        self.open_project()
        inner = self.repo / "lib"
        inner.mkdir()
        if WINDOWS:
            with self.tools():
                # Rules for the children only, one of them for whoever makes the file.
                icacls(inner, "/grant", GUESTS + ":(OI)(IO)(R)", "*S-1-3-0:(OI)(CI)(IO)(F)")
        self.nested("lib/new/deep/data.txt")
        for path in (inner / "new", inner / "new/deep", inner / "new/deep/data.txt"):
            with self.subTest(path=path.name):
                self.same_as_made_by_hand(path)
        if not WINDOWS:
            self.assertEqual((inner / "new").stat().st_mode & 0o777, 0o777 & ~UMASK)


UMASK = os.umask(0o022)
os.umask(UMASK)


@unittest.skipIf(WINDOWS, "Linux permissions")
class LinuxTests(Case):
    def test_an_access_list_of_its_own_stays(self):
        os.setxattr(self.answer, ACCESS, acl(6, (4242, 6), 4, 6, 0))
        self.prepare()
        before = self.seen(self.answer)
        self.assertIsNotNone(before["answer.txt"][3])
        self.assertEqual(self.apply()["phase"], "applied")
        self.assertEqual(self.seen(self.answer), before)

    def test_new_files_follow_the_umask_the_group_and_the_default_list_of_their_folder(self):
        group = next((g for g in os.getgroups() if g != os.getgid()), None)
        for name, umask in (("plain", 0o002), ("strict", 0o077), ("shared", 0o022), ("listed", 0o022)):
            with self.subTest(name=name):
                inner = self.repo / name
                inner.mkdir()
                if name == "shared":
                    if group is None:
                        continue
                    os.chown(inner, -1, group)
                    inner.chmod(0o2775)
                if name == "listed":
                    os.setxattr(inner, DEFAULT, acl(7, (4242, 7), 5, 7, 5))
                old = os.umask(umask)
                try:
                    self.nested(name + "/new/data.txt")
                    self.same_as_made_by_hand(inner / "new")
                    self.same_as_made_by_hand(inner / "new/data.txt")
                finally:
                    os.umask(old)
                    shutil.rmtree(self.root / "state" / "control")

    def test_a_state_folder_with_a_default_list_does_not_leak_into_the_project(self):
        os.setxattr(self.root / "state", DEFAULT, acl(7, (4242, 7), 5, 7, 5))
        self.prepare()
        before = self.seen(self.answer)
        self.assertEqual(self.apply()["phase"], "applied")
        self.assertEqual(self.seen(self.answer), before)
        self.same_as_made_by_hand(self.created)

    def test_a_file_of_somebody_else_stops_before_anything_is_written(self):
        from mah import file_access

        self.prepare()
        real = file_access._who

        def foreign(path):
            uid, gid = real(path)
            return uid + (Path(path) == self.answer), gid
        with patch.object(file_access, "_who", side_effect=foreign), self.assertRaisesRegex(LedgerError, "擁有者"):
            self.apply()
        self.assertEqual(self.status()["phase"], "aborted")
        self.original()


@unittest.skipUnless(WINDOWS, "Windows permissions")
class WindowsTests(Case):
    def test_an_error_names_the_file(self):
        from mah import file_access

        with self.assertRaises(FileNotFoundError) as caught:
            file_access._raw(self.root / "missing.txt", 4)
        self.assertTrue(caught.exception.filename.endswith("missing.txt"))

    def test_an_integrity_level_of_the_project_stays(self):
        with self.tools():
            icacls(self.repo, "/setintegritylevel", "(OI)(CI)low")
            icacls(self.answer, "/setintegritylevel", "low")
        self.prepare()
        with self.tools():
            before = listed(self.answer)
        self.assertEqual(self.apply()["phase"], "applied")
        with self.tools():
            self.assertEqual(listed(self.answer), before)
            self.assertIn("(NW)", " ".join(before))
            self.assertIn("(NW)", " ".join(listed(self.created)))
        self.same_as_made_by_hand(self.created)


if __name__ == "__main__":
    unittest.main()
