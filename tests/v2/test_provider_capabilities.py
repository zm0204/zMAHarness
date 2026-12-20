"""Offline probe matrix, receipt replay and recipient-boundary tests."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
from itertools import product
import json
import unittest
from unittest.mock import patch

from mah.provider_capabilities import (
    CapabilityReceipt, Probes, RecipientApproval, Target, assess_capabilities, authorize, issue_receipt,
)


NOW = datetime(2026, 4, 15, 8, 30, 0, 123456, tzinfo=UTC)
TTL = timedelta(hours=6)
TICK = timedelta(microseconds=1)
KINDS = ("subscription_cli", "paid_api", "local_model")
MODES = ("verified_readonly", "verified_restricted_write", "verified_isolated_test")
PASSED = Probes(readonly=True, restricted_write=True, isolated_test=True)


def target(kind="subscription_cli"):
    return Target(kind=kind, recipient="example-model", version="1.0",
                  executable_sha256="a" * 64, environment_sha256="b" * 64,
                  installed=True, authenticated=True, enabled=True, host_write_scope=True,
                  provider_write_scope=True, host_credential_isolation=True,
                  provider_credential_isolation=True)


def seal(current, probes=PASSED):
    return issue_receipt(current, probes, now=NOW, ttl=TTL)


def inspect(current, receipt, now=NOW):
    return assess_capabilities(current, now=now, receipt=receipt, trusted_sha256=receipt.sha256)


def request(current, receipt, mode=MODES[0], data_class="public", approval=None):
    if approval is None:
        approval = RecipientApproval(kind=current.kind, recipient=current.recipient,
                                     data_classes=frozenset({"public"}), accept_api_charges=True)
    return authorize(current, mode=mode, data_class=data_class, approval=approval, now=NOW,
                     receipt=receipt, trusted_sha256=receipt.sha256)


class CapabilityTests(unittest.TestCase):
    def assert_locked(self, status, reason):
        self.assertTrue(status["proposal_only"])
        self.assertFalse(any(status[m] for m in MODES))
        self.assertIn(reason, status["limitations"])

    def test_installed_authenticated_and_enabled_are_different(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                current = Target(kind=kind, recipient="example", installed=True)
                status = assess_capabilities(current, now=NOW)
                self.assertTrue(status["installed"])
                self.assertIsNone(status["authenticated"])
                self.assertFalse(status["enabled"])
                self.assert_locked(status, "enabled_failed")
                self.assert_locked(assess_capabilities(target(kind), now=NOW), "receipt_missing")
                self.assertFalse(authorize(target(kind), mode=MODES[1], data_class="public",
                                           approval=None, now=NOW)["allowed"])

    def test_each_missing_or_failed_control_overrides_a_genuine_receipt(self):
        controls = ("installed", "authenticated", "enabled", "host_write_scope",
                    "provider_write_scope", "host_credential_isolation", "provider_credential_isolation")
        for kind, field, observed in product(KINDS, controls, (None, False)):
            with self.subTest(kind=kind, field=field, observed=observed):
                current = target(kind)
                receipt = seal(current)
                unsafe = replace(current, **{field: observed})
                self.assert_locked(inspect(unsafe, receipt), field + ("_unknown" if observed is None else "_failed"))
                with self.assertRaises(ValueError):
                    seal(unsafe)
                for mode in MODES:
                    response = request(unsafe, receipt, mode)
                    self.assertFalse(response["allowed"])
                    self.assertEqual(response["mode"], "proposal_only")

    def test_all_probe_permutations_for_each_kind_and_requested_mode(self):
        outcomes = (True, False, None)
        for kind, read, write, isolated in product(KINDS, outcomes, outcomes, outcomes):
            with self.subTest(kind=kind, read=read, write=write, isolated=isolated):
                current = target(kind)
                receipt = seal(current, Probes(readonly=read, restricted_write=write, isolated_test=isolated))
                status = inspect(current, receipt)
                self.assertTrue(status["receipt_valid"])
                self.assertIs(status["proposal_only"], read is not True)
                for index, mode in enumerate(MODES):
                    expected = all((read, write, isolated)[:index + 1])
                    self.assertIs(status[mode], expected)
                    decision = request(current, receipt, mode)
                    self.assertIs(decision["allowed"], expected)
                    self.assertEqual(decision["mode"], mode if expected else "proposal_only")

    def test_no_permission_derived_from_a_truthy_status_or_an_arbitrary_mode(self):
        current = target()
        for mode in ("installed", "enabled", "authenticated", "receipt_valid", "proposal_only", "write", None):
            self.assertFalse(request(current, seal(current), mode)["allowed"])
        for value in ("true", 1, 0, {}, []):
            with self.assertRaises(ValueError):
                replace(current, provider_credential_isolation=value)
            with self.assertRaises(ValueError):
                replace(PASSED, restricted_write=value)
        with self.assertRaises(ValueError):
            target("unclassified")
        with self.assertRaises(ValueError):
            replace(current, recipient=" ")

    def test_incomplete_fingerprints_cannot_be_issued_or_replayed(self):
        current = target()
        for field, invalid in (("version", ""), ("version", None), ("executable_sha256", "x" * 64),
                               ("environment_sha256", "a" * 63), ("environment_sha256", None)):
            broken = replace(current, **{field: invalid})
            self.assert_locked(inspect(broken, seal(current)), field + "_unknown")
            with self.assertRaises(ValueError):
                seal(broken)

    def test_drift_and_receipt_transplant(self):
        current = target()
        receipt = seal(current)
        for field, changed in (("kind", "paid_api"), ("recipient", "alternative"), ("version", "1.1"),
                               ("executable_sha256", "c" * 64), ("environment_sha256", "d" * 64)):
            with self.subTest(field=field):
                drifted = replace(current, **{field: changed})
                self.assert_locked(inspect(drifted, receipt), "receipt_or_target_changed")
                self.assertFalse(request(drifted, receipt, MODES[1])["allowed"])
                self.assertTrue(request(drifted, seal(drifted), MODES[1])["allowed"])

    def test_validity_is_half_open_and_utc_normalized(self):
        current = target()
        receipt = seal(current)
        self.assert_locked(inspect(current, receipt, NOW - TICK), "receipt_not_yet_valid")
        for moment in (NOW, NOW + TTL - TICK):
            self.assertTrue(inspect(current, receipt, moment)[MODES[-1]])
        for moment in (NOW + TTL, NOW + TTL + TICK, NOW + timedelta(days=365)):
            self.assert_locked(inspect(current, receipt, moment), "receipt_expired")
        offset = NOW.astimezone(timezone(timedelta(hours=-7)))
        self.assertEqual(receipt, issue_receipt(current, PASSED, now=offset, ttl=TTL))
        for ttl in (timedelta(), -TICK, 1, None):
            with self.assertRaises(ValueError):
                issue_receipt(current, PASSED, now=NOW, ttl=ttl)
        with self.assertRaises(ValueError):
            inspect(current, receipt, NOW.replace(tzinfo=None))

    def test_only_fixed_schema_and_hashes_cross_the_receipt_boundary(self):
        secret = "Bearer synthetic-provider-secret"
        path = "X:/synthetic/private/profile"
        current = replace(target(), recipient=secret, version=path)
        receipt = seal(current)
        raw = receipt.canonical_json
        self.assertNotIn(secret.encode(), raw)
        self.assertNotIn(path.encode(), raw)
        self.assertEqual(receipt.sha256, sha256(raw).hexdigest())
        body = json.loads(raw)
        self.assertEqual(set(body), {"schema", "kind", "target_sha256", "issued_at", "expires_at", "probes"})
        self.assertEqual(raw, json.dumps(body, sort_keys=True, separators=(",", ":")).encode())
        self.assertEqual(body["issued_at"], NOW.isoformat())
        self.assertEqual(body["expires_at"], (NOW + TTL).isoformat())
        with self.assertRaises(TypeError):
            Probes(raw_output=secret)
        for changes in ({"kind": secret}, {"installed": secret}, {"executable_sha256": path}):
            with self.assertRaises(ValueError) as failed:
                seal(replace(current, **changes))
            self.assertNotIn(secret, str(failed.exception))
            self.assertNotIn(path, str(failed.exception))

    def test_missing_pin_or_rehashed_promotion_is_not_trusted(self):
        current = target()
        limited = seal(current, Probes(readonly=True))
        elevated = seal(current)
        for receipt, pin in ((elevated, None), (elevated, limited.sha256),
                             (replace(elevated, sha256=limited.sha256), limited.sha256),
                             ({"sha256": limited.sha256}, limited.sha256)):
            status = assess_capabilities(current, now=NOW, receipt=receipt, trusted_sha256=pin)
            self.assert_locked(status, "receipt_untrusted")

    def test_bad_schema_is_rejected_even_with_matching_digest(self):
        current = target()
        raw = seal(current).canonical_json
        for bad in (b"null", b"{}", b"{", b"\xff", raw + b" ", raw.replace(b"true", b"1"),
                    b'{"secret":"synthetic",' + raw[1:], b'{"kind":"paid_api",' + raw[1:],
                    raw.replace(b"readonly", b"unexpected")):
            receipt = CapabilityReceipt(bad, sha256(bad).hexdigest())
            self.assertTrue(inspect(current, receipt)["proposal_only"])


class RecipientTests(unittest.TestCase):
    def test_kind_and_exact_recipient_must_match_even_with_a_new_valid_receipt(self):
        for source, dest in product(KINDS, repeat=2):
            original = target(source)
            approval = RecipientApproval(kind=source, recipient=original.recipient,
                                         data_classes=frozenset({"internal"}), accept_api_charges=True)
            for name in (original.recipient, "other"):
                current = replace(target(dest), recipient=name)
                decision = request(current, seal(current), data_class="internal", approval=approval)
                self.assertIs(decision["allowed"], source == dest and name == original.recipient)

    def test_data_class_floor_and_paid_api_consent(self):
        for kind, warning in zip(KINDS, ("consumes_subscription_quota", "metered_api_charges",
                                        "local_resource_usage")):
            current = target(kind)
            approval = RecipientApproval(kind=kind, recipient=current.recipient,
                                         data_classes=frozenset({"public"}))
            decision = request(current, seal(current), approval=approval)
            self.assertEqual(decision["warnings"], [warning])
            self.assertIs(decision["allowed"], kind != "paid_api")
            if kind == "paid_api":
                self.assertIn("api_charges_not_approved", decision["reasons"])
            for data_class in ("internal", "restricted", "credentials", "unknown", None):
                denied = request(current, seal(current), data_class=data_class)
                self.assertIn("data_class_not_approved", denied["reasons"])
                self.assertFalse(denied["allowed"])
            with self.assertRaises(ValueError):
                replace(approval, data_classes=frozenset({"credentials"}))
            with self.assertRaises(ValueError):
                replace(approval, accept_api_charges=1)
            if kind == "local_model":
                private = replace(approval, data_classes=frozenset({"restricted"}))
                self.assertTrue(request(current, seal(current), data_class="restricted", approval=private)["allowed"])
            else:
                with self.assertRaises(ValueError):
                    replace(approval, data_classes=frozenset({"restricted"}))

    def test_no_side_effects(self):
        with patch("builtins.open", side_effect=AssertionError), patch("socket.socket", side_effect=AssertionError), \
                patch("subprocess.Popen", side_effect=AssertionError):
            self.assertTrue(request(target(), seal(target()))["allowed"])
