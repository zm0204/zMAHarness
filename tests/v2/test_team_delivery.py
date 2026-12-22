"""Offline team acceptance and one author decision on a real sealed candidate."""
from dataclasses import asdict
from datetime import datetime, timedelta
from functools import cache, partial
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_joint_report
import test_team_plan_flow as flow
from mah import delegate_workspace as dw, joint_report, joint_service, safe_apply, team_delivery as team
from mah import delivery_artifact, team_plan, team_stage
from mah.audit import audit_run
from mah.db import transaction
from mah.delivery_ledger import DeliveryLedger, TERMINAL_EVIDENCE
from mah.delivery_service import DeliveryService
from mah.ledger import GrantLedger, LedgerError, event, expire_grants, timestamp
from mah.team_discussion import TeamDiscussion


class TeamDeliveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixtures = {}
        # Only Git blob lookups by immutable object ID repeat on every source check.
        # Never cache HEAD, index, worktree or approval state.
        git = dw._git
        blob = cache(git)

        def query(repo, *args, **kwargs):
            return (blob if args[0] == "cat-file" else git)(repo, *args, **kwargs)

        cls.enterClassContext(patch.object(dw, "_git", query))

    def integrate(self, mode="one", via="codex_prompt"):
        # Reuse only the expensive setup through collection. Restore the disposable
        # ledger and mutable paths after each test without replacing snapshot roots.
        key = mode, via
        if key not in self.fixtures:
            self.collect(mode, via)
            self.fixtures[key] = (self.case, self.run_id, self.rounds, self.sealed)
        self.case, self.run_id, self.rounds, self.sealed = self.fixtures[key]
        self.f, self.service, self.grant = self.case.f, self.case.service, self.case.grant
        storage = Path(self.enterContext(TemporaryDirectory(dir=self.f.root)))
        self.args = self.f.manager, storage, self.grant
        self.database = self.f.manager.database
        self.board = TeamDiscussion(self.database, "team", self.case.proposal["card_sha256"], clock=self.f.ledger.clock)
        self.run_dir = self.f.manager.root / self.run_id
        self.addCleanup(self.restore, self.database.read_bytes(), self.f.now)

    def restore(self, db, now):
        self.database.write_bytes(db)
        self.f.now = now
        for path, original in self.f.original.items():
            (self.f.repo / path).write_bytes(original)
        for path in (self.database.parent / "safe-apply", self.run_dir / "verification", self.run_dir / "joint"):
            if path.exists():
                self.assertTrue(path.resolve().is_relative_to(self.f.root))
                shutil.rmtree(path)

    def overlays(self, pins):
        journal = self.service.journal
        return [dw.OverlaySource(p["participant"], p["round"], journal._seal(journal.show(p["run_id"])))
                for p in pins]

    def worker(self, role, edits):
        pins = self.case.status()["workers"][role]["inputs"]
        prepare = partial(dw.prepare_snapshot, overlays=self.overlays(pins))
        with patch.object(dw, "prepare_snapshot", prepare):
            run = self.case.launch(role, edits, scenario="success" if edits else "no_change")
        self.rounds.append(run)
        result = self.service.collect(run)
        if edits:
            self.assertEqual(result["gate"], "ready")
            self.case.verify(run)
        else:
            self.assertEqual(result["state_reason"], "no_change")

    def collect(self, mode, via):
        self.case = case = flow.TeamDeliveryTests()
        self.addClassCleanup(case.doCleanups)
        approve = GrantLedger.approve
        snapshot = case.snapshot

        def controller(role):
            self.controller = snapshot(role)
            return self.controller

        def authorize(ledger, card_id, sha, **kwargs):
            evidence = "interactive_terminal_confirmation" if via == "manual_cli" else None
            return approve(ledger, card_id, sha, via=via, evidence=evidence)

        with patch.object(case, "snapshot", controller), patch.object(GrantLedger, "approve", authorize):
            case.setUp()
        self.f, self.service = case.f, case.service
        self.rounds = []
        if mode in ("three", "confirm"):
            self.worker("worker-1", {"ui.py": "ui = 3\n"})
        if mode != "confirm":
            self.worker("worker-1", {"ui.py": flow.CHANGES["ui.py"]})
        self.worker("worker-2", {"contract.txt": flow.CHANGES["contract.txt"]})
        if mode == "confirm":
            self.worker("worker-1", {"ui.py": flow.CHANGES["ui.py"]})
            self.worker("worker-2", {})

        status = case.status()
        self.assertTrue(status["can_integrate"])
        (self.controller.workspace / "src/api.py").write_bytes(flow.CHANGES["src/api.py"].encode())
        confirmations = [team_stage.WorkerConfirmation(p["participant"], p["round"],
                                                       self.service.context(p["run_id"])[2])
                         for p in status["confirmations"]]
        self.sealed = team_stage.seal_team_candidate(
            self.controller, self.overlays(status["integration_inputs"]), dependencies={"worker-2": ["worker-1"]},
            task_id="team", task_sha256=dw._hash(flow.TASK), archive_root=self.f.root / "reviews",
            confirmations=confirmations,
        )
        derive = team_plan.derive_integration

        def with_archive(*args, **kwargs):
            return derive(*args, **(kwargs | {"integrated_review_path": str(self.sealed.path)}))

        with (patch.object(flow, "REVIEW", self.sealed.receipt_sha256),
              patch.object(team_plan, "derive_integration", with_archive)):
            self.run_id = case.launch("integration", flow.CHANGES)
        self.assertEqual(self.service.collect(self.run_id)["gate"], "ready")
        self.assertEqual(case.status()["integration_run_id"], self.run_id)

    def test_audit_tracks_worker_and_integration_source(self):
        self.integrate("confirm")
        for status in ("unchanged", "changed"):
            if status == "changed":
                (self.f.repo / "unselected.txt").write_bytes(b"local change\n")
            for run_id in [*self.rounds, self.run_id]:
                with self.subTest(run_id=run_id, source=status):
                    self.assertEqual(audit_run(self.f.manager.database, run_id)["integrity"]["source"], status)

    def accept(self):
        tests = team.accept(*self.args)
        self.assertEqual([(t["test_id"], t["status"]) for t in tests], [("combined", "passed")])
        return tests

    def publish(self, **options):
        report = team.report(*self.args, **options)
        joint_report.verify_report(report)
        self.sha = report["report_sha256"]
        self.assertEqual(self.service.journal.latest_joint_report(self.run_id)["report_sha256"], self.sha)
        self.expiry = datetime.fromisoformat(report["receipt"]["acceptance"]["expires_at"])
        return report

    def ready(self, *args, **kwargs):
        self.integrate(*args, **kwargs)
        self.accept()
        return self.publish()

    def decide(self, action=None, **options):
        action = action or team.apply
        fields = dict(decision_ref="final:reviewed", reason="作者已確認", report_sha256=getattr(self, "sha", None))
        return action(*self.args, **(fields | options))

    def decisions(self):
        return [e["payload"] for e in self.service.history(self.run_id) if e["kind"] == "decision"]

    def assert_applied(self, result):
        self.assertEqual(result["phase"], "applied")
        self.assertEqual([d["decision"] for d in self.decisions()], ["accept_and_apply"])
        self.assertEqual(self.decisions()[0]["report_sha256"], self.sha)
        for path, original in self.f.original.items():
            expected = flow.CHANGES[path].encode() if path in flow.CHANGES else original
            self.assertEqual((self.f.repo / path).read_bytes(), expected)
            self.assertEqual((self.sealed.path / "candidate" / path).read_bytes(), expected)
        self.assertEqual(self.f.git("rev-parse", "HEAD"), self.f.head)
        self.assertEqual(self.f.git("diff", "--cached", "--name-only"), b"")

    def assert_rejected(self, result):
        self.assertEqual(result["delivery"]["accepted"], "rejected")
        self.assertEqual([d["decision"] for d in self.decisions()], ["reject"])
        self.assertEqual(self.decisions()[0].get("report_sha256"), getattr(self, "sha", None))
        self.f.assert_source_untouched()

    def dispute(self, ambiguity=False):
        request = dict(kind="requirement", summary="更新合約版本", detail="畫面與介面一併升級。", approval_ref="scope")
        head = self.board.post_controller("lead", 0, [request], expected=self.board.create()).head
        issues = [dict(kind="technical", parent="team:1", summary="舊版畫面無法讀取新合約")]
        if ambiguity:
            issues.append(dict(kind="ambiguity", parent="team:1", summary="是否保留舊版入口"))
        self.board.post_worker("worker-1", self.rounds[0], issues, expected=head)

    def resolve(self):
        ruling = dict(kind="ruling", parent="team:2", summary="同步更新畫面", reason="避免混用兩個版本")
        self.board.post_controller("lead", 0, [ruling], expected=self.board.audit().head)

    def test_apply_one_round_each_writes_only_approved_files_once(self):
        self.integrate()
        with patch.object(joint_service, "_run_tests", wraps=joint_service._run_tests) as execute:
            self.assertEqual(self.accept(), self.accept())
            execute.assert_called_once()
            root, plan, _, manifest, modes = execute.call_args.args
            candidate = team_stage.verify_team_candidate(self.sealed)["candidate"]
            self.assertEqual(dw._digest(manifest), candidate["manifest_sha256"])
            self.assertEqual(modes, candidate["modes"])
            self.assertNotIn(root, (self.f.repo, self.sealed.path / "candidate"))
            card = json.loads(self.f.ledger.get_card(self.case.proposal["card_id"])["content_json"])
            self.assertEqual(plan, card["delivery_scope"]["joint_task"]["integration_acceptance_plan"])
        notes = {role: [dict(test_id=role + "-smoke", status="passed")] for role in flow.FILES}
        report = self.publish(self_tests=notes)
        self.assertEqual(set(report["receipt"]["acceptance_plan"]), {"combined"})
        self.assertFalse(report["receipt"]["blockers"])
        self.assertIn("【討論摘要】\n無", report["text"])
        self.assertIn("額度可能共用", report["text"])
        self.assertEqual(report["text"].count("開發自測"), 3)
        receipt = team_stage.verify_team_candidate(self.sealed)
        for role, path in flow.FILES.items():
            self.assertIn(role + "-smoke", report["text"])
            self.assertIn(path, report["text"])
            self.assertIn((receipt if role == "controller" else receipt["workers"])[role]["patch_sha256"],
                          report["text"])
        self.f.assert_source_untouched()
        with patch.object(safe_apply, "_install", wraps=safe_apply._install) as install:
            result = self.decide()
            self.assertEqual(self.decide(), result)
            self.assertEqual(team.recover(*self.args), result)
            self.assertEqual(install.call_count, len(flow.CHANGES))
        self.assert_applied(result)

    def test_upstream_revised_downstream_confirmation_survives_apply(self):
        report = self.ready("confirm")
        workers = report["receipt"]["summary"]["workers"]
        for role in workers:
            rows = workers[role]["rounds"]
            self.assertEqual([(r["round"], r["changed"]) for r in rows], [(1, True), (2, role == "worker-1")])
            for row in rows:
                self.assertIsNotNone(row["duration_seconds"])
                self.assertIsNone(row["total_tokens"])
                self.assertIsNone(row["cost_usd"])
        self.assertIn("未改檔（確認輪）", report["text"])
        self.assert_applied(self.decide())

    def test_no_edit_usage_requires_the_complete_execution_binding(self):
        with TemporaryDirectory() as root:
            ledger = GrantLedger(Path(root) / "ledger.sqlite3")
            journal = DeliveryLedger(ledger, Path(root) / "runs")
            row = dict(adapter="claude-print", run_id="confirmation", receipt_sha256=None)
            folder = journal.root / row["run_id"]
            folder.mkdir(parents=True)
            capture = dict(run_id=row["run_id"], total_tokens=123, cost_usd=0.25)
            files = [folder / name for name in delivery_artifact.EVIDENCE_FILES[:-1]]
            for path in files:
                path.write_bytes(dw.canonical(capture if path.name == "capture.json" else {"file": path.name}))
            binding = delivery_artifact.ExecutionBinding(*(dw._hash(p.read_bytes()) for p in files))
            with transaction(ledger.database) as db:
                event(db, row["run_id"], timestamp(ledger.clock()), "COLLECTING", "FAILED",
                      dict(no_change_execution_sha256=dw._digest(asdict(binding))))
                self.assertEqual(team._capture(db, journal, row), capture)
                for path in files:
                    with self.subTest(path=path.name):
                        raw = path.read_bytes()
                        path.write_bytes(raw + b" ")
                        self.assertEqual(team._capture(db, journal, row), {})
                        path.write_bytes(raw)

    def test_reject_without_published_report(self):
        self.integrate()
        self.accept()
        result = self.decide(team.reject)
        self.assertEqual(self.decide(team.reject), result)
        self.assert_rejected(result)

    def test_reject_without_report_binds_pass_seen_before_confirmation(self):
        self.integrate()
        self.accept()

        def renew(action, task_id, repo, document):
            self.assertEqual(action, "reject")
            self.assertIsNone(document)
            self.f.now += timedelta(minutes=30)
            self.accept()
            return TERMINAL_EVIDENCE

        with self.assertRaisesRegex(LedgerError, "驗收已更新"):
            self.decide(team.reject, approved_via="manual_cli", confirm=renew)
        self.assertEqual(self.decisions(), [])
        self.f.assert_source_untouched()

    def test_open_issues_block_apply_but_allow_reject(self):
        self.integrate()
        self.dispute(ambiguity=True)
        self.accept()
        report = self.publish()
        self.assertGreaterEqual(len(report["receipt"]["blockers"]), 2)
        for summary in ("舊版畫面無法讀取新合約", "是否保留舊版入口"):
            self.assertIn(summary, report["text"])
        with self.assertRaises((LedgerError, joint_report.ReportError)):
            self.decide()
        self.assert_rejected(self.decide(team.reject))

    def test_new_discussion_invalidates_report_and_resolved_issues_remain_visible(self):
        self.ready("three")
        self.dispute(ambiguity=True)
        self.resolve()
        outcome = dict(kind="user_decision", parent="team:3", summary="移除舊版入口", approval_ref="author")
        head = self.board.post_user_decision(outcome, expected=self.board.audit().head).head
        with self.assertRaises((LedgerError, joint_report.ReportError)):
            self.decide()
        self.assertEqual(self.decisions(), [])
        self.f.assert_source_untouched()
        report = self.publish()
        self.assertEqual(report["receipt"]["summary"]["discussion"]["head"],
                         {"seq": head.seq, "sha256": head.sha256})
        for line in ("舊版畫面無法讀取新合約", "同步更新畫面", "避免混用兩個版本", "是否保留舊版入口", "移除舊版入口"):
            self.assertIn(line, report["text"])
        self.assertEqual(report["receipt"]["blockers"], [])
        self.assert_applied(self.decide())

    def test_missing_payload_or_broken_discussion_chain_stops_publication(self):
        self.integrate()
        self.dispute()
        self.accept()
        with transaction(self.database) as db:
            db.execute("DELETE FROM team_discussion_payloads WHERE seq=1")
        self.assertTrue(self.board.audit().missing_refs)
        with self.assertRaises(LedgerError):
            self.publish()
        with self.assertRaises(LedgerError):
            self.decide(team.reject)
        with transaction(self.database) as db:
            db.execute("DELETE FROM team_discussion_audit WHERE seq=2")
        with self.assertRaises(LedgerError):
            self.publish()
        with self.assertRaises(LedgerError):
            self.decide(team.reject)
        self.assertIsNone(self.service.journal.latest_joint_report(self.run_id))

    def test_missing_previously_pinned_discussion_cannot_be_reported_as_empty(self):
        self.integrate()
        self.dispute()
        self.accept()
        self.publish()
        with transaction(self.database) as db:
            for table in ("team_discussion_payloads", "team_discussion_audit", "team_discussion_batches",
                          "team_discussion_heads", "team_discussions"):
                db.execute(f"DELETE FROM {table} WHERE task_id=?", ("team",))
        self.assertIsNone(self.board.audit())
        with self.assertRaises(LedgerError):
            self.publish()
        with self.assertRaises(LedgerError):
            self.decide()
        self.assertEqual(self.decisions(), [])
        self.f.assert_source_untouched()

    def test_decisions_require_latest_full_report_hash(self):
        self.ready()
        old = self.sha
        self.f.tick()
        self.publish()
        self.assertNotEqual(old, self.sha)
        for action in (team.apply, team.reject):
            for invalid in (old, None, self.sha[:12]):
                with self.subTest(action=action.__name__, invalid=invalid):
                    with self.assertRaises((LedgerError, joint_report.ReportError)):
                        self.decide(action, report_sha256=invalid)
        self.assertEqual(self.decisions(), [])
        self.f.assert_source_untouched()

    def test_card_and_grant_ids_cannot_be_decision_refs(self):
        self.ready()
        with transaction(self.database) as db:
            ids = {item for row in db.execute("SELECT card_id, grant_id FROM grants") for item in row}
        self.assertEqual(len(ids), 8)
        for value in ids:
            for ref in (value, "final:" + value):
                with self.subTest(ref=ref), self.assertRaises((LedgerError, joint_report.ReportError)):
                    self.decide(team.reject, decision_ref=ref)
        self.assertEqual(self.decisions(), [])
        self.f.assert_source_untouched()

    def test_expiry_renews_same_candidate_and_recorded_expired_grant(self):
        before = self.ready()
        self.assertEqual(self.expiry - self.f.now, timedelta(minutes=30))
        subject = before["receipt"]["subject"]
        self.f.now = self.expiry
        with self.assertRaises((LedgerError, joint_report.ReportError)):
            self.publish()
        with self.assertRaises((LedgerError, joint_report.ReportError)):
            self.decide()
        self.f.now = datetime.fromisoformat(self.f.ledger.get_grant(self.grant)["expires_at"])
        with transaction(self.database) as db:
            expire_grants(db, timestamp(self.f.now))
        self.assertEqual(self.f.ledger.get_grant(self.grant)["status"], "EXPIRED")
        with (patch.object(self.f.ledger, "check_and_reserve", side_effect=AssertionError("new Run")),
              patch.object(team_stage, "seal_team_candidate", side_effect=AssertionError("new candidate"))):
            self.accept()
            with self.assertRaises((LedgerError, joint_report.ReportError)):
                self.decide()
            current = self.publish()
            self.assertEqual(subject, current["receipt"]["subject"])
            self.assertNotEqual(before["report_sha256"], self.sha)
            verified = [e["payload"] for e in self.service.history(self.run_id) if e["kind"] == "verified"]
            self.assertEqual(len(verified), 2)
            self.assertEqual(verified[1]["previous_verification_sha256"], verified[0]["verification_receipt_sha256"])
            self.assertNotEqual(verified[0]["tests_sha256"], verified[1]["tests_sha256"])
            self.assert_applied(self.decide())

    def test_failed_renewal_cannot_replay_original_pass(self):
        self.ready()
        self.f.now = self.expiry
        verified = self.service.history(self.run_id)[-1]["payload"]
        path = self.run_dir / "verification" / verified["review_sha256"] / "verification.receipt.json"
        passed = json.loads(path.read_bytes())["evidence"]
        execute, verify = joint_service._run_tests, DeliveryService.verify

        def corrupt_fresh_copy(root, plan, logs, *candidate):
            self.assertNotEqual(str(root), passed["acceptance_root"])
            self.assertEqual((root / "ui.py").read_bytes(), flow.CHANGES["ui.py"].encode())
            (root / "ui.py").write_bytes(b"unexpected data")
            return execute(root, plan, logs, *candidate)

        def substitute(service, run_id, evidence, **kwargs):
            evidence.write_bytes(dw.canonical(passed))
            return verify(service, run_id, evidence, **kwargs)

        with (patch.object(joint_service, "_run_tests", corrupt_fresh_copy),
              patch.object(DeliveryService, "verify", substitute)):
            tests = team.accept(*self.args)
        self.assertEqual(tests[0]["status"], "failed")
        self.assertEqual(self.service.history(self.run_id)[-1]["kind"], "invalidated")
        with self.assertRaises(LedgerError):
            self.publish()
        self.f.assert_source_untouched()

    def test_valid_single_worker_override_cannot_approve_a_team_candidate(self):
        receipt = self.ready()["receipt"]
        gate = test_joint_report.overridden()["gate"]
        gate["check"]["subject_sha256"] = receipt["subject_sha256"]
        gate["override"]["check_sha256"] = joint_report.digest(gate["check"])
        acceptance = receipt["acceptance"] | {"gate_sha256": joint_report.digest(gate)}
        with self.assertRaises(joint_report.ReportError):
            joint_report.build_team_report(
                subject=receipt["subject"], summary=receipt["summary"], acceptance_plan=receipt["acceptance_plan"],
                acceptance=acceptance, gate=gate, reported_at=receipt["reported_at"])
        self.f.assert_source_untouched()

    def test_expired_grant_forbids_first_acceptance(self):
        self.integrate()
        self.f.now = datetime.fromisoformat(self.f.ledger.get_grant(self.grant)["expires_at"])
        for status in ("ACTIVE", "EXPIRED"):
            with self.subTest(status=status), patch.object(joint_service, "_run_tests") as run:
                # get_grant itself expires outstanding grants. Observe both persisted states.
                with transaction(self.database) as db:
                    row = db.execute("SELECT status FROM grants WHERE grant_id=?", (self.grant,)).fetchone()
                    self.assertEqual(row[0], status)
                with self.assertRaises(LedgerError):
                    self.accept()
                run.assert_not_called()
                self.assertFalse(self.service.result(self.run_id)["delivery"]["verified"])
            with transaction(self.database) as db:
                expire_grants(db, timestamp(self.f.now))

    def test_grant_expires_before_first_write_but_verified_integration_can_finish(self):
        self.integrate()
        self.f.now = datetime.fromisoformat(self.f.ledger.get_grant(self.grant)["expires_at"]) - timedelta(minutes=1)
        self.accept()
        self.publish()
        self.f.now += timedelta(minutes=1)
        self.assertEqual(self.f.ledger.get_grant(self.grant)["status"], "EXPIRED")
        self.assert_applied(self.decide())

    def test_closed_or_superseded_grant_stops_every_step(self):
        self.ready()
        for status in ("CLOSED", "SUPERSEDED"):
            with transaction(self.database) as db:
                db.execute("UPDATE grants SET status=? WHERE grant_id=?", (status, self.grant))
            for operation in (self.accept, self.publish, self.decide, partial(self.decide, team.reject)):
                with self.subTest(status=status, operation=operation), self.assertRaises(LedgerError):
                    operation()
        self.assertEqual(self.decisions(), [])
        self.f.assert_source_untouched()

    def check_manual(self, original, current, action):
        report = self.ready(via=original)
        for choice in (team.apply, team.reject):
            for confirm in (None, lambda *args: "denied"):
                with self.subTest(choice=choice.__name__, confirm=confirm), self.assertRaises(LedgerError):
                    self.decide(choice, approved_via=current, confirm=confirm)
        self.assertEqual(self.decisions(), [])
        self.f.assert_source_untouched()
        calls = []

        def confirm(choice, task_id, repo, presented):
            self.assertEqual((choice, task_id, presented), (action.__name__, "team", report))
            self.assertEqual(Path(repo).resolve(), self.f.repo)
            calls.append(choice)
            return TERMINAL_EVIDENCE

        result = self.decide(action, approved_via=current, confirm=confirm)
        self.assertEqual(calls, [action.__name__])
        self.assertEqual(self.decisions()[0]["approved_via"], "manual_cli")
        self.assertEqual(self.decisions()[0]["approval_evidence"], TERMINAL_EVIDENCE)
        if action is team.apply:
            self.assert_applied(result)
        else:
            self.assert_rejected(result)

    def test_manual_card_survives_switch_to_prompt(self):
        self.check_manual("manual_cli", "codex_prompt", team.apply)

    def test_current_manual_setting_also_requires_terminal(self):
        self.check_manual("codex_prompt", "manual_cli", team.reject)

    def test_candidate_verification_and_report_tampering_each_stop_apply(self):
        self.ready()
        verified = self.service.history(self.run_id)[-1]["payload"]
        archive = self.run_dir / "verification" / verified["review_sha256"]
        for path in (self.sealed.path / "candidate/ui.py", archive / "verification.receipt.json",
                     archive / "0.stdout.log", self.run_dir / "joint" / (self.sha + ".json")):
            with self.subTest(path=path):
                saved = path.read_bytes()
                try:
                    path.write_bytes(saved + b"x")
                    with self.assertRaises((LedgerError, joint_report.ReportError)):
                        self.decide()
                    self.assertEqual(self.decisions(), [])
                    self.f.assert_source_untouched()
                finally:
                    path.write_bytes(saved)
        self.assert_applied(self.decide())

    def test_integration_must_match_candidate_inputs_and_confirmations(self):
        self.integrate("confirm")
        joint = self.service.context(self.run_id)[1]["joint_task"]
        for field in ("inputs", "confirmations"):
            self.assertTrue(joint[field])
            with self.subTest(field=field), self.assertRaisesRegex(LedgerError, field):
                team.verify_candidate(joint | {field: joint[field][:-1]})
        self.accept()

    def test_generic_commands_and_round_grants_never_finalize_team_runs(self):
        self.ready()
        for run_id in (*self.rounds, self.run_id):
            history = self.service.history(run_id)
            verification = history[-1]["payload"]["verification_receipt_sha256"]
            for action in ("verify", "accept", "reject", "reject-result"):
                accepted = action == "accept"
                path = joint_service._decision_file(self.args[1], "team", dict(
                    operation_id="generic-" + action, delivery_id=run_id, decision="accept" if accepted else "reject",
                    reason="offline", decision_ref="final:generic", approved_via="codex_prompt",
                    verification_receipt_sha256=verification if accepted else None,
                ))
                args = SimpleNamespace(group=action, run_id=run_id, evidence_file=None, decision_file=path)
                with self.subTest(run_id=run_id, action=action), self.assertRaises(LedgerError):
                    self.service.command(args)
            grant = self.f.ledger.get_run(run_id)["grant_id"]
            for action in (team.apply, team.reject):
                with self.subTest(action=action.__name__, grant=grant), self.assertRaises(LedgerError):
                    action(*self.args[:2], grant, reason="offline", decision_ref="final:child", report_sha256=self.sha)
            self.assertEqual(self.service.history(run_id), history)
        self.f.assert_source_untouched()

    def test_decision_rechecks_approval_time_and_discussion_inside_transaction(self):
        self.ready()
        validate = DeliveryLedger._validate

        def drift(journal, db, *args, **kwargs):
            self.assertTrue(db.in_transaction)
            if change == "closed":
                db.execute("UPDATE grants SET status='CLOSED' WHERE grant_id=?", (self.grant,))
            elif change == "expired":
                self.f.now = self.expiry
            else:
                self.post_during_transaction(db)
            return validate(journal, db, *args, **kwargs)

        now = self.f.now
        for change in ("closed", "expired", "discussion"):
            with self.subTest(change=change), patch.object(DeliveryLedger, "_validate", autospec=True,
                                                           side_effect=drift) as hook:
                with self.assertRaises(LedgerError):
                    self.decide()
                hook.assert_called_once()
                self.assertIsNone(self.board.audit())
                self.assertEqual(self.decisions(), [])
                self.f.assert_source_untouched()
            self.f.now = now

    def post_during_transaction(self, db):
        self.assertTrue(db.in_transaction)
        request = dict(kind="requirement", summary="新增需求", detail="請再核對介面。", approval_ref="updated")
        self.board.post_controller("lead", 0, [request], expected=self.board.create(db=db), db=db)

    def test_first_write_rechecks_discussion_inside_transaction(self):
        self.ready()
        latest = safe_apply._latest_joint_report

        def drift(db, run_id):
            self.post_during_transaction(db)
            return latest(db, run_id)

        with (patch.object(safe_apply, "_latest_joint_report", side_effect=drift) as hook,
              patch.object(safe_apply, "_install", side_effect=AssertionError("stale discussion")),
              self.assertRaises(LedgerError)):
            self.decide()
        hook.assert_called_once()
        self.assertIsNone(self.board.audit())
        self.assertEqual(len(self.decisions()), 1)
        self.f.assert_source_untouched()

    def test_expiry_at_first_write_ends_without_retry(self):
        self.ready()
        guard = safe_apply._guard

        def expire(*args):
            guard(*args)
            self.f.now = self.expiry

        with (patch.object(safe_apply, "_guard", side_effect=expire),
              patch.object(safe_apply, "_install", side_effect=AssertionError("expired")),
              self.assertRaises(LedgerError)):
            self.decide()
        result = team.recover(*self.args)
        self.assertEqual((result["phase"], result["started"], result["failure"]), ("aborted", 0, "acceptance_expired"))
        self.assertEqual(team.recover(*self.args), result)
        with self.assertRaises(LedgerError):
            self.decide(decision_ref="final:retry")
        self.assertEqual(len(self.decisions()), 1)
        self.f.assert_source_untouched()

    def test_clock_rollback_before_first_write_stops_installation(self):
        self.ready()
        guard = safe_apply._guard

        def rewind(*args):
            guard(*args)
            self.f.now -= timedelta(seconds=1)

        with (patch.object(safe_apply, "_guard", side_effect=rewind),
              patch.object(safe_apply, "_install", side_effect=AssertionError("clock moved backwards")),
              self.assertRaisesRegex(LedgerError, "時鐘")):
            self.decide()
        self.assertEqual(team.recover(*self.args)["phase"], "aborted")
        self.f.assert_source_untouched()

    def interrupt_decision(self):
        self.ready()
        with (patch.object(safe_apply, "apply_accepted", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.decide()
        self.f.assert_source_untouched()
        self.assertEqual(len(self.decisions()), 1)

    def test_recover_unstarted_writeback_without_repeating_decision(self):
        self.interrupt_decision()
        with patch.object(safe_apply, "_install", wraps=safe_apply._install) as install:
            result = team.recover(*self.args)
            self.assertEqual(team.recover(*self.args), result)
            self.assert_applied(result)
            self.assertEqual(install.call_count, len(flow.CHANGES))

    def test_expired_unstarted_recovery_is_terminal(self):
        self.interrupt_decision()
        self.f.now = self.expiry
        result = team.recover(*self.args)
        self.assertEqual((result["phase"], result["started"], result["failure"]), ("aborted", 0, "acceptance_expired"))
        self.assertEqual(team.recover(*self.args), result)
        self.assertEqual(len(self.decisions()), 1)
        self.f.assert_source_untouched()

    def test_interrupted_write_rolls_back_even_after_expiry(self):
        self.ready()
        install = safe_apply._install

        def stop(*args):
            install(*args)
            raise KeyboardInterrupt

        with (patch.object(safe_apply, "_install", side_effect=stop),
              patch.object(safe_apply, "_rollback", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.decide()
        changed = [p for p, raw in self.f.original.items() if (self.f.repo / p).read_bytes() != raw]
        self.assertEqual(len(changed), 1)
        self.f.now = self.expiry
        result = team.recover(*self.args)
        self.assertEqual(result["phase"], "rolled_back")
        self.assertEqual(team.recover(*self.args), result)
        self.assertEqual(len(self.decisions()), 1)
        self.f.assert_source_untouched()

    def test_expiry_after_first_write_finishes_remaining_files(self):
        self.ready()
        install = safe_apply._install

        def expire(*args):
            install(*args)
            self.f.now = self.expiry

        with patch.object(safe_apply, "_install", side_effect=expire):
            self.assert_applied(self.decide())

    def test_source_head_or_index_drift_stops_writeback(self):
        self.ready()
        f = self.f
        for change in ("file", "index", "head"):
            with self.subTest(change=change):
                try:
                    if change == "file":
                        (f.repo / "ui.py").write_bytes(b"local edits\n")
                    elif change == "index":
                        f.git("update-index", "--chmod=+x", "ui.py")
                        self.assertTrue(f.git("diff", "--cached", "--name-only"))
                    else:
                        f.git("-c", "user.name=Fixture", "-c", "user.email=test@example.com",
                              "-c", "commit.gpgSign=false", "commit", "--allow-empty", "-qm", "new head")
                        self.assertNotEqual(f.head, f.git("rev-parse", "HEAD"))
                    before = {path: (f.repo / path).read_bytes() for path in f.original}
                    with self.assertRaises(LedgerError):
                        self.decide()
                    self.assertEqual({path: (f.repo / path).read_bytes() for path in f.original}, before)
                    self.assertEqual(self.decisions(), [])
                finally:
                    if change == "file":
                        (f.repo / "ui.py").write_bytes(f.original["ui.py"])
                    elif change == "index":
                        f.git("read-tree", "HEAD")
                    else:
                        f.git("update-ref", "HEAD", f.head.decode().strip())
        self.f.assert_source_untouched()

    def test_legacy_joint_reports_rebuild_byte_for_byte(self):
        # Complete canonical documents, including text, captured from the original renderer.
        for example, expected in (
            (test_joint_report.example, "fb97dfa6165e0c1d55b28147b4807bf074c32219da61df8a6583a54bc36e498b"),
            (test_joint_report.overridden, "0363c5751ed26539e345af4daff87febe425a9764a05bc917175d36fecf15b47"),
        ):
            document = joint_report._legacy_report(joint_report.build_report(**example()))
            self.assertEqual(joint_report.digest(document), expected)
            self.assertEqual(joint_report.verify_report(document), document["receipt"])
