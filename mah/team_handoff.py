"""Team controller succession on the local joint journal.

The original team card and controller row never change. Every writer checks
the journal under the task lock. Only the already claimed Worker outlives
that lock, and it may publish execution evidence, not advance the team.
"""
from contextlib import ExitStack, closing, contextmanager
from copy import copy
import json
import sqlite3
from time import monotonic, sleep
from types import SimpleNamespace

from . import delivery_ledger, handoff_packet as packet, joint_checkpoint, joint_handoff as journal
from . import joint_service, safe_apply, task_archive, team_delivery, team_dev_tests, team_plan, team_service as service
from .controller_handoff import ControllerLease, check_team_progress, project_handoffs
from .db import transaction
from .delivery_service import DeliveryService
from .ledger import LedgerError, digest, dump, timestamp
from .ledger_reader import connect_read_only


class ReplacedController(LedgerError):
    def __init__(self, message, controller_id):
        super().__init__(10, message)
        self.controller_id = controller_id


@contextmanager
def _checked():
    try:
        yield
    except journal.Replaced as exc:
        raise ReplacedController(str(exc), exc.controller_id) from exc
    except packet.HandoffError as exc:
        raise LedgerError(10, f"交接紀錄或租約不符，請核對帳本，由現任主控執行 mah team takeover 取得租約（{exc}）") from exc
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


def _replay(head, last, controller_id, lease, to, operation_id, confirmation):
    if not last or last["operation_id"] != operation_id:
        return False
    previous = ControllerLease(head.task_id, last["from_controller"], head.handoff_epoch - 1,
                               last["previous_packet_sha256"])
    journal._present(previous, controller_id, lease, current=head)
    packet.require(to == head.controller_id and confirmation == last["confirmation_sha256"],
                   "Conflicting operation replay")
    return True


def _has_transfer(db, task_id):
    with _checked():
        return bool(journal._journal(db, task_id)[0])


def check_before_inputs(database, task_id, controller_id, lease, *, handoff=None):
    """Reject a stale CLI before the sandbox write probe and input reads.

    This never authorizes a write. The service checks again under its lock.
    """
    if database.is_file():
        with closing(connect_read_only(database)) as db:
            db.execute("BEGIN")
            # Team task names share one case-insensitive namespace on every OS.
            # The underlying single-Worker journal uses case-sensitive keys on Linux.
            aliases = db.execute("SELECT task_key FROM cards WHERE task_key=? COLLATE NOCASE AND task_key<>?",
                                 (task_id, task_id))
            if any(_has_transfer(db, row[0]) for row in aliases):
                raise LedgerError(10, "請使用交接時的任務代號原始大小寫，由現任主控執行 mah team takeover")
            if handoff:
                with _checked():
                    head, _, _, last = _history(db, task_id)
                    if _replay(head, last, controller_id, lease, handoff.to, handoff.operation_id,
                               handoff.confirm_controller_sha256):
                        return
            identity(db, task_id, controller_id, lease, read=False)
    elif lease is not None:
        raise LedgerError(10, "找不到租約所屬的本機帳本")


def recheck(db, parent, controller_id):
    """Check the same generation again inside the publication transaction."""
    with _checked():
        head, _, saved, _ = _history(db, parent["team"]["task_id"])
        if head and controller_id != head.controller_id:
            raise journal.Replaced(head.controller_id)
        packet.require(head == parent["head"] and (not head or saved["origin"] == parent["origin"])
                       and controller_id == (head.controller_id if head else parent["origin"]),
                       "Controller fenced")


DISPATCH_WAIT_SECONDS = 30
_NOTHING_DONE = "這次什麼都沒做，可以先用 mah team status 查進度，再直接重送同一個指令"


@contextmanager
def command_lock(manager, task_id, doing, *, task=True, board=False, extra=(), advice=_NOTHING_DONE):
    """Wait out a short check on the same task, always in the order task, board, extra.

    All locks share one limit. Nothing is read or written before the last one is held.
    """
    names = [task_id] * task + ["posts-" + digest(task_id)[:48]] * board + list(extra)
    limit = DISPATCH_WAIT_SECONDS
    deadline = monotonic() + limit
    with ExitStack() as held:
        for name in names:
            try:
                held.enter_context(journal._writer(manager, name, wait=max(0, deadline - monotonic()), doing=doing))
            except journal.Busy as exc:
                raise LedgerError(30, f"等候任務鎖已達 {limit} 秒，{exc.holder or '另一個操作'}還沒結束。{advice}") from exc
        yield


def publication_lock(manager, task_id, lease, doing):
    # A first transfer always takes BOTH locks. Preserve concurrent rulings
    # during a pre-transfer launch. Leased publications also take the task lock.
    return command_lock(manager, task_id, doing, task=lease is not None, board=True)


class _ExitPending(LedgerError):
    """Another dispatch still needs to commit its exit evidence."""


class HandedOver(LedgerError):
    """The Worker ended after another controller took over. Its exit is already recorded."""

    def __init__(self, controller_id):
        super().__init__(31, f"任務已交接，現在由 {controller_id} 負責")
        self.controller_id = controller_id


class DispatchLock(ExitStack):
    """A per-launch manager view for the two existing writer adapters."""

    def __init__(self, manager, task_id, controller_id, lease, doing):
        super().__init__()
        self.doing = doing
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
        self.enter_context(command_lock(self.manager, self.task_id, self.doing))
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

    def _check_transfer(self):
        # A superseded lease never becomes current again, so this needs no lock.
        with _checked(), closing(connect_read_only(self.manager.database)) as db:
            db.execute("BEGIN")
            head = _history(db, self.task_id)[0]
        if head and (head.controller_id, journal._lease(head)) != (self.controller_id, self.lease):
            raise HandedOver(head.controller_id)

    def resume(self):
        if self.released:
            self._check_transfer()
            try:
                self.enter_context(command_lock(self.manager, self.task_id, self.doing + "的收尾檢查", advice=(
                    "Worker 已執行完，收尾檢查還沒做。請用 mah team status 查進度，依提示用 accept-worker 接續原 Run，不可重派")))
                self.released = False
                settled_parent(self.manager, self.task_id, self.controller_id, lease=self.lease, action="collect")
            except LedgerError:
                self._check_transfer()
                raise


def settled_parent(manager, task_id, controller_id, *, lease, action):
    """Exit is recorded without the task lock. Reopen the read snapshot and repeat
    all lease and evidence checks until a sibling that has just ended commits its exit."""
    deadline = monotonic() + DISPATCH_WAIT_SECONDS
    while True:
        try:
            return service._parent(manager, task_id, controller_id, lease=lease, action=action)
        except _ExitPending:
            if monotonic() >= deadline:
                raise
            sleep(0.05)


_FINISHED = {"done", "rejected", "expired_unapplied", "writeback_stopped"}


def _integration(manager, db, parent, run, *, expired, failed, now):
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
    if failed:
        row = db.execute("SELECT delivery_id FROM deliveries WHERE run_id=?", (rid,)).fetchone()
        if row and service._failed_acceptance(delivery_ledger._events(db, row[0])[-1:]):
            return "acceptance_failed", info
    if run["state"] == "COLLECTING":
        return "integrate", info
    if run["state"] not in ("SUCCEEDED", "DELIVERED"):
        return "reconcile", info
    delivery = DeliveryService(manager).journal
    # An expired grant can only be used to decline an unverified integration.
    checked = team_delivery._load(db, delivery, rid, parent["grant_id"], source=False, rejecting=expired, now=now)
    info.update(controller_changes=joint_checkpoint.sealed_changes(checked.review),
                controller_manifest_sha256=checked.review["controller"]["manifest_sha256"])
    if not checked.verified:
        return ("reject" if expired else "accept"), info
    verification = checked.verified["verification_receipt_sha256"]
    expiry = delivery_ledger.joint_expiry(checked.verified["verified_at"])
    info.update(verification_sha256=verification, acceptance_expires_at=expiry)
    pin = delivery_ledger._latest_joint_report(db, rid)
    if pin and pin["verification_receipt_sha256"] == verification:
        info["report_sha256"] = pin["report_sha256"]
    if now < checked.verified["verified_at"]:
        return "clock_error", info
    if now >= expiry:
        return "accept", info
    if not info["report_sha256"]:
        return "report", info
    # Rebuild and verify even a report with blockers. Do not publish a replacement.
    if now < team_delivery._document(delivery, rid, info["report_sha256"])["receipt"]["reported_at"]:
        return "clock_error", info
    team_delivery._latest(db, delivery, checked, "reject", info["report_sha256"], now=now)
    return "await_user_decision", info


def _progress(manager, db, parent, *, now, transferring=False, inspecting=False, collecting=False):
    task = parent["team"]["task_id"]
    state = team_plan._project(db, parent, now)
    closed = inspecting and state["stop_reason"] in ("closed", "superseded")
    closeout = state["stopped"] and not state["integration_run_id"] and (inspecting or collecting)
    runs, rows = [], []
    phase = integration = None
    for child in service._children(manager, parent, db=db):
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
        rows.append(pin | dict(kind=joint["kind"], grant_status=child["grant_status"],
                               participant=joint.get("participant"), round=joint.get("round"),
                               gate=child["gate"], no_change=run["state_reason"] == "no_change"))
        if closeout:
            # A stopped team can inspect its journal even when a peer is no
            # longer observable. Collection checks the target's exit separately.
            continue
        if run["state"] == "RUNNING":
            status, evidence = manager._last_process(db, run, "RUNNING")
            if manager._write_launch_detail(db, run, evidence).get("stage") != "release_pending":
                raise LedgerError(30, "尚未確認啟動，請稍後再查，不能重派")
            if collecting and status == "gone" and manager._last_process(db, run, "LAUNCHING")[0] == "alive":
                raise _ExitPending(30, "另一位 Worker 的退出紀錄尚未完成，請查詢原 Run 再接續收件")
            packet.require(status == "alive" and evidence["pid"] == run["pid"],
                           "Cannot verify Worker process. Inspect the existing Run")
            phase = "observe"
        elif joint["kind"] == "integration":
            packet.require(rid == state["integration_run_id"], "Integration changed")
            if closed and run["acceptance_status"] == "PENDING":
                # Display historical pins only. A closed grant cannot authorize _load.
                delivery = db.execute("SELECT delivery_id FROM deliveries WHERE run_id=?", (rid,)).fetchone()
                history = delivery_ledger._events(db, delivery[0]) if delivery else []
                verification = next((e["payload"]["verification_receipt_sha256"] for e in reversed(history)
                                     if e["kind"] == "verified"), None)
                report = delivery_ledger.current_report(delivery_ledger._latest_joint_report(db, rid), verification)
                integration = dict(run_id=rid, state=run["state"], verification_sha256=verification,
                                   report_sha256=report and report["report_sha256"])
            else:
                phase, integration = _integration(manager, db, parent, run, expired=state["stop_reason"] == "expired",
                                                  failed=rid in state["failed_runs"], now=now)
    stop = state["stop_reason"]
    # Declining a delivery records a discard. Its terminal receipt must remain
    # observable even though the scheduler will never dispatch another round.
    terminal = phase in _FINISHED or phase == "acceptance_failed"
    if stop and not closeout and not collecting and not closed and not terminal and phase != "recover_apply" and not (
            stop == "expired" and integration and (integration["verification_sha256"] or phase == "reject")):
        raise LedgerError(12 if stop in ("expired", "closed") else 10, team_plan.REASONS[stop])
    head = db.execute("SELECT seq, head_sha256 FROM team_discussion_heads WHERE task_id=?", (task,)).fetchone()
    packet.require(head, "Missing team discussion")
    pins = dict(card_sha256=parent["sha"], grant_sha256=grant_digest(parent), runs=runs,
                discussion_seq=head[0], discussion_sha256=head[1],
                report_sha256=integration and integration["report_sha256"],
                verification_sha256=integration and integration["verification_sha256"])
    last = parent["packet"]
    if last:
        check_team_progress(last, pins, stopped=closeout)
        if last["discussion_seq"]:
            row = db.execute("SELECT record_sha256 FROM team_discussion_audit WHERE task_id=? AND seq=?",
                             (task, last["discussion_seq"])).fetchone()
            packet.require(row and row[0] == last["discussion_sha256"], "Team discussion changed")
    return pins, state, rows, phase, integration


def guard(manager, parent, action, decision=None):
    """Check live evidence under the writer lock, preserving the author's rejection and retry rights."""
    with _checked(), closing(connect_read_only(manager.database)) as db:
        db.execute("BEGIN")
        if action == "reject" and team_plan._inactive(parent) in ("closed", "superseded"):
            raise LedgerError(12, delivery_ledger.ENDED)
        parallel = team_plan.parallel_rounds(parent["team"])
        pins, state, rows, phase, integration = _progress(
            manager, db, parent, now=timestamp(manager.ledger.clock()),
            collecting=action in ("collect", "accept-worker"))
        if state["stopped"] and action in ("collect", "accept-worker"):
            packet.require(not state["integration_run_id"], "Team integration already reserved")
            return
        if parallel and phase == "observe" and all(r["kind"] == "round" for r in rows):
            # Per-round checks still fence the running participant and its frozen inputs.
            if action in ("post", "decide", "accept-worker", "dispatch", "collect"):
                return
        if phase == "clock_error":
            raise LedgerError(10, delivery_ledger.CLOCK_ERROR)
        if phase == "acceptance_failed" and action == "reject":
            raise LedgerError(10, delivery_ledger.ENDED)
        if not phase:
            return
        if phase == "reject" and action != "reject":
            raise LedgerError(12, "團隊授權已過期，只能由作者拒絕未驗收的整合")
        if phase == "await_user_decision" and action == "show-report":
            # Only the read path may reopen this report. Publishing is still fenced.
            parent["pinned_report"] = pins["report_sha256"]
            return
        if phase == "acceptance_failed" and action == "accept":
            parent["failure_only"] = True
            return
        if decision and (phase in _FINISHED or phase == "recover_apply"):
            # A lost reply can only expose the recorded outcome. In particular a
            # matching apply must not start a pending write in place of recover.
            kind = "reject" if action == "reject" else "accept_and_apply"
            packet.require(delivery_ledger.previous_decision(
                db, integration["run_id"], kind, decision["decision_ref"], decision["reason"],
                decision.get("report_sha256")), "Missing unique decision")
            packet.require((action == "reject") == (phase == "rejected"), "Inconsistent decision")
            parent["decision_replay"] = integration["run_id"]
            return
        allowed = {"recover_apply": ("recover", "settle"), "accept": ("accept", "reject"), "reject": ("reject",),
                   "report": ("report", "show-report", "reject"), "await_user_decision": ("apply", "reject"),
                   "integrate": ("integrate",)}
        if action not in allowed.get(phase, ()):
            raise LedgerError(10, "目前階段不能執行此操作，請用 mah team takeover 核對進度")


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
            pending = service._controller_pending(manager, parent, checkpoint)
            if state["can_integrate"] and pending:
                raise LedgerError(10, pending["message"])
            parent["expected_changes"] = checkpoint["controller_changes"]
    _confirm(review, confirmation)


def check_seal(parent, review):
    with _checked():
        joint_checkpoint.verify_seal(review, parent.get("expected_changes"))


class StatusHint(str):
    """Distinguish a generated fallback from a participant's own summary."""


def _summary(value):
    return value if packet._summary(value) else None


def _discussion(board):
    issues = [dict(ref=item["ref"], kind=item["kind"], actor=item["actor"], status=item["status"],
                   summary=_summary(item["summary"]) or StatusHint("請在本機用 mah team status 查看這則討論"))
              for item in board["open_disputes"]]
    return dict(unprocessed=board["unprocessed"], needs_review=board["needs_review"], open_disputes=issues)


def _observe(manager, db, parent, *, transferring):
    now = timestamp(manager.ledger.clock())
    pins, state, rows, phase, integration = _progress(
        manager, db, parent, now=now, transferring=transferring, inspecting=not transferring)
    if transferring and (phase in _FINISHED or phase in ("reconcile", "acceptance_failed")):
        raise LedgerError(10, "任務已結束或須查核，不能交接")
    team = parent["team"]
    review = {}
    if state["stopped"] and not state["integration_run_id"]:
        checkpoint = {}
    elif integration:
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
    board = service._discussion_status(manager.ledger, parent, db=db)
    discussion = _discussion(board)
    guidance = {}
    if not transferring:
        controller = parent["head"].controller_id if parent["head"] else parent["origin"]
        if state["stopped"] and not state["integration_run_id"]:
            current = service._stopped(manager, db, parent, controller, state, rows)
        else:
            current = service._guidance(manager, parent, controller, state, rows, board,
                                        db=db, now=now, checkpoint=checkpoint, review=review)
        fields = ("next", "next_step", "stage", "decision_steps", "unfinished_writeback", "unchanged_controller_files",
                  "closeout")
        guidance = {k: current[k] for k in fields if k in current}
        guidance.update(team_dev_tests.pending(db, parent, rows, service._flags(team["task_id"], controller, parent["head"])))
        if current["stage"] == "stopped":
            guidance["stop_reason"] = state["stop_reason"]
        if (current["next"] in ("review_controller_changes", "reject", "observe", "controller_edit")
                or current["next"] in ("accept_worker", "integrate") and "message" in current
                or current["stage"] in ("stopped", "clock_error", "awaiting_decision")):
            guidance["message"] = current["message"]
    title = _summary(team["task"].strip().partition("\n")[0].strip())
    return pins, dict(task=title or StatusHint("請在本機用 mah team status 核對原卡"), task_sha256=digest(team["task"]),
                      card_sha256=parent["sha"], expires_at=parent["expires_at"],
                      controller_scope=team["controller"]["write_scope"], shared=team["shared"],
                      workers=workers, stale=state["stale"], runs=rows, discussion=discussion,
                      integration=integration, **guidance, **checkpoint, **review)


def _result(head):
    flags = service._flags(head.task_id, head.controller_id, head)
    return journal._result(head) | journal.handed_to(head.controller_id, "mah team takeover" + flags)


def transfer(manager, task_id, controller_id, *, to, operation_id, lease=None, confirmation=None):
    with (_checked(), command_lock(manager, task_id, "主控交接", board=True),
          transaction(manager.database) as db):
        head, events, saved, last = _history(db, task_id)
        if _replay(head, last, controller_id, lease, to, operation_id, confirmation):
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


def list_tasks(manager):
    """Read-only discovery for a controller that knows the project but not the task name."""
    now, tasks = timestamp(manager.ledger.clock()), []
    with service._snapshot(manager.database) as db:
        for card in db.execute("SELECT * FROM cards ORDER BY created_at, rowid").fetchall():
            team = (json.loads(card["content_json"]).get("delivery_scope") or {}).get("joint_task") or {}
            if team.get("version") == 2 and team.get("kind") == "team":
                tasks.append(_listed(manager, db, card, now))
    return dict(tasks=tasks, next_step="核對專案、任務代號和主控後，執行該列的 next_step" if tasks
                else "這份帳本沒有團隊任務，請核對設定檔")


def _listed(manager, db, card, now):
    task_id = card["task_key"]
    row = dict(task_id=task_id, project=card["repo_root"], controller=None, epoch=None, stage="reconcile",
               expires_at=None, next_step="請核對帳本與交接紀錄，勿重新出卡或派工")
    try:
        with _checked():
            head = _history(db, task_id)[0]
        origin = db.execute("SELECT controller_id FROM team_controllers WHERE task_id=?", (task_id,)).fetchone()
        row.update(controller=head.controller_id if head else origin[0], epoch=head.handoff_epoch if head else 0)
        parent = service._find(manager, task_id, row["controller"], read=True, db=db)
        archived = task_archive.lookup(db, task_id)
        current = archived or service._status(manager, db, parent, row["controller"], now)
        action = "takeover" if head and not archived else "status"
        row.update(stage=current.get("stage") or "awaiting_approval", expires_at=current.get("expires_at"),
                   next_step=f"mah team {action} --task-id {task_id} --controller-id {row['controller']}")
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        pass  # One damaged task must not hide the others.
    return row


def takeover(manager, task_id, controller_id, *, lease=None):
    with (_checked(), command_lock(manager, task_id, "接手核對", board=True),
          transaction(manager.database) as db):
        parent = service._find(manager, task_id, controller_id, lease=lease, read=True, db=db)
        packet.require(parent and parent["grant_id"], "No approved team recorded")
        head = parent["head"]
        if not head:
            service._check_controller(db, task_id, controller_id, parent)
            state = team_plan._project(db, parent, timestamp(manager.ledger.clock()))
            packet.require(state["stopped"] and not state["integration_run_id"], "No controller transfer recorded")
            head = ControllerLease(task_id, controller_id, 0, None)
        _, view = _observe(manager, db, parent, transferring=False)
        from .import_context import display
        view.update(display(manager.database, parent["team"], full=True))
        return journal._result(head) | view | dict(packet=parent["packet"])
