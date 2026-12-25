"""Old copies and starting points of finished relay tasks, for `mah cleanup`.

Only a task that the author ended, by adopting or by refusing, can be cleaned. Everything else is work in
progress and stays complete, however old it is. The ledger rows, the reports the author saw, their patches and
the lists of given up edits stay for good.

Work that never reached the project is listed first. It is deleted only when the caller repeats the digest of
exactly that list. What is deleted is moved aside in one step before, so an interrupted cleanup never leaves
half of a copy behind that looks like a whole one, and the next cleanup continues.
"""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from uuid import uuid4

from . import delegate_workspace as dw, delivery_artifact as artifact, file_access, relay, relay_copy as copies
from . import relay_ledger as journal, scope_files
from .atomic_io import atomic_write
from .joint_service import status_reader
from .ledger import TERMINAL_STATES, LedgerError
from .ledger_reader import connect_read_only

SHOWN = 20
TRASH, REPORTS = ".deleting", "reports"
_KEPT = ("decisions", TRASH, REPORTS)


def runs_of(db):
    """{run_id: task_id} for every local step that a relay recorded, whatever became of its history."""
    return {row[0]: row[1] for row in db.execute(
        """SELECT run_id, json_extract(content_json,'$.delivery_scope.relay_task.task_id') AS task
           FROM runs JOIN grants USING(grant_id) JOIN cards USING(card_id) WHERE task IS NOT NULL""")}


def _last_event(db, view, runs):
    marks = ",".join("?" * len(runs))
    rows = [db.execute("SELECT max(ts) FROM relay_events WHERE task=?", (journal.key(view.task_id),)).fetchone()[0]]
    if runs:
        rows.append(db.execute(f"SELECT max(ts) FROM run_events WHERE run_id IN ({marks})", runs).fetchone()[0])
    return max(filter(None, rows))


# ---- What would be lost ------------------------------------------------------------------------------
def _written(manager, run_id, applied):
    """{path: sha256} of what the author adopted, or nothing when that cannot be proved."""
    if not applied:
        return {}
    with closing(connect_read_only(manager.database)) as db:
        row = db.execute("SELECT receipt_sha256 FROM deliveries WHERE run_id=?", (run_id,)).fetchone()
    try:
        raw = dw._read(manager._directory(run_id) / "delivery" / run_id, "delivery.receipt.json", 32 * artifact.MIB,
                       check_streams=True)
        if raw is None or row is None or sha256(raw).hexdigest() != row[0]:
            return {}
        return {name.removeprefix("candidate/"): entry["sha256"] for name, entry in json.loads(raw)["files"].items()
                if name.startswith("candidate/")}
    except (OSError, ValueError, KeyError):
        return {}


def _starts(folder, view):
    """{path: digests} of the project content at every recorded starting point."""
    known = {}
    for number in range(1, view.number + 1):
        raw = dw._read(folder, relay._record_name(number), 32 * artifact.MIB, check_streams=True)
        if raw is not None and sha256(raw).hexdigest() == view.baseline_sha256(number):
            for path, entry in json.loads(raw)["files"].items():
                known.setdefault(path, set()).add(entry["sha256"])
    return known


def _contents(root):
    """(files, refused) of one copy. No link is followed, and tool caches are nobody's work."""
    files, refused = {}, []
    for path, reason in copies._walk(root):
        if reason == "cache":
            continue
        found, reason = (None, reason) if reason else copies._raw(root / path, dw.SnapshotLimits().max_bytes)
        if reason:
            refused.append((path, copies.REASONS[reason]))
        else:
            files[path] = sha256(found[0]).hexdigest()
    return files, refused


def _handed_on(view):
    """{copy name: fingerprint} of copies whose complete content went into the next one."""
    passed = [item["previous"] for item in view.rebases] + [turn["carried"] for turn in view.turns if turn["carried"]]
    return {item["copy"]: item["sha256"] for item in passed if item.get("left") == 0}


def unwritten(manager, view, folder, *, applied):
    """[(copy, path, why, digest)] for content that is neither from the project, nor adopted, nor handed on."""
    known, handed = _starts(folder, view), _handed_on(view)
    for path, digest in _written(manager, view.submitted["run_id"], applied).items():
        known.setdefault(path, set()).add(digest)
    rows, places = [], folder / "copies"
    names = {turn["copy"] for turn in view.turns} | {item["previous"]["copy"] for item in view.rebases}
    present = [name for name in names if os.path.lexists(places / name)]
    # The copy in use last comes first. Whatever a later copy still has is not lost with an earlier one.
    for name in sorted(present, key=lambda name: (name != view.copy, -(places / name).lstat().st_ctime_ns, name)):
        root = places / name
        if name != view.copy and handed.get(name) == copies.fingerprint(root):
            continue
        files, refused = _contents(root)
        rows += [(name, path, reason, "") for path, reason in refused]
        rows += [(name, path, "沒有寫回專案的內容", digest) for path, digest in files.items()
                 if digest not in known.get(path, ())]
        for path, digest in files.items():
            known.setdefault(path, set()).add(digest)
    return sorted(rows)


# ---- One task ----------------------------------------------------------------------------------------
def _targets(manager, folder, runs):
    """Every place that belongs to this task alone and can be made again or is no longer needed."""
    found = []
    for child in sorted(folder.iterdir()) if os.path.isdir(folder) else ():
        if child.name in _KEPT or not child.is_dir():
            continue
        inside = sorted(child.iterdir()) if child.name == "copies" and not _is_link(child) else [child]
        for path in inside:
            if not re.fullmatch(r"base(-[0-9]+)?|turn-[0-9]+|\.new" if path.parent != folder else
                                r"base(-[0-9]+)?|copies|tests|acceptance|sealed-work", path.name):
                raise LedgerError(20, "unknown_copy:" + path.name)
        found += inside
    return found + [path for path in map(manager._directory, runs) if os.path.lexists(path)]


def _refusal(manager, view, phase, last, runs, cutoff):
    with closing(connect_read_only(manager.database)) as db:
        states = {run: db.execute("SELECT state FROM runs WHERE run_id=?", (run,)).fetchone()[0] for run in runs}
    if phase in relay.WRITING:
        return "writeback_pending"
    if phase not in relay.FINISHED:
        return "relay_open"
    if any(state not in TERMINAL_STATES for state in states.values()):
        return "run_not_finished"
    return None if last < cutoff else "not_expired"


def _assess(manager, task_id, *, cutoff, confirmed):
    """(entry, view, targets). Reads only."""
    from .cleanup import _scan

    view = journal.load(manager.database, task_id)
    folder = relay._folder(manager, view.task_id)
    with closing(connect_read_only(manager.database)) as db:
        runs = sorted(run for run, task in runs_of(db).items() if task == view.task_id)
        last = _last_event(db, view, runs)
    submission = relay._submission(manager, view)
    phase = submission and submission["phase"]
    entry = dict(task_id=view.task_id, state=relay.LABELS[phase], project=view.start["repo"], last_event_at=last,
                 folder=str(folder), run_ids=runs)
    reason = _refusal(manager, view, phase, last, runs, cutoff)
    targets = _targets(manager, folder, runs)
    places = targets + ([folder / TRASH] if os.path.lexists(folder / TRASH) else [])
    if not places:
        return None, view, []
    sizes = [_scan(path) for path in places]
    entry.update(copies=sum(path.parent.name == "copies" for path in targets), bytes=sum(size for size, _ in sizes))
    if reason is None and any(linked or _is_link(path) for (_, linked), path in zip(sizes, places)):
        reason = "contains_link"
    if reason is None:  # Reading every copy is only worth it when they are about to go.
        rows = unwritten(manager, view, folder, applied=phase == "applied")
        if rows:
            digest = dw._digest([view.task_id, rows])
            entry["unwritten"] = dict(
                items=[dict(copy=name, path=scope_files._shown(path), reason=why) for name, path, why, _ in rows[:SHOWN]],
                omitted=max(0, len(rows) - SHOWN), sha256=digest)
            if digest not in confirmed:
                reason = "relay_unwritten"
                entry["discard_command"] = f"mah cleanup --apply --discard-relay {digest}"
    return entry | dict(action="keep" if reason else "delete", **(dict(reason=reason) if reason else {})), view, targets


def _is_link(path):
    from .cleanup import _is_link

    return _is_link(path)


def _keep_reports(manager, view, folder):
    """The report the author decided on must outlive the Run that produced it."""
    with closing(connect_read_only(manager.database)) as db:
        saved = [json.loads(row["payload_json"]) for row in journal._rows(db, " WHERE task=?", (journal.key(view.task_id),))
                 if row["kind"] == "reported"]
    place = folder / REPORTS
    file_access.folder(place)
    for item in saved:
        sha, run = item["report_sha256"], manager._directory(item["run_id"])
        if (place / f"{sha}.json").is_file():
            continue
        raw = dw._read(run / "relay", sha + ".json", 32 * artifact.MIB, check_streams=True) if (run / "relay").is_dir() else None
        if raw is None or sha256(raw).hexdigest() != sha:
            if view.reported and sha == view.reported["report_sha256"]:
                raise LedgerError(20, "missing_report_pin")
            continue
        patch = run / "delivery" / item["run_id"] / "artifact.patch"
        if patch.is_file():
            atomic_write(place / f"{sha}.patch", patch.read_bytes())
        atomic_write(place / f"{sha}.json", raw)


def _delete(manager, task_id, *, cutoff, confirmed):
    from .cleanup import _delete_tree, _scan

    with relay._locked(manager, task_id, "清理舊副本"):
        entry, view, targets = _assess(manager, task_id, cutoff=cutoff, confirmed=confirmed)
        if entry is None or entry["action"] == "keep":
            return entry
        folder = relay._folder(manager, view.task_id)
        _keep_reports(manager, view, folder)
        trash = folder / TRASH
        trash.mkdir(mode=0o700, exist_ok=True)
        try:
            for path in targets:
                if not (path.is_relative_to(folder) or path.parent == manager.root) or _is_link(path):
                    raise LedgerError(20, "contains_link")
                # A program that still has something open here stops the move, and nothing was deleted yet.
                os.rename(path, trash / f"{uuid4().hex[:8]}-{path.name}")
            if _is_link(trash) or _scan(trash)[1]:
                raise LedgerError(20, "contains_link")
            _delete_tree(trash)
        except OSError as exc:
            return entry | dict(action="keep", reason="delete_failed", delete_error=str(exc))
        if (folder / "copies").is_dir():
            (folder / "copies").rmdir()
        return entry | dict(action="deleted")


def process(manager, *, cutoff, apply, confirmed=()):
    """Entries for the cleanup report, oldest task last. A listing writes nothing."""
    if not journal_exists(manager.database):
        return
    reader = status_reader(manager)
    for name, view in journal.tasks(manager.database):
        entry = dict(task_id=name, action="keep")
        try:
            if isinstance(view, LedgerError):
                raise view
            found, _, _ = _assess(reader, view.task_id, cutoff=cutoff, confirmed=confirmed)
            if found and apply and found["action"] == "delete":
                found = _delete(reader, view.task_id, cutoff=cutoff, confirmed=confirmed)
            if found:
                yield found
            continue
        except (OSError, ValueError, KeyError, TypeError) as exc:
            entry["reason"] = str(exc) or type(exc).__name__
        yield entry


def journal_exists(database):
    with closing(connect_read_only(database)) as db:
        return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='relay_events'").fetchone())


def leftovers(storage, *, cutoff, apply):
    """Folders of a start that was interrupted before anybody saw it. They never held any work."""
    from .cleanup import _delete_tree, _scan

    for path in sorted(Path(storage).glob(".new-*")) if os.path.isdir(storage) else ():
        if _is_link(path) or not path.is_dir():
            continue
        size, linked = _scan(path)
        entry = dict(folder=str(path), bytes=size, state="沒有開始成功")
        if linked or path.stat().st_mtime >= cutoff.timestamp():
            yield entry | dict(action="keep", reason="contains_link" if linked else "not_expired")
            continue
        if apply:
            _delete_tree(path)
        yield entry | dict(action="deleted" if apply else "delete")
