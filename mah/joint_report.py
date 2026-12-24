"""Joint delivery report and one explicit user decision. Pure data in, data out.

The controller supplies trusted, redacted snapshots. Use the agreed task and
source hashes plus a verified candidate review for subject (candidate_sha256
is the pinned review receipt, not a Worker delivery). Use the latest verified
gate for that subject. Keep the raw command, logs and conversation elsewhere.

Pin the plan as {test_id: test_spec_sha256(spec)} before acceptance. Project
the independently verified results with the same function and hashes of both
logs. Bind the subject, plan and effective gate, including any user override,
at verification time. Never derive those bindings later from a displayed report.

Display text as plain text and pin report_sha256 when presenting the choices.
Authenticate the user's final reply separately and pin its complete JSON hash.
validate_decision checks these pins and current evidence. Hashes alone do not
authenticate a user or prove that a test ran. The caller owns those checks,
the clock, and atomic consumption of a successful validation before any effect.
"""
from datetime import datetime
from hashlib import sha256
import json
from math import isfinite
import re

from .delegate_card import LOCAL_ACCEPTANCE_NOTICE
from .team_discussion import TASK_POST
from .time_display import display_time, local_offset

_LOCAL = object()


ACTIONS = {"accept_and_apply": "採納並套用", "request_changes": "要求修改", "reject": "拒絕"}
_RESULTS = {"passed": "通過", "failed": "失敗", "skipped": "略過", "error": "錯誤",
            "timed_out": "逾時", "unknown": "未知"}
_DEV_RESULTS = {"passed": "通過", "failed": "失敗", "not_run": "沒有執行", "unknown": "結果未確認",
                "deferred": "尚未執行", "incomplete": "未完整執行"}
_CORE = {"integrity": "完整性", "paths": "路徑", "scope": "範圍", "size": "大小",
         "secret_patterns": "敏感字串"}
_CATEGORIES = {None: "無", "finding_high": "高風險或嚴重發現", "core_failed": "核心檢查失敗",
               "checker_error": "檢查器錯誤", "artifact_invalid": "交付無效", "stale": "來源已變動"}
_VALIDITY = {"valid": "有效", "invalid": "無效", "discarded": "已捨棄", "stale": "已失效"}
_METRICS = ("duration_seconds", "total_tokens", "cost_usd")
_REPORTED = {"partial": "Worker 回報只完成一部分", "blocked": "Worker 回報無法進行"}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


_LOCAL_ACCEPTANCE = "local_unisolated"
# Reports without this marker were issued before objections carried a state. They are replayed unchanged.
_OBJECTION_RULE = "unresolved-blocks-v1"
_TEAM = "team-report-v1"
_WORKERS = ("worker-1", "worker-2")
_ISSUES = {"technical": ("技術異議", "主控裁決"), "ambiguity": ("需求歧義", "作者決定")}


class ReportError(ValueError):
    """Malformed evidence or a decision that must not be consumed."""


def _require(ok, message):
    if not ok:
        raise ReportError(message)


def _fields(row, *required, optional=()):
    _require(type(row) is dict and set(required) <= row.keys() <= set(required).union(optional),
             "欄位不符，預期 " + ", ".join(required))


def _text(s):
    return type(s) is str and s.isprintable() and bool(s.strip())


def _identifier(s):
    return type(s) is str and _ID.fullmatch(s)


def _hash(s):
    return type(s) is str and re.fullmatch("[0-9a-f]{64}", s)


def _hashes(row):
    for key, value in row.items():
        if key.endswith("_sha256"):
            _require(_hash(value), "無效的 SHA-256 欄位 " + key)


def _time(s):
    _require(type(s) is str and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)", s),
        "需要 UTC 時間")
    try:
        return datetime.fromisoformat(s)
    except ValueError as exc:
        raise ReportError("無效的時間") from exc


def _canonical(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ReportError("無效的 JSON") from exc


def digest(value):
    """SHA-256 of sorted compact UTF-8 JSON, with no trailing newline."""
    return sha256(_canonical(value)).hexdigest()


def test_spec_sha256(test):
    """Project either a planned or an observed test. Never retain argv or logs."""
    keys = ("test_id", "argv", "cwd_relative", "environment_policy_sha256")
    _require(type(test) is dict and test.keys() >= set(keys), "測試規格不完整")
    argv, cwd = test["argv"], test["cwd_relative"]
    _require(_text(test["test_id"]) and type(argv) is list and argv and _text(argv[0])
             and all(type(arg) is str and "\0" not in arg for arg in argv)
             and _text(cwd) and "\\" not in cwd and ":" not in cwd
             and (cwd == "." or not {"", ".", ".."}.intersection(cwd.split("/")))
             and _hash(test["environment_policy_sha256"]), "無效的測試規格")
    return digest({key: test[key] for key in keys})


def _subject(row):
    _fields(row, "task_id", "task_sha256", "source_head", "source_sha256", "base_manifest_sha256",
            "controller_run_id", "controller_patch_sha256", "worker_run_id", "worker_patch_sha256",
            "worker_receipt_sha256", "candidate_sha256", "candidate_manifest_sha256",
            "candidate_modes_sha256", "candidate_patch_sha256")
    _hashes(row)
    _require(all(_identifier(row[key]) for key in ("task_id", "controller_run_id", "worker_run_id"))
             and row["controller_run_id"] != row["worker_run_id"]
             and type(row["source_head"]) is str and re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", row["source_head"]),
             "無效的任務、參與者或共同基準")


def subject_from_review(review, *, candidate_sha256, task_sha256, source_sha256):
    """Project a verified candidate-review-v1 without importing its file reader.

    Supply the externally pinned review receipt hash and the joint task and
    source hashes. The Worker's own task is already bound by the review.
    """
    _require(type(review) is dict and review.get("format") == "candidate-review-v1"
             and digest(review) == candidate_sha256, "整合候選收據不符")
    try:
        result = {k: review[k] for k in ("task_id", "source_head", "base_manifest_sha256",
                                         "controller_run_id", "worker_run_id", "worker_receipt_sha256")}
        for role in ("controller", "worker", "candidate"):
            result[role + "_patch_sha256"] = review[role]["patch_sha256"]
        candidate = review["candidate"]
        _require(type(candidate["modes"]) is dict, "缺少候選檔案模式")
        result.update(task_sha256=task_sha256, source_sha256=source_sha256, candidate_sha256=candidate_sha256,
                      candidate_manifest_sha256=candidate["manifest_sha256"],
                      candidate_modes_sha256=digest(candidate["modes"]))
    except (KeyError, TypeError) as exc:
        raise ReportError("整合候選收據不完整") from exc
    _subject(result)
    return result


def team_subject_from_review(review, *, candidate_sha256, source_sha256):
    """Project only the verified, externally pinned team candidate."""
    _require(type(review) is dict and review.get("format") == "team-candidate-v1"
             and digest(review) == candidate_sha256, "團隊整合候選收據不符")
    try:
        result = {key: review[key] for key in ("task_id", "task_sha256", "source_head", "base_manifest_sha256",
                                              "controller_run_id")}
        candidate = review["candidate"]
        _require(type(candidate["modes"]) is dict and
                 all(c["action"] == "modify" for c in candidate["changes"].values()),
                 "團隊候選只能修改既有檔案")
        result.update(source_sha256=source_sha256, candidate_sha256=candidate_sha256,
                      candidate_manifest_sha256=candidate["manifest_sha256"],
                      candidate_modes_sha256=digest(candidate["modes"]),
                      candidate_patch_sha256=candidate["patch_sha256"],
                      controller_patch_sha256=review["controller"]["patch_sha256"],
                      controller_changes=review["controller"]["changes"], workers={})
        for role in _WORKERS:
            row = review["workers"][role]
            result["workers"][role] = {key: row[key] for key in
                                       ("run_id", "round", "patch_sha256", "receipt_sha256", "changes")}
    except (AttributeError, KeyError, TypeError) as exc:
        raise ReportError("團隊候選收據不完整") from exc
    return result


def discussion_head(audit):
    """Distinguish a never-created journal from a verified, empty journal."""
    if audit is None:
        return dict(seq=0, sha256=None)
    _require(not audit.missing_refs and audit.head.seq == len(audit.records) == len(audit.sources)
             and _hash(audit.head.sha256), "團隊討論紀錄不完整")
    return dict(seq=audit.head.seq, sha256=audit.head.sha256)


def team_summary(team, rounds, audit, *, self_tests=None):
    """Use the approved team, ledger-derived rounds, and TeamDiscussion.audit().

    Include author decisions and disputes, excluding routine chat and the task marker.
    """
    head = discussion_head(audit)
    issues, requirements = [], []
    if audit is not None:
        decisions = {row["parent"]: row for row in audit.decisions}
        for row in audit.records:
            if row["kind"] in ("requirement", "constraint"):
                item = {key: row[key] for key in ("kind", "summary", "approval_ref")}
                item["detail"] = audit.approved_details[row["ref"]]
                if item != TASK_POST or row is not audit.records[0]:
                    requirements.append(dict(ref=row["ref"], **item))
            if row["kind"] not in _ISSUES:
                continue
            decision = decisions.get(row["ref"])
            issue = {key: row[key] for key in ("ref", "kind", "actor", "summary", "detail")}
            issue["outcome"] = decision and {key: decision[key] for key in ("summary", "detail", "reason")}
            if decision and row["kind"] == "ambiguity":
                issue["outcome"]["approval_ref"] = decision["approval_ref"]
            issues.append(issue)
    _fields(rounds, *_WORKERS)
    tests = {} if self_tests is None else self_tests
    _fields(tests, optional=("controller", *_WORKERS))
    workers = {}
    for spec in team["workers"]:
        role = spec["participant"]
        workers[role] = dict(write_scope=spec["write_scope"], self_tests=tests.get(role, []),
                             adapter=spec["adapter"], rounds=[row | _metrics(row) for row in rounds[role]])
    controller = dict(write_scope=team["controller"]["write_scope"], self_tests=tests.get("controller", []))
    return dict(controller=controller, workers=workers, discussion=dict(head=head, issues=issues, requirements=requirements))


def _team_participants(subject, summary):
    _fields(subject, "task_id", "task_sha256", "source_head", "source_sha256", "base_manifest_sha256",
            "controller_run_id", "controller_patch_sha256", "controller_changes", "workers",
            "candidate_sha256", "candidate_manifest_sha256", "candidate_modes_sha256", "candidate_patch_sha256")
    _hashes(subject)
    _require(_identifier(subject["task_id"]) and _identifier(subject["controller_run_id"])
             and type(subject["source_head"]) is str
             and re.fullmatch("[0-9a-f]{40}(?:[0-9a-f]{24})?", subject["source_head"]),
             "無效的團隊任務或共同基準")
    _fields(subject["workers"], *_WORKERS)
    _fields(summary, "controller", "workers", "discussion", optional=("line_counts", "duration_basis", "statement_count"))
    if "statement_count" in summary:
        _require(type(summary["statement_count"]) is int and summary["statement_count"] >= 0, "自述數量無效")
    if "duration_basis" in summary:
        _require(summary["duration_basis"] == "launch_to_delivery", "團隊計時依據無效")
    _fields(summary["workers"], *_WORKERS)
    runs = {subject["controller_run_id"]}
    assigned = set()
    for role in ("controller", *_WORKERS):
        if role == "controller":
            part = summary[role]
            _fields(part, "write_scope", "self_tests")
            changes = subject["controller_changes"]
        else:
            part, selected = summary["workers"][role], subject["workers"][role]
            _fields(part, "write_scope", "self_tests", "adapter", "rounds", optional=("import_file_matches",))
            _fields(selected, "run_id", "round", "patch_sha256", "receipt_sha256", "changes")
            _hashes(selected)
            changes = selected["changes"]
            if "import_file_matches" in part:
                _check_matches(part["import_file_matches"], changes)
            rounds = part["rounds"]
            _require(_text(part["adapter"]) and type(rounds) is list and 1 <= len(rounds) <= 3, "無效的輪次紀錄")
            latest = None
            for number, row in enumerate(rounds, start=1):
                _fields(row, "run_id", "round", "changed", *_METRICS, optional=("dev_tests", "worker_report", "model_info", "statement"))
                if "statement" in row:
                    statement = row["statement"]
                    _fields(statement, "risk", "questions", optional=("masking",))
                    _require(statement.get("masking", "multiline") == "multiline", "Worker 自述遮蔽版本無效")
                    _require((statement["risk"] == "" or _text(statement["risk"]))
                             and _strings(statement["questions"]), "Worker 自述無效")
                if "model_info" in row:
                    _check_model(row["model_info"])
                if "worker_report" in row:
                    _worker_report(row["worker_report"], "worker_report")
                if "dev_tests" in row:
                    tests = row["dev_tests"]
                    _require(row["changed"] and type(tests) is list and 1 <= len(tests) <= 5, "無效的隔離自測")
                    for test in tests:
                        _fields(test, "test_id", "path", "status", "reason", optional=("start_round",))
                        start = test.get("start_round", 1)
                        _require(type(start) is int and 1 <= start <= 3
                                 and (test["status"] == "deferred") == (number < start), "自測輪次不符")
                        _require(_identifier(test["test_id"]) and _text(test["path"])
                                 and test["status"] in tuple(_DEV_RESULTS)
                                 and (test["reason"] is None or _text(test["reason"])), "隔離自測紀錄無效")
                _require(_identifier(row["run_id"]) and row["run_id"] not in runs and type(row["changed"]) is bool
                         and type(row["round"]) is int and row["round"] == number, "輪次不連續或 Run 重複")
                _metrics(row)
                runs.add(row["run_id"])
                if row["changed"]:
                    latest = row
            _require(latest and type(selected["round"]) is int and latest["round"] == selected["round"]
                     and latest["run_id"] == selected["run_id"], "團隊候選與最後改檔輪次不符")
        scope = part["write_scope"]
        _require(_strings(scope) and len(set(scope)) == len(scope) and not assigned.intersection(scope)
                 and type(changes) is dict and changes and changes.keys() <= set(scope), "團隊變更與分工不符")
        for change in changes.values():
            _fields(change, "action", "before_sha256", "after_sha256", "before_mode", "after_mode")
            _hashes(change)
            _require(change["action"] == "modify"
                     and all(change[k] in ("100644", "100755") for k in ("before_mode", "after_mode"))
                     and (change["before_mode"] != change["after_mode"]
                          or change["before_sha256"] != change["after_sha256"]), "團隊變更必須修改既有檔案")
        assigned.update(scope)
        _require(type(part["self_tests"]) is list, "無效的開發自測")
        for test in part["self_tests"]:
            _fields(test, "test_id", "status")
            _require(_text(test["test_id"]) and test["status"] in tuple(_RESULTS), "無效的開發自測")

    if "line_counts" in summary:
        counts = summary["line_counts"]
        paths = set(subject["controller_changes"])
        for selected in subject["workers"].values():
            paths.update(selected["changes"])
        _require(type(counts) is dict and counts.keys() == paths and all(
            type(pair) is list and len(pair) == 2 and all(type(n) is int and n >= 0 for n in pair)
            for pair in counts.values()), "團隊增刪行數無效")


def _discussion_blockers(discussion):
    _fields(discussion, "head", "issues", optional=("requirements",))
    requirements = discussion.get("requirements", [])
    _require(type(requirements) is list, "無效的需求決定")
    for item in requirements:
        _fields(item, "kind", "ref", "summary", "detail", "approval_ref")
        _require(item["kind"] in ("requirement", "constraint") and _identifier(item["ref"])
                 and _text(item["approval_ref"]) and all(type(item[k]) is str and item[k].strip()
                                                        for k in ("summary", "detail")), "無效的需求決定")
    head, issues = discussion["head"], discussion["issues"]
    _fields(head, "seq", "sha256")
    _require(type(head["seq"]) is int and head["seq"] >= 0
             and (_hash(head["sha256"]) or (head["seq"] == 0 and head["sha256"] is None))
             and type(issues) is list and len(issues) + len(requirements) <= head["seq"], "無效的討論位置")
    blockers = []
    for issue in issues:
        _fields(issue, "ref", "kind", "actor", "summary", "detail", "outcome")
        _require(_identifier(issue["ref"]) and issue["kind"] in tuple(_ISSUES)
                 and issue["actor"] in ("controller", *_WORKERS), "無效的討論摘要")
        decision = issue["outcome"]
        if decision is None:
            blockers.append(f"{_ISSUES[issue['kind']][0]} {issue['ref']} 尚未解決")
        else:
            keys = ["summary", "detail", "reason"]
            if "requirements" in discussion and issue["kind"] == "ambiguity":
                keys.append("approval_ref")
                _require(_text(decision.get("approval_ref")), "缺少作者決定代號")
            _fields(decision, *keys)
            reason = decision["reason"]
            _require((type(reason) is str and reason.strip()) if issue["kind"] == "technical" else reason is None,
                     "無效的討論裁決")
        for row in (issue, decision):
            if row is not None:
                _require(type(row["summary"]) is str and row["summary"].strip()
                         and (row["detail"] is None or type(row["detail"]) is str), "缺少討論內容")
    return blockers


def _check_model(info):
    from .worker_result import model_info

    _fields(info, "requested", "observed", "mismatch", "message", optional=("series",))
    # Earlier reports have no series. Never consult today's catalog for a published text.
    _require(_text(info["requested"]) and type(info["mismatch"]) is bool
             and ("series" not in info or _identifier(info["series"]))
             and info in [model_info(info["requested"], info["observed"], adapter, series=info.get("series"))
                          for adapter in ("claude-print", "codex-exec")], "模型回報格式不符")


def _check_matches(matches, paths=None):
    from .import_echo import valid_matches

    _require(valid_matches(matches) and (paths is None or {m["path"] for m in matches} <= set(paths)),
             "匯入引用提醒格式不符")


def _worker_report(row, path):
    """A non-completed Worker's own statement. It is displayed, and never decides adoption."""
    _fields(row, "status", "label", "reason", optional=("masking",))
    _require(row.get("masking", "multiline") == "multiline", "Worker 說明遮蔽版本無效")
    _require(row["status"] in tuple(_REPORTED) and row["label"] == _REPORTED[row["status"]] and _text(row["reason"]),
             f"{path} 預期 Worker 的完成狀態與原因")


def _render_report(row):
    return f"{row['label']}，採納前請先核對。Worker 自述　{row['reason']!r}"


def _strings(items):
    return type(items) is list and all(_text(s) for s in items)


def _metrics(row, path="summary"):
    for key in _METRICS:
        value = row.get(key)
        _require(value is None or (type(value) is int and value >= 0)
                 or (key != "total_tokens" and type(value) is float and isfinite(value) and value >= 0),
                 f"{path}.{key} 預期非負整數或 null" if key == "total_tokens" else
                 f"{path}.{key} 預期有限的非負數或 null")
    return {key: row.get(key) for key in _METRICS}


def _summary_fields(row, path, *required, optional=()):
    _require(type(row) is dict, f"{path} 預期 JSON 物件")
    for key in required:
        _require(key in row, f"缺少 {path}.{key}，預期必填欄位 " + ", ".join(required))
    allowed = required + optional
    for key in row:
        _require(key in allowed, f"多餘欄位 {path}.{key}，預期欄位 " + ", ".join(allowed))


def _summary_text(value, path):
    _require(_text(value), f"{path} 預期非空白、可顯示的單行字串")


def _summary_list(items, path, *, nullable=False):
    if nullable and items is None:
        return
    expected = "字串清單或 null" if nullable else "至少含一項的字串清單"
    _require(type(items) is list and (nullable or items), f"{path} 預期{expected}")
    for index, item in enumerate(items):
        _summary_text(item, f"{path}[{index}]")


def _summary_objections(items, path):
    if items is None:
        return
    _require(type(items) is list, f"{path} 預期異議清單或 null")
    for index, item in enumerate(items):
        field = f"{path}[{index}]"
        if type(item) is str:
            _summary_text(item, field)  # Unmarked, so it counts as unresolved.
            continue
        _require(type(item) is dict, f"{field} 預期異議物件，欄位為 summary、status，已解決時加 resolution")
        resolved = item.get("status", "unresolved") == "resolved"
        _summary_fields(item, field, "summary", *(("status", "resolution") if resolved else ()),
                        optional=() if resolved else ("status",))
        _summary_text(item["summary"], field + ".summary")
        _require(resolved or item.get("status", "unresolved") == "unresolved",
                 f"{field}.status 預期 resolved（已解決）或 unresolved（未解決）")
        if resolved:
            _summary_text(item["resolution"], field + ".resolution")


def _objection(item):
    """Return the text and how it was resolved, or None while it is still open."""
    if type(item) is str:
        return item, None
    return item["summary"], item.get("resolution")


def _objection_blockers(summary):
    return [f"異議尚未解決　{text}" for text, resolution in map(_objection, summary["objections"] or ())
            if resolution is None]


def validate_summary(row):
    """Check user input before merging measurements, and old receipts on replay."""
    _summary_fields(row, "summary", "goal", "controller", "worker", "risks", "objections", "unknowns",
                    optional=(*_METRICS, "integration"))
    _summary_text(row["goal"], "summary.goal")
    for key in ("risks", "unknowns"):
        _summary_list(row[key], "summary." + key, nullable=True)
    _summary_objections(row["objections"], "summary.objections")
    result = row | _metrics(row)
    if "integration" in row:
        _summary_fields(row["integration"], "summary.integration", optional=_METRICS)
        result["integration"] = _metrics(row["integration"], "summary.integration")
    for role in ("controller", "worker"):
        part, path = row[role], "summary." + role
        # Older sealed reports have no duration basis. Rebuild their original text unchanged.
        optional = ((*_METRICS, "duration_basis", "worker_report", "model_info", "import_file_matches")
                    if role == "worker" else _METRICS)
        _summary_fields(part, path, "goal", "changes", "self_tests", optional=optional)
        if "duration_basis" in part:
            _require(part["duration_basis"] == "launch_to_delivery", f"{path}.duration_basis 預期 launch_to_delivery")
        if "model_info" in part:
            _check_model(part["model_info"])
        if "import_file_matches" in part:
            _check_matches(part["import_file_matches"])
        if "worker_report" in part:
            _worker_report(part["worker_report"], path + ".worker_report")
        _summary_text(part["goal"], path + ".goal")
        _summary_list(part["changes"], path + ".changes")
        _require(type(part["self_tests"]) is list, f"{path}.self_tests 預期測試物件清單，可為 []")
        for index, test in enumerate(part["self_tests"]):
            field = f"{path}.self_tests[{index}]"
            _summary_fields(test, field, "test_id", "status")
            _summary_text(test["test_id"], field + ".test_id")
            _require(test["status"] in tuple(_RESULTS), f"{field}.status 預期 " + ", ".join(_RESULTS))
        result[role] = part | _metrics(part, path)
    return result


def _check_gate(gate, subject_sha256):
    if gate is None:
        return ["缺少安全閘門證據"]
    _fields(gate, "check", "override")
    check, override = gate["check"], gate["override"]
    _fields(check, "subject_sha256", "check_id", "check_receipt_sha256", "validity",
            "core_checks", "verdict", "category", "finding_ids")
    _hashes(check)
    core, ids = check["core_checks"], check["finding_ids"]
    _fields(core, *_CORE)
    _require(_identifier(check["check_id"]) and all(type(v) is bool for v in core.values())
             and check["validity"] in tuple(_VALIDITY)
             and check["verdict"] in ("READY", "BLOCKED") and check["category"] in tuple(_CATEGORIES)
             and _strings(ids) and len(set(ids)) == len(ids), "無效的安全閘門證據")
    if override is not None:
        _fields(override, "actor", "decision_ref", "reason", "check_sha256", "finding_ids")
        _hashes(override)
        _require(override["actor"] == "user" and _identifier(override["decision_ref"])
                 and re.fullmatch(r"override:[A-Za-z0-9_-]+", override["decision_ref"])
                 and _text(override["reason"]) and _strings(override["finding_ids"]), "無效的覆寫決定")

    if check["subject_sha256"] != subject_sha256 or check["validity"] != "valid":
        return ["安全閘門不屬於目前交付或已失效"]
    if not all(core.values()):
        return ["核心檢查失敗，無法覆寫"]
    if check["verdict"] == "READY":
        return [] if check["category"] is None and not ids and override is None else ["閘門結果互相矛盾"]
    if check["category"] != "finding_high" or not ids:
        return ["閘門阻擋，無法覆寫"]
    if (override is None or override["check_sha256"] != digest(check)
            or sorted(override["finding_ids"]) != sorted(ids)):
        return ["覆寫未涵蓋本次全部高風險與嚴重發現"]
    return []


def project_tests(tests):
    """Only project checked verification receipts, without paths or log contents."""
    return [dict(test_id=t["test_id"], spec_sha256=test_spec_sha256(t),
                 status="passed" if t["exit_code"] == 0 else "failed", exit_code=t["exit_code"],
                 stdout_sha256=t["stdout_sha256"], stderr_sha256=t["stderr_sha256"]) for t in tests]


def _check_acceptance(evidence, plan, subject, gate, when):
    _require(type(plan) is dict and all(_text(k) and _hash(v) for k, v in plan.items()), "無效的驗收計畫")
    if evidence is None:
        return ["缺少凍結的獨立驗收證據"]
    _fields(evidence, "kind", "frozen", "confirmed", "verified_at", "expires_at",
            "subject_sha256", "actual_manifest_sha256", "actual_modes_sha256", "gate_sha256", "plan_sha256",
            "verification_receipt_sha256", "tests")
    _hashes(evidence)
    _require(evidence["kind"] == "independent_acceptance" and type(evidence["frozen"]) is bool
             and type(evidence["confirmed"]) is bool and type(evidence["tests"]) is list,
             "需要獨立驗收紀錄")
    issues = []
    if not evidence["frozen"] or not evidence["confirmed"]:
        issues.append("獨立驗收尚未凍結或未確認")
    if not _time(evidence["verified_at"]) <= when < _time(evidence["expires_at"]):
        issues.append("獨立驗收尚未生效或已過期")
    if (evidence["subject_sha256"] != digest(subject)
            or evidence["actual_manifest_sha256"] != subject["candidate_manifest_sha256"]
            or evidence["actual_modes_sha256"] != subject["candidate_modes_sha256"]
            or gate is None or evidence["gate_sha256"] != digest(gate)):
        issues.append("驗收對象、實際檔案、檔案模式或閘門不符")
    tests = evidence["tests"]
    observed = {}
    for test in tests:
        _fields(test, "test_id", "spec_sha256", "status", "exit_code", "stdout_sha256", "stderr_sha256")
        _hashes(test)
        code = test["exit_code"]
        _require(_text(test["test_id"]) and test["status"] in tuple(_RESULTS)
                 and (code is None or type(code) is int), "無效的驗收測試證據")
        observed[test["test_id"]] = test["spec_sha256"]
        if test["status"] != "passed" or code != 0:
            issues.append("未通過驗收測試 " + test["test_id"])
    if not plan or evidence["plan_sha256"] != digest(plan) or observed != plan or len(observed) != len(tests):
        issues.append("驗收計畫為空、測試重複或實測規格與計畫不符")
    return issues


def _usage(row, *, compact=False):
    def value(key, unit):
        if compact and key == "cost_usd" and row[key] is not None:
            return format(row[key], ".6f").rstrip("0").rstrip(".") + " " + unit
        return "未知" if row[key] is None else f"{row[key]} {unit}"

    return (f"時間 {value('duration_seconds', '秒')}　用量 {value('total_tokens', 'tokens')}　"
            f"成本 {value('cost_usd', '美元')}")


def _display(r, key):
    stamp = r[key] if key == "reported_at" else r["acceptance"][key]
    return display_time(stamp, r["time_offsets"][key]) if "time_offsets" in r else stamp


def _render_checks(r, gate_issues):
    gate, evidence = r["gate"], r["acceptance"]
    lines = ["", "【安全閘門】"]
    if gate is None:
        lines.append("未知")
    else:
        check, override = gate["check"], gate["override"]
        lines.append(f"檢查 {check['check_id']}（{_VALIDITY[check['validity']]}）"
                     f"　原始結果 {check['verdict']}　阻擋原因 {_CATEGORIES[check['category']]}")
        lines.append("、".join(label + ("通過" if check["core_checks"][k] else "失敗")
                              for k, label in _CORE.items()))
        lines.append("高風險與嚴重發現　" + ("、".join(check["finding_ids"]) or "無"))
        if override:
            state = "無效" if gate_issues else "有效"
            lines.extend([f"使用者覆寫（{state}）{override['decision_ref']}　{override['reason']}",
                          "覆寫項目　" + ("、".join(override["finding_ids"]) or "無")])
        else:
            lines.append("使用者覆寫　無")
        lines.append("閘門最終結果　" + ("阻擋" if gate_issues else "通過"))

    lines.extend(["", "【獨立驗收】"])
    if r.get("acceptance_execution") == _LOCAL_ACCEPTANCE and r["acceptance_plan"]:
        lines.append(LOCAL_ACCEPTANCE_NOTICE)
    lines.append("計畫　" + ("、".join(sorted(r["acceptance_plan"])) or "無"))
    if evidence is None:
        lines.append("無驗收證據")
    else:
        lines.append(("已凍結" if evidence["frozen"] else "未凍結")
                     + ("，已確認" if evidence["confirmed"] else "，未確認"))
        lines.append(f"驗收於 {_display(r, 'verified_at')}，到期於 {_display(r, 'expires_at')}")
        for test in evidence["tests"]:
            code = test["exit_code"] if test["exit_code"] is not None else "未知"
            result = _RESULTS[test["status"]]
            if test["status"] == "passed" and code != 0:
                result = "宣稱通過，但結束碼不符"
            lines.append(f"  • {test['test_id']}　{result}（結束碼 {code}）")
        lines.append("驗收證據 SHA-256 " + r["acceptance_sha256"])
    return lines


def _render_team(r):
    from .import_echo import describe_matches

    s, summary = r["subject"], r["summary"]
    lines = [f"【團隊交付報告】{s['task_id']}　{_display(r, 'reported_at')}"]
    if r["blockers"]:
        lines.append("目前不得採納並套用")
        lines.extend("  • " + issue for issue in r["blockers"])
    else:
        lines.append("整合候選已通過獨立驗收，等待作者決定")
    lines.extend(["", "【共同基準與整合結果】", "來源提交 " + s["source_head"],
                  "基準清單 " + s["base_manifest_sha256"], "候選收據 " + s["candidate_sha256"],
                  "整合修補檔 " + s["candidate_patch_sha256"]])
    compact = "duration_basis" in summary
    workers = summary["workers"]
    isolated = any("dev_tests" in row for worker in workers.values() for row in worker["rounds"])
    source = "主控自述（不算驗收）" if isolated else "開發自測（不列入驗收）"
    for role in ("controller", *_WORKERS):
        if role == "controller":
            part, label, changes, patch = summary[role], "主控", s["controller_changes"], s["controller_patch_sha256"]
        else:
            part, selected = workers[role], s["workers"][role]
            label, changes, patch = f"{role}（{part['adapter']}）", selected["changes"], selected["patch_sha256"]
        tests = [t["test_id"] + " " + _RESULTS[t["status"]] for t in part["self_tests"]]
        lines.extend(["", f"【{label}】", "負責檔案　" + "、".join(part["write_scope"])])
        for path, diff in sorted(changes.items()):
            edits = ["修改內容"] if diff["before_sha256"] != diff["after_sha256"] else []
            if "line_counts" in summary:
                added, deleted = summary["line_counts"][path]
                edits = [f"+{added} / -{deleted} 行"]
            if diff["before_mode"] != diff["after_mode"]:
                edits.append(f"檔案模式 {diff['before_mode']} → {diff['after_mode']}")
            lines.append(f"  • {path}　" + "、".join(edits))
        lines.extend(["修補檔 " + patch,
                      source + "　" + ("、".join(tests) or "無紀錄")])
        if "import_file_matches" in part:
            lines.extend(describe_matches(part["import_file_matches"]))
        for row in part.get("rounds", ()):
            change = "有改檔" if row["changed"] else "未改檔（確認輪）"
            lines.append(f"  第 {row['round']} 輪　{change}　{_usage(row, compact=compact)}")
            if "model_info" in row:
                lines.append("    " + row["model_info"]["message"])
            if "worker_report" in row:
                lines.append("    " + _render_report(row["worker_report"]))
            if "statement" in row:
                statement = row["statement"]
                lines.append("    Worker 自述（不算驗收）")
                if statement["risk"]:
                    lines.append("    風險：" + statement["risk"])
                lines.extend("    未解問題：" + q for q in statement["questions"])
            if row.get("dev_tests"):
                lines.append("    mah 在隔離容器執行（不算驗收）")
                for test in row["dev_tests"]:
                    note = "（測試檔由這位 Worker 修改）" if test["path"] in part["write_scope"] else ""
                    reason = "　" + test["reason"] if test["reason"] else ""
                    lines.append(f"    • {test['test_id']}　{test['path']}{note}　{_DEV_RESULTS[test['status']]}{reason}")
    lines.extend(["", "每輪用時從啟動到交付檢查完成，不含主控收件和自測。" if compact else
                  "每輪用時從啟動算到該輪結束，包含等待收件與檢查的時間。"])
    if len({w["adapter"] for w in workers.values()}) == 1:
        lines.append("兩位 Worker 使用同一家服務，額度可能共用。")
    lines.extend(["", "【討論摘要】"])
    discussion = summary["discussion"]
    for item in discussion.get("requirements", []):
        label = "需求" if item["kind"] == "requirement" else "限制"
        lines.append(f"  • {label} {item['ref']}（作者決定 {item['approval_ref']}）　{item['summary']!r}")
        lines.append(f"    詳情　{item['detail']!r}")
    if not discussion["issues"] and summary.get("statement_count"):
        lines.append(f"沒有正式異議，Worker 自述另有 {summary['statement_count']} 則，見各輪。")
    elif not discussion["issues"] and not discussion.get("requirements"):
        lines.append("無" if discussion["head"]["seq"] == 0 else "本次討論沒有技術異議或需求歧義。")
    for issue in discussion["issues"]:
        kind, outcome = _ISSUES[issue["kind"]]
        # Quote all participant prose, including line breaks, as data.
        lines.append(f"  • {kind} {issue['ref']}（{issue['actor']}）　{issue['summary']!r}")
        if issue["detail"]:
            lines.append(f"    原文　{issue['detail']!r}")
        decision = issue["outcome"]
        if decision is None:
            lines.append(f"    尚未解決，等待{outcome}")
        else:
            lines.append(f"    {outcome}　{decision['summary']!r}")
            if "approval_ref" in decision:
                lines.append(f"    作者決定代號　{decision['approval_ref']}")
            if decision["detail"]:
                lines.append(f"    詳情　{decision['detail']!r}")
            if decision["reason"]:
                lines.append(f"    理由　{decision['reason']!r}")
    head = discussion["head"]
    if head["sha256"] is not None:
        lines.append(f"討論位置　{head['seq']} 筆　{head['sha256']}")
    lines.extend(_render_checks(r, []))
    choices = "拒絕" if r["blockers"] else "採納並套用／拒絕"
    lines.extend(["", "團隊卡、輪次授權與閘門覆寫都不能代替作者的決定。", "作者最終決定　" + choices])
    return "\n".join(lines)


def build_team_report(*, subject, summary, acceptance_plan, gate, acceptance, reported_at, imports=None, time_offsets=_LOCAL):
    """Only unresolved discussions may block an otherwise verified team report."""
    _team_participants(subject, summary)
    _require(not _check_gate(gate, digest(subject)) and gate["override"] is None,
             "團隊交付必須通過安全閘門，不能使用覆寫")
    issues = _check_acceptance(acceptance, acceptance_plan, subject, gate, _time(reported_at))
    _require(not issues, "、".join(issues))
    blockers = _discussion_blockers(summary["discussion"])
    return _pack(_TEAM, subject, summary, acceptance_plan, gate, acceptance, reported_at, blockers, [], imports, time_offsets)


def _render(r, gate_issues):
    from .import_echo import describe_matches

    s, summary = r["subject"], r["summary"]
    lines = [f"【共同任務交付報告】{s['task_id']}　{_display(r, 'reported_at')}", summary["goal"]]
    if r["blockers"]:
        lines.append("目前不得採納並套用")
        lines.extend("  • " + issue for issue in r["blockers"])
    else:
        lines.append("出報告時已通過檢核，等待使用者最終決定")
    lines.extend(["", "【共同基準與整合結果】", "來源提交 " + s["source_head"],
                  "基準清單 " + s["base_manifest_sha256"], "候選收據 " + s["candidate_sha256"],
                  "整合修補檔 " + s["candidate_patch_sha256"]])
    for role, label in (("controller", "主控"), ("worker", "Worker")):
        part = summary[role]
        lines.extend(["", f"【{label}】{s[role + '_run_id']}", "目標　" + part["goal"]])
        lines.extend("  • " + change for change in part["changes"])
        lines.append("修補檔 " + s[role + "_patch_sha256"])
        tests = [t["test_id"] + " " + _RESULTS[t["status"]] for t in part["self_tests"]]
        lines.extend(["開發自測（不列入驗收）　" + ("、".join(tests) or "無紀錄"), _usage(part)])
        if part.get("duration_basis") == "launch_to_delivery":
            lines.append("Worker 用時從啟動算到交付完成，包含等待收件與檢查的時間。")
        if "model_info" in part:
            lines.append(part["model_info"]["message"])
        if "worker_report" in part:
            lines.append(_render_report(part["worker_report"]))
        if "import_file_matches" in part:
            lines.extend(describe_matches(part["import_file_matches"]))

    if "integration" in summary:
        lines.extend(["", "【本機整合】", _usage(summary["integration"])])
    lines.extend(_render_checks(r, gate_issues))
    lines.extend(["", "【未解事項與統計】"])
    for key, label in (("risks", "未解風險"), ("objections", "異議"), ("unknowns", "未知項目")):
        items = summary[key]
        if key == "objections" and items and "objection_rule" in r:
            lines.append(label + "（未解決的會阻擋採納）")
            for text, resolution in map(_objection, items):
                lines.append(f"  • 未解決　{text}" if resolution is None else f"  • 已解決　{text}　解決方式　{resolution}")
            continue
        lines.append(label + "　" + ("未知" if items is None else "、".join(items) or "無"))
    if "integration" in summary:
        lines.append("整體時間從 Worker 啟動算到本機整合交付，包含中間等待。")
    lines.extend(["整體" + _usage(summary), "", "派工卡、Grant 與閘門覆寫均不授予套用權限。"])
    choices = list(ACTIONS.values())
    lines.append("使用者最終決定　" + "／".join(choices[1:] if r["blockers"] else choices))
    return "\n".join(lines)


def build_report(*, subject, summary, acceptance_plan, gate, acceptance, reported_at, imports=None, time_offsets=_LOCAL,
                 objection_rule=_OBJECTION_RULE):
    """Return detached JSON. None denotes missing gate or acceptance evidence.

    A malformed record raises ReportError. A well-formed negative report has
    blockers and is still eligible for a request for changes or rejection.
    objection_rule is None only when replaying a report issued without it.
    """
    _subject(subject)
    summary = validate_summary(summary)
    gate_issues = _check_gate(gate, digest(subject))
    issues = gate_issues + _check_acceptance(acceptance, acceptance_plan, subject, gate, _time(reported_at))
    _require(objection_rule in (None, _OBJECTION_RULE), "無法辨識報告的異議規則")
    _require(objection_rule or all(type(item) is str for item in summary["objections"] or ()), "舊版報告的異議格式不符")
    if objection_rule:
        issues += _objection_blockers(summary)
    return _pack("joint-report-v1", subject, summary, acceptance_plan, gate, acceptance, reported_at,
                 issues, gate_issues, imports, time_offsets, objection_rule)


def _pack(kind, subject, summary, acceptance_plan, gate, acceptance, reported_at, issues, gate_issues, imports, time_offsets,
          objection_rule=None):
    receipt = dict(format=kind, reported_at=reported_at, subject=subject, acceptance_execution=_LOCAL_ACCEPTANCE,
                   summary=summary, acceptance_plan=acceptance_plan, gate=gate, acceptance=acceptance,
                   subject_sha256=digest(subject), plan_sha256=digest(acceptance_plan),
                   gate_sha256=digest(gate) if gate else None,
                   acceptance_sha256=digest(acceptance) if acceptance else None, blockers=issues)
    if objection_rule:
        receipt["objection_rule"] = objection_rule
    if time_offsets is not None:
        stamps = {"reported_at": reported_at}
        if acceptance:
            stamps.update({k: acceptance[k] for k in ("verified_at", "expires_at")})
        if time_offsets is _LOCAL:
            time_offsets = {key: local_offset(value) for key, value in stamps.items()}
        _require(type(time_offsets) is dict and time_offsets.keys() == stamps.keys()
                 and all(type(n) is int and -1440 < n < 1440 for n in time_offsets.values()), "報告時差無效")
        receipt["time_offsets"] = time_offsets
    if imports is not None:
        from .import_context import valid_metadata
        _require(valid_metadata(imports), "匯入參考資料格式錯誤")
        receipt["imports"] = imports
    return _seal(receipt, gate_issues)


def _seal(receipt, gate_issues):
    text = _render_team(receipt) if receipt["format"] == _TEAM else _render(receipt, gate_issues)
    if "imports" in receipt:
        from .import_context import summary
        text += "\n\n" + summary(receipt["imports"])
    receipt["text_sha256"] = sha256(text.encode("utf-8")).hexdigest()
    return dict(text=text, receipt=json.loads(_canonical(receipt)), report_sha256=digest(receipt))


def _legacy_team_report(rebuilt):
    """Recreate the earlier projection from fresh evidence for a pinned report."""
    receipt = json.loads(_canonical(rebuilt["receipt"]))
    discussion = receipt["summary"]["discussion"]
    del discussion["requirements"]
    for issue in discussion["issues"]:
        if issue["outcome"]:
            issue["outcome"].pop("approval_ref", None)
    return _seal(receipt, [])


def _legacy_report(rebuilt):
    """Replay the pre-notice text and hashes only when checking a legacy receipt."""
    receipt = rebuilt["receipt"].copy()
    del receipt["acceptance_execution"]
    receipt.pop("time_offsets", None)
    return _seal(receipt, _check_gate(receipt["gate"], receipt["subject_sha256"]))


def verify_report(report):
    """Rebuild the text, derived fields and hashes. Return the checked receipt."""
    _fields(report, "text", "receipt", "report_sha256")
    receipt = report["receipt"]
    keys = ("subject", "summary", "acceptance_plan", "gate", "acceptance", "reported_at")
    _require(type(receipt) is dict and receipt.keys() >= set(keys), "報告收據不完整")
    rule = {} if receipt.get("format") == _TEAM else dict(objection_rule=receipt.get("objection_rule"))
    build = build_team_report if receipt.get("format") == _TEAM else build_report
    expected = build(**{k: receipt[k] for k in keys}, imports=receipt.get("imports"),
                     time_offsets=receipt.get("time_offsets"), **rule)
    if "acceptance_execution" not in receipt:
        expected = _legacy_report(expected)
    _require(_canonical(report) == _canonical(expected), "交付報告、收據或雜湊不符")
    return expected["receipt"]


def _reply(reply):
    _fields(reply, "kind", "actor", "task_id", "decision", "decision_ref", "decided_at",
            "report_sha256", "acceptance_sha256")
    _require(reply["kind"] == "joint_final_decision" and reply["actor"] == "user"
             and _identifier(reply["task_id"]) and reply["decision"] in tuple(ACTIONS)
             and _identifier(reply["decision_ref"]) and re.fullmatch(r"final:[A-Za-z0-9_-]+", reply["decision_ref"])
             and _hash(reply["report_sha256"])
             and (reply["acceptance_sha256"] is None or _hash(reply["acceptance_sha256"])),
             "需要使用者本次最終決定，派工或覆寫核准無效")
    return _time(reply["decided_at"])


def validate_decision(report, decision, *, user_decision_sha256, current, prior_decisions, now):
    """Validate one authenticated reply against the report the user actually saw.

    current contains task_id and the pinned displayed report_sha256. For
    adoption, obtain subject_sha256, plan_sha256, gate_sha256 and
    acceptance_sha256 independently from the live verified inputs. Invalidate
    a pin (set it to None) if revalidation fails. Do not copy pins from report.
    For team reports, include the current discussion_head and verify all pins
    for either decision. user_decision_sha256 must come from the trusted
    final-reply channel.

    prior_decisions is the caller's complete list of consumed reply documents.
    Atomically claim decision_ref and report_sha256 and check task state against
    that same snapshot before acting. Only request_changes permits a new report
    for this task. A pure check against an old snapshot cannot prevent replay.
    """
    r = verify_report(report)
    decided_at = _reply(decision)
    _require(digest(decision) == user_decision_sha256, "使用者決定雜湊不符")
    pins = ("subject_sha256", "plan_sha256", "gate_sha256", "acceptance_sha256")
    team = r["format"] == _TEAM
    if team:
        _fields(current, "task_id", "report_sha256", *pins, "discussion_head")
        _require(decision["decision"] in ("accept_and_apply", "reject")
                 and _canonical(current["discussion_head"]) == _canonical(r["summary"]["discussion"]["head"]),
                 "討論已更新或決定無效，請重新查看團隊報告")
    else:
        _fields(current, "task_id", "report_sha256", *pins)
    _require(current["task_id"] == decision["task_id"] == r["subject"]["task_id"]
             and current["report_sha256"] == decision["report_sha256"] == report["report_sha256"]
             and decision["acceptance_sha256"] == r["acceptance_sha256"], "決定未綁定本次報告與驗收證據")
    when = _time(now)
    _require(_time(r["reported_at"]) <= decided_at <= when, "決定時間早於報告或晚於現在")
    _require(type(prior_decisions) is list, "缺少已使用的決定紀錄")
    for previous in prior_decisions:
        previous_time = _reply(previous)
        _require(previous["decision_ref"] != decision["decision_ref"]
                 and previous["report_sha256"] != decision["report_sha256"], "決定或報告已使用")
        if previous["task_id"] == decision["task_id"]:
            _require(previous["decision"] == "request_changes" and previous_time <= _time(r["reported_at"]),
                     "任務已有最終決定或報告早於修改要求")

    apply = decision["decision"] == "accept_and_apply"
    if apply:
        _require(not r["blockers"], "報告有未通過的檢核，不能採納。" + "、".join(r["blockers"]))
    if apply or team:
        _require(all(current[k] == r[k] for k in pins), "目前交付、計畫、閘門或驗收證據已變動")
    if apply:
        _require(when < _time(r["acceptance"]["expires_at"]), "獨立驗收已過期")
    return dict(decision=decision["decision"], decision_sha256=user_decision_sha256,
                task_id=decision["task_id"], report_sha256=decision["report_sha256"],
                acceptance_sha256=decision["acceptance_sha256"], can_apply=apply,
                candidate_sha256=r["subject"]["candidate_sha256"] if apply else None)
