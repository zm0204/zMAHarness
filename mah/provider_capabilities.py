"""Offline provider policy and task accounting. No probing, routing or dispatch.

The host supplies current observations and the results of independent tests.
Keep the digest returned by issue_receipt in a trusted store separate from the
receipt. A digest inside an untrusted document cannot establish its origin.
All datetimes are aware, durations are milliseconds and costs are micro-USD.
"""
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import re
from typing import Iterable


# Public and internal content still require explicit per-recipient approval.
_DATA_CLASSES = {
    "subscription_cli": frozenset({"public", "internal"}),
    "paid_api": frozenset({"public", "internal"}),
    "local_model": frozenset({"public", "internal", "restricted"}),
}
_WARNINGS = {
    "subscription_cli": "consumes_subscription_quota",
    "paid_api": "metered_api_charges",
    "local_model": "local_resource_usage",
}
_MODES = ("verified_readonly", "verified_restricted_write", "verified_isolated_test")


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _utc(value):
    if type(value) is not datetime or value.utcoffset() is None:
        raise ValueError("expected an aware datetime")
    return value.astimezone(UTC)


def _flag(value):
    if value is not None and type(value) is not bool:
        raise ValueError("expected a boolean or unknown")


def _name(value):
    if type(value) is not str or not value.strip() or value != value.strip():
        raise ValueError("expected a non-empty identifier")


@dataclass(frozen=True, slots=True, kw_only=True)
class Target:
    """Use a stable recipient identity including endpoint, account and model.

    Supply SHA-256 fingerprints for the executable (or API client) and the
    environment, including sandbox policy. Missing observations fail closed.
    Authentication for a local model means readiness.
    """

    kind: str
    recipient: str
    version: str | None = None
    executable_sha256: str | None = None
    environment_sha256: str | None = None
    installed: bool | None = None
    authenticated: bool | None = None
    enabled: bool | None = False
    host_write_scope: bool | None = None
    provider_write_scope: bool | None = None
    host_credential_isolation: bool | None = None
    provider_credential_isolation: bool | None = None

    def __post_init__(self):
        _name(self.recipient)
        if type(self.kind) is not str or self.kind not in _DATA_CLASSES:
            raise ValueError("unsupported recipient kind")
        for name in _REQUIREMENTS:
            _flag(getattr(self, name))


_REQUIREMENTS = (
    "installed", "authenticated", "enabled", "host_write_scope", "provider_write_scope",
    "host_credential_isolation", "provider_credential_isolation",
)


def _limitations(target):
    reasons = []
    for name in _REQUIREMENTS:
        value = getattr(target, name)
        if value is not True:
            reasons.append(name + ("_unknown" if value is None else "_failed"))
    if type(target.version) is not str or not target.version.strip():
        reasons.append("version_unknown")
    for name in ("executable_sha256", "environment_sha256"):
        value = getattr(target, name)
        if type(value) is not str or not re.fullmatch("[a-f0-9]{64}", value):
            reasons.append(name + "_unknown")
    return reasons


@dataclass(frozen=True, slots=True, kw_only=True)
class Probes:
    """Only an explicit pass counts. Each stronger mode also needs the earlier passes."""

    readonly: bool | None = None
    restricted_write: bool | None = None
    isolated_test: bool | None = None

    def __post_init__(self):
        for field in fields(self):
            _flag(getattr(self, field.name))


@dataclass(frozen=True, slots=True)
class CapabilityReceipt:
    canonical_json: bytes
    sha256: str


def issue_receipt(target: Target, probes: Probes, *, now: datetime, ttl: timedelta) -> CapabilityReceipt:
    """Seal probe results for an enabled target with enforceable boundaries."""
    if type(target) is not Target or type(probes) is not Probes or _limitations(target):
        raise ValueError("target or probe evidence unavailable")
    if type(ttl) is not timedelta or ttl <= timedelta():
        raise ValueError("expected a positive validity interval")
    issued = _utc(now)
    # No free text, commands, profile names, paths or raw probe output enter the receipt.
    identity = [target.kind, target.recipient, target.version, target.executable_sha256,
                target.environment_sha256]
    raw = _canonical({
        "schema": "provider-capability-v1",
        "kind": target.kind,
        "target_sha256": sha256(_canonical(identity)).hexdigest(),
        "issued_at": issued.isoformat(timespec="microseconds"),
        "expires_at": (issued + ttl).isoformat(timespec="microseconds"),
        "probes": {field.name: getattr(probes, field.name) for field in fields(Probes)},
    })
    return CapabilityReceipt(raw, sha256(raw).hexdigest())


def _verify(target, receipt, trusted_sha256, now):
    if receipt is None:
        return None, "receipt_missing"
    if (type(receipt) is not CapabilityReceipt or type(receipt.canonical_json) is not bytes
            or type(receipt.sha256) is not str or type(trusted_sha256) is not str
            or receipt.sha256 != trusted_sha256
            or sha256(receipt.canonical_json).hexdigest() != trusted_sha256):
        return None, "receipt_untrusted"
    try:
        body = json.loads(receipt.canonical_json)
        issued = _utc(datetime.fromisoformat(body["issued_at"]))
        expires = _utc(datetime.fromisoformat(body["expires_at"]))
        probes = Probes(**body["probes"])
        # Reconstruct the entire allowed schema, including the live target binding.
        expected = issue_receipt(target, probes, now=issued, ttl=expires - issued)
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
        return None, "receipt_invalid"
    if expected != receipt:
        return None, "receipt_or_target_changed"
    if now < issued:
        return None, "receipt_not_yet_valid"
    if now >= expires:
        return None, "receipt_expired"
    return probes, None


def assess_capabilities(target: Target, *, now: datetime, receipt: CapabilityReceipt | None = None,
                        trusted_sha256: str | None = None) -> dict:
    """Re-evaluate at every use. Never promote a missing or failed prerequisite."""
    now = _utc(now)
    reasons = _limitations(target)
    probes = None
    if not reasons:
        probes, error = _verify(target, receipt, trusted_sha256, now)
        if error:
            reasons.append(error)
    status = dict(installed=target.installed, authenticated=target.authenticated, enabled=target.enabled,
                  receipt_valid=probes is not None, limitations=reasons)
    passed = probes is not None
    for mode in _MODES:
        name = mode.removeprefix("verified_")
        if probes is not None:
            result = getattr(probes, name)
            if result is not True:
                reasons.append(name + ("_unknown" if result is None else "_failed"))
                passed = False
        status[mode] = passed
    status["proposal_only"] = not status["verified_readonly"]
    return status


@dataclass(frozen=True, slots=True, kw_only=True)
class RecipientApproval:
    kind: str
    recipient: str
    data_classes: frozenset[str]
    accept_api_charges: bool = False

    def __post_init__(self):
        _name(self.recipient)
        if (type(self.kind) is not str or self.kind not in _DATA_CLASSES
                or type(self.data_classes) is not frozenset
                or any(type(item) is not str for item in self.data_classes)
                or not self.data_classes <= _DATA_CLASSES[self.kind]
                or type(self.accept_api_charges) is not bool):
            raise ValueError("invalid recipient approval")


def authorize(target: Target, *, mode: str, data_class: str, approval: RecipientApproval | None,
              now: datetime, receipt: CapabilityReceipt | None = None,
              trusted_sha256: str | None = None) -> dict:
    """Check one exact request. A proposal grants no access to a provider or tools."""
    status = assess_capabilities(target, now=now, receipt=receipt, trusted_sha256=trusted_sha256)
    reasons = []
    if type(mode) is not str or mode not in _MODES or not status[mode]:
        reasons.append("mode_not_verified")
    if (type(approval) is not RecipientApproval or approval.kind != target.kind
            or approval.recipient != target.recipient):
        reasons.append("recipient_not_approved")
    else:
        if (type(data_class) is not str or data_class not in _DATA_CLASSES[target.kind]
                or data_class not in approval.data_classes):
            reasons.append("data_class_not_approved")
        if target.kind == "paid_api" and not approval.accept_api_charges:
            reasons.append("api_charges_not_approved")
    return dict(allowed=not reasons, mode="proposal_only" if reasons else mode,
                reasons=reasons, warnings=[_WARNINGS[target.kind]], capabilities=status)


def measure_durations(*, queued_at: datetime | None = None, started_at: datetime | None = None,
                      finished_at: datetime | None = None) -> dict:
    """Return whole milliseconds for Usage, preserving missing endpoints independently."""
    queued, started, finished = (
        None if t is None else _utc(t) for t in (queued_at, started_at, finished_at)
    )
    observed = [t for t in (queued, started, finished) if t is not None]
    if observed != sorted(observed):
        raise ValueError("out-of-order observations")

    def elapsed(start, end):
        if start is None or end is None:
            return None
        return (end - start) // timedelta(milliseconds=1)

    return dict(wait_ms=elapsed(queued, started), run_ms=elapsed(started, finished))


@dataclass(frozen=True, slots=True, kw_only=True)
class Participant:
    participant_id: str
    role: str
    quota_pool: str | None = None

    def __post_init__(self):
        _name(self.participant_id)
        if type(self.role) is not str or self.role not in ("controller", "worker"):
            raise ValueError("invalid participant role")
        if self.quota_pool is not None:
            _name(self.quota_pool)


def _count(value):
    if type(value) is not int or value < 0:
        raise ValueError("expected a non-negative integer")


@dataclass(frozen=True, slots=True, kw_only=True)
class Usage:
    """One incremental observation. Use a new event ID for each attempt.

    cached_tokens is the cached portion of input_tokens. An actual zero
    requires affirmative billing evidence, including for local models.
    """

    event_id: str
    participant_id: str
    wait_ms: int | None = None
    run_ms: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    cache_hits: int | None = None
    estimated_cost_microusd: int | None = None
    actual_cost_microusd: int | None = None
    zero_cost_confirmed: bool = False

    def __post_init__(self):
        _name(self.participant_id)
        _name(self.event_id)
        for name in _METRICS:
            value = getattr(self, name)
            if value is not None:
                _count(value)
        if (self.input_tokens is not None and self.cached_tokens is not None
                and self.cached_tokens > self.input_tokens):
            raise ValueError("cached tokens exceed input")
        if self.zero_cost_confirmed is not (self.actual_cost_microusd == 0):
            raise ValueError("a zero charge needs explicit confirmation")


_USAGE_FIELDS = ("input_tokens", "output_tokens", "cached_tokens", "cache_hits")
_METRICS = ("wait_ms", "run_ms", *_USAGE_FIELDS, "estimated_cost_microusd", "actual_cost_microusd")


def _totals(rows):
    result = {}
    for name in _METRICS:
        known = [value for row in rows if (value := getattr(row, name, None)) is not None]
        result[name] = dict(known_lower_bound=sum(known) if known else None,
                            unknown_count=len(rows) - len(known))
    return result


def _budget(rows, totals, limit, warning_percent):
    _count(limit)
    _count(warning_percent)
    if not 1 <= warning_percent <= 100:
        raise ValueError("invalid budget warning threshold")
    warnings = []
    missing_usage = any(totals[key]["unknown_count"] for key in _USAGE_FIELDS)
    if missing_usage:
        warnings.append("usage_unknown")
    actual = totals["actual_cost_microusd"]
    missing_cost = actual["unknown_count"] > 0
    if missing_cost:
        warnings.append("cost_unknown")
    spent = actual["known_lower_bound"]
    exhausted = limit == 0 or (spent is not None and spent >= limit)
    if exhausted:
        warnings.append("over_budget" if spent is not None and spent > limit else "at_limit")
    elif spent is not None and spent * 100 >= limit * warning_percent:
        warnings.append("near_limit")
    # Estimates can warn about pending charges. They can never clear a hard cap.
    if missing_cost and not exhausted:
        projected = [r.actual_cost_microusd if r.actual_cost_microusd is not None
                     else r.estimated_cost_microusd for r in rows if r is not None]
        known = [value for value in projected if value is not None]
        forecast = sum(known) if known else None
        if forecast is not None and forecast * 100 >= limit * warning_percent:
            warnings.append("forecast_at_limit" if forecast >= limit else "forecast_near_limit")
    return dict(limit_microusd=limit, warnings=warnings,
                blocked=exhausted or missing_usage or missing_cost)


def summarize_usage(participants: Iterable[Participant], events: Iterable[Usage], *,
                    task_wait_ms: int | None = None, task_run_ms: int | None = None,
                    budget_microusd: int | None = None, warning_percent: int = 80) -> dict:
    """Aggregate one task against its trusted roster, including silent participants.

    Overall wait/run measurements are wall times supplied by the host. Totals
    are cumulative participant time and can overlap. An unobserved participant
    contributes one unknown to every metric. Represent unobserved attempts by
    Usage rows with just the IDs. Never add pool totals to task totals again.
    """
    for duration in (task_wait_ms, task_run_ms):
        if duration is not None:
            _count(duration)
    roster = {}
    for person in participants:
        if type(person) is not Participant or person.participant_id in roster:
            raise ValueError("invalid or duplicate participant")
        roster[person.participant_id] = person
    if sum(p.role == "controller" for p in roster.values()) != 1:
        raise ValueError("expected one controller")
    by_person = {key: [] for key in roster}
    seen = set()
    for event in events:
        if (type(event) is not Usage or event.participant_id not in roster
                or event.event_id in seen):
            raise ValueError("invalid, unassigned or duplicate event")
        seen.add(event.event_id)
        by_person[event.participant_id].append(event)

    people, pools, all_rows = {}, {}, []
    for key, person in roster.items():
        rows = by_person[key] or [None]
        people[key] = dict(role=person.role, quota_pool=person.quota_pool,
                           event_count=len(by_person[key]), totals=_totals(rows))
        if person.quota_pool is not None:
            pools.setdefault(person.quota_pool, []).extend(rows)
        all_rows.extend(rows)
    totals = _totals(all_rows)
    budget = None if budget_microusd is None else _budget(all_rows, totals, budget_microusd, warning_percent)
    return dict(task_wait_ms=task_wait_ms, task_run_ms=task_run_ms, totals=totals,
                participants=people, quota_pools={name: _totals(rows) for name, rows in pools.items()},
                budget=budget)
