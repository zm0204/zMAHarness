"""Read-only recovery of an integration proposal committed just before a cache write."""
from contextlib import closing
import json
import re

from . import candidate_review, collaboration, joint_checkpoint
from .ledger import LedgerError, _integration_origin, digest, dump, path_identity, timestamp, workspace_binding
from .ledger_reader import connect_read_only


def _require(ok):
    if not ok:
        raise LedgerError(10, "Conflicting integration proposal. Inspect the ledger and sealed review")


def _candidate(db, state, task_id):
    # Also catch a damaged task key on a linked proposal, or a second
    # proposal for this exact project/task whose original-card link is lost.
    rows = db.execute("""SELECT * FROM cards WHERE card_id<>? AND
                         ((task_key=? AND repo_root=(SELECT repo_root FROM cards WHERE card_id=?))
                          OR instr(content_json,?)>0)""",
                      (state["card_id"], task_id, state["card_id"],
                       '"joint_card_id":' + dump(state["card_id"]))).fetchall()
    from .team_plan import unrelated_team_card

    rows = [row for row in rows if not unrelated_team_card(row, state["card_id"])]
    if not rows:
        return None
    _require(len(rows) == 1)
    card = rows[0]
    _require(card["status"] == "PROPOSED" and card["task_key"] == task_id
             and digest(card["content_json"]) == card["content_sha256"]
             and not db.execute("SELECT 1 FROM grants WHERE card_id=?", (card["card_id"],)).fetchone())
    return card


def _verify(manager, storage, task_id, state, card):
    from . import joint_service as service

    record, pair = collaboration.open_joint_pair(manager, storage, card_id=state["card_id"])
    _require(record.task_id == task_id == state["task_id"] and record.card_sha256 == state["card_sha256"]
             and record.worker_runs_root == manager.root and card["repo_root"] == path_identity(record.repo))
    scope = json.loads(card["content_json"])["delivery_scope"]
    snapshot = service._snapshot(scope)
    sealed = service._sealed_review(record, scope)
    root = service._root(storage, task_id)
    archive = root / "review-archive"
    parent = sealed.path.parent
    _require(snapshot.repo == record.repo and snapshot.runs_root == manager.root
             and snapshot.worktree_root == root / "integrated-work"
             and re.fullmatch("integrated-[0-9a-f]{32}", snapshot.run_id)
             and sealed.path.name == task_id and sealed.task_sha256 == record.task_sha256
             and (parent == archive or (parent.parent == archive and re.fullmatch("[0-9a-f]{32}", parent.name))))

    # Rebuild from the approved split and plan. This also checks the snapshot
    # bytes, modes, selected source, index and the physical workspace identity.
    joint = service._scope(manager, record.card_id)["joint_task"]
    proposal = service._integration_proposal(record, joint, sealed, snapshot)
    expected = proposal | workspace_binding(snapshot.workspace) | dict(card_id=card["card_id"],
                                                                    repo_root=card["repo_root"])
    _require(joint["integration_acceptance_plan"] and dump(expected) == card["content_json"])
    review = candidate_review.verify_candidate(sealed)
    _, delivery = collaboration._read_run_and_delivery(manager, record.worker_run_id)
    _require(delivery and delivery["validity"] == "valid" and delivery["verified"]
             and delivery["gate"] == "ready" and delivery["accepted"] == "pending"
             and review["worker_receipt_sha256"] == delivery["receipt_sha256"]
             and review["worker_run_id"] == record.worker_run_id
             and review["worker_snapshot_sha256"] == record.worker_receipt_sha256
             and review["controller_run_id"] == record.controller_run_id
             and review["controller_snapshot_sha256"] == record.controller_receipt_sha256
             and joint_checkpoint.sealed_changes(review) == joint_checkpoint.capture(pair)["controller_changes"])

    # Never infer a missing Run or grant from the cache. Once a grant was
    # issued, this is no longer the pre-approval interruption we can repair.
    with closing(connect_read_only(manager.database)) as db:
        db.execute("BEGIN")
        _require(_candidate(db, state, task_id) == card
                 and not db.execute("SELECT 1 FROM runs WHERE run_id=?", (snapshot.run_id,)).fetchone())
        grant = _integration_origin(db, scope, card["repo_root"], timestamp(manager.ledger.clock()),
                                    run_id=snapshot.run_id)
        _require(grant and grant["grant_id"] == record.grant_id)
    return dict(integration_card_id=card["card_id"], integration_card_sha256=card["content_sha256"],
                integration_run_id=snapshot.run_id)


def pending_proposal(manager, storage, task_id, state):
    """Return None only if neither the cache nor the ledger has a proposal."""
    try:
        _require(not {"integration_card_id", "integration_card_sha256", "integration_run_id"}.intersection(state))
        with closing(connect_read_only(manager.database)) as db:
            db.execute("BEGIN")
            card = _candidate(db, state, task_id)
        return _verify(manager, storage, task_id, state, card) if card else None
    except (KeyError, TypeError, AttributeError, ValueError, OSError, RecursionError) as exc:
        raise LedgerError(10, "Invalid integration proposal. Inspect the ledger and sealed review") from exc
