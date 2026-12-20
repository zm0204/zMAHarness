"""Retention locks use only synthetic index entries and explicit times."""
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
from itertools import product
import json
import unittest
from unittest.mock import patch

from mah.task_retention import (
    AUDIT_KINDS, DETAIL_KINDS, REFERENCE_KINDS, IndexItem, TaskState, canonical_json,
    cleanup_plan, verify_cleanup_plan,
)


NOW = datetime(2026, 5, 10, 15, 25, 17, 654321, tzinfo=UTC)
TICK = timedelta(microseconds=1)
WINDOW = timedelta(days=30)
TASK = TaskState(task_id="example", finished=True, finished_at=NOW - WINDOW - TICK,
                 accepted=True, pending_objections=False, pending_handoff=False,
                 writeback_state="applied", evidence_complete=True)


def entry(kind, state=None, *, name=None, expiry=None):
    key = kind if name is None else name
    return IndexItem(task_id=TASK.task_id, item_id=key, kind=kind, state=state, expires_at=expiry,
                     sha256=sha256(key.encode()).hexdigest(), verified=True)


INDEX = (
    entry("goal"), entry("constraints"), entry("authorization_scope"), entry("decision"),
    entry("objection", "resolved"), entry("ruling"), entry("delivery_receipt"),
    entry("acceptance_receipt", "accepted"), entry("writeback_result"),
    entry("handoff", "completed"), entry("workspace_snapshot"), entry("imported_context"),
    entry("writeback_backup", "applied"), entry("discussion"), entry("temporary_log"),
    entry("temporary_candidate", expiry=NOW - TICK),
)


def change(selected, **updates):
    return [replace(item, **updates) if item.kind == selected else item for item in INDEX]


def without(*kinds):
    return [item for item in INDEX if item.kind not in kinds]


def review(task=TASK, items=INDEX, now=NOW):
    return cleanup_plan(task, items, now=now)


class RetentionTests(unittest.TestCase):
    def assert_protected(self, plan, *reasons):
        self.assertTrue(plan["dry_run"])
        self.assertTrue(plan["protected"])
        self.assertEqual(plan["candidate_ids"], [])
        self.assertTrue(set(reasons) <= set(plan["reasons"]), plan["reasons"])
        self.assertTrue(all(item["disposition"] == "protected" for item in plan["items"]))

    def test_partition_and_retained_hashes(self):
        plan = review()
        self.assertTrue(plan["dry_run"])
        self.assertFalse(plan["protected"])
        self.assertEqual(plan["reasons"], [])
        self.assertEqual(plan["candidate_ids"], ["discussion", "temporary_candidate", "temporary_log"])
        by_kind = {row["kind"]: row for row in plan["items"]}
        self.assertEqual(len(by_kind), len(INDEX))
        self.assertEqual(set(by_kind), AUDIT_KINDS | REFERENCE_KINDS | DETAIL_KINDS)
        for original in INDEX:
            row = by_kind[original.kind]
            self.assertEqual(row["sha256"], original.sha256)
            if original.kind in AUDIT_KINDS:
                self.assertEqual((row["retention"], row["disposition"]), ("audit", "retain"))
            if original.kind in REFERENCE_KINDS:
                self.assertEqual((row["retention"], row["disposition"]), ("reference", "retain"))
        for kind in AUDIT_KINDS | REFERENCE_KINDS:
            plan = review(items=change(kind, expires_at=NOW - 5 * WINDOW))
            self.assertNotIn(kind, plan["candidate_ids"])

    def test_exact_elapsed_boundary_and_time_zone_equivalence(self):
        for age in (timedelta(), WINDOW - TICK, WINDOW):
            self.assert_protected(review(replace(TASK, finished_at=NOW - age)), "retention_window")
        self.assertFalse(review(replace(TASK, finished_at=NOW - WINDOW - TICK))["protected"])
        shifted = TASK.finished_at.astimezone(timezone(timedelta(hours=9)))
        self.assertEqual(review(), review(replace(TASK, finished_at=shifted),
                                          now=NOW.astimezone(timezone(timedelta(hours=-8)))))
        self.assert_protected(review(replace(TASK, finished_at=NOW + TICK)), "finished_in_future")
        underflow = datetime.min.replace(tzinfo=timezone(timedelta(hours=1)))
        for end in (None, NOW.replace(tzinfo=None), "yesterday", underflow):
            self.assert_protected(review(replace(TASK, finished_at=end)), "finished_at_unknown")
        with self.assertRaises(ValueError):
            review(now=NOW.replace(tzinfo=None))

    def test_expiry_is_an_independent_hold_and_cannot_shorten_task_window(self):
        for expiry in (NOW, NOW + TICK):
            plan = review(items=change("temporary_candidate", expires_at=expiry))
            self.assertFalse(plan["protected"])
            self.assertEqual(plan["candidate_ids"], ["discussion", "temporary_log"])
        self.assertNotIn("discussion", review(items=change("discussion", expires_at=NOW))["candidate_ids"])
        for expiry in (None, NOW.replace(tzinfo=None)):
            self.assert_protected(review(items=change("temporary_candidate", expires_at=expiry)), "expiry_unknown")
        early = replace(TASK, finished_at=NOW - WINDOW)
        self.assert_protected(review(early, change("temporary_candidate", expires_at=NOW - WINDOW)),
                              "retention_window")

    def test_all_task_lock_combinations(self):
        states = ("applied", "preparing", "applying", "recovery_required", None)
        for flags in product((False, True), repeat=5):
            active, unaccepted, dispute, handoff, incomplete = flags
            for state in states:
                with self.subTest(flags=flags, state=state):
                    task = replace(TASK, finished=not active, accepted=not unaccepted, pending_objections=dispute,
                                   pending_handoff=handoff, evidence_complete=not incomplete, writeback_state=state)
                    plan = review(task)
                    expected = {code for code, on in zip(
                        ("task_in_progress", "acceptance_pending", "unresolved_objection",
                         "handoff_pending", "evidence_incomplete"), flags) if on}
                    if state != "applied":
                        expected.add("writeback_" + (state or "state_unknown"))
                    self.assertEqual(plan["reasons"], sorted(expected))
                    if expected:
                        self.assert_protected(plan, *expected)
                    else:
                        self.assertFalse(plan["protected"])

    def test_missing_and_pseudo_boolean_state_is_unknown(self):
        self.assert_protected(review(TaskState(task_id=TASK.task_id)), "evidence_complete_unknown",
                              "writeback_state_unknown", "pending_handoff_unknown")
        for key, value in product(("finished", "accepted", "pending_objections", "pending_handoff",
                                   "evidence_complete"), (None, 0, 1, "false", "unknown")):
            with self.subTest(key=key, value=value):
                self.assert_protected(review(replace(TASK, **{key: value})), key + "_unknown")
        for state in ("done", "", "APPLIED", "unknown", True, {}):
            self.assert_protected(review(replace(TASK, writeback_state=state)), "writeback_state_unknown")

    def test_pending_index_overrides_supposedly_clean_task(self):
        pending = (entry("handoff", "pending", name="another_handoff"),
                   entry("objection", "open", name="disputed"),
                   entry("acceptance_receipt", "rejected", name="rejected"))
        for state in ("preparing", "applying", "recovery_required"):
            items = INDEX + pending + (entry("writeback_backup", state, name="backup"),)
            self.assert_protected(review(items=items), "handoff_pending", "unresolved_objection",
                                  "acceptance_pending", "writeback_" + state)
        for kind in ("handoff", "objection", "acceptance_receipt", "writeback_backup"):
            for state in (None, "unrecognized"):
                self.assert_protected(review(items=change(kind, state=state)), kind + "_state_unknown")
        self.assert_protected(review(items=change("temporary_log", state="force")), "unexpected_item_state")

    def test_required_audit_evidence_and_conditional_writeback(self):
        for kind in ("goal", "constraints", "authorization_scope", "ruling", "acceptance_receipt", "writeback_result"):
            self.assert_protected(review(items=without(kind)), "missing_" + kind)
        self.assert_protected(review(items=[]), "missing_acceptance_receipt")
        no_write = replace(TASK, writeback_state="not_applicable")
        self.assert_protected(review(no_write), "writeback_state_conflict")
        plan = review(no_write, without("writeback_backup", "writeback_result", "ruling", "objection"))
        self.assertFalse(plan["protected"])
        for state in ("rolled_back", "restored"):
            self.assert_protected(review(items=change("writeback_backup", state=state)), "writeback_state_conflict")
            self.assertFalse(review(replace(TASK, writeback_state=state),
                                    change("writeback_backup", state=state))["protected"])

    def test_invalid_or_missing_evidence_protects_all_other_items(self):
        for kind, field, invalid in product(("goal", "handoff", "discussion"), ("verified", "sha256"),
                                            (None, False, 1, "true", "g" * 64)):
            with self.subTest(kind=kind, field=field, invalid=invalid):
                self.assert_protected(review(items=change(kind, **{field: invalid})), "unverified_evidence")
        for kind in (None, "unknown", "temp", "temporary-log"):
            self.assert_protected(review(items=change("discussion", kind=kind)), "unknown_item_kind")

    def test_aliases_foreign_records_and_ambiguous_identity(self):
        self.assert_protected(review(items=change("discussion", task_id="elsewhere")), "foreign_task")
        self.assert_protected(review(items=change("discussion", sha256=INDEX[0].sha256)),
                              "retained_content_overlap")
        for alias in ("goal", "GOAL"):
            self.assert_protected(review(items=change("discussion", item_id=alias)), "duplicate_item_id")
        for invalid in ("", "..", "../project", "X:/folder", "log\n", "a" * 129):
            with self.assertRaises(ValueError):
                entry("discussion", name=invalid)
        with self.assertRaises(ValueError):
            review(items=[{"path": "project"}])

    def test_canonical_round_trip_independent_of_order(self):
        plan = review()
        self.assertEqual(plan, review(items=reversed(INDEX)))
        unsigned = plan.copy()
        digest = unsigned.pop("sha256")
        raw = json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(raw, canonical_json(unsigned))
        self.assertEqual(sha256(raw).hexdigest(), digest)
        self.assertTrue(verify_cleanup_plan(json.loads(canonical_json(plan)), TASK, iter(INDEX), now=NOW))
        duplicates = INDEX + (replace(INDEX[0], kind="temporary_log"),)
        self.assertEqual(review(items=duplicates), review(items=reversed(duplicates)))

    def test_mutation_even_with_fresh_hash_cannot_authorize_removal(self):
        locked = replace(TASK, pending_handoff=True, writeback_state="recovery_required")
        original = review(locked)
        for key, value in (("dry_run", False), ("dry_run", 1), ("protected", False),
                           ("reasons", []), ("candidate_ids", ["goal"]), ("retention_days", 0),
                           ("force", True), ("items", [])):
            changed = {**original, key: value}
            self.assertFalse(verify_cleanup_plan(changed, locked, INDEX, now=NOW))
            changed.pop("sha256")
            changed["sha256"] = sha256(canonical_json(changed)).hexdigest()
            self.assertFalse(verify_cleanup_plan(changed, locked, INDEX, now=NOW))
        changed = deepcopy(original)
        changed["items"][0]["disposition"] = "candidate"
        self.assertFalse(verify_cleanup_plan(changed, locked, INDEX, now=NOW))
        self.assertTrue(verify_cleanup_plan(original, locked, INDEX, now=NOW))
        self.assertFalse(verify_cleanup_plan(review(), locked, INDEX, now=NOW))
        self.assertFalse(verify_cleanup_plan(review(), TASK, INDEX, now=NOW + TICK))
        self.assertFalse(verify_cleanup_plan(review(), TASK, change("decision", sha256="f" * 64), now=NOW))
        for invalid in (None, {"value": float("nan")}, {"value": object()}):
            self.assertFalse(verify_cleanup_plan(invalid, TASK, INDEX, now=NOW))

    def test_dry_run_does_not_open_files_or_start_processes(self):
        for operation in ("builtins.open", "io.open", "os.remove", "os.unlink", "os.rmdir", "shutil.rmtree",
                          "os.scandir", "subprocess.Popen", "socket.socket", "socket.create_connection"):
            self.enterContext(patch(operation, side_effect=AssertionError(operation)))
        self.assertTrue(verify_cleanup_plan(review(), TASK, INDEX, now=NOW))

    def test_redteam_shared_discussion_ambiguity_decided_and_rejected_terminal_task(self):
        # Cross-module review #10:
        # 1) shared_discussion states ("pending_controller", "pending_user", "decided") align cleanly;
        #    ambiguity dispute decided by user_decision (kind="decision", no "ruling") is NOT deadlocked.
        for open_state in ("pending_controller", "pending_user"):
            self.assert_protected(review(items=change("objection", state=open_state)), "unresolved_objection")
        ambiguity_items = [
            replace(item, state="decided") if item.kind == "objection" else item
            for item in without("ruling")
        ]
        plan = review(items=ambiguity_items)
        self.assertFalse(plan["protected"], plan["reasons"])
        # Without either ruling or decision, decided objection stays locked.
        no_outcome = [item for item in ambiguity_items if item.kind != "decision"]
        self.assert_protected(review(items=no_outcome), "missing_ruling")

        # 2) Terminally rejected task (accepted=False, rejected=True, writeback="not_applicable")
        #    with acceptance_receipt(state="rejected") can clean details after >30 days.
        rej_task = replace(TASK, accepted=False, rejected=True, writeback_state="not_applicable")
        rej_items = [
            replace(item, state="rejected") if item.kind == "acceptance_receipt" else item
            for item in without("writeback_backup", "writeback_result", "ruling", "objection")
        ]
        rej_plan = review(rej_task, rej_items)
        self.assertFalse(rej_plan["protected"], rej_plan["reasons"])
        self.assert_protected(review(replace(TASK, accepted=True, rejected=True), rej_items),
                              "acceptance_state_conflict")
        # 3) safe_apply "aborted" terminal phase is recognized as settled.
        aborted_task = replace(TASK, writeback_state="aborted")
        aborted_plan = review(aborted_task, change("writeback_backup", state="aborted"))
        self.assertFalse(aborted_plan["protected"], aborted_plan["reasons"])
