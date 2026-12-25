"""Independent acceptance and a single author decision for a sealed team integration.

The public key is the original team grant. Only the ledger and rechecked
archives supply state. The same reconstruction runs inside the decision and
first-write transactions, without opening a second ledger snapshot.
"""
from contextlib import closing
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from functools import wraps
import json
from pathlib import Path
import re
from uuid import uuid4

from . import delegate_workspace as dw, delivery_artifact as artifact, joint_report, joint_service
from . import import_echo, joint_recovery, safe_apply, settle as settling, team_dev_tests, team_discussion, team_plan, team_stage, worker_result
from .adapters.registry import WRITE_PROFILES
from .delivery_ledger import (CLOCK_ERROR, ENDED, TEAM_ONLY, TERMINAL_EVIDENCE, JointConfirmation,
                              _decision_grant, _events, _latest_joint_report, _require_joint_approval,
                              current_report, joint_expiry, previous_decision, project)
from .delivery_service import DeliveryService, digest
from .handoff_packet import HandoffError
from .joint_service import _require
from .ledger import DESKTOP_APPROVAL_EVIDENCE, LedgerError, SHA256, dump, timestamp, valid_id
from .ledger_reader import connect_read_only
from .run_manager import _publish
from .shared_discussion import DiscussionError


_ACCEPTING = ContextVar("accepting_team_integration", default=None)
_LATEST = "請指定作者看過的最新團隊報告完整 SHA-256"
_EXPIRED = "團隊驗收已過期，請重新驗收同一份整合候選"


@dataclass(frozen=True)
class _Consent(JointConfirmation):
    team_grant_id: str
    decision_sha256: str


@dataclass(frozen=True)
class _Integration:
    parent: dict
    scope: dict
    view: dict
    review: dict
    receipt: dict
    check: dict
    verified: dict | None
    tests: list

    @property
    def verification_sha256(self):
        return self.verified["verification_receipt_sha256"] if self.verified else None


def _checked(function):
    @wraps(function)
    def checked(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except LedgerError:
            raise
        except (DiscussionError, joint_report.ReportError, HandoffError) as exc:
            raise LedgerError(20, str(exc)) from exc
        except (KeyError, TypeError, ValueError, AttributeError, OSError) as exc:
            raise LedgerError(20, "團隊交付證據不完整，請檢查帳本與封存") from exc
    return checked


def _run_id(manager, team_grant_id):
    state = team_plan.team_status(manager.ledger, team_grant_id)
    run_id = state["integration_run_id"]
    if not run_id and state["stop_reason"] in ("closed", "superseded"):
        raise LedgerError(12, ENDED)
    _require(run_id, "請先完成團隊整合與收集", 10)
    return run_id


@_checked
def verify_candidate(joint):
    """Compare the original integration inputs, including no-edit confirmations, to the archive."""
    _require(joint.get("version") == 2 and joint.get("kind") == "integration"
             and joint.get("integrated") is True, TEAM_ONLY)
    sealed = team_stage.SealedTeamCandidate(Path(joint["integrated_review_path"]), joint["integrated_review_sha256"])
    review = team_stage.verify_team_candidate(sealed)
    inputs = [dict(participant=role, **{k: row[k] for k in ("round", "run_id", "receipt_sha256")})
              for role, row in sorted(review["workers"].items())]
    _require(review["task_id"] == joint["task_id"] and review["task_sha256"] == joint["integrated_task_sha256"]
             and review["controller_source_sha256"] == joint["baseline"]
             and dump(inputs) == dump(joint["inputs"])
             and dump(review.get("confirmations", [])) == dump(joint["confirmations"]),
             "整合卡的 inputs、confirmations 或任務與團隊候選收據不符")
    return review


def _match_candidate(team, scope, review, receipt):
    controller, candidate = team["controller"], review["candidate"]
    changes = {c["path"]: {k: c[k] for k in ("action", "before_sha256", "after_sha256", "before_mode", "after_mode")}
               for c in receipt["changes"]}
    _require(review["controller_snapshot_sha256"] == controller["receipt_sha256"]
             and review["controller_run_id"] == controller["run_id"]
             and review.get("acceptance_only") == team.get("acceptance_only")
             and review.get("worker_baseline") == team.get("worker_baseline")
             and review["dependencies"] == {w["participant"]: w["depends"] for w in team["workers"]}
             and review["source_head"] == receipt["source_head"]
             and review["base_manifest_sha256"] == receipt["base_manifest_sha256"]
             and review["base_modes_sha256"] == receipt["base_modes_sha256"]
             and candidate["manifest_sha256"] == receipt["candidate_manifest_sha256"]
             and candidate["modes"] == receipt["candidate_modes"]
             and candidate["patch_sha256"] == receipt["patch_sha256"]
             and changes == candidate["changes"] and changes.keys() <= scope["write_scope"].keys()
             and all(c["action"] == "modify" for c in changes.values()),
             "整合交付的來源、檔案、模式或修補檔與團隊封存不符")
    for spec in [controller, *team["workers"]]:
        side = review["workers"][spec["participant"]] if "participant" in spec else review["controller"]
        _require(side["changes"].keys() <= set(spec["write_scope"]), "團隊變更超出個別核准範圍")


def _load(db, journal, run_id, team_grant_id, *, writing=False, source=True, rejecting=False, now=None):
    row = db.execute("SELECT * FROM deliveries WHERE run_id=?", (run_id,)).fetchone()
    _require(row, "請先收集團隊整合交付", 10)
    history = _events(db, row["delivery_id"])
    view = dict(row) | project(history)
    run = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if rejecting and any(e["kind"] in ("discarded", "invalidated") and
                         e["payload"]["reason"] == "verification_failed" for e in history):
        raise LedgerError(10, ENDED)
    if rejecting and team_plan._inactive(team_plan._parent(db, team_grant_id)) in ("closed", "superseded"):
        raise LedgerError(12, ENDED)
    _require(view["validity"] == "valid" and view["gate"] == "ready" and view["override_seq"] is None
             and run["acceptance_status"] == ("ACCEPTED" if writing else "PENDING")
             and view["accepted"] == ("accepted" if writing else "pending"),
             "團隊交付未通過閘門、已失效或已有決定", 10)
    seal = history[0]["payload"]
    parent, card = team_plan.verify_run(db, run, seal, now or timestamp(journal.ledger.clock()),
                                        completed_integration=view["verified"], rejecting=rejecting)
    scope = card["delivery_scope"]
    _require(parent["grant_id"] == team_grant_id and scope["joint_task"]["kind"] == "integration"
             and scope["acceptance_plan"] == parent["team"]["integration_acceptance_plan"]
             and scope["acceptance_plan"] and seal["receipt_sha256"] == row["receipt_sha256"]
             and seal["grant_id"] == run["grant_id"] and seal["card_sha256"] == digest(card), TEAM_ONLY)
    sealed = journal._seal(row)
    receipt = artifact.verify_delivery(sealed)
    _require(receipt["card_sha256"] == seal["card_sha256"] and receipt["grant_id"] == run["grant_id"]
             and receipt["task_sha256"] == run["task_sha256"] and receipt["result_sha256"] == run["result_sha256"]
             and receipt["snapshot_receipt_sha256"] == scope["snapshot"]["receipt_sha256"]
             and receipt["source_manifest_sha256"] == parent["team"]["baseline"], "整合交付與團隊卡不符")
    review = verify_candidate(scope["joint_task"])
    _match_candidate(parent["team"], scope, review, receipt)
    check = next(e["payload"] for e in reversed(history) if e["kind"] == "check_finished")
    _require(check["result"]["verdict"] == "READY" and check["check_id"] == view["check_id"]
             and check["receipt_sha256"] == sealed.receipt_sha256, "團隊整合必須直接通過最新閘門")
    journal._check_evidence(sealed, check)
    if source:
        journal._source_binding(sealed)
    verified, tests = None, []
    if view["verified"]:
        event = history[-2 if writing else -1]
        verified = event["payload"]
        _require(event["kind"] == "verified" and verified["receipt_sha256"] == sealed.receipt_sha256
                 and verified["check_id"] == check["check_id"] and verified["override_seq"] is None
                 and verified["actual_tree"] == receipt["candidate_tree"]
                 and verified["actual_manifest_sha256"] == receipt["candidate_manifest_sha256"],
                 "驗收紀錄與團隊候選不符")
        frozen = DeliveryService.read_verification(journal.root, run_id, verified)
        evidence = frozen["evidence"]
        _require(frozen["evidence_sha256"] == verified["review_sha256"] == digest(evidence)
                 and frozen["actual_tree"] == verified["actual_tree"] and frozen["override_seq"] is None
                 and digest(frozen["actual_manifest"]) == verified["actual_manifest_sha256"]
                 and frozen["actual_modes"] == receipt["candidate_modes"]
                 and evidence["confirmed"] and evidence["run_id"] == run_id
                 and evidence["delivery_receipt_sha256"] == sealed.receipt_sha256
                 and evidence["check_id"] == check["check_id"]
                 and evidence["reviewed_patch_sha256"] == receipt["patch_sha256"]
                 and evidence["applied_modes_sha256"] == receipt["candidate_modes_sha256"]
                 and evidence["applied_manifest_sha256"] == receipt["candidate_manifest_sha256"],
                 "驗收封存的實際檔案、模式或修補檔與團隊交付不符")
        tests = evidence["tests"]
        _require([joint_report.test_spec_sha256(t) for t in tests] ==
                 [joint_report.test_spec_sha256(t) for t in scope["acceptance_plan"]]
                 and all(t["exit_code"] == 0 for t in tests), "實際驗收與團隊核准計畫不符")
    return _Integration(parent, scope, view, review, receipt, check, verified, tests)


@_checked
def require_team_verification(db, journal, run, renewal):
    """The round runner retains its first-pass transition. Only team accept can renew."""
    active = _ACCEPTING.get()
    if not active:
        _require(not renewal, TEAM_ONLY)
        return
    grant_id, run_id, review_sha = active
    _require(run_id == run["run_id"], TEAM_ONLY)
    state = _load(db, journal, run_id, grant_id, source=False)
    _require(state.scope["joint_task"]["integrated_review_sha256"] == review_sha
             and bool(state.verified) == renewal, "團隊整合或驗收紀錄已變動")


@_checked
def accept(manager, storage, team_grant_id):
    """Run the approved plan on a fresh copy, or return this still-current pass."""
    run_id = _run_id(manager, team_grant_id)
    journal = DeliveryService(manager).journal
    with closing(connect_read_only(manager.database)) as db:
        db.execute("BEGIN")
        state = _load(db, journal, run_id, team_grant_id)
    renew = None
    if state.verified:
        if timestamp(manager.ledger.clock()) < joint_expiry(state.verified["verified_at"]):
            return joint_service._test_results(joint_report.project_tests(state.tests))
        renew = state.verified["verification_receipt_sha256"]
    review_sha = state.scope["joint_task"]["integrated_review_sha256"]
    token = _ACCEPTING.set((team_grant_id, run_id, review_sha))
    try:
        tests = joint_service._verify(manager, storage, state.parent["team"]["task_id"], run_id,
                                      task_sha256=state.receipt["task_sha256"], plan=state.scope["acceptance_plan"],
                                      renew_joint=renew)
    finally:
        _ACCEPTING.reset(token)
    if tests is None:  # Another controller verified between the read and the fresh copy.
        with closing(connect_read_only(manager.database)) as db:
            db.execute("BEGIN")
            current = _load(db, journal, run_id, team_grant_id)
            _require(current.verified and timestamp(manager.ledger.clock()) < joint_expiry(current.verified["verified_at"]),
                     _EXPIRED)
            tests = joint_report.project_tests(current.tests)
    return joint_service._test_results(tests)


def _acceptance(state):
    _require(state.verified, "請先完成團隊整合驗收", 10)
    scope, check, verified = state.scope, state.check, state.verified
    subject = joint_report.team_subject_from_review(
        state.review, candidate_sha256=scope["joint_task"]["integrated_review_sha256"],
        source_sha256=state.parent["team"]["baseline"])
    subject_sha = digest(subject)
    plan = {t["test_id"]: joint_report.test_spec_sha256(t) for t in scope["acceptance_plan"]}
    gate = dict(check=dict(subject_sha256=subject_sha, check_id=check["check_id"],
                           check_receipt_sha256=check["check_receipt_sha256"], validity=state.view["validity"],
                           core_checks=check["core_checks"], verdict=check["result"]["verdict"],
                           category=check["result"].get("category"),
                           finding_ids=sorted({f.get("finding_id") or f.get("id")
                                               for m in check["result"]["modules"]
                                               for f in m.get("findings", [])} - {None})), override=None)
    acceptance = dict(kind="independent_acceptance", frozen=True, confirmed=True,
                      verified_at=verified["verified_at"], expires_at=joint_expiry(verified["verified_at"]),
                      subject_sha256=subject_sha, actual_manifest_sha256=verified["actual_manifest_sha256"],
                      actual_modes_sha256=state.receipt["candidate_modes_sha256"],
                      gate_sha256=digest(gate), plan_sha256=digest(plan),
                      verification_receipt_sha256=verified["verification_receipt_sha256"],
                      tests=joint_report.project_tests(state.tests))
    return dict(subject=subject, acceptance_plan=plan, gate=gate, acceptance=acceptance)


def _evidence(db, journal, row):
    """Only read the usage and Worker status whose exact bytes are pinned by this round."""
    if row["adapter"] not in WRITE_PROFILES:
        return {}, {}
    if row["receipt_sha256"]:
        sealed = journal._seal(row)
        receipt = artifact.verify_delivery(sealed)
        raw = dw._read(sealed.path, "evidence/capture.json", 8 * artifact.MIB, check_streams=True)
        _require(raw and dw._hash(raw) == receipt["capture_sha256"], "輪次用量證據與封存不符")
        result = dw._read(sealed.path, "evidence/result.json", 8 * artifact.MIB, check_streams=True)
        _require(result and dw._hash(result) == receipt["result_sha256"], "輪次結果與封存不符")
    else:
        # A no-change Run has no delivery. Collection pinned the five execution hashes together.
        evidence = db.execute("SELECT detail_json FROM run_events WHERE run_id=? AND to_state='FAILED' "
                              "ORDER BY id DESC LIMIT 1", (row["run_id"],)).fetchone()
        raw_files = [dw._read(journal.root / row["run_id"], name, 8 * artifact.MIB, check_streams=True)
                     for name in artifact.EVIDENCE_FILES[:-1]]
        if not all(raw_files):
            return {}, {}
        binding = artifact.ExecutionBinding(*(dw._hash(raw) for raw in raw_files))
        if digest(asdict(binding)) != json.loads(evidence[0])["no_change_execution_sha256"]:
            return {}, {}
        raw, result = raw_files[1:3]
    return artifact._json(raw), artifact._json(result)


def _statement(result, *, legacy=False):
    notes = result.get("template_payload", {}).get("notes")
    questions = result.get("open_questions", [])
    keeper = worker_result._Keeper(legacy=legacy)
    items = keeper.copy([notes or "", *questions])
    clean = [" ".join("".join(c if c.isprintable() else " " for c in item).split()) for item in items]
    return dict(risk=clean[0], questions=list(filter(None, clean[1:])),
                **({} if legacy else dict(masking="multiline")))


def _rounds(db, journal, parent, head, *, legacy_report=False, shown=None):
    rows = db.execute("""SELECT r.*, c.content_json, d.receipt_sha256 FROM runs r JOIN grants g USING(grant_id)
                         JOIN cards c USING(card_id) LEFT JOIN deliveries d ON d.run_id=r.run_id
                         WHERE g.approval_evidence=? AND r.dispatch_consumed=1 ORDER BY r.rowid""",
                      ("derived:" + parent["grant_id"],))
    rounds = {role: [] for role in team_plan.WORKERS}
    for row in rows:
        joint = json.loads(row["content_json"])["delivery_scope"]["joint_task"]
        if joint["kind"] == "integration":
            continue
        changed = row["state"] == "SUCCEEDED"
        _require(joint["kind"] == "round" and (changed or row["state_reason"] == "no_change")
                 and joint["joint_grant_id"] == parent["grant_id"], "團隊輪次紀錄不符")
        if joint["discussion"]:
            _require(joint["discussion"]["record_count"] <= head["seq"], "團隊討論缺少輪次已引用的紀錄")
        capture, result = _evidence(db, journal, row)
        old = next((r for r in shown[joint["participant"]]["rounds"] if r["run_id"] == row["run_id"]), {}) if shown else {}
        report = worker_result.report_of(result, for_report=True,
                                         legacy=bool(shown) and "masking" not in old.get("worker_report", {}))
        rounds[joint["participant"]].append(dict(
            run_id=row["run_id"], round=joint["round"], changed=changed,
            duration_seconds=joint_service._elapsed(row["launched_at"], row["finished_at"]),
            total_tokens=capture.get("total_tokens"), cost_usd=capture.get("cost_usd"),
            **(dict(worker_report=report) if report else {})))
        statement = _statement(result, legacy=bool(shown) and "masking" not in old.get("statement", {}))
        if statement["risk"] or statement["questions"]:
            rounds[joint["participant"]][-1]["statement"] = statement
        spec = next(w for w in parent["team"]["workers"] if w["participant"] == joint["participant"])
        # The absence of the capture field identifies pre-observation evidence.
        if spec["adapter"] in WRITE_PROFILES and "models_observed" in capture:
            published = {}
            if shown:
                published["series"] = old.get("model_info", {}).get("series")
            rounds[joint["participant"]][-1]["model_info"] = worker_result.model_info(
                spec["model"], capture["models_observed"], spec["adapter"], **published)
        if changed and spec.get("dev_tests"):
            rounds[joint["participant"]][-1]["dev_tests"] = team_dev_tests.results(
                db, spec, dict(row, round=joint["round"]), complete=True, legacy_report=legacy_report)
    return rounds


def _discussion(db, journal, state, *, publishing=False):
    parent = state.parent
    board = team_discussion.TeamDiscussion(journal.database, parent["team"]["task_id"], parent["sha"])
    if publishing:
        audit = board.audit()
    else:
        # TeamDiscussion.audit() normally opens its own read transaction. Use its
        # identical chain verifier on the writer's connection, seeing uncommitted changes too.
        with team_discussion._safe_storage():
            records = team_discussion._read(db, board._empty, parent["sha"])
            audit = records.audit if records else None
    head = joint_report.discussion_head(audit)
    previous = _latest_joint_report(db, state.view["run_id"])
    if previous:
        old = previous["discussion_head"]
        _require(head["seq"] >= old["seq"] and (not old["sha256"] or head["sha256"])
                 and (not old["seq"] or db.execute(
                     "SELECT 1 FROM team_discussion_audit WHERE task_id=? AND seq=? AND record_sha256=?",
                     (parent["team"]["task_id"], old["seq"], old["sha256"])).fetchone()), "團隊討論紀錄遺失或遭替換")
    return audit, head


def _import_matches(journal, state, shown):
    """Which file in the integrated candidate, by its Worker, still holds an imported excerpt."""
    if shown:
        return {role: part["import_file_matches"] for role, part in shown.items() if "import_file_matches" in part}
    found = import_echo.file_matches(journal.database, state.parent["team"], journal._seal(state.view), state.receipt)
    rows = found.get("import_file_matches", [])
    owned = {role: [m for m in rows if m["path"] in side["changes"]] for role, side in state.review["workers"].items()}
    return {role: matches for role, matches in owned.items() if matches}


def _build(db, journal, state, reported_at, *, publishing=False, self_tests=None, legacy_report=False, details=True,
           measured=True, shown=None, count_statements=True, time_offsets=joint_report._LOCAL):
    """shown holds the Worker sections of a report the ledger already pins. Its reminders are kept as published."""
    audit, head = _discussion(db, journal, state, publishing=publishing)
    rounds = _rounds(db, journal, state.parent, head, legacy_report=legacy_report, shown=shown)
    summary = joint_report.team_summary(state.parent["team"], rounds, audit, self_tests=self_tests)
    for role, matches in _import_matches(journal, state, shown).items():
        summary["workers"][role]["import_file_matches"] = matches
    if measured:
        summary["duration_basis"] = "launch_to_delivery"
    if details:
        summary["line_counts"] = {item["path"]: [item["added_lines"], item["deleted_lines"]]
                                  for item in state.receipt["changes"]}
    else:
        for part in summary["workers"].values():
            for row in part["rounds"]:
                row.pop("statement", None)
    if count_statements:
        summary["statement_count"] = sum(
            bool(item["risk"]) + len(item["questions"])
            for part in summary["workers"].values() for row in part["rounds"]
            if (item := row.get("statement")))
    return joint_report.build_team_report(**_acceptance(state), summary=summary, reported_at=reported_at,
                                          imports=state.parent["team"].get("imports"), time_offsets=time_offsets)


def _document(journal, run_id, report_sha):
    _require(valid_id(SHA256, report_sha), _LATEST, 10)
    raw = dw._read(journal.root / run_id / "joint", report_sha + ".json", 32 * artifact.MIB, check_streams=True)
    document = artifact._json(raw, canonical=True)
    receipt = joint_report.verify_report(document)
    _require(receipt["format"] == "team-report-v1" and document["report_sha256"] == report_sha, _LATEST)
    return document


def _rebuild(db, journal, state, document):
    r = document["receipt"]
    summary = r["summary"]
    # Self-tests are displayed as development notes only. Neither acceptance
    # nor costs can be supplied by the report author.
    self_tests = {role: part["self_tests"] for role, part in summary["workers"].items()}
    self_tests["controller"] = summary["controller"]["self_tests"]
    published = _latest_joint_report(db, state.view["run_id"])
    display = dict(time_offsets=r.get("time_offsets"),
                   count_statements="statement_count" in summary, details="line_counts" in summary, measured="duration_basis" in summary,
                   shown=summary["workers"] if published and published["report_sha256"] == document["report_sha256"]
                   else None)
    rebuilt = _build(db, journal, state, r["reported_at"], self_tests=self_tests, **display)
    if rebuilt["receipt"]["summary"]["workers"] != summary["workers"]:
        # Old output-based labels are valid only for the exact journal pin.
        pin = _latest_joint_report(db, state.view["run_id"])
        _require(pin and pin["report_sha256"] == document["report_sha256"], _LATEST, 10)
        rebuilt = _build(db, journal, state, r["reported_at"], self_tests=self_tests, legacy_report=True, **display)
    if "requirements" not in summary["discussion"] and "requirements" in rebuilt["receipt"]["summary"]["discussion"]:
        pin = _latest_joint_report(db, state.view["run_id"])
        _require(pin and pin["report_sha256"] == document["report_sha256"], _LATEST, 10)
        rebuilt = joint_report._legacy_team_report(rebuilt)
    if "acceptance_execution" not in r:
        rebuilt = joint_report._legacy_report(rebuilt)
    _require(dump(rebuilt) == dump(document), "討論、驗收或團隊交付已變更，請重新出報告")
    return rebuilt["receipt"]


@_checked
def require_team_report(db, journal, view, report, *, reopening):
    """Recheck the publication under the writer lock that pins the report."""
    run_id = view["run_id"]
    _, joint = _decision_grant(db, run_id)
    state = _load(db, journal, run_id, joint["joint_grant_id"], source=not reopening)
    _require(state.view["delivery_id"] == view["delivery_id"] and state.view["seq"] == view["seq"]
             and _document(journal, run_id, report["report_sha256"]) == report, _LATEST)
    _rebuild(db, journal, state, report)


@_checked
def report(manager, storage, team_grant_id, *, self_tests=None):
    """Publish one team-report-v1. Optional development self-tests never count as acceptance."""
    run_id = _run_id(manager, team_grant_id)
    journal = DeliveryService(manager).journal
    with closing(connect_read_only(manager.database)) as db:
        db.execute("BEGIN")
        state = _load(db, journal, run_id, team_grant_id, source=False)
        now = timestamp(manager.ledger.clock())
        _require(not state.verified or now >= state.verified["verified_at"], CLOCK_ERROR, 10)
        _require(state.verified and now < joint_expiry(state.verified["verified_at"]), _EXPIRED, 10)
        built = _build(db, journal, state, now, publishing=True, self_tests=self_tests)
    folder = manager._directory(run_id) / "joint"
    folder.mkdir(parents=True, exist_ok=True)
    _publish(folder / (built["report_sha256"] + ".json"), dw.canonical(built))
    journal.record_joint_report(state.view, built)
    return built


def _check_ref(db, parent, ref):
    _require(isinstance(ref, str) and re.fullmatch(r"final:[A-Za-z0-9_-]+", ref) and len(ref) <= 128,
             "請使用 final: 開頭的全新作者決定代號", 10)
    rows = db.execute("""SELECT g.grant_id, g.card_id, c.content_sha256 FROM grants g JOIN cards c USING(card_id)
                         WHERE g.grant_id=? OR g.approval_evidence=?""",
                      (parent["grant_id"], "derived:" + parent["grant_id"]))
    _require(not {ref, ref.removeprefix("final:")}.intersection(value for row in rows for value in row),
             "團隊卡、衍生卡或授權不能當成作者決定", 10)


def _latest(db, journal, state, action, report_sha, *, writing=False, now=None, flags=None):
    run_id = state.view["run_id"]
    pin = current_report(_latest_joint_report(db, run_id), state.verification_sha256)
    _require(action == "reject" or state.verified, "請先完成團隊獨立驗收", 10)
    if state.verified and not writing:
        now = now or timestamp(journal.ledger.clock())
        verified_at = state.verified["verified_at"]
        _require(verified_at <= now, CLOCK_ERROR, 10)
        _require(action == "reject" or now < joint_expiry(verified_at), _EXPIRED, 10)
    if pin is None:
        _require(action == "reject", _LATEST, 10)
        if report_sha is not None:
            flags = flags or f" --task-id {state.parent['team']['task_id']} --controller-id <主控代號>"
            raise LedgerError(10, f"目前驗收沒有適用的報告，請省略雜湊。mah team reject{flags}"
                                  " --decision-ref final:<決定代號> --reason <作者理由>")
        _discussion(db, journal, state)
        return None
    _require(state.verified and report_sha == pin["report_sha256"], _LATEST, 10)
    document = _document(journal, run_id, report_sha)
    if not writing:
        _require(now >= document["receipt"]["reported_at"], CLOCK_ERROR, 10)
    receipt = _rebuild(db, journal, state, document)
    _require(all(receipt[k] == pin[k] for k in ("subject_sha256", "plan_sha256", "gate_sha256", "acceptance_sha256"))
             and receipt["summary"]["discussion"]["head"] == pin["discussion_head"], _LATEST, 10)
    _require(action == "reject" or not receipt["blockers"], "團隊討論仍有未解決項目，不能採納", 10)
    return document


@_checked
def require_team_decision(db, journal, run, payload, consent):
    """Called by the delivery event writer after CAS and before inserting the final decision."""
    _require(isinstance(consent, _Consent) and consent.decision_sha256 == payload["decision_sha256"]
             and payload["decision"] in ("accept_and_apply", "reject"), TEAM_ONLY)
    rejecting = payload["decision"] == "reject"
    state = _load(db, journal, run["run_id"], consent.team_grant_id, source=False, rejecting=rejecting)
    if not rejecting:
        journal.check_joint_source(journal._seal(state.view))
    # A first pass during manual confirmation changes the decision context just like a renewal.
    _require(state.verification_sha256 == consent.verification_sha256, "確認期間驗收已更新，請重新確認")
    _check_ref(db, state.parent, payload["decision_ref"])
    document = _latest(db, journal, state, payload["decision"], payload.get("report_sha256"))
    if document:
        now = timestamp(journal.ledger.clock())
        reply = dict(kind="joint_final_decision", actor="user", task_id=state.parent["team"]["task_id"],
                     decision=payload["decision"], decision_ref=payload["decision_ref"], decided_at=now,
                     report_sha256=payload["report_sha256"], acceptance_sha256=payload["acceptance_sha256"])
        current = dict(task_id=reply["task_id"], report_sha256=document["report_sha256"],
                       discussion_head=document["receipt"]["summary"]["discussion"]["head"],
                       **joint_service._evidence_pins(_acceptance(state)))
        joint_report.validate_decision(document, reply, user_decision_sha256=digest(reply),
                                       current=current, prior_decisions=[], now=now)


@_checked
def require_team_write(db, service, run_id, approval):
    """Recheck consent under the first applying event. The writer checks source and time last."""
    event = _events(db, approval["delivery_id"])[-1]
    payload = event["payload"]
    grant, joint = _decision_grant(db, run_id)
    _require(event["kind"] == "decision" and event["actor"] == "user"
             and payload["decision"] == approval["action"] == "accept_and_apply"
             and all(payload[k] == approval[k] for k in ("decision_sha256", "receipt_sha256",
                     "verification_receipt_sha256", "report_sha256", "acceptance_sha256")), TEAM_ONLY)
    _require_joint_approval(db, grant, joint, payload)
    state = _load(db, service.journal, run_id, joint["joint_grant_id"], writing=True, source=False)
    _check_ref(db, state.parent, payload["decision_ref"])
    document = _latest(db, service.journal, state, payload["decision"], payload["report_sha256"], writing=True)
    _require(state.view["delivery_id"] == approval["delivery_id"]
             and state.verified["verification_receipt_sha256"] == payload["verification_receipt_sha256"]
             and document["receipt"]["acceptance_sha256"] == payload["acceptance_sha256"]
             and document["receipt"]["acceptance"]["expires_at"] == payload["expires_at"]
             and state.verified["verified_at"] <= event["ts"] < payload["expires_at"], _LATEST)
    return event["ts"]


def _decide(manager, storage, team_grant_id, action, decision_ref, reason, report_sha256, approved_via, confirm, flags=None):
    run_id = _run_id(manager, team_grant_id)
    service = DeliveryService(manager)
    _require(approved_via in ("manual_cli", "codex_prompt"), "未知的團隊核准方式", 10)
    accepted = action == "apply"
    decision = "accept_and_apply" if accepted else "reject"
    with closing(connect_read_only(manager.database)) as db:
        db.execute("BEGIN")
        previous = previous_decision(db, run_id, decision, decision_ref, reason, report_sha256)
        if not previous:
            _check_ref(db, team_plan._parent(db, team_grant_id), decision_ref)
            state = _load(db, service.journal, run_id, team_grant_id, source=False, rejecting=not accepted)
            document = _latest(db, service.journal, state, action, report_sha256, flags=flags)
    if previous:
        return recover(manager, storage, team_grant_id) if accepted else service.result(run_id)
    task_id = state.parent["team"]["task_id"]
    acceptance_sha = document["receipt"]["acceptance_sha256"] if document else None
    evidence = DESKTOP_APPROVAL_EVIDENCE
    if state.parent["approved_via"] == "manual_cli" or approved_via == "manual_cli":
        approved_via = "manual_cli"
        repo = Path(state.scope["snapshot"]["repo"])
        _require(confirm is not None and confirm(action, task_id, repo, document) == TERMINAL_EVIDENCE,
                 "必須由使用者在互動終端確認團隊決定", 10)
        evidence = TERMINAL_EVIDENCE
    data = dict(operation_id="team-" + action + "-" + uuid4().hex, delivery_id=state.view["delivery_id"],
                decision=decision, reason=reason, approved_via=approved_via, decision_ref=decision_ref,
                verification_receipt_sha256=None)
    if accepted:
        data.update(verification_receipt_sha256=state.verified["verification_receipt_sha256"],
                    expires_at=joint_expiry(state.verified["verified_at"]), report_sha256=report_sha256,
                    acceptance_sha256=acceptance_sha)
    consent = _Consent(run_id, decision, approved_via, evidence, report_sha256, acceptance_sha,
                       team_grant_id, digest(data), verification_sha256=state.verification_sha256)
    result = service.decide(run_id, joint_service._decision_file(storage, task_id, data),
                            accepted=accepted, joint_confirmation=consent)
    if not accepted:
        return result
    return joint_service._apply_recorded(service, state.view, report_sha256=report_sha256)


@_checked
def apply(manager, storage, team_grant_id, *, decision_ref, reason, report_sha256=None,
          approved_via="codex_prompt", confirm=None):
    """Consume the author's one accept-and-apply decision for the displayed report."""
    return _decide(manager, storage, team_grant_id, "apply", decision_ref, reason, report_sha256, approved_via, confirm)


@_checked
def reject(manager, storage, team_grant_id, *, decision_ref, reason, report_sha256=None,
           approved_via="codex_prompt", confirm=None, flags=None):
    """Reject without writing, bound to the current verification and its report, if any."""
    return _decide(manager, storage, team_grant_id, "reject", decision_ref, reason, report_sha256, approved_via, confirm, flags)


def _writeback(service, team_grant_id, run_id, result):
    run, scope, snapshot, _ = service.context(run_id)
    joint = scope["joint_task"]
    _require(joint["kind"] == "integration" and joint["joint_grant_id"] == team_grant_id
             and run["state"] == "SUCCEEDED" and run["acceptance_status"] == "ACCEPTED", TEAM_ONLY)
    joint_recovery._journal(service, run_id, result)
    return joint, scope, snapshot


@_checked
def settle(manager, storage, team_grant_id, *, state_sha256, decision_ref, reason, approved_via="codex_prompt",
           confirm=None):
    """The author ends a writeback that recovery could not undo, with the project as it is now."""
    run_id = _run_id(manager, team_grant_id)
    service = DeliveryService(manager)
    result = safe_apply.status(service, run_id)
    _require(result, "沒有中斷的寫回，不需要結束", 10)
    if settling.pending(result):
        joint, _, _ = _writeback(service, team_grant_id, run_id, result)
        with closing(connect_read_only(manager.database)) as db:
            _check_ref(db, team_plan._parent(db, team_grant_id), decision_ref)
        return settling.settle(service, run_id, task_id=joint["task_id"], state_sha256=state_sha256,
                               decision_ref=decision_ref, reason=reason, approved_via=approved_via, confirm=confirm)
    return settling.settle(service, run_id, task_id="", state_sha256=state_sha256, decision_ref=decision_ref,
                           reason=reason, approved_via=approved_via)


@_checked
def recover(manager, storage, team_grant_id):
    """Resume a committed decision before writing, or undo a partially installed plan."""
    run_id = _run_id(manager, team_grant_id)
    service = DeliveryService(manager)
    result = safe_apply.status(service, run_id)
    if not result or result["phase"] not in safe_apply._PENDING:
        return result
    joint, scope, snapshot = _writeback(service, team_grant_id, run_id, result)
    if result["phase"] != "preparing":
        # Rollback must remain possible even if the approval expired or the report went missing.
        plan = safe_apply.verify_backup(service, run_id)
        _require(safe_apply._target(plan) == snapshot.repo and result["started"] <= len(plan["files"])
                 and all(scope["write_scope"].get(item["path"]) == "modify" for item in plan["files"]),
                 "復原計畫不屬於這份團隊交付")
    return joint_recovery._recover(manager, dict(integration=dict(run_id=run_id), safe_apply=result["phase"],
                                                  recovery_sha256=digest(result)))
