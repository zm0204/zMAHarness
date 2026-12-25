"""A process that is killed while it writes the ledger never blocks the commands that only read."""
from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from mah import ledger_reader
from mah.cli import main
from mah.db import transaction
from mah.ledger_reader import connect_read_only
from relay_fixture import REPO, RelayCase

# Runs one relay command. Its own record is in the open transaction, and more pages than SQLite keeps in memory
# force the half finished transaction into the ledger file itself. Then the process is gone, without any cleanup.
KILLED = """
import os, sys
from mah import relay_ledger
real = relay_ledger._insert
def torn(db, *args):
    db.execute("PRAGMA cache_size=2")
    db.execute("PRAGMA cache_spill=1")
    real(db, *args)
    db.execute("UPDATE run_events SET detail_json='never committed'")
    db.execute("CREATE TABLE never_committed (raw BLOB)")
    db.executemany("INSERT INTO never_committed VALUES (?)", [(b"x" * 3000,)] * 200)
    os._exit(77)
relay_ledger._insert = torn
from mah.cli import main
sys.exit(main(sys.argv[1:]))
"""


class UnfinishedLedgerTests(RelayCase):
    def setUp(self):
        super().setUp()
        self.begin()
        self.edit()
        self.do("verify")
        self.run_id = self.view().submitted["run_id"]
        self.ledger = self.state / "ledger.sqlite3"
        self.journal = Path(str(self.ledger) + "-journal")
        self.before = self.ledger.read_bytes()

    def tear(self):
        """Kill `mah relay note` in the middle of its write."""
        done = subprocess.run(
            [sys.executable, "-B", "-c", KILLED, *self.argv("note", "--task-id", "demo", "--lease", self.lease,
                                                            "--todo", "never recorded")],
            env=os.environ | {"PYTHONPATH": str(REPO), "PYTHONIOENCODING": "utf-8"}, cwd=self.root,
            capture_output=True, timeout=120)
        self.assertEqual(done.returncode, 77, done.stderr.decode("utf-8", "replace"))
        self.assertTrue(self.journal.stat().st_size)
        self.assertNotEqual(self.ledger.read_bytes(), self.before)  # Uncommitted pages really are in the file.
        with closing(sqlite3.connect(self.ledger.as_uri() + "?mode=ro", uri=True)) as db, \
                self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
            db.execute("SELECT count(*) FROM runs")

    def shown(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--config", str(self.config), *argv])
        return code, out.getvalue(), err.getvalue()

    def test_every_command_that_only_reads_works_at_once_and_reads_the_last_complete_state(self):
        commands = (("relay", "list"), ("relay", "list", "--all"), ("relay", "status", "--task-id", "demo"),
                    ("relay", "status", "--task-id", "demo", "--lease", self.lease), ("audit", self.run_id, "--json"),
                    ("cleanup",), ("team", "list"), ("joint", "status", "--task-id", "none"))
        wanted = [self.shown(*command) for command in commands]
        self.tear()
        torn = self.ledger.read_bytes(), self.journal.read_bytes()
        for command, (code, out, err) in zip(commands, wanted):
            with self.subTest(command=command[:2]):
                self.ledger.write_bytes(torn[0])
                self.journal.write_bytes(torn[1])
                now = self.shown(*command)
                self.assertEqual(now[0], code, now)
                if command[0] in ("relay", "audit"):
                    self.assertEqual((json.loads(now[1]), now[2]), (json.loads(out), err))
                self.assertNotIn("never", now[1])
                # Exactly the state before the kill, byte for byte. Nothing else was written, upgraded or left.
                self.assertEqual(self.ledger.read_bytes(), self.before)
                self.assertFalse(self.journal.exists())

    def test_the_next_ai_takes_over_with_nothing_but_the_list(self):
        self.tear()
        row, = self.mah("list")["tasks"]
        self.assertIn("--from-turn 1", row["takeover_command"])
        self.assertEqual({c["path"] for c in self.take(1)["changes"]["items"]}, {"src/app.py", "src/new/extra.py"})
        self.assertEqual(self.decide("apply", self.do("report"))["state"], "已寫回")

    def test_without_permission_to_write_the_reason_is_clear_and_nothing_changes(self):
        self.tear()
        torn = self.ledger.read_bytes(), self.journal.read_bytes()
        self.ledger.chmod(0o444)
        self.assertIn("沒有寫入狀態資料夾的權限", self.mah("list", code=2)["error"])
        self.assertEqual((self.ledger.read_bytes(), self.journal.read_bytes()), torn)
        self.ledger.chmod(0o644)
        self.assertEqual(self.mah("list")["tasks"][0]["task_id"], "demo")

    def test_a_writer_that_is_still_alive_is_never_disturbed(self):
        for torn in (False, True):  # Its first pages in the journal only, or a lot of them.
            with self.subTest(torn=torn), patch.object(ledger_reader, "_finish_recovery") as recovery:
                with transaction(self.ledger) as writer:
                    writer.execute("CREATE TABLE later (raw BLOB)")
                    if torn:
                        writer.executemany("INSERT INTO later VALUES (?)", [(b"x" * 3000,)] * 50)
                    self.assertTrue(self.journal.exists())
                    before = self.journal.read_bytes()
                    with closing(connect_read_only(self.ledger)) as db:
                        self.assertEqual(db.execute("SELECT count(*) FROM relay_events").fetchone()[0], 3)
                        self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='later'").fetchone())
                    self.assertEqual(self.mah("list")["tasks"][0]["task_id"], "demo")
                    self.assertEqual(self.journal.read_bytes(), before)
                recovery.assert_not_called()
            with transaction(self.ledger) as writer:  # The writer's own work arrived complete.
                self.assertEqual(writer.execute("SELECT count(*) FROM later").fetchone()[0], 50 * torn)
                writer.execute("DROP TABLE later")

    def test_a_busy_writer_and_a_reader_at_the_same_time(self):
        program = ("import sys, time; from pathlib import Path; from mah.db import transaction\n"
                   "end = time.monotonic() + 4\n"
                   "while time.monotonic() < end:\n"
                   "    with transaction(Path(sys.argv[1])) as db:\n"
                   "        db.execute('CREATE TABLE IF NOT EXISTS busy (n)')\n"
                   "        db.execute('INSERT INTO busy VALUES (1)'); db.execute('INSERT INTO busy VALUES (1)')\n")
        writer = subprocess.Popen([sys.executable, "-B", "-c", program, str(self.ledger)], cwd=REPO,
                                  stderr=subprocess.PIPE)
        reads = 0
        try:
            while writer.poll() is None:
                with closing(connect_read_only(self.ledger)) as db:
                    if db.execute("SELECT 1 FROM sqlite_master WHERE name='busy'").fetchone():
                        self.assertEqual(db.execute("SELECT count(*) FROM busy").fetchone()[0] % 2, 0)
                        reads += 1
        finally:
            error = writer.communicate(timeout=60)[1]
        self.assertEqual((writer.returncode, error), (0, b""))
        self.assertGreater(reads, 20)

    def test_nothing_is_created_and_a_damaged_ledger_still_stops(self):
        missing = self.root / "missing.sqlite3"
        for call in (lambda: connect_read_only(missing), lambda: ledger_reader._finish_recovery(missing.as_uri())):
            with self.assertRaises(sqlite3.OperationalError):
                call()
        self.assertFalse(missing.exists())
        self.tear()
        damaged = b"not a ledger" * 1000
        self.ledger.write_bytes(damaged)
        self.journal.unlink()
        for _ in range(2):
            self.assertIn("帳本", self.mah("list", code=2)["error"])
        self.assertEqual(self.ledger.read_bytes(), damaged)
        self.assertFalse(self.journal.exists())


if __name__ == "__main__":
    unittest.main()
