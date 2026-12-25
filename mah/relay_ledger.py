"""Who holds a relay task, and the append-only history that proves it.

One table in the existing ledger. Every row is appended under the SQLite writer lock, so a takeover and any
step of the previous holder are strictly ordered. Only the digest of a lease is stored. Progress and results
are never copied here: they are read from the working copy and from the delivery ledger.
"""
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
import json
import os
import secrets
from uuid import uuid4

from .db import transaction
from .ledger import (DELEGATE_TEMPLATE, IDENTIFIER, RELAY_EVIDENCE, RELAY_WRITER, LedgerError, bound_scope, dump,
                     timestamp, valid_id)
from .ledger_reader import connect_read_only
from .time_display import display_time

KINDS = {"started", "taken", "rebased", "tested", "noted", "submitted", "reported", "abandoned"}
_TABLE = (
    """CREATE TABLE IF NOT EXISTS relay_events (
        task TEXT NOT NULL, seq INTEGER NOT NULL CHECK (seq > 0), ts TEXT NOT NULL, kind TEXT NOT NULL,
        payload_json TEXT NOT NULL, PRIMARY KEY(task, seq))""",
    *(f"""CREATE TRIGGER IF NOT EXISTS relay_events_no_{action.lower()} BEFORE {action} ON relay_events
        BEGIN SELECT RAISE(ABORT, 'relay history is append-only'); END""" for action in ("UPDATE", "DELETE")),
)
_turn = ContextVar("relay_turn", default=None)


class Replaced(LedgerError):
    """The caller no longer holds the task. Nothing was changed."""

    def __init__(self, view, *, race=False):
        what = (f"剛剛已經由 {view.controller} 接走" if race else f"這個任務現在由 {view.controller} 負責")
        super().__init__(10, f"{what}（第 {view.turn} 棒，{display_time(view.since)}）。這次沒有改變任何東西")
        self.view = view


@dataclass(frozen=True)
class View:
    task_id: str
    seq: int
    turn: int
    controller: str
    since: str
    lease_sha256: str
    copy: str
    start: dict
    turns: tuple
    tested: dict | None
    noted: dict | None
    submitted: dict | None
    reported: dict | None
    rebases: tuple
    abandoned: dict | None

    @property
    def number(self):
        """Which starting point is in use. The first one is recorded with the start itself."""
        return len(self.rebases) + 1

    def baseline_sha256(self, number):
        return (self.rebases[number - 2] if number > 1 else self.start)["baseline_sha256"]

    def holds(self, lease):
        return isinstance(lease, str) and compare_digest(sha256(lease.encode()).hexdigest(), self.lease_sha256)


def key(task_id):
    # The task folder ignores case on Windows, so the history must as well.
    return task_id.casefold() if os.name == "nt" else task_id


def new_lease(turn):
    return f"{turn}.{secrets.token_hex(8)}"


def lease_digest(lease):
    return sha256(lease.encode()).hexdigest()


def _rows(db, where="", values=()):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='relay_events'").fetchone():
        return []
    return db.execute("SELECT task, seq, ts, kind, payload_json FROM relay_events" + where + " ORDER BY task, seq",
                      values).fetchall()


def _project(rows):
    turns, latest, rebases = [], {}, []
    try:
        for number, row in enumerate(rows, 1):
            payload = json.loads(row["payload_json"])
            if row["seq"] != number or row["kind"] not in KINDS or (row["kind"] == "started") != (number == 1):
                raise ValueError
            if "abandoned" in latest:  # Nothing can follow the end.
                raise ValueError
            if row["kind"] in ("started", "taken"):
                if payload["turn"] != len(turns) + 1:
                    raise ValueError
                turns.append({name: payload[name] for name in ("turn", "controller", "copy", "lease_sha256")}
                             | {"since": row["ts"], "carried": payload.get("carried"), "seq": number})
            if row["kind"] == "rebased":
                if payload["number"] != len(rebases) + 2 or payload["turn"] != len(turns):
                    raise ValueError
                rebases.append(payload | {"ts": row["ts"]})
                turns[-1]["copy"] = payload["copy"]
                # Everything proved about the old starting point ends here, in the same recorded step.
                for name in ("tested", "submitted", "reported"):
                    latest.pop(name, None)
            latest[row["kind"]] = payload | {"seq": number, "ts": row["ts"]}
        start, last = latest["started"], turns[-1]
        return View(start["task_id"], len(rows), last["turn"], last["controller"], last["since"],
                    last["lease_sha256"], last["copy"], start, tuple(turns),
                    *(latest.get(name) for name in ("tested", "noted", "submitted", "reported")), tuple(rebases),
                    latest.get("abandoned"))
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise LedgerError(20, "接力紀錄不完整或被改過，已停下。請先從備份還原完整帳本") from exc


def read(db, task_id):
    if not valid_id(IDENTIFIER, task_id):
        raise LedgerError(2, "任務代號只能用英數字、底線和連字號，開頭要是英數字")
    rows = _rows(db, " WHERE task=?", (key(task_id),))
    return _project(rows) if rows else None


def load(database, task_id):
    with closing(connect_read_only(database)) as db:
        view = read(db, task_id)
    if view is None:
        raise LedgerError(2, f"找不到接力任務 {task_id}")
    return view


def tasks(database):
    """Every task, newest activity first. A damaged one is reported without hiding the others."""
    groups = {}
    with closing(connect_read_only(database)) as db:
        for row in _rows(db):
            groups.setdefault(row["task"], []).append(row)
    result = []
    for name, rows in groups.items():
        try:
            result.append((rows[-1]["ts"], name, _project(rows)))
        except LedgerError as exc:
            result.append((rows[-1]["ts"], name, exc))
    return [(name, view) for _, name, view in sorted(result, key=lambda item: item[0], reverse=True)]


def _insert(db, task_id, seq, now, kind, payload):
    db.execute("INSERT INTO relay_events VALUES (?,?,?,?,?)", (key(task_id), seq, now, kind, dump(payload)))


def start(ledger, task_id, payload, publish):
    """publish() moves the prepared folder into place under the same writer lock that records the task."""
    with transaction(ledger.database) as db:
        for statement in _TABLE:
            db.execute(statement)
        if read(db, task_id) is not None:
            raise LedgerError(2, f"任務代號 {task_id} 已經用過，請換一個代號")
        publish()
        _insert(db, task_id, 1, timestamp(ledger.clock()), "started", payload)


def take(ledger, observed, payload):
    """Exactly one contender that saw the same turn can win."""
    with transaction(ledger.database) as db:
        current = read(db, observed.task_id)
        if current is None or current.turn != observed.turn:
            raise Replaced(current or observed, race=True)
        _require_not_abandoned(current)
        _insert(db, observed.task_id, current.seq + 1, timestamp(ledger.clock()), "taken", payload)


def _require_not_abandoned(view):
    if view.abandoned:
        raise LedgerError(10, "這個任務已經結束（作者已放棄）")


def _require_holder(db, task_id, lease):
    view = read(db, task_id)
    if view is None:
        raise LedgerError(2, f"找不到接力任務 {task_id}")
    if not view.holds(lease):
        raise Replaced(view)
    _require_not_abandoned(view)
    return view


def append(ledger, task_id, lease, kind, payload):
    with transaction(ledger.database) as db:
        view = _require_holder(db, task_id, lease)
        _insert(db, task_id, view.seq + 1, timestamp(ledger.clock()), kind, payload)


def abandon(ledger, task_id, lease, payload):
    """The last row of a task. Its reference is as unique as that of every other decision of the author."""
    from .delivery_ledger import require_unused_ref

    with transaction(ledger.database) as db:
        view = _require_holder(db, task_id, lease)
        require_unused_ref(db, payload["decision_ref"])
        _insert(db, task_id, view.seq + 1, timestamp(ledger.clock()), "abandoned", payload)


def used_ref(db, ref):
    """Whether the author's decision to give up a relay already used this reference."""
    return any(json.loads(row["payload_json"])["decision_ref"] == ref for row in _rows(db, " WHERE kind='abandoned'"))


@contextmanager
def hold(task_id, lease):
    """Let the delivery ledger recheck the holder inside its own transaction."""
    token = _turn.set((task_id, lease))
    try:
        yield
    finally:
        _turn.reset(token)


def require_turn(db, run_id, task_id):
    """Called by the delivery ledger for every verification and decision on a relay Run."""
    held = _turn.get()
    if held is None or held[0] != task_id:
        raise LedgerError(10, "接力任務的驗收和決定只能用 mah relay")
    view = _require_holder(db, *held)
    if not view.submitted or view.submitted["run_id"] != run_id:
        raise LedgerError(10, "這份成果已經被新的驗收取代")


def submit(ledger, view, lease, content, expires_at, details):
    """Record the local copy step in the existing Run history.

    Nothing is sent to any model, so there is no card for the author to approve. The approval evidence says so.
    Neither the grant nor its card can start a Worker, and no other grant is replaced.
    """
    grant_id, now = uuid4().hex, timestamp(ledger.clock())
    with transaction(ledger.database) as db:
        current = _require_holder(db, view.task_id, lease)
        card_sha = ledger._insert_card(db, content, now, derived=True)
        db.execute("""INSERT INTO grants (grant_id,card_id,repo_root,status,approved_at,approved_via,
                                         approval_evidence,expires_at,allowed_templates,allowed_targets,
                                         max_dispatches,dispatch_scope_json)
                      VALUES (?,?,?,'ACTIVE',?,'codex_prompt',?,?,?,?,1,?)""",
                   (grant_id, content["card_id"], content["repo_root"], now, RELAY_EVIDENCE + view.task_id,
                    expires_at, dump([DELEGATE_TEMPLATE]), dump([RELAY_WRITER]), dump(bound_scope(content, card_sha))))
        _insert(db, view.task_id, current.seq + 1, now, "submitted", details | {
            "card_id": content["card_id"], "card_sha256": card_sha, "grant_id": grant_id, "turn": current.turn})
    return grant_id, card_sha


def bound_task(db, *, run_id=None, delivery_id=None, grant_id=None):
    """The relay task behind a generic command target, or None."""
    if delivery_id is not None:
        row = db.execute("SELECT run_id FROM deliveries WHERE delivery_id=?", (delivery_id,)).fetchone()
        run_id = row[0] if row else None
    if run_id is not None:
        row = db.execute("SELECT grant_id FROM runs WHERE run_id=?", (run_id,)).fetchone()
        grant_id = row[0] if row else None
    row = db.execute("SELECT content_json FROM cards JOIN grants USING(card_id) WHERE grant_id=?",
                     (grant_id,)).fetchone()
    relay = (json.loads(row[0]).get("delivery_scope") or {}).get("relay_task") if row else None
    return relay["task_id"] if relay else None
