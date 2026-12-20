"""Offline selection matrices. Offers and quotas are explicit, synthetic snapshots."""
from dataclasses import replace
from itertools import combinations, permutations, product
import unittest
from unittest.mock import patch

from mah.team_graph import Job, Plan, digest
from mah.team_route import CAPABILITIES, EFFORTS, Offer, Quota, Request, Work, route
from mah.team_schedule import Denied, Dispatch, Grant, Limits, Schedule, Usage


GOOD = Work(3, 60, 25, 5, 8)
HOST = Offer("writer", "claude", "claude-print", "approved", "host", "claude",
             "subscription", "economy", EFFORTS, CAPABILITIES, ("helper",))
OTHER = replace(HOST, family="gemini", model="analyst", aliases=("critic",), pool="agy:gemini",
                provider="alternate", recipient="second", cost="premium")
SELF = replace(HOST, family="gpt", model="local-gpt", aliases=("assistant",), pool="chatgpt")
DEV = Request("codex", "chatgpt", "delegate_implement", "directory-v1", frozenset({"approved", "second"}))
READ = replace(DEV, task="review", workspace="bundle")
AUTO = replace(DEV, trigger="T4", t4_enabled=True, cheap_verification=True)
WINDOW = Quota("chatgpt", "ok", 1800, 70, "app_server", 900)
HEALTHY = Quota("claude", "ok", 1200)
QUOTAS = (WINDOW, HEALTHY, Quota("agy:gemini", "ok", 1200))


def choose(req=DEV, offers=(HOST,), quotas=QUOTAS, work=GOOD, now=1000):
    return route(req, work, offers, quotas, now=now)


class RoutingTests(unittest.TestCase):
    def test_benefit_threshold_and_refusal_always_continue_locally(self):
        for work in (replace(GOOD, declined=True), replace(GOOD, solo=1)):
            self.assertEqual(choose(offers=None, quotas=None, work=work).action, "controller")
        for parts, serial, parallel, cost, verify, decline in product(
                range(4), range(5), range(4), range(3), range(3), (False, True)):
            work = Work(parts, serial, parallel, cost, verify, decline)
            result = choose(AUTO, work=work)
            expected = parts >= 2 and serial > parallel + cost + verify and not decline
            self.assertEqual(result.action, "propose" if expected else "controller")
            self.assertEqual(result.choice is not None, expected)
            if decline:
                self.assertEqual(result.reasons, ("declined",))

    def test_capability_power_set_with_receiver_and_cost_filters(self):
        universe = sorted(CAPABILITIES)
        for count in range(len(universe) + 1):
            for subset in combinations(universe, count):
                caps = frozenset(subset)
                for task, workspace, tests, allowed, cost, maximum in product(
                        ("review", "second_opinion", "research", "delegate_implement"),
                        ("bundle", "directory-v1"), (True, False), (True, False),
                        ("economy", "premium", None), ("economy", "premium")):
                    req = replace(DEV, task=task, workspace=workspace, isolated_test=tests,
                                  recipients=DEV.recipients if allowed else frozenset(), max_cost=maximum)
                    result = choose(req, (replace(HOST, capabilities=caps, cost=cost),))
                    needs_write = task == "delegate_implement"
                    possible = (allowed and cost is not None and (maximum == "premium" or cost == "economy")
                                and "read" in caps and workspace in caps
                                and (not needs_write or "write" in caps)
                                and (not tests or "isolated_test" in caps)
                                and (workspace != "bundle" or not (needs_write or tests)))
                    self.assertEqual(result.choice is not None, possible, (req, subset, cost))

    def test_builtin_adapters_cannot_be_upgraded_by_offers(self):
        for adapter in ("codex-exec", "agy-print", "openai-api", "gui-terra", "fake", "claude-print", "custom-cli"):
            offer = replace(HOST, adapter=adapter) if adapter != "openai-api" else replace(
                HOST, adapter=adapter, model="host:writer", billing="local")
            self.assertEqual(choose(READ, (offer,)).choice is not None,
                             adapter not in ("fake", "gui-terra", "custom-cli"))
            self.assertEqual(choose(DEV, (offer,)).choice is not None, adapter == "claude-print")
            self.assertEqual(choose(replace(DEV, isolated_test=True), (offer,)).choice is not None,
                             adapter == "claude-print")
        no_iso = replace(HOST, capabilities=CAPABILITIES - {"isolated_test"})
        self.assertIsNone(choose(replace(DEV, isolated_test=True), (no_iso,)).choice)
        refused = replace(HOST, adapter="agy-print", model="Gemini-Pro-Orchestrator-next")
        self.assertIn("refused_model", choose(READ, (refused,)).reasons)
        embed = replace(HOST, adapter="openai-api", model="host:text-embedding-3-small", billing="local")
        self.assertIn("refused_model", choose(READ, (embed,)).reasons)
        self.assertIn("refused_model", choose(READ, (replace(HOST, status="refused"),)).reasons)

    def test_effort_levels_limits_and_no_downgrade(self):
        for level, ceiling, requested, offered in product(("light", "standard", "deep"),
                                                          EFFORTS, (None, *EFFORTS), EFFORTS):
            req = replace(READ, effort=requested, max_effort=ceiling, level=level)
            selected = choose(req, (replace(HOST, efforts=(offered,)),))
            expected = requested or {"light": "low", "standard": "medium", "deep": "high"}[level]
            possible = (EFFORTS.index(expected) <= EFFORTS.index(offered) <= EFFORTS.index(ceiling)
                        and (not requested or requested == offered))
            if possible:
                self.assertEqual(selected.choice.effort, offered)
            else:
                self.assertIn("effort_unavailable", selected.reasons)
        self.assertEqual(choose().choice.effort, "medium")
        self.assertEqual(choose(replace(DEV, level="deep")).choice.effort, "high")

    def test_same_family_is_shared_even_with_another_declared_pool(self):
        different_label = replace(SELF, pool="extra")
        for controller in ("gpt", "codex", "CODEX", "local-gpt", "assistant"):
            req = replace(DEV, controller=controller)
            quotas = (*QUOTAS, Quota("extra", "ok"))
            choice = choose(req, (different_label,), quotas).choice
            self.assertTrue(choice.shared_pool)
            self.assertFalse(choice.heterogeneous)
            self.assertEqual(choice.effective_pool, "chatgpt")
            for phrase in ("同家族", "同額度池", "不省主控額度", "沒有異質視角"):
                self.assertIn(phrase, choice.notices[0])
            for pool in ("extra", "chatgpt"):
                denied = choose(req, (different_label,), (*quotas, Quota(pool, "cooling")))
                self.assertIn("cooling", denied.reasons)
        self.assertIsNone(choose(AUTO, (different_label,)).choice)
        shared = replace(OTHER, pool="chatgpt")
        choice = choose(DEV, (shared,)).choice
        self.assertTrue(choice.heterogeneous and choice.shared_pool)
        self.assertIn("共用", choice.notices[0])
        self.assertIsNone(choose(AUTO, (shared,)).choice)

    def test_heterogeneity_first_for_reviews_and_cost_first_for_development(self):
        for offers in permutations((SELF, OTHER)):
            for task in ("review", "second_opinion"):
                self.assertEqual(choose(replace(READ, task=task), offers).choice.offer, OTHER)
            self.assertEqual(choose(DEV, offers).choice.offer, SELF)
            self.assertEqual(choose(DEV, offers, (*QUOTAS, Quota("chatgpt", "tight"))).choice.offer, OTHER)
        self.assertEqual(choose(DEV, (HOST, OTHER), (Quota("agy:gemini", "ok"),)).choice.offer, OTHER)
        self.assertIn("未知", choose(DEV, quotas=()).choice.notices[0])
        self.assertIn("吃緊", choose(DEV, quotas=(Quota("claude", "ok", 2000, 98),)).choice.notices[0])

    def test_explicit_model_no_substitution_or_unapproved_paid_fallback(self):
        pinned = replace(DEV, target="HELPER")
        cases = ((dict(capabilities=frozenset()), "missing:write"),
                 (dict(recipient="outside"), "recipient_denied"),
                 (dict(available=False), "unavailable"),
                 (dict(cost=None), "unknown_cost"),
                 (dict(efforts=("low",)), "effort_unavailable"),
                 (dict(billing="cloud_api"), "paid_provider_requires_pin"))
        for changes, reason in cases:
            result = choose(pinned, (replace(HOST, **changes), OTHER))
            self.assertIn(reason, result.reasons)
            self.assertIsNone(result.choice)
        self.assertIsNone(choose(replace(pinned, adapter="different"), (HOST, OTHER)).choice)
        self.assertIn("cooling", choose(pinned, (HOST, OTHER), (Quota("claude", "cooling"),)).reasons)
        manual = replace(HOST, status="selectable")
        self.assertIsNone(choose(DEV, (manual,)).choice)
        self.assertIsNone(choose(replace(DEV, target="claude"), (manual,)).choice)
        self.assertEqual(choose(pinned, (manual,)).choice.offer, manual)

    def test_paid_provider_requires_exact_pair_and_no_redirect(self):
        cloud = replace(HOST, billing="cloud_api", adapter="openai-api", model="host:writer")
        redirected = replace(cloud, provider="rival", model="rival:writer")
        for provider, recipient in product((None, "host", "rival"), (None, "approved", "second")):
            req = replace(READ, target="host:writer", provider=provider, recipient=recipient)
            result = choose(req, (cloud, redirected, OTHER))
            if (provider, recipient) == ("host", "approved"):
                self.assertEqual(result.choice.offer, cloud)
                self.assertIn("計費", result.choice.notices[0])
            else:
                self.assertIsNone(result.choice)
        self.assertIsNone(choose(READ, (cloud,)).choice)
        pinned = replace(READ, provider="host", recipient="approved")
        self.assertIsNone(choose(pinned, (replace(cloud, available=False), redirected, OTHER)).choice)
        with self.assertRaises(ValueError):
            replace(cloud, provider="rival")

    def test_endpoint_ambiguity_survives_filtering(self):
        req = replace(READ, target="writer")
        for change in (dict(provider="different"), dict(recipient="outside"),
                       dict(adapter="another"), dict(billing="cloud_api")):
            alt = replace(HOST, available=False, **change)
            for offers in permutations((HOST, alt)):
                result = choose(req, offers)
                self.assertEqual(result.action, "clarify")
                self.assertIn("ambiguous_endpoint", result.reasons)
        pinned = replace(req, provider="host", recipient="approved")
        self.assertEqual(choose(pinned, (HOST, replace(HOST, recipient="second"))).choice.offer, HOST)

    def test_cross_family_collisions_before_any_filters(self):
        # Family vs ID, family vs alias, alias vs ID, ID vs ID, alias vs alias.
        cases = (
            ("gpt", replace(HOST, model="gpt")), ("codex", replace(HOST, aliases=("CODEX",))),
            ("Gemini", replace(HOST, aliases=("gemini",))), ("analyst", replace(HOST, aliases=("ANALYST",))),
            ("critic", replace(HOST, model="critic")), ("analyst", replace(HOST, model="analyst")),
            ("critic", replace(HOST, aliases=("Critic",))),
        )
        for (token, clash), trigger, role, status in product(
                cases, ("auto", "T4", "T5"), ("controller", "target"), ("refused", "recommended")):
            req = replace(AUTO, trigger=trigger, allow_unknown_t5=True, adapter="claude-print",
                          provider="alternate", recipient="second", **{role: token})
            for offers in permutations((replace(clash, status=status, available=False), OTHER)):
                result = choose(req, offers)
                self.assertEqual(result.action, "clarify", (token, role))
                self.assertIn(role + ":ambiguous_family", result.reasons)
                if req.controller == req.target:
                    self.assertEqual(result.reasons, ("controller:ambiguous_family", "target:ambiguous_family"))
        custom = replace(OTHER, family="custom")
        shadow = replace(HOST, aliases=("CUSTOM",))
        self.assertEqual(choose(replace(READ, controller="custom"), (custom, shadow)).action, "clarify")
        self.assertEqual(choose(replace(DEV, target="claude")).choice.offer, HOST)
        self.assertEqual(choose(replace(DEV, target="gemini")).action, "controller")

    def test_unknown_id_is_never_automatic_and_manual_exception_is_narrow(self):
        unknown = replace(HOST, model="experimental", family=None, status="unclassified", aliases=())
        pinned = replace(READ, target=unknown.model, recipient="approved", provider="host", adapter="claude-print",
                         effort="low", trigger="T5", allow_unknown_t5=True)
        for trigger, allowed, role in product(("auto", "T4", "T5"), (False, True), ("controller", "target")):
            req = replace(pinned, controller="unknown" if role == "controller" else "codex",
                          target=HOST.model if role == "controller" else unknown.model,
                          trigger=trigger, allow_unknown_t5=allowed)
            result = choose(req, (unknown, HOST))
            if allowed and trigger == "T5":
                self.assertFalse(result.choice.heterogeneous)
                self.assertIsNone(result.choice.shared_pool)
                self.assertIn("未分級", result.choice.notices[0])
            else:
                self.assertEqual(result.action, "clarify")
        for field in ("target", "provider", "adapter", "recipient", "effort"):
            self.assertIsNone(choose(replace(pinned, **{field: None}), (unknown,)).choice)
        self.assertIsNone(choose(replace(pinned, target="missing"), (unknown,)).choice)
        self.assertIsNone(choose(replace(pinned, task="delegate_implement", workspace="directory-v1"),
                                 (unknown,)).choice)
        self.assertIsNone(choose(replace(READ, controller="other")).choice)
        self.assertIsNone(choose(AUTO, (unknown,)).choice)
        self.assertIsNone(choose(replace(AUTO, controller="nobody", allow_unknown_t5=True)).choice)
        self.assertIsNone(choose(replace(pinned, controller="unknown", target="claude")).choice)
        # Cross-module review #5: unclassified ID colliding with known alias or family MUST trigger ambiguous_family,
        # and unknown controller with a known alias target (not family) still resolves.
        known_sonnet = replace(HOST, model="claude-sonnet-5-5-low", aliases=("sonnet",), adapter="agy-print")
        clash_sonnet = replace(known_sonnet, model="sonnet", family=None, status="unclassified", aliases=())
        req_t5 = replace(READ, trigger="T5", allow_unknown_t5=True, target="sonnet",
                         provider="host", recipient="approved", adapter="agy-print", effort="low")
        res_clash = choose(req_t5, (known_sonnet, clash_sonnet))
        self.assertEqual(res_clash.action, "clarify")
        self.assertIn("target:ambiguous_family", res_clash.reasons)
        clash_family = replace(HOST, model="claude", family=None, status="unclassified", available=False, aliases=())
        res_fam = choose(replace(READ, controller="claude"), (clash_family, OTHER))
        self.assertEqual(res_fam.action, "clarify")
        self.assertIn("controller:ambiguous_family", res_fam.reasons)
        res_alias = choose(replace(pinned, controller="unknown", target="helper"), (unknown, HOST))
        self.assertEqual(res_alias.action, "propose")
        self.assertEqual(res_alias.choice.offer, HOST)

    def test_automatic_or_alias_expansion_cannot_return_ambiguous_id(self):
        collision = replace(OTHER, aliases=("writer",), available=False)
        for req in (DEV, AUTO, replace(DEV, target="helper")):
            result = choose(req, (HOST, collision))
            self.assertEqual(result.action, "clarify")
            self.assertIn("target:ambiguous_family", result.reasons)

    def test_controller_trigger_windows_and_worker_cooldown_matrix(self):
        for percent, reset, age, trusted, state, same, enabled, cheap in product(
                (69, 70, 100), (1000, 1001), (0, 600, 601, -1), (True, False),
                ("ok", "tight", "cooling", "exhausted", "unknown"), (True, False), (True, False), (True, False)):
            req = replace(AUTO, t4_enabled=enabled, cheap_verification=cheap)
            snapshot = replace(WINDOW, used_percent=percent, until=reset, observed=1000-age,
                               source="app_server" if trusted else "untrusted")
            candidate = SELF if same else HOST
            result = choose(req, (candidate,), (snapshot, Quota(candidate.pool, state)))
            expected = (percent >= 70 and reset > 1000 and 0 <= age <= 600 and trusted and state == "ok"
                        and not same and enabled and cheap)
            self.assertEqual(result.choice is not None, expected, (snapshot, state, same, enabled, cheap))
        for bad in (dict(pool="other"), dict(until=None), dict(model="writer"), dict(observed=None),
                    dict(state="unknown"), dict(used_percent=None)):
            self.assertIsNone(choose(AUTO, quotas=(replace(WINDOW, **bad), HEALTHY)).choice)
        for req in (replace(AUTO, controller="gemini"), replace(AUTO, controller_pool="other"),
                    replace(AUTO, t4_threshold=71)):
            self.assertIsNone(choose(req).choice)
        self.assertIsNone(choose(AUTO, quotas=()).choice)

    def test_scoped_quota_and_reset_boundaries(self):
        for state in ("cooling", "exhausted"):
            for name in ("helper", "writer", None):
                block = Quota("claude", state, until=1001, model=name)
                self.assertIsNone(choose(DEV, quotas=(*QUOTAS, block)).choice)
                self.assertIsNotNone(choose(AUTO, quotas=(*QUOTAS, block), now=1001).choice)
                unrelated = replace(block, model="different")
                self.assertIsNotNone(choose(AUTO, quotas=(*QUOTAS, unrelated)).choice)
        self.assertIsNone(choose(DEV, quotas=(replace(HEALTHY, used_percent=100),)).choice)
        self.assertEqual(Quota("pool", "ok", until=1000).effective(1000), "unknown")
        self.assertEqual(Quota("pool", "ok", observed=1200).effective(1000), "unknown")
        self.assertEqual(choose(READ, (replace(HOST, billing="local"),), ()).choice.quota, "ok")

    def test_invalid_inputs_fail_closed(self):
        for value in (-1, True, 101, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                replace(WINDOW, used_percent=value)
        for change in (dict(allow_unknown_t5="false"), dict(t4_threshold=0), dict(recipients=["approved"]),
                       dict(level="highest"), dict(controller="  "), dict(max_cost="free"),
                       dict(workspace="raw"), dict(trigger="anything")):
            with self.assertRaises(ValueError):
                replace(DEV, **change)
        for change in (dict(model="../writer"), dict(adapter="CODEX-EXEC"), dict(billing="free"),
                       dict(cost=0), dict(available=1),
                       dict(capabilities=frozenset({"shell"})), dict(efforts=("none",))):
            with self.assertRaises(ValueError):
                replace(HOST, **change)
        with self.assertRaises(ValueError):
            replace(WINDOW, state="maybe")
        with self.assertRaises(ValueError):
            replace(GOOD, overhead=-1)
        with self.assertRaises(ValueError):
            choose(offers=[None])
        with self.assertRaises(ValueError):
            choose(work=None)
        with self.assertRaises(ValueError):
            choose(quotas=[None])

    def test_proposal_binding_and_no_ambient_access(self):
        def forbidden(*args, **kwargs):
            raise AssertionError("unexpected I/O")

        for name in ("subprocess.Popen", "socket.socket", "os.getenv", "builtins.open", "io.open"):
            self.enterContext(patch(name, side_effect=forbidden))
        chosen = choose().choice
        task = digest(("work", chosen, ("lib/a", "modify")))
        plan = Plan("lead", ("east", "west"), (Job("build", "east", task, writes=("lib/a",)),),
                    digest("snapshot"))
        bounds = Limits(3, 2, 60, Usage(90, 90, 90))
        grant = Grant("approved", plan, 0, bounds, tuple((p, bounds) for p in ("lead", "east", "west")))
        state = Schedule.open(grant)
        launch = Dispatch(grant.sha256, "build", "first", task, Usage(30, 30, 30))
        self.assertEqual(state.start(launch, now=1).totals().dispatches, 1)
        for changed in (replace(chosen, effort="high"), replace(chosen, offer=OTHER)):
            attempt = replace(launch, request_sha256=digest(("work", changed, ("lib/a", "modify"))))
            with self.assertRaisesRegex(Denied, "scope_changed"):
                state.start(attempt, now=1)
