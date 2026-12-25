"""Who may use the working copies of a relay, and the project files after a writeback, read with system tools."""
import os
from pathlib import Path
import unittest

from relay_fixture import RelayCase
from test_writeback_access import GUESTS, USERS, WINDOWS, access, icacls, listed, sddl


class RelayAccessCase(RelayCase):
    def same_as_made_by_hand(self, path):
        beside = path.with_name("beside-" + path.name)
        beside.mkdir() if path.is_dir() else beside.write_bytes(b"x")
        self.assertEqual(access(path), access(beside), path)
        beside.rmdir() if path.is_dir() else beside.unlink()

    def finish(self):
        self.edit()
        self.do("verify")
        self.assertEqual(self.decide("apply", self.do("report"))["state"], "已寫回")


@unittest.skipUnless(WINDOWS, "Windows permissions")
class WindowsCopyTests(RelayAccessCase):
    """Authenticated Users stands in for the group of a sandbox account that the author let into the state folder."""

    def let_in(self):
        icacls(self.home, "/grant", USERS + ":(OI)(CI)(M)")

    def assertOpen(self, *places):
        for place in places:
            for path in (place, *place.rglob("*")):
                self.assertIn("0x1301bf;;;AU)", sddl(path), path)  # Change, exactly as granted.

    def tree(self):
        return self.state / "relay" / "pair-demo"

    def test_every_copy_follows_the_state_folder(self):
        self.let_in()
        self.begin()
        self.assertOpen(self.state / "relay", self.state / "joint-locks")
        self.edit()
        self.do("test")
        self.take(1)
        self.assertOpen(self.state / "relay")
        self.put(self.repo, "docs/author.md", b"later\n")
        self.git("add", "docs/author.md")
        self.do("rebase", "--reason", "go on")
        self.assertEqual(self.view().copy, "base-2")
        self.assertOpen(self.state / "relay", self.state / "joint-locks")

    def test_nobody_gets_in_whom_the_author_did_not_let_in(self):
        self.begin()
        self.take(1)
        for path in self.state.rglob("*"):
            self.assertNotIn(";;;AU)", sddl(path), path)

    def test_a_task_from_an_older_version_is_opened_for_the_next_copy(self):
        self.let_in()
        self.begin()
        self.edit()
        # What mode=0o700 made of these places before. The files in them were closed the same way.
        closed = self.root / "closed"
        closed.mkdir(mode=0o700)
        (closed / "file").touch()
        pattern = {True: closed, False: closed / "file"}
        from mah import file_access
        places = [self.state / "relay", self.state / "joint-locks"]
        for path in [entry for place in places for entry in (place, *place.rglob("*"))]:
            file_access._copy_lists(pattern[path.is_dir()], path)
            self.assertNotIn(";;;AU)", sddl(path))
        old = self.copy
        self.take(1)
        self.assertEqual((self.copy / "src/app.py").read_bytes(), b"VALUE = 2\n")
        self.assertOpen(self.copy, *(self.state / "joint-locks").iterdir())
        for path in (self.state / "relay", self.tree(), self.tree() / "copies", self.state / "joint-locks"):
            self.assertIn(";;;AU)", sddl(path), path)
        self.assertNotIn(";;;AU)", sddl(old))  # What is already there is left as it is.
        self.assertEqual([path.name for path in self.state.rglob("as-*")], [])

    def test_rules_that_the_author_made_for_a_folder_stay(self):
        self.let_in()
        self.begin()
        relay = self.state / "relay"
        icacls(relay, "/inheritance:d")
        icacls(relay, "/remove", USERS)
        icacls(relay, "/grant", GUESTS + ":(R)")
        before = listed(relay), sddl(relay)
        self.take(1)
        self.assertEqual((listed(relay), sddl(relay)), before)

    def test_the_whole_way_to_the_writeback_keeps_the_project_open(self):
        """The case from the review: Authenticated Users may change the project, and still may afterwards."""
        icacls(self.repo, "/grant", USERS + ":(OI)(CI)(M)")
        icacls(self.repo / "src/util.py", "/grant", GUESTS + ":(R)")
        paths = [self.repo / name for name in ("src", "src/app.py", "src/util.py")]
        before = [access(path) for path in paths]
        self.begin()
        self.put(self.copy, "src/util.py", b"def one():\n    return 2\n")
        self.finish()
        self.assertEqual([access(path) for path in paths], before)
        for name in ("src/new", "src/new/extra.py"):
            self.same_as_made_by_hand(self.repo / name)
            self.assertIn("0x1301bf;;;AU)", sddl(self.repo / name))


@unittest.skipIf(WINDOWS, "Linux permissions")
class LinuxCopyTests(RelayAccessCase):
    def test_copies_stay_private_and_new_project_folders_do_not(self):
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        self.begin()
        self.take(1)
        for path in (self.state / "relay", self.state / "relay" / "pair-demo", self.state / "joint-locks"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o700, path)
        self.finish()
        self.assertEqual((self.repo / "src/new").stat().st_mode & 0o7777, 0o755)
        self.assertEqual((self.repo / "src/new/extra.py").stat().st_mode & 0o7777, 0o644)
        for name in ("src/new", "src/new/extra.py"):
            self.same_as_made_by_hand(self.repo / name)


if __name__ == "__main__":
    unittest.main()
