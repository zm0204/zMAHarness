"""Read-only connections to the ledger that also work after a process was killed while it wrote.

Every command that only reads uses this one. db.py stays exactly as it was when schema 4 was made, and a test
compares it byte for byte, so the reading side lives here.
"""
from contextlib import closing
from pathlib import Path
import sqlite3

# SQLite says that an unfinished transaction of a process that is gone must be taken back first.
UNFINISHED = {sqlite3.SQLITE_READONLY_ROLLBACK, sqlite3.SQLITE_READONLY_RECOVERY, sqlite3.SQLITE_READONLY_CANTINIT}


class _Reader(sqlite3.Connection):
    """A read-only connection cannot take back what a killed process left half written, so it would fail forever.

    Then SQLite itself does exactly that once, on a second connection, and the same read is repeated. SQLite
    decides under its own exclusive lock whether there is anything to take back. A writer that is still alive
    holds a lock, so its transaction is never touched. Nothing is created, upgraded or written besides.
    """
    source = None

    def execute(self, *args):
        for _ in range(3):  # A writer that commits at this very moment can look the same for an instant.
            try:
                return super().execute(*args)
            except sqlite3.OperationalError as exc:
                if self.source is None or getattr(exc, "sqlite_errorcode", None) not in UNFINISHED:
                    raise
            _finish_recovery(self.source)
        return super().execute(*args)


def _finish_recovery(source):
    """Let SQLite complete its own recovery. mode=rw never creates a file, and this only reads."""
    with closing(sqlite3.connect(source + "?mode=rw", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("SELECT count(*) FROM sqlite_master").fetchone()


def connect_read_only(database):
    """Open an existing Ledger with SQLite mode=ro: it is never created, migrated or written."""
    source = Path(database).resolve().as_uri()
    db = sqlite3.connect(source + "?mode=ro", uri=True, factory=_Reader)
    db.source, db.row_factory = source, sqlite3.Row
    return db
