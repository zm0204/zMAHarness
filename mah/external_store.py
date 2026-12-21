"""Host-owned issuance and consumption for offline historical references.

The local state directory is trusted, like the mah ledger. The per-store seal
detects edits to a review (including replaced digests). It cannot authenticate
the operator or defend against replacement/rollback of the entire store.
"""
from contextlib import closing, contextmanager
from dataclasses import asdict
import hmac
import json
from pathlib import Path
import re
import secrets
import sqlite3
import stat

from .context_bundle import _is_link
from .external_import import ImportProposal, ImportReview, Retention, ReviewError
from .ledger import digest, dump, utc_now


_INVALID = "匯入紀錄完整性檢查失敗"
_UNKNOWN = "找不到指定的匯入紀錄"


def _regular(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if _is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ReviewError("不安全的匯入狀態檔")
    return True


@contextmanager
def _transaction(state: Path, *, create=False):
    directory = state / "external-import"
    if create:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not directory.exists():
        raise ReviewError(_UNKNOWN)
    if _is_link(directory.lstat()) or not directory.is_dir():
        raise ReviewError("不安全的匯入狀態目錄")
    path = directory / "reviews.sqlite3"
    if not _regular(path) and not create:
        raise ReviewError(_UNKNOWN)
    for suffix in ("-journal", "-wal", "-shm"):
        _regular(directory / (path.name + suffix))

    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA secure_delete=ON")
        # Take the writer lock *before* checking issuance, even across processes.
        db.execute("BEGIN IMMEDIATE")
        if create:
            db.execute("CREATE TABLE IF NOT EXISTS store (id INTEGER PRIMARY KEY, seed BLOB NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS reviews (
                        review_id TEXT PRIMARY KEY, draft TEXT NOT NULL, sha256 TEXT NOT NULL,
                        approval TEXT, context TEXT, seal BLOB NOT NULL)""")
            if not db.execute("SELECT 1 FROM reviews LIMIT 1").fetchone():
                db.execute("INSERT OR IGNORE INTO store VALUES (1, ?)", (secrets.token_bytes(32),))
        row = db.execute("SELECT seed FROM store WHERE id=1").fetchone()
        if not row or type(row[0]) is not bytes or len(row[0]) != 32:
            raise ReviewError(_INVALID)
        yield db, row[0]


def _seal(seed, review_id, sha, approval, context):
    return hmac.digest(seed, dump([review_id, sha, approval, context]).encode(), "sha256")


def save_proposal(state, proposal):
    review_id = proposal.preview["review_id"]
    with _transaction(state, create=True) as (db, seed):
        seal = _seal(seed, review_id, proposal.sha256, None, None)
        db.execute("INSERT INTO reviews VALUES (?, ?, ?, NULL, NULL, ?)",
                   (review_id, proposal.canonical_json, proposal.sha256, seal))
    return _preview(proposal)


def _preview(proposal):
    document = proposal.preview
    return dict(sha256=proposal.sha256, quarantined_lines=len(document["quarantine"]), preview=document)


def _load(db, seed, review_id):
    row = db.execute("SELECT draft, sha256, approval, context, seal FROM reviews WHERE review_id=?",
                     (review_id,)).fetchone()
    if not row:
        raise ReviewError(_UNKNOWN)
    draft, sha, approval, context, seal = row
    if (type(draft) is not str or digest(draft) != sha or type(seal) is not bytes
            or (approval is None) != (context is None)
            or not hmac.compare_digest(seal, _seal(seed, review_id, sha, approval, context))):
        raise ReviewError(_INVALID)
    return ImportProposal(draft, sha), context


def _approve(db, seed, proposal, args):
    # Restore only this authenticated, still-pending issuance in a short-lived
    # core ledger. No caller-supplied snapshot or digest can register itself.
    review = ImportReview()
    review._issued.add(args.review_id)
    review._pending[proposal.sha256] = len(proposal.canonical_json)
    approved = review.approve(proposal, reviewed_sha256=args.sha, selected_ids=tuple(args.item),
                              user_confirmed=args.confirm, now=utc_now().isoformat())
    context = dump(asdict(approved))
    receipt = dict(review_id=args.review_id, proposal_sha256=approved.proposal_sha256,
                   approved_at=approved.approved_at, selected_ids=args.item,
                   context_sha256=digest(context))
    approval = dump(receipt)
    seal = _seal(seed, args.review_id, proposal.sha256, approval, context)
    result = db.execute("""UPDATE reviews SET approval=?, context=?, seal=?
                           WHERE review_id=? AND approval IS NULL""",
                        (approval, context, seal, args.review_id))
    if result.rowcount != 1:
        raise ReviewError("已核准的草案不可重播")
    return receipt


def review_command(state, args):
    if not re.fullmatch("[0-9a-f]{32}", args.review_id):
        raise ReviewError(_UNKNOWN)
    with _transaction(state) as (db, seed):
        proposal, context = _load(db, seed, args.review_id)
        if args.action == "cleanup":
            meta = proposal.preview["retention"]
            retention = Retention(meta["created_at"], meta["expires_at"], meta["protected"])
            due = retention.cleanup_due(utc_now().isoformat(), task_finished_at=args.task_finished_at)
            if due and args.apply:
                db.execute("DELETE FROM reviews WHERE review_id=?", (args.review_id,))
            return dict(review_id=args.review_id, protected=retention.protected,
                        cleanup_due=due, removed=due and args.apply)
        if args.action == "export":
            if context is None:
                raise ReviewError("尚未核准匯入")
            return dict(notice="不可信的歷史參考，唯讀且不具任何授權效力", context_sha256=digest(context),
                        context=json.loads(context))
        if context is not None:
            raise ReviewError("已核准的草案不可重播")
        if args.action == "preview":
            return _preview(proposal)
        if args.action == "approve":
            return _approve(db, seed, proposal, args)
        raise ReviewError("未知的匯入操作")
