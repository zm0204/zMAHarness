"""Team controller succession on the local joint journal.

The original team card and controller row never change. Every writer checks
the journal under the task lock. Only the already claimed Worker outlives
that lock, and it may publish execution evidence, not advance the team.
"""
from contextlib import ExitStack, closing, contextmanager, nullcontext
from copy import copy
from types import SimpleNamespace

from . import delivery_ledger, handoff_packet as packet, joint_checkpoint, joint_handoff as journal
from . import joint_service, safe_apply, team_delivery, team_plan, team_service as service
from .controller_handoff import ControllerLease, check_team_progress, project_handoffs
from .db import connect_read_only, transaction
from .delivery_service import DeliveryService
from .ledger import LedgerError, digest, dump, timestamp


@contextmanager
def _checked():
    try:
        yield
    except packet.HandoffError as exc:
        raise LedgerError(10, f"交接紀錄或租約不符，請核對完整帳本與主控代號（{exc}）") from exc
    except LedgerError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise LedgerError(20, "無法核對團隊交接，請在本機檢查帳本、工作副本和封存") from exc


def grant_digest(parent):
    return digest(dump([parent[k] for k in ("grant_id", "approved_at", "approved_via", "expires_at", "sha")]))


def _history(db, task_id):
    head, events, saved = journal._journal(db, task_id)
    last = None
    if head:
        last = packet.verify_handoff_packet(events[-1][0], expected_sha256=head.packet_sha256)
        packet.require(last["schema_version"] == 3 and saved["card_sha256"] == last["card_sha256"],
                       "Team card mismatch")
    return head, events, saved, last


def identity(db, task_id, controller_id, lease, *, read):
    with _checked():
        head, _, saved, last = _history(db, task_id)
        if not head:
            packet.require(lease is None, "Unknown lease")
            return None, None, controller_id
        journal._present(head, controller_id, journal._lease(head) if read and lease is None else lease)
        return head, last, saved["origin"]


def check_before_inputs(database, task_id, controller_id, lease):
    """Reject a stale CLI before the sandbox write probe and input reads.

    This never authorizes a write. The service checks again under its lock.
    """
    if database.is_file():
        with closing(connect_read_only(database)) as db:
            db.execute("BEGIN")
            identity(db, task_id, controller_id, lease, read=False)
    elif lease is not None:
        raise LedgerError(10, "找不到租約所屬的本機帳本")


def recheck(db, parent, controller_id):
    """Check the same generation again inside the publication transaction."""
    with _checked():
        head, _, saved, _ = _history(db, parent["team"]["task_id"])
        packet.require(head == parent["head"] and (not head or saved["origin"] == parent["origin"])
                       and controller_id == (head.controller_id if head else parent["origin"]),
                       "Controller fenced")


@contextmanager
def publication_lock(manager, task_id, lease):
    # A first transfer always takes BOTH locks. Preserve concurrent rulings
    # during a pre-transfer launch. Leased publications also take the task lock.
    lock = journal._writer(manager, task_id) if lease is not None else nullcontext()
    with lock, service._board_writer(manager, task_id):
        yield


class DispatchLock(ExitStack):
    """A per-launch manager view for the two existing writer adapters."""

    def __init__(self, manager, task_id, controller_id, lease):
        super().__init__()
        # dispatch requires the adapter to be bound to that exact manager.
        # Keep the two callbacks local to this launch, even for concurrent tasks.
        self.manager = manager
        self.launch = copy(manager)
        self.launch.mark_write_releasing = self.mark_write_releasing
        self.launch.record_write_exit = self.record_write_exit
        self.task_id = task_id
        self.controller_id = controller_id
        self.lease = lease
        self.released = False

    def __enter__(self):
        self.enter_context(journal._writer(self.manager, self.task_id))
        return self

    def mark_write_releasing(self, run_id, process):
        # Both launchers have recorded RUNNING and the exact process identity
        # before authorizing execution. Never unlock an unconfirmed claim.
        self.manager.mark_write_releasing(run_id, process)
        self.close()
        self.released = True

    def record_write_exit(self, *args, **kwargs):
        self.manager.record_write_exit(*args, **kwargs)
        # The managed adapter collects internally immediately after this call.
        self.resume()

    def resume(self):
        if self.released:
            self.enter_context(journal._writer(self.manager, self.task_id))
            self.released = False
            service._parent(self.manager, self.task_id, self.controller_id, lease=self.lease, action="collect")


def _integration(manager, db, parent, run):
    rid = run["run_id"]
    info = dict(run_id=rid, state=run["state"], report_sha256=None, verification_sha256=None)
    decision = run["acceptance_status"]
    if decision != "PENDING":
        applied = safe_apply._status(db, rid)
        step = joint_service._writeback_step(decision.lower(), applied)
        if step == "recover_apply":
            packet.require(applied["phase"] in safe_apply._PENDING, "Unknown writeback")
            # Read the decision itself. A rollback must not depend on the
            # report file or an editable controller workspace still existing.
            delivery = db.execute("SELECT delivery_id FROM deliveries WHERE run_id=?", (rid,)).fetchone()
            decisions = [e["payload"] for e in delivery_ledger._events(db, delivery[0]) if e["kind"] == "decision"]
            packet.require(len(decisions) == 1 and decisions[0]["decision"] == "accept_and_apply",
                           "Missing team decision")
            info.update(safe_apply=applied["phase"], report_sha256=decisions[0]["report_sha256"],
                        verification_sha256=decisions[0]["verification_receipt_sha256"])
        return step or "reconcile", info
    if run["state"] == "COLLECTING":
        return "integrate", info
    if run["state"] not in ("SUCCEEDED", "DELIVERED"):
        return "reconcile", info
    delivery = DeliveryService(manager).journal
    checked = team_delivery._load(db, delivery, rid, parent["grant_id"], source=False)
    info.update(controller_changes=joint_checkpoint.sealed_changes(checked.review),
                controller_manifest_sha256=checked.review["controller"]["manifest_sha256"])
    if not checked.verified:
        return "accept", info
    verification = checked.verified["verification_receipt_sha256"]
    expiry = delivery_ledger.joint_expiry(checked.verified["verified_at"])
    info.update(verification_sha256=verification, acceptance_expires_at=expiry)
    pin = delivery_ledger._latest_joint_report(db, rid)
    if pin and pin["verification_receipt_sha256"] == verification:
        info["report_sha256"] = pin["report_sha256"]
    if timestamp(manager.ledger.clock()) >= expiry:
        return "accept", info
    if not info["report_sha256"]:
        return "report", info
    # Rebuild and verify even a report with blockers. Do not publish a replacement.
    team_delivery._latest(db, delivery, checked, "reject", info["report_sha256"])
    return "await_user_decision", info


def _progress(manager, db, parent, *, transferring=False):
    task = parent["team"]["task_id"]
    state = team_plan._project(db, parent, timestamp(manager.ledger.clock()))
    runs, rows = [], []
    phase = integration = None
    for child in service._children(manager, parent):
        run = child["run"]
        if (not run and child["grant_status"] != "ACTIVE") or (run and not run["dispatch_consumed"]):
            continue
        joint = child["card"]["delivery_scope"]["joint_task"]
        if not run or run["state"] in ("RESERVED", "PREPARED", "LAUNCHING"):
            if transferring:
                raise LedgerError(30, "尚未確認啟動，暫緩交接。請稍後查詢原 Run 再重試")
            rows.append(dict(run_id=child["card"]["delivery_scope"]["snapshot"]["run_id"],
                             participant=joint.get("participant"), round=joint.get("round"),
                             state=run["state"] if run else "unreserved", kind=joint["kind"],
                             grant_status=child["grant_status"], gate=child["gate"]))
            if run and run["state"] == "LAUNCHING":
                phase = "observe"
            continue
        rid = run["run_id"]
        receipt = db.execute("SELECT receipt_sha256 FROM deliveries WHERE run_id=?", (rid,)).fetchone()
        pin = dict(run_id=rid, state=run["state"], card_sha256=child["card_sha256"],
                   receipt_sha256=receipt[0] if receipt else None)
        runs.append(pin)
        rows.append(pin | dict(participant=joint.get("participant"), round=joint.get("round"),
                               gate=child["gate"], no_change=run["state_reason"] == "no_change"))
        if run["state"] == "RUNNING":
            status, evidence = manager._last_process(db, run, "RUNNING")
            if manager._write_launch_detail(db, run, evidence).get("stage") != "release_pending":
                raise LedgerError(30, "尚未確認啟動，請稍後再查，不能重派")
            packet.require(status == "alive" and evidence["pid"] == run["pid"],
                           "Cannot verify Worker process. Inspect the existing Run")
            phase = "observe"
        elif joint["kind"] == "integration":
            packet.require(rid == state["integration_run_id"], "Integration changed")
            phase, integration = _integration(manager, db, parent, run)
    stop = state["stop_reason"]
    if stop and phase != "recover_apply" and not (
            stop == "expired" and integration and integration["verification_sha256"]):
        raise LedgerError(12 if stop in ("expired", "closed") else 10, team_plan.REASONS[stop])
    head = db.execute("SELECT seq, head_sha256 FROM team_discussion_heads WHERE task_id=?", (task,)).fetchone()
    packet.require(head, "Missing team discussion")
    pins = dict(card_sha256=parent["sha"], grant_sha256=grant_digest(parent), runs=runs,
                discussion_seq=head[0], discussion_sha256=head[1],
                report_sha256=integration and integration["report_sha256"],
                verification_sha256=integration and integration["verification_sha256"])
    last = parent["packet"]
    if last:
        check_team_progress(last, pins)
        if last["discussion_seq"]:
            row = db.execute("SELECT record_sha256 FROM team_discussion_audit WHERE task_id=? AND seq=?",
                             (task, last["discussion_seq"])).fetchone()
            packet.require(row and row[0] == last["discussion_sha256"], "Team discussion changed")
    return pins, state, rows, phase, integration


def guard(manager, parent, action):
    """Called by _parent while its caller owns the writer lock, including final decision commands."""
    with _checked(), closing(connect_read_only(manager.database)) as db:
        db.execute("BEGIN")
        _, _, _, phase, _ = _progress(manager, db, parent)
        if phase:
            allowed = {"recover_apply": ("recover",), "accept": ("accept",), "report": ("report", "reject"),
                       "await_user_decision": ("apply", "reject"), "integrate": ("integrate",)}
            packet.require(action in allowed.get(phase, ()), "Action blocked. Check team takeover")


def _checkpoint(manager, parent):
    snapshot = service._controller_snapshot(manager, parent["card"])
    checkpoint = joint_checkpoint.capture(SimpleNamespace(controller=snapshot))
    review = {}
    if parent["head"]:
        before = dict(controller_changes=parent["packet"]["controller_files"])
        review = joint_checkpoint.review(checkpoint | dict(integration=None), before, parent["head"])
    return checkpoint, review


def _confirm(review, confirmation):
    if review.get("controller_review_sha256") != confirmation:
        raise LedgerError(10, "請先用 mah team takeover 檢閱主控差異，再提供 --confirm-controller-sha256")


def confirm_integration(manager, parent, state, confirmation):
    review = {}
    rid = state["integration_run_id"]
    if parent["head"] and (not rid or manager.ledger.get_run(rid)["state"] in ("RESERVED", "PREPARED")):
        with _checked():
            checkpoint, review = _checkpoint(manager, parent)
            parent["expected_changes"] = checkpoint["controller_changes"]
    _confirm(review, confirmation)


def check_seal(parent, review):
    with _checked():
        joint_checkpoint.verify_seal(review, parent.get("expected_changes"))


def _summary(value):
    return value if packet._summary(value) else None


def _discussion(manager, parent):
    board = service._discussion_status(manager.ledger, parent)
    issues = [dict(ref=item["ref"], kind=item["kind"], actor=item["actor"], status=item["status"],
                   summary=_summary(item["summary"]) or "請在本機用 mah team status 查看這則討論")
              for item in board["open_disputes"]]
    return dict(unprocessed=board["unprocessed"], needs_review=board["needs_review"], open_disputes=issues)


def _next(state, rows, discussion, review):
    for row in rows:
        if row["state"] in ("unreserved", "RESERVED", "PREPARED"):
            if row["kind"] == "integration" and review:
                return "review_controller_changes", "請檢閱主控差異，確認後再接續整合"
            action = "integrate" if row["kind"] == "integration" else "dispatch"
            return action, "請以原參數續跑 mah team " + action
        if row["state"] == "COLLECTING":
            return "accept_worker", "mah team accept-worker --run-id " + row["run_id"]
    for key in ("unprocessed", "needs_review"):
        if discussion[key]:
            suffix = " --close-reason <理由>" if key == "needs_review" else ""
            return "accept_worker", "mah team accept-worker --run-id " + discussion[key][0] + suffix
    if discussion["open_disputes"]:
        issue = discussion["open_disputes"][0]
        if issue["status"] == "pending_user":
            return "await_user_decision", "請作者決定 " + issue["ref"] + "，再用 mah team decide 記錄"
        return "resolve_dispute", "請用 mah team post 裁決 " + issue["ref"]
    if state["can_integrate"]:
        if review:
            return "review_controller_changes", "請檢閱主控差異，確認後再整合"
        return "integrate", "mah team integrate"
    step = service._next(state, rows)
    return ("dispatch" if step.startswith("mah team dispatch") else "inspect"), step


def _observe(manager, db, parent, *, transferring):
    pins, state, rows, phase, integration = _progress(manager, db, parent, transferring=transferring)
    if phase in ("done", "rejected", "expired_unapplied", "writeback_stopped", "reconcile"):
        if transferring:
            raise LedgerError(10, "任務已結束或須查核，不能交接")
        return pins, dict(next=phase, next_step="請核對整合與寫回結果，勿重送決定", integration=integration)
    team = parent["team"]
    review = {}
    if integration:
        checkpoint = dict(controller_changes=integration.get("controller_changes"), controller_files=None)
    else:
        checkpoint, review = _checkpoint(manager, parent)
    # The card holds arbitrary instructions, argv and private paths. Only
    # copy explicitly public fields; status remains the local detailed view.
    packet.require(all(packet._file(p) for p in team_plan._all_paths(team)), "Invalid team file summary")
    workers = state["workers"]
    for spec in team["workers"]:
        role = spec["participant"]
        worker = workers[role]
        worker.update(write_scope=spec["write_scope"], depends=spec["depends"], max_rounds=spec["max_rounds"],
                      adapter=spec["adapter"], model=spec["model"] if packet.model_identifier(spec["model"]) else None,
                      latest_run=next((r for r in reversed(rows) if r["participant"] == role), None))
    discussion = _discussion(manager, parent)
    if phase:
        step = {"observe": "Worker 執行中，僅可觀察。稍後再查 mah team takeover，勿重派",
                "recover_apply": "只可用 mah team recover 復原，勿重送決定",
                "await_user_decision": "請作者核對同一份報告，決定前勿寫回"}.get(phase, "mah team " + phase)
    else:
        phase, step = _next(state, rows, discussion, review)
    title = _summary(team["task"].strip().partition("\n")[0].strip())
    return pins, dict(task=title or "請在本機用 mah team status 核對原卡", task_sha256=digest(team["task"]),
                      card_sha256=parent["sha"], expires_at=parent["expires_at"],
                      controller_scope=team["controller"]["write_scope"], shared=team["shared"],
                      workers=workers, stale=state["stale"], runs=rows, discussion=discussion,
                      integration=integration, next=phase, next_step=step, **checkpoint, **review)


def _result(head):
    return journal._result(head) | dict(next_step="請新主控執行 mah team takeover")


def transfer(manager, task_id, controller_id, *, to, operation_id, lease=None, confirmation=None):
    with (_checked(), journal._writer(manager, task_id), service._board_writer(manager, task_id),
          transaction(manager.database) as db):
        head, events, saved, last = _history(db, task_id)
        if last and last["operation_id"] == operation_id:
            previous = ControllerLease(task_id, last["from_controller"], head.handoff_epoch - 1,
                                       last["previous_packet_sha256"])
            journal._present(previous, controller_id, lease)
            packet.require(to == head.controller_id and confirmation == last["confirmation_sha256"],
                           "Conflicting operation replay")
            service._find(manager, task_id, to, lease=journal._lease(head))
            return _result(head)
        parent = service._parent(manager, task_id, controller_id, lease=lease, action="handoff")
        pins, view = _observe(manager, db, parent, transferring=True)
        _confirm(view, confirmation)
        if head is None:
            head = ControllerLease(task_id, controller_id, 0, None)
            saved = dict(origin=controller_id, card_sha256=parent["sha"])
        created = max(int(manager.ledger.clock().timestamp()), last["created_at"] if last else 0)
        raw, anchor = packet.build_handoff_packet(dict(
            schema_version=3, task_id=task_id, from_controller=controller_id, to_controller=to,
            operation_id=operation_id, created_at=created, handoff_epoch=head.handoff_epoch + 1,
            previous_packet_sha256=head.packet_sha256, confirmation_sha256=confirmation,
            controller_files=view["controller_files"], **pins))
        candidate = project_handoffs(task_id, saved["origin"], [*events, (raw, anchor)])
        packet.require(candidate.handoff_epoch == head.handoff_epoch + 1, "Superseded operation")
        journal._append(db, task_id, saved, candidate, raw, anchor)
        return _result(candidate)


def takeover(manager, task_id, controller_id, *, lease=None):
    with (_checked(), journal._writer(manager, task_id), service._board_writer(manager, task_id),
          transaction(manager.database) as db):
        parent = service._find(manager, task_id, controller_id, lease=lease, read=True)
        packet.require(parent and parent["head"], "No controller transfer recorded")
        _, view = _observe(manager, db, parent, transferring=False)
        return journal._result(parent["head"]) | view | dict(packet=parent["packet"])
