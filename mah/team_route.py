"""Propose a worker from trusted, pre-expanded snapshots. Never authorizes work.

Supply one Offer per concrete route (include disabled/refused identities for
ambiguity checks). Expand catalog IDs per effort, intersect model, adapter and
provider efforts, and include the model key among aliases. Use the verified
endpoint's actual billing and recipient. A recipient identifies the approved
data destination, not just the model brand. Quotas are controller-supplied
active windows/cooldowns in integer UTC seconds, optionally scoped to a model.
No discovery, cache access, login checks, adapters or ambient configuration.

For an approved proposal bind the exact Choice and task/actions in the Job
request digest. Recheck availability before launch. A changed choice is a new
approval, never an implicit fallback.
"""
from dataclasses import dataclass
from math import isfinite
import re
import unicodedata


EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
LEVELS = {"light": "low", "standard": "medium", "deep": "high"}
COSTS = ("economy", "premium")
CAPABILITIES = frozenset({"read", "write", "isolated_test", "bundle", "directory-v1"})
_BUILTIN = {
    "codex-exec": {"read", "bundle"},
    "agy-print": {"read", "bundle"},
    "openai-api": {"read", "bundle"},
    "claude-print": {"read", "write", "isolated_test", "bundle", "directory-v1"},
    "gui-terra": set(),
    "fake": set(),
}
_FAMILIES = {"codex": "gpt", "gpt": "gpt", "claude": "claude", "gemini": "gemini"}
_REVIEW = ("review", "second_opinion")


def _text(value):
    if (type(value) is not str or not value or value.strip() != value
            or any(unicodedata.category(c).startswith("C") for c in value)):
        raise ValueError("invalid identity")


def _strings(values, kind):
    if type(values) is not kind:
        raise ValueError("expected immutable collection")
    for value in values:
        _text(value)


def _flag(value):
    if type(value) is not bool:
        raise ValueError("expected boolean policy")


def _number(n):
    if type(n) is not int or n < 0:
        raise ValueError("expected a nonnegative integer")


def _key(text):
    return unicodedata.normalize("NFC", text.casefold())


def _family(text):
    key = _key(text)
    return _FAMILIES.get(key, key)


@dataclass(frozen=True)
class Work:
    """Estimated times in one common unit, including handoff and verification."""
    independent_parts: int
    solo: int
    parallel: int
    overhead: int
    verification: int
    declined: bool = False

    def __post_init__(self):
        for n in (self.independent_parts, self.solo, self.parallel, self.overhead, self.verification):
            _number(n)
        _flag(self.declined)

    @property
    def gain(self):
        return self.solo - self.parallel - self.overhead - self.verification

    @property
    def collaborate(self):
        return not self.declined and self.independent_parts >= 2 and self.gain > 0


@dataclass(frozen=True)
class Offer:
    model: str
    family: str | None
    adapter: str
    recipient: str
    provider: str
    pool: str
    billing: str
    cost: str | None
    efforts: tuple[str, ...]
    capabilities: frozenset[str]
    aliases: tuple[str, ...] = ()
    status: str = "recommended"
    available: bool = True

    def __post_init__(self):
        for value in (self.model, self.adapter, self.recipient, self.provider, self.pool):
            _text(value)
        if self.family is not None:
            _text(self.family)
        _strings(self.aliases, tuple)
        _strings(self.efforts, tuple)
        _strings(self.capabilities, frozenset)
        _flag(self.available)
        if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,127}", self.model)
                or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", self.adapter)
                or self.billing not in ("local", "cloud_api", "subscription")
                or self.status not in ("recommended", "selectable", "refused", "unclassified")
                or self.cost not in (*COSTS, None)
                or not self.capabilities <= CAPABILITIES
                or not set(self.efforts) <= set(EFFORTS)):
            raise ValueError("invalid offer")
        if self.adapter == "openai-api":
            prefix, _, model = self.model.partition(":")
            if prefix != self.provider or not model or self.billing == "subscription":
                raise ValueError("API provider or billing mismatch")

    @property
    def names(self):
        return {_key(n) for n in (self.model, *self.aliases)}

    @property
    def known(self):
        return self.family is not None and self.status != "unclassified"


@dataclass(frozen=True)
class Quota:
    pool: str
    state: str
    until: int | None = None  # reset/expiry, exclusive
    used_percent: int | float | None = None
    source: str = "none"
    observed: int | None = None
    model: str | None = None

    def __post_init__(self):
        _text(self.pool)
        _text(self.source)
        if self.model is not None:
            _text(self.model)
        for n in (self.until, self.observed):
            if n is not None:
                _number(n)
        if self.state not in ("ok", "tight", "cooling", "exhausted", "unknown"):
            raise ValueError("invalid quota state")
        p = self.used_percent
        if p is not None and (type(p) not in (int, float) or not 0 <= p <= 100 or not isfinite(p)):
            raise ValueError("invalid quota percentage")

    def effective(self, now):
        if self.until is not None and now >= self.until:
            return "unknown"
        if self.state in ("cooling", "exhausted"):
            return self.state
        if self.used_percent == 100:
            return "exhausted"
        if self.observed is not None and self.observed > now:
            return "unknown"
        if self.state == "ok" and self.used_percent is not None and self.used_percent >= 90:
            return "tight"
        return self.state


@dataclass(frozen=True)
class Request:
    controller: str
    controller_pool: str
    task: str
    workspace: str
    recipients: frozenset[str]
    level: str = "standard"
    trigger: str = "auto"
    target: str | None = None
    recipient: str | None = None
    provider: str | None = None
    adapter: str | None = None
    effort: str | None = None
    max_effort: str = "high"
    max_cost: str = "premium"
    isolated_test: bool = False
    allow_unknown_t5: bool = False
    t4_enabled: bool = False
    t4_threshold: int = 70
    cheap_verification: bool = False

    def __post_init__(self):
        _text(self.controller)
        _text(self.controller_pool)
        _strings(self.recipients, frozenset)
        for name in (self.target, self.provider, self.recipient, self.adapter):
            if name is not None:
                _text(name)
        for flag in (self.isolated_test, self.allow_unknown_t5, self.t4_enabled, self.cheap_verification):
            _flag(flag)
        _number(self.t4_threshold)
        if (self.task not in (*_REVIEW, "research", "delegate_implement")
                or self.workspace not in ("bundle", "directory-v1")
                or self.trigger not in ("auto", "T4", "T5")
                or self.level not in LEVELS or self.max_cost not in COSTS
                or self.max_effort not in EFFORTS or self.effort not in (*EFFORTS, None)
                or not 1 <= self.t4_threshold <= 100):
            raise ValueError("invalid routing policy")

    @property
    def required(self):
        caps = {"read", self.workspace}
        if self.task == "delegate_implement":
            caps.add("write")
        if self.isolated_test:
            caps.add("isolated_test")
        return caps


@dataclass(frozen=True)
class Choice:
    offer: Offer
    effort: str
    quota: str
    effective_pool: str
    shared_pool: bool | None
    heterogeneous: bool
    notices: tuple[str, ...]


@dataclass(frozen=True)
class Decision:
    action: str  # controller, clarify, propose
    reasons: tuple[str, ...]
    choice: Choice | None = None


def _resolve(token, offers):
    """Collect ALL hits before any cost, capability or endpoint filtering."""
    key = _key(token)
    families = {_FAMILIES[key]} if key in _FAMILIES else set()
    named = []
    for offer in offers:
        family = _family(offer.family) if offer.family else None
        if family == _family(token):
            families.add(family)
        if key in offer.names:
            named.append(offer)
            if family:
                families.add(family)
    if len(families) > 1:
        return None, (), "ambiguous_family"
    if named:
        if any(not o.known for o in named) and (
                families or any(o.known for o in named) or len({_key(o.model) for o in named}) > 1):
            return None, (), "ambiguous_family"
        # Exact IDs take precedence over same-family aliases, never over ambiguity.
        exact = [o for o in named if _key(o.model) == key]
        hits = exact or named
        if any(not o.known for o in hits):
            return None, hits, "unknown_id"
        return next(iter(families)), hits, None
    if not families:
        return None, (), "unknown_id"
    family = next(iter(families))
    return family, [o for o in offers if o.known and _family(o.family) == family], None


def _manual_unknown(req):
    return (req.trigger == "T5" and req.allow_unknown_t5 and req.target is not None
            and req.task != "delegate_implement" and not req.isolated_test
            and req.recipient is not None and req.provider is not None and req.adapter is not None
            and req.effort is not None)


def _pinned(req, offer):
    return all(pin is None or pin == actual for pin, actual in (
        (req.recipient, offer.recipient), (req.provider, offer.provider), (req.adapter, offer.adapter)))


def _effort(req, offer):
    target = req.effort or LEVELS[req.level]
    for effort in EFFORTS[EFFORTS.index(target):EFFORTS.index(req.max_effort) + 1]:
        if effort in offer.efforts and (req.effort is None or effort == req.effort):
            return effort
    return None


def _quota(offer, pools, quotas, now):
    worst = "ok"
    order = ("ok", "tight", "unknown", "exhausted", "cooling")
    for pool in pools:
        relevant = [q for q in quotas if q.pool == pool and (q.model is None or _key(q.model) in offer.names)]
        # Expired cooldowns do not mask a live replacement window.
        active = [q.effective(now) for q in relevant if q.until is None or q.until > now]
        if not active:
            active = ["ok" if offer.billing == "local" and pool == offer.pool else "unknown"]
        worst = max((worst, *active), key=order.index)
    return worst


def _t4(req, controller, quotas, now):
    if (not req.t4_enabled or not req.cheap_verification or controller != "gpt"
            or req.controller_pool != "chatgpt" or req.task != "delegate_implement"):
        return False
    return any(q.pool == "chatgpt" and q.model is None and q.source == "app_server"
               and q.state in ("ok", "tight", "exhausted")
               and q.observed is not None and 0 <= now - q.observed <= 600
               and q.until is not None and now < q.until
               and q.used_percent is not None and q.used_percent >= req.t4_threshold for q in quotas)


def _assess(req, controller, offer, quotas, now):
    gaps = []
    if (offer.status == "refused"
            or (offer.adapter == "agy-print" and _key(offer.model).startswith("gemini-pro-orchestrator"))
            or (offer.adapter == "openai-api"
                and re.search(r"(?:^|[-_/])(?:embed|embeddings?)(?:$|[-_/:])",
                              offer.model.split(":", 1)[-1], re.IGNORECASE))):
        gaps.append("refused_model")
    manual = req.target is not None and _key(req.target) in offer.names
    if not offer.available or (not manual and offer.status != "recommended"):
        gaps.append("unavailable")
    if not offer.known and not (_manual_unknown(req) and req.target == offer.model):
        gaps.append("unknown_id")
    if not _pinned(req, offer):
        gaps.append("endpoint_mismatch")
    if offer.recipient not in req.recipients:
        gaps.append("recipient_denied")
    if offer.billing == "cloud_api" and (req.provider != offer.provider or req.recipient != offer.recipient):
        gaps.append("paid_provider_requires_pin")
    if offer.cost is None:
        gaps.append("unknown_cost")
    elif COSTS.index(offer.cost) > COSTS.index(req.max_cost):
        gaps.append("cost_limit")
    effective = offer.capabilities & _BUILTIN.get(offer.adapter, frozenset())
    gaps.extend("missing:" + cap for cap in sorted(req.required - effective))
    if req.workspace == "bundle" and ("write" in req.required or req.isolated_test):
        gaps.append("requires_directory")
    effort = _effort(req, offer)
    if not effort:
        gaps.append("effort_unavailable")

    known = controller is not None and offer.known
    different = known and _family(offer.family) != controller
    shared = True if offer.pool == req.controller_pool else (not different if known else None)
    pool = req.controller_pool if shared else offer.pool
    quota = _quota(offer, {pool, offer.pool}, quotas, now)
    if quota in ("cooling", "exhausted"):
        gaps.append(quota)
    if req.trigger == "T4" and (shared or not different or quota != "ok"):
        gaps.append("t4_ineligible_worker")
    if gaps:
        return None, gaps
    notices = []
    if not known:
        notices.append("未分級 ID，無法確認異質視角或額度獨立性。")
    elif not different:
        notices.append("同家族、同額度池，不省主控額度，也沒有異質視角。")
    elif shared:
        notices.append("共用額度池，不省主控額度。")
    if quota in ("tight", "unknown"):
        notices.append("額度未知。" if quota == "unknown" else "額度吃緊。")
    if offer.billing == "cloud_api":
        notices.append("雲端 API 另行計費。")
    return Choice(offer, effort, quota, pool, shared, different, tuple(notices)), ()


def route(req, work, offers, quotas, *, now):
    """Return a proposal or continue locally. Clarification never dispatches."""
    if type(work) is not Work:
        raise ValueError("invalid work estimate")
    if not work.collaborate:
        return Decision("controller", ("declined" if work.declined else "no_gain",))
    _number(now)
    offers, quotas = tuple(offers), tuple(quotas)
    if type(req) is not Request or any(type(o) is not Offer for o in offers):
        raise ValueError("invalid routing inputs")
    if any(type(q) is not Quota for q in quotas):
        raise ValueError("invalid quota snapshots")
    controller, _, error = _resolve(req.controller, offers)
    candidates = offers
    target_error = None
    if req.target is not None:
        _, candidates, target_error = _resolve(req.target, offers)
    ambiguous = tuple(role + ":" + issue for role, issue in (("controller", error), ("target", target_error))
                      if issue == "ambiguous_family")
    if ambiguous:
        return Decision("clarify", ambiguous)
    if (error or target_error) and not _manual_unknown(req):
        return Decision("clarify", ("controller:unknown_id" if error else "target:unknown_id",))
    if target_error:
        candidates = [o for o in candidates if o.model == req.target]
    elif error:
        candidates = [o for o in candidates if _key(req.target) in o.names]
    if req.target is not None:
        pinned = [o for o in candidates if _pinned(req, o)]
        if not pinned:
            return Decision("controller", ("endpoint_mismatch" if candidates else "target:unknown_id",))
        if len({(o.provider, o.recipient, o.adapter, o.billing) for o in pinned}) > 1:
            return Decision("clarify", ("ambiguous_endpoint",))
        candidates = pinned
    if req.trigger == "T4" and not _t4(req, controller, quotas, now):
        return Decision("controller", ("t4_ineligible_controller",))

    choices, gaps = [], []
    for offer in candidates:
        choice, reasons = _assess(req, controller, offer, quotas, now)
        if choice is None:
            gaps.extend(reasons)
        else:
            choices.append(choice)
    if not choices:
        return Decision("controller", tuple(dict.fromkeys(gaps)) or ("no_candidate",))

    def rank(choice):
        offer = choice.offer
        return (req.task in _REVIEW and not choice.heterogeneous,
                ("ok", "tight", "unknown").index(choice.quota),
                COSTS.index(offer.cost), EFFORTS.index(choice.effort),
                offer.billing == "cloud_api", offer.provider, offer.recipient, offer.adapter, offer.model)

    selected = min(choices, key=rank)
    # Even an automatic pick or a unique alias can expand to an ambiguous ID.
    _, _, issue = _resolve(selected.offer.model, offers)
    if issue == "ambiguous_family" or (issue and not _manual_unknown(req)):
        return Decision("clarify", ("target:" + issue,))
    return Decision("propose", (), selected)
