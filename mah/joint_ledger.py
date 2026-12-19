"""Replay one joint task from controller-owned, append-only records (schema 1).

The controller pins the full set of expected Runs in 'opened' *before* launch.
It owns storage, actor authentication and dispatch. Persist a non-None result
of prepare_append with a unique operation_id and an atomic compare-and-swap on
(task_id, expected_seq). On conflict reread the stream. Never use a missing
record, a timeout or a replay as permission to launch anything.

Use UTC ledger timestamps. A 'checkpoint' is also the controller's heartbeat.
'progress' is an optional adapter step label, never proof of life or success.
Version 1 payloads use stable step IDs.

* opened: task_sha256, source_sha256, max_age_seconds, workers mapping each
  name to {run_id, grant_id, template, task_sha256} (the Worker's own task).
* checkpoint: phase (working/blocked/interrupted/ready), step, checkpoint_sha256
  (nullable until ready). A working heartbeat expires at max_age_seconds.
* progress: run_id, step. observed: observation(...) from the same Run.
* integration_started: source_sha256, basis_sha256. integrated adds receipt_sha256.

Only mah supplies 'observed' from a fresh RunManager.status(run_id), audit_run
and, for sealed work, DeliveryLedger.show. Sample them together and retry a
torn read. Keep raw results, messages, paths and process identities out of the
stream. Read the task and its latest sequence in one snapshot.

    view = project(rows, task_id=task_id, expected_seq=head, now=timestamp(clock()),
                   source_sha256=current_source_digest)

Recheck the agreed input scope and all evidence immediately before integration.

Persist 'integration_started' with the returned basis_sha256 before applying
anything. An open intent requires reconciliation of the external effect.
Record 'integrated' only with the controller's receipt for that same basis.
These records cannot make stale inputs current. LedgerError(20) means stop
and reconcile the history, never fall back to a previously successful view.
"""
from copy import deepcopy
from datetime import datetime
import re

from .ledger import (DELEGATE_TEMPLATE, EXECUTION_TERMINAL_STATES, REFUND_STATES,
                     RUN_ID, SHA256, TEMPLATES, TRANSITIONS, LedgerError, digest,
                     dump, timestamp, valid_id)


# Same alphabet as delivery_events.operation_id. No import of the delivery
# service, which discovers local executables.
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_:-]{0,127}")
_ACTORS = dict(opened="controller", checkpoint="controller", progress="adapter",
               observed="mah", integration_started="controller", integrated="controller")
_BINDING = ("run_id", "grant_id", "template", "task_sha256")
_RUN = (*_BINDING, "state", "acceptance_status", "result_sha256", "dispatch_consumed",
        "exit_code", "task_evidence", "completion_evidence")
_DELIVERY = ("run_id", "delivery_id", "receipt_sha256", "seq", "check_id", "validity",
             "gate", "verified", "verified_at", "accepted")
_INTEGRITY = ("archive", "source", "result")


def _require(condition, message):
    if not condition:
        raise LedgerError(20, message)


def _fields(obj, *keys):
    _require(isinstance(obj, dict) and obj.keys() == set(keys), "Unexpected joint ledger fields")


def _time(value):
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise LedgerError(20, "Invalid joint ledger timestamp") from exc
    _require(parsed.utcoffset() is not None and parsed.utcoffset().total_seconds() == 0
             and timestamp(parsed) == value, "Expected a canonical UTC Ledger timestamp")
    return parsed


def _pick(obj, keys):
    _require(isinstance(obj, dict) and all(key in obj for key in keys), "Incomplete Run observation")
    return {key: obj[key] for key in keys}


def _binding(row):
    _require(valid_id(RUN_ID, row["run_id"]) and valid_id(_ID, row["grant_id"])
             and valid_id(SHA256, row["task_sha256"]) and isinstance(row["template"], str)
             and row["template"] in TEMPLATES, "Invalid Run binding")


def _validate_observation(p):
    _fields(p, *_RUN, "observed_at", "process", "delivery", "integrity")
    _time(p["observed_at"])
    _binding(p)
    _require(isinstance(p["state"], str) and p["state"] in (*TRANSITIONS, *EXECUTION_TERMINAL_STATES)
             and p["acceptance_status"] in ("PENDING", "ACCEPTED", "REJECTED", "MERGED", "DISCARDED")
             and (p["result_sha256"] is None or valid_id(SHA256, p["result_sha256"]))
             and type(p["dispatch_consumed"]) is int and p["dispatch_consumed"] in (0, 1)
             and (p["exit_code"] is None or type(p["exit_code"]) is int)
             and p["process"] in (None, "alive", "gone", "reused", "unknown", "missing")
             and p["task_evidence"] in ("verified", "missing", "unreadable", "mismatch", "invalid_bundle_template")
             and p["completion_evidence"] in ("verified", "missing", "unreadable", "invalid_done",
                                               "missing_result", "result_mismatch"), "Invalid Run observation")
    integrity = p["integrity"]
    _fields(integrity, *_INTEGRITY)
    _require(integrity["archive"] in (None, "consistent", "corrupt")
             and integrity["source"] in (None, "unchanged", "changed", "skipped")
             and integrity["result"] in (None, "consistent", "pending", "missing", "mismatch",
                                          "unreadable", "unrecorded"), "Invalid audit integrity")
    d = p["delivery"]
    if d is not None:
        _fields(d, *_DELIVERY)
        _require(p["template"] == DELEGATE_TEMPLATE and d["run_id"] == p["run_id"]
                 and valid_id(_ID, d["delivery_id"]) and valid_id(SHA256, d["receipt_sha256"])
                 and type(d["seq"]) is int and d["seq"] > 0
                 and (d["check_id"] is None or valid_id(_ID, d["check_id"]))
                 and d["validity"] in ("valid", "invalid", "stale", "discarded")
                 and d["gate"] in ("pending", "ready", "blocked") and type(d["verified"]) is bool
                 and d["accepted"] in ("pending", "accepted", "rejected"), "Invalid delivery observation")
        if d["verified_at"] is not None:
            _require(d["verified"] and _time(d["verified_at"]) <= _time(p["observed_at"]),
                     "Conflicting verification timestamp")


def observation(status, *, observed_at, audit=None, delivery=None):
    """Whitelist a trusted observation. A missing audit can never establish success."""
    p = _pick(status, _RUN)
    if "verification" in status and p["state"] == "SUCCEEDED":
        keys = ("run_id", "template", "task_sha256", "result_sha256", "decision")
        _require(_pick(status["verification"], keys) == _pick(p | dict(decision="verified"), keys),
                 "Verification conflicts with successful Run")
    process = status.get("process_evidence", {})
    _require(isinstance(process, dict), "Malformed process evidence")
    live = process.get("status")
    if live == "alive":
        recorded = process.get("recorded")
        _require(isinstance(recorded, dict) and type(recorded.get("pid")) is int
                 and 0 < recorded["pid"] <= 0xFFFFFFFF and isinstance(recorded.get("identity"), str)
                 and recorded["identity"].strip() and (p["state"] == "LAUNCHING"
                 or (type(status.get("pid")) is int and recorded["pid"] == status["pid"])),
                 "Process is not bound to this Run")
    d = _pick(delivery, _DELIVERY) if delivery is not None else None
    integrity = dict.fromkeys(_INTEGRITY)
    if audit is not None:
        _require(isinstance(audit, dict), "Invalid audit")
        keys = ("run_id", "grant_id", "template", "state", "acceptance_status", "result_sha256")
        _require(_pick(audit.get("run"), keys) == _pick(p, keys), "Run changed during audit")
        keys = ("delivery_id", "receipt_sha256", "seq", "check_id", "verified", "verified_at",
                "validity", "gate", "accepted")
        _require("delivery" in audit and (audit["delivery"] is None if d is None else
                 _pick(audit["delivery"], keys) == _pick(d, keys)), "Delivery changed during audit")
        integrity = _pick(audit.get("integrity"), _INTEGRITY)
    p.update(observed_at=observed_at, process=live, delivery=d, integrity=integrity)
    _validate_observation(p)
    return p


def _advance(old, new):
    """Snapshots may skip intermediate Run events, but cannot rewrite final facts."""
    if old is None:
        return
    _require(old["observed_at"] <= new["observed_at"], "Older Run observation")
    _require(new["dispatch_consumed"] <= old["dispatch_consumed"], "Run debit was already returned")
    reachable = {old["state"]}
    pending = list(reachable)
    while pending:
        state = pending.pop()
        for target in TRANSITIONS.get(state, ()):
            if target not in reachable:
                reachable.add(target)
                pending.append(target)
    _require(new["state"] in reachable, "Run state regressed or changed after termination")
    for key in ("result_sha256", "exit_code"):
        _require(old[key] is None or old[key] == new[key], "Run evidence changed")
    _require(old["acceptance_status"] in ("PENDING", new["acceptance_status"]), "Run decision changed")
    before, after = old["delivery"], new["delivery"]
    if before is not None:
        _require(after is not None and all(before[k] == after[k] for k in ("delivery_id", "receipt_sha256"))
                 and (after == before or after["seq"] > before["seq"])
                 and (before["validity"] == "valid" or after["validity"] != "valid")
                 and (not before["verified"] or (after["verified"] and before["check_id"] == after["check_id"]
                                                  and before["verified_at"] == after["verified_at"]))
                 and before["accepted"] in ("pending", after["accepted"]), "Delivery history conflicts")


def _worker_action(p):
    """Classify the latest fresh evidence for one Worker."""
    state, decision = p["state"], p["acceptance_status"]
    delivery, integrity = p["delivery"], p["integrity"]
    if state in REFUND_STATES or state in ("FAILED", "ABANDONED", "SUBMISSION_UNKNOWN", "TIMED_OUT"):
        return "reconcile", state.lower()
    if decision in ("REJECTED", "DISCARDED", "MERGED"):
        return "reconcile", decision.lower()
    if not p["dispatch_consumed"] or (decision == "ACCEPTED" and state != "SUCCEEDED"):
        return "reconcile", "run_conflict"
    if state in ("RESERVED", "PREPARED"):
        return "reconcile", "launch_unconfirmed"
    if p["task_evidence"] != "verified" or p["exit_code"] not in (None, 0):
        return "reconcile", "task_or_exit_conflict"
    if (integrity["result"] in ("missing", "mismatch", "unreadable")
            or integrity["archive"] == "corrupt" or integrity["source"] in ("changed", "skipped")):
        return "reconcile", "integrity_conflict"
    if state in ("LAUNCHING", "RUNNING"):
        if (p["process"] != "alive" or p["completion_evidence"] != "missing"
                or delivery or p["result_sha256"] or p["exit_code"] is not None
                or integrity["result"] not in (None, "pending")):
            return "reconcile", "execution_uncertain"
        return "wait", state.lower()
    if p["process"] is not None or p["completion_evidence"] != "verified":
        return "reconcile", "completion_unconfirmed"
    if state == "COLLECTING" and delivery is None:
        return "collect", "collection_pending"
    if not p["result_sha256"]:
        return "reconcile", "missing_result_hash"
    if p["template"] == DELEGATE_TEMPLATE:
        if not delivery or delivery["validity"] != "valid":
            return "reconcile", "delivery_not_valid"
        if integrity != dict(archive="consistent", source="unchanged", result=None):
            return "reconcile", "delivery_integrity"
        if (delivery["accepted"] != decision.lower() or delivery["verified"] != (state == "SUCCEEDED")
                or delivery["verified"] != (delivery["verified_at"] is not None)):
            return "reconcile", "delivery_conflict"
        if delivery["gate"] == "pending" and state in ("COLLECTING", "DELIVERED"):
            return "check", "gate_pending"
        if delivery["gate"] != "ready" or not delivery["check_id"] or state == "COLLECTING":
            return "reconcile", "gate_not_ready"
        # A ready delivery requires at least seal, check start and finish,
        # followed by independent events for verification and adoption.
        if delivery["seq"] < 3 + delivery["verified"] + (decision == "ACCEPTED"):
            return "reconcile", "delivery_history_incomplete"
        if state == "DELIVERED":
            return "verify", "verification_pending"
    elif integrity != dict(archive=None, source=None, result="consistent"):
        return "reconcile", "result_integrity"
    if state != "SUCCEEDED":
        return "reconcile", "unverified_run"
    if decision == "ACCEPTED":
        return "ready", "accepted"
    return "decide", "acceptance_pending"


def _fresh(ts, now, seconds):
    return 0 <= (now - _time(ts)).total_seconds() < seconds


def _worker_view(binding, p, progress, now, seconds):
    view = dict(binding, state=None, acceptance_status=None, observed_at=None, progress=progress,
                running=None, action="reconcile", reason="run_unobserved")
    if p is None:
        return view
    view.update(p)
    if not _fresh(p["observed_at"], now, seconds):
        view.update(reason="observation_expired")
        return view
    state = p["state"]
    if state in ("RUNNING", "TIMED_OUT", "SUBMISSION_UNKNOWN") and p["process"] == "alive":
        view["running"] = True
    elif (state in ("RESERVED", "PREPARED", "COLLECTING", "SUCCEEDED", "DELIVERED", *REFUND_STATES)
          and p["process"] is None) or p["process"] in ("gone", "reused"):
        view["running"] = False
    view["action"], view["reason"] = _worker_action(p)
    return view


class _Replay:
    def __init__(self, events):
        self.operations = {}
        self.by_run = {}
        self.deliveries = {}
        self.observations = {}
        self.progress = {}
        self.checkpoint = None
        self.intent = None
        self.receipt = None
        self.last_ts = ""
        self.task_id = None
        for event in events:
            self.add(deepcopy(event))

    def add(self, row):
        _fields(row, "schema_version", "task_id", "seq", "operation_id", "ts", "kind", "actor", "payload")
        op, kind, ts = row["operation_id"], row["kind"], row["ts"]
        _require(type(row["schema_version"]) is int and row["schema_version"] == 1
                 and valid_id(_ID, row["task_id"]) and valid_id(_ID, op)
                 and isinstance(kind, str) and kind in _ACTORS and row["actor"] == _ACTORS[kind]
                 and type(row["seq"]) is int, "Invalid joint event or actor")
        now = _time(ts)
        if op in self.operations:
            _require(self.operations[op] == row and dump(self.operations[op]) == dump(row),
                     "Conflicting operation replay")
            return
        _require(row["seq"] == len(self.operations) + 1 and ts >= self.last_ts,
                 "Joint history gap, reordering or clock regression")
        p = row["payload"]
        if not self.operations:
            _require(kind == "opened", "Missing task definition")
            self.task_id = row["task_id"]
            self.opened_at = ts
            self._open(p)
        else:
            _require(self.task_id == row["task_id"] and kind != "opened", "Task identity changed")
            self._apply(kind, p, ts, now)
        self.last_ts = ts
        self.operations[op] = row

    def _open(self, p):
        _fields(p, "task_sha256", "source_sha256", "max_age_seconds", "workers")
        _require(valid_id(SHA256, p["task_sha256"]) and valid_id(SHA256, p["source_sha256"])
                 and type(p["max_age_seconds"]) is int and p["max_age_seconds"] > 0
                 and isinstance(p["workers"], dict) and p["workers"], "Invalid joint task")
        for name, binding in p["workers"].items():
            _fields(binding, *_BINDING)
            _binding(binding)
            _require(valid_id(_ID, name) and binding["run_id"] not in self.by_run,
                     "Invalid Worker name or shared Run")
            self.by_run[binding["run_id"]] = binding
        self.plan = p

    def _apply(self, kind, p, ts, now):
        if kind == "checkpoint":
            _fields(p, "phase", "step", "checkpoint_sha256")
            _require(p["phase"] in ("working", "ready", "blocked", "interrupted")
                     and valid_id(_ID, p["step"]) and (valid_id(SHA256, p["checkpoint_sha256"])
                     or (p["checkpoint_sha256"] is None and p["phase"] != "ready")),
                     "Invalid controller checkpoint")
            self.checkpoint = dict(p, ts=ts)
        elif kind == "progress":
            _fields(p, "run_id", "step")
            _require(valid_id(RUN_ID, p["run_id"]) and p["run_id"] in self.by_run
                     and valid_id(_ID, p["step"]), "Unbound Worker progress")
            last = self.observations.get(p["run_id"])
            _require(last is None or last["state"] not in EXECUTION_TERMINAL_STATES,
                     "Unexpected progress after execution finished")
            self.progress[p["run_id"]] = dict(step=p["step"], ts=ts)
        elif kind == "observed":
            _validate_observation(p)
            run_id = p["run_id"]
            _require(self.by_run.get(run_id) == _pick(p, _BINDING), "Observation belongs to another Run")
            _require(self.opened_at <= p["observed_at"] <= ts, "Observation outside task lifetime")
            if p["delivery"] is not None:
                owner = self.deliveries.setdefault(p["delivery"]["delivery_id"], run_id)
                _require(owner == run_id, "Same delivery claimed by different Runs")
            _advance(self.observations.get(run_id), p)
            self.observations[run_id] = p
        else:
            starting = kind == "integration_started"
            if starting:
                _fields(p, "source_sha256", "basis_sha256")
            else:
                _fields(p, "source_sha256", "basis_sha256", "receipt_sha256")
                _require(valid_id(SHA256, p["receipt_sha256"]), "Invalid integration receipt")
            view = self.view(now, p["source_sha256"])
            _require(valid_id(SHA256, p["basis_sha256"]) and p["basis_sha256"] == view["basis_sha256"],
                     "Missing or changed integration evidence")
            if starting:
                _require(view["can_integrate"], "Integration already attempted")
                self.intent = p["basis_sha256"]
            else:
                _require(self.intent == p["basis_sha256"] and self.receipt is None,
                         "Integration has no matching open intent")
                self.receipt = p["receipt_sha256"]

    def view(self, now, source_sha256):
        _require(self.operations and timestamp(now) >= self.last_ts, "Empty history or future event")
        seconds = self.plan["max_age_seconds"]
        controller = dict(phase=None, step=None, ts=None, checkpoint_sha256=None, running=None,
                          action="reconcile", reason="checkpoint_missing")
        if self.checkpoint:
            controller.update(self.checkpoint)
            phase = controller["phase"]
            if not _fresh(controller["ts"], now, seconds):
                controller.update(reason="checkpoint_expired")
            else:
                action = {"working": "continue", "ready": "ready"}.get(phase, "reconcile")
                controller.update(running=phase == "working", action=action, reason=phase)
        workers = {}
        for name, binding in self.plan["workers"].items():
            run_id = binding["run_id"]
            workers[name] = _worker_view(binding, self.observations.get(run_id),
                                         self.progress.get(run_id), now, seconds)
        actions = {participant["action"] for participant in (controller, *workers.values())}
        basis = None
        if source_sha256 != self.plan["source_sha256"]:
            action, reason = "reconcile", "source_changed_or_missing"
        elif "reconcile" in actions:
            action, reason = "reconcile", "check_participants"
        elif "wait" in actions and actions <= {"ready", "wait"}:
            action, reason = "wait", "worker_active"
        elif actions != {"ready"}:
            action, reason = "continue", "work_pending"
        else:
            # Refreshing a live check alone must not change the identity of the work.
            basis = digest(dump(dict(task_id=self.task_id, plan=self.plan,
                checkpoint_sha256=controller["checkpoint_sha256"],
                results={key: (p["result_sha256"], p["delivery"]) for key, p in self.observations.items()})))
            action, reason = "integrate", "all_ready"
        if self.intent:
            if basis != self.intent:
                action, reason = "reconcile", "integration_evidence_changed"
            elif self.receipt:
                action, reason = "complete", "integration_recorded"
            else:
                action, reason = "reconcile", "integration_unconfirmed"
        return dict(task_id=self.task_id, task_sha256=self.plan["task_sha256"], seq=len(self.operations),
                    source_sha256=self.plan["source_sha256"], max_age_seconds=seconds,
                    controller=controller, workers=workers, action=action, reason=reason,
                    can_integrate=action == "integrate", basis_sha256=basis,
                    integration_basis_sha256=self.intent, receipt_sha256=self.receipt)


def project(events, *, now, source_sha256=None, task_id=None, expected_seq=None):
    """Rebuild a JSON-safe handoff. Missing current source evidence fails closed.

    running=None means unknown. The controller's activity is inferred from
    its latest heartbeat. Worker activity requires a fresh process observation.
    Pass task_id and expected_seq from storage to catch a wrong or truncated
    stream. Without them the caller must supply the entire authoritative stream.
    Recorded state and historical receipts remain visible during reconciliation.
    Only can_integrate authorizes preparing an intent, never a dispatch.
    """
    history = _Replay(events)
    _require(task_id is None or history.task_id == task_id, "Unexpected joint task")
    _require(expected_seq is None or (type(expected_seq) is int and expected_seq == len(history.operations)),
             "Stale joint history")
    return history.view(_time(now), source_sha256)


def prepare_append(events, *, task_id, expected_seq, operation_id, kind, actor, payload, ts):
    """Validate one proposed append. None means an already recorded operation.

    Logical replay precedes the sequence check, just as in DeliveryLedger.
    A retry timestamp never refreshes a heartbeat or an observation.
    """
    history = _Replay(events)
    _require(type(expected_seq) is int and expected_seq >= 0 and valid_id(_ID, operation_id),
             "Invalid expected sequence or operation ID")
    row = dict(schema_version=1, task_id=task_id, seq=expected_seq + 1, operation_id=operation_id,
               kind=kind, actor=actor, payload=deepcopy(payload), ts=ts)
    previous = history.operations.get(operation_id)
    if previous is not None:
        row.update(seq=previous["seq"], ts=previous["ts"])
    history.add(row)
    return None if previous else row
