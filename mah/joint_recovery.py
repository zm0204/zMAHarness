"""Bind recovery to the recorded Run, then resume before the first write or roll back."""
from contextlib import closing
import json

from . import joint_observation as observation, joint_service, safe_apply
from .controller_handoff import _ACTIONS
from .delivery_service import DeliveryService, digest
from .handoff_packet import require
from .ledger import path_identity
from .ledger_reader import connect_read_only


def _journal(service, run_id, result):
    """Bind the pending prefix to the existing user decision, never to a cached report."""
    view = service.result(run_id)["delivery"]
    require(view and view["run_id"] == run_id and view["accepted"] == "accepted"
            and result["run_id"] == run_id and type(result["delivery_seq"]) is int, "Foreign writeback")
    event = next((e for e in service.history(view["delivery_id"]) if e["seq"] == result["delivery_seq"]), None)
    require(event and event["kind"] == "decision" and event["actor"] == "user", "Missing writeback decision")
    decision = event["payload"]
    approval = dict(action="accept_and_apply", delivery_id=view["delivery_id"], receipt_sha256=view["receipt_sha256"])
    for key in ("decision_sha256", "verification_receipt_sha256", "report_sha256", "acceptance_sha256"):
        approval[key] = decision[key]
    require(decision["decision"] == approval["action"] and decision["receipt_sha256"] == view["receipt_sha256"],
            "Writeback decision mismatch")

    # A rolled-back or completed attempt cannot acquire a new pending tail.
    with closing(connect_read_only(service.manager.database)) as db:
        rows = db.execute("SELECT detail_json FROM run_events WHERE run_id=? AND actor='mah' "
                          "AND detail_json IS NOT NULL ORDER BY id", (run_id,))
        details = (json.loads(row[0]) for row in rows)
        entries = [entry["safe_apply"] for entry in details if "safe_apply" in entry]
        if result.get("joint_writeback_pending"):
            # A decision with no journal is resumable only with the unique marker
            # committed alongside it. A later copy must never mask prior writes.
            rows = db.execute("SELECT detail_json FROM run_events WHERE run_id=? AND actor='user' "
                              "AND to_state='ACCEPTED'", (run_id,))
            marker = dict(delivery_id=view["delivery_id"], receipt_sha256=view["receipt_sha256"],
                          delivery_seq=event["seq"], joint_writeback_pending=True)
            require(not entries and [json.loads(row[0]) for row in rows] == [marker]
                    and result["phase"] == "preparing" and result["started"] == 0, "Invalid writeback marker")
            return
    require(entries and entries[-1] == result and approval == result.get("approval"), "Missing writeback journal")
    started = 0
    previous = None
    for entry in entries:
        phase = entry["phase"]
        if previous is None:
            require(phase == "preparing" and "plan_sha256" not in entry, "Missing writeback start")
        else:
            require(phase in {"applying", "recovery_required"} and entry["plan_sha256"] == result["plan_sha256"],
                    "Invalid writeback history")
            if phase == "applying":
                require(previous != "recovery_required", "Writeback restarted after recovery")
                started += 1
            else:
                require(started, "Recovery without prior writes")
        require(entry["run_id"] == run_id and entry["approval"] == approval and entry["delivery_seq"] == event["seq"]
                and type(entry["started"]) is int and entry["started"] == started, "Invalid writeback progress")
        previous = phase


def _bound(manager, state, task_id, saved, service, run_id, result):
    record = observation._task_record(manager, state, task_id, saved)
    binding = observation._integration_binding(manager, state, record)
    require(binding, "Missing integration Run for recovery")
    _, scope, run = binding
    require(run["state"] == "SUCCEEDED" and run["acceptance_status"] == "ACCEPTED"
            and run["repo_root"] == path_identity(record.repo), "Foreign recovery target")
    _journal(service, run_id, result)
    return record, scope


def settling(manager, storage, task_id, saved, run_id):
    """The Run whose end the author may decide must be this task's own unfinished writeback.

    The backup is not required here. When it is damaged, this decision is the only way left.
    """
    service = DeliveryService(manager)
    result = safe_apply.status(service, run_id)
    require(result, "No pending writeback")
    if result["phase"] in ("applying", "recovery_required"):
        _bound(manager, joint_service._load(storage, task_id), task_id, saved, service, run_id, result)


def _pending(manager, storage, task_id, saved):
    """Caller holds the joint writer and ledger transaction, having already checked the lease."""
    state = joint_service._load(storage, task_id)
    run_id = state.get("integration_run_id")
    if not run_id:
        return None
    service = DeliveryService(manager)
    result = safe_apply.status(service, run_id)
    if not result or result["phase"] not in safe_apply._PENDING:
        return None
    record, scope = _bound(manager, state, task_id, saved, service, run_id, result)
    if result["phase"] != "preparing":
        plan = safe_apply.verify_backup(service, run_id)
        require(safe_apply._target(plan) == record.repo and result["started"] <= len(plan["files"])
                and all(item["path"] in scope["write_scope"] for item in plan["files"]), "Foreign recovery plan")
    return record, result


def pending(manager, storage, task_id, saved, *, intent=None):
    checked = _pending(manager, storage, task_id, saved)
    if checked is None:
        return None
    _, result = checked
    approval = intent is not None and (type(intent) is not str or intent not in _ACTIONS)
    reasons = ["unfinished_writeback"]
    if approval:
        reasons.append("outside_continuation")
    return dict(next="recover_apply", action="recover", reasons=reasons, safe_apply=result["phase"],
                integration=dict(run_id=result["run_id"]), recovery_sha256=digest(result),
                requires_user_approval=approval, redispatch_requires_user_approval=True)


def transfer_observation(manager, storage, task_id, saved, last):
    """Carry the previous anchored evidence as history only while the writeback is unfinished."""
    checked = _pending(manager, storage, task_id, saved)
    if checked is None:
        return None
    record, result = checked
    require(len(last["workers"]) == 1, "Unexpected recovery participants")
    worker = last["workers"][0]
    require(worker["run_id"] == record.worker_run_id and worker["grant_id"] == record.grant_id
            and last["baseline_sha256"] == record.baseline, "Recovery handoff mismatch")
    if not worker["failure"]:
        worker = worker | dict(failure="Historical evidence only. Recover the interrupted writeback")
    status = dict(controller_changes=last.get("controller_changes"))
    return observation.Observation(record, status, observation._grant(record), worker, result["phase"], [],
                                   int(manager.ledger.clock().timestamp()), worker_check_id=last.get("worker_check_id"))


def _recover(manager, checked):
    """Never reread mutable service state after the joint fence has bound the Run."""
    service = DeliveryService(manager)
    run_id = checked["integration"]["run_id"]
    if checked["safe_apply"] == "preparing":
        return joint_service._recover_unstarted(service, run_id, checked["recovery_sha256"])
    with safe_apply._locked(service, run_id) as folder:
        result = safe_apply.status(service, run_id)
        require(result and result["phase"] in {"applying", "recovery_required"}
                and digest(result) == checked["recovery_sha256"],
                "Pending writeback changed before recovery")
        return safe_apply._rollback(service, folder, result, result.get("failure", "interrupted"))
