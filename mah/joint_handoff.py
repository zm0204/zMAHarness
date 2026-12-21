"""Local succession journal and command fence for joint development.

The trusted boundary is the mah ledger on this machine. A lease fences stale
writers, it does not authenticate a person with access to the same account.
"""
from contextlib import closing, contextmanager
from dataclasses import asdict
import json
import os

from .controller_handoff import ControllerLease, project_handoffs, validate_controller_lease
from .db import connect_read_only, transaction
from .handoff_packet import HandoffError, build_handoff_packet, identifier, require, verify_handoff_packet
from .ledger import IDENTIFIER, LedgerError, timestamp, valid_id


def add_commands(joint):
    joint.add_parser("list", help="列出本機共同開發任務（開發中）")
    send = joint.add_parser("handoff", help="將已派工任務交給下一位主控（開發中）")
    send.add_argument("--to", required=True)
    send.add_argument("--operation-id", required=True)
    read = joint.add_parser("takeover", help="核對交接與即時證據，取得下一步（開發中）")
    read.add_argument("--intent", help="選填，例如 retry 會標示需要另行同意")
    for parser in (send, read):
        parser.add_argument("--task-id", required=True)
    for name, parser in joint.choices.items():
        if name != "list":
            parser.add_argument("--controller", required=parser in (send, read), help="主控公開代稱")
            parser.add_argument("--lease", help="交接後推進時必填，取自 takeover")


@contextmanager
def _writer(manager, task_id):
    """Hold across validation AND service writes (which use their own SQLite connections)."""
    from . import delegate_workspace as dw

    if not valid_id(IDENTIFIER, task_id):
        raise LedgerError(2, "Invalid task identifier")
    root = dw._outside(manager.database.parent / "joint-locks")
    root.mkdir(mode=0o700, exist_ok=True)
    path = root / ("writer-" + task_id.casefold() + ".lock")
    if os.path.lexists(path):
        dw._info(path)
    with path.open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise LedgerError(30, "Joint task is busy. Inspect status before continuing") from exc
        yield


def _key(task_id):
    # Windows resolves pair directories without regard to ASCII case.
    return "joint.head." + (task_id.casefold() if os.name == "nt" else task_id)


def _journal(db, task_id):
    """Untrusted packet bytes, detached ledger anchors, and an independent head pin."""
    pin = db.execute("SELECT value FROM schema_meta WHERE key=?", (_key(task_id),)).fetchone()
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='joint_handoffs'").fetchone():
        require(pin is None, "Missing handoff history")
        return None, [], None
    rows = db.execute("""SELECT h.epoch, h.anchor, p.packet FROM joint_handoffs h
                         LEFT JOIN joint_packets p ON p.task=h.task AND p.epoch=h.epoch
                         WHERE h.task=? ORDER BY h.epoch""", (_key(task_id),)).fetchall()
    if not pin and not rows:
        return None, [], None
    require(pin and rows and all(r["epoch"] == i for i, r in enumerate(rows, 1)),
            "Incomplete handoff history")
    saved = json.loads(pin[0])
    events = [(row["packet"], row["anchor"]) for row in rows]
    head = project_handoffs(task_id, saved["origin"], events)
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


def _present(head, controller, lease):
    require(lease == _lease(head), "Controller fenced")
    presented = ControllerLease(head.task_id, controller, head.handoff_epoch, head.packet_sha256)
    validate_controller_lease(head, presented)
    return presented


def _result(head):
    return dict(task_id=head.task_id, controller=head.controller_id,
                epoch=head.handoff_epoch, lease=_lease(head))


def transfer(manager, storage, task_id, *, controller, to, operation_id, lease=None):
    from .joint_observation import observe, packet_record

    with _writer(manager, task_id), transaction(manager.database) as db:
        head, events, saved = _journal(db, task_id)
        if head is None:
            head = ControllerLease(task_id, controller, 0, None)
        else:
            last = verify_handoff_packet(events[-1][0], expected_sha256=head.packet_sha256)
            if operation_id == last["operation_id"]:
                # A lost reply may be retried by the same presenter. Never return
                # a superseded lease or rebuild the event from a later snapshot.
                previous = ControllerLease(task_id, last["from_controller"], head.handoff_epoch - 1,
                                           last["previous_packet_sha256"])
                _present(previous, controller, lease)
                require(to == head.controller_id, "Conflicting operation replay")
                return _result(head)
        _present(head, controller, lease)
        observed = observe(manager, storage, task_id, saved)
        raw, anchor = build_handoff_packet(packet_record(observed, head, to, operation_id))
        if not saved:
            saved = dict(origin=controller, card_sha256=observed.record.card_sha256)
        candidate = project_handoffs(task_id, saved["origin"], [*events, (raw, anchor)])
        require(candidate.handoff_epoch == head.handoff_epoch + 1, "Superseded operation")
        _append(db, task_id, saved, candidate, raw, anchor)
        return _result(candidate)


def _takeover(manager, storage, head, events, saved, controller, lease, intent=None):
    from .joint_observation import observe, plan

    require(head is not None, "No controller transfer recorded")
    presented = _present(head, controller, lease)
    snapshot = observe(manager, storage, head.task_id, saved)
    return _result(head) | plan(manager, snapshot, events[-1][0], head, presented, intent)


def takeover(manager, storage, task_id, *, controller, lease=None, intent=None):
    with _writer(manager, task_id), transaction(manager.database) as db:
        head, events, saved = _journal(db, task_id)
        # Discovery by the named successor is read-only. Every write must
        # supply the complete lease, even when a controller name is reused.
        if head and lease is None:
            lease = _lease(head)
        return _takeover(manager, storage, head, events, saved, controller, lease, intent)


def _tasks(manager):
    with closing(connect_read_only(manager.database)) as db:
        db.execute("BEGIN")
        tasks = []
        for row in db.execute("SELECT task_key, content_json FROM cards ORDER BY created_at"):
            joint = (json.loads(row["content_json"]).get("delivery_scope") or {}).get("joint_task")
            tid = row["task_key"]
            if not joint or joint.get("integrated") or not identifier(tid):
                continue
            head, _, _ = _journal(db, tid)
            run = db.execute("SELECT state FROM runs WHERE run_id=?", (joint["worker"]["run_id"],)).fetchone()
            tasks.append(dict(task_id=tid, controller=head.controller_id if head else None,
                              epoch=head.handoff_epoch if head else 0, worker_state=run["state"] if run else None))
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
        require(scope["joint_task"]["joint_card_id"] == state["card_id"]
                and scope["snapshot"]["run_id"] == state.get("integration_run_id"), "Foreign integration Run")


def _command(manager, storage, args, invoke):
    action = args.action
    if action == "list":
        return _tasks(manager)
    tid = args.task_id
    if action == "handoff":
        return transfer(manager, storage, tid, controller=args.controller, to=args.to,
                        operation_id=args.operation_id, lease=args.lease)
    if action == "takeover":
        return takeover(manager, storage, tid, controller=args.controller, lease=args.lease, intent=args.intent)
    if action == "status" and not (args.controller or args.lease):
        with closing(connect_read_only(manager.database)) as db:
            db.execute("BEGIN")
            head, _, _ = _journal(db, tid)
        if head:
            return dict(task_id=tid, controller=head.controller_id, epoch=head.handoff_epoch, next="takeover")
        return invoke()
    with _writer(manager, tid):
        with transaction(manager.database) as db:
            head, events, saved = _journal(db, tid)
            if head:
                _present(head, args.controller, args.lease)
                require(action not in ("prepare", "dispatch"),
                        "Redispatch requires separate user approval and a new card")
                result = _takeover(manager, storage, head, events, saved, args.controller, args.lease)
                if action == "status":
                    # Paths belong to local status, never the portable packet.
                    from . import joint_service

                    status = invoke()
                    joint = joint_service._scope(manager, status["card_id"])["joint_task"]
                    if result["next"] != "accept":
                        status.pop("next_instruction", None)
                    elif status.get("next_instruction"):
                        status["next_instruction"] += " 兩步都要帶 --controller 與當前 --lease。"
                    return status | dict(next=result["next"], controller_files=joint["controller"]["write_scope"],
                                         shared_files=joint["shared"])
                if result["next"] == "await_user_decision":
                    integration = result["integration"]
                    pinned = integration["report_sha256"]
                    require(pinned and timestamp(manager.ledger.clock()) < integration["acceptance_expires_at"],
                            "Acceptance expired. Check joint takeover")
                    if action == "report":
                        from . import joint_service

                        require(not args.summary_file, "Cannot replace the pending report")
                        built = joint_service._report(manager, joint_service._load(storage, tid))
                        require(built["report_sha256"] == pinned, "Pending report changed")
                        return dict(report_sha256=pinned, blockers=built["receipt"]["blockers"], text=built["text"])
                    if action == "apply":
                        require(getattr(args, "report_sha256", None) == pinned,
                                "請用 --report-sha256 指定使用者看過的最新報告")
                allowed = {"await_user_decision": {"apply", "reject"}, "recover_apply": {"recover"},
                           "accept_worker": {"accept-worker"}, "integrate": {"integrate"},
                           "accept": {"accept"}, "report": {"report"}}
                require(action in allowed.get(result["next"], ()), "Action blocked. Check joint takeover")
            else:
                require(args.lease is None, "Unknown controller lease")
                if action != "prepare":
                    _check_task(db, storage, tid)
        if action != "dispatch":
            return invoke()
    # Dispatch waits synchronously. A first transfer requires the already
    # reserved, unique Worker Run. Releasing here permits observing it live.
    return invoke()


def command(manager, storage, args, invoke):
    try:
        return _command(manager, storage, args, invoke)
    except HandoffError as exc:
        raise LedgerError(10, str(exc)) from exc


@contextmanager
def guard_direct(manager, args):
    """Prevent bypass through generic Run and Delivery commands."""
    if args.group == "delivery" and args.action == "show":
        yield
        return
    with closing(connect_read_only(manager.database)) as db:
        if args.group == "dispatch":
            select, key = "SELECT ?", args.grant
        elif args.group == "delivery":
            select, key = ("SELECT grant_id FROM runs JOIN deliveries USING(run_id) WHERE delivery_id=?",
                           args.delivery_id)
        else:
            select, key = "SELECT grant_id FROM runs WHERE run_id=?", args.run_id
        row = db.execute("SELECT content_json FROM cards JOIN grants USING(card_id) WHERE grant_id=("
                         + select + ")", (key,)).fetchone()
    joint = (json.loads(row[0]).get("delivery_scope") or {}).get("joint_task") if row else None
    if not joint:
        yield
        return
    tid = joint["task_id"]
    with _writer(manager, tid):
        with closing(connect_read_only(manager.database)) as db:
            db.execute("BEGIN")
            try:
                if _journal(db, tid)[0]:
                    raise LedgerError(10, "Controller fenced. Use joint takeover")
            except HandoffError as exc:
                raise LedgerError(10, str(exc)) from exc
        yield
