"""Portable, summary-only controller handoffs. All inputs are plain JSON values.

build_handoff_packet returns (canonical UTF-8 bytes, SHA-256 hex). Persist the
digest separately in a trusted journal. Never take the expected digest from
the same untrusted transport as the bytes. Array order is significant.

Use public aliases, exact repository-relative file names and short, curated
summaries. The allowlist and leak checks reject suspect material, but cannot
establish that arbitrary prose has been cleared for sharing. Never pass raw
logs, conversations, environment data or provider responses to this API.

Times are UTC Unix seconds except metrics ending in _ms. Money is integer
millionths of USD. Null means unknown, [] means known empty. All keys are
required. Each worker's evidence is an index of external receipt hashes.
A meter receipt attests the reported counters, a separate cost receipt
attests the amount (including an explicitly measured zero).
"""
from hashlib import sha256
import json
import re
import unicodedata


class HandoffError(ValueError):
    """Invalid handoff data. Messages must never quote input values."""


MAX_BYTES = 1_048_576
MAX_ITEMS = 256
RUN_STATES = frozenset({
    "RESERVED", "PREPARED", "LAUNCHING", "RUNNING", "COLLECTING",
    "SUBMISSION_UNKNOWN", "TIMED_OUT", "DELIVERED", "SUCCEEDED",
    "FAILED", "FAILED_PRE_SUBMIT", "CANCELLED", "ABANDONED",
})
DELIVERY_STATES = frozenset({
    "none", "pending", "blocked", "ready", "verified", "accepted",
    "integrated", "rejected", "stale", "discarded", "invalid",
})
GRANT_STATES = frozenset({"ACTIVE", "EXPIRED", "CLOSED", "REVOKED", "SUPERSEDED", "EXHAUSTED"})
IDENTITY = ("participant", "run_id", "model", "grant_id", "template")
OBSERVATION = (*IDENTITY, "run", "process", "delivery", "delivery_id", "changed_files", "metrics", "evidence")
GRANT_FIELDS = ("grant_id", "scope", "status", "used_dispatches", "remaining_micros")
EVIDENCE = ("exit_sha256", "receipt_sha256", "verification_sha256", "decision_sha256",
            "apply_sha256", "result_sha256", "tests_sha256", "meter_sha256", "cost_sha256")
METRICS = ("wait_ms", "execution_ms", "input_tokens", "output_tokens", "cost_micros")
OPTIONAL_METRICS = ("cached_tokens", "cache_hits")

# All open strings, including aliases and file components, pass this filter.
# Scan compatibility-normalized text too. Reject encoded/opaque blobs rather
# than trying to redact a string and accidentally changing the signed scope.
_SENSITIVE = re.compile(
    r"bearer|authorization|cookie|password|passwd|secret|credential|accesskey|apikey|"
    r"privatekey|sshkey|token|clientkey|sessionid|authkey|passphrase|"
    r"chainofthought|(?:internal|hidden|private|model)(?:reason|thought)|scratchpad|"
    r"privatechat|privatedialog|privateconversation|transcript|chatlog|chathistory|"
    r"systemprompt|rawprompt|assistantmessage|user(?:said|says)|assistant(?:said|replied)|"
    r"私[人密]?[對对][話话]|私聊|[對对][話话](?:全文|[紀記记][錄录])|聊天[紀記记][錄录]|思維鏈|思维链|"
    r"內部推理|内部推理|模型推理|密碼|密码|憑證|凭证|金鑰|密钥|令牌|權杖"
)
_MARKER = re.compile(
    r"\b(?:basic|pwd|auth)\s+\S|"
    r"(?<![a-z0-9])(?:sk[-_]|gh[pousr]_|github_pat_|xox[baprsce]-|xapp-|ya29\.|eyJ[\w-]+\.|"
    r"AKIA|ASIA|AIza|glpat-|npm_|pypi-|hf_|SG\.)[a-z0-9_-]{3,}",
    re.IGNORECASE,
)
_ALIAS = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
_SCOPED_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}")
_MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,127}")
# Provider:model and org/model:tag are valid. Absolute paths and URI
# schemes with an opaque payload must not pass as provider labels.
_URI = re.compile(r"(?:file|https?|ftp|sftp|ssh|git|s3|gs|data|urn|mailto|tel|javascript|blob|about):", re.I)
_COMPONENT = re.compile(r"[\w.-]+")
_OPAQUE = re.compile(r"[a-zA-Z0-9]{28,}")
_PRIVATE_FILE_STEMS = frozenset({
    "secret", "secrets", "credential", "credentials", "password", "passwd",
    "apikey", "api_key", "access_token", "private_key",
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
})
_PRIVATE_FILE_SUFFIXES = frozenset({".pem", ".key", ".p12", ".pfx", ".kdbx"})
_FILE_OPAQUE = re.compile(r"(?=.*[0-9])(?=.*[a-zA-Z])[a-zA-Z0-9]{28,}|[0-9a-f]{32,}", re.I)


def require(ok, message):
    if not ok:
        raise HandoffError(message)


def fields(record, names):
    require(type(record) is dict and all(type(k) is str for k in record)
            and record.keys() == set(names), "Unexpected or missing fields")


def uint(value):
    # bool, integral floats and NaN are never counters or epochs.
    return type(value) is int and 0 <= value <= 2**53 - 1


def digest(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def _clean(value, *, alias=False):
    normalized = unicodedata.normalize("NFKC", value)
    folded = normalized.casefold()
    compact = re.sub(r"[\W_]", "", folded)
    if _SENSITIVE.search(compact) or _MARKER.search(normalized):
        return False
    # Ledger identifiers often have a UUID suffix.
    visible = re.sub(r"(?:^|[-:])[0-9a-f]{32}$", "", value) if alias else normalized
    return not _OPAQUE.search(visible)


def identifier(value):
    return type(value) is str and bool(_ALIAS.fullmatch(value)) and _clean(value, alias=True)


def scoped_identifier(value):
    if (type(value) is not str or not _SCOPED_ID.fullmatch(value)
            or value.endswith(":") or "::" in value or ".." in value):
        return False
    return _clean(value, alias=True)


def model_identifier(value):
    if (type(value) is not str or not _MODEL_ID.fullmatch(value)
            or value.endswith(("/", ":")) or ":/" in value or "//" in value or ".." in value
            or _URI.match(value)):
        return False
    return _clean(value, alias=True)


def _summary(value):
    if type(value) is not str or not 0 < len(value) <= 320 or value != value.strip():
        return False
    # Single-line prose only. No separators for paths, markup, URIs, encoded
    # strings or assignments. File names have a separate, stricter grammar.
    normalized = unicodedata.normalize("NFKC", value)
    return (value.isprintable() and all(c.isalnum() or c in " .,_-;!?()'、。—" for c in normalized)
            and any(c.isalnum() for c in normalized) and _clean(value))


def _file(value):
    if type(value) is not str or len(value) > 240 or value != unicodedata.normalize("NFKC", value):
        return False
    if _MARKER.search(value):
        return False
    parts = value.split("/")
    for p in parts:
        if not _COMPONENT.fullmatch(p) or p in (".", "..") or p.endswith("."):
            return False
        low = p.casefold()
        stem = low.split(".", 1)[0]
        if (low in {".git", ".ssh", ".aws", ".config", ".netrc", ".claude", ".codex", ".gemini", ".gnupg"}
                or low.startswith(".env") or stem in _PRIVATE_FILE_STEMS or _FILE_OPAQUE.search(p)):
            return False
    _, dot, ext = parts[-1].rpartition(".")
    if dot and ("." + ext.casefold()) in _PRIVATE_FILE_SUFFIXES:
        return False
    return True


def sequence(items, *, nonempty=False):
    require(type(items) is list and len(items) <= MAX_ITEMS and (items or not nonempty),
            "Expected a bounded list")


def _list(items, check, *, nonempty=False):
    sequence(items, nonempty=nonempty)
    require(all(check(item) for item in items) and len(set(items)) == len(items),
            "Invalid, sensitive or repeated list entry")


def _choice(value, choices):
    return value is None or type(value) is str and value in choices


def validate_grant(grant, *, live=False):
    fields(grant, (*GRANT_FIELDS, "observed_at") if live else GRANT_FIELDS)
    require(identifier(grant["grant_id"]) and _choice(grant["status"], GRANT_STATES),
            "Invalid grant identity or status")
    scope = grant["scope"]
    fields(scope, ("participants", "models", "files", "recipients", "tools",
                   "expires_at", "max_dispatches", "budget_micros"))
    _list(scope["participants"], identifier, nonempty=True)
    _list(scope["models"], model_identifier, nonempty=True)
    _list(scope["recipients"], scoped_identifier)
    _list(scope["tools"], identifier)
    _list(scope["files"], _file)
    for key in ("expires_at", "max_dispatches", "budget_micros"):
        require(scope[key] is None or uint(scope[key]), "Invalid grant limit")
    for key in ("used_dispatches", "remaining_micros"):
        require(grant[key] is None or uint(grant[key]), "Invalid grant balance")


def validate_worker(worker, *, live=False):
    extra = ("observed_at", "integrity") if live else ("assignment", "tests", "failure")
    fields(worker, (*OBSERVATION, *extra))
    require(all(model_identifier(worker[k]) if k == "model" else identifier(worker[k]) for k in IDENTITY)
            and worker["template"] in {"review", "second-opinion", "research", "delegate-implement"},
            "Invalid worker identity")
    require(_choice(worker["run"], RUN_STATES)
            and _choice(worker["process"], {"alive", "exited", "not_started"})
            and _choice(worker["delivery"], DELIVERY_STATES)
            and (worker["delivery_id"] is None or identifier(worker["delivery_id"])),
            "Invalid worker state")
    if worker["changed_files"] is not None:
        _list(worker["changed_files"], _file)
    evidence = worker["evidence"]
    fields(evidence, EVIDENCE)
    require(all(v is None or digest(v) for v in evidence.values()), "Invalid evidence reference")
    if not live:
        require(_summary(worker["assignment"]), "Invalid assignment")
        for name in ("tests", "failure"):
            require(worker[name] is None or _summary(worker[name]), "Invalid worker summary")
    metrics = worker["metrics"]
    require(type(metrics) is dict and all(type(k) is str for k in metrics)
            and set(METRICS) <= metrics.keys() <= set(METRICS) | set(OPTIONAL_METRICS),
            "Unexpected or missing fields")
    for name, value in metrics.items():
        if value is not None:
            require(uint(value), "Invalid measurement")
            proof = "cost_sha256" if name == "cost_micros" else "meter_sha256"
            require(evidence[proof] is not None, "Measurement requires evidence")
    if metrics.get("input_tokens") is not None and metrics.get("cached_tokens") is not None:
        require(metrics["cached_tokens"] <= metrics["input_tokens"], "Invalid measurement")


def _team_packet(packet):
    # Team grants authorize future rounds. Pin the parent and a growing
    # prefix of charged Runs, never a fictitious Run for an idle Worker.
    fields(packet, ("schema_version", "task_id", "operation_id", "handoff_epoch",
                    "previous_packet_sha256", "from_controller", "to_controller", "created_at",
                    "card_sha256", "grant_sha256", "runs", "discussion_seq", "discussion_sha256",
                    "controller_files", "confirmation_sha256", "report_sha256", "verification_sha256"))
    require(all(digest(packet[k]) for k in ("card_sha256", "grant_sha256", "discussion_sha256"))
            and uint(packet["discussion_seq"]), "Invalid team binding")
    for key in ("confirmation_sha256", "report_sha256", "verification_sha256"):
        require(packet[key] is None or digest(packet[key]), "Invalid team evidence")
    files = packet["controller_files"]
    require(files is None or (type(files) is dict and 0 < len(files) <= MAX_ITEMS
                              and all(_file(p) and digest(v) for p, v in files.items())),
            "Invalid controller checkpoint")
    require((packet["report_sha256"] is None or packet["verification_sha256"] is not None)
            and (packet["verification_sha256"] is None or files is None), "Invalid team report binding")
    sequence(packet["runs"])
    require(files is not None or packet["runs"], "Missing team checkpoint")
    seen = set()
    for row in packet["runs"]:
        fields(row, ("run_id", "card_sha256", "state", "receipt_sha256"))
        require(identifier(row["run_id"]) and row["run_id"] not in seen and digest(row["card_sha256"])
                and (row["receipt_sha256"] is None or digest(row["receipt_sha256"]))
                and row["state"] in ("RUNNING", "COLLECTING", "DELIVERED", "SUCCEEDED", "FAILED"),
                "Invalid team Run")
        seen.add(row["run_id"])


def _validate(packet):
    require(type(packet) is dict and type(packet.get("schema_version")) is int
            and packet["schema_version"] in (1, 2, 3), "Unsupported packet version")
    require(all(identifier(packet.get(k)) for k in ("task_id", "from_controller", "to_controller"))
            and scoped_identifier(packet.get("operation_id"))
            and packet["from_controller"] != packet["to_controller"], "Invalid handoff identity")
    epoch, previous = packet.get("handoff_epoch"), packet.get("previous_packet_sha256")
    require(uint(epoch) and epoch > 0 and (previous is None if epoch == 1 else digest(previous)),
            "Invalid handoff predecessor")
    require(uint(packet.get("created_at")), "Invalid handoff time")
    if packet["schema_version"] == 3:
        return _team_packet(packet)
    extra = ("worker_check_id", "controller_changes") if packet["schema_version"] == 2 else ()
    fields(packet, ("schema_version", "task_id", "operation_id", "handoff_epoch",
                    "previous_packet_sha256", "from_controller", "to_controller", "created_at",
                    "goal", "constraints", "acceptance", "baseline_sha256", "grants", "workers",
                    "decisions", "open_objections", "next_steps", *extra))
    if extra:
        check = packet["worker_check_id"]
        require(check is None or type(check) is str and re.fullmatch("[a-f0-9]{32}", check),
                "Invalid Worker check")
        changes = packet["controller_changes"]
        require(changes is None or type(changes) is dict and len(changes) <= MAX_ITEMS
                and all(_file(p) and digest(value) for p, value in changes.items()),
                "Invalid controller file summary")
    require(digest(packet["baseline_sha256"]) and _summary(packet["goal"]),
            "Invalid task or baseline")
    for key in ("constraints", "acceptance", "next_steps"):
        _list(packet[key], _summary, nonempty=key != "constraints")
    for key in ("decisions", "open_objections"):
        if packet[key] is not None:
            _list(packet[key], _summary)

    sequence(packet["grants"], nonempty=True)
    grants = {}
    for grant in packet["grants"]:
        validate_grant(grant)
        key = grant["grant_id"]
        require(key not in grants, "Duplicate grant")
        grants[key] = grant["scope"]
    workers = packet["workers"]
    sequence(workers, nonempty=True)
    for worker in workers:
        validate_worker(worker)
        scope = grants.get(worker["grant_id"])
        require(scope and worker["participant"] in scope["participants"]
                and worker["model"] in scope["models"], "Worker outside grant")
    for key in ("participant", "run_id", "delivery_id"):
        values = [w[key] for w in workers if w[key] is not None]
        require(len(set(values)) == len(values), "Ambiguous worker binding")
    require({w["grant_id"] for w in workers} == grants.keys(), "Unbound grant")


def build_handoff_packet(record: dict) -> tuple[bytes, str]:
    """Validate the closed schema and return deterministic bytes and a detached anchor."""
    _validate(record)
    raw = json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                     allow_nan=False).encode("utf-8")
    require(len(raw) <= MAX_BYTES, "Packet too large")
    return raw, sha256(raw).hexdigest()


def verify_handoff_packet(raw: bytes, *, expected_sha256: str) -> dict:
    """Revalidate at ingress. Re-encoding also rejects duplicate keys and alternate wire forms."""
    require(type(raw) is bytes and len(raw) <= MAX_BYTES and digest(expected_sha256)
            and sha256(raw).hexdigest() == expected_sha256, "Packet anchor mismatch")
    try:
        record = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise HandoffError("Invalid packet JSON") from None
    canonical, _ = build_handoff_packet(record)
    require(raw == canonical, "Non-canonical packet")
    return record
