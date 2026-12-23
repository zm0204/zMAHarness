"""Read the durable task receipt without opening a disposable directory."""
import json

from . import joint_report
from .ledger import LedgerError, digest


def lookup(db, task_id):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_retirements'").fetchone():
        return None
    row = db.execute("SELECT * FROM task_retirements WHERE task_id=? COLLATE NOCASE", (task_id,)).fetchone()
    if not row:
        return None
    if row["task_id"] != task_id or digest(row["receipt"]) != row["sha256"]:
        raise LedgerError(20, "請核對任務代號與清理紀錄")
    result = json.loads(row["receipt"])
    pending = row["manifest"] is not None
    note = "詳細內容清理中，請接續 mah cleanup --apply" if pending else "詳細內容已清理，保留帳本與作者決定"
    return result | dict(cleanup="pending" if pending else "cleaned", next_step=note, message=note)


def for_run(db, run_id):
    row = db.execute("""SELECT c.task_key FROM runs r JOIN grants g USING(grant_id)
                        JOIN cards c USING(card_id) WHERE r.run_id=?""", (run_id,)).fetchone()
    record = row and lookup(db, row[0])
    if record and any(run["run_id"] == run_id for run in record["runs"]):
        return {k: record[k] for k in ("cleanup", "message", "decision", "stage", "report_sha256")}
    return {}


def display(record, *, report=False):
    result = record.copy()
    document = result.pop("document")
    if report and document:
        joint_report.verify_report(document)
        if document["report_sha256"] != result["report_sha256"]:
            raise LedgerError(20, "報告與清理紀錄不符")
        result.update(text=document["text"], blockers=document["receipt"]["blockers"])
    return result


def block(record):
    if record:
        raise LedgerError(10, record["message"])
