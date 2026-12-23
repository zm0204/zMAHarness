"""Classify terminal Worker failures from existing Run receipts, entirely offline."""
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
import json
from pathlib import Path
import re

from .adapters.api_providers import CLOUD_KINDS_4B, LOCAL_PROVIDER_KINDS, split_provider_model
from .adapters.cli_common import _json
from .delegate_workspace import _read
from .ledger import LedgerError

AGY_MAX_COOLDOWN = timedelta(days=8)
AGY_STDERR_MAX_BYTES = 64 * 1024
CODEX_STDOUT_MAX_BYTES = 1024 * 1024
API_RECEIPT_MAX_BYTES = 64 * 1024
API_MAX_RETRY_AFTER = timedelta(hours=24)
WORKER_FAILURE_CLASSIFIER = "worker-failure-v1"

AGY_ERROR_LINE_RE = re.compile(r"^AGY_ERROR:\s*(\{.*\})\s*$")
AGY_429_FALLBACK_RE = re.compile(r"RESOURCE_EXHAUSTED\s*\(code 429\)")
AGY_RESETS_IN_RE = re.compile(r"Resets in (?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?")
CODEX_USAGE_LIMIT_RE = re.compile(r"^You[’']ve hit your usage limit\b", re.IGNORECASE)


@dataclass(frozen=True)
class WorkerFailure:
    kind: str
    pool: str
    reset_at: str | None
    reset_source: str | None
    evidence: str


def _receipt(directory, name, limit):
    raw = _read(directory, name, limit)
    return raw.decode("utf-8-sig") if raw is not None else ""


def _object(text):
    value = _json(text)
    if not isinstance(value, dict):
        raise ValueError("Worker receipt requires a JSON object")
    return value


def _agy_429(stderr, finished_at, *, unknown_minutes, legacy=False):
    """Return error code, quota reason and reset from agy stderr."""
    lines = stderr.splitlines()
    native_quota = ""
    for index, line in enumerate(lines):
        match = AGY_ERROR_LINE_RE.match(line.strip())
        if not match:
            continue
        try:
            payload = json.loads(match.group(1)) if legacy else _object(match.group(1))
        except (ValueError, RecursionError):
            continue
        if not isinstance(payload, dict):
            continue
        exhausted = payload.get("status") == "RESOURCE_EXHAUSTED"
        if exhausted or payload.get("error_code") == 429:
            code = "agy:RESOURCE_EXHAUSTED" if exhausted else "http:429"
            short = payload.get("short_error")
            detail = short if isinstance(short, str) else ""
            if not legacy and index and lines[index - 1].startswith("error: Individual quota reached."):
                native_quota = lines[index - 1]
            break
    else:
        if legacy and AGY_429_FALLBACK_RE.search(stderr):
            detail = stderr
        else:
            detail = next((line for line in lines
                           if AGY_429_FALLBACK_RE.match(line.strip().removeprefix("error: "))), None)
            if detail is None:
                return None
        code = "agy:RESOURCE_EXHAUSTED"

    # The original cooldown reader also searched surrounding stderr for a reset.
    targets = (detail, stderr) if legacy else (detail, native_quota)
    quota_reached = "Individual quota reached" in detail or bool(native_quota)
    for target in targets:
        match = AGY_RESETS_IN_RE.search(target)
        if match and any(match.groups()):
            hours, minutes, seconds = (int(part or 0) for part in match.groups())
            delta = timedelta(seconds=min(hours * 3600 + minutes * 60 + seconds,
                                          int(AGY_MAX_COOLDOWN.total_seconds())))
            return code, quota_reached, finished_at + delta, "worker_reported"
    return code, quota_reached, finished_at + timedelta(minutes=unknown_minutes), "estimated"


def _codex_failure(directory):
    stdout = _receipt(directory, "codex.stdout.json", CODEX_STDOUT_MAX_BYTES)
    usage_limit = False
    for line in stdout.splitlines():
        if not line.strip():
            continue
        event = _object(line)
        if event.get("type") == "turn.failed":
            error = event.get("error")
            message = error.get("message") if isinstance(error, dict) else None
        elif event.get("type") == "error":
            message = event.get("message")
        else:
            continue
        if isinstance(message, str) and CODEX_USAGE_LIMIT_RE.match(message.strip()):
            usage_limit = True
    if usage_limit:
        return WorkerFailure("quota_exhausted", "chatgpt", None, None, "codex:usage_limit")
    return None


def _codex_proposal_failure(directory):
    """An implementation Run keeps no stream. Its sealed capture names the CLI's own error."""
    capture = _object(_receipt(directory, "capture.json", CODEX_STDOUT_MAX_BYTES))
    if any(CODEX_USAGE_LIMIT_RE.match(item["problem"]) for item in capture["failure_details"]):
        return WorkerFailure("quota_exhausted", "chatgpt", None, None, "codex:usage_limit")
    return None


def _retry_after(value, finished_at):
    if not isinstance(value, str) or not (value := value.strip()):
        return None
    if value.isascii() and value.isdecimal():
        digits = value.lstrip("0")
        cap = int(API_MAX_RETRY_AFTER.total_seconds())
        seconds = cap if len(digits) > len(str(cap)) else min(int(digits or 0), cap)
        return finished_at + timedelta(seconds=seconds)
    try:
        date = parsedate_to_datetime(value)
        delta = (date if date.tzinfo else date.replace(tzinfo=UTC)) - finished_at
    except (ValueError, OverflowError):
        return None
    return finished_at + min(delta, API_MAX_RETRY_AFTER) if delta >= timedelta() else None


def _api_failure(run, directory, finished_at):
    process = _object(_receipt(directory, "api.process.json", API_RECEIPT_MAX_BYTES))
    if (process.get("run_id"), process.get("http_status"), process.get("stage"),
            process.get("termination"), process.get("response_too_large")) != (
                run["run_id"], 429, "done", "exited", False):
        return None
    provider, _model = split_provider_model(run["model_requested"])
    invocation = _object(_receipt(directory, "invocation.json", API_RECEIPT_MAX_BYTES))
    if (invocation.get("run_id"), invocation.get("provider")) != (run["run_id"], provider):
        return None
    provider_kind = invocation.get("provider_kind")
    if not isinstance(provider_kind, str):
        return None
    if provider_kind in LOCAL_PROVIDER_KINDS:
        pool = f"local:{provider_kind}"
    elif provider_kind in CLOUD_KINDS_4B:
        pool = f"api:{provider}"
    else:
        return None
    headers = process.get("headers")
    reset = _retry_after(headers.get("retry-after"), finished_at) if isinstance(headers, dict) else None
    return WorkerFailure("rate_limited", pool, reset.isoformat() if reset else None,
                         "retry_after" if reset else None, "http:429")


def classify_worker_failure(run, directory, *, catalog=None):
    """Classify a failed ledger row (mapping or sqlite3.Row) using its Run directory."""
    try:
        if run["state"] != "FAILED":
            return None
        finished_at = datetime.fromisoformat(run["finished_at"])
        if finished_at.tzinfo is None:
            return None
        finished_at = finished_at.astimezone(UTC)
        adapter, reason = run["adapter"], run["state_reason"]
        directory = Path(directory)
        if adapter == "openai-api" and reason == "api_rate_limited":
            return _api_failure(run, directory, finished_at)
        if adapter == "codex-exec" and reason == "cli_reported_error":
            return _codex_proposal_failure(directory)
        if reason not in ("process_failed", "worker_status_not_success"):
            return None
        if adapter == "codex-exec":
            return _codex_failure(directory)
        if adapter != "agy-print":
            return None
        stderr = _receipt(directory, "agy.stderr.txt", AGY_STDERR_MAX_BYTES)
        unknown_minutes = catalog.routing.agy_unknown_cooldown_minutes if catalog is not None else 60
        match = _agy_429(stderr, finished_at, unknown_minutes=unknown_minutes)
        if match is not None:
            evidence, exhausted, reset, source = match
            model = run["model_requested"]
            route = catalog.classify_adapter_id(adapter, model)[3] if catalog is not None else None
            pool = route.quota if route is not None else f"agy:id:{model}"
            return WorkerFailure("quota_exhausted" if exhausted else "rate_limited",
                                 pool, reset.isoformat(), source, evidence)
    except (OSError, ValueError, LedgerError, RecursionError, OverflowError, TypeError, LookupError):
        return None
    return None
