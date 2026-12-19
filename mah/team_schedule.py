"""Deterministic scheduler for one approved plan. No dispatch or persistence.

All clocks and durations are integer seconds, amounts are integer micro-units
of one agreed currency. The trusted controller supplies monotone time, verifies
artifacts and approvals, and persists a single authoritative Schedule per grant.
Commit the new state using compare-and-swap BEFORE acting on a successful start.
On recovery never launch from history. Mark uncertain launches unknown. Create a
fresh grant only after new user consent and reconciliation of outstanding work.

Use Schedule.open(grant), then assign the result of each transition back to
your state. For example, state = state.start(intent, now=clock). Only the host
may accept a verified receipt or attest that an uncertain run has stopped.
"""
from dataclasses import asdict, dataclass, replace
from types import MappingProxyType
from typing import Mapping

from .team_graph import (
    Change, Plan, check_changes, digest, identifier, items, require_digest, review_changes,
)


class Denied(ValueError):
    def __init__(self, reason, *, reapproval=False):
        self.reason = reason
        self.needs_user_approval = reapproval
        super().__init__(reason)


def _number(n, minimum=0):
    if type(n) is not int or n < minimum:
        raise ValueError("invalid integer quantity")


@dataclass(frozen=True)
class Usage:
    elapsed: int | None = None
    units: int | None = None
    cost: int | None = None

    def __post_init__(self):
        for value in self.values:
            if value is not None:
                _number(value)

    @property
    def values(self):
        return self.elapsed, self.units, self.cost

    def __add__(self, other):
        return Usage(*(None if x is None or y is None else x + y
                       for x, y in zip(self.values, other.values)))

    def fits(self, cap):
        return all(x is not None and x <= y for x, y in zip(self.values, cap.values))


def _require_cap(cap):
    if type(cap) is not Usage:
        raise ValueError("missing ceiling")
    for amount in cap.values:
        _number(amount, 1)


@dataclass(frozen=True)
class Limits:
    dispatches: int
    concurrency: int
    ttl: int
    budget: Usage

    def __post_init__(self):
        for value in (self.dispatches, self.concurrency, self.ttl):
            _number(value, 1)
        _require_cap(self.budget)


@dataclass(frozen=True)
class Grant:
    grant_id: str
    plan: Plan
    issued: int
    total: Limits
    participants: tuple[tuple[str, Limits], ...]

    def __post_init__(self):
        identifier(self.grant_id)
        _number(self.issued)
        if type(self.total) is not Limits or type(self.plan) is not Plan:
            raise ValueError("invalid grant")
        items(self.participants, tuple)
        members = {self.plan.controller, *self.plan.workers}
        if (any(type(name) is not str or type(limit) is not Limits for name, limit in self.participants)
                or len(members) != len(self.participants) or set(dict(self.participants)) != members):
            raise ValueError("provide limits for each participant exactly once")
        object.__setattr__(self, "sha256", digest(self))
        object.__setattr__(self, "limits", MappingProxyType(dict(self.participants)))


@dataclass(frozen=True)
class Dispatch:
    grant_sha256: str
    job: str
    run_id: str
    request_sha256: str
    reserve: Usage  # A hard per-run envelope enforced by the host, never an estimate.

    def __post_init__(self):
        require_digest(self.grant_sha256)
        require_digest(self.request_sha256)
        identifier(self.job)
        identifier(self.run_id)
        _require_cap(self.reserve)


@dataclass(frozen=True)
class Delivery:
    artifact_sha256: str
    changes: tuple[Change, ...] = ()
    valid_until: int | None = None

    def __post_init__(self):
        require_digest(self.artifact_sha256)
        items(self.changes, Change)
        if self.valid_until is not None:
            _number(self.valid_until)


@dataclass(frozen=True)
class Run:
    intent: Dispatch
    inputs: tuple[tuple[str, str], ...]
    started: int
    deadline: int
    state: str = "running"
    stopped: bool = False
    steps: int = 0
    measured: Usage = Usage()
    floor: Usage = Usage(0, 0, 0)
    delivery: Delivery | None = None
    valid_until: int | None = None

    @property
    def receipt(self):
        if self.delivery is None:
            return None
        return digest((self.intent, self.inputs, self.started, self.deadline, self.delivery))

    @property
    def committed(self):
        # An unknown reading never refunds its reservation. Keep overruns visible.
        return Usage(*(value if self.stopped and value is not None else max(low, ceiling)
                       for value, low, ceiling in zip(self.measured.values, self.floor.values,
                                                      self.intent.reserve.values)))


@dataclass(frozen=True)
class Totals:
    dispatches: int
    concurrent: int
    measured: Usage
    committed: Usage


@dataclass(frozen=True)
class Status:
    state: str
    reason: str = ""
    needs_user_approval: bool = False


@dataclass(frozen=True)
class Schedule:
    """Immutable snapshots for trusted storage. Submit external data via transitions."""
    grant: Grant
    now: int
    runs: Mapping[str, Run]

    @classmethod
    def open(cls, grant):
        return cls(grant, grant.issued, MappingProxyType({}))

    def checkpoint(self):
        """JSON-compatible state. Keep its digest in the host's trusted latest-version record."""
        return {"grant_sha256": self.grant.sha256, "now": self.now,
                "runs": [asdict(run) for run in self.runs.values()]}

    @classmethod
    def recover(cls, grant, checkpoint, *, latest_sha256, now):
        """Restore a controller checkpoint, never worker data or a self-reported digest.

        The host must prevent rollback of latest_sha256 and persist the recovered
        state before taking new actions. Unconfirmed launches hold their slots.
        """
        require_digest(latest_sha256)
        if digest(checkpoint) != latest_sha256 or checkpoint["grant_sha256"] != grant.sha256:
            raise Denied("checkpoint_mismatch", reapproval=True)
        runs = {}
        for entry in checkpoint["runs"]:
            data = dict(entry)
            intent = dict(data.pop("intent"))
            intent["reserve"] = Usage(**intent["reserve"])
            dispatch = Dispatch(**intent)
            data["inputs"] = tuple(tuple(pair) for pair in data["inputs"])
            data["measured"] = Usage(**data["measured"])
            data["floor"] = Usage(**data["floor"])
            if data["delivery"] is not None:
                delivery = dict(data["delivery"])
                changes = tuple(Change(**c) for c in delivery.pop("changes"))
                data["delivery"] = Delivery(**delivery, changes=changes)
            runs[dispatch.job] = Run(dispatch, **data)
        state = cls(grant, checkpoint["now"], MappingProxyType(runs)).advance(now)
        held = {name: replace(run, state="unknown") if run.state == "running" else run
                for name, run in state.runs.items()}
        return replace(state, runs=MappingProxyType(held))

    def _with(self, run):
        return replace(self, runs=MappingProxyType({**self.runs, run.intent.job: run}))

    def advance(self, now):
        """Deadlines are exclusive. Timeouts retain their slot until confirmed stopped."""
        _number(now, self.now)
        updated = dict(self.runs)
        for name, run in self.runs.items():
            if run.state == "running" and now >= run.deadline:
                updated[name] = replace(run, state="timed_out")
        return replace(self, now=now, runs=MappingProxyType(updated))

    def totals(self, participant=None):
        if participant is not None and participant not in self.grant.limits:
            raise ValueError("unknown participant")
        count = active = 0
        actual = charged = Usage(0, 0, 0)
        for name, run in self.runs.items():
            if participant is None or self.grant.plan.by_name[name].owner == participant:
                count += 1
                active += int(not run.stopped)
                actual += run.measured
                charged += run.committed
        return Totals(count, active, actual, charged)

    def _expiry(self, owner):
        return self.grant.issued + min(self.grant.total.ttl, self.grant.limits[owner].ttl)

    def _blocked(self, owner, reserve):
        for who, limits, label in ((None, self.grant.total, "total"),
                                   (owner, self.grant.limits[owner], "participant")):
            used = self.totals(who)
            if used.dispatches >= limits.dispatches:
                return Status("blocked", label + "_dispatch_limit", True)
            if not (used.committed + reserve).fits(limits.budget):
                return Status("blocked", label + "_budget", True)
            if used.concurrent >= limits.concurrency:
                return Status("blocked", label + "_concurrency")
        return None

    def statuses(self, *, now):
        """Individual eligibility at a single instant. Recheck at every reservation."""
        return self.advance(now)._statuses()

    def _statuses(self):
        status = {}
        minimum = Usage(1, 1, 1)
        capacity = {}
        for name in self.grant.plan.order:
            job = self.grant.plan.by_name[name]
            run = self.runs.get(name)
            if run and run.state not in ("running", "delivered", "accepted"):
                status[name] = Status(run.state, "new_grant_required", True)
            elif (self.now >= self._expiry(job.owner)
                  or (run and run.delivery and run.delivery.valid_until is not None
                      and self.now >= run.delivery.valid_until)
                  or (run and run.state == "accepted" and self.now >= run.valid_until)):
                status[name] = Status("expired", "expired", True)
            elif any(status[p].state != "accepted" for p in job.depends):
                status[name] = Status("waiting", "unverified_dependency",
                                      any(status[p].needs_user_approval for p in job.depends))
            elif run:
                status[name] = Status(run.state)
            else:
                if job.owner not in capacity:
                    capacity[job.owner] = self._blocked(job.owner, minimum) or Status("ready")
                status[name] = capacity[job.owner]
        return status

    def start(self, intent, *, now):
        state = self.advance(now)
        if type(intent) is not Dispatch:
            raise ValueError("invalid dispatch")
        job = self.grant.plan.by_name.get(intent.job)
        if (not job or intent.grant_sha256 != self.grant.sha256
                or intent.request_sha256 != job.request_sha256):
            raise Denied("scope_changed", reapproval=True)
        if any(r.intent.run_id == intent.run_id for r in state.runs.values()):
            raise Denied("replay", reapproval=True)
        if job.name in state.runs:
            raise Denied("redispatch", reapproval=True)
        status = state._statuses()[job.name]
        if status.state != "ready":
            raise Denied(status.reason, reapproval=status.needs_user_approval)
        blocked = state._blocked(job.owner, intent.reserve)
        if blocked:
            raise Denied(blocked.reason, reapproval=blocked.needs_user_approval)
        inputs = tuple((p, state.runs[p].receipt) for p in job.depends)
        deadline = min(state._expiry(job.owner), now + intent.reserve.elapsed)
        return state._with(Run(intent, inputs, now, deadline))

    def _run(self, run_id, *expected):
        identifier(run_id)
        for run in self.runs.values():
            if run.intent.run_id == run_id:
                if run.state not in expected:
                    raise Denied("unexpected_state", reapproval=True)
                return run
        raise Denied("unknown_run")

    @staticmethod
    def _record(run, measured):
        if type(measured) is not Usage:
            raise ValueError("invalid usage")
        floor = Usage(*(low if value is None else value
                        for value, low in zip(measured.values, run.floor.values)))
        if not run.floor.fits(floor):
            raise Denied("decreasing_usage")
        return replace(run, measured=measured, floor=floor)

    def iterate(self, run_id, step, measured, *, now):
        """Record cumulative work within one launch, without renewing its envelope."""
        state = self.advance(now)
        run = state._run(run_id, "running")
        _number(step, 1)
        if step != run.steps + 1:
            raise Denied("out_of_sequence")
        run = self._record(run, measured)
        if not run.floor.fits(run.intent.reserve):
            return state._with(replace(run, state="over_budget"))
        if state._statuses()[run.intent.job].state != "running":
            raise Denied("invalidated_input", reapproval=True)
        return state._with(replace(run, steps=step))

    def finish(self, run_id, outcome, measured, *, now, delivery=None):
        """Only confirmed failures and deliveries release concurrency immediately."""
        state = self.advance(now)
        run = state._run(run_id, "running")
        if outcome not in ("failed", "unknown", "timed_out", "delivered"):
            raise ValueError("invalid outcome")
        if outcome == "delivered":
            if type(delivery) is not Delivery:
                raise ValueError("expected delivery")
            check_changes(self.grant.plan.by_name[run.intent.job], delivery.changes)
        elif delivery is not None:
            raise ValueError("unexpected delivery")
        run = self._record(run, measured)
        stopped = outcome in ("failed", "delivered")
        if not run.floor.fits(run.intent.reserve):
            outcome, delivery = "over_budget", None
        return state._with(replace(run, state=outcome, stopped=stopped, delivery=delivery))

    def confirm_stopped(self, run_id, measured, *, now):
        """Settle a held slot. Never re-open, refund a dispatch, or accept a late result."""
        state = self.advance(now)
        run = state._run(run_id, "unknown", "timed_out", "over_budget")
        if run.stopped:
            raise Denied("already_stopped")
        return state._with(replace(self._record(run, measured), stopped=True))

    def verify(self, run_id, receipt, *, now, valid_until):
        """Record controller acceptance of this exact receipt after independent checks."""
        state = self.advance(now)
        run = state._run(run_id, "delivered")
        require_digest(receipt)
        _number(valid_until, now + 1)
        if run.receipt != receipt:
            raise Denied("receipt_mismatch")
        if state._statuses()[run.intent.job].state != "delivered":
            raise Denied("expired_or_invalid_input", reapproval=True)
        return state._with(replace(run, state="accepted", valid_until=valid_until))

    def reject(self, run_id, *, now):
        """Reject a delivery or revoke earlier acceptance, invalidating descendants."""
        state = self.advance(now)
        run = state._run(run_id, "delivered", "accepted")
        return state._with(replace(run, state="rejected"))

    def integrate(self, current, *, now, resolution=None):
        """Revalidate the entire graph, even for a previously resolved review."""
        state = self.advance(now)
        statuses = state._statuses()
        if any(s.state != "accepted" for s in statuses.values()):
            raise Denied("incomplete_graph", reapproval=any(s.needs_user_approval for s in statuses.values()))
        deliveries = {name: (run.receipt, run.delivery.changes) for name, run in state.runs.items()}
        return review_changes(self.grant.plan, deliveries, current, resolution)
