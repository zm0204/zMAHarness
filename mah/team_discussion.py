"""Task-local discussion journal for an initialized mah ledger.

The host authenticates the card, Run, controller lease and user approval.
Pass an open mah.db.transaction as db= to couple host checks to a write.
A receipt is final only when that transaction commits. Only give participants
Discussion.summaries/detail, never the host's unfiltered audit view.

The separate head detects truncation, not a replacement of the entire ledger.
All hashes cover canonical UTF-8 JSON. Only partitioned posts and a request digest are journaled.
"""
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
from pathlib import Path
import sqlite3

from .db import transaction
from .handoff_packet import digest as is_digest, identifier, uint
from .ledger import digest, dump, timestamp, utc_now
from .ledger_reader import connect_read_only
from .shared_discussion import Discussion, DiscussionError, _ISSUES, _OUTCOMES


TASK_APPROVAL = "approved-team-task"
TASK_POST = dict(kind="requirement", summary="作者已核准團隊任務", detail="需求全文請見本輪任務。",
                 approval_ref=TASK_APPROVAL)


_CONTROLLER = "controller"
_WORKERS = ("worker-1", "worker-2")
_ROSTER = dump([_CONTROLLER, *_WORKERS])
_SCHEMA = {
    "team_discussions": """CREATE TABLE team_discussions (
        task_id TEXT PRIMARY KEY NOT NULL, card_sha256 TEXT NOT NULL, roster_json TEXT NOT NULL)""",
    "team_discussion_heads": """CREATE TABLE team_discussion_heads (
        task_id TEXT PRIMARY KEY NOT NULL, seq INTEGER NOT NULL, head_sha256 TEXT NOT NULL)""",
    "team_discussion_batches": """CREATE TABLE team_discussion_batches (
        task_id TEXT NOT NULL, first_seq INTEGER NOT NULL, last_seq INTEGER NOT NULL,
        actor TEXT NOT NULL, run_id TEXT UNIQUE, request_sha256 TEXT,
        controller_id TEXT, handoff_epoch INTEGER, PRIMARY KEY(task_id, first_seq))""",
    "team_discussion_audit": """CREATE TABLE team_discussion_audit (
        task_id TEXT NOT NULL, seq INTEGER NOT NULL, audit_json TEXT NOT NULL,
        payload_sha256 TEXT, record_sha256 TEXT NOT NULL, PRIMARY KEY(task_id, seq))""",
    "team_discussion_payloads": """CREATE TABLE team_discussion_payloads (
        task_id TEXT NOT NULL, seq INTEGER NOT NULL, payload_json TEXT NOT NULL, PRIMARY KEY(task_id, seq))""",
}


class IntegrityError(DiscussionError):
    """Stored evidence is inconsistent. Never repair or continue automatically."""


class IncompleteDiscussion(DiscussionError):
    """Only the audit is available after payload removal."""


class StaleHead(DiscussionError):
    """Re-read the discussion before retrying an append."""


class RunConflict(DiscussionError):
    """The same Run cannot identify another submission."""


@dataclass(frozen=True)
class Head:
    seq: int
    sha256: str


@dataclass(frozen=True)
class Receipt:
    head: Head
    refs: tuple[str, ...]


@dataclass(frozen=True)
class Snapshot:
    head: Head
    discussion: Discussion


@dataclass(frozen=True)
class Source:
    actor: str
    run_id: str | None = None
    request_sha256: str | None = None
    controller_id: str | None = None
    handoff_epoch: int | None = None

    def validate(self):
        if self.actor in _WORKERS:
            valid = (identifier(self.run_id) and is_digest(self.request_sha256)
                     and self.controller_id is None and self.handoff_epoch is None)
        elif self.actor == _CONTROLLER:
            valid = (identifier(self.controller_id) and uint(self.handoff_epoch)
                     and self.run_id is None and self.request_sha256 is None)
        else:
            valid = self == Source("user")
        if not valid:
            raise DiscussionError("Invalid discussion source")


@dataclass(frozen=True)
class Audit:
    head: Head
    records: tuple[dict, ...] = field(repr=False)
    sources: tuple[Source, ...]
    missing_refs: tuple[str, ...]
    approved_details: dict = field(default_factory=dict, repr=False, compare=False)
    cleaned_refs: tuple[str, ...] = ()

    @property
    def decisions(self):
        return tuple(r for r in self.records if r["kind"] in _OUTCOMES)

    @property
    def open_disputes(self):
        # Only project verified durable fields. The same issue and outcome
        # definitions drive Discussion.summaries, even when chat has expired.
        closed = {r["parent"] for r in self.decisions}
        return tuple(dict(ref=r["ref"], kind=r["kind"], summary=r["summary"], status=_ISSUES[r["kind"]])
                     for r in self.records if r["kind"] in _ISSUES and r["ref"] not in closed)


@dataclass(frozen=True)
class _Journal:
    audit: Audit
    discussion: Discussion | None
    runs: dict[str, tuple[Source, Receipt]]

    def resume(self):
        if self.discussion is None:
            raise IncompleteDiscussion("Missing temporary payloads. Audit only, cannot resume or append")
        return Snapshot(self.audit.head, self.discussion)


def _check(condition, what):
    if not condition:
        raise IntegrityError(f"Check discussion {what} before continuing")


@contextmanager
def _safe_storage():
    try:
        yield
    except sqlite3.Error as error:
        # SQLite diagnostics can include raw bytes from a rejected text field.
        if (getattr(error, "sqlite_errorcode", 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise StaleHead("Ledger busy. Re-read the discussion and retry") from None
        raise IntegrityError("Check discussion tables and stored data before continuing") from None


@contextmanager
def _writer(database, db):
    with _safe_storage():
        if db is None:
            with transaction(database) as owned:
                yield owned
            return
        if not db.in_transaction:
            raise DiscussionError("An open ledger transaction is required")
        # Even a caller catching the exception and committing other changes
        # must never commit part of this batch. Do not commit the outer work.
        db.execute("SAVEPOINT team_discussion_write")
        try:
            yield db
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK TO team_discussion_write")
                db.execute("RELEASE team_discussion_write")
            raise
        db.execute("RELEASE team_discussion_write")


def _tables(db):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    found = tables.intersection(_SCHEMA)
    _check(not found or found == _SCHEMA.keys(), "tables for missing data")
    return bool(found)


def _decode(raw):
    _check(type(raw) is str, "stored JSON type")
    value = json.loads(raw)
    _check(type(value) is dict and dump(value) == raw, "canonical record data")
    return value


def _advance(head, first, last, source, audit, payload_sha):
    seq = head.seq + 1
    return Head(seq, digest(dump([head.sha256, seq, first, last, asdict(source), audit, payload_sha])))


def _read(db, empty, card):
    """One SQLite snapshot for binding, head, batches, audit and all remaining payloads."""
    try:
        if not _tables(db):
            return None
        return _verify(db, empty, card)
    except IntegrityError:
        raise
    except (ValueError, TypeError, KeyError, IndexError, RecursionError, OverflowError):
        raise IntegrityError("Check discussion records, sources and replay order before continuing") from None


def _verify(db, empty, card):
    task = (empty.task_id,)
    binding = db.execute("SELECT card_sha256, roster_json FROM team_discussions WHERE task_id=?", task).fetchone()
    pin = db.execute("SELECT seq, head_sha256 FROM team_discussion_heads WHERE task_id=?", task).fetchone()
    batches = db.execute("""SELECT first_seq, last_seq, actor, run_id, request_sha256, controller_id, handoff_epoch
                            FROM team_discussion_batches WHERE task_id=? ORDER BY first_seq""", task)
    rows = db.execute("""SELECT seq, audit_json, payload_sha256, record_sha256
                         FROM team_discussion_audit WHERE task_id=? ORDER BY seq""", task)
    payloads = dict(db.execute("SELECT seq, payload_json FROM team_discussion_payloads WHERE task_id=?", task))
    if not binding and not pin:
        _check(not batches.fetchone() and not rows.fetchone() and not payloads, "missing task binding and head")
        return None
    _check(binding and tuple(binding) == (card, _ROSTER), "task, card and roster")
    _check(pin and type(pin[0]) is int, "head position and hash")

    head = _origin(empty.task_id, card)
    records, sources, missing, pairs, runs = [], [], [], [], {}
    for first, last, *fields in batches:
        source = Source(*fields)
        source.validate()
        _check(type(first) is int and type(last) is int and first == head.seq + 1 and first <= last <= pin[0],
               "batch order and head position")
        refs = []
        for seq in range(first, last + 1):
            row = rows.fetchone()
            _check(row and row[0] == seq, "missing or out-of-order audit records")
            _, raw, payload_sha, saved_sha = row
            audit = _decode(raw)
            head = _advance(head, first, last, source, audit, payload_sha)
            _check(head.sha256 == saved_sha and audit["actor"] == source.actor
                   and audit["ref"] == f"{empty.task_id}:{seq}", "audit chain and source")
            payload = {}
            if payload_sha is not None:
                _check(is_digest(payload_sha), "payload hash")
                if seq in payloads:
                    text = payloads.pop(seq)
                    _check(type(text) is str and digest(text) == payload_sha, "temporary payload hash")
                    payload = _decode(text)
                else:
                    missing.append(audit["ref"])
            if not missing:
                pairs.append((audit, payload))
            records.append(audit)
            sources.append(source)
            refs.append(audit["ref"])
        if source.run_id:
            _check(source.run_id not in runs, "duplicate Run")
            runs[source.run_id] = source, Receipt(head, tuple(refs))
    _check(not rows.fetchone() and not payloads, "unmatched audit or temporary records")
    _check(tuple(pin) == (head.seq, head.sha256), "head hash and missing tail")
    # Replay the complete prefix only. Never synthesize a missing body or
    # expose a partial Discussion as a continuation of the recorded history.
    discussion = empty.replay(pairs)
    details = {a["ref"]: p["detail"] for a, p in pairs if a["kind"] in ("requirement", "constraint")}
    from .task_archive import lookup
    archived = lookup(db, empty.task_id)
    cleaned = archived and archived["cleanup"] == "cleaned"
    if cleaned:
        _check(archived["card_sha256"] == card and archived["discussion"]["head"] == asdict(head)
               and len(missing) == archived["payloads"], "retained discussion")
    audit = Audit(head, tuple(records), tuple(sources), () if cleaned else tuple(missing), details,
                  tuple(missing) if cleaned else ())
    return _Journal(audit, None if missing or archived else discussion, runs)


def _origin(task_id, card):
    return Head(0, digest(dump([task_id, card, _CONTROLLER, *_WORKERS])))


def _bodies(bodies):
    if type(bodies) not in (list, tuple) or not bodies or any(type(b) is not dict for b in bodies):
        raise DiscussionError("Expected a nonempty batch of discussion posts")
    # Freeze the submitted fields before waiting for the writer or calling the clock.
    return tuple(b.copy() for b in bodies)


class TeamDiscussion:
    def __init__(self, database, task_id, card_sha256, *, clock=utc_now):
        if not is_digest(card_sha256):
            raise DiscussionError("Invalid discussion card hash")
        self.database = Path(database)
        self._empty = Discussion(task_id, _CONTROLLER, _WORKERS)
        self._card = card_sha256
        self._clock = clock

    def _query(self):
        if not self.database.exists():
            return None
        with _safe_storage(), closing(connect_read_only(self.database)) as db:
            db.execute("BEGIN")
            return _read(db, self._empty, self._card)

    def load(self, *, db=None):
        """Read the verified Snapshot, optionally in the host's ledger transaction."""
        if db is None:
            journal = self._query()
        else:
            if not db.in_transaction:
                raise DiscussionError("An open ledger transaction is required")
            with _safe_storage():
                journal = _read(db, self._empty, self._card)
        return journal.resume() if journal else None

    def audit(self):
        """Return a host-only Audit (including decisions and missing_refs), or None."""
        journal = self._query()
        return journal.audit if journal else None

    def open_disputes(self):
        """Return unresolved issues with pending_controller or pending_user status."""
        audit = self.audit()
        return audit.open_disputes if audit else None

    def create(self, *, db=None):
        """Bind the fixed roster and card once. Reopening never resets history."""
        with _writer(self.database, db) as conn:
            journal = _read(conn, self._empty, self._card)
            if journal:
                return journal.resume().head
            if not _tables(conn):
                for statement in _SCHEMA.values():
                    conn.execute(statement)
            task = self._empty.task_id
            head = _origin(task, self._card)
            conn.execute("INSERT INTO team_discussions VALUES (?,?,?)", (task, self._card, _ROSTER))
            conn.execute("INSERT INTO team_discussion_heads VALUES (?,?,?)", (task, head.seq, head.sha256))
            return head

    def post_worker(self, worker, run_id, bodies, *, expected, db=None):
        if type(worker) is not str or worker not in _WORKERS:
            raise DiscussionError("Unknown Worker")
        bodies = _bodies(bodies)
        # Distinguish even requests which redact to the same stored content.
        try:
            request = digest(dump(bodies))
        except (ValueError, TypeError, RecursionError, OverflowError):
            raise DiscussionError("Invalid Worker submission") from None
        return self._append(Source(worker, run_id, request), bodies, expected, db)

    def post_controller(self, controller_id, handoff_epoch, bodies, *, expected, db=None):
        source = Source(_CONTROLLER, controller_id=controller_id, handoff_epoch=handoff_epoch)
        return self._append(source, _bodies(bodies), expected, db)

    def post_user_decision(self, body, *, expected, db=None):
        """The host must independently verify the author's approval first."""
        return self._append(Source("user"), _bodies([body]), expected, db)

    def _append(self, source, bodies, expected, db):
        source.validate()
        with _writer(self.database, db) as conn:
            journal = _read(conn, self._empty, self._card)
            if not journal:
                raise DiscussionError("Create the discussion before posting")
            snapshot = journal.resume()
            # A lost reply may precede later progress. Return the original
            # receipt, not the current head, before testing the writer's CAS.
            if source.run_id:
                if source.run_id in journal.runs:
                    original, receipt = journal.runs[source.run_id]
                    if original == source:
                        return receipt
                    raise RunConflict("Conflicting Worker Run submission")
                if conn.execute("SELECT 1 FROM team_discussion_batches WHERE run_id=?", (source.run_id,)).fetchone():
                    raise RunConflict("Run already belongs to another discussion")
            if type(expected) is not Head or type(expected.seq) is not int or snapshot.head != expected:
                raise StaleHead("Discussion changed. Re-read the discussion and retry")
            thread = snapshot.discussion
            now = self._clock()
            if type(now) is not datetime or now.utcoffset() is None:
                raise DiscussionError("Aware discussion clock required")
            stamp = timestamp(now)
            if thread.records:
                stamp = max(stamp, thread.records[-1].at)
            at = datetime.fromisoformat(stamp)
            for body in bodies:
                thread = thread.post(thread.task_id, source.actor, at, body)
            records = thread.records[expected.seq:]
            # A masked field can expose another pattern on replay. Never persist
            # an unreplayable batch, even if its initial posts were accepted.
            snapshot.discussion.replay(r.partition() for r in records)
            return _persist(conn, expected, source, records, thread.task_id)


def _persist(db, expected, source, records, task):
    first, last = expected.seq + 1, expected.seq + len(records)
    db.execute("INSERT INTO team_discussion_batches VALUES (?,?,?,?,?,?,?,?)",
               (task, first, last, source.actor, source.run_id, source.request_sha256,
                source.controller_id, source.handoff_epoch))
    head = expected
    for record in records:
        audit, payload = record.partition()
        text = dump(payload) if payload else None
        payload_sha = digest(text) if text else None
        head = _advance(head, first, last, source, audit, payload_sha)
        db.execute("INSERT INTO team_discussion_audit VALUES (?,?,?,?,?)",
                   (task, head.seq, dump(audit), payload_sha, head.sha256))
        if text:
            db.execute("INSERT INTO team_discussion_payloads VALUES (?,?,?)", (task, head.seq, text))
    changed = db.execute("""UPDATE team_discussion_heads SET seq=?, head_sha256=?
                            WHERE task_id=? AND seq=? AND head_sha256=?""",
                         (head.seq, head.sha256, task, expected.seq, expected.sha256))
    if changed.rowcount != 1:
        raise StaleHead("Discussion changed. Re-read the discussion and retry")
    return Receipt(head, tuple(r.ref for r in records))
