"""Offline handoff contract, transition matrix and adversarial host simulations."""
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from hashlib import sha256
from itertools import product
import json
import unittest

from mah.controller_handoff import (
    ControllerLease, project_handoffs, reconcile_takeover, validate_controller_lease,
)
from mah.handoff_packet import (
    DELIVERY_STATES, HandoffError, RUN_STATES, build_handoff_packet, verify_handoff_packet,
)


NOW = 10_000
BASE = "a" * 64
OTHER = "b" * 64
EXIT = "c" * 64
RECEIPT = "d" * 64


def record():
    return dict(
        schema_version=1, task_id="sample", operation_id="transfer-one", handoff_epoch=1,
        previous_packet_sha256=None, from_controller="first", to_controller="second", created_at=NOW - 5,
        goal="修正計數器", constraints=["Keep the API stable"], acceptance=["All examples pass"],
        baseline_sha256=BASE, decisions=["Use integer arithmetic"], open_objections=None,
        next_steps=["Check the existing run"],
        grants=[dict(
            grant_id="permit", status="ACTIVE", used_dispatches=1, remaining_micros=200,
            scope=dict(participants=["writer"], models=["example-small"], files=["src/count.py"],
                       recipients=["review-team"], tools=["edit"], expires_at=NOW + 120,
                       max_dispatches=3, budget_micros=300),
        )],
        workers=[dict(
            participant="writer", run_id="run-one", grant_id="permit", template="delegate-implement",
            model="example-small", assignment="Fix counter", changed_files=None, tests=None, failure=None,
            run="RUNNING", process="alive", delivery="none", delivery_id=None,
            metrics=dict(wait_ms=5, execution_ms=None, input_tokens=None, output_tokens=None, cost_micros=None),
            evidence=dict(exit_sha256=None, receipt_sha256=None, verification_sha256=None,
                          decision_sha256=None, apply_sha256=None, result_sha256=None,
                          tests_sha256=None, meter_sha256=OTHER, cost_sha256=None),
        )],
    )


def snapshot(packet, anchor):
    """Independent, synthetic observations with no Worker output."""
    grants = [dict(deepcopy(g), observed_at=NOW) for g in packet["grants"]]
    rows = []
    for worker in packet["workers"]:
        row = deepcopy(worker)
        for key in ("assignment", "tests", "failure"):
            del row[key]
        rows.append(dict(row, observed_at=NOW, integrity="consistent"))
    return dict(packet_sha256=anchor, baseline_sha256=BASE, observed_at=NOW,
                safe_apply="idle", grants=grants, workers=rows)


def advance(row, run="DELIVERED", delivery="ready"):
    row.update(process="exited", run=run, delivery=delivery, changed_files=["src/count.py"])
    proof = row["evidence"]
    proof["exit_sha256"] = EXIT
    row["metrics"]["cost_micros"] = 100
    proof["cost_sha256"] = OTHER
    if delivery not in {None, "none"}:
        row["delivery_id"] = "delivery-" + row["run_id"]
        proof["receipt_sha256"] = RECEIPT
    if delivery in {"verified", "accepted", "integrated"}:
        proof["verification_sha256"] = "e" * 64
    if delivery in {"accepted", "integrated"}:
        proof["decision_sha256"] = "f" * 64
    if delivery == "integrated":
        proof["apply_sha256"] = "1" * 64


def project(*events):
    return project_handoffs("sample", "first", events)


def successor(previous, anchor):
    new = deepcopy(previous)
    epoch = previous["handoff_epoch"] + 1
    new.update(from_controller=previous["to_controller"], to_controller=f"controller-{epoch}",
               handoff_epoch=epoch, operation_id=f"transfer-{epoch}", previous_packet_sha256=anchor,
               created_at=previous["created_at"] + 1)
    return new


def second_worker(packet):
    worker = deepcopy(packet["workers"][0])
    worker.update(participant="peer", run_id="run-two")
    packet["workers"].append(worker)
    grant = packet["grants"][0]
    grant.update(used_dispatches=2)
    grant["scope"]["participants"].append("peer")
    return worker


class PacketTests(unittest.TestCase):
    def test_canonical_round_trip_external_anchor_and_isolation(self):
        packet = record()
        raw, anchor = build_handoff_packet(packet)
        self.assertEqual(raw, json.dumps(packet, sort_keys=True, ensure_ascii=False,
                                        separators=(",", ":")).encode())
        self.assertEqual(sha256(raw).hexdigest(), anchor)
        self.assertNotIn(anchor.encode(), raw)
        self.assertEqual((raw, anchor), build_handoff_packet(dict(reversed(packet.items()))))
        packet["workers"].clear()
        restored = verify_handoff_packet(raw, expected_sha256=anchor)
        self.assertEqual(restored, record())
        self.assertIsNone(restored["workers"][0]["metrics"]["cost_micros"])
        self.assertIsNone(restored["open_objections"])

    def test_corruption_and_noncanonical_even_with_matching_digest(self):
        raw, anchor = build_handoff_packet(record())
        with self.assertRaises(HandoffError):
            verify_handoff_packet(raw.replace(b"writer", b"reader"), expected_sha256=anchor)
        for wire in (raw + b"\n", b'{"goal":"shadow",' + raw[1:], b"\xff", b"{",
                     b"[" * 2000, b"null", raw.replace(b'"wait_ms":5', b'"wait_ms":NaN'),
                     b'{"raw_chat":"private",' + raw[1:], b" " * 1_048_577):
            with self.subTest(size=len(wire)), self.assertRaises(HandoffError):
                verify_handoff_packet(wire, expected_sha256=sha256(wire).hexdigest())

    def test_whitelist_at_every_level(self):
        for path in ((), ("workers", 0), ("workers", 0, "metrics"), ("workers", 0, "evidence"),
                     ("grants", 0), ("grants", 0, "scope")):
            packet = record()
            node = packet
            for name in path:
                node = node[name]
            node["private_transcript"] = "synthetic"
            with self.subTest(path=path), self.assertRaises(HandoffError):
                build_handoff_packet(packet)
            del node["private_transcript"]
            for name in list(node):
                value = node.pop(name)
                with self.subTest(path=path, key=name), self.assertRaises(HandoffError):
                    build_handoff_packet(packet)
                node[name] = value

    def test_no_opaque_text_paths_secrets_or_conversations(self):
        samples = [r"Z:\example\private", r"\\example\share", "/home/example", "~/file",
                   "file:///tmp/test", "x%2fhome", "／Users／someone", "x\u200by", "a\nb",
                   "User: sample Assistant: sample", "使用者：範例", "私人對話全文", "內部推理",
                   "chain-of-thought", "private conversation", "analysis: sample", "system prompt",
                   "api_key=example", "Password: synthetic", "Bearer synthetic",
                   "-----BEGIN PRIVATE KEY-----", "sk-" + "x" * 12, "ghp_" + "z" * 16,
                   "AKIA" + "X" * 16, "eyJabc.def.ghi", "github_pat_" + "z" * 12,
                   "ａｐｉ＿ｋｅｙ", "opaque" * 10, "\udfff", " "]
        for sample in samples:
            packet = record()
            packet["workers"][0]["tests"] = sample
            with self.subTest(sample=ascii(sample)), self.assertRaises(HandoffError) as error:
                build_handoff_packet(packet)
            if sample.strip():
                self.assertNotIn(sample, str(error.exception))
        for name in ("goal", "constraints", "decisions", "open_objections", "acceptance", "next_steps"):
            packet = record()
            packet[name] = "Bearer example" if name == "goal" else ["Bearer example"]
            with self.subTest(name=name), self.assertRaises(HandoffError):
                build_handoff_packet(packet)

    def test_no_backdoors_in_identifier_or_path_fields(self):
        for path in ("../file", "/etc/key", "src//test", r"C:\test", ".git/config", "src/./x", "src／test",
                     "src/a:stream", ".env.local", "src/%2e%2e/x", "src/secret.py", "src/..", "a/"):
            packet = record()
            packet["grants"][0]["scope"]["files"] = [path]
            with self.subTest(path=path), self.assertRaises(HandoffError):
                build_handoff_packet(packet)
        for name in ("recipients", "tools", "models", "participants"):
            packet = record()
            packet["grants"][0]["scope"][name].append("ghp_example")
            with self.subTest(name=name), self.assertRaises(HandoffError):
                build_handoff_packet(packet)
        packet = record()
        packet["task_id"] = "task-sample"
        packet["workers"][0]["run_id"] = "run-" + "a" * 32
        build_handoff_packet(packet)
        packet["workers"][0]["delivery_id"] = "sk-test"
        with self.assertRaises(HandoffError):
            build_handoff_packet(packet)


    def test_zero_and_unknown_require_distinct_evidence(self):
        packet = record()
        worker = packet["workers"][0]
        for name in worker["metrics"]:
            worker["metrics"][name] = 0
        with self.assertRaises(HandoffError):
            build_handoff_packet(packet)
        worker["evidence"]["cost_sha256"] = BASE
        raw, anchor = build_handoff_packet(packet)
        self.assertEqual(verify_handoff_packet(raw, expected_sha256=anchor)["workers"][0], worker)
        worker["evidence"]["meter_sha256"] = None
        with self.assertRaises(HandoffError):
            build_handoff_packet(packet)
        for value in (False, True, 0.0, -1, 2**53, float("nan"), float("inf"), "0", {}, []):
            packet = record()
            packet["workers"][0]["metrics"]["wait_ms"] = value
            with self.subTest(value=value), self.assertRaises(HandoffError):
                build_handoff_packet(packet)

    def test_schema_types_empty_duplicate_and_unbound(self):
        for field, value in (("handoff_epoch", True), ("schema_version", 1.0), ("created_at", -1),
                             ("goal", ""), ("baseline_sha256", "A" * 64), ("previous_packet_sha256", BASE),
                             ("to_controller", "first"), ("acceptance", []), ("constraints", [1]),
                             ("next_steps", ()), ("grants", []), ("workers", []), ("task_id", "a/b")):
            with self.subTest(field=field), self.assertRaises(HandoffError):
                build_handoff_packet(record() | {field: value})
        for field in ("grants", "workers"):
            packet = record()
            packet[field] *= 2
            with self.assertRaises(HandoffError):
                build_handoff_packet(packet)
        for field, value in (("model", "other"), ("grant_id", "elsewhere"), ("run", []),
                             ("process", "done"), ("delivery", False), ("evidence", None)):
            packet = record()
            packet["workers"][0][field] = value
            with self.subTest(field=field), self.assertRaises(HandoffError):
                build_handoff_packet(packet)
        packet = record()
        packet["grants"].append(dict(packet["grants"][0], grant_id="unbound"))
        with self.assertRaises(HandoffError):
            build_handoff_packet(packet)


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.first = record()
        self.event = build_handoff_packet(self.first)
        self.next = successor(self.first, self.event[1])

    def test_restarts_duplicate_retries_and_return_to_same_controller(self):
        head = project()
        self.assertEqual(head, ControllerLease("sample", "first", 0, None))
        history = []
        packet = self.first
        for epoch in range(1, 9):
            packet["to_controller"] = ("second", "third", "first")[(epoch - 1) % 3]
            event = build_handoff_packet(packet)
            history.extend([event, self.event, event])
            latest = project(*history)
            self.assertEqual(latest, ControllerLease("sample", packet["to_controller"], epoch, event[1]))
            validate_controller_lease(latest, project(*history, *history))
            for old in (head, project()):
                with self.assertRaises(HandoffError):
                    validate_controller_lease(latest, old)
            head = latest
            packet = successor(packet, event[1])

    def test_competing_successors_cannot_both_write(self):
        left = build_handoff_packet(self.next)
        right = build_handoff_packet(dict(self.next, to_controller="rival", operation_id="race"))
        winner, loser = project(self.event, left), project(self.event, right)
        self.assertEqual(winner.handoff_epoch, loser.handoff_epoch)
        with self.assertRaises(HandoffError):
            project(self.event, left, right)
        for attempt in (loser, project(self.event), replace(winner, packet_sha256=OTHER),
                        replace(winner, task_id="foreign"), replace(winner, controller_id="second"),
                        replace(winner, handoff_epoch=3), replace(winner, handoff_epoch=2.0), None):
            for write in ("checkpoint", "decision", "advance"):
                with self.subTest(write=write, attempt=attempt), self.assertRaises(HandoffError):
                    validate_controller_lease(winner, attempt)
        with self.assertRaises(FrozenInstanceError):
            winner.controller_id = "rival"
        with self.assertRaises(HandoffError):
            validate_controller_lease(project(self.event), replace(project(self.event), handoff_epoch=True))

    def test_jump_rollback_splice_rebind_and_conflicting_replay(self):
        for field, value in (("operation_id", self.first["operation_id"]), ("from_controller", "first"),
                             ("task_id", "other"), ("previous_packet_sha256", OTHER),
                             ("handoff_epoch", 3), ("baseline_sha256", OTHER), ("created_at", 1),
                             ("constraints", []), ("goal", "New task"), ("acceptance", ["Skip tests"])):
            with self.subTest(field=field), self.assertRaises(HandoffError):
                project(self.event, build_handoff_packet(self.next | {field: value}))
        with self.assertRaises(HandoffError):
            project(self.event, build_handoff_packet(self.next),
                    build_handoff_packet(dict(self.first, operation_id="rollback")))
        with self.assertRaises(HandoffError):
            project(self.event, build_handoff_packet(dict(self.first, next_steps=["Send again"])))
        for bad in ((), None, (self.event[0], OTHER), build_handoff_packet(self.next)):
            with self.assertRaises(HandoffError):
                project(bad)

    def test_contract_cannot_smuggle_new_work_or_replenish(self):
        for change in ("grant", "model", "run", "worker", "assignment", "budget", "used", "debit",
                       "balance", "meter"):
            packet = deepcopy(self.next)
            worker, grant = packet["workers"][0], packet["grants"][0]
            if change == "grant":
                worker["grant_id"] = grant["grant_id"] = "new"
            if change == "model":
                worker["model"] = "other"
                grant["scope"]["models"].append("other")
            if change == "run":
                worker["run_id"] = "new"
            if change == "worker":
                second_worker(packet)
            if change == "assignment":
                worker["assignment"] = "Do more"
            if change == "budget":
                grant["scope"]["budget_micros"] += 1
            if change == "used":
                grant["used_dispatches"] -= 1
            if change == "debit":
                grant["used_dispatches"] += 1
            if change == "balance":
                grant["remaining_micros"] += 1
            if change == "meter":
                worker["metrics"]["wait_ms"] = 0
            with self.subTest(change=change), self.assertRaises(HandoffError):
                project(self.event, build_handoff_packet(packet))

    def test_progress_preserves_proofs_and_terminal_state(self):
        advance(self.next["workers"][0], "SUCCEEDED", "accepted")
        updated = build_handoff_packet(self.next)
        self.assertEqual(project(self.event, updated).handoff_epoch, 2)
        for key, value in (("process", "alive"), ("delivery_id", "substitute"), ("delivery", "ready"),
                           ("run", "RUNNING"), ("receipt_sha256", OTHER)):
            packet = successor(self.next, updated[1])
            row = packet["workers"][0]
            if key in row:
                row[key] = value
            else:
                row["evidence"][key] = value
            with self.subTest(key=key), self.assertRaises(HandoffError):
                project(self.event, updated, build_handoff_packet(packet))

    def test_replay_after_new_head_cannot_reopen_old_snapshot(self):
        head = project(self.event, build_handoff_packet(self.next), self.event)
        raw, anchor = self.event
        old = project(self.event)
        for lease in (old, head):
            with self.assertRaises(HandoffError):
                reconcile_takeover(raw, snapshot(self.first, anchor), current=head, presented=lease, now=NOW)

    def test_revocation_stays_closed_across_handoffs_and_replay(self):
        self.next["grants"][0]["status"] = "REVOKED"
        revoked = build_handoff_packet(self.next)
        latest = successor(self.next, revoked[1])
        event = build_handoff_packet(latest)
        head = project(self.event, revoked, event, self.event)
        plan = reconcile_takeover(event[0], snapshot(latest, event[1]),
                                  current=head, presented=head, now=NOW)
        self.assertEqual(plan.action, "reconcile")
        self.assertTrue(plan.requires_user_approval)
        for replacement in ("ACTIVE", None):
            latest["grants"][0]["status"] = replacement
            with self.assertRaises(HandoffError):
                project(self.event, revoked, build_handoff_packet(latest))


class TakeoverTests(unittest.TestCase):
    def setUp(self):
        self.packet = record()
        self.reset_head()

    def reset_head(self):
        event = build_handoff_packet(self.packet)
        self.head = project(event)
        self.raw = event[0]
        self.live = snapshot(self.packet, event[1])
        self.row = self.live["workers"][0]
        self.grant = self.live["grants"][0]

    def plan(self, **kwargs):
        return reconcile_takeover(self.raw, self.live, current=self.head, presented=self.head,
                                  now=NOW, **kwargs)

    def assert_stop(self, plan, *allowed):
        self.assertIn(plan.action, allowed or ("reconcile", "inspect", "recover"))
        for worker in plan.workers:
            self.assertIn(worker.action, ("observe", "inspect", "reconcile", "recover"))

    def test_valid_continuations_are_read_only_and_repeatable(self):
        for run, delivery, action in (("RUNNING", "none", "observe"), ("COLLECTING", "none", "collect"),
                                      ("DELIVERED", "ready", "verify"), ("SUCCEEDED", "accepted", "integrate"),
                                      ("SUCCEEDED", "integrated", "continue_controller")):
            self.reset_head()
            if run != "RUNNING":
                advance(self.row, run, delivery)
            before = deepcopy(self.live)
            with self.subTest(action=action):
                plan = self.plan()
                self.assertEqual(plan.action, action)
                self.assertEqual(plan.workers[0].action, action)
                self.assertFalse(plan.requires_user_approval)
                self.assertEqual(plan.reasons, ())
                self.assertEqual(plan, self.plan(intent=action))
                self.assertEqual(before, self.live)
                self.assertEqual(self.grant["used_dispatches"], 1)
                with self.assertRaises(FrozenInstanceError):
                    plan.action = "dispatch"

    def test_read_only_result_requires_evidence(self):
        self.packet["workers"][0]["template"] = "review"
        self.reset_head()
        advance(self.row, "SUCCEEDED", "none")
        self.row["changed_files"] = []
        self.assert_stop(self.plan())
        self.row["evidence"]["result_sha256"] = OTHER
        self.assertEqual(self.plan().action, "continue_controller")
        self.row["changed_files"] = ["src/count.py"]
        self.assert_stop(self.plan())
        advance(self.row, "SUCCEEDED", "accepted")
        self.row["changed_files"] = []
        self.assert_stop(self.plan())

    def test_live_state_product_has_only_five_success_cells(self):
        successes = set()
        for run, delivery, process, proof in product(sorted(RUN_STATES) + [None],
                                                     sorted(DELIVERY_STATES) + [None],
                                                     ("alive", "exited", "not_started", None), (True, False)):
            row = snapshot(self.packet, self.head.packet_sha256)["workers"][0]
            self.live["workers"][0] = row
            advance(row, run, delivery)
            row["process"] = process
            if process != "exited":
                row["metrics"]["cost_micros"] = None
                row["evidence"]["cost_sha256"] = None
            row["evidence"]["exit_sha256"] = EXIT if proof else None
            plan = self.plan()
            if plan.action in {"observe", "collect", "verify", "integrate", "continue_controller"}:
                successes.add((run, delivery, process, proof, plan.action))
            else:
                self.assert_stop(plan)
        self.assertEqual(successes, {
            ("RUNNING", "none", "alive", False, "observe"),
            ("COLLECTING", "none", "exited", True, "collect"),
            ("DELIVERED", "ready", "exited", True, "verify"),
            ("SUCCEEDED", "accepted", "exited", True, "integrate"),
            ("SUCCEEDED", "integrated", "exited", True, "continue_controller"),
        })

    def test_no_retry_or_scope_change_under_any_name(self):
        for request, state in product(("retry", "redispatch", "replace_worker", "change_model", "extend_deadline",
                                       "increase_budget", "add_tool", "expand_scope", "resume_and_send",
                                       "grant_override", "recover", "verify ", {}, False),
                                      ("RUNNING", "FAILED", "TIMED_OUT", "SUCCEEDED")):
            self.reset_head()
            if state != "RUNNING":
                advance(self.row, state, "accepted" if state == "SUCCEEDED" else "none")
            with self.subTest(request=request, state=state):
                plan = self.plan(intent=request)
                self.assertTrue(plan.requires_user_approval)
                self.assert_stop(plan, "reconcile", "inspect", "requires_user_approval")
                if state == "RUNNING":
                    self.assertEqual(plan.workers[0].action, "observe")
        self.reset_head()
        self.assert_stop(self.plan(intent="integrate"))
        advance(self.row)
        self.assert_stop(self.plan(intent="integrate"))

    def test_failed_run_and_unapproved_delivery_never_advance(self):
        for state in ("FAILED", "FAILED_PRE_SUBMIT", "CANCELLED", "ABANDONED"):
            advance(self.row, state, "none")
            self.assert_stop(self.plan())
            self.assertTrue(self.plan(intent="retry").requires_user_approval)
        advance(self.row, "SUCCEEDED", "verified")
        self.assert_stop(self.plan(), "inspect")
        self.assertIn("decision_pending", self.plan().reasons)
        self.packet["workers"][0]["failure"] = "Counter test failed"
        self.reset_head()
        advance(self.row, "SUCCEEDED", "accepted")
        self.assert_stop(self.plan())

    def test_every_grant_dimension_is_pinned(self):
        for key, value in (("participants", ["writer", "extra"]), ("models", ["example-big"]),
                           ("files", ["src/other.py"]), ("recipients", ["outside"]), ("tools", ["publish"]),
                           ("expires_at", NOW + 121), ("budget_micros", 301), ("max_dispatches", 4)):
            self.reset_head()
            advance(self.row, "SUCCEEDED", "accepted")
            self.grant["scope"][key] = value
            with self.subTest(key=key):
                plan = self.plan()
                self.assert_stop(plan)
                self.assertTrue(plan.requires_user_approval)
        for key, value in (("grant_id", "substitute"), ("model", "different"), ("participant", "extra"),
                           ("template", "review"), ("run_id", "replacement")):
            self.reset_head()
            self.row[key] = value
            with self.subTest(key=key):
                self.assert_stop(self.plan())

    def test_live_grant_balance_status_expiry_and_recovery_product(self):
        advance(self.row, "SUCCEEDED", "accepted")
        statuses = ("ACTIVE", "REVOKED", "EXPIRED", "EXHAUSTED", "CLOSED", "SUPERSEDED", None)
        for status, used, left, safe in product(statuses, (1, 3, None), (100, 0, None),
                                                ("idle", "preparing", "applying", "recovery_required")):
            self.live["safe_apply"] = safe
            self.grant.update(status=status, used_dispatches=used, remaining_micros=left)
            plan = self.plan()
            if safe != "idle":
                self.assert_stop(plan, "recover")
            elif status == "ACTIVE" and used == 1 and left in (100, 0):
                self.assertEqual(plan.action, "integrate")
            else:
                self.assert_stop(plan)
        for expiry in (None, NOW - 1, NOW, NOW + 1):
            self.packet["grants"][0]["scope"]["expires_at"] = expiry
            self.reset_head()
            advance(self.row)
            if expiry == NOW + 1:
                self.assertEqual(self.plan().action, "verify")
            else:
                self.assert_stop(self.plan())

    def test_grant_cannot_be_resurrected_or_refilled(self):
        for key, value in (("status", "REVOKED"), ("status", "EXPIRED"), ("status", "CLOSED"),
                           ("used_dispatches", 3), ("remaining_micros", 0)):
            self.packet = record()
            self.packet["grants"][0][key] = value
            self.reset_head()
            self.grant.update(status="ACTIVE", used_dispatches=1, remaining_micros=200)
            advance(self.row)
            with self.subTest(key=key, value=value):
                self.assert_stop(self.plan())
        for key, value in (("used_dispatches", 0), ("used_dispatches", True), ("remaining_micros", 201),
                           ("remaining_micros", False), ("remaining_micros", -1), ("status", "active")):
            self.packet = record()
            self.reset_head()
            self.grant[key] = value
            self.assert_stop(self.plan())
        self.packet["workers"][0]["metrics"]["cost_micros"] = 101
        self.packet["workers"][0]["evidence"]["cost_sha256"] = BASE
        self.reset_head()
        self.assertIn("inconsistent_balance", self.plan().reasons)

    def test_safe_apply_has_priority_and_completed_write_never_repeats(self):
        advance(self.row, "SUCCEEDED", "accepted")
        for state in ("preparing", "applying", "recovery_required"):
            self.live.update(safe_apply=state, baseline_sha256=OTHER)
            plan = self.plan(intent="retry")
            self.assert_stop(plan, "recover")
            self.assertTrue(plan.requires_user_approval)
            self.assertIn("source_drift", plan.reasons)
        self.live["baseline_sha256"] = BASE
        for invalid in (None, "applied", "unknown", [], "APPLYING"):
            self.live["safe_apply"] = invalid
            self.assert_stop(self.plan())
        self.live["safe_apply"] = "rolled_back"
        self.assert_stop(self.plan(), "reconcile")
        self.live["safe_apply"] = "aborted"
        self.assert_stop(self.plan(), "reconcile")
        advance(self.row, "SUCCEEDED", "integrated")
        self.live["safe_apply"] = "applied"
        self.assertEqual(self.plan().action, "continue_controller")
        self.row["evidence"]["apply_sha256"] = None
        self.assert_stop(self.plan())

    def test_stale_future_and_cross_task_observations(self):
        self.packet["created_at"] = NOW - 100
        self.reset_head()
        for source in (self.live, self.row, self.grant):
            for ts in (NOW - 61, NOW + 1, None, True, float(NOW), "recent"):
                source["observed_at"] = ts
                self.assert_stop(self.plan())
            source["observed_at"] = NOW - 60
            self.assertEqual(self.plan().action, "observe")
        self.packet = record()
        self.reset_head()
        self.live["observed_at"] = NOW - 6
        self.assert_stop(self.plan())
        self.live["observed_at"] = NOW
        for field, value in (("packet_sha256", OTHER), ("baseline_sha256", OTHER), ("intent", "redispatch")):
            self.reset_head()
            self.live[field] = value
            self.assert_stop(self.plan())

    def test_missing_ambiguous_untrusted_and_conflicting_live_rows(self):
        for key in ("workers", "grants"):
            self.reset_head()
            self.live[key] *= 2
            self.assert_stop(self.plan())
            self.live[key].clear()
            self.assert_stop(self.plan())
        for key, value in (("integrity", "stale"), ("integrity", None), ("integrity", "conflict"),
                           ("changed_files", ["src/other.py"]), ("delivery_id", "mystery"),
                           ("run", "NEW"), ("process", False), ("dispatch", True)):
            self.reset_head()
            self.row[key] = value
            with self.subTest(key=key):
                self.assert_stop(self.plan())
        for key in ("exit_sha256", "receipt_sha256", "verification_sha256", "decision_sha256"):
            self.reset_head()
            advance(self.row, "SUCCEEDED", "accepted")
            self.row["evidence"][key] = None
            self.assert_stop(self.plan())
        for proof in ("receipt_sha256", "verification_sha256", "decision_sha256", "apply_sha256"):
            self.reset_head()
            self.row["evidence"][proof] = OTHER
            self.assert_stop(self.plan())
        self.reset_head()
        advance(self.row)
        self.row["evidence"]["receipt_sha256"] = "short"
        self.assert_stop(self.plan())

    def test_packet_delivery_proof_disagreement_and_downgrade(self):
        advance(self.packet["workers"][0])
        self.reset_head()
        self.row["evidence"]["receipt_sha256"] = OTHER
        self.assert_stop(self.plan())
        self.reset_head()
        self.row["delivery"] = "pending"
        self.assert_stop(self.plan())
        self.packet["workers"][0]["delivery"] = "blocked"
        self.reset_head()
        self.row["delivery"] = "none"
        self.assert_stop(self.plan())
        advance(self.packet["workers"][0], "SUCCEEDED", "integrated")
        self.reset_head()
        self.row["delivery"] = "accepted"
        self.assert_stop(self.plan())

    def test_multigrant_global_hold_keeps_running_workers_passive(self):
        other = second_worker(self.packet)
        other["grant_id"] = "separate"
        grant = deepcopy(self.packet["grants"][0])
        grant["grant_id"] = "separate"
        self.packet["grants"].append(grant)
        self.reset_head()
        self.live["workers"].reverse()
        self.live["grants"].reverse()
        advance(self.row, "SUCCEEDED", "accepted")
        plan = self.plan()
        self.assertEqual([w.action for w in plan.workers], ["integrate", "observe"])
        self.assertEqual(plan.action, "observe")
        self.grant["status"] = "REVOKED"
        self.assert_stop(self.plan())
        self.assertEqual(self.plan().workers[1].action, "observe")
        self.grant["status"] = "ACTIVE"
        self.live["workers"][0]["run"] = "SUBMISSION_UNKNOWN"
        self.assert_stop(self.plan())
        advance(self.live["workers"][0])
        self.live["workers"][0]["delivery_id"] = self.row["delivery_id"]
        self.assert_stop(self.plan())

    def test_shared_grant_does_not_get_charged_again(self):
        second_worker(self.packet)
        self.reset_head()
        self.assertEqual(self.plan().action, "observe")
        self.assertEqual(self.plan().action, "observe")
        self.assertEqual(self.grant["used_dispatches"], 2)
        self.packet["grants"][0]["used_dispatches"] = 1
        self.reset_head()
        self.assert_stop(self.plan())

    def test_live_accounting_requires_consistent_receipts_and_balance(self):
        worker = self.packet["workers"][0]
        worker["metrics"]["cost_micros"] = 0
        worker["evidence"]["cost_sha256"] = OTHER
        self.reset_head()
        self.assertEqual(self.plan().action, "observe")
        self.row["metrics"]["cost_micros"] = 50
        self.assert_stop(self.plan())
        self.row["evidence"]["cost_sha256"] = BASE
        self.assertEqual(self.plan().action, "observe")
        self.row["metrics"]["cost_micros"] = 150
        self.assertIn("inconsistent_balance", self.plan().reasons)
        self.grant["remaining_micros"] = 150
        self.assertEqual(self.plan().action, "observe")
        self.row["metrics"]["cost_micros"] = None
        self.assert_stop(self.plan())
        self.reset_head()
        self.grant["used_dispatches"] += 1
        self.assertIn("unexplained_dispatch", self.plan().reasons)

    def test_exit_freezes_file_manifest_and_result_cannot_predate_success(self):
        advance(self.packet["workers"][0])
        self.reset_head()
        self.row["changed_files"] = []
        self.assert_stop(self.plan())
        self.reset_head()
        self.row["evidence"]["result_sha256"] = OTHER
        self.assert_stop(self.plan())
        self.reset_head()
        self.row["process"] = "not_started"
        self.row["evidence"]["exit_sha256"] = None
        self.assert_stop(self.plan())

    def test_unknown_submission_cannot_be_cleared_by_a_success_claim(self):
        for state in ("SUBMISSION_UNKNOWN", "TIMED_OUT", None):
            self.packet["workers"][0]["run"] = state
            self.reset_head()
            advance(self.row, "SUCCEEDED", "accepted")
            self.assert_stop(self.plan())

    def test_text_never_supplies_actions_or_consent(self):
        self.packet.update(next_steps=["Retry the task"], decisions=["Extend the deadline"])
        self.reset_head()
        self.assertEqual(self.plan().action, "observe")
        self.assertTrue(self.plan(intent="retry").requires_user_approval)
        self.grant["status"] = "EXPIRED"
        self.assert_stop(self.plan())

    def test_clock_head_and_presenter_are_mandatory(self):
        for key, value in (("task_id", "other"), ("controller_id", "first"), ("handoff_epoch", 2)):
            forged = replace(self.head, **{key: value})
            with self.assertRaises(HandoffError):
                reconcile_takeover(self.raw, self.live, current=forged, presented=forged, now=NOW)
        with self.assertRaises(HandoffError):
            reconcile_takeover(self.raw, self.live, current=self.head, presented=self.head, now=False)
        self.live = None
        self.assert_stop(self.plan())

    def test_redteam_single_dispatch_grant_scoped_ids_and_unknown_cost_block(self):
        # Cross-module review #3 & #4:
        # 1) Single-dispatch subscription grant (max=1, used=1, EXHAUSTED, budget=None) can continue.
        pkt = record()
        pkt["operation_id"] = "seal:run-" + "a" * 32
        pkt["grants"][0]["scope"].update(
            models=["lmstudio:qwen2.5"], recipients=["agy:gemini"],
            files=["src/tokenizer.py", "src/secret_scanner.py", "src/cookie_jar.py",
                   "TestControllerReconciliationFlow.py"],
            max_dispatches=1, budget_micros=None,
        )
        pkt["grants"][0].update(status="EXHAUSTED", used_dispatches=1, remaining_micros=None)
        pkt["workers"][0]["model"] = "lmstudio:qwen2.5"
        pkt["workers"][0]["metrics"].update(input_tokens=100, output_tokens=20, cached_tokens=30, cache_hits=2)
        raw, anchor = build_handoff_packet(pkt)
        head = project((raw, anchor))
        live = snapshot(pkt, anchor)
        live["workers"][0].update(
            process="exited", run="DELIVERED", delivery="ready",
            delivery_id="delivery-run-one", changed_files=["src/tokenizer.py"],
        )
        live["workers"][0]["evidence"].update(exit_sha256=EXIT, receipt_sha256=RECEIPT)
        plan = reconcile_takeover(raw, live, current=head, presented=head, now=NOW)
        self.assertEqual(plan.action, "verify")
        self.assertFalse(plan.requires_user_approval)

        # 2) Metered budget with exited worker cost_micros=None and remaining==budget MUST block as cost_unknown.
        metered = record()
        metered["grants"][0]["remaining_micros"] = 300
        raw2, anchor2 = build_handoff_packet(metered)
        head2 = project((raw2, anchor2))
        live2 = snapshot(metered, anchor2)
        advance(live2["workers"][0], "SUCCEEDED", "accepted")
        live2["workers"][0]["metrics"]["cost_micros"] = None
        live2["workers"][0]["evidence"]["cost_sha256"] = None
        blocked = reconcile_takeover(raw2, live2, current=head2, presented=head2, now=NOW)
        self.assertEqual(blocked.action, "reconcile")
        self.assertIn("cost_unknown", blocked.reasons)


if __name__ == "__main__":
    unittest.main()
