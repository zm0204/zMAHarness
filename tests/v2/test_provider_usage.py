"""Usage lower bounds, quota attribution and fail-closed spending limits."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from itertools import product
import unittest

from mah.provider_capabilities import Participant, Usage, measure_durations, summarize_usage


LEAD = Participant(participant_id="lead", role="controller", quota_pool="shared")
WORKER = Participant(participant_id="writer", role="worker", quota_pool="shared")
REVIEWER = Participant(participant_id="reviewer", role="worker", quota_pool="different")
ROSTER = (LEAD, WORKER, REVIEWER)
EVENT = Usage(event_id="first", participant_id="lead", wait_ms=4, run_ms=10,
              input_tokens=100, output_tokens=20, cached_tokens=30, cache_hits=3,
              estimated_cost_microusd=81, actual_cost_microusd=70)
METRICS = ("wait_ms", "run_ms", "input_tokens", "output_tokens", "cached_tokens", "cache_hits",
           "estimated_cost_microusd", "actual_cost_microusd")


def budget(event, cap=100, percent=80):
    return summarize_usage([LEAD], [event], budget_microusd=cap, warning_percent=percent)["budget"]


class UsageTests(unittest.TestCase):
    def test_clock_observations_bind_each_duration_to_its_endpoints(self):
        queued = datetime(2026, 3, 23, 9, tzinfo=UTC)
        started = (queued + timedelta(milliseconds=85)).astimezone(timezone(timedelta(hours=8)))
        finished = started + timedelta(milliseconds=100, microseconds=999)
        for q, s, f in product((queued, None), (started, None), (finished, None)):
            times = measure_durations(queued_at=q, started_at=s, finished_at=f)
            event = replace(EVENT, **times)
            self.assertEqual(event.wait_ms, 85 if q and s else None)
            self.assertEqual(event.run_ms, 100 if s and f else None)
        self.assertEqual(measure_durations(queued_at=queued, started_at=queued)["wait_ms"], 0)
        with self.assertRaises(ValueError):
            measure_durations(queued_at=finished, finished_at=queued)
        with self.assertRaises(ValueError):
            measure_durations(started_at=started.replace(tzinfo=None))

    def test_multiple_attempts_and_parallel_workers_with_a_shared_pool(self):
        rows = [EVENT, replace(EVENT, event_id="retry", wait_ms=1),
                replace(EVENT, event_id="edit", participant_id="writer", run_ms=40),
                replace(EVENT, event_id="check", participant_id="reviewer", run_ms=20)]
        result = summarize_usage(iter(ROSTER), iter(rows), task_wait_ms=4, task_run_ms=45, budget_microusd=300)
        self.assertEqual(result["task_wait_ms"], 4)
        self.assertEqual(result["task_run_ms"], 45)
        for name, expected in zip(METRICS, (13, 80, 400, 80, 120, 12, 324, 280)):
            self.assertEqual(result["totals"][name], dict(known_lower_bound=expected, unknown_count=0))
        people = result["participants"]
        self.assertEqual(people["lead"]["event_count"], 2)
        self.assertEqual(people["lead"]["totals"]["wait_ms"]["known_lower_bound"], 5)
        self.assertEqual(people["writer"]["role"], "worker")
        self.assertEqual(people["writer"]["quota_pool"], people["lead"]["quota_pool"])
        self.assertEqual(result["quota_pools"]["shared"]["input_tokens"]["known_lower_bound"], 300)
        self.assertEqual(result["quota_pools"]["different"], people["reviewer"]["totals"])
        self.assertFalse(result["budget"]["blocked"])
        self.assertEqual(result["budget"]["warnings"], ["near_limit"])
        self.assertEqual(result, summarize_usage(reversed(ROSTER), reversed(rows),
                                                 task_wait_ms=4, task_run_ms=45, budget_microusd=300))

    def test_silent_worker_and_unreported_attempt_never_disappear(self):
        missing = Usage(event_id="retry", participant_id="lead")
        result = summarize_usage(ROSTER, [EVENT, missing], budget_microusd=10_000)
        self.assertIsNone(result["task_wait_ms"])
        self.assertIsNone(result["task_run_ms"])
        self.assertEqual(result["participants"]["writer"]["event_count"], 0)
        for key in METRICS:
            self.assertEqual(result["totals"][key],
                             dict(known_lower_bound=getattr(EVENT, key), unknown_count=3))
            self.assertEqual(result["participants"]["lead"]["totals"][key]["unknown_count"], 1)
            self.assertEqual(result["quota_pools"]["shared"][key]["unknown_count"], 2)
            self.assertEqual(result["quota_pools"]["different"][key],
                             dict(known_lower_bound=None, unknown_count=1))
        self.assertTrue(result["budget"]["blocked"])
        self.assertIn("cost_unknown", result["budget"]["warnings"])
        self.assertIn("usage_unknown", result["budget"]["warnings"])

    def test_empty_telemetry_is_unknown_even_at_a_zero_cap(self):
        result = summarize_usage(ROSTER, [], budget_microusd=0)
        for metric in result["totals"].values():
            self.assertEqual(metric, dict(known_lower_bound=None, unknown_count=3))
        self.assertTrue(result["budget"]["blocked"])
        self.assertIn("at_limit", result["budget"]["warnings"])
        unpooled = replace(LEAD, quota_pool=None)
        plain = summarize_usage([unpooled], [EVENT])
        self.assertIsNone(plain["budget"])
        self.assertEqual(plain["quota_pools"], {})

    def test_every_metric_distinguishes_unknown_and_zero_independently(self):
        zero = Usage(event_id="zero", participant_id="lead", zero_cost_confirmed=True,
                     **dict.fromkeys(METRICS, 0))
        for key in METRICS:
            with self.subTest(key=key):
                partial = replace(EVENT, **{key: None})
                result = summarize_usage([LEAD], [partial, zero], task_wait_ms=0, task_run_ms=0)
                self.assertEqual(result["totals"][key], dict(known_lower_bound=0, unknown_count=1))
                self.assertEqual(result["task_wait_ms"], 0)
                self.assertEqual(result["task_run_ms"], 0)
                for other in set(METRICS) - {key}:
                    self.assertEqual(result["totals"][other]["unknown_count"], 0)

    def test_invalid_counts_and_inconsistent_cache(self):
        for field, bad in product(METRICS, (-1, False, True, 2.0, float("nan"), float("inf"), "0")):
            with self.subTest(field=field, bad=bad), self.assertRaises(ValueError):
                replace(EVENT, **{field: bad})
        with self.assertRaises(ValueError):
            replace(EVENT, cached_tokens=101)
        for kwargs in (dict(task_run_ms=-1), dict(task_wait_ms=False), dict(budget_microusd=1.5)):
            with self.assertRaises(ValueError):
                summarize_usage([LEAD], [EVENT], **kwargs)

    def test_roster_and_replay_integrity(self):
        for invalid in (dict(role="assistant"), dict(participant_id=""), dict(quota_pool=" ")):
            with self.assertRaises(ValueError):
                replace(LEAD, **invalid)
        for roster, rows in (([], []), ([WORKER], []), ([LEAD, LEAD], []),
                             ([LEAD, replace(WORKER, role="controller")], []),
                             ([LEAD], [replace(EVENT, participant_id="absent")]),
                             (ROSTER, [EVENT, replace(EVENT, participant_id="writer")]),
                             (ROSTER, [EVENT, EVENT]), (ROSTER, [{}])):
            with self.assertRaises(ValueError):
                summarize_usage(roster, rows)


class BudgetTests(unittest.TestCase):
    def test_exact_warning_and_blocking_boundaries(self):
        for cost, warning, blocked in ((79, [], False), (80, ["near_limit"], False),
                                       (99, ["near_limit"], False), (100, ["at_limit"], True),
                                       (101, ["over_budget"], True)):
            actual = budget(replace(EVENT, actual_cost_microusd=cost))
            self.assertEqual(actual["warnings"], warning)
            self.assertIs(actual["blocked"], blocked)
        large = 10 ** 25
        self.assertEqual(budget(replace(EVENT, actual_cost_microusd=large - 1), cap=large,
                                percent=100)["warnings"], [])
        for percent in (0, 101, True, 0.9):
            with self.assertRaises(ValueError):
                budget(EVENT, percent=percent)

    def test_unknown_charge_is_blocking_even_with_a_low_or_zero_estimate(self):
        for estimate in (None, 0, 50, 80, 100, 101):
            result = budget(replace(EVENT, actual_cost_microusd=None, estimated_cost_microusd=estimate))
            self.assertTrue(result["blocked"])
            self.assertIn("cost_unknown", result["warnings"])
            if estimate in (100, 101):
                self.assertIn("forecast_at_limit", result["warnings"])
            elif estimate == 80:
                self.assertIn("forecast_near_limit", result["warnings"])

    def test_lower_bound_over_limit_is_reported_with_missing_charges(self):
        rows = [EVENT, replace(EVENT, event_id="next", actual_cost_microusd=None)]
        result = summarize_usage([LEAD], rows, budget_microusd=60)
        self.assertTrue(result["budget"]["blocked"])
        self.assertEqual(set(result["budget"]["warnings"]), {"cost_unknown", "over_budget"})
        self.assertEqual(result["totals"]["actual_cost_microusd"], dict(known_lower_bound=70, unknown_count=1))
        forecast = summarize_usage([LEAD], rows, budget_microusd=150)
        self.assertIn("forecast_at_limit", forecast["budget"]["warnings"])

    def test_disguising_an_unknown_charge_as_zero(self):
        with self.assertRaises(ValueError):
            replace(EVENT, actual_cost_microusd=0)
        for charge in (None, 1):
            with self.assertRaises(ValueError):
                replace(EVENT, actual_cost_microusd=charge, zero_cost_confirmed=True)
        with self.assertRaises(ValueError):
            replace(EVENT, actual_cost_microusd=0, zero_cost_confirmed=1)
        free = replace(EVENT, actual_cost_microusd=0, zero_cost_confirmed=True)
        self.assertFalse(budget(free)["blocked"])
        self.assertTrue(budget(free, cap=0)["blocked"])
        for field, event in product(("input_tokens", "output_tokens", "cache_hits", "cached_tokens"),
                                    (EVENT, free)):
            result = budget(replace(event, **{field: None}))
            self.assertTrue(result["blocked"])
            self.assertIn("usage_unknown", result["warnings"])

    def test_unknown_timing_is_not_a_billing_estimate(self):
        event = replace(EVENT, wait_ms=None, run_ms=None, estimated_cost_microusd=None)
        self.assertFalse(budget(event)["blocked"])
        self.assertEqual(budget(event)["warnings"], [])
