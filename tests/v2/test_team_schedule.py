"""Adversarial state-machine tests using a logical clock and in-memory receipts."""
from dataclasses import replace
from itertools import product
import json
import unittest

from mah.team_graph import Change, Job, Plan, Resolution, digest
from mah.team_schedule import Denied, Delivery, Dispatch, Grant, Limits, Schedule, Usage


BOUND = Usage(30, 10, 20)
LIMIT = Limits(20, 10, 100, Usage(500, 500, 500))
REPORT = Usage(1, 3, 4)
PROOF = Delivery(digest("artifact"))
MEMBERS = ("lead", "alice", "bob", "carol")
JOBS = (
    Job("left", "alice", digest("left")),
    Job("right", "bob", digest("right")),
    Job("free", "carol", digest("free")),
    Job("child", "bob", digest("child"), ("left",)),
    Job("join", "lead", digest("join"), ("left", "right")),
    Job("end", "lead", digest("end"), ("child",)),
)


def schedule(*, jobs=JOBS, total=LIMIT, **limits):
    plan = Plan(MEMBERS[0], MEMBERS[1:], jobs, digest("base"))
    participants = tuple((who, limits.get(who, LIMIT)) for who in MEMBERS)
    return Schedule.open(Grant("approval", plan, 0, total, participants))


def intent(s, name, reserve=BOUND):
    return Dispatch(s.grant.sha256, name, name, s.grant.plan.by_name[name].request_sha256, reserve)


def start(s, name, now=0, reserve=BOUND):
    return s.start(intent(s, name, reserve), now=now)


def accept(s, name, now=1, until=80, delivery=PROOF):
    s = s.finish(name, "delivered", REPORT, now=now, delivery=delivery)
    return s.verify(name, s.runs[name].receipt, now=now, valid_until=until)


def transition(s, name, state):
    if state == "pending":
        return s
    s = start(s, name)
    if state == "running":
        return s
    if state in ("failed", "unknown", "timed_out"):
        return s.finish(name, state, Usage(), now=0)
    if state == "delivered":
        return s.finish(name, state, REPORT, now=0, delivery=PROOF)
    s = accept(s, name, 0, 1 if state == "expired" else 80)
    return s.reject(name, now=0) if state == "rejected" else s


class DependencyTests(unittest.TestCase):
    def test_checkpoint_recovers_receipts_but_never_relaunches(self):
        jobs = (replace(JOBS[0], writes=("src",)), *JOBS[1:])
        change = Change("src/code", None, digest("file"))
        s = start(schedule(jobs=jobs), "left")
        self.assertIsNone(s.runs["left"].receipt)
        s = accept(s, "left", delivery=replace(PROOF, changes=(change,)))
        s = start(s, "child", 2)
        checkpoint = s.checkpoint()
        latest = digest(checkpoint)
        persisted = json.loads(json.dumps(checkpoint))
        restored = Schedule.recover(s.grant, persisted, latest_sha256=latest, now=3)
        self.assertEqual(restored.runs["left"], s.runs["left"])
        self.assertEqual(restored.runs["child"].state, "unknown")
        self.assertEqual(restored.runs["child"].inputs, s.runs["child"].inputs)
        self.assertEqual(restored.totals(), s.totals())
        with self.assertRaises(Denied):
            start(restored, "child", 3)
        start(restored, "free", 3)
        after = Schedule.recover(s.grant, persisted, latest_sha256=latest, now=32)
        self.assertEqual(after.runs["child"].state, "timed_out")
        tampered = persisted | {"runs": persisted["runs"][:1]}
        for grant, snapshot in ((s.grant, tampered), (replace(s.grant, grant_id="new"), persisted)):
            with self.assertRaisesRegex(Denied, "checkpoint_mismatch"):
                Schedule.recover(grant, snapshot, latest_sha256=latest, now=4)
        with self.assertRaises(ValueError):
            Schedule.recover(s.grant, persisted, latest_sha256=latest, now=1)

    def test_evidence_expiry_cannot_be_extended_by_late_acceptance(self):
        delivery = replace(PROOF, valid_until=4)
        s = start(schedule(), "left").finish("left", "delivered", REPORT, now=1, delivery=delivery)
        receipt = s.runs["left"].receipt
        with self.assertRaises(Denied):
            s.verify("left", receipt, now=4, valid_until=12)
        accepted = s.verify("left", receipt, now=2, valid_until=12)
        start(accepted, "child", 3)
        with self.assertRaises(Denied):
            start(accepted, "child", 4)

    def test_three_branch_state_product(self):
        states = ("pending", "running", "delivered", "accepted", "expired",
                  "failed", "unknown", "timed_out", "rejected")
        for left, right, free in product(states, repeat=3):
            s = schedule()
            for name, outcome in zip(("left", "right", "free"), (left, right, free)):
                s = transition(s, name, outcome)
            statuses = s.statuses(now=2)
            for name, ready in (("child", left == "accepted"),
                                ("join", left == right == "accepted"),
                                ("free", free == "pending")):
                self.assertEqual(statuses[name].state == "ready", ready, (left, right, free, name))
                if ready:
                    self.assertEqual(start(s, name, 2).runs[name].state, "running")
                else:
                    with self.assertRaises(Denied):
                        start(s, name, 2)
            self.assertEqual(statuses["end"].state, "waiting")

    def test_transitive_expiry_revocation_and_receipt_binding(self):
        s = accept(start(schedule(), "left"), "left", until=7)
        s = accept(start(s, "child", 2), "child", now=3)
        self.assertEqual(s.runs["child"].inputs, (("left", s.runs["left"].receipt),))
        self.assertEqual(s.statuses(now=6)["end"].state, "ready")
        for blocked in (s.advance(7), s.reject("left", now=6)):
            self.assertTrue(blocked.statuses(now=7)["end"].needs_user_approval)
            with self.assertRaises(Denied):
                start(blocked, "end", 7)
            start(blocked, "free", 7)
        active = start(s, "end", 4)
        with self.assertRaisesRegex(Denied, "invalidated_input"):
            active.iterate("end", 1, REPORT, now=7)
        delivered = active.finish("end", "delivered", REPORT, now=7, delivery=PROOF)
        with self.assertRaisesRegex(Denied, "expired"):
            delivered.verify("end", delivered.runs["end"].receipt, now=7, valid_until=90)

    def test_results_cannot_be_reused_between_runs_or_grants(self):
        s = start(start(schedule(), "left"), "right")
        for name in ("left", "right"):
            s = s.finish(name, "delivered", REPORT, now=1, delivery=PROOF)
        receipt = s.runs["left"].receipt
        for wrong in (PROOF.artifact_sha256, s.runs["right"].receipt,
                      replace(s.runs["left"], delivery=Delivery(digest("changed"))).receipt):
            with self.assertRaisesRegex(Denied, "receipt_mismatch"):
                s.verify("left", wrong, now=2, valid_until=10)
        with self.assertRaises(ValueError):
            s.verify("left", receipt, now=2, valid_until=2)
        with self.assertRaises(Denied):
            s.verify("left", receipt, now=100, valid_until=101)
        verified = s.verify("left", receipt, now=2, valid_until=10)
        with self.assertRaises(Denied):
            verified.verify("left", receipt, now=3, valid_until=99)
        with self.assertRaises(Denied):
            verified.integrate({}, now=3)

    def test_final_review_rechecks_receipts_and_conflict_resolution(self):
        jobs = (replace(JOBS[0], writes=("lib",)), replace(JOBS[1], reads=("lib/file",)))
        before, after = digest("before"), digest("after")
        edit = Change("lib/file", before, after)
        delivery = replace(PROOF, changes=(edit,))
        s = start(start(schedule(jobs=jobs), "left"), "right")
        s = accept(accept(s, "left", until=10, delivery=delivery), "right")
        current = {"lib/file": before}
        review = s.integrate(current, now=5)
        self.assertIsNone(review.edits)
        decision = Resolution("lead", review.review_sha256, "verified reader", (edit,))
        self.assertEqual(s.integrate(current, now=6, resolution=decision).edits, (edit,))
        with self.assertRaises(Denied):
            s.integrate(current, now=10, resolution=decision)
        with self.assertRaises(Denied):
            s.reject("right", now=7).integrate(current, now=8, resolution=decision)


class AccountingTests(unittest.TestCase):
    def test_unknown_dimensions_never_refund_or_erase_known_costs(self):
        for missing in product((True, False), repeat=3):
            actual = Usage(*(None if skip else n for skip, n in zip(missing, REPORT.values)))
            s = start(start(schedule(), "left"), "right")
            s = s.finish("left", "failed", actual, now=1)
            s = s.finish("right", "failed", REPORT, now=1)
            self.assertEqual(s.totals("alice").measured, actual)
            self.assertEqual(s.totals().measured, actual + REPORT)
            charged = Usage(*(limit if skip else n for skip, limit, n in zip(missing, BOUND.values, REPORT.values)))
            self.assertEqual(s.totals().committed, charged + REPORT)
            self.assertEqual(s.totals().dispatches, 2)
            self.assertEqual(s.totals().concurrent, 0)

    def test_every_budget_dimension_total_and_per_participant(self):
        jobs = (JOBS[0], replace(JOBS[1], owner="alice"))
        for scope, dimension in product(("total", "alice"), range(3)):
            budget = list((BOUND + BOUND).values)
            budget[dimension] -= 1
            limits = {scope: replace(LIMIT, budget=Usage(*budget))}
            s = start(schedule(jobs=jobs, **limits), "left")
            for state in (s, s.finish("left", "failed", Usage(), now=1)):
                with self.assertRaisesRegex(Denied, "budget") as caught:
                    start(state, "right", 1)
                self.assertTrue(caught.exception.needs_user_approval)
            settled = s.finish("left", "failed", REPORT, now=1)
            self.assertEqual(start(settled, "right", 1).totals("alice").dispatches, 2)
            boundary = {scope: replace(LIMIT, budget=BOUND + BOUND)}
            both = start(start(schedule(jobs=jobs, **boundary), "left"), "right")
            self.assertEqual(both.totals().committed, BOUND + BOUND)

    def test_overrun_charged_even_with_missing_counters_and_big_integers(self):
        huge = 2**90
        for dimension in ("elapsed", "units", "cost"):
            excess = replace(REPORT, **{dimension: huge})
            s = start(schedule(), "left")
            result = s.finish("left", "delivered", excess, now=1, delivery=PROOF)
            self.assertEqual(result.totals().committed, excess)
            self.assertEqual(result.runs["left"].state, "over_budget")
            self.assertIsNone(result.runs["left"].delivery)
            with self.assertRaisesRegex(Denied, "budget"):
                start(result, "right", 2)
            stop = s.iterate("left", 1, excess, now=1)
            self.assertEqual(stop.totals().concurrent, 1)
            settled = stop.confirm_stopped("left", Usage(), now=2)
            self.assertEqual(getattr(settled.totals().committed, dimension), huge)
            self.assertEqual(settled.totals().measured, Usage())
            with self.assertRaises(Denied):
                result.confirm_stopped("left", excess, now=2)

    def test_only_confirmed_stops_free_uncertain_capacity(self):
        jobs = (JOBS[0], replace(JOBS[1], owner="alice"), JOBS[2])
        for scope, failure in product(("total", "alice"), ("timed_out", "unknown")):
            s = start(schedule(jobs=jobs, **{scope: replace(LIMIT, concurrency=1)}), "left")
            held = s.finish("left", failure, REPORT, now=1)
            self.assertEqual(held.totals().committed, BOUND)
            self.assertEqual(held.totals().concurrent, 1)
            with self.assertRaisesRegex(Denied, "concurrency"):
                start(held, "right", 2)
            if scope == "alice":
                start(held, "free", 2)
            settled = held.confirm_stopped("left", Usage(), now=2)
            self.assertEqual(settled.totals().committed, BOUND)
            self.assertEqual(settled.totals().concurrent, 0)
            self.assertTrue(settled.statuses(now=2)["left"].needs_user_approval)
            start(settled, "right", 2)
            with self.assertRaises(Denied):
                settled.confirm_stopped("left", REPORT, now=2)

    def test_dispatch_limits_apply_to_controller_and_team(self):
        jobs = tuple(replace(j, owner="lead") for j in JOBS[:2])
        for scope in ("lead", "total"):
            s = schedule(jobs=jobs, **{scope: replace(LIMIT, dispatches=1)})
            s = start(s, "left").finish("left", "failed", REPORT, now=1)
            with self.assertRaisesRegex(Denied, "dispatch_limit") as caught:
                start(s, "right", 2)
            self.assertTrue(caught.exception.needs_user_approval)
            self.assertEqual(s.totals("lead").dispatches, 1)

    def test_ttl_is_exclusive_and_cannot_roll_back(self):
        for scope in ("total", "alice"):
            s = schedule(**{scope: replace(LIMIT, ttl=5)})
            with self.assertRaisesRegex(Denied, "expired"):
                start(s, "left", 5)
            s = start(s, "left", 4)
            self.assertEqual(s.runs["left"].deadline, 5)
            self.assertEqual(s.statuses(now=5)["left"].state, "timed_out")
            with self.assertRaises(Denied):
                s.finish("left", "delivered", REPORT, now=5, delivery=PROOF)
            if scope == "alice":
                start(s, "right", 5)
            with self.assertRaises(ValueError):
                s.advance(6).advance(4)
        self.assertEqual(start(schedule(), "left").advance(30).runs["left"].state, "timed_out")

    def test_bounded_iterations_versus_replays(self):
        s = start(schedule(), "left")
        old = s
        for step in range(1, 9):
            s = s.iterate("left", step, Usage(step, step, step), now=step)
        self.assertEqual(s.totals().dispatches, 1)
        self.assertEqual(s.totals().committed, BOUND)
        self.assertEqual(s.runs["left"].deadline, 30)
        self.assertEqual(old.runs["left"].steps, 0)
        for step in (8, 10):
            with self.assertRaisesRegex(Denied, "sequence"):
                s.iterate("left", step, REPORT, now=9)
        s = s.iterate("left", 9, Usage(), now=9)
        with self.assertRaisesRegex(Denied, "decreasing"):
            s.finish("left", "failed", Usage(10, 10, 0), now=10)
        with self.assertRaises(Denied):
            s.iterate("left", 10, Usage(), now=30)

    def test_no_redispatch_replay_or_silent_expansion(self):
        for outcome in ("running", "failed", "timed_out", "unknown", "rejected", "delivered", "accepted"):
            s = transition(schedule(), "left", outcome)
            for attempt in (intent(s, "left"), replace(intent(s, "left"), run_id="another"),
                            replace(intent(s, "right"), run_id="left"),
                            replace(intent(s, "right"), request_sha256=digest("new_target")),
                            replace(intent(s, "right"), job="added"),
                            intent(schedule(total=replace(LIMIT, concurrency=20)), "right")):
                with self.assertRaises(Denied) as caught:
                    s.start(attempt, now=1)
                self.assertTrue(caught.exception.needs_user_approval)
            self.assertEqual(s.totals().dispatches, 1)
            if outcome != "running":
                with self.assertRaises(Denied):
                    s.finish("left", "delivered", REPORT, now=2, delivery=PROOF)

    def test_malformed_or_out_of_scope_data(self):
        s = start(schedule(), "left")
        for bad in (True, -1, 0.0, float("inf"), float("nan"), "0"):
            with self.assertRaises(ValueError):
                Usage(cost=bad)
            with self.assertRaises(ValueError):
                s.advance(bad)
        for bad in (Usage(), Usage(1, 1, None), Usage(1, 0, 10), None):
            with self.assertRaises(ValueError):
                intent(s, "right", bad)
        for bad in ((), (("lead", LIMIT),) * 4, (("unknown", LIMIT),)):
            with self.assertRaises(ValueError):
                replace(s.grant, participants=bad)
        with self.assertRaises(ValueError):
            replace(s.grant, total=None)
        with self.assertRaises(ValueError):
            s.totals("missing")
        with self.assertRaises(ValueError):
            s.start(None, now=1)
        with self.assertRaises(Denied):
            s.reject("missing", now=1)
        with self.assertRaises(ValueError):
            s.finish("left", "failed", None, now=1)
        unapproved = Delivery(digest("receipt"), (Change("other", None, digest("after")),))
        for outcome, data in (("accepted", PROOF), ("delivered", None), ("unknown", PROOF),
                              ("delivered", unapproved)):
            with self.assertRaises(ValueError):
                s.finish("left", outcome, REPORT, now=1, delivery=data)
