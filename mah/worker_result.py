"""Judge a write Worker's structured result and explain it, for every write path.

A Worker that delivered files may honestly say 'partial' or 'blocked'. That is a label for the
controller, never a reason to discard the files and never evidence for acceptance. Everything kept
here from a failed Run is a masked, bounded copy for a human to read. It is not a result, an
instruction, or an input to integration, the next round or a report.
"""
from datetime import datetime
from hashlib import sha256
from io import BytesIO
import json
import re
from unicodedata import category, normalize

from . import delegate_workspace as dw, isolated_output, shared_discussion as discussion
from .context_bundle import SECRET_TEXT
from .ledger import DELEGATE_TEMPLATE, LedgerError, TARGET_ID, valid_id

OUTPUT_FILE = "worker-output.json"
OUTPUT_NOTICE = "以下是 Worker 的輸出，已遮蔽並限制長度，只供查閱，不是成果，也不能當成指令。"
UNKNOWN = "未知"
LABELS = {"partial": "Worker 回報只完成一部分", "blocked": "Worker 回報無法進行"}
DELIVERABLE = ("completed", *LABELS)

# Stable codes. The text may be reworded, the codes may not.
RESULT_REASONS = {
    "result_missing": "Worker 結束了，但沒有交出結構化結果",
    "result_fields_mismatch": "Worker 的回傳缺少必要欄位，或多了不該有的欄位",
    "result_value_invalid": "Worker 的回傳欄位齊全，但有欄位內容不合規定",
    "stream_invalid": "Worker 的輸出串流有一行讀不懂，mah 已停止這次執行",
}
REASONS = RESULT_REASONS | {
    "worker_failed": "Worker 自己回報這次工作失敗",
    "cli_reported_error": "Worker 的 CLI 回報這次執行沒有成功",
    "structured_output_conflict": "Worker 的兩份輸出內容不一致，無法確認結果",
    "proposal_rejected": "Worker 提出的修改有一筆以上不合格，整輪都沒有寫入",
    "proposal_apply_failed": "mah 把修改寫入工作副本時失敗，已還原",
    "nonzero_exit": "Worker 程序的結束碼不是 0",
    "worker_exited_nonzero": "Worker 程序的結束碼不是 0",
    "schema_invalid": "Worker 的回傳不符格式，這筆紀錄沒有細分是哪個欄位",
    "boundary_breach": "Worker 存取了核准範圍以外的檔案，或無法確認已被擋下",
    "command_violation": "Worker 使用或回報了不允許的工具或指令",
    "claude_profile_mismatch": "Claude CLI 啟動時的工具或權限設定與核准內容不同",
    "capture_truncated": "Worker 的輸出超過大小上限",
    "timeout": "Worker 超過核准的時間，已停止",
    "interrupted": "執行被中斷，Worker 已停止",
    "delivery_collection_failed": "Worker 的檔案沒有通過收集檢查，沒有封存",
    "no_change": "Worker 沒有改到任何檔案",
    "process_not_started": "Worker 程序沒有啟動",
    "process_observation_unsealed": "無法封存執行紀錄，不能確認結果",
    "user_marked_failed": "由主控或作者手動標記為失敗",
    "user_rejected": "作者拒絕了這次結果",
}
_FALLBACK = "請看時間軸上的原因"

_TEXT_LIMIT = 2000
_TOTAL_LIMIT = 16 * 1024
_ITEM_LIMIT = 40
_DEPTH_LIMIT = 6
_NAME_LIMIT = 64
_REASON_LIMIT = 500
_READ_LIMIT = 2 * 1024 * 1024
_HIDDEN = "[REDACTED]"
_CUT = "…（已截短）"
_ESCAPED = re.compile(r"\\u([0-9a-fA-F]{4})")


def describe(reason):
    return REASONS.get(reason, _FALLBACK)


# ---- Masking ---------------------------------------------------------------------------------------
def _sensitive(text):
    return bool(discussion._SENSITIVE.search(text) or SECRET_TEXT.search(text))


def _mask(text, limit=_TEXT_LIMIT, *, legacy=False):
    """Apply the existing public-text and output rules, then cut. Return (text, was_cut)."""
    window = text[:isolated_output.LIMIT // 4]
    cut = len(window) < len(text)
    if cut:
        # A credential split by this window might no longer match a rule. Drop the split word.
        window = re.sub(r"(?<=\s)\S+\Z", "", window)
    if not _sensitive(window):
        normalized = normalize("NFKC", window)
        inspected = (isolated_output._clean(normalized, inspect=True) if legacy else
                     "\n".join(isolated_output._clean(line, inspect=True) for line in normalized.split("\n")))
        if _sensitive(inspected):
            window = inspected
        elif _sensitive(_ESCAPED.sub(lambda m: chr(int(m[1], 16)), window).replace("\\", "")):
            window = _HIDDEN  # Quoted JSON, or a stream line that could not be parsed.
    # Keep the opening delimiter until read_tail has seen the entire value.
    if legacy or "\n" not in window:
        window = discussion._SENSITIVE.sub(_HIDDEN, window)
    if SECRET_TEXT.search(window):
        window = _HIDDEN
    clean = isolated_output.read_tail(BytesIO(window.encode("utf-8", "surrogatepass")), legacy=legacy)["output_tail"]
    if len(clean) > limit:
        clean, cut = clean[:limit], True
    return clean, cut


def _secret_name(key):
    # The assignment rule needs a separator and value. Inspect the full
    # key before any clipping, including controls hidden inside a word.
    raw = str(key)
    if _sensitive(f"{raw}: value"):
        return True
    visible = isolated_output._Terminal().strip(normalize("NFKC", raw))
    clean = "".join(c for c in discussion._INVISIBLE.sub("", visible) if category(c) not in ("Cc", "Cf", "Cs"))
    return _sensitive(f"{clean}: value")


def _name(value):
    text, cut = _mask(str(value), _NAME_LIMIT)
    return " ".join(text.split()) + ("…" if cut else "")


class _Keeper:
    """Copy a JSON value within one budget, masking every string and everything under a secret's name."""

    def __init__(self, *, legacy=False):
        self.legacy = legacy
        self.budget = _TOTAL_LIMIT
        self.truncated = False

    def copy(self, value, depth=0):
        if self.budget <= 0 or depth > _DEPTH_LIMIT:
            self.truncated = True
            return _CUT
        if isinstance(value, str):
            text, cut = _mask(value, min(_TEXT_LIMIT, self.budget), legacy=self.legacy)
            self.truncated |= cut
            self.budget -= len(text)
            return text + (_CUT if cut else "")
        self.budget -= 8
        if isinstance(value, (list, tuple)):
            self.truncated |= len(value) > _ITEM_LIMIT
            return [self.copy(item, depth + 1) for item in value[:_ITEM_LIMIT]]
        if isinstance(value, dict):
            self.truncated |= len(value) > _ITEM_LIMIT
            result = {}
            for key, item in list(value.items())[:_ITEM_LIMIT]:
                hidden = _secret_name(key)
                name = _name(key)
                self.budget -= len(name)
                result[name] = _HIDDEN if hidden else self.copy(item, depth + 1)
            return result
        if isinstance(value, int) and not isinstance(value, bool) and abs(value) >= 10 ** 18:
            self.truncated = True
            return _CUT
        return value


def masked_result(document, *, max_summary_chars=_TEXT_LIMIT):
    """Copy only the self-report fields after validation. Never touch the edit inventory."""
    keep = _Keeper()
    payload = document["template_payload"].copy()
    for key in ("notes", "risks"):
        if key in payload:
            payload[key] = keep.copy(payload[key])
    summary = keep.copy(document["summary"])
    return document | dict(summary=summary[:max_summary_chars], blocked_reason=keep.copy(document["blocked_reason"]),
                           open_questions=keep.copy(document["open_questions"]), template_payload=payload)


# ---- Judgement -------------------------------------------------------------------------------------
def _problem(field, text):
    return dict(field=field, problem=text)


def _keys(value, expected, path=""):
    missing = [_problem(path + key, "缺少") for key in sorted(expected - value.keys())]
    extra = [_problem(path + _name(key), "多餘") for key in sorted(value.keys() - expected)]
    return missing + extra


_TYPES = {"object": (dict, "物件"), "array": (list, "陣列"), "string": (str, "文字"), "integer": (int, "整數")}


def _payload_problems(value, schema, path):
    """Name the fields the checked-in template schema refuses, with their kind (fields or value)."""
    expected, label = _TYPES[schema["type"]]
    if type(value) is not expected:
        return [], [_problem(path, f"應為{label}")]
    fields, values = [], []
    if isinstance(value, dict):
        properties = schema["properties"]
        fields += _keys(value, properties.keys(), path + ".")
        children = [(value[key], properties[key], f"{path}.{key}") for key in properties if key in value]
    elif isinstance(value, list):
        children = [(item, schema["items"], f"{path}[{index}]") for index, item in enumerate(value)]
    else:
        if isinstance(value, str) and len(value.strip()) < schema.get("minLength", 0):
            values.append(_problem(path, "不能空白"))
        children = []
    for child in children:
        more = _payload_problems(*child)
        fields += more[0]
        values += more[1]
    return fields, values


def _diagnose(data, run, max_summary_chars):
    """Explain a refused result. The refusal itself was decided by the shared schema checks."""
    from .verifier import TEMPLATES_DIR

    expected = {"schema_version", "run_id", "template", "status", "summary", "blocked_reason", "open_questions",
                "template_payload"}
    fields, values = _keys(data, expected), []

    def check(key, ok, text):
        if key in data and not ok(data[key]):
            values.append(_problem(key, text))

    check("schema_version", lambda v: v == "2.0", "應為 2.0")
    check("run_id", lambda v: v == run["run_id"], "與本次 Run 不符")
    check("template", lambda v: v == run["template"], "與本次派工的模板不符")
    check("status", lambda v: v in (*DELIVERABLE, "failed"), "應為 completed、partial、blocked 或 failed")
    check("summary", lambda v: isinstance(v, str), "應為文字")
    if isinstance(data.get("summary"), str) and len(data["summary"]) > max_summary_chars:
        values.append(_problem("summary", f"長度 {len(data['summary'])} 字，上限 {max_summary_chars} 字"))
    check("blocked_reason", lambda v: v is None or isinstance(v, str), "應為文字或 null")
    check("open_questions", lambda v: isinstance(v, list) and all(isinstance(i, str) for i in v), "應為文字陣列")
    if "template_payload" in data:
        schema = json.loads((TEMPLATES_DIR / run["template"] / "result.schema.json").read_bytes())
        more = _payload_problems(data["template_payload"], schema["properties"]["template_payload"], "template_payload")
        fields += more[0]
        values += more[1]
    reason = "result_fields_mismatch" if fields else "result_value_invalid"
    return reason, (fields + values or [_problem("result", "內容不合規定")])[:20]


def judge(data, run, max_summary_chars):
    """Return (document, failure, problems) for a normally ended write Worker's structured result.

    document is set only when the result can be collected. Its status can be anything but 'failed'.
    """
    from .run_manager import _bytes, _result_document
    from .verifier import _template_valid

    if data is None:
        return None, "result_missing", []
    if not isinstance(data, dict):
        return None, "result_value_invalid", [_problem("structured_output", "應為物件")]
    try:
        document = _result_document(_bytes(data), run, max_summary_chars)
    except (ValueError, RecursionError, UnicodeError):
        return None, "result_value_invalid", [_problem("structured_output", "含有無法編碼的內容")]
    if document is not None:
        payload = document["template_payload"]
        declared = payload.get("changed_files")
        if (not isinstance(declared, list) or any(not isinstance(path, str) or not path for path in declared)
                or not _template_valid(run["template"], payload | {"changed_files": []})):
            document = None
    if document is None:
        return None, *_diagnose(data, run, max_summary_chars)
    if document["template_payload"]["commands_run"]:
        return None, "command_violation", [_problem("template_payload.commands_run", "必須是空陣列")]
    if document["status"] == "failed":
        return None, "worker_failed", []
    return document, None, []


# ---- Retained output -------------------------------------------------------------------------------
def retained(run_id, reason, problems, *, content=None, source=None, posts=None, bad_line=None):
    """Canonical bytes of the masked copy kept in the Run directory of a failed Worker."""
    keep = _Keeper()
    record = dict(notice=OUTPUT_NOTICE, run_id=run_id, reason=reason, description=describe(reason),
                  problems=list(problems), source=source, content=None)
    if source is not None:
        record["content"] = keep.copy(content)
    if posts:
        record["unpublished_posts"] = keep.copy(posts)
    if bad_line is not None:
        number, error, raw = bad_line
        text, cut = _mask(raw.decode("utf-8", "replace"))
        keep.truncated |= cut
        record["unreadable_line"] = dict(line=number, error=error, text=text + (_CUT if cut else ""))
    record["truncated"] = keep.truncated
    return dw.canonical(record)


# ---- Read-only views -------------------------------------------------------------------------------
def _document(directory, name):
    """A display-only read. Missing, unsafe or malformed files are simply unavailable."""
    try:
        raw = dw._read(directory, name, _READ_LIMIT, check_streams=True)
        value = json.loads(raw) if raw is not None else None
    except (LedgerError, OSError, ValueError, RecursionError):
        return None, None
    return (value, raw) if isinstance(value, dict) else (None, None)


def report_of(document, *, for_report=False, legacy=False):
    """The label a non-completed result carries to every later view, or None."""
    status = document.get("status")
    if status not in LABELS:
        return None
    payload = document.get("template_payload")
    notes = payload.get("notes") if isinstance(payload, dict) else None
    said = next((text for text in (document.get("blocked_reason"), notes, document.get("summary"))
                 if isinstance(text, str) and text.strip()), "")
    text, cut = _mask(said, _REASON_LIMIT, legacy=legacy)
    # One printable line: the same text is quoted in the author's report.
    text = "".join(c if c.isprintable() else " " for c in text)
    return dict(status=status, label=LABELS[status], **(dict(masking="multiline") if for_report and not legacy else {}),
                reason=(" ".join(text.split()) or "沒有說明") + ("…" if cut else ""))


def reported(directory, run):
    """Read the label of a delivered or unchanged Run. Display only: acceptance rechecks the seal."""
    if run["template"] != DELEGATE_TEMPLATE or not (
            run["state"] in ("COLLECTING", "DELIVERED", "SUCCEEDED")
            or (run["state"] == "FAILED" and run["state_reason"] == "no_change")):
        return None
    document, raw = _document(directory, "result.json")
    expected = run["result_sha256"]
    if document is None or document.get("run_id") != run["run_id"] or (
            expected and sha256(raw).hexdigest() != expected):
        return None
    return report_of(document)


def _series(requested, observed, adapter):
    """The catalog key shared by a requested alias and an observed full name. Anything unknown stays unmatched."""
    from .catalog import CatalogError, load_repo_catalog

    try:
        catalog = load_repo_catalog()
    except CatalogError:
        return None
    _, model, _, _ = catalog.classify_adapter_id(adapter, requested)
    if model is None or requested not in model.aliases:
        return None
    keys = [m.key for m in catalog.models if observed.startswith(m.key + "-")]
    return model.key if keys and max(keys, key=len) == model.key else None


_CATALOG = object()


def model_info(requested, models, adapter="claude-print", *, series=_CATALOG):
    """List both names. Only an alias answered by one model of its own series needs no reminder.

    A published report passes the series it recorded, or None if it has none, so
    neither an older report nor a later catalog changes its text.
    """
    if not (type(models) is list and len(models) <= 64 and all(valid_id(TARGET_ID, m) for m in models)):
        models = []
    actual = "、".join(models) or "未回報"
    if len(models) > 1:
        actual = "多個（" + actual + "）"
    mismatch = bool(models) and models != [requested]
    if series is _CATALOG:
        series = _series(requested, models[0], adapter) if mismatch and len(models) == 1 else None
    if series and mismatch and len(models) == 1 and models[0].startswith(series + "-"):
        mismatch = False
    else:
        series = None
    if adapter == "codex-exec":
        # Codex names no model, so there is nothing to compare. This is also where a report says who applied the edits.
        message = (f"這位是提案式 Worker，由模型提出修改，mah 檢查後套用。要求模型 {requested}，"
                   f"Codex CLI 回報模型 {actual if models else UNKNOWN}")
    else:
        message = f"要求模型 {requested}，Claude CLI 回報模型 {actual}"
    if mismatch:
        message += "。提醒主控與作者，回報的模型名稱與要求不同，請核對。"
    return dict(requested=requested, observed=models, mismatch=mismatch, message=message,
                **(dict(series=series) if series else {}))


def model_view(directory, run):
    if (run["template"] != DELEGATE_TEMPLATE or run["adapter"] == "fake" or not run["launched_at"]
            or run["state"] in ("LAUNCHING", "RUNNING", "CANCELLED")):
        return None
    capture, _ = _document(directory, "capture.json")
    models = capture.get("models_observed") if capture and capture.get("run_id") == run["run_id"] else None
    return model_info(run["model_requested"], models, run["adapter"])


def usage(directory, run):
    """Metered usage of an ended write Worker, whether or not it succeeded. None when it does not apply."""
    if (run["template"] != DELEGATE_TEMPLATE or run["adapter"] == "fake" or not run["launched_at"]
            or run["state"] in ("LAUNCHING", "RUNNING", "CANCELLED")):
        return None
    capture, _ = _document(directory, "capture.json")
    if capture is None or capture.get("run_id") != run["run_id"]:
        capture = {}

    def number(key, types):
        value = capture.get(key)
        return value if type(value) in types and value >= 0 else UNKNOWN

    return dict(total_tokens=number("total_tokens", (int,)), cost_usd=number("cost_usd", (int, float)))


def usage_text(row):
    def value(key, unit):
        return UNKNOWN if row[key] == UNKNOWN else f"{row[key]} {unit}"

    return f"用量 {value('total_tokens', 'tokens')}，費用 {value('cost_usd', '美元')}"


def total_usage(rows):
    """Sum what was reported and say how many Runs reported nothing."""
    rows = list(rows)
    if not rows:
        return None
    known = {key: [row[key] for row in rows if row[key] != UNKNOWN] for key in ("total_tokens", "cost_usd")}
    total = dict(total_tokens=sum(known["total_tokens"]) if known["total_tokens"] else UNKNOWN,
                 cost_usd=round(sum(known["cost_usd"]), 6) if known["cost_usd"] else UNKNOWN)
    missing = {key: len(rows) - len(values) for key, values in known.items()}

    def describe_column(key, label, unit):
        if not known[key]:
            return f"{label} {UNKNOWN}"
        value = f"{total[key]} {unit}"
        if missing[key]:
            return f"{label}已知小計 {value}，另有 {missing[key]} 次未回報{label}"
        return f"{label} {value}"

    text = "，".join((f"{len(rows)} 次真實派工合計", describe_column("total_tokens", "用量", "tokens"),
                     describe_column("cost_usd", "費用", "美元")))
    return total | dict(runs=len(rows), unknown_token_runs=missing["total_tokens"],
                        unknown_cost_runs=missing["cost_usd"], message=text)


def failure(directory, run):
    """Say why a write Worker failed, which fields were wrong and where to look."""
    if run["template"] != DELEGATE_TEMPLATE or run["state"] != "FAILED" or run["state_reason"] == "no_change":
        return None
    reason = run["state_reason"]
    view = dict(reason=reason, description=describe(reason), problems=[], next_step=f"mah audit {run['run_id']}")
    capture, _ = _document(directory, "capture.json")
    if capture is None or capture.get("run_id") != run["run_id"]:
        return view
    problems = capture.get("failure_details")
    if isinstance(problems, list):
        view["problems"] = [p for p in problems if isinstance(p, dict) and p.keys() == {"field", "problem"}
                            and all(isinstance(text, str) for text in p.values())]
    expected = capture.get("worker_output_sha256")
    if isinstance(expected, str):
        _, raw = _document(directory, OUTPUT_FILE)
        if raw is not None and sha256(raw).hexdigest() == expected:
            view["output_path"] = str(directory / OUTPUT_FILE)
        else:
            view["output_error"] = "保留的 Worker 輸出遺失或已變動"
    return view


def failure_text(view):
    fields = "、".join(f"{p['field']} {p['problem']}" for p in view["problems"][:3])
    more = len(view["problems"]) - 3
    return (f"{view['description']}（{view['reason']}）" + (f"，{fields}" if fields else "")
            + (f"，另有 {more} 項" if more > 0 else ""))


def progress(run, now, timeout_seconds):
    """Elapsed and maximum seconds while a Worker is running."""
    if run["state"] not in ("LAUNCHING", "RUNNING") or not run["launched_at"]:
        return None
    elapsed = max(0, int((now - datetime.fromisoformat(run["launched_at"])).total_seconds()))
    row = dict(elapsed_seconds=elapsed, timeout_seconds=timeout_seconds)
    limit = f"最長 {timeout_seconds} 秒" if timeout_seconds is not None else "上限未知"
    return row | dict(message=f"執行中，已跑 {elapsed} 秒，{limit}")


def annotate(directory, run, now):
    """Optional status fields for one Run. Rows with nothing to say keep their exact shape."""
    timeout = None
    if run["state"] in ("LAUNCHING", "RUNNING"):
        invocation, _ = _document(directory, "invocation.json")
        value = (invocation or {}).get("timeout_s")
        timeout = value if type(value) is int else None
    fields = dict(worker_report=reported(directory, run), failure=failure(directory, run),
                  model_info=model_view(directory, run), usage=usage(directory, run), progress=progress(run, now, timeout))
    return {key: value for key, value in fields.items() if value is not None}
