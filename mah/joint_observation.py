"""Read-only projection of an approved joint task into controller handoff evidence."""
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime
from hashlib import sha256
import json

from . import collaboration, delegate_workspace as dw, delivery_artifact as artifact
from . import joint_report, joint_service, safe_apply
from .controller_handoff import reconcile_takeover
from .db import connect_read_only
from .delivery_ledger import joint_expiry
from .delivery_service import DeliveryService, checked_snapshot
from .handoff_packet import (EVIDENCE, METRICS, OBSERVATION, RUN_STATES, digest, require,
                             verify_handoff_packet)
from .ledger import DELEGATE_TEMPLATE, bound_scope


@dataclass(frozen=True)
class Observation:
    record: collaboration.JointRecord
    status: dict
    grant: dict
    worker: dict
    phase: str
    events: list
    observed_at: int


def _grant(record):
    # A full single-use grant covers the existing Run only. The deterministic
    # integrator is a local controller step and never a new packet participant.
    scope = dict(participants=["worker"], models=[record.model], files=list(record.worker_files),
                 recipients=[record.adapter], tools=[], budget_micros=None,
                 expires_at=int(datetime.fromisoformat(record.grant_expires_at).timestamp()),
                 max_dispatches=record.grant_max_dispatches)
    return dict(grant_id=record.grant_id, status=record.grant_status, scope=scope,
                used_dispatches=record.grant_used_dispatches, remaining_micros=None)


def _exit(manager, card_sha256, run, scope):
    """Check the execution chain even for an uncollected offline result."""
    rid = run["run_id"]
    snapshot = checked_snapshot(scope, rid, manager.root, run["workspace_path"])
    authorized = run | dict(card_sha256=card_sha256, permission_profile_sha256=dw._digest(scope["profile"]),
                            delivery_limits=scope["limits"])
    authorization = artifact._authorization(authorized, snapshot)
    raw = [dw._read(manager.root / rid, name, 8 * artifact.MIB, check_streams=True)
           for name in artifact.EVIDENCE_FILES[:-1]]
    require(all(raw), "Missing execution evidence")
    binding = artifact.ExecutionBinding(*(sha256(b).hexdigest() for b in raw))
    _, changes, _ = artifact._execution(run, snapshot, binding, authorization)
    process = json.loads(raw[-1])
    with closing(connect_read_only(manager.database)) as db:
        launch = manager._last_event_detail(db, run, "RUNNING")
    owner = process["owner_identity"]
    require(owner == dict(pid=run["pid"], creation_identity=launch.get("process", {}).get("identity"))
            and launch["process"]["pid"] == run["pid"]
            and launch.get("write_launch", {}).get("containment") == process["containment"]
            and run["exit_code"] == 0 and run["completion_evidence"] == "verified"
            and run["result_sha256"] in (None, binding.result_sha256), "Unconfirmed process exit")
    return changes, binding


def _delivery(service, view):
    sealed = service.journal._seal(view)
    receipt = artifact.verify_delivery(sealed)
    events = service.history(view["delivery_id"])
    check = next((e["payload"] for e in reversed(events) if e["kind"] == "check_finished"), None)
    require(check and check["check_id"] == view["check_id"] and check["checker_exited"] is True
            and check["receipt_sha256"] == sealed.receipt_sha256, "Incomplete delivery check")
    service.journal._check_evidence(sealed, check)
    verifications = []
    for event in events:
        if event["kind"] != "verified":
            continue
        require(event["actor"] == "controller", "Missing controller verification")
        verified = event["payload"]
        if verifications:
            previous = verifications[-1][0]
            require(verified.get("previous_verification_sha256") == previous["verification_receipt_sha256"]
                    and joint_expiry(previous["verified_at"]) <= verified["verified_at"]
                    and all(verified[k] == previous[k] for k in ("actual_tree", "actual_manifest_sha256", "apply_sha256")),
                    "Broken joint acceptance history")
        else:
            require("previous_verification_sha256" not in verified, "Missing initial acceptance")
        folder = service.manager.root / view["run_id"] / "verification" / verified["review_sha256"]
        document = safe_apply._document(folder, "verification.receipt.json", verified["verification_receipt_sha256"])
        evidence = document["evidence"]
        require(verified["check_id"] == evidence["check_id"] == view["check_id"]
                and evidence["confirmed"] is True and evidence["run_id"] == view["run_id"]
                and evidence["delivery_receipt_sha256"] == sealed.receipt_sha256
                and dw._digest(evidence) == verified["review_sha256"]
                and dw._digest(evidence["tests"]) == verified["tests_sha256"],
                "Verification evidence mismatch")
        verifications.append((verified, evidence["tests"]))
    require(bool(verifications) == view["verified"], "Missing verification receipt")
    return receipt, check, verifications


def _worker(manager, record, joint, scope):
    run = joint["worker_run"]
    require(run and run["run_id"] == record.worker_run_id and run["grant_id"] == record.grant_id
            and run["task_sha256"] == record.task_sha256 and run["template"] == DELEGATE_TEMPLATE
            and run["adapter"] == record.adapter and run["model_requested"] == record.model
            and run["effort_requested"] == record.effort, "Missing or foreign Worker Run")
    proof = dict.fromkeys(EVIDENCE)
    worker = dict(participant="worker", run_id=record.worker_run_id, model=record.model,
                  grant_id=record.grant_id, template=DELEGATE_TEMPLATE, run=run["state"],
                  process=None, delivery="none", delivery_id=None, changed_files=None,
                  metrics=dict.fromkeys(METRICS), evidence=proof,
                  assignment="Modify only the approved Worker files", tests=None, failure=None)
    if joint["worker_state"] == "running" and run["process_evidence"]["recorded"]["pid"] == run["pid"]:
        worker["process"] = "alive"
    if run["state"] not in ("COLLECTING", "DELIVERED", "SUCCEEDED"):
        return worker
    # After writeback starts, the original pair may no longer open against
    # its baseline. Recheck the sealed Worker independently for recovery.
    sealed_only = joint["baseline_state"] != "fresh" and run["state"] == "SUCCEEDED"
    if joint["worker_state"] != "ready" and not sealed_only:
        worker["failure"] = "Inspect Worker evidence"
        return worker
    changes, binding = _exit(manager, record.card_sha256, run, scope)
    proof["exit_sha256"] = binding.process_sha256
    if not sealed_only:
        require(changes == list(joint["worker_changes"]), "Changed file evidence mismatch")
    worker.update(process="exited", changed_files=changes)
    service = DeliveryService(manager)
    view = service.result(record.worker_run_id)["delivery"]
    if view:
        receipt, _, verifications = _delivery(service, view)
        require(receipt["execution_binding"] == asdict(binding) and view["gate"] == "ready"
                and view["validity"] == "valid" and view["accepted"] != "rejected",
                "Worker delivery changed")
        proof["receipt_sha256"] = view["receipt_sha256"]
        worker.update(delivery_id=view["delivery_id"], delivery="ready")
        if verifications:
            verified = verifications[-1][0]
            # accept_worker records the controller's confirmed review and the
            # verifier's separate receipt. Neither is the user's final decision.
            proof.update(verification_sha256=verified["verification_receipt_sha256"],
                         decision_sha256=verified["review_sha256"])
            worker["delivery"] = "accepted"
    return worker


def _acceptance(service, state, record, scope, view, receipt, check, verifications, worker):
    """Keep the packet's first test proof fixed. Only the latest verification can authorize apply."""
    pin = service.journal.latest_joint_report(view["run_id"])
    if not verifications:
        require(not pin and not state.get("report_sha256"), "Report without verified acceptance")
        return
    worker["evidence"]["tests_sha256"] = verifications[0][0]["tests_sha256"]
    worker["tests"] = "Integrated candidate passed independent acceptance"
    latest, latest_tests = verifications[-1]
    _, evidence = joint_service._report_evidence(record, scope, view, receipt, check, latest, latest_tests)
    cached = state.get("acceptance_tests")
    if not state.get("report_sha256"):
        require(not pin or pin["verification_receipt_sha256"] != latest["verification_receipt_sha256"],
                "Missing pinned report")
        # A verification may have committed just before service.json was saved.
        require(cached is None or any(cached == joint_service._test_results(joint_report.project_tests(tests))
                                     for _, tests in verifications), "Inconsistent acceptance results")
        return
    require(digest(state["report_sha256"]) and pin and pin["report_sha256"] == state["report_sha256"],
            "Report is not pinned by the ledger")
    # An interrupted renewal can leave a prior report in the cache. Validate its
    # binding to that historical receipt, without making it current again.
    bound = next((pair for pair in verifications
                  if pair[0]["verification_receipt_sha256"] == pin["verification_receipt_sha256"]), None)
    require(bound, "Report has no matching verification")
    verified, tests = bound
    if verified != latest:
        _, evidence = joint_service._report_evidence(record, scope, view, receipt, check, verified, tests)
    acceptance = evidence["acceptance"]
    require(cached == joint_service._test_results(acceptance["tests"])
            and state.get("report_expires_at") == acceptance["expires_at"]
            and state.get("report_acceptance_sha256") == pin["acceptance_sha256"],
            "Incomplete or inconsistent acceptance results")
    report = joint_service._report(service.manager, state)["receipt"]
    require(all(report[k] == pin[k] == value for k, value in joint_service._evidence_pins(evidence).items()),
            "Report does not match verified integration")


def _integration(manager, state, record, status, worker):
    """Never let a mutable service.json redirect acceptance or recovery to another Run."""
    card_id = state.get("integration_card_id")
    rid = state.get("integration_run_id")
    with closing(connect_read_only(manager.database)) as db:
        cards = db.execute("SELECT card_id, content_json FROM cards WHERE task_key=?", (record.task_id,))
        bound = []
        for candidate in cards:
            scope = json.loads(candidate["content_json"]).get("delivery_scope") or {}
            if scope.get("joint_task", {}).get("joint_card_id") == record.card_id:
                bound.append(candidate["card_id"])
    require(bound == ([card_id] if card_id else []), "Missing or conflicting integration state")
    if not card_id and not rid:
        return
    card = manager.ledger.get_card(card_id)
    require(card and card["content_sha256"] == state["integration_card_sha256"]
            == sha256(card["content_json"].encode()).hexdigest(), "Integration card mismatch")
    content = json.loads(card["content_json"])
    scope = content["delivery_scope"]
    joint = scope["joint_task"]
    approved = joint_service._scope(manager, record.card_id)["joint_task"]
    require(joint["integrated"] is True and joint["task_id"] == record.task_id
            and scope["acceptance_plan"] and scope["acceptance_plan"] == approved["integration_acceptance_plan"]
            and joint["joint_card_id"] == record.card_id and joint["joint_card_sha256"] == record.card_sha256
            and joint["joint_grant_id"] == record.grant_id and joint["baseline"] == record.baseline
            and scope["snapshot"]["run_id"] == rid and content["allowed_targets"] == [joint_service.INTEGRATOR],
            "Foreign integration card")
    with closing(connect_read_only(manager.database)) as db:
        grants = db.execute("SELECT * FROM grants WHERE card_id=?", (card_id,)).fetchall()
    if grants:
        require(len(grants) == 1 and json.loads(grants[0]["dispatch_scope_json"])
                == bound_scope(content, card["content_sha256"]), "Integration grant mismatch")
    if not status["integration"]:
        return
    service = DeliveryService(manager)
    run = service.result(rid)
    require(grants and run["grant_id"] == grants[0]["grant_id"] and run["task_sha256"] == content["task_sha256"]
            and run["adapter"] == "fake" and run["model_requested"] == joint_service.INTEGRATOR["model"],
            "Foreign integration Run")
    view = run["delivery"]
    if run["state"] == "COLLECTING" and view is None:
        # integrate() only collects when this exact Run already exists.
        _exit(manager, card["content_sha256"], manager.status(rid), scope)
        status["integration"]["collectible"] = True
    if view and view["validity"] == "valid" and view["gate"] == "ready":
        receipt, check, verifications = _delivery(service, view)
        require(receipt["card_sha256"] == card["content_sha256"] and receipt["grant_id"] == run["grant_id"]
                and worker["delivery"] == "accepted", "Unbound integration delivery")
        worker["delivery"] = "integrated"
        worker["evidence"]["apply_sha256"] = view["receipt_sha256"]
        _acceptance(service, state, record, scope, view, receipt, check, verifications, worker)


def observe(manager, storage, task_id, saved):
    """Read under the host's ledger transaction. No scan, collection or grant refresh."""
    now = int(manager.ledger.clock().timestamp())
    state = joint_service._load(storage, task_id)
    record = collaboration.load_joint_record(manager.ledger, card_id=state["card_id"])
    require(record.task_id == task_id == state["task_id"] and record.worker_runs_root == manager.root
            and record.card_sha256 == state["card_sha256"] and record.grant_id
            and (not saved or saved["card_sha256"] == record.card_sha256), "Joint card changed")
    status = joint_service.status(manager, storage, task_id)
    phase = (status["applied"] or {}).get("phase", "idle")
    scope = joint_service._scope(manager, record.card_id)
    worker = _worker(manager, record, status["joint"], scope)
    _integration(manager, state, record, status, worker)
    if phase == "applied":
        safe_apply.verify_result(DeliveryService(manager), state["integration_run_id"])
    with closing(connect_read_only(manager.database)) as db:
        events = [row[0] for row in db.execute("SELECT to_state FROM run_events WHERE run_id=? ORDER BY id",
                                               (record.worker_run_id,)) if row[0] in RUN_STATES]
    return Observation(record, status, _grant(record), worker, phase, events, now)


def packet_record(obs, head, to, operation_id):
    step = {"COLLECTING": "Collect and verify the existing Worker result",
            "DELIVERED": "Verify the sealed Worker delivery",
            "RUNNING": "Observe the existing Worker",
            "SUCCEEDED": "Review the integration and acceptance state"}.get(obs.worker["run"], "Inspect the Run")
    if obs.phase != "idle":
        step = "Inspect writeback before any other action"
    return dict(schema_version=1, task_id=head.task_id, operation_id=operation_id,
                handoff_epoch=head.handoff_epoch + 1, previous_packet_sha256=head.packet_sha256,
                from_controller=head.controller_id, to_controller=to, created_at=obs.observed_at,
                goal="Complete the approved joint changes", baseline_sha256=obs.record.baseline,
                constraints=["Keep the approved split and never redispatch"],
                acceptance=["Run the frozen integration tests and present one report"],
                grants=[obs.grant], workers=[obs.worker], decisions=["Joint card approved"],
                open_objections=None, next_steps=[step])


def plan(manager, obs, raw, head, presented, intent):
    packet = verify_handoff_packet(raw, expected_sha256=head.packet_sha256)
    joint = obs.status["joint"]
    worker = {key: obs.worker[key] for key in OBSERVATION}
    trusted = not obs.worker["failure"] and (joint["baseline_state"] == "fresh" or obs.phase == "applied")
    snapshot = dict(packet_sha256=head.packet_sha256, observed_at=obs.observed_at,
                    baseline_sha256=obs.record.baseline, safe_apply=obs.phase,
                    grants=[obs.grant | dict(observed_at=obs.observed_at)],
                    workers=[worker | dict(observed_at=obs.observed_at,
                                           integrity="consistent" if trusted else "unconfirmed")])
    integration = obs.status["integration"]
    local_review = (trusted and integration and integration["verified"] and integration["gate"] == "ready"
                    and integration["accepted"] == "pending" and obs.worker["delivery"] == "integrated"
                    and obs.status["next"] in ("accept", "report", "await_user_decision"))
    result = reconcile_takeover(raw, snapshot, current=head, presented=presented,
                                now=int(manager.ledger.clock().timestamp()), intent=intent,
                                local_review_run_id=obs.record.worker_run_id if local_review else None)
    action = result.action
    if action in ("collect", "verify"):
        step = "accept_worker"
    elif action == "integrate":
        if integration and integration.get("collectible"):
            step = "integrate"
        elif integration:
            # A Run already exists but has no ready, verified seal. Do not
            # promote a blocked gate or an uncertain local writer to integrate.
            step = obs.status["next"] if obs.status["next"] in (
                "acceptance_failed", "inspect_integration_gate") else "reconcile"
        elif joint["can_stage"]:
            step = "integrate"
        else:
            step = "controller_edit" if joint["controller_state"] == "pending" else "reconcile"
    elif action == "continue_controller":
        step = obs.status["next"]
        if step == "recover_apply":
            step = "reconcile"  # No outstanding transaction in the writeback journal.
    elif action == "recover":
        step = "recover_apply"
    else:
        step = action
    # The completed write intentionally changed the selected source. These
    # are terminal displays, never permission to repeat the final decision.
    if obs.status["next"] in ("done", "rejected"):
        step = obs.status["next"]
    if integration:
        integration = {k: integration[k] for k in ("run_id", "state", "gate", "verified", "accepted",
                                                   "acceptance_expires_at", "acceptance_expired", "report_sha256")}
    return dict(next=step, action=action, reasons=list(result.reasons), events=obs.events,
                packet=packet, worker=obs.worker, grant=obs.grant, safe_apply=obs.phase,
                metrics_note="用時、用量與費用詳見報告，缺少可信紀錄的項目為未知",
                integration=integration, controller_state=joint["controller_state"],
                requires_user_approval=result.requires_user_approval, redispatch_requires_user_approval=True)
