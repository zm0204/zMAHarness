"""Pure controller succession and takeover planning.

The host supplies trusted, ordered (packet bytes, detached digest) journal
entries. Project under the host's transaction, compare the writer's lease
with the current head, then append or commit using that same head as a CAS
condition. Do this for *every* checkpoint, decision, handoff and advancement.
A token is a fence, not authentication. A stale copy of the journal cannot
fence a competing writer. Pin the latest head separately against truncation.

The receiving controller re-reads the authoritative snapshot after transfer.
Plans are advisory, confer no permissions and never launch, reserve, refund,
retry or write. Recheck the head and live preconditions at use time.

Typical host calls, with a separately authenticated presenter and journal:

    head = project_handoffs(task_id, origin, events)
    validate_controller_lease(head, writer)
    candidate = project_handoffs(task_id, origin, [*events, (raw, anchor)])
    # If candidate != head, persist the new event only if head is still current.
    # On the receiving side, use the committed head and fresh observations.
    plan = reconcile_takeover(raw, snapshot, current=committed, presented=reader, now=now)
"""
from dataclasses import dataclass
from typing import Iterable

from .handoff_packet import (
    HandoffError, IDENTITY, digest, fields, identifier, require, sequence, uint,
    validate_grant, validate_worker, verify_handoff_packet,
)


@dataclass(frozen=True, slots=True)
class ControllerLease:
    task_id: str
    controller_id: str
    handoff_epoch: int
    packet_sha256: str | None


def _check_lease(lease):
    require(type(lease) is ControllerLease and identifier(lease.task_id)
            and identifier(lease.controller_id) and uint(lease.handoff_epoch)
            and (digest(lease.packet_sha256) if lease.handoff_epoch else lease.packet_sha256 is None),
            "Invalid controller lease")


def validate_controller_lease(current: ControllerLease, presented: ControllerLease) -> None:
    """Raise on a stale, foreign or competing branch, even at the same epoch."""
    _check_lease(current)
    _check_lease(presented)
    require(current == presented, "Controller fenced")


def _index(rows, key):
    indexed = {row[key]: row for row in rows}
    require(len(indexed) == len(rows), "Duplicate observation")
    return indexed


def _same_binding(old, new):
    return all(old[k] == new[k] for k in IDENTITY)


_TERMINAL = {"SUCCEEDED", "FAILED", "FAILED_PRE_SUBMIT", "CANCELLED", "ABANDONED"}
_PHASES = ("RESERVED", "PREPARED", "LAUNCHING", "RUNNING", "COLLECTING", "DELIVERED", "SUCCEEDED")
_UNCERTAIN = {"SUBMISSION_UNKNOWN", "TIMED_OUT", None}
_DELIVERY = ("none", "pending", "ready", "verified", "accepted", "integrated")
_INVALID = {"rejected", "stale", "discarded", "invalid"}
_FIXED_PROOFS = ("exit_sha256", "receipt_sha256", "verification_sha256", "decision_sha256",
                 "apply_sha256", "result_sha256", "tests_sha256")


def _accounting_progress(old, new):
    for name in set(old["metrics"]) | set(new["metrics"]):
        value = old["metrics"].get(name)
        if value is None:
            continue
        current = new["metrics"].get(name)
        if current is None or current < value:
            return False
        proof = "cost_sha256" if name == "cost_micros" else "meter_sha256"
        if current != value and old["evidence"][proof] == new["evidence"][proof]:
            return False
    return True


def _progress(old, new):
    """Allow missed intermediate observations but never resurrect a sealed identity."""
    before, after = old["run"], new["run"]
    if before in _TERMINAL and before != after:
        return False
    if before in _PHASES and after in _PHASES and _PHASES.index(after) < _PHASES.index(before):
        return False
    if old["process"] == "exited":
        if new["process"] != "exited":
            return False
        if old["changed_files"] is not None and old["changed_files"] != new["changed_files"]:
            return False
    if not _accounting_progress(old, new):
        return False
    if old["delivery_id"] is not None and old["delivery_id"] != new["delivery_id"]:
        return False
    first, last = old["delivery"], new["delivery"]
    if first in _INVALID | {"integrated", "blocked"} and first != last:
        return False
    if (first in _DELIVERY and first != "none" and last not in _INVALID
            and (first, last) != ("pending", "blocked")):
        if last not in _DELIVERY or _DELIVERY.index(first) > _DELIVERY.index(last):
            return False
    return all(old["evidence"][k] is None or old["evidence"][k] == new["evidence"][k]
               for k in _FIXED_PROOFS)


def _balance_progress(old, new):
    if old["status"] not in {None, "ACTIVE"} and new["status"] != old["status"]:
        return False
    used, left = old["used_dispatches"], old["remaining_micros"]
    # No new Run may enter a handoff chain. A changed debit count needs a
    # separate reconciliation, even when the grant is still below its limit.
    return ((used is None or new["used_dispatches"] == used)
            and (left is None or new["remaining_micros"] is not None and new["remaining_micros"] <= left))


def check_team_progress(previous, packet, *, stopped=False):
    """A later team snapshot may add rounds but never erase a debit or rebind its card."""
    require(previous["card_sha256"] == packet["card_sha256"] and previous["grant_sha256"] == packet["grant_sha256"]
            and previous["discussion_seq"] <= packet["discussion_seq"]
            and (previous["discussion_seq"] != packet["discussion_seq"]
                 or previous["discussion_sha256"] == packet["discussion_sha256"])
            and len(previous["runs"]) <= len(packet["runs"]), "Team history changed")
    for old, new in zip(previous["runs"], packet["runs"]):
        before, after = old["state"], new["state"]
        require(old["run_id"] == new["run_id"] and old["card_sha256"] == new["card_sha256"]
                and (old["receipt_sha256"] is None or old["receipt_sha256"] == new["receipt_sha256"])
                and (before == after or (before not in _TERMINAL and
                     (after == "FAILED" or (stopped and before == "RUNNING" and after in ("TIMED_OUT", "SUBMISSION_UNKNOWN"))
                      or after in _PHASES and _PHASES.index(before) < _PHASES.index(after)))),
                "Team Run rebound or regressed")
    if previous["report_sha256"] and previous["verification_sha256"] == packet["verification_sha256"]:
        require(previous["report_sha256"] == packet["report_sha256"], "Pending team report changed")


def _check_successor(previous, packet):
    if 3 in (previous["schema_version"], packet["schema_version"]):
        require(previous["schema_version"] == packet["schema_version"] == 3
                and packet["created_at"] >= previous["created_at"], "Incompatible team history")
        return check_team_progress(previous, packet)
    require(packet["schema_version"] >= previous["schema_version"], "Handoff version regressed")
    if previous.get("worker_check_id") is not None:
        require(packet.get("worker_check_id") == previous["worker_check_id"], "Worker check changed")
    frozen = ("goal", "constraints", "acceptance", "baseline_sha256")
    require(packet["created_at"] >= previous["created_at"]
            and all(packet[k] == previous[k] for k in frozen), "Task contract changed")
    grants = _index(previous["grants"], "grant_id")
    require(grants.keys() == {g["grant_id"] for g in packet["grants"]}, "Grant set changed")
    for grant in packet["grants"]:
        old = grants[grant["grant_id"]]
        require(old["scope"] == grant["scope"] and _balance_progress(old, grant),
                "Scope or dispatch count changed, or grant replenished")
    workers = _index(previous["workers"], "run_id")
    require(workers.keys() == {w["run_id"] for w in packet["workers"]}, "Run set changed")
    for worker in packet["workers"]:
        old = workers[worker["run_id"]]
        require(_same_binding(old, worker) and old["assignment"] == worker["assignment"]
                and _progress(old, worker), "Run rebound or regressed")


def project_handoffs(task_id: str, initial_controller: str,
                     events: Iterable[tuple[bytes, str]]) -> ControllerLease:
    """Replay from a trusted origin. An exact retry never returns an older head."""
    head = ControllerLease(task_id, initial_controller, 0, None)
    _check_lease(head)
    seen = {}
    previous = None
    for event in events:
        require(type(event) in (tuple, list) and len(event) == 2, "Invalid handoff event")
        raw, anchor = event
        packet = verify_handoff_packet(raw, expected_sha256=anchor)
        operation = packet["operation_id"]
        if operation in seen:
            require(seen[operation] == anchor, "Conflicting operation replay")
            continue
        require(packet["task_id"] == task_id and packet["from_controller"] == head.controller_id
                and packet["handoff_epoch"] == head.handoff_epoch + 1
                and packet["previous_packet_sha256"] == head.packet_sha256,
                "Discontinuous handoff chain")
        if previous is not None:
            _check_successor(previous, packet)
        seen[operation] = anchor
        head = ControllerLease(task_id, packet["to_controller"], packet["handoff_epoch"], anchor)
        previous = packet
    return head


@dataclass(frozen=True, slots=True)
class WorkerPlan:
    run_id: str
    action: str


@dataclass(frozen=True, slots=True)
class Takeover:
    action: str
    workers: tuple[WorkerPlan, ...]
    reasons: tuple[str, ...]
    requires_user_approval: bool


_MAX_AGE = 60
_RECOVERY = {"preparing", "applying", "recovery_required"}
_ACTIONS = ("observe", "collect", "verify", "integrate", "continue_controller")


def _snapshot(packet, anchor, live, now):
    extra = ("worker_check_id",) if packet["schema_version"] == 2 else ()
    fields(live, ("packet_sha256", "observed_at", "baseline_sha256", "safe_apply", "workers", "grants", *extra))
    if packet.get("worker_check_id") is not None:
        require(live["worker_check_id"] == packet["worker_check_id"], "worker_check_changed")
    require(digest(live["packet_sha256"]) and live["packet_sha256"] == anchor, "wrong_head")
    require(digest(live["baseline_sha256"]) and live["baseline_sha256"] == packet["baseline_sha256"],
            "source_drift")
    require(type(live["safe_apply"]) is str
            and live["safe_apply"] in _RECOVERY | {"idle", "rolled_back", "aborted", "applied", "settled"},
            "unknown_writeback")
    sequence(live["workers"])
    sequence(live["grants"])
    for row in (live, *live["workers"], *live["grants"]):
        observed = row.get("observed_at") if type(row) is dict else None
        require(uint(observed) and max(now - _MAX_AGE, packet["created_at"]) <= observed <= now,
                "stale_observation")
    for worker in live["workers"]:
        validate_worker(worker, live=True)
        require(type(worker["integrity"]) is str and worker["integrity"] == "consistent", "unverified_evidence")
    for grant in live["grants"]:
        validate_grant(grant, live=True)
    workers = _index(live["workers"], "run_id")
    grants = _index(live["grants"], "grant_id")
    require(workers.keys() == {w["run_id"] for w in packet["workers"]}, "run_set_changed")
    require(grants.keys() == {g["grant_id"] for g in packet["grants"]}, "grant_set_changed")
    _index([w for w in live["workers"] if w["delivery_id"] is not None], "delivery_id")
    return workers, grants


def _grant_issue(old, live, workers, observations, now, local_review_run_id):
    scope = old["scope"]
    if scope != live["scope"]:
        return "scope_changed"
    maximum, expiry, budget = scope["max_dispatches"], scope["expires_at"], scope["budget_micros"]
    if None in (maximum, expiry):
        return "unknown_limit"
    assigned = [w for w in workers if w["grant_id"] == old["grant_id"]]
    if expiry <= now:
        # Only a completed single-use Worker can have a sealed local review.
        # Its Grant stays exhausted. All scope and debit checks still apply.
        row = observations.get(local_review_run_id)
        if not (row and len(assigned) == 1 and assigned[0]["run_id"] == local_review_run_id
                and maximum == 1 and live["status"] == "EXHAUSTED" and row["run"] == "SUCCEEDED"
                and row["delivery"] == "integrated" and row["evidence"]["tests_sha256"]):
            return "expired"
    for grant, rows in ((old, assigned), (live, [observations[w["run_id"]] for w in assigned])):
        used, left = grant["used_dispatches"], grant["remaining_micros"]
        if grant["status"] is None or used is None:
            return "unknown_grant"
        if budget is not None and left is None:
            return "unknown_grant"
        if budget is None and left is not None:
            return "inconsistent_balance"
        if grant["status"] == "EXHAUSTED":
            if used != maximum:
                return "inactive_grant"
        elif grant["status"] != "ACTIVE":
            return "inactive_grant"
        if used > maximum:
            return "exhausted"
        if used < len(rows):
            return "inconsistent_balance"
        if budget is not None:
            known = [w["metrics"]["cost_micros"] for w in rows if w["metrics"]["cost_micros"] is not None]
            if left + sum(known) > budget:
                return "inconsistent_balance"
            # Under a metered budget, exited workers without a cost receipt or unreserved
            # unknown-cost workers cannot silently count as zero cost.
            unknown_rows = [w for w in rows if w["metrics"]["cost_micros"] is None]
            if any(w["process"] == "exited" for w in unknown_rows):
                return "cost_unknown"
            if unknown_rows and left + sum(known) >= budget:
                return "cost_unknown"
            if left == 0 and any(w["process"] != "exited" for w in rows):
                return "exhausted"
    if old["used_dispatches"] != live["used_dispatches"]:
        return "unexplained_dispatch"
    if not _balance_progress(old, live):
        return "grant_regressed"
    return None


def _consistent(worker, scope, *, pinned_check):
    proof = worker["evidence"]
    run, process, delivery = worker["run"], worker["process"], worker["delivery"]
    changed = worker["changed_files"]
    if changed and (worker["template"] != "delegate-implement" or not set(changed) <= set(scope["files"])):
        return False
    if process != "exited" and proof["exit_sha256"] is not None:
        return False
    if process == "alive" and run not in _UNCERTAIN | {"RUNNING", "LAUNCHING"}:
        return False
    if run == "RUNNING" and process in {"exited", "not_started"}:
        return False
    if run in {"COLLECTING", "DELIVERED", "SUCCEEDED"} and process == "not_started":
        return False
    if delivery not in {None, "none"} and worker["template"] != "delegate-implement":
        return False
    if delivery in {None, "none"} and (worker["delivery_id"] is not None or proof["receipt_sha256"]):
        return False
    if delivery not in {None, "none"} and run in {"RESERVED", "PREPARED", "LAUNCHING", "RUNNING"}:
        return False
    if run == "DELIVERED" and delivery not in {None, "ready", "blocked"}:
        # A new gate check does not roll the Run back to COLLECTING. Only
        # the exact pending check anchored by this lease can be continued.
        if not (pinned_check and delivery == "pending" and worker["delivery_id"] and proof["receipt_sha256"]):
            return False
    if run == "SUCCEEDED" and worker["template"] == "delegate-implement" and delivery not in {
            None, "verified", "accepted", "integrated"}:
        return False
    if proof["result_sha256"] and (run != "SUCCEEDED" or worker["template"] == "delegate-implement"):
        return False
    if proof["apply_sha256"] and delivery != "integrated":
        return False
    if proof["decision_sha256"] and delivery not in _INVALID | {"accepted", "integrated"}:
        return False
    if proof["verification_sha256"] and delivery not in _INVALID | {"verified", "accepted", "integrated"}:
        return False
    return True


def _step(old, live, scope, *, waiting, pinned_check):
    """One local transition from independent observations. Never infer exit from Run state."""
    run, process, delivery = live["run"], live["process"], live["delivery"]
    proof = live["evidence"]
    if not _same_binding(old, live):
        return "reconcile", "worker_changed"
    if not (_progress(old, live) and _consistent(old, scope, pinned_check=pinned_check)
            and _consistent(live, scope, pinned_check=pinned_check)):
        return "reconcile", "conflicting_evidence"
    if old["failure"] and run not in _TERMINAL - {"SUCCEEDED"}:
        return "reconcile", "failure_unresolved"
    if old["run"] in _UNCERTAIN or run in _UNCERTAIN or process is None or delivery is None:
        return "reconcile", "unknown_state"
    if run == "RUNNING" and process == "alive":
        return "observe", None
    if process != "exited" or not proof["exit_sha256"]:
        return "reconcile", "exit_unproven"
    if waiting and run in {"COLLECTING", "DELIVERED"}:
        if delivery == "none":
            return "observe", "collection_pending"
        if delivery == "pending" and live["delivery_id"] and proof["receipt_sha256"]:
            return "observe", "gate_pending"
    if run in _TERMINAL - {"SUCCEEDED"} or delivery in _INVALID | {"blocked", "pending"}:
        return "inspect", "failed_or_blocked"
    if run == "COLLECTING" and delivery == "none":
        return "collect", None
    if live["template"] != "delegate-implement":
        if run == "SUCCEEDED" and proof["result_sha256"] and live["changed_files"] == []:
            return "continue_controller", None
        return "reconcile", "result_unproven"
    if not live["delivery_id"] or not proof["receipt_sha256"] or live["changed_files"] is None:
        return "reconcile", "delivery_unproven"
    if run == "DELIVERED" and delivery == "ready":
        return "verify", None
    if run == "SUCCEEDED" and proof["verification_sha256"]:
        if delivery == "verified":
            return "inspect", "decision_pending"
        if proof["decision_sha256"]:
            if delivery == "accepted":
                return "integrate", None
            if delivery == "integrated" and proof["apply_sha256"]:
                return "continue_controller", None
    return "reconcile", "delivery_conflict"


def reconcile_takeover(raw: bytes, snapshot: dict, *, current: ControllerLease,
                       presented: ControllerLease, now: int, intent: str | None = None,
                       local_review_run_id: str | None = None, waiting_run_id: str | None = None) -> Takeover:
    """Plan from a trusted current head and a fresh host snapshot.

    Snapshot keys are packet_sha256, baseline_sha256, observed_at, safe_apply,
    grants and workers. Version 2 also binds the observed worker_check_id.
    A host observing an active collector or pending check may name that
    waiting_run_id to restrict the next action to passive observation.
    Project the authoritative journal and process tree
    into OBSERVATION rows with observed_at and integrity='consistent' only
    after checking Run/process identity, checker exit, receipt bindings,
    approvals and evidence hashes (including meter and cost receipts).
    Grant rows add observed_at to GRANT_FIELDS. Use 'none' for a confirmed
    absence of delivery. A verified delivery still needs a separate decision.
    Unknown submissions in the packet stay on hold until an independently
    reconciled state is anchored. No free-text summary can resolve a hold.
    Each timestamp must be at/after transfer and within 60 seconds of now.
    Only a host that rechecked an already verified, sealed joint integration
    may name its original Worker for local review after dispatch expiry.

    Null intent selects the next safe step. An explicit intent can narrow
    that plan, never promote it. Any other request, including retry, funding,
    expiry or model changes, needs separate consent. A global stop suppresses
    advancement for every worker. Passive observation grants no authority.
    """
    validate_controller_lease(current, presented)
    require(uint(now), "Invalid observation clock")
    packet = verify_handoff_packet(raw, expected_sha256=current.packet_sha256)
    require(packet["schema_version"] != 3, "Team packet requires team takeover")
    require(packet["handoff_epoch"] == current.handoff_epoch and packet["task_id"] == current.task_id
            and packet["to_controller"] == current.controller_id, "Packet does not belong to head")
    reasons = set()
    approval = intent is not None and (type(intent) is not str or intent not in _ACTIONS)
    if approval:
        reasons.add("outside_continuation")
    writeback = snapshot.get("safe_apply") if type(snapshot) is dict else None
    recovery = type(writeback) is str and writeback in _RECOVERY
    if recovery:
        reasons.add("unfinished_writeback")
    plans = {}
    try:
        workers, grants = _snapshot(packet, current.packet_sha256, snapshot, now)
    except HandoffError as exc:
        reasons.add(str(exc))
        stop = "reconcile"
    else:
        scopes = {}
        stop = None
        if intent is not None or writeback != "idle" or len(workers) != 1:
            local_review_run_id = None
        for old in packet["grants"]:
            key = old["grant_id"]
            scopes[key] = old["scope"]
            issue = _grant_issue(old, grants[key], packet["workers"], workers, now, local_review_run_id)
            if issue:
                stop = "reconcile"
                reasons.add(issue)
                approval |= issue in {"expired", "exhausted", "inactive_grant", "scope_changed"}
        for old in packet["workers"]:
            key = old["run_id"]
            step, issue = _step(old, workers[key], scopes[old["grant_id"]], waiting=key == waiting_run_id,
                                pinned_check=len(workers) == 1 and packet.get("worker_check_id") is not None)
            plans[key] = step
            if issue:
                reasons.add(issue)
                approval |= issue == "worker_changed"
        steps = set(plans.values())
        integrated = any(w["delivery"] == "integrated" for w in workers.values())
        if ((writeback == "applied" and (not integrated or "integrate" in steps))
                or (writeback in {"rolled_back", "aborted", "settled"} and (integrated or "integrate" in steps))):
            reasons.add("writeback_conflict")
            stop = "reconcile"
        if stop or "reconcile" in steps:
            stop = "reconcile"
        elif "inspect" in steps:
            stop = "inspect"
        elif approval:
            stop = "requires_user_approval"
        elif intent is not None and steps != {intent}:
            reasons.add("wrong_stage")
            stop = "inspect"
    if recovery:
        stop = "recover"
    if stop:
        # Never expose an executable sub-plan under a global hold.
        for old in packet["workers"]:
            key = old["run_id"]
            if plans.get(key) != "observe":
                plans[key] = "inspect" if stop == "requires_user_approval" else stop
    action = stop or min(plans.values(), key=_ACTIONS.index)
    return Takeover(action, tuple(WorkerPlan(k, v) for k, v in plans.items()), tuple(sorted(reasons)), approval)
