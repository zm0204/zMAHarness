"""Read-only Run history and live evidence checks."""
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path

from . import delegate_workspace as dw
from .delivery_artifact import SealedDelivery, verify_delivery
from .delivery_ledger import DeliveryLedger, _events, project
from .ledger import READ_ONLY_TEMPLATES, RUN_ID, LedgerError, valid_id, without_approval
from .ledger_reader import connect_read_only
from .run_manager import _read
from .time_display import display_time
from .worker_result import failure, failure_text, model_view, reported, usage, usage_text


CAPTURE_LABELS = dict(boundary_attempts="越界嘗試", permission_denials="權限拒絕", tool_errors="工具錯誤")
INTEGRITY_LABELS = dict(archive="封存", source="來源", result="唯讀結果")
INTEGRITY_STATUS = dict(consistent="一致", corrupt="損毀", unchanged="未變", changed="已變動", applied="變動來自本次寫回",
                        skipped="因封存損毀略過", mismatch="不一致", missing="證據缺失",
                        pending="尚無結果證據", unrecorded="結果雜湊尚未入帳", unreadable="無法讀取")


def _delivery_description(kind, payload):
    if kind == "check_finished":
        result = payload["result"]
        findings = Counter(f["severity"] for m in result["modules"] for f in m.get("findings", []))
        summary = "、".join(f"{label} {findings[level]}" for level, label in
                          zip(("critical", "high", "medium", "low", "info"), ("嚴重", "高", "中", "低", "資訊"))
                          if findings[level])
        category = f"（{result['category']}）" if result.get("category") else ""
        return f"交付檢查完成，閘門 {result['verdict']}{category}，發現 {sum(findings.values())} 項" + (
            f"（{summary}）" if summary else "")
    if kind == "decision":
        decision = "接受並套用" if payload["decision"] == "accept_and_apply" else "接受" if payload["decision"] == "accept" else "拒絕"
        return f"{decision}交付（{payload['reason']}）"
    if kind == "override":
        return f"覆寫交付閘門，核准 {len(payload['finding_ids'])} 項發現（{payload['reason']}）"
    if kind in {"invalidated", "discarded"}:
        action = "標記交付失效" if kind == "invalidated" else "捨棄交付"
        return f"{action}（{payload['reason']}）"
    if kind == "check_started" and "previous_check_id" in payload:
        return "確認前次檢查程序樹已清空，重新檢查"
    return {"sealed": "已封存交付", "check_started": "開始檢查交付", "verified": "主控已驗證交付"}[kind]


def _timeline(card, grant, run_events, delivery_events):
    rows = []

    def entry(ts, actor, kind, message, *, from_state=None, to_state=None):
        return dict(ts=ts, actor=actor, kind=kind, message=" ".join(message.splitlines()),
                    from_state=from_state, to_state=to_state)

    local = (grant or {}).get("local_record")
    step = "本機步驟" if local else "派工"
    if local:
        rows.append(entry(grant["recorded_at"], "mah", "local_record", f"{local}。紀錄 {grant['grant_id']}"))
        rows.append(entry(grant["expires_at"], "mah", "local_record_deadline", "這筆本機紀錄的期限"))
    if card and not local:
        rows.append(entry(card["created_at"], "controller", "card_created",
                          f"建立卡片 {card['card_id']}，目前狀態 {card['status']}"))
    if grant and not local:
        rows.append(entry(grant["approved_at"], "user", "grant_approved",
                          f"核准 Grant {grant['grant_id']}（{grant['approved_via']}），"
                          f"目前已使用 {grant['used_dispatches']}/{grant['max_dispatches']} 次，狀態 {grant['status']}"))
        rows.append(entry(grant["expires_at"], "mah", "grant_deadline", "Grant 的授權期限"))
    linked = defaultdict(list)
    for event in run_events:
        detail = json.loads(event["detail_json"]) if event["detail_json"] else {}
        previous, target = event["from_state"], event["to_state"]
        message = f"{step}狀態 {previous} → {target}" if previous else f"建立{step}，狀態 {target}"
        reason = detail.get("reason")
        if (detail.get("decision") or {}).get("decision") == "settle_writeback" and event["actor"] == "user":
            message, reason = "不再撤回，用專案當時的樣子結束這次寫回", detail["decision"]["reason"]
        if detail.get("acceptance_to"):
            message = f"更新驗收狀態為 {detail['acceptance_to']}"
        if reason:
            message += f"（{reason}）"
        row = entry(event["ts"], event["actor"], "run_state", message, from_state=previous, to_state=target)
        if "delivery_seq" in detail:
            linked[detail["delivery_seq"]].append(row)
        else:
            rows.append(row)
    # Delivery-triggered Run events can share the exact timestamp of their cause.
    for event in delivery_events:
        rows.append(entry(event["ts"], event["actor"], event["kind"],
                          _delivery_description(event["kind"], event["payload"])))
        rows.extend(linked.pop(event["seq"], ()))
    for remaining in linked.values():
        rows.extend(remaining)
    return sorted(rows, key=lambda row: row["ts"])


def _joint_baseline_unchanged(sealed, joint_task):
    snapshot = json.loads(dw._read(sealed.path, "snapshot.receipt.json", 32 * 1024 * 1024, check_streams=True))
    return _baseline_unchanged(snapshot, joint_task)


def _baseline_unchanged(snapshot, joint_task):
    repo = Path(snapshot["repo_path"])
    if joint_task.get("version") == 2:
        if dw._identity(dw._directory(repo)) != snapshot["repo_identity"]:
            return False
        # Every round (including an overlay) and the integration select the
        # entire original team baseline. Only their read/write split differs.
        paths = sorted(set(snapshot["read_scope"]) | set(snapshot["write_scope"]))
    else:
        paths = sorted(set(joint_task["controller"]["write_scope"]) | set(joint_task["worker"]["write_scope"])
                       | set(joint_task.get("shared", ())))
    source, blobs, _ = dw._source(repo, paths, {}, dw.SnapshotLimits())
    return len(blobs) == len(paths) and dw._digest(source) == joint_task["baseline"]


def _confirmation_source(directory, scope):
    # No-edit rounds have no delivery archive. The round card pins their original snapshot.
    try:
        raw = dw._read(directory / "snapshot", "snapshot.receipt.json", 32 * 1024 * 1024, check_streams=True)
        if raw is None or sha256(raw).hexdigest() != scope["snapshot"]["receipt_sha256"]:
            return "unreadable"
        snapshot = json.loads(raw)
        if snapshot["run_id"] != directory.name:
            return "unreadable"
        return "unchanged" if _baseline_unchanged(snapshot, scope["joint_task"]) else "changed"
    except (LedgerError, OSError, ValueError, KeyError, TypeError):
        return "unreadable"


def _delivery_integrity(sealed, *, joint_task=None):
    try:
        verify_delivery(sealed)
    except (LedgerError, OSError, ValueError):
        return "corrupt", "skipped"
    try:
        DeliveryLedger._source_binding(sealed)
        if joint_task is not None and not _joint_baseline_unchanged(sealed, joint_task):
            return "consistent", "changed"
    except (LedgerError, OSError, ValueError, KeyError, TypeError):
        return "consistent", "changed"
    return "consistent", "unchanged"


def _result_integrity(directory, run):
    expected = run["result_sha256"]
    done, result = directory / "DONE", directory / "result.json"
    if not done.exists() and not result.exists() and expected is None:
        return "pending"
    try:
        if not directory.is_dir() or not done.exists() or not result.exists():
            return "missing"
        if directory.resolve() != directory or not done.is_file() or not result.is_file():
            return "unreadable"
        marker = json.loads(_read(done))
        actual = sha256(_read(result)).hexdigest()
    except (OSError, ValueError):
        return "unreadable"
    if (not isinstance(marker, dict) or marker.get("run_id") != run["run_id"]
            or marker.get("result_sha256") != actual or expected not in (None, actual)):
        return "mismatch"
    return "consistent" if expected else "unrecorded"


def _capture_counts(directory):
    path = directory / "capture.json"
    try:
        if directory.resolve() != directory or not path.is_file():
            return None
        capture = json.loads(_read(path))
    except (OSError, ValueError):
        return None
    if not isinstance(capture, dict):
        return None
    counts = {key: capture.get(key) if type(capture.get(key)) is int and capture[key] >= 0 else None
              for key in CAPTURE_LABELS}
    return counts if any(value is not None for value in counts.values()) else None


def _integration(db, joint, card, grant):
    """Follow the original approval, never a task name alone."""
    if not joint or joint.get("version") not in (1, 2):
        return None
    team = joint["version"] == 2
    parent = joint.get("joint_grant_id", grant["grant_id"])
    sha = joint.get("joint_card_sha256", card["content_sha256"])
    rows = db.execute("""SELECT r.run_id, d.receipt_sha256, c.content_json, g.approval_evidence,
                                r.acceptance_status, d.delivery_id
                         FROM runs r JOIN grants g USING(grant_id) JOIN cards c USING(card_id)
                         JOIN deliveries d USING(run_id) WHERE c.task_key=? ORDER BY r.rowid DESC""",
                      (joint["task_id"],))
    for rid, receipt, raw, evidence, status, delivery in rows:
        task = (json.loads(raw).get("delivery_scope") or {}).get("joint_task") or {}
        if (task.get("integrated") and task.get("version") == joint["version"]
                and task.get("joint_card_sha256") == sha and task.get("joint_grant_id") == parent
                and (not team or (task.get("kind") == "integration" and evidence == "derived:" + parent))):
            view = project(_events(db, delivery))
            return dict(run_id=rid, receipt_sha256=receipt, acceptance_status=status,
                        verified=view["verified"], accepted=view["accepted"])


def _matches_writeback(root, writeback):
    rid, sha = writeback
    sealed = SealedDelivery(rid, root / rid / "delivery" / rid, sha)
    try:
        receipt = verify_delivery(sealed)
        snapshot = json.loads(dw._read(sealed.path, "snapshot.receipt.json", 32 * 1024 * 1024, check_streams=True))
        source = json.loads(dw._read(sealed.path, "source.manifest.json", 32 * 1024 * 1024, check_streams=True))
        repo = Path(snapshot["repo_path"])
        if dw._identity(dw._directory(repo)) != snapshot["repo_identity"]:
            return False
        actual, blobs, modes = dw._source(repo, snapshot["read_scope"], snapshot["write_scope"],
                                          dw._limits(snapshot["limits"]), source["excluded"], portable=source.get("portable_ignore"))
        for path, raw in blobs.items():
            source["files"][path]["worktree"] = dw._entry(raw) | {"mode": modes[path]}
        return (actual == source and modes == receipt["candidate_modes"]
                and dw._digest({"files": {p: dw._entry(b) for p, b in blobs.items()}})
                == receipt["candidate_manifest_sha256"])
    except (LedgerError, OSError, ValueError, KeyError, TypeError):
        return False


def audit_run(database, run_id):
    if not database.is_file():
        raise LedgerError(2, "找不到帳本")
    with closing(connect_read_only(database)) as db:
        db.execute("BEGIN")
        schema = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_meta'").fetchone()
        version = schema and db.execute("SELECT value FROM schema_meta WHERE key='ledger_schema_version'").fetchone()
        if not version or version[0] != "4":
            raise LedgerError(2, "帳本需要升級，請先用一般指令升級")
        run = db.execute("SELECT run_id, parent_run_id, template, adapter, state, state_reason, acceptance_status, "
                         "result_sha256, grant_id, model_requested, launched_at FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if run is None or not valid_id(RUN_ID, run_id):
            raise LedgerError(2, f"找不到 Run {run_id}")
        observed, run = run, {key: run[key] for key in run.keys() if key not in ("launched_at", "model_requested")}
        grant = db.execute("SELECT grant_id, card_id, status, approved_at, approved_via, used_dispatches, "
                           "max_dispatches, expires_at, approval_evidence FROM grants WHERE grant_id=?", (run["grant_id"],)).fetchone()
        card_row = grant and db.execute("SELECT card_id, created_at, status, content_json, content_sha256 FROM cards WHERE card_id=?",
                                        (grant["card_id"],)).fetchone()
        card = {k: card_row[k] for k in ("card_id", "created_at", "status")} if card_row else None
        if grant:
            grant = without_approval(dict(grant))
            if "local_record" in grant:
                card = card and card | dict(status="RECORDED")
            else:
                del grant["approval_evidence"]
        joint_task = None
        if card_row and card_row["content_json"]:
            try:
                card_content = json.loads(card_row["content_json"])
                scope = card_content.get("delivery_scope") if isinstance(card_content, dict) else None
                if isinstance(scope, dict) and isinstance(scope.get("joint_task"), dict):
                    joint_task = scope["joint_task"]
            except ValueError:
                joint_task = None
        run_events = list(db.execute("SELECT ts, actor, from_state, to_state, detail_json FROM run_events "
                                     "WHERE run_id=? ORDER BY id", (run_id,)))
        delivery = db.execute("SELECT delivery_id, receipt_sha256 FROM deliveries WHERE run_id=?", (run_id,)).fetchone()
        events = _events(db, delivery["delivery_id"]) if delivery else []
        from .task_archive import for_run
        archived = for_run(db, run_id)
        from .safe_apply import _status
        integration = _integration(db, joint_task, card_row, grant)
        writeback = None
        linked = {}
        if integration:
            rid = integration["run_id"]
            if rid != run_id:
                linked["integration"] = integration
            if not archived and (_status(db, rid) or {}).get("phase") == "applied":
                writeback = rid, integration["receipt_sha256"]

    directory = database.parent.resolve() / "runs" / run_id
    integrity = dict(archive=None, source=None, result=None)
    if delivery:
        projection = project(events)
        delivery = dict(delivery) | {
            key: projection[key] for key in ("seq", "check_id", "verified", "verified_at", "validity", "gate", "accepted")
        }
    if archived:
        return archived | linked | dict(run=run, card=card, grant=dict(grant), delivery=delivery, integrity=integrity,
                               timeline=_timeline(card, grant, run_events, events), capture_counts=None)
    if delivery:
        sealed = SealedDelivery(run_id, directory / "delivery" / run_id, delivery["receipt_sha256"])
        integrity["archive"], integrity["source"] = _delivery_integrity(sealed, joint_task=joint_task)
    elif (joint_task and joint_task.get("version") == 2 and joint_task.get("kind") == "round"
          and run["state"] == "FAILED" and run["state_reason"] == "no_change"):
        integrity["source"] = _confirmation_source(directory, scope)
    elif run["template"] in READ_ONLY_TEMPLATES:
        integrity["result"] = _result_integrity(directory, run)
    if writeback and integrity["source"] in ("changed", "unchanged"):
        integrity["source"] = "applied" if _matches_writeback(directory.parent, writeback) else "changed"
    from .import_context import display
    cleaned = bool(delivery and (grant or {}).get("local_record")) and not directory.exists()
    if cleaned:
        integrity = dict.fromkeys(integrity)
    report = dict(run=run, card=dict(card) if card else None, grant=dict(grant) if grant else None, delivery=delivery,
                  timeline=_timeline(card, grant, run_events, events), integrity=integrity,
                  capture_counts=_capture_counts(directory),
                  **(dict(cleanup="cleaned", message="工作副本和封存已依保留期限清理，帳本紀錄和報告仍保留") if cleaned else {}))
    if writeback and integrity["source"] == "changed":
        report["source_note"] = "專案另有變動或無法核對本次寫回成果。"
    from .proposal import audit_copy
    optional = dict(proposal=audit_copy(directory, run),
                    worker_report=reported(directory, observed), failure=failure(directory, observed),
                    model_info=model_view(directory, observed), usage=usage(directory, observed))
    return report | linked | {key: value for key, value in optional.items() if value is not None} | display(
        database, joint_task or {})


def format_audit(report):
    run, delivery = report["run"], report["delivery"]
    worker = "合成 Worker" if run["adapter"] == "fake" else run["adapter"]
    local = (report["grant"] or {}).get("local_record")
    step = "本機步驟" if local else "派工"
    lines = [f"接力的本機步驟 {run['run_id']}\n{local}" if local else f"派工 {run['run_id']}（{worker}／{run['template']}）",
             f"帳本紀錄的狀態：{step} {run['state']}，驗收 {run['acceptance_status']}"]
    final = report.get("integration")
    if final:
        lines[-1] = f"帳本紀錄的狀態：派工 {run['state']}"
    if run["state_reason"]:
        lines[-1] += f"（{step}原因 {run['state_reason']}）"
    if final:
        verified = "通過" if final["verified"] else "未通過或尚未驗收"
        lines.append(f"整合 Run {final['run_id']}　獨立驗收 {verified}，作者決定 {final['accepted']}"
                     f"（{final['acceptance_status']}）")
    if report.get("cleanup"):
        lines.append(report["message"])
    if report.get("failure"):
        why = report["failure"]
        lines.append("失敗原因：" + failure_text(why))
        if "output_path" in why:
            lines.append(f"保留的 Worker 輸出（已遮蔽，只供查閱，不是成果）：{why['output_path']}")
        elif "output_error" in why:
            lines.append(why["output_error"])
        elif not local:
            lines.append("這次沒有保留 Worker 輸出")
    if report.get("proposal"):
        copy = report["proposal"]
        note = "，已截短" if copy.get("truncated") else ""
        lines.append(f"提案 {copy['edits']} 筆（已遮蔽{note}，只供查閱） {copy.get('path') or copy['error']}")
    if report.get("worker_report"):
        lines.append(f"{report['worker_report']['label']}，請先核對。Worker 自述：{report['worker_report']['reason']}")
    if report.get("model_info"):
        lines.append(report["model_info"]["message"])
    if report.get("usage"):
        lines.append(usage_text(report["usage"]))
    if run["parent_run_id"]:
        lines.append(f"上游派工：{run['parent_run_id']}")
    if delivery:
        decision = "" if final else f"，決定 {delivery['accepted']}"
        lines.append(f"  交付有效性 {delivery['validity']}，閘門 {delivery['gate'].upper()}{decision}")
    checks = [f"{INTEGRITY_LABELS[key]}{INTEGRITY_STATUS[value]}" for key, value in report["integrity"].items()
              if value is not None]
    lines.append("本次即時檢查：" + ("，".join(checks) if checks else "尚無可檢查的封存或唯讀結果"))
    if report["integrity"]["source"] == "changed" and report.get("source_note"):
        lines.append(report["source_note"])
    if report["capture_counts"]:
        lines.append("Worker 擷取紀錄：" + "，".join(f"{CAPTURE_LABELS[key]} {value} 次"
                     for key, value in report["capture_counts"].items() if value is not None))
    if "reference_text" in report:
        lines.append(report["reference_text"])
    lines.append("時間軸")
    lines.extend(f"{display_time(row['ts'])}  {row['actor']}  {row['message']}" for row in report["timeline"])
    return "\n".join(lines)
