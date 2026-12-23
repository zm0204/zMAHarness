"""Read the durable task receipt without opening a disposable directory."""
import json
from pathlib import Path

from . import import_context, joint_report
from .ledger import LedgerError, digest, dump


def documents(record):
    if not record or not record["document"]:
        return []
    return [*record.get("previous_documents", []), record["document"]]


def attach(record, reports):
    record["document"] = reports[-1] if reports else None
    if reports:
        record.update(report_sha256=reports[-1]["report_sha256"], previous_documents=reports[:-1])


def lookup(db, task_id):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_retirements'").fetchone():
        return None
    row = db.execute("SELECT * FROM task_retirements WHERE task_id=? COLLATE NOCASE", (task_id,)).fetchone()
    if not row:
        return None
    if row["task_id"] != task_id or digest(row["receipt"]) != row["sha256"]:
        raise LedgerError(20, "請核對任務代號與清理紀錄")
    result = json.loads(row["receipt"])
    if "previous_documents" not in result:
        extra = db.execute("SELECT value FROM schema_meta WHERE key=?", ("task.reports." + task_id,)).fetchone()
        if extra:
            supplement = json.loads(extra[0])
            attach(result, supplement["documents"])
            if digest(dump(result)) != supplement["receipt_sha256"]:
                raise LedgerError(20, "請核對歷史報告與清理紀錄")
    pending = row["manifest"] is not None
    note = "詳細內容清理中，請接續 mah cleanup --apply" if pending else "詳細內容已清理，保留帳本與作者決定"
    return result | dict(cleanup="pending" if pending else "cleaned", next_step=note, message=note)


def for_run(db, run_id):
    row = db.execute("""SELECT c.task_key FROM runs r JOIN grants g USING(grant_id)
                        JOIN cards c USING(card_id) WHERE r.run_id=?""", (run_id,)).fetchone()
    record = row and lookup(db, row[0])
    if record and any(run["run_id"] == run_id for run in record["runs"]):
        result = {k: record[k] for k in ("cleanup", "message", "decision", "stage", "report_sha256")}
        if "imports" in record:
            database = Path(db.execute("PRAGMA database_list").fetchone()[2])
            result.update(import_context.display(database, record))
        return result
    return {}


def display(record, database, *, report=False):
    result = record.copy()
    result.pop("document")
    result.pop("previous_documents", None)
    if report and record["document"]:
        history = []
        for document in documents(record):
            receipt = joint_report.verify_report(document)
            if receipt.get("imports") != record.get("imports"):
                raise LedgerError(20, "報告與匯入參考資料不符")
            history.append(dict(text=document["text"], report_sha256=document["report_sha256"]))
        if history[-1]["report_sha256"] != result["report_sha256"]:
            raise LedgerError(20, "報告與清理紀錄不符")
        result.update(**history[-1], reports=history, archived=True, blockers=record["document"]["receipt"]["blockers"],
                      next_step="歷史報告僅供查閱，不能再採納。" + result["next_step"])
    return result | import_context.display(database, record)


def decided_report(manager, db, task_id, version, card_sha=None):
    """An author may reread the pinned report before the task itself is cleaned."""
    from . import task_cleanup

    rows = db.execute("""SELECT c.content_json FROM cards c JOIN grants g USING(card_id)
                         JOIN runs r USING(grant_id) WHERE c.task_key=?
                         AND r.acceptance_status IN ('ACCEPTED','REJECTED')""", (task_id,))
    for (raw,) in rows:
        joint = (json.loads(raw).get("delivery_scope") or {}).get("joint_task", {})
        if (not joint.get("imports") or not joint.get("integrated") or joint.get("version") != version
                or card_sha and joint.get("joint_card_sha256") != card_sha):
            continue
        try:
            team, cards = task_cleanup._bindings(db, task_id)
            record = task_cleanup._assess(db, manager.database, task_id, team, cards, manager.ledger.clock())
        except ValueError:
            # A pending decision or recovery must still go through the normal service guards.
            return None
        if not record["report_sha256"]:
            return None
        document = task_cleanup._reports(db, manager, record)[-1]
        return dict(text=document["text"], report_sha256=record["report_sha256"], archived=True,
                    next_step="任務已結束，這份歷史報告僅供查閱，不能再採納") | import_context.display(manager.database, record)


def block(record):
    if record:
        raise LedgerError(10, record["message"])
