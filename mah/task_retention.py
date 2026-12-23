"""Deterministic task retention review. Takes index metadata only, never paths.

Call cleanup_plan with one task and its complete trusted index. Persist the
canonical JSON and retain the original evidence separately. Re-evaluate with
verify_cleanup_plan against that evidence and the same assessment instant.
No plan grants permission to remove anything.
"""
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import re
from typing import Iterable


RETENTION_DAYS = 30
AUDIT_KINDS = frozenset({
    "goal", "constraints", "authorization_scope", "decision", "objection", "ruling",
    "delivery_receipt", "acceptance_receipt", "writeback_result",
})
REFERENCE_KINDS = frozenset({"workspace_snapshot", "handoff", "imported_context", "writeback_backup"})
DETAIL_KINDS = frozenset({"discussion", "temporary_log", "temporary_candidate"})
_REQUIRED = frozenset({"goal", "constraints", "authorization_scope", "acceptance_receipt"})
_RECOVERY = frozenset({"preparing", "applying", "recovery_required"})
_SETTLED = frozenset({"applied", "rolled_back", "restored", "aborted"})
_SAFE_STATES = {
    "objection": {"resolved", "decided", "withdrawn"},
    "handoff": {"completed", "cancelled"},
    "acceptance_receipt": {"accepted"},
    "writeback_backup": _SETTLED,
}


def canonical_json(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _utc(value):
    if type(value) is not datetime or value.utcoffset() is None:
        return None
    try:
        return value.astimezone(UTC)
    except OverflowError:
        return None


def _stamp(value):
    return value.isoformat(timespec="microseconds") if value is not None else None


def _identifier(value):
    if type(value) is not str or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", value):
        raise ValueError("expected an opaque identifier")


def _observation(value):
    return value if type(value) is bool else None


def _label(value):
    return value if type(value) is str and re.fullmatch(r"[a-z][a-z_]{0,63}", value) else None


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskState:
    """Every safety condition requires affirmative evidence from the host."""

    task_id: str
    finished: bool | None = None
    finished_at: datetime | None = None
    accepted: bool | None = None
    rejected: bool = False
    pending_objections: bool | None = None
    pending_handoff: bool | None = None
    writeback_state: str | None = None
    evidence_complete: bool | None = None

    def __post_init__(self):
        _identifier(self.task_id)


@dataclass(frozen=True, slots=True, kw_only=True)
class IndexItem:
    """A reference to already checked evidence, scoped to a single task.

    state is required for objections, handoffs, acceptance receipts and
    writeback backups. Only temporary candidates need an explicit expiry.
    """

    task_id: str
    item_id: str
    kind: str
    sha256: str | None = None
    verified: bool | None = None
    state: str | None = None
    expires_at: datetime | None = None

    def __post_init__(self):
        _identifier(self.task_id)
        _identifier(self.item_id)


def retention_elapsed(end, now, days=RETENTION_DAYS):
    """The boundary is inclusive, measured in elapsed UTC days."""
    end, now = _utc(end), _utc(now)
    return end is not None and now is not None and now - end > timedelta(days=days)


def _task_evidence(task, now, locks):
    end = _utc(task.finished_at)
    if end is None:
        locks.add("finished_at_unknown")
    elif end > now:
        locks.add("finished_in_future")
    elif not retention_elapsed(end, now):
        locks.add("retention_window")
    evidence = dict(task_id=task.task_id, finished_at=_stamp(end))
    rejected = _observation(task.rejected)
    evidence["rejected"] = rejected
    if rejected is None:
        locks.add("rejected_unknown")
    for key, required, failure in (
        ("finished", True, "task_in_progress"),
        ("accepted", True, "acceptance_pending"),
        ("pending_objections", False, "unresolved_objection"),
        ("pending_handoff", False, "handoff_pending"),
        ("evidence_complete", True, "evidence_incomplete"),
    ):
        value = _observation(getattr(task, key))
        evidence[key] = value
        if key == "accepted":
            if value is True and rejected is True:
                locks.add("acceptance_state_conflict")
            elif value is False and rejected is True:
                continue
        if value is not required:
            locks.add(key + "_unknown" if value is None else failure)
    state = evidence["writeback_state"] = _label(task.writeback_state)
    if state in _RECOVERY:
        locks.add("writeback_" + state)
    elif state not in _SETTLED and state != "not_applicable":
        locks.add("writeback_state_unknown")
    if rejected is True and state in _SETTLED:
        locks.add("writeback_state_conflict")
    return evidence


def _inspect(item, task, now, locks):
    kind = _label(item.kind)
    state = _label(item.state)
    expires = _utc(item.expires_at)
    digest = item.sha256
    if type(digest) is not str or not re.fullmatch("[a-f0-9]{64}", digest):
        digest = None
    if item.task_id != task["task_id"]:
        locks.add("foreign_task")
    if digest is None or item.verified is not True:
        locks.add("unverified_evidence")
    if kind in AUDIT_KINDS:
        retention = "audit"
    elif kind in REFERENCE_KINDS:
        retention = "reference"
    elif kind in DETAIL_KINDS:
        retention = "detail"
    else:
        retention = "unknown"
        locks.add("unknown_item_kind")

    if kind in _SAFE_STATES:
        is_rejected = task.get("rejected") is True and task.get("accepted") is False
        allowed_states = {"rejected"} if (kind == "acceptance_receipt" and is_rejected) else _SAFE_STATES[kind]
        if state not in allowed_states:
            if kind == "writeback_backup" and state in _RECOVERY:
                locks.add("writeback_" + state)
            elif kind == "objection" and state in ("open", "pending", "pending_controller", "pending_user"):
                locks.add("unresolved_objection")
            elif kind == "handoff" and state == "pending":
                locks.add("handoff_pending")
            elif kind == "acceptance_receipt" and state in ("pending", "rejected"):
                locks.add("acceptance_pending")
            elif kind == "acceptance_receipt" and is_rejected and state == "accepted":
                locks.add("acceptance_state_conflict")
            else:
                locks.add(kind + "_state_unknown")
    elif item.state is not None:
        locks.add("unexpected_item_state")
    writeback = task["writeback_state"]
    if kind in ("writeback_backup", "writeback_result") and writeback == "not_applicable":
        locks.add("writeback_state_conflict")
    if kind == "writeback_backup" and state in _SETTLED and writeback in _SETTLED and state != writeback:
        locks.add("writeback_state_conflict")
    if expires is None and (kind == "temporary_candidate" or item.expires_at is not None):
        locks.add("expiry_unknown")

    # A declared per-item hold can extend the task retention window.
    eligible = retention == "detail" and (expires is None or expires < now)
    return dict(task_id=item.task_id, item_id=item.item_id, kind=kind, sha256=digest,
                verified=_observation(item.verified), state=state, expires_at=_stamp(expires),
                retention=retention, disposition="candidate" if eligible else "retain")


def cleanup_plan(task: TaskState, items: Iterable[IndexItem], *, now: datetime) -> dict:
    """List review candidates only after strictly more than 30 elapsed UTC days.

    A single unsafe or unknown observation protects the entire index. Audit and
    reference records never become candidates, even after an explicit expiry.
    The SHA-256 covers the canonical plan excluding the sha256 field itself.
    """
    now = _utc(now)
    if now is None or type(task) is not TaskState:
        raise ValueError("expected a task and an aware assessment time")
    locks = set()
    evidence = _task_evidence(task, now, locks)
    rows, ids, kinds = [], set(), set()
    for item in items:
        if type(item) is not IndexItem:
            raise ValueError("expected an index item")
        row = _inspect(item, evidence, now, locks)
        key = item.item_id.casefold()
        if key in ids:
            locks.add("duplicate_item_id")
        ids.add(key)
        kinds.add(row["kind"])
        rows.append(row)

    required = set(_REQUIRED)
    if evidence["writeback_state"] in _SETTLED:
        required.add("writeback_result")
    if any(r["kind"] == "objection" and r["state"] == "resolved" for r in rows):
        required.add("ruling")
    if any(r["kind"] == "objection" and r["state"] == "decided" for r in rows):
        if not ({"ruling", "decision"} & kinds):
            locks.add("missing_ruling")
    locks.update("missing_" + kind for kind in required - kinds)
    retained = {r["sha256"] for r in rows if r["disposition"] == "retain"}
    if any(r["sha256"] in retained and r["disposition"] == "candidate" for r in rows):
        locks.add("retained_content_overlap")
    if locks:
        for row in rows:
            row["disposition"] = "protected"
    rows.sort(key=lambda r: (r["item_id"], canonical_json(r)))
    plan = dict(schema="task-retention-v1", dry_run=True, task=evidence,
                evaluated_at=_stamp(now), retention_days=RETENTION_DAYS,
                protected=bool(locks), reasons=sorted(locks), items=rows,
                candidate_ids=[r["item_id"] for r in rows if r["disposition"] == "candidate"])
    plan["sha256"] = sha256(canonical_json(plan)).hexdigest()
    return plan


def verify_cleanup_plan(plan: dict, task: TaskState, items: Iterable[IndexItem], *, now: datetime) -> bool:
    """Recompute from independent inputs, detecting even re-hashed substitutions."""
    expected = cleanup_plan(task, items, now=now)
    try:
        return type(plan) is dict and canonical_json(plan) == canonical_json(expected)
    except (ValueError, TypeError, RecursionError):
        return False
