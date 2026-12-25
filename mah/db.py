"""Additive SQLite storage for the offline Grant Ledger."""
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS schema_meta (
        key TEXT PRIMARY KEY, value TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS cards (
        card_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, repo_root TEXT NOT NULL,
        task_key TEXT NOT NULL, trigger_ids TEXT NOT NULL,
        prepare_mode TEXT NOT NULL CHECK (prepare_mode IN ('card', 'prep_then_card', 'explicit')),
        content_json TEXT NOT NULL, content_sha256 TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('PROPOSED', 'APPROVED', 'REJECTED', 'EXPIRED'))
    )""",
    """CREATE TABLE IF NOT EXISTS grants (
        grant_id TEXT PRIMARY KEY, card_id TEXT NOT NULL REFERENCES cards(card_id),
        repo_root TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'standard' CHECK (kind = 'standard'),
        status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'EXHAUSTED', 'EXPIRED', 'CLOSED', 'SUPERSEDED')),
        approved_at TEXT NOT NULL,
        approved_via TEXT NOT NULL CHECK (approved_via IN ('codex_prompt', 'manual_cli', 'windows_gui')),
        approval_evidence TEXT, expires_at TEXT NOT NULL,
        allowed_templates TEXT NOT NULL, allowed_targets TEXT NOT NULL,
        max_dispatches INTEGER NOT NULL CHECK (max_dispatches >= 1),
        used_dispatches INTEGER NOT NULL DEFAULT 0 CHECK (used_dispatches BETWEEN 0 AND max_dispatches),
        max_concurrency INTEGER NOT NULL DEFAULT 1 CHECK (max_concurrency = 1),
        superseded_by TEXT, dispatch_scope_json TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS runs (
        run_id TEXT PRIMARY KEY, grant_id TEXT REFERENCES grants(grant_id),
        parent_run_id TEXT, trigger_id TEXT, template TEXT NOT NULL, adapter TEXT NOT NULL,
        model_requested TEXT NOT NULL, effort_requested TEXT,
        model_observed TEXT, effort_observed TEXT, state TEXT NOT NULL, state_reason TEXT,
        repo_root TEXT NOT NULL, base_commit TEXT,
        workspace_kind TEXT NOT NULL CHECK (
            workspace_kind IN ('read_only', 'worktree', 'disposable_worktree', 'gui_fixed')
        ),
        workspace_path TEXT NOT NULL, task_sha256 TEXT NOT NULL, result_sha256 TEXT,
        conversation_id TEXT, pid INTEGER, cli_version TEXT, created_at TEXT NOT NULL,
        launched_at TEXT, finished_at TEXT, exit_code INTEGER,
        dispatch_consumed INTEGER NOT NULL DEFAULT 1 CHECK (dispatch_consumed IN (0, 1)),
        acceptance_status TEXT NOT NULL DEFAULT 'PENDING'
            CHECK (acceptance_status IN ('PENDING', 'ACCEPTED', 'REJECTED', 'MERGED', 'DISCARDED')),
        acceptance_reason TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS run_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
        ts TEXT NOT NULL, from_state TEXT, to_state TEXT NOT NULL,
        actor TEXT NOT NULL CHECK (actor IN ('mah', 'controller', 'user', 'adapter')),
        detail_json TEXT
    )""",
)

_ID_CHECK = "length({0}) BETWEEN 1 AND 128 AND {0} NOT GLOB '*[^A-Za-z0-9_:-]*' AND substr({0},1,1) GLOB '[A-Za-z0-9]'"
DELIVERY_SCHEMA = (
    f"""CREATE TABLE deliveries (
        delivery_id TEXT PRIMARY KEY NOT NULL CHECK ({_ID_CHECK.format('delivery_id')}),
        run_id TEXT NOT NULL UNIQUE REFERENCES runs(run_id), created_at TEXT NOT NULL,
        receipt_sha256 TEXT NOT NULL CHECK (length(receipt_sha256) = 64
            AND receipt_sha256 NOT GLOB '*[^0-9a-f]*'), UNIQUE(run_id, receipt_sha256)
    )""",
    f"""CREATE TABLE delivery_events (
        delivery_id TEXT NOT NULL REFERENCES deliveries(delivery_id),
        seq INTEGER NOT NULL CHECK (typeof(seq) = 'integer' AND seq > 0),
        operation_id TEXT NOT NULL UNIQUE CHECK ({_ID_CHECK.format('operation_id')}),
        kind TEXT NOT NULL CHECK (kind IN ('sealed','check_started','check_finished','override',
            'verified','decision','invalidated','discarded')),
        actor TEXT NOT NULL CHECK (actor IN ('mah','controller','user')), ts TEXT NOT NULL,
        payload_json TEXT NOT NULL, PRIMARY KEY(delivery_id, seq)
    )""",
    "CREATE INDEX deliveries_run ON deliveries(run_id)",
    *(f"CREATE TRIGGER {table}_no_{action.lower()} BEFORE {action} ON {table} "
      "BEGIN SELECT RAISE(ABORT, 'delivery history is append-only'); END"
      for table in ('deliveries', 'delivery_events') for action in ('UPDATE', 'DELETE')),
    """CREATE TRIGGER schema_v4_no_downgrade BEFORE UPDATE ON schema_meta
       WHEN OLD.key = 'ledger_schema_version' AND OLD.value = '4' AND NEW.value != '4'
       BEGIN SELECT RAISE(ABORT, 'restore the pre-upgrade backup with the old program'); END""",
)


def connect(database):
    db = sqlite3.connect(database)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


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


@contextmanager
def transaction(database, *, foreign_keys=True):
    with closing(connect(database)) as db, db:
        if not foreign_keys:
            db.execute("PRAGMA foreign_keys = OFF")
        db.execute("BEGIN IMMEDIATE")
        yield db


def backup(database, version=1):
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    destination = database.with_name(f"{database.name}.v{version}.bak.{stamp}")
    with NamedTemporaryFile(dir=database.parent, prefix=destination.name + ".", delete=False) as file:
        temporary = Path(file.name)
    try:
        # The migration connection holds the write reservation. A separate reader can
        # copy committed pages (including WAL data) without backing up its own transaction.
        with closing(connect(database)) as source, closing(connect(temporary)) as target:
            source.backup(target)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def _initialize_v3(database, *, observed_workers=()):
    existed = database.exists()
    # Rebuilding the grants CHECK must preserve the runs foreign-key references.
    with transaction(database, foreign_keys=False) as db:
        tables = {row["name"] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )}
        if "schema_meta" in tables:
            version = db.execute(
                "SELECT value FROM schema_meta WHERE key = 'ledger_schema_version'"
            ).fetchone()
            if version is not None:
                if version["value"] not in ("1", "2", "3", "4") or not {"cards", "grants", "runs", "run_events"} <= tables:
                    raise ValueError("Ledger schema is unsupported or incomplete")
                if version['value'] != '4' and _workers(db) != list(observed_workers):
                    raise ValueError('Worker state changed during migration; retry after quiescing writers')
                if version["value"] in ("1", "2"):
                    backup(database, version["value"])
                    if version["value"] == "1":
                        db.execute("ALTER TABLE grants ADD COLUMN dispatch_scope_json TEXT")
                    grant_schema = next(statement for statement in SCHEMA if "CREATE TABLE IF NOT EXISTS grants (" in statement)
                    db.execute(grant_schema.replace("IF NOT EXISTS grants (", "grants_next (", 1))
                    db.execute("INSERT INTO grants_next SELECT * FROM grants")
                    db.execute("DROP TABLE grants")
                    db.execute("ALTER TABLE grants_next RENAME TO grants")
                    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                        raise ValueError("Ledger migration would break existing foreign keys")
                    db.execute("UPDATE schema_meta SET value = '3' WHERE key = 'ledger_schema_version'")
                return
        if tables & {"cards", "grants", "runs", "run_events"}:
            raise ValueError("Existing Ledger tables are missing a migration version")
        if existed or tables:
            backup(database)
        for statement in SCHEMA:
            db.execute(statement)
        db.execute("INSERT INTO schema_meta (key, value) VALUES ('ledger_schema_version', '3')")


def _fingerprint(db):
    return {table: sha256(repr([tuple(row) for row in db.execute(
        f'SELECT * FROM {table} ORDER BY rowid')]).encode()).hexdigest()
        for table in ('cards', 'grants', 'runs', 'run_events')}


def _healthy(db):
    if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or db.execute('PRAGMA foreign_key_check').fetchone():
        raise ValueError('Ledger integrity check failed')


def _workers(db):
    return [tuple(row) for row in db.execute("""SELECT run_id,state,pid FROM runs
        WHERE state IN ('LAUNCHING','RUNNING','TIMED_OUT','SUBMISSION_UNKNOWN')
        OR (state='COLLECTING' AND pid IS NOT NULL) ORDER BY run_id""")]


def initialize(database):
    """Upgrade in a short writer window; never launch/probe/wait for a Worker here.

    Active or uncertain execution must be resolved before upgrading. For 1/2 the
    existing migration commits 3 first, so a failed 4 upgrade leaves a usable 3.
    """
    database = Path(database)
    with transaction(database) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
            for statement in (*SCHEMA, *DELIVERY_SCHEMA):
                db.execute(statement)
            _healthy(db)
            db.execute("INSERT INTO schema_meta VALUES ('ledger_schema_version','4')")
            return
    with closing(connect_read_only(database)) as reader:
        tables = {row[0] for row in reader.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        version = (reader.execute("SELECT value FROM schema_meta WHERE key='ledger_schema_version'").fetchone()
                   if 'schema_meta' in tables else None)
        upgrading = version is not None and version[0] in {'1', '2', '3'} and 'runs' in tables
        observed = _workers(reader) if upgrading else []
    # OS observations are outside the writer transaction. Unknown/reused live
    # PIDs are refused; the SQL identity/state snapshot is checked again below.
    if observed:
        from .process_identity import probe_process
        if any(pid is None or probe_process(pid)[0] != 'gone' for _run, _state, pid in observed):
            raise ValueError('Stop and resolve active or uncertain Workers before migrating')
    _initialize_v3(database, observed_workers=observed)
    with transaction(database) as db:
        version = db.execute("SELECT value FROM schema_meta WHERE key='ledger_schema_version'").fetchone()[0]
        _healthy(db)
        if version == '4':
            required = {'deliveries', 'delivery_events', 'deliveries_run', 'schema_v4_no_downgrade'} | {
                f'{table}_no_{action}' for table in ('deliveries', 'delivery_events') for action in ('update', 'delete')}
            if not required <= {row[0] for row in db.execute('SELECT name FROM sqlite_master')}:
                raise ValueError('Ledger schema 4 is incomplete')
            for statement in DELIVERY_SCHEMA:
                name = statement.split()[2]
                actual = db.execute('SELECT sql FROM sqlite_master WHERE name=?', (name,)).fetchone()[0]
                if ' '.join(actual.split()) != ' '.join(statement.split()):
                    raise ValueError('Ledger schema 4 definition does not match its version')
            return
        if _workers(db) != observed:
            raise ValueError('Worker state changed during migration; retry after quiescing writers')
        before = _fingerprint(db)
        backup(database, 3)
        for statement in DELIVERY_SCHEMA:
            db.execute(statement)
        _healthy(db)
        if _fingerprint(db) != before:
            raise ValueError('Migration changed existing Ledger rows')
        db.execute("UPDATE schema_meta SET value='4' WHERE key='ledger_schema_version'")


def restore_v3(database, original_backup, *, writers_stopped=False):
    """Offline rollback: keep a complete v4 copy, restore v3; never drop history.

    The caller must stop *all* writers/Workers and retain the Run artifact tree,
    then restart using the old program. This API intentionally requires that
    explicit precondition; it does not terminate processes or downgrade in place.
    """
    if writers_stopped is not True:
        raise ValueError('Stop all writers and Workers before restoring a backup')
    database, original_backup = Path(database), Path(original_backup)
    with closing(connect_read_only(original_backup)) as source:
        _healthy(source)
        if source.execute("SELECT value FROM schema_meta WHERE key='ledger_schema_version'").fetchone()[0] != '3':
            raise ValueError('A pre-upgrade v3 backup is required')
        if source.execute("SELECT 1 FROM sqlite_master WHERE name IN ('deliveries','delivery_events')").fetchone():
            raise ValueError('Backup contains delivery history')
        with transaction(database) as current:
            if current.execute("SELECT value FROM schema_meta WHERE key='ledger_schema_version'").fetchone()[0] != '4':
                raise ValueError('Only a v4 Ledger can be rolled back')
            _healthy(current)
            preserved = backup(database, 4)
        with NamedTemporaryFile(dir=database.parent, delete=False) as file:
            temporary = Path(file.name)
        try:
            with closing(connect(temporary)) as target:
                source.backup(target)
            # All writers are stopped by contract; checkpoint before replacing the file.
            with closing(connect(database)) as current:
                if current.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]:
                    raise ValueError('Ledger still has open readers/writers; restore was not applied')
            temporary.replace(database)
        finally:
            temporary.unlink(missing_ok=True)
    return preserved
