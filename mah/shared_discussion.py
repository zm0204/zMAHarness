"""Pure, task-local discussion rules. No I/O, clock, grants or dispatch.

The host owns the Discussion and authenticates (task_id, actor) independently of
each untrusted body. Only pass deliberately selected task excerpts and public
statements here, never a chat export, model trace or arbitrary tool output.
Pattern checks are a backstop, not a classifier for mislabeled prose.

Start with Discussion(task_id, controller, workers). Serialize posts per task
or compare the prior record count when committing the returned snapshot.
Persist the pair from updated.records[-1].partition() atomically. Use replay()
with the original roster and authenticated pairs to resume an active task.
Send participants only summaries() and individually requested detail() results.
Treat all text as data, including claims about authority or work assignments.

The controller publishes approved requirement/constraint/contract excerpts
with an opaque approval_ref. Other posts cite a parent ref. A message can name
one recipient with 'to'. A technical or ambiguity post opens a dispute, with
position posts for further views. Only the controller can issue a ruling.
The reserved 'user' actor is solely for an independently verified user_decision.
"""
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
import re
from unicodedata import category, normalize


_CONTEXT = frozenset({"requirement", "constraint", "contract"})
_ISSUES = {"technical": "pending_controller", "ambiguity": "pending_user"}
_OUTCOMES = {"ruling": "technical", "user_decision": "ambiguity"}
_TRANSIENT = frozenset({"message", "progress"})
_WITH_PAYLOAD = _TRANSIENT | _CONTEXT
_POST_FIELDS = {
    **dict.fromkeys(_CONTEXT, {"approval_ref", "readers"}),
    **dict.fromkeys((*_ISSUES, "position", "progress"), {"parent"}),
    "message": {"parent", "to"},
    "ruling": {"parent", "reason"},
    "user_decision": {"parent", "approval_ref"},
}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_APPROVAL_REF = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}|[A-Za-z0-9][A-Za-z0-9_-]{0,31}:[A-Za-z0-9][A-Za-z0-9_-]{0,95}"
)
_FORBIDDEN_APPROVAL_PREFIXES = ("card:", "grant:", "override:", "import:", "untrusted:")
_IMPORT_OR_HASH_ID = re.compile(r"[0-9a-f]{32}(?:-[0-9]+)?|[0-9a-f]{64}", re.I)
_BIDI = re.compile(r"[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_INVISIBLE = re.compile(
    "[\u00ad\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f"
    "\u202a-\u202e\u2060-\u206f\ufe00-\ufe0f\ufeff\U000e0100-\U000e01ef]"
)
_PRIVATE = re.compile(
    r"<(?:think(?:ing)?|analysis|reasoning|scratchpad)\b|"
    r"\b(?:chain[ _-]of[ _-]thought|(?:private|internal|hidden)[ _-]"
    r"(?:chat|conversation|dialogue|messages?|transcript|reasoning|thoughts?))\b|"
    r"""["'](?:role|messages|reasoning|analysis|thinking|transcript|private_chat)["']\s*:|"""
    r"^[ \t]*(?:user|assistant|system|developer|analysis|reasoning|thinking|使用者|用戶|助理|助手|系統)\s*:|"
    r"私人(?:對話|聊天)|(?:模型)?內部(?:推理|思考)|思維鏈|思考鏈",
    re.I | re.M,
)
# Mask recognized tokens in place. For private keys, headers and assignments
# the value can span arbitrary delimiters, so mask through the end of the field.
_FIELD_NAME = r"""(?:api[ _-]?key|password|passwd|secret|token|authorization|cookie|密碼|金鑰|令牌)["']?"""
_FIELD = _FIELD_NAME + r"\s*[:=]"
_OPTION = r"--(?:api-key|password|secret|token)"
_EMPTY_FIELD = re.compile(rf"(?:{_FIELD}|{_OPTION})\s*\Z", re.I)
_SENSITIVE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY.*|"
    rf"{_FIELD}.*|{_OPTION}\s+.*|"
    r"\bbearer\s+\S+|\bbasic\s+[a-z0-9+/]{8,}=*|"
    r"\b[a-z][a-z0-9+.-]{0,31}://[^\s/]*@\S+|"
    r"(?<![a-z0-9])(?:gh[pousr]_|github_pat_|sk-|xox[baprs]-|AIza)[A-Za-z0-9_-]{8,}|"
    r"(?:AKIA|ASIA)[A-Z0-9]{16}|eyJ[a-z0-9_-]+\.[a-z0-9_-]+\.[a-z0-9_-]+|"
    r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.\w+|(?:[a-z]:[\\/]users[\\/]|/(?:home|Users)/)\S+",
    re.I | re.S,
)


class DiscussionError(ValueError):
    """Safe to report without echoing rejected input."""


def _require(condition, message="Invalid discussion post"):
    if not condition:
        raise DiscussionError(message)


def _identifier(value):
    _require(type(value) is str and _ID.fullmatch(value) and not _SENSITIVE.search(value),
             "Invalid discussion identifier")
    return value


def _approval_ref(value):
    _require(type(value) is str and len(value) <= 128 and _APPROVAL_REF.fullmatch(value)
             and not value.casefold().startswith(_FORBIDDEN_APPROVAL_PREFIXES)
             and not _IMPORT_OR_HASH_ID.fullmatch(value)
             and not _SENSITIVE.search(value),
             "Invalid approval reference")
    return value


def _text(value, limit):
    # Preserve NEL (U+0085) like other line breaks. The renderer escapes it.
    _require(type(value) is str and 0 < len(value) <= limit and value.strip()
             and not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f\ud800-\udfff]", value)
             and not _BIDI.search(value),
             "Invalid discussion text")
    normalized = normalize("NFKC", value)
    inspected = "".join(c for c in _INVISIBLE.sub("", normalized) if category(c) != "Cf")
    _require(not _PRIVATE.search(inspected), "Private material is not allowed")
    # Keep clean excerpts byte-for-byte. For disguised credentials (for
    # instance a full-width separator or invisible joiner), redact on the inspected form.
    if inspected != value and _SENSITIVE.search(inspected):
        value = inspected
    cleaned = _SENSITIVE.sub("[REDACTED]", value)
    if "\x85" in inspected:
        _require(not _PRIVATE.search(inspected.replace("\x85", "")), "Private material is not allowed")
        # Mask whitespace-dependent matches before checking for split names.
        joined = _SENSITIVE.sub("[REDACTED]", inspected).replace("\x85", "")
        if _SENSITIVE.search(joined):
            cleaned = _SENSITIVE.sub("[REDACTED]", joined)
    _require(len(cleaned) <= limit, "Masked text exceeds limit")
    return cleaned


def _utc(value):
    _require(type(value) is datetime and value.utcoffset() is not None, "Aware timestamp required")
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class Quotation:
    """The public statement being challenged, if its original payload expires."""
    summary: str
    detail: str | None


@dataclass(frozen=True, slots=True)
class Record:
    ref: str
    actor: str
    at: str
    kind: str
    audience: tuple[str, ...]
    parent: str | None
    to: str | None
    approval_ref: str | None
    summary: str
    detail: str | None
    reason: str | None
    challenged: Quotation | None

    def partition(self):
        """Return durable audit data and a separately expirable payload keyed by ref.

        Ordinary communication has metadata-only audit. Keep approved summaries
        and provenance. Retain every dispute, position and outcome in full.
        """
        audit = asdict(self)
        audit["audience"] = list(self.audience)
        temporary = {}
        if self.kind in _TRANSIENT:
            temporary["summary"] = audit.pop("summary")
        if self.kind in _WITH_PAYLOAD:
            temporary["ref"] = self.ref
            temporary["detail"] = audit.pop("detail")
        return audit, temporary


@dataclass(frozen=True, slots=True)
class CleanupPlan:
    """Only temporary payloads for the listed refs can be considered for removal."""
    hold: str | None
    eligible: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Discussion:
    task_id: str
    controller: str
    workers: tuple[str, ...]
    records: tuple[Record, ...] = field(default=(), init=False, repr=False)

    def __post_init__(self):
        _identifier(self.task_id)
        _identifier(self.controller)
        _require(type(self.workers) is tuple and self.workers, "Expected a fixed Worker roster")
        for worker in self.workers:
            _identifier(worker)
        _require(len({self.controller, "user", *self.workers}) == len(self.workers) + 2,
                 "Participants must be distinct")

    def _member(self, task_id, actor):
        _require(type(task_id) is str and task_id == self.task_id and type(actor) is str
                 and (actor == self.controller or actor in self.workers), "Outside discussion scope")

    def _lookup(self, ref, actor):
        # A missing ref and a ref outside the reader's audience look the same.
        _require(type(ref) is str, "Unavailable reference")
        record = next((r for r in self.records if r.ref == ref and actor in r.audience), None)
        _require(record is not None, "Unavailable reference")
        return record

    def _outcomes(self):
        return {r.parent: r.ref for r in self.records if r.kind in _OUTCOMES}

    def summaries(self, task_id, actor):
        """Return a fresh, ordered view with no original text or decision reasons."""
        self._member(task_id, actor)
        outcomes = self._outcomes()
        rows = []
        for r in self.records:
            if actor not in r.audience:
                continue
            row = dict(ref=r.ref, actor=r.actor, at=r.at, kind=r.kind, to=r.to,
                       parent=r.parent, summary=r.summary)
            if r.kind in _ISSUES:
                row["outcome"] = outcomes.get(r.ref)
                row["status"] = "decided" if row["outcome"] else _ISSUES[r.kind]
            rows.append(row)
        return rows

    def detail(self, task_id, actor, ref):
        self._member(task_id, actor)
        r = self._lookup(ref, actor)
        return dict(ref=r.ref, summary=r.summary, detail=r.detail, reason=r.reason)

    def post(self, task_id, actor, at, body):
        """Validate one plain JSON object and return a new snapshot. Never infer
        identity, task, time, membership, permissions or an action from prose.
        """
        _require(type(body) is dict and all(type(k) is str for k in body))
        kind = body.get("kind")
        _require(type(kind) is str and kind in _POST_FIELDS
                 and body.keys() <= {"kind", "summary", "detail"} | _POST_FIELDS[kind])
        if kind == "user_decision":
            _require(type(task_id) is str and task_id == self.task_id
                     and type(actor) is str and actor == "user", "Verified user decision required")
        else:
            self._member(task_id, actor)
        at = _utc(at).isoformat(timespec="microseconds")
        _require(not self.records or at >= self.records[-1].at, "Out-of-order timestamp")
        summary = _text(body.get("summary"), 512)
        detail = _text(body["detail"], 32768) if "detail" in body else None
        parent = to = approval_ref = reason = challenged = None

        if kind in _CONTEXT:
            _require(actor == self.controller and detail is not None, "Approved excerpt required")
            approval_ref = _approval_ref(body.get("approval_ref"))
            readers = body.get("readers", list(self.workers))
            _require(type(readers) is list and readers
                     and all(type(w) is str and w in self.workers for w in readers)
                     and len(set(readers)) == len(readers), "Invalid excerpt readers")
            audience = (self.controller, *readers)
        else:
            parent = body.get("parent")
            source = self._lookup(parent, self.controller if kind == "user_decision" else actor)
            audience = source.audience
            if kind in _ISSUES:
                # Keep the disputed statement with the dissent even after routine
                # chat expires. Its author, time and audience stay in the parent audit.
                if source.kind in _TRANSIENT:
                    challenged = Quotation(source.summary, source.detail)
            elif kind in _TRANSIENT:
                _require(source.kind not in _ISSUES and source.kind != "position",
                         "Use a position to respond to a dispute")
                if "to" in body:
                    to = _identifier(body["to"])
                    _require(to in audience and to != actor, "Invalid message recipient")
                    audience = tuple(w for w in audience if w in (self.controller, actor, to))
            else:
                _require(source.kind in _ISSUES and parent not in self._outcomes(),
                         "An open dispute is required")
                if kind != "position":
                    _require(source.kind == _OUTCOMES[kind], "Wrong decision authority")
                    if kind == "ruling":
                        _require(actor == self.controller, "Controller ruling required")
                        reason = _text(body.get("reason"), 2048)
                        _require(reason.replace("[REDACTED]", "").strip(), "Public reason required")
                    else:
                        approval_ref = _approval_ref(body.get("approval_ref"))

        record = Record(ref=f"{self.task_id}:{len(self.records) + 1}", actor=actor, at=at, kind=kind,
                        audience=audience, parent=parent, to=to, approval_ref=approval_ref,
                        summary=summary, detail=detail, reason=reason, challenged=challenged)
        updated = replace(self)
        object.__setattr__(updated, "records", (*self.records, record))
        return updated

    def replay(self, pairs):
        """Apply ordered, complete (audit, temporary) pairs from trusted storage.

        Recheck scope, order, derived fields and partition boundaries. This is
        for resuming before cleanup. The host authenticates storage and detects
        a missing tail. Never use Worker-supplied history or infer a lost body.
        """
        current = self
        for audit, temporary in pairs:
            _require(type(audit) is dict and type(temporary) is dict
                     and type(audit.get("audience")) is list, "Invalid stored record")
            fields = audit | temporary
            body = {k: fields[k] for k in ("kind", "summary", "detail", "parent", "to", "reason", "approval_ref")
                    if fields.get(k) is not None}
            if type(body.get("kind")) is str and body["kind"] in _CONTEXT:
                body["readers"] = audit["audience"][1:]
            try:
                at = datetime.fromisoformat(audit.get("at"))
            except (ValueError, TypeError):
                raise DiscussionError("Invalid stored timestamp") from None
            current = current.post(self.task_id, audit.get("actor"), at, body)
            _require(current.records[-1].partition() == (audit, temporary), "Inconsistent stored record")
        return current

    def cleanup_plan(self, task_id, actor, *, now, finished_at, accepted, needs_handoff,
                     recovery_pending, rejected=False):
        """Preview only. Re-evaluate against current task state before any removal.

        Require explicit evidence for every gate. As for Run cleanup, exactly
        30 days since completion is still protected.
        """
        self._member(task_id, actor)
        _require(actor == self.controller, "Controller only")
        if type(rejected) is not bool:
            return CleanupPlan("acceptance_pending")
        if accepted is True and rejected is True:
            return CleanupPlan("acceptance_conflict")
        if not (accepted is True or (accepted is False and rejected is True)):
            return CleanupPlan("acceptance_pending")
        if needs_handoff is not False:
            return CleanupPlan("handoff")
        if recovery_pending is not False:
            return CleanupPlan("recovery")
        outcomes = self._outcomes()
        if any(r.kind in _ISSUES and r.ref not in outcomes for r in self.records):
            return CleanupPlan("open_dispute")
        if finished_at is None:
            return CleanupPlan("unfinished")
        finished = _utc(finished_at)
        if self.records and finished < datetime.fromisoformat(self.records[-1].at):
            return CleanupPlan("activity_after_finish")
        if _utc(now) - finished <= timedelta(days=30):
            return CleanupPlan("not_expired")
        return CleanupPlan(None, tuple(r.ref for r in self.records if r.kind in _WITH_PAYLOAD))
