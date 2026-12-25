"""Local succession journal and command fence for joint development.

The trusted boundary is the mah ledger on this machine. A lease fences stale
writers, it does not authenticate a person with access to the same account.
"""
from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from time import monotonic, sleep

from . import joint_checkpoint
from .controller_handoff import ControllerLease, project_handoffs, validate_controller_lease
from .db import transaction
from .delivery_ledger import CLOCK_ERROR, SOURCE_CHANGED, previous_decision
from .handoff_packet import HandoffError, build_handoff_packet, digest, identifier, require, verify_handoff_packet
from .ledger import DELEGATE_TEMPLATE, IDENTIFIER, LedgerError, bound_scope, timestamp, valid_id
from .ledger_reader import connect_read_only


def add_commands(joint):
    joint.add_parser("list", help="列出本機共同開發任務（開發中）")
    send = joint.add_parser("handoff", help="將已派工任務交給下一位主控（開發中）")
    send.add_argument("--to", required=True)
    send.add_argument("--operation-id", required=True)
    read = joint.add_parser("takeover", help="核對交接與即時證據，取得下一步（開發中）")
    read.add_argument("--intent", help="選填，例如 retry 會標示需要另行同意")
    for parser in (send, read):
        parser.add_argument("--task-id", required=True)
    for parser in (send, joint.choices["integrate"]):
        parser.add_argument("--confirm-controller-sha256", help="現任主控檢閱交接後的檔案差異後，提供 takeover 的確認雜湊")
    for name, parser in joint.choices.items():
        if name != "list":
            parser.add_argument("--controller", required=parser in (send, read), help="主控公開代稱")
            parser.add_argument("--lease", help="交接後推進時必填，取自 takeover")


class Busy(LedgerError):
    """The lock stayed taken. holder is the label its current owner left, if any."""

    def __init__(self, message, holder):
        super().__init__(30, message)
        self.holder = holder


def _label(path, doing=None):
    """A display-only note beside the lock. It never decides who may continue."""
    try:
        if doing is not None:
            if doing or path.exists():
                path.write_text(doing, encoding="utf-8")
            return
        text = path.read_text(encoding="utf-8")
        return text if len(text) <= 80 and text.isprintable() else ""
    except (OSError, ValueError):
        return ""


@contextmanager
def _writer(manager, task_id, *, wait=0, doing=""):
    """Hold across validation AND service writes (which use their own SQLite connections)."""
    from . import delegate_workspace as dw, file_access

    if not valid_id(IDENTIFIER, task_id):
        raise LedgerError(2, "Invalid task identifier")
    root = dw._outside(manager.database.parent / "joint-locks")
    file_access.folder(root)
    path = root / ("writer-" + task_id.casefold() + ".lock")
    # Older versions lock at the end of the file. Never write into the lock file itself.
    note = path.with_suffix(".holder")
    for name in (path, note):
        if os.path.lexists(name):
            dw._info(name)
            file_access.reopen(name)
    with path.open("a+b") as handle:
        deadline = monotonic() + wait
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if not wait:
                    raise Busy("Joint task is busy. Inspect status before continuing", _label(note)) from exc
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise Busy(f"等候任務鎖已達 {wait} 秒，其他操作尚未結束，請查詢狀態後接續", _label(note)) from exc
                sleep(min(0.05, remaining))
        _label(note, doing)
        try:
            yield
        finally:
            _label(note, "")


def _key(task_id):
    # Windows resolves pair directories without regard to ASCII case.
    return "joint.head." + (task_id.casefold() if os.name == "nt" else task_id)


def _journal(db, task_id):
    try:
        return _read_journal(db, task_id)
    except HandoffError:
        raise
    except (sqlite3.Error, ValueError, TypeError, KeyError, RecursionError):
        # SQLite may quote invalid UTF-8 or JSON in its diagnostic.
        raise HandoffError("Invalid handoff history. Check the complete ledger before continuing") from None


def _read_journal(db, task_id):
    """Untrusted packet bytes, detached ledger anchors, and an independent head pin."""
    if os.name == "nt":
        for row in db.execute("SELECT task_key, content_json FROM cards WHERE task_key=? COLLATE NOCASE "
                              "AND task_key<>?", (task_id, task_id)):
            joint = (json.loads(row["content_json"]).get("delivery_scope") or {}).get("joint_task")
            if joint and joint.get("version") != 2:
                if identifier(row["task_key"]):
                    raise HandoffError(f"Use the recorded task spelling: {row['task_key']}")
                raise HandoffError("Check the original task spelling")
    key = _key(task_id)
    pin = db.execute("SELECT value FROM schema_meta WHERE key=?", (key,)).fetchone()
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                      "AND name IN ('joint_handoffs','joint_packets')")}
    anchors = db.execute("SELECT epoch, anchor FROM joint_handoffs WHERE task=? ORDER BY epoch",
                         (key,)).fetchall() if "joint_handoffs" in tables else []
    packets = db.execute("SELECT epoch, packet FROM joint_packets WHERE task=? ORDER BY epoch",
                         (key,)).fetchall() if "joint_packets" in tables else []
    if not pin and not anchors and not packets:
        return None, [], None
    require(pin and anchors and len(anchors) == len(packets)
            and all(a[0] == p[0] == i for i, (a, p) in enumerate(zip(anchors, packets), 1)),
            "Incomplete handoff history. Restore the complete ledger before continuing")
    saved = json.loads(pin[0])
    events = [(p[1], a[1]) for a, p in zip(anchors, packets)]
    require(type(saved) is dict and saved.keys() == {"origin", "head", "card_sha256"}
            and digest(saved["card_sha256"]) and type(saved["head"]) is dict
            and type(saved["head"].get("handoff_epoch")) is int
            and saved["head"]["handoff_epoch"] == len(anchors), "Handoff head mismatch")
    try:
        head = project_handoffs(task_id, saved["origin"], events)
    except HandoffError as exc:
        raise HandoffError(f"{exc}. Inspect the complete handoff history before continuing") from None
    require(len(events) == head.handoff_epoch and saved["head"] == asdict(head), "Handoff head mismatch")
    return head, events, saved


def _append(db, task_id, saved, head, raw, anchor):
    # All three writes (including first-use DDL) commit or roll back together.
    db.execute("""CREATE TABLE IF NOT EXISTS joint_packets (
                  task TEXT, epoch INTEGER, packet BLOB NOT NULL, PRIMARY KEY(task, epoch))""")
    db.execute("""CREATE TABLE IF NOT EXISTS joint_handoffs (
                  task TEXT, epoch INTEGER, anchor TEXT NOT NULL, PRIMARY KEY(task, epoch))""")
    key = _key(task_id)
    db.execute("INSERT INTO joint_packets VALUES (?, ?, ?)", (key, head.handoff_epoch, raw))
    db.execute("INSERT INTO joint_handoffs VALUES (?, ?, ?)", (key, head.handoff_epoch, anchor))
    db.execute("INSERT OR REPLACE INTO schema_meta VALUES (?, ?)",
               (key, json.dumps(saved | {"head": asdict(head)})))


def _lease(head):
    return f"{head.handoff_epoch}.{head.packet_sha256}" if head.handoff_epoch else None


class Replaced(HandoffError):
    """Another controller holds the task. The caller must not be told to take it back."""

    def __init__(self, controller_id):
        super().__init__(f"任務已交接，現在由 {controller_id} 負責，請由現任主控操作（Controller fenced）")
        self.controller_id = controller_id


def _present(head, controller, lease, *, current=None):
    if controller != head.controller_id:
        raise Replaced((current or head).controller_id)
    require(lease == _lease(head), "Controller fenced")
    presented = ControllerLease(head.task_id, controller, head.handoff_epoch, head.packet_sha256)
    validate_controller_lease(head, presented)
    return presented


def _result(head):
    return dict(task_id=head.task_id, controller=head.controller_id,
                epoch=head.handoff_epoch, lease=_lease(head))


def handed_to(controller_id, command):
    """The one line that the next controller can paste, wherever its conversation starts."""
    return dict(next_step=command, message=f"已交接給 {controller_id}。請把 next_step 整行交給下一位主控，在 "
                f"{Path(__file__).resolve().parents[1]} 執行。這個對話請停止編輯和操作。")


def transfer(manager, storage, task_id, *, controller, to, operation_id, lease=None, confirmation=None):
    from . import joint_recovery
    from .joint_observation import observe, packet_record

    with _writer(manager, task_id), transaction(manager.database) as db:
        head, events, saved = _journal(db, task_id)
        last = None
        if head is None:
            head = ControllerLease(task_id, controller, 0, None)
        else:
            last = verify_handoff_packet(events[-1][0], expected_sha256=head.packet_sha256)
            if operation_id == last["operation_id"]:
                # A lost reply may be retried by the same presenter. Never return
                # a superseded lease or rebuild the event from a later snapshot.
                previous = ControllerLease(task_id, last["from_controller"], head.handoff_epoch - 1,
                                           last["previous_packet_sha256"])
                _present(previous, controller, lease, current=head)
                require(to == head.controller_id, "Conflicting operation replay")
                return _result(head)
        _present(head, controller, lease)
        observed = joint_recovery.transfer_observation(manager, storage, task_id, saved, last) if saved else None
        if observed is None:
            observed = observe(manager, storage, task_id, saved)
            require(observed.status["integration"] or "controller_changes" in observed.status,
                    "Cannot verify controller files. Inspect joint status before transfer")
            review = joint_checkpoint.review(observed.status, last, head) if last else {}
            joint_checkpoint.confirm(review, confirmation)
        raw, anchor = build_handoff_packet(packet_record(observed, head, to, operation_id))
        if not saved:
            saved = dict(origin=controller, card_sha256=observed.record.card_sha256)
        candidate = project_handoffs(task_id, saved["origin"], [*events, (raw, anchor)])
        require(candidate.handoff_epoch == head.handoff_epoch + 1, "Superseded operation")
        _append(db, task_id, saved, candidate, raw, anchor)
        return _result(candidate)


def _references(database, db, saved, *, full=False):
    from .import_context import display
    card = db.execute("SELECT content_json FROM cards WHERE content_sha256=?", (saved["card_sha256"],)).fetchone()
    if not card or sha256(card[0].encode()).hexdigest() != saved["card_sha256"]:
        return {}
    joint = json.loads(card[0])["delivery_scope"]["joint_task"]
    return display(database, joint, full=full)


def _takeover(manager, storage, head, events, saved, controller, lease, intent=None, *, restore=False):
    from . import joint_recovery
    from .joint_observation import observe, plan, restore_report

    require(head is not None, "No controller transfer recorded")
    presented = _present(head, controller, lease)
    pending = joint_recovery.pending(manager, storage, head.task_id, saved, intent=intent)
    if pending:
        packet = verify_handoff_packet(events[-1][0], expected_sha256=head.packet_sha256)
        return _result(head) | pending | dict(packet=packet)
    snapshot = observe(manager, storage, head.task_id, saved)
    if snapshot.status["next"] == "clock_error":
        # The live observation can predate the handoff packet itself. It
        # cannot authorize any action until the clock has been corrected.
        return _result(head) | dict(next="clock_error", next_instruction=CLOCK_ERROR, action=None,
                                    reasons=["clock_error"], requires_user_approval=False,
                                    redispatch_requires_user_approval=True)
    result = _result(head) | plan(manager, snapshot, events[-1][0], head, presented, intent)
    if "imports" in snapshot.status:
        result.update(imports=snapshot.status["imports"], reference_text=snapshot.status["reference_text"])
    if restore:
        restore_report(storage, snapshot, result)
    review = joint_checkpoint.review(snapshot.status, result["packet"], head)
    if review.get("sealed_controller_changed"):
        result["reasons"].append("sealed_controller_changed")
        return result | review | dict(next="reconcile", action="reconcile")
    if result["next"] == "integrate" and not result["integration"]:
        require(snapshot.status.get("controller_changes"), "Cannot verify controller files. Inspect joint status")
        result["controller_checkpoint"] = snapshot.status["controller_changes"]
        if review:
            result.update(next="review_controller_changes", action="review_controller_changes")
    return result | review


def takeover(manager, storage, task_id, *, controller, lease=None, intent=None, display=False):
    """Unleased planner probes retain reconciliation diagnostics. CLI readers see the final outcome."""
    from .joint_service import status_reader

    with _writer(manager, task_id), transaction(manager.database) as db:
        manager = status_reader(manager)
        head, events, saved = _journal(db, task_id)
        # Discovery by the named successor is read-only. Every write must
        # supply the complete lease, even when a controller name is reused.
        restore = lease is not None and intent is None
        if head and lease is None:
            lease = _lease(head)
        if head and (display or restore):
            _present(head, controller, lease)
            closed = _closed(db, head, saved)
            if closed:
                return closed | _references(manager.database, db, saved)
        result = _takeover(manager, storage, head, events, saved, controller, lease, intent, restore=restore)
        if result["next"] in ("recover_apply", "clock_error"):
            result.update(_references(manager.database, db, saved, full=True))
        return result


def _terminal(db, tid, saved, *, detail=False):
    """List and anonymous status read the ledger only, without scanning or repairing a workspace."""
    from . import joint_service, safe_apply

    if not saved:
        return None
    rows = db.execute("SELECT r.run_id, r.acceptance_status, c.content_json FROM cards c "
                      "JOIN grants g USING(card_id) JOIN runs r USING(grant_id) "
                      "WHERE c.task_key=? AND r.acceptance_status IN ('ACCEPTED','REJECTED')", (tid,))
    for rid, accepted, raw in rows:
        scope = json.loads(raw).get("delivery_scope") or {}
        joint = scope.get("joint_task") or {}
        if (joint.get("integrated") and joint.get("joint_card_sha256") == saved["card_sha256"]
                and scope["snapshot"]["run_id"] == rid):
            step = joint_service._writeback_step(accepted.lower(), safe_apply._status(db, rid))
            if step != "recover_apply":
                if detail:
                    return dict(next=step, integration_run_id=rid, next_instruction=f"請用 mah audit {rid} 查看整合與決定。")
                return step


def _closed(db, head, saved):
    # Even a missing Worker receipt or report cannot invalidate a completed rollback.
    step = _terminal(db, head.task_id, saved)
    if step in ("expired_unapplied", "writeback_stopped"):
        return _result(head) | dict(next=step, action=None, reasons=[], requires_user_approval=False,
                                    redispatch_requires_user_approval=True)


def _team_marker(tid):
    return dict(task_id=tid, kind="team", next="team_only", action=None, reasons=["team_task"],
                message="這是團隊任務，請用 mah team list 查看目前主控和下一步。單一 Worker 指令無法接手。")


def _tasks(manager):
    with closing(connect_read_only(manager.database)) as db:
        db.execute("BEGIN")
        tasks, teams = [], set()
        for row in db.execute("SELECT task_key, content_json FROM cards ORDER BY created_at"):
            joint = (json.loads(row["content_json"]).get("delivery_scope") or {}).get("joint_task")
            tid = row["task_key"]
            if not joint or joint.get("integrated") or not identifier(tid):
                continue
            if joint.get("version") == 2:
                if tid not in teams:
                    tasks.append(_team_marker(tid))
                    teams.add(tid)
                continue
            try:
                head, _, saved = _journal(db, tid)
            except HandoffError:
                tasks.append(dict(task_id=tid, controller=None, epoch=None, worker_state=None,
                                  next="reconcile", reasons=["invalid_handoff_history"]))
                continue
            run = db.execute("SELECT state FROM runs WHERE run_id=?", (joint["worker"]["run_id"],)).fetchone()
            task = dict(task_id=tid, controller=head.controller_id if head else None,
                        epoch=head.handoff_epoch if head else 0, worker_state=run["state"] if run else None)
            outcome = _terminal(db, tid, saved)
            if outcome:
                task["next"] = outcome
            tasks.append(task)
        return {"tasks": tasks}


def _check_task(db, storage, tid):
    """A copied service file must not select a different task's fence."""
    from . import joint_service

    state = joint_service._load(storage, tid)
    card = db.execute("SELECT task_key, content_sha256 FROM cards WHERE card_id=?", (state["card_id"],)).fetchone()
    require(card and tid == state["task_id"] == card["task_key"] and card["content_sha256"] == state["card_sha256"],
            "Foreign joint task")
    if state.get("integration_run_id") or state.get("integration_card_id"):
        row = db.execute("SELECT task_key, content_json FROM cards WHERE card_id=?",
                         (state.get("integration_card_id"),)).fetchone()
        require(row and row["task_key"] == tid, "Foreign integration card")
        scope = json.loads(row["content_json"])["delivery_scope"]
        require(scope.get("joint_task", {}).get("joint_card_id") == state["card_id"]
                and scope["snapshot"]["run_id"] == state.get("integration_run_id"), "Foreign integration Run")
    return state


def recover(manager, storage, task_id, *, controller=None, lease=None, allow_terminal=False):
    """Rebuild recovery authority on every call, including retries by local service callers."""
    from . import joint_recovery, safe_apply
    from .delivery_service import DeliveryService

    try:
        with _writer(manager, task_id):
            with transaction(manager.database) as db:
                head, _, saved = _journal(db, task_id)
                if head:
                    _present(head, controller, lease)
                else:
                    require(lease is None, "Unknown controller lease")
                state = _check_task(db, storage, task_id)
                checked = joint_recovery.pending(manager, storage, task_id, saved)
                if not checked and allow_terminal:
                    run_id = state.get("integration_run_id")
                    require(run_id, "Nothing to recover")
                    result = safe_apply.status(DeliveryService(manager), run_id)
                    run = db.execute("SELECT acceptance_status FROM runs WHERE run_id=?", (run_id,)).fetchone()
                    if not result and run and run["acceptance_status"] == "ACCEPTED":
                        raise LedgerError(20, "舊決定缺少共同開發確認紀錄，請重新出卡")
                    return result
                require(checked, "No pending writeback")
            return joint_recovery._recover(manager, checked)
    except HandoffError as exc:
        raise LedgerError(10, str(exc)) from exc


def settle(manager, storage, task_id, *, state_sha256, decision_ref, reason, controller=None, lease=None,
           approved_via="codex_prompt", confirm=None):
    """The author ends a writeback that recovery could not undo. The fence is the one of recover."""
    from . import joint_recovery, safe_apply, settle as settling
    from .delivery_service import DeliveryService

    try:
        with _writer(manager, task_id):
            with transaction(manager.database) as db:
                head, _, saved = _journal(db, task_id)
                if head:
                    _present(head, controller, lease)
                else:
                    require(lease is None, "Unknown controller lease")
                run_id = _check_task(db, storage, task_id).get("integration_run_id")
                require(run_id, "Nothing to recover")
                joint_recovery.settling(manager, storage, task_id, saved, run_id)
            settling.settle(DeliveryService(manager), run_id, task_id=task_id, state_sha256=state_sha256,
                            decision_ref=decision_ref, reason=reason, approved_via=approved_via, confirm=confirm)
            return safe_apply.status(DeliveryService(manager), run_id)
    except HandoffError as exc:
        raise LedgerError(10, str(exc)) from exc


def _command(manager, storage, args, invoke):
    action = args.action
    if action == "list":
        return _tasks(manager)
    tid = args.task_id
    # Old ledgers may contain both kinds. Preserve the single Worker's original
    # spelling, service binding and lease even when a team used the same name.
    with closing(connect_read_only(manager.database)) as db:
        team_only = False
        for row in db.execute("SELECT content_json FROM cards WHERE task_key=?", (tid,)):
            joint = (json.loads(row["content_json"]).get("delivery_scope") or {}).get("joint_task")
            if joint and joint.get("version") == 1 and not joint.get("integrated"):
                team_only = False
                break
            if joint and joint.get("version") == 2:
                team_only = True
        if team_only:
            if action in ("status", "takeover"):
                return _team_marker(tid)
            raise LedgerError(10, "團隊任務不能用單一 Worker 指令操作，請依團隊卡確認下一步")
        from . import task_archive
        archived = task_archive.lookup(db, tid)
        if archived:
            head, _, _ = _journal(db, tid)
            if head and (action != "status" or args.controller or args.lease):
                _present(head, args.controller, args.lease)
            if action in ("status", "report"):
                return task_archive.display(archived, manager.database, report=action == "report")
            task_archive.block(archived)
    confirmation = getattr(args, "confirm_controller_sha256", None)
    if action == "handoff":
        sent = transfer(manager, storage, tid, controller=args.controller, to=args.to,
                        operation_id=args.operation_id, lease=args.lease, confirmation=confirmation)
        return sent | handed_to(args.to, f"mah joint takeover --task-id {tid} --controller {args.to}")
    if action == "takeover":
        return takeover(manager, storage, tid, controller=args.controller, lease=args.lease,
                        intent=args.intent, display=True)
    if action == "recover":
        require(confirmation is None, "Unexpected controller confirmation")
        return recover(manager, storage, tid, controller=args.controller, lease=args.lease)
    if action == "settle":  # Like recover, it checks the current controller itself.
        return invoke()
    if action == "status" and not (args.controller or args.lease):
        with closing(connect_read_only(manager.database)) as db:
            db.execute("BEGIN")
            head, _, saved = _journal(db, tid)
            if head:
                outcome = _terminal(db, tid, saved, detail=True)
                return (dict(task_id=tid, controller=head.controller_id, epoch=head.handoff_epoch)
                        | (outcome or dict(next="takeover")) | _references(manager.database, db, saved))
        return invoke()
    reading = action == "status"
    with nullcontext() if reading else _writer(manager, tid):
        with closing(connect_read_only(manager.database)) if reading else transaction(manager.database) as db:
            if reading:
                db.execute("BEGIN")
            head, events, saved = _journal(db, tid)
            if head:
                _present(head, args.controller, args.lease)
            if action == "report" and not getattr(args, "summary_file", None) and (head or not args.lease):
                previous = task_archive.decided_report(manager, db, tid, 1, saved["card_sha256"] if saved else None)
                if previous:
                    return previous
            if head:
                require(action not in ("prepare", "dispatch"),
                        "Redispatch requires separate user approval and a new card")
                if action in ("reject", "apply"):
                    require(getattr(args, "decision_ref", None) and getattr(args, "reason", None),
                            "請提供本次作者決定代號和理由")
                    state = _check_task(db, storage, tid)
                    rid = state.get("integration_run_id")
                    kind = "reject" if action == "reject" else "accept_and_apply"
                    if rid and previous_decision(db, rid, kind, args.decision_ref, args.reason,
                                                 getattr(args, "report_sha256", None)):
                        # Only read the committed outcome, never restart a pending write.
                        from . import safe_apply
                        from .delivery_service import DeliveryService

                        require(saved["card_sha256"] == state["card_sha256"], "Joint card changed")
                        if action == "reject":
                            return DeliveryService(manager).result(rid)
                        from .joint_service import _writeback_step

                        write = safe_apply._status(db, rid)
                        require(write, "Missing writeback outcome")
                        return write | dict(next=_writeback_step("accepted", write))
                closed = _closed(db, head, saved)
                if closed:
                    require(action == "status", "Action blocked. Writeback has stopped")
                    return closed | _terminal(db, tid, saved, detail=True)
                result = _takeover(manager, storage, head, events, saved, args.controller, args.lease,
                                   restore=action == "report")
                if action == "status":
                    if result["next"] == "recover_apply":
                        return result
                    # Paths belong to local status, never the portable packet.
                    from . import joint_service

                    status = invoke()
                    if "integration_run_id" in status and status["next"] == result["next"]:
                        return status
                    joint = joint_service._scope(manager, status["card_id"])["joint_task"]
                    if result["next"] not in ("accept", "clock_error"):
                        status.pop("next_instruction", None)
                    elif result["next"] == "accept" and status.get("next_instruction"):
                        status["next_instruction"] += " 兩步都要帶 --controller 與當前 --lease。"
                    for field in ("controller_diff", "controller_review_sha256", "reasons"):
                        if field in result:
                            status[field] = result[field]
                    return status | dict(next=result["next"], controller_files=joint["controller"]["write_scope"],
                                         shared_files=joint["shared"])
                integration = result.get("integration")
                if result["next"] == "clock_error":
                    raise LedgerError(10, CLOCK_ERROR)
                if (integration and integration.get("accepted") == "pending" and integration["report_sha256"]
                        and result["next"] in ("stop_and_inspect", "reconcile")):
                    if action == "apply":
                        raise LedgerError(20, SOURCE_CHANGED)
                    if action == "report":
                        result["next"] = "await_user_decision"
                if result["next"] == "await_user_decision":
                    integration = result["integration"]
                    pinned = integration["report_sha256"]
                    require(pinned and timestamp(manager.ledger.clock()) < integration["acceptance_expires_at"],
                            "Acceptance expired. Check joint takeover")
                    if action == "report":
                        from . import joint_service

                        state = joint_service._load(storage, tid)
                        built = joint_service._report(manager, state)
                        require(built["report_sha256"] == pinned, "Pending report changed")
                        # Only a report the author cannot adopt may be replaced, to record how it was resolved.
                        replace = args.summary_file and built["receipt"]["blockers"]
                        require(replace or not args.summary_file, "Cannot replace the pending report")
                        if not replace:
                            output = joint_service.report_output(manager, state, built)
                            return _report_progress(output, joint_service.status(manager, storage, tid))
                        result["next"] = "report"
                    if action == "apply":
                        require(getattr(args, "report_sha256", None) == pinned,
                                "請用 --report-sha256 指定使用者看過的最新報告")
                allowed = {"await_user_decision": {"apply", "reject"},
                           "accept_worker": {"accept-worker"}, "integrate": {"integrate"},
                           "review_controller_changes": {"integrate"},
                           "accept": {"accept"}, "report": {"report"}}
                if action == "accept-worker" and result["next"] == "observe" and "collection_pending" in result["reasons"]:
                    from .delivery_service import CollectionInProgress

                    raise CollectionInProgress("（mah joint takeover）")
                rejecting = (action == "reject" and integration and integration.get("accepted") == "pending"
                             and (integration["gate"] == "ready" or result["next"] == "acceptance_failed"))
                require(rejecting or action in allowed.get(result["next"], ()), "Action blocked. Check joint takeover")
                if action == "integrate":
                    joint_checkpoint.confirm(result, confirmation)
            else:
                require(args.lease is None, "Unknown controller lease")
                require(confirmation is None, "No controller transfer recorded")
                if action != "prepare":
                    _check_task(db, storage, tid)
        if action in ("accept-worker", "integrate", "accept", "report", "apply"):
            from . import joint_service

            if action == "integrate" and head:
                with joint_checkpoint.bind(tid, result):
                    output = invoke()
            elif action == "report":
                # Decode once here so explicit JSON null cannot select the default summary.
                from .cli import _json_file

                summary = None
                if args.summary_file:
                    summary = _json_file(args.summary_file, "報告摘要")
                    if summary is None:
                        raise LedgerError(2, "summary 預期 JSON 物件")
                built = joint_service.report(manager, storage, tid, summary=summary)
                output = joint_service.report_output(manager, joint_service._load(storage, tid), built)
            else:
                output = invoke()
            if not isinstance(output, dict):
                return output
            if action == "accept":
                output["tests"] = joint_service.acceptance_output(manager, storage, tid, output["tests"])
            if head:
                with transaction(manager.database) as db:
                    progress = _closed(db, head, saved) or _takeover(
                        manager, storage, head, events, saved, args.controller, args.lease)
            else:
                progress = joint_service.status(manager, storage, tid)
            if action == "report":
                return _report_progress(output, joint_service.status(manager, storage, tid) if head else progress)
            return output | dict(next=progress["next"])
        if action != "dispatch":
            return invoke()
    # Dispatch waits synchronously. A first transfer waits for a confirmed
    # launch. Releasing here permits observing the live Worker.
    return invoke()


def _report_progress(output, progress):
    result = output | dict(next=progress["next"])
    if progress["next"] == "stop_and_inspect":
        result["message"] = progress.get("next_instruction") or "無法確認專案狀態，請先核對，不能採納。"
        if "changed_project_files" in progress:
            result["changed_project_files"] = progress["changed_project_files"]
    return result


def command(manager, storage, args, invoke):
    try:
        if args.action == "status":
            from . import joint_service

            # All nested readers must see the same committed version, including
            # the lease check that selects anonymous or detailed status.
            reader = joint_service.status_reader(manager)
            return joint_service.stable_read(reader, lambda: _command(
                reader, storage, args, lambda: joint_service.status(reader, storage, args.task_id)))
        return _command(manager, storage, args, invoke)
    except HandoffError as exc:
        raise LedgerError(10, str(exc)) from exc


def _direct_binding(db, args):
    """Resolve the entire command target in one SQLite snapshot."""
    delivery = run = None
    if args.group == "dispatch":
        grant_id = args.grant
    else:
        if args.group == "delivery":
            delivery = db.execute("SELECT * FROM deliveries WHERE delivery_id=?", (args.delivery_id,)).fetchone()
            if not delivery:
                raise LedgerError(20, "Delivery does not exist")
        run_id = delivery["run_id"] if delivery else args.run_id
        run = db.execute("SELECT grant_id, task_sha256 FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if not run:
            raise LedgerError(20, "Run does not exist")
        grant_id = run["grant_id"]
    row = db.execute("""SELECT task_key, card_id, content_json, content_sha256, dispatch_scope_json
                        FROM cards JOIN grants USING(card_id) WHERE grant_id=?""", (grant_id,)).fetchone()
    if not row:
        if args.group == "dispatch" and getattr(args, "template", None) != DELEGATE_TEMPLATE:
            # Non-writing adapters perform their own configuration and grant checks.
            return None
        raise LedgerError(10, "Missing Grant or card binding")
    if sha256(row["content_json"].encode()).hexdigest() != row["content_sha256"]:
        raise LedgerError(10, "Invalid command card")
    content = json.loads(row["content_json"])
    scope = content.get("delivery_scope") or {}
    joint = scope.get("joint_task")
    team = isinstance(joint, dict) and joint.get("version") == 2
    if joint:
        from . import task_archive
        task_archive.block(task_archive.lookup(db, row["task_key"]))
    if team:
        if joint.get("kind") not in ("round", "integration"):
            raise LedgerError(10, "團隊授權不能直接派工，請先依團隊卡建立輪次卡")
        if args.group in {"verify", "accept", "reject", "reject-result"}:
            raise LedgerError(10, "團隊 Run 不接受一般驗收或採納決定，請依團隊卡進行驗收並保留成果")
        if args.group == "dispatch" and joint["kind"] == "integration":
            raise LedgerError(10, "整合只能由 mah 在本機執行，請依團隊卡進行整合")
    saved = json.loads(row["dispatch_scope_json"] or "{}")
    if joint != (saved.get("delivery_scope") or {}).get("joint_task"):
        raise LedgerError(10, "Joint Grant binding mismatch")
    if "joint_task" not in scope:
        return None
    tid = row["task_key"]
    try:
        target = scope["snapshot"]["run_id"]
        valid = (joint["task_id"] == tid == content["task_key"]
                 and saved == bound_scope(content, row["content_sha256"])
                 and (team or joint.get("integrated") or joint["worker"]["run_id"] == target)
                 and (run is None or (run_id == target and run["task_sha256"] == content["task_sha256"])))
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        raise LedgerError(10, "Invalid joint command binding")
    return tid, row["card_id"], row["content_sha256"], grant_id, target, tuple(delivery) if delivery else None


@contextmanager
def guard_direct(manager, args):
    """Prevent bypass through generic Run and Delivery commands."""
    from .relay_ledger import bound_task

    with closing(connect_read_only(manager.database)) as db:
        db.execute("BEGIN")
        relay = bound_task(db, run_id=getattr(args, "run_id", None) if args.group != "dispatch" else None,
                           delivery_id=getattr(args, "delivery_id", None), grant_id=getattr(args, "grant", None))
        if relay and not (args.group == "delivery" and args.action == "show"):
            raise LedgerError(10, f"這是接力任務，請用 mah relay status --task-id {relay} 查看由誰負責和下一步。這次沒有改變任何東西")
        binding = _direct_binding(db, args)
    if not binding or (args.group == "delivery" and args.action == "show"):
        yield
        return
    tid = binding[0]
    with _writer(manager, tid):
        with closing(connect_read_only(manager.database)) as db:
            db.execute("BEGIN")
            try:
                require(_direct_binding(db, args) == binding, "Joint command target changed")
                if args.group in {"verify", "accept", "reject", "reject-result"}:
                    raise LedgerError(10, "共同開發 Run 的驗收與決定只能走共同流程，請先查 mah joint status")
                head = _journal(db, tid)[0]
                if head:
                    raise Replaced(head.controller_id)
            except HandoffError as exc:
                raise LedgerError(10, str(exc)) from exc
        yield
