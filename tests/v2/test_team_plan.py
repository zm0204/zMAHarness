"""Offline authorization and ledger projection tests. Real collection is covered in test_team_plan_flow."""
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import json
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from mah import delegate_workspace as dw, team_plan as team
from mah.db import connect_read_only, transaction
from mah.ledger import (DELEGATE_TEMPLATE, GrantLedger, LedgerError, Limits, bound_scope, digest, dump,
                        event, timestamp)

NOW = datetime(2026, 5, 2, tzinfo=UTC)
FIRST, SECOND = team.WORKERS
FILES = {"controller": "app.py", FIRST: "api.py", SECOND: "view.py"}
WORKERS = [dict(participant=p, write_scope=[FILES[p]]) for p in team.WORKERS]
BASELINE = digest("synthetic baseline")
PLAN = [dict(test_id="both", argv=["python", "-B", "-m", "unittest", "test_menu"])]


def reserve_process(database, barrier, output, params):
    ledger = GrantLedger(database, clock=lambda: NOW)
    barrier.wait(timeout=60)
    try:
        ledger.check_and_reserve(**params)
    except LedgerError as exc:
        output.put(exc.code)
    else:
        output.put(0)


class TeamPlanTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.repo = self.root / "source"
        self.repo.mkdir()
        self.now = NOW
        self.ledger = GrantLedger(self.root / "ledger.db", clock=lambda: self.now)
        self.receipts = {}
        self.accepted = {}
        self.sources = {}
        self.controller = self.snapshot("controller")
        self.enterContext(patch.object(dw, "_load", side_effect=lambda s: (self.receipts[s.run_id], None, None)))
        self.enterContext(patch.object(dw, "check_snapshot", side_effect=lambda s: self.receipts[s.run_id]))
        self.enterContext(patch.object(team.collaboration, "_baseline", return_value=BASELINE))

    def snapshot(self, role):
        run_id = role + "-" + uuid4().hex
        binding = dw.SnapshotBinding(self.repo, self.root / "work", self.root / "runs", run_id, digest(run_id))
        binding.workspace.mkdir(parents=True)
        writes = list(FILES.values()) if role == "integration" else [FILES[role]]
        self.receipts[run_id] = dict(read_scope=sorted((set(FILES.values()) | {"shared.txt"}) - set(writes)),
                                     write_scope=dict.fromkeys(writes, "modify"), source_manifest_sha256=BASELINE)
        # Model the snapshot independently of the card and its projected inputs.
        overlays = [self.accepted[p] for p in self.sources.get(role, ()) if p in self.accepted]
        if overlays:
            self.receipts[run_id]["overlay_sources"] = deepcopy(overlays)
        return binding

    def propose(self, **overrides):
        args = dict(controller=self.controller, task_id="menu", task=b"Make a menu.", workers=WORKERS,
                    shared=["shared.txt"], integration_acceptance_plan=PLAN)
        return team.propose_team(self.ledger, **(args | overrides))

    def approve(self, *, dependent=False, via="codex_prompt", **options):
        if dependent:
            options["workers"] = [WORKERS[0], WORKERS[1] | dict(depends=[FIRST])]
        self.proposal = self.propose(**options)
        evidence = "interactive_terminal_confirmation" if via == "manual_cli" else None
        self.grant = self.ledger.approve(self.proposal["card_id"], self.proposal["card_sha256"],
                                         via=via, evidence=evidence)
        self.accepted.clear()
        self.sources = {w["participant"]: sorted([w["participant"], *w.get("depends", [])])
                        for w in options.get("workers", WORKERS)}

    def status(self):
        return team.team_status(self.ledger, self.grant)

    def count(self):
        with closing(connect_read_only(self.ledger.database)) as db:
            return tuple(db.execute("SELECT count(*) FROM " + name).fetchone()[0]
                         for name in ("cards", "grants", "runs"))

    def derive(self, role=FIRST, **kwargs):
        snapshot = self.snapshot(role)
        if role == "integration":
            record = team.derive_integration(self.ledger, self.grant, snapshot=snapshot,
                                             integrated_review_sha256=digest("synthetic review"),
                                             integrated_review_path=self.root / "archive", **kwargs)
        else:
            record = team.derive_round(self.ledger, self.grant, participant=role, snapshot=snapshot, **kwargs)
        card = json.loads(self.ledger.get_card(record["card_id"])["content_json"])
        target, = card["allowed_targets"]
        return dict(grant_id=record["grant_id"], run_id=snapshot.run_id, repo_root=self.repo,
                    template=DELEGATE_TEMPLATE, adapter=target["adapter"], model=target["model"],
                    effort=target["effort_max"], workspace_kind="disposable_worktree",
                    workspace_path=snapshot.workspace, task_sha256=card["task_sha256"],
                    timeout_seconds=card["timeout_seconds"])

    def finish(self, role=FIRST, state="SUCCEEDED", reason=None, *, blocked=False):
        # Synthetic persisted outcomes keep the entire state matrix independent of process timing.
        args = self.derive(role)
        run_id = self.ledger.check_and_reserve(**args)
        with transaction(self.ledger.database) as db:
            db.execute("UPDATE runs SET state=?,state_reason=? WHERE run_id=?", (state, reason, run_id))
            db.execute("UPDATE grants SET status='EXHAUSTED' WHERE grant_id=?", (args["grant_id"],))
            event(db, run_id, timestamp(self.now), "COLLECTING", state, {"reason": reason})
            if state in {"SUCCEEDED", "DELIVERED"}:
                db.execute("INSERT INTO deliveries VALUES (?,?,?,?)", (run_id, run_id, timestamp(self.now), digest(run_id)))
                result = {"verdict": "BLOCKED" if blocked else "READY"}
                db.execute("INSERT INTO delivery_events VALUES (?,1,?,'check_finished','mah',?,?)",
                           (run_id, uuid4().hex, timestamp(self.now), dump(dict(result=result))))
                if state == "SUCCEEDED":
                    db.execute("INSERT INTO delivery_events VALUES (?,2,?,'verified','controller',?,'{}')",
                               (run_id, uuid4().hex, timestamp(self.now)))
        if role in self.sources and state == "SUCCEEDED" and not blocked:
            self.accepted[role] = dict(participant=role, round=self.status()["workers"][role]["used"],
                                       run_id=run_id, receipt_sha256=digest(run_id))
        return run_id

    def test_invalid_roster_scopes_dependencies_rounds_and_limits_create_nothing(self):
        left, right = WORKERS
        bad = [
            [left], [left, right, left], [left, left],
            [left, right | dict(write_scope=["api.py"], depends=[FIRST])],
            [left, right | dict(write_scope=["app.py"])],
            [left, right | dict(write_scope=["shared.txt"])],
            [left, right | dict(write_scope=["API.py"])],
            [left | dict(depends=[SECOND]), right | dict(depends=[FIRST])],
            [left | dict(depends=["controller"]), right], [left, right | dict(depends=["worker-3"])],
            [left, right | dict(write_scope=[])], [left, right | dict(profile="unapproved")],
            [left | dict(cli_version="0.0.0"), right], [left | dict(adapter="claude-print"), right],
            [left | dict(timeout_seconds=0), right], [left, right | dict(effort="max")],
            *[[left | dict(max_rounds=n), right] for n in (0, 4, True, 1.0)],
        ]
        for workers in bad:
            with self.subTest(workers=workers), self.assertRaises(LedgerError):
                self.propose(workers=workers)
        both = [w | dict(max_rounds=3) for w in WORKERS]
        with self.assertRaisesRegex(LedgerError, "減少輪數.*本機設定"):
            self.propose(workers=both)
        self.assertEqual(self.count(), (0, 0, 0))
        self.ledger.limits = Limits(max_dispatches=6)
        self.approve(workers=both)
        self.assertEqual(self.ledger.get_grant(self.grant)["max_dispatches"], 6)

    def test_baseline_and_snapshot_require_all_reads_existing_file_modifications_only(self):
        with patch.object(team.collaboration, "_baseline", return_value=digest("changed")):
            with self.assertRaisesRegex(LedgerError, "基準"):
                self.propose()
        self.approve()
        for change in (dict(read_scope=["shared.txt"]), dict(write_scope={"api.py": "create"}),
                       dict(write_scope={"api.py": "delete"}), dict(source_manifest_sha256=digest("drift"))):
            snapshot = self.snapshot(FIRST)
            self.receipts[snapshot.run_id].update(change)
            with self.subTest(change=change), self.assertRaisesRegex(LedgerError, "快照"):
                team.derive_round(self.ledger, self.grant, participant=FIRST, snapshot=snapshot)
        self.assertEqual(self.count(), (1, 1, 0))

    def test_both_approval_methods_inherit_one_grant_and_parent_cannot_reserve(self):
        for via in ("codex_prompt", "manual_cli"):
            self.approve(via=via)
            args = self.derive()
            parent, child = (self.ledger.get_grant(gid) for gid in (self.grant, args["grant_id"]))
            self.assertEqual(parent["status"], "ACTIVE")
            self.assertEqual(child["approval_evidence"], "derived:" + self.grant)
            self.assertEqual((child["approved_via"], child["approved_at"], child["expires_at"]),
                             (via, parent["approved_at"], parent["expires_at"]))
            self.assertEqual(child["max_dispatches"], 1)
            with self.assertRaisesRegex(LedgerError, "團隊授權"):
                self.ledger.check_and_reserve(**(args | dict(grant_id=self.grant)))
            self.ledger.check_and_reserve(**args)
            self.ledger.transition(args["run_id"], "RESERVED", "CANCELLED")
            self.finish()
            self.finish(SECOND)
            self.ledger.check_and_reserve(**self.derive("integration"))
            self.ledger.transition(self.status()["integration_run_id"], "RESERVED", "CANCELLED")

    def test_proposal_limit_excludes_children_and_ordinary_cards_stay_restricted(self):
        self.approve()
        for _ in range(4):
            self.derive()
        self.propose()
        with self.assertRaisesRegex(LedgerError, "two proposals"):
            self.propose()
        options = dict(repo_root=self.repo, task_key="plain", trigger_ids=["T5"], prepare_mode="explicit",
                       allowed_templates=["review"], allowed_targets=[dict(adapter="fake", model="fake", effort_max="low")],
                       timeout_seconds=30, workspace_path=self.root, task_sha256=digest("plain"),
                       ttl_minutes=10, max_dispatches=2)
        sha = self.ledger.create_card("plain", **options)
        with self.assertRaisesRegex(LedgerError, "single-dispatch"):
            self.ledger.approve("plain", sha, via="codex_prompt")
        for kind in ("team", "integration", "round"):
            with self.assertRaisesRegex(LedgerError, "一般出卡"):
                self.ledger.create_card(kind, **options, delivery_scope={"joint_task": dict(version=2, kind=kind)})

    def test_modified_child_fields_rejected_at_creation_and_reservation(self):
        self.approve(workers=[WORKERS[0] | dict(adapter="claude-print", profile="claude-write-v1",
                                                cli_version="0.0.0", effort="medium"), WORKERS[1]])
        args = self.derive()
        grant = self.ledger.get_grant(args["grant_id"])
        original = json.loads(self.ledger.get_card(grant["card_id"])["content_json"])
        changes = {
            "allowed_targets.0.model": "other", "allowed_targets.0.effort_max": "low",
            "allowed_targets.0.adapter": "fake", "timeout_seconds": 61, "task_sha256": digest("changed"),
            "max_dispatches": 2, "delivery_scope.cli_version": "0.0.1", "delivery_scope.profile": "other",
            "delivery_scope.write_scope": {"view.py": "modify"}, "delivery_scope.read_scope": [],
            "delivery_scope.policy.kind": "other", "delivery_scope.limits.max_changed_paths": 21,
            "delivery_scope.policy.limits.max_patch_bytes": 1, "delivery_scope.acceptance_plan": PLAN,
            "delivery_scope.joint_task.shared": [], "delivery_scope.joint_task.participant": SECOND,
            "delivery_scope.joint_task.baseline": digest("other"), "delivery_scope.joint_task.round": 2,
            "delivery_scope.joint_task.inputs": [dict(participant=SECOND)],
            "delivery_scope.joint_task.joint_card_id": "other",
        }
        for path, value in [*changes.items(), ("delivery_scope.joint_task.round", True)]:
            with self.subTest(path=path):
                changed = deepcopy(original)
                target = changed
                *parts, last = path.split(".")
                for part in parts:
                    target = target[int(part) if part.isdigit() else part]
                target[last] = value
                with self.assertRaises(LedgerError):
                    team.issue_derived(self.ledger, changed | {"card_id": "forged"})
                # Rebind both hashes so ordinary card consistency cannot mask a missing team check.
                raw = dump(changed)
                with transaction(self.ledger.database) as db:
                    db.execute("UPDATE cards SET content_json=?,content_sha256=? WHERE card_id=?",
                               (raw, digest(raw), grant["card_id"]))
                    db.execute("UPDATE grants SET dispatch_scope_json=?,allowed_targets=? WHERE grant_id=?",
                               (dump(bound_scope(changed, digest(raw))), dump(changed["allowed_targets"]), args["grant_id"]))
                with self.assertRaises(LedgerError):
                    self.ledger.check_and_reserve(**args)
        self.assertEqual(self.count(), (2, 2, 0))
        self.assertEqual(self.status()["workers"][FIRST]["used"], 0)
        with self.assertRaisesRegex(LedgerError, "思考程度"):
            self.ledger.check_and_reserve(**(self.derive() | dict(effort="low")))


    def test_inputs_staleness_refresh_and_integration_after_all_rounds_spent(self):
        self.approve(dependent=True)
        with self.assertRaisesRegex(LedgerError, "上游"):
            self.derive(SECOND)
        upstream = self.finish()
        with self.assertRaisesRegex(LedgerError, "inputs"):
            self.derive(SECOND, inputs=[])
        self.finish(SECOND)
        self.assertTrue(self.status()["can_integrate"])
        before = self.derive("integration")
        replacement = self.finish()
        self.assertEqual(self.status()["stale"], [SECOND])
        self.assertEqual(self.status()["integration_reason"], "stale")
        with self.assertRaisesRegex(LedgerError, SECOND):
            self.ledger.check_and_reserve(**before)
        with self.assertRaisesRegex(LedgerError, SECOND):
            self.derive("integration")
        inputs = self.status()["workers"][SECOND]["inputs"]
        self.assertEqual([e["participant"] for e in inputs], [FIRST, SECOND])
        self.assertEqual(inputs[0], dict(participant=FIRST, round=2, run_id=replacement,
                                         receipt_sha256=digest(replacement)))
        self.assertNotEqual(inputs[0]["run_id"], upstream)
        self.finish(SECOND)
        for worker in self.status()["workers"].values():
            self.assertFalse(worker["stale"])
            self.assertEqual((worker["used"], worker["remaining"], worker["reason"]), (2, 0, "exhausted"))
        with self.assertRaisesRegex(LedgerError, "用完"):
            self.derive(SECOND)
        self.assertTrue(self.status()["can_integrate"])
        self.ledger.check_and_reserve(**self.derive("integration"))

    def test_issued_round_stale_before_reservation_can_be_reissued(self):
        self.approve(dependent=True)
        self.finish()
        args = self.derive(SECOND)
        self.finish()
        with self.assertRaisesRegex(LedgerError, "inputs"):
            self.ledger.check_and_reserve(**args)
        self.assertEqual(self.status()["workers"][SECOND]["used"], 0)
        self.assertEqual(self.ledger.get_grant(args["grant_id"])["used_dispatches"], 0)
        self.finish(SECOND)
        self.assertEqual(self.status()["workers"][SECOND]["latest"]["round"], 1)

    def test_dependent_waits_and_pending_delivery_keeps_its_inputs_valid(self):
        self.approve(dependent=True)
        self.finish(state="DELIVERED")
        status = self.status()
        self.assertEqual(status["workers"][FIRST]["reason"], "pending")
        self.assertEqual(status["workers"][SECOND]["reason"], "dependency_pending")
        with self.assertRaisesRegex(LedgerError, "上游"):
            self.derive(SECOND)
        self.approve(dependent=True)
        self.finish()
        self.finish(SECOND, state="DELIVERED")
        with self.assertRaisesRegex(LedgerError, "下游"):
            self.derive(FIRST)
        self.assertEqual(self.status()["integration_reason"], "pending")

    def test_independent_worker_can_dispatch_while_pending_and_never_goes_stale(self):
        self.approve()
        self.finish(state="DELIVERED")
        self.assertTrue(self.status()["workers"][SECOND]["can_dispatch"])
        self.finish(SECOND)
        self.approve()
        self.finish()
        self.finish(SECOND)
        other = self.status()["workers"][SECOND]
        self.finish()
        self.assertEqual(other, self.status()["workers"][SECOND])
        self.assertTrue(self.status()["can_integrate"])

    def test_cancel_and_pre_submit_refund_and_integration_is_unique(self):
        self.approve()
        for role in (FIRST, SECOND, "integration"):
            for pre_submit in (False, True):
                args = self.derive(role)
                run = self.ledger.check_and_reserve(**args)
                if pre_submit:
                    self.ledger.transition(run, "RESERVED", "PREPARED")
                    self.ledger.transition(run, "PREPARED", "LAUNCHING")
                    self.ledger.transition(run, "LAUNCHING", "FAILED_PRE_SUBMIT", reason="auth_missing")
                else:
                    self.ledger.transition(run, "RESERVED", "CANCELLED")
                self.assertEqual(self.ledger.get_grant(args["grant_id"])["used_dispatches"], 0)
                if role == "integration":
                    self.assertTrue(self.status()["can_integrate"])
                else:
                    self.assertEqual(self.status()["workers"][role]["used"], 0)
            if role != "integration":
                self.finish(role)
        existing = self.derive(FIRST)
        another = self.derive("integration")
        integrated = self.finish("integration")
        self.assertEqual(self.status()["integration_run_id"], integrated)
        for role in (FIRST, SECOND, "integration"):
            with self.assertRaisesRegex(LedgerError, "已保留整合"):
                self.derive(role)
        for args in (existing, another):
            with self.assertRaisesRegex(LedgerError, "已保留整合"):
                self.ledger.check_and_reserve(**args)

    def test_failure_timeout_unknown_blocked_checks_and_reconciliation_stop_entire_team(self):
        outcomes = [
            ("TIMED_OUT", None), ("SUBMISSION_UNKNOWN", None), ("ABANDONED", None), ("FAILED", "execution_error"),
            ("FAILED", "scope_violation"), ("FAILED", "delivery_collection_failed"), ("FAILED", "no_change"),
            ("FAILED", "core_failed"), ("FAILED", "stale"), ("FAILED", "verification_failed"),
            ("DELIVERED", "checker_error"), ("SUCCEEDED", "reconciled"),
        ]
        for index, (state, reason) in enumerate(outcomes):
            with self.subTest(state=state, reason=reason):
                # An unresolved submission also holds the ledger-wide execution slot.
                self.ledger = GrantLedger(self.root / f"outcome-{index}.db", clock=lambda: self.now)
                self.approve(task_id=f"menu-{index}")
                self.finish()
                self.finish(SECOND)
                existing = self.derive("integration")
                run_id = self.finish(state=state, reason=reason, blocked=state == "DELIVERED")
                if reason == "reconciled":
                    with transaction(self.ledger.database) as db:
                        event(db, run_id, timestamp(self.now), "RUNNING", "SUBMISSION_UNKNOWN")
                status = self.status()
                self.assertEqual(status["failed_runs"], [run_id])
                self.assertEqual(status["stop_reason"], "failed")
                self.assertEqual(status["workers"][FIRST]["used"], 2)
                for role in (FIRST, SECOND, "integration"):
                    with self.assertRaisesRegex(LedgerError, "失敗"):
                        self.derive(role)
                with self.assertRaises(LedgerError):
                    self.ledger.check_and_reserve(**existing)

    def test_expired_closed_and_superseded_block_creation_and_reservation(self):
        for stop in ("expired", "closed", "superseded"):
            with self.subTest(stop=stop):
                self.approve(task_id="menu-" + stop)
                self.finish()
                self.finish(SECOND)
                pending = self.derive()
                integrated = self.derive("integration")
                if stop == "expired":
                    self.now += timedelta(minutes=120)
                elif stop == "closed":
                    self.ledger.close(self.grant)
                else:
                    sha = self.ledger.create_card("another", repo_root=self.repo, task_key="different",
                        trigger_ids=["T5"], prepare_mode="explicit", allowed_templates=["review"],
                        allowed_targets=[dict(adapter="fake", model="other", effort_max="low")],
                        max_dispatches=1, ttl_minutes=5)
                    self.ledger.approve("another", sha, via="manual_cli")
                self.assertEqual(self.status()["stop_reason"], stop)
                for args in (pending, integrated):
                    with self.assertRaises(LedgerError):
                        self.ledger.check_and_reserve(**args)
                for role in (FIRST, "integration"):
                    with self.assertRaises(LedgerError):
                        self.derive(role)
                self.assertEqual(self.status()["workers"][FIRST]["remaining"], 1)

    def test_remaining_time_is_inclusive_and_projection_does_not_write(self):
        self.approve(ttl_minutes=1)
        args = self.derive()
        self.now += timedelta(microseconds=1)
        before = self.ledger.database.read_bytes()
        self.assertEqual(self.status()["workers"][FIRST]["reason"], "insufficient_time")
        self.assertEqual(before, self.ledger.database.read_bytes())
        with self.assertRaisesRegex(LedgerError, "剩餘"):
            self.ledger.check_and_reserve(**args)
        with self.assertRaisesRegex(LedgerError, "剩餘"):
            self.derive()
        self.assertEqual(self.status()["workers"][FIRST]["used"], 0)

    def test_two_processes_only_one_reserves_round(self):
        self.approve()
        self.assertEqual(self.reserve_pair(self.derive(), self.derive()), [0, 13])
        self.assertEqual(self.status()["workers"][FIRST]["used"], 1)
        self.assertEqual(self.count(), (3, 3, 1))

    def test_two_processes_reserve_distinct_workers_once_each(self):
        self.approve()
        self.assertEqual(self.reserve_pair(self.derive(), self.derive(SECOND)), [0, 0])
        self.assertEqual([w["used"] for w in self.status()["workers"].values()], [1, 1])
        self.assertEqual(self.count(), (3, 3, 2))

    def reserve_pair(self, first, second):
        context = get_context("spawn")
        ready, results = context.Barrier(2), context.Queue()
        processes = [context.Process(target=reserve_process, args=(self.ledger.database, ready, results, args))
                     for args in (first, second)]
        for process in processes:
            process.start()
        try:
            for process in processes:
                process.join(timeout=90)
                self.assertEqual(process.exitcode, 0)
            return sorted(results.get(timeout=5) for _ in processes)
        finally:
            for process in processes:
                if process.is_alive():
                    process.terminate()
                    process.join(timeout=5)
            results.close()

    def test_only_independent_sibling_can_reserve_and_resume(self):
        from mah.run_manager import RunManager

        self.approve()
        self.finish()
        self.finish(SECOND)
        first, second, third, integration = self.derive(), self.derive(SECOND), self.derive(), self.derive("integration")

        def blocked(args):
            with self.assertRaises(LedgerError) as exc:
                self.ledger.check_and_reserve(**args)
            self.assertEqual(exc.exception.code, 13)
            self.assertEqual(self.ledger.get_grant(args["grant_id"])["used_dispatches"], 0)
            self.assertIsNone(self.ledger.get_run(args["run_id"]))

        self.ledger.check_and_reserve(**first)
        blocked(integration)
        blocked(third)
        self.assertTrue(self.status()["workers"][SECOND]["can_dispatch"])
        self.ledger.check_and_reserve(**second)
        blocked(third)
        self.assertFalse(self.status()["can_integrate"])
        parent = self.ledger.get_card(self.proposal["card_id"])
        team_data = json.loads(parent["content_json"])["delivery_scope"]["joint_task"]
        for spec, args in zip(team_data["workers"], (first, second)):
            grant = self.ledger.get_grant(args["grant_id"])
            scope = json.loads(grant["dispatch_scope_json"])["delivery_scope"]
            task = team._round_bytes(team_data, spec, 2, scope["joint_task"]["inputs"], "", b"")
            RunManager(self.ledger)._check_reserved_round(
                grant, args["run_id"], args["adapter"], args["model"], args["effort"],
                task, args["workspace_path"], args["timeout_seconds"])
            self.assertEqual(grant["used_dispatches"], 1)

    def test_failed_worker_refunds_parked_peer_in_same_transaction(self):
        self.approve()
        first = self.ledger.check_and_reserve(**self.derive())
        second = self.ledger.check_and_reserve(**self.derive(SECOND))
        for rid in (first, second):
            self.ledger.transition(rid, "RESERVED", "PREPARED")
        self.ledger.transition(first, "PREPARED", "LAUNCHING")
        self.ledger.transition(first, "LAUNCHING", "SUBMISSION_UNKNOWN")
        peer = self.ledger.get_run(second)
        self.assertEqual((peer["state"], peer["dispatch_consumed"]), ("CANCELLED", 0))
        self.assertEqual(self.ledger.get_grant(peer["grant_id"])["used_dispatches"], 0)
        self.assertEqual(self.status()["failed_runs"], [first])

    def test_dependent_and_unrelated_tasks_never_share_a_slot(self):
        self.approve(dependent=True)
        self.finish()
        first, second = self.derive(), self.derive(SECOND)
        self.repo = self.root / "other"
        self.repo.mkdir()
        self.controller = self.snapshot("controller")
        self.approve(task_id="other")
        other = self.derive(SECOND)
        self.ledger.check_and_reserve(**first)
        for args in (second, other):
            with self.assertRaises(LedgerError) as exc:
                self.ledger.check_and_reserve(**args)
            self.assertEqual(exc.exception.code, 13)
            self.assertEqual(self.ledger.get_grant(args["grant_id"])["used_dispatches"], 0)
        self.assertEqual(self.status()["workers"][SECOND]["reason"], "busy")

    def test_discussion_schema_and_exact_budget(self):
        self.approve()
        valid = dict(record_count=0, max_bytes=32768, sha256=digest("synthetic section"))
        for bad in ({"record_count": -1}, {"record_count": True}, {"max_bytes": 32769},
                    {"max_bytes": -1}, {"sha256": "invalid"}, {"extra": True}):
            with self.subTest(bad=bad), self.assertRaisesRegex(LedgerError, "討論"):
                self.derive(discussion=valid | bad)
        self.ledger.check_and_reserve(**self.derive(discussion=valid, discussion_data=b"synthetic section"))
        self.assertEqual(self.status()["workers"][FIRST]["used"], 1)

    def test_failed_run_cannot_vanish_by_losing_derived_marker(self):
        self.approve()
        run = self.finish(state="FAILED", reason="execution_error")
        with transaction(self.ledger.database) as db:
            db.execute("UPDATE grants SET approval_evidence=NULL WHERE grant_id="
                       "(SELECT grant_id FROM runs WHERE run_id=?)", (run,))
        with self.assertRaisesRegex(LedgerError, "不一致"):
            self.derive()


    def test_authorization_rechecked_after_snapshot_preflight(self):
        self.approve()

        def close_before_write(snapshot):
            self.ledger.close(self.grant)
            return self.receipts[snapshot.run_id]

        with patch.object(dw, "check_snapshot", side_effect=close_before_write):
            with self.assertRaisesRegex(LedgerError, "已關閉"):
                self.derive()
        self.assertEqual(self.count(), (1, 1, 0))

    def test_integration_must_reuse_exact_frozen_plan_policy_and_receipts(self):
        self.approve()
        self.finish()
        self.finish(SECOND)
        args = self.derive("integration")
        grant = self.ledger.get_grant(args["grant_id"])
        original = json.loads(self.ledger.get_card(grant["card_id"])["content_json"])
        for field in ("acceptance_plan", "inputs", "integrated_task_sha256", "policy", "limits", "profile"):
            draft = deepcopy(original)
            draft["card_id"] = "changed"
            scope = draft["delivery_scope"]
            if field == "acceptance_plan":
                scope[field][0]["argv"].append("another")
            elif field == "inputs":
                scope["joint_task"]["inputs"].reverse()
            elif field == "integrated_task_sha256":
                scope["joint_task"][field] = digest("other")
            else:
                scope[field] = None
            with self.subTest(field=field), self.assertRaisesRegex(LedgerError, field):
                team.issue_derived(self.ledger, draft)
        self.assertEqual(self.count(), (4, 4, 2))

    def test_approval_rebuilds_team_before_allowing_multiple_dispatches(self):
        proposal = self.propose()
        card_id = proposal["card_id"]
        original = json.loads(self.ledger.get_card(card_id)["content_json"])
        for field in ("max_dispatches", "allowed_targets", "integration_acceptance_plan", "workers"):
            card = deepcopy(original)
            joint = card["delivery_scope"]["joint_task"]
            if field == "max_dispatches":
                card[field] += 1
            elif field == "allowed_targets":
                card[field][0]["effort_max"] = "medium"
            elif field == "workers":
                joint[field][0]["write_scope"] = ["app.py"]
            else:
                joint[field][0]["environment_policy_sha256"] = digest("altered")
            raw = dump(card)
            with transaction(self.ledger.database) as db:
                db.execute("UPDATE cards SET content_json=?,content_sha256=? WHERE card_id=?",
                           (raw, digest(raw), card_id))
            with self.subTest(field=field), self.assertRaises(LedgerError):
                self.ledger.approve(card_id, digest(raw), via="codex_prompt")
        self.assertEqual(self.count(), (1, 0, 0))

    def test_missing_grant_scope_does_not_turn_team_into_ordinary_authorization(self):
        from mah.delivery_ledger import DeliveryLedger

        self.approve(via="manual_cli")
        args = self.derive()
        with transaction(self.ledger.database) as db:
            db.execute("UPDATE grants SET dispatch_scope_json=NULL WHERE grant_id=?", (args["grant_id"],))
        with self.assertRaisesRegex(LedgerError, "團隊"):
            self.ledger.check_and_reserve(**args)
        run_id = self.ledger.check_and_reserve(**self.derive())
        with transaction(self.ledger.database) as db:
            db.execute("UPDATE grants SET dispatch_scope_json=NULL WHERE grant_id="
                       "(SELECT grant_id FROM runs WHERE run_id=?)", (run_id,))
            with self.assertRaisesRegex(LedgerError, "團隊"):
                DeliveryLedger.require_direct_decision(db, run_id)

    def test_manual_failure_reason_cannot_claim_no_change(self):
        self.approve()
        run = self.ledger.check_and_reserve(**self.derive())
        with transaction(self.ledger.database) as db:
            db.execute("UPDATE runs SET state='COLLECTING',exit_code=0 WHERE run_id=?", (run,))
            row = db.execute("SELECT * FROM runs WHERE run_id=?", (run,)).fetchone()
            with self.assertRaisesRegex(LedgerError, "收集證據"):
                self.ledger._transition(db, row, "FAILED", reason="no_change")
            self.ledger._transition(db, row, "FAILED", reason="failed_during_collection")
        self.assertEqual(self.status()["stop_reason"], "failed")
