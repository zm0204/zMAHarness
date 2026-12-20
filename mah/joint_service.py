"""One entry point for a joint task: the CLI and the Skill call only this module.

The user decides twice at most: once on the joint card before any Worker runs, and once on the
final report (accept and apply, or reject). Every step in between is Controller work bound to
that first approval:

    prepare -> dispatch_worker -> (Controller edits its own copy) -> accept_worker
    -> integrate (seal review, deterministic writer, gate) -> accept (frozen plan, fresh copy)
    -> report -> apply | reject

The Worker defaults to an offline double. Only explicit Claude cards use the managed write
path. Integration always uses mah's deterministic writer.
"""

from dataclasses import asdict
from datetime import timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from uuid import uuid4

from . import candidate_review, collaboration, delegate_workspace as dw, joint_report, safe_apply
from .atomic_io import atomic_write
from .delegate_card import delegate_card_text
from .delegate_prepare import check_t5_cooldown, check_write_version, claude_write_adapter
from .delivery_artifact import DeliveryLimits, _authorization as artifact_authorization
from .delivery_service import DeliveryService, digest as service_digest, snapshot_scope
from .ledger import DELEGATE_TEMPLATE, IDENTIFIER, TEMPLATE_TIMEOUTS, LedgerError, timestamp, valid_id
from .run_manager import _publish, check_write_task

STATE = "service.json"
INTEGRATOR = {"adapter": "fake", "model": "mah-integrator", "effort_max": "low"}
INTEGRATION_TIMEOUT_SECONDS = 60
ACCEPTANCE_MINUTES = 30
TEST_TIMEOUT_SECONDS = 900
_PLAN_KEYS = {"test_id", "argv", "cwd_relative"}
_SNAPSHOT_PATHS = {"repo", "worktree_root", "runs_root"}


def _require(condition, message, code=20):
    if not condition:
        raise LedgerError(code, message)


def _root(storage, task_id):
    _require(valid_id(IDENTIFIER, task_id), "Invalid task identifier", 2)
    return dw._outside(storage) / ("pair-" + task_id)


def _load(storage, task_id):
    path = _root(storage, task_id) / STATE
    _require(path.is_file(), "Unknown joint task: run prepare first", 2)
    return json.loads(path.read_bytes())


def _save(storage, task_id, state):
    atomic_write(_root(storage, task_id) / STATE, dw.canonical(state))


def _now(manager):
    return manager.ledger.clock()


def _record(manager, state):
    return collaboration.load_joint_record(manager.ledger, card_id=state["card_id"])


def _scope(manager, card_id):
    card = manager.ledger.get_card(card_id)
    _require(card is not None, "Card not found", 2)
    return json.loads(card["content_json"])["delivery_scope"]


def _snapshot(scope):
    raw = scope["snapshot"]
    return dw.SnapshotBinding(**{k: Path(v) if k in _SNAPSHOT_PATHS else v for k, v in raw.items()})


def normalize_plan(items):
    """Validate a user-supplied independent acceptance plan and freeze its environment policy."""
    _require(isinstance(items, (list, tuple)) and items, "At least one independent acceptance test is required", 2)
    plan, seen = [], set()
    for item in items:
        _require(isinstance(item, dict) and set(item) <= _PLAN_KEYS and {"test_id", "argv"} <= set(item),
                 "Each test needs test_id and argv (optional cwd_relative)", 2)
        test_id, argv, cwd = item["test_id"], item["argv"], item.get("cwd_relative", ".")
        _require(valid_id(IDENTIFIER, test_id) and test_id not in seen, "Test IDs must be unique identifiers", 2)
        _require(isinstance(argv, list) and argv and all(isinstance(a, str) and a for a in argv),
                 "argv must be a non-empty list of strings", 2)
        _require(isinstance(cwd, str), "cwd_relative must be a relative path", 2)
        if cwd != ".":
            dw._paths([cwd])
        seen.add(test_id)
        plan.append({"test_id": test_id, "argv": list(argv), "cwd_relative": cwd,
                     "environment_policy_sha256": service_digest({})})
    return plan


def card_text(manager, card_id):
    content = json.loads(manager.ledger.get_card(card_id)["content_json"])
    joint = content["delivery_scope"]["joint_task"]
    tests = "；".join(f"{t['test_id']}：{' '.join(t['argv'])}" for t in joint.get("integration_acceptance_plan", ()))
    return "\n".join([
        delegate_card_text(content).replace("【zMAHarness 委派實作】", "【zMAHarness 共同開發】", 1),
        f"【主控負責】{'、'.join(joint['controller']['write_scope'])}",
        f"【Worker 負責】{'、'.join(joint['worker']['write_scope'])}",
        f"【共用唯讀】{'、'.join(joint['shared']) or '無'}",
        "【整合】由 mah 本機確定性整合，不送任何模型",
        f"【整合後獨立驗收】{tests or '未設定'}",
        "【最後決定】驗收後出一份報告，由你一次決定「採納並套用」或拒絕；沒有你的決定不會寫回",
    ])


def prepare(manager, storage, repo, *, task_id, task, controller_files, worker_files, shared=(),
            acceptance_plan, ttl_minutes=120, timeout_seconds=60, worker_adapter="fake", worker_model=None,
            worker_effort=None, config=None):
    """Reserve the pair, then create (but never approve) the joint card."""
    plan = normalize_plan(acceptance_plan)
    target = {}
    if worker_adapter == "claude-print":
        _require(config is not None and worker_model is not None and worker_effort is not None,
                 "claude-print 需要本機設定、--worker-model 及 --worker-effort", 2)
        _require(valid_id(IDENTIFIER, task_id) and type(ttl_minutes) is int
                 and 1 <= ttl_minutes <= config.ledger_limits.ttl_minutes and type(timeout_seconds) is int
                 and 1 <= timeout_seconds <= TEMPLATE_TIMEOUTS[DELEGATE_TEMPLATE],
                 "任務識別碼、有效期間或派工逾時不符設定", 2)
        check_t5_cooldown(config, now=_now(manager))
        adapter = claude_write_adapter(config, worker_model, worker_effort)
        check_write_task(task, adapter.max_task_bytes)
        version = check_write_version(adapter, config, repo, storage, manager.root)
        target = dict(adapter=adapter.id, model=worker_model, effort=worker_effort, cli_version=version)
    else:
        _require(worker_adapter == "fake" and worker_model is None and worker_effort is None,
                 "只有明確指定 claude-print 才能選擇 Worker 模型與思考程度", 2)
    pair = collaboration.prepare_pair(
        repo, storage, task_id=task_id, controller_files=list(controller_files),
        worker_files=list(worker_files), shared=list(shared),
        worker_runs_root=manager.root, shared_visibility=True,
    )
    proposal = collaboration.propose_joint_task(
        manager, pair, task=task, ttl_minutes=ttl_minutes, timeout_seconds=timeout_seconds,
        integration_plan=plan, **target,
    )
    state = {"version": 1, "task_id": task_id, "card_id": proposal.card_id, "card_sha256": proposal.card_sha256}
    _save(storage, task_id, state)
    return state | {"controller_workspace": str(pair.controller.workspace),
                    "card_text": card_text(manager, proposal.card_id)}


def status(manager, storage, task_id):
    state = _load(storage, task_id)
    joint = collaboration.inspect_joint_task(manager, storage, card_id=state["card_id"])
    out = {"task_id": task_id, "card_id": state["card_id"], "joint": asdict(joint),
           "controller_workspace": None, "integration": None, "applied": None}
    try:
        _, pair = collaboration.open_joint_pair(manager, storage, card_id=state["card_id"])
        out["controller_workspace"] = str(pair.controller.workspace)
    except LedgerError:
        pass
    run_id = state.get("integration_run_id")
    if run_id and manager.ledger.get_run(run_id) is not None:
        result = DeliveryService(manager).result(run_id)
        view = result["delivery"]
        out["integration"] = {"run_id": run_id, "state": result["state"], "gate": result["gate"],
                              "verified": bool(view and view["verified"]),
                              "accepted": view["accepted"] if view else None,
                              "report_sha256": state.get("report_sha256"),
                              "acceptance_tests": state.get("acceptance_tests")}
        out["applied"] = safe_apply.status(DeliveryService(manager), run_id)
    out["next"] = _next_step(out)
    return out


def _next_step(out):
    joint, integration, applied = out["joint"], out["integration"], out["applied"]
    worker = joint["worker_run"]
    if integration is None and worker and worker["adapter"] == "claude-print":
        if joint["action"] in ("blocked", "stop_and_inspect", "observe_running"):
            return joint["action"]
        if joint["can_stage"]:
            return "integrate" if worker["state"] == "SUCCEEDED" else "accept_worker"
    if not joint["authorized"] and joint["worker_run"] is None:
        return "await_user_approval"
    if joint["worker_run"] is None:
        return "dispatch_worker"
    if integration is None:
        return "controller_edit_then_accept_worker_and_integrate"
    if integration["accepted"] == "rejected":
        return "rejected"
    if integration["accepted"] == "accepted":
        return "done" if applied and applied.get("phase") == "applied" else "recover_apply"
    tests = integration["acceptance_tests"] or []
    if not integration["verified"] and any(t["status"] != "passed" for t in tests):
        return "acceptance_failed"
    if integration["gate"] != "ready":
        return "inspect_integration_gate"
    if not integration["verified"]:
        return "accept"
    if not integration["report_sha256"]:
        return "report"
    return "await_user_decision"


def dispatch_worker(manager, storage, task_id, *, task, edits=None, scenario="success",
                    worker_adapter="fake", config=None):
    state = _load(storage, task_id)
    record = _record(manager, state)
    _require(record.grant_id is not None, "The joint card has not been approved", 10)
    _require(worker_adapter == record.adapter, "Worker adapter 與核准卡不符", 10)
    adapter = None
    if record.adapter == "claude-print":
        _require(config is not None, "claude-print 需要本機設定", 2)
        adapter = claude_write_adapter(config, record.model, record.effort, manager=manager)
    return asdict(collaboration.dispatch_joint_worker(
        manager, storage, grant_id=record.grant_id, task=task, edits=edits, scenario=scenario, adapter=adapter,
    ))


def _clean_env():
    return {k: os.environ[k] for k in ("SystemRoot", "PATH") if k in os.environ}


def _run_tests(root, plan, logs):
    results = []
    for test in plan:
        cwd = root if test["cwd_relative"] == "." else root / test["cwd_relative"]
        try:
            done = subprocess.run(test["argv"], cwd=cwd, env=_clean_env(), capture_output=True,
                                  timeout=TEST_TIMEOUT_SECONDS, check=False)
            code, out, err, status = done.returncode, done.stdout, done.stderr, None
        except subprocess.TimeoutExpired as exc:
            code, out, err, status = None, exc.stdout or b"", exc.stderr or b"", "timed_out"
        except OSError as exc:
            code, out, err, status = None, b"", str(exc).encode("utf-8"), "error"
        out_log, err_log = logs / f"{test['test_id']}.stdout", logs / f"{test['test_id']}.stderr"
        out_log.write_bytes(out)
        err_log.write_bytes(err)
        results.append(test | {
            "exit_code": code,
            "stdout_sha256": sha256(out).hexdigest(),
            "stderr_sha256": sha256(err).hexdigest(),
            "stdout_path": str(out_log),
            "stderr_path": str(err_log),
            "status": status or ("passed" if code == 0 else "failed"),
        })
    return results


def _verify(manager, storage, task_id, run_id, *, task_sha256, plan):
    """Copy the sealed candidate to a fresh directory, run the frozen plan there, record evidence."""
    service = DeliveryService(manager)
    result = service.result(run_id)
    view = result["delivery"]
    _require(view is not None and result["gate"] == "ready", "Delivery is not gate-ready", 30)
    if view["verified"]:
        return None
    sealed = manager.root / run_id / "delivery" / run_id
    receipt = json.loads((sealed / "delivery.receipt.json").read_bytes())
    work = _root(storage, task_id) / "acceptance" / uuid4().hex
    copy, logs = work / "copy", work / "logs"
    logs.mkdir(parents=True)
    shutil.copytree(sealed / "candidate", copy)
    tests = _run_tests(copy, plan, logs)
    evidence = work / "evidence.json"
    evidence.write_bytes(dw.canonical({
        "run_id": run_id,
        "delivery_id": view["delivery_id"],
        "check_id": view["check_id"],
        "task_sha256": task_sha256,
        "result_sha256": receipt["result_sha256"],
        "delivery_receipt_sha256": view["receipt_sha256"],
        "reviewed_patch_sha256": receipt["patch_sha256"],
        "apply_base_source_sha256": receipt["source_manifest_sha256"],
        "applied_manifest_sha256": receipt["candidate_manifest_sha256"],
        "applied_modes_sha256": receipt["candidate_modes_sha256"],
        "confirmed": True,
        "acceptance_root": str(copy),
        "tests": [{k: v for k, v in t.items() if k != "status"} for t in tests],
    }))
    service.verify(run_id, evidence)
    return tests


def accept_worker(manager, storage, task_id):
    """Controller acceptance of the Worker's part. This is not the user's decision."""
    state = _load(storage, task_id)
    record = _record(manager, state)
    _require(manager.ledger.get_run(record.worker_run_id) is not None, "Worker has not run", 10)
    if record.adapter == "claude-print":
        worker = collaboration.inspect_joint_task(manager, storage, card_id=record.card_id)
        _require(worker.worker_state == "ready", "；".join(worker.reasons) or "Worker delivery is not ready", 30)
    service = DeliveryService(manager)
    result = service.collect(record.worker_run_id)
    _require(result["gate"] == "ready", "Worker delivery did not pass the gate", 30)
    _verify(manager, storage, task_id, record.worker_run_id, task_sha256=record.task_sha256, plan=[])
    return service.result(record.worker_run_id)


def _changed(candidate, workspace, paths):
    edits = {}
    for rel in paths:
        new = (candidate / rel).read_bytes()
        old = (workspace / rel).read_bytes() if (workspace / rel).is_file() else None
        if new != old:
            try:
                edits[rel] = new.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise LedgerError(10, f"Only UTF-8 text files can be integrated: {rel}") from exc
    return edits


def _grant_for(manager, card_id):
    grants = [g for g in manager.ledger.list_grants() if g["card_id"] == card_id]
    _require(len(grants) <= 1, "Multiple grants for one integration card", 10)
    return grants[0] if grants else None


def _integration_task(task_id, review_sha256):
    return f"Integrate joint task {task_id} from sealed review {review_sha256}".encode("utf-8")


def _create_integration_card(manager, storage, task_id, state, record):
    root = _root(storage, task_id)
    sealed = collaboration.seal_joint_review(manager, storage, grant_id=record.grant_id,
                                             archive_root=root / "review-archive")
    candidate_review.verify_candidate(sealed)
    joint = _scope(manager, record.card_id)["joint_task"]
    plan = joint.get("integration_acceptance_plan")
    _require(plan, "The approved joint card has no integration acceptance plan", 10)
    writes = sorted(set(joint["controller"]["write_scope"]) | set(joint["worker"]["write_scope"]))
    run_id = "integrated-" + uuid4().hex
    snapshot = dw.prepare_snapshot(
        record.repo, run_id, list(joint["shared"]), [{"path": p, "action": "modify"} for p in writes],
        worktree_root=root / "integrated-work", runs_root=manager.root,
    )
    _require(_changed(sealed.path / "candidate", snapshot.workspace, writes),
             "The joint candidate has no changes to integrate", 10)
    policy = {"kind": "diff", "core_version": "directory-v1", "limits": asdict(DeliveryLimits()),
              "modules": [], "module_roots": []}
    scope = snapshot_scope(snapshot, policy, plan) | {"joint_task": {
        "version": 1,
        "task_id": record.task_id,
        "baseline": record.baseline,
        "shared": list(joint["shared"]),
        "controller": {"write_scope": list(joint["controller"]["write_scope"])},
        "worker": {"write_scope": list(joint["worker"]["write_scope"])},
        "integrated": True,
        "integrated_review_sha256": sealed.receipt_sha256,
        "integrated_task_sha256": sealed.task_sha256,
        "integrated_review_path": str(sealed.path),
        "joint_card_id": record.card_id,
        "joint_card_sha256": record.card_sha256,
        "joint_grant_id": record.grant_id,
    }}
    card_id = "joint-int-" + uuid4().hex[:16]
    card_sha = manager.ledger.create_card(
        card_id, repo_root=str(record.repo), task_key=record.task_id, trigger_ids=["T5"],
        prepare_mode="explicit", allowed_templates=[DELEGATE_TEMPLATE], allowed_targets=[INTEGRATOR],
        max_dispatches=1, ttl_minutes=60, timeout_seconds=INTEGRATION_TIMEOUT_SECONDS,
        workspace_path=str(snapshot.workspace),
        task_sha256=sha256(_integration_task(record.task_id, sealed.receipt_sha256)).hexdigest(),
        delivery_scope=scope,
    )
    state.update(integration_card_id=card_id, integration_card_sha256=card_sha, integration_run_id=run_id)
    _save(storage, task_id, state)


def integrate(manager, storage, task_id):
    """Seal the joint review, then have mah's deterministic writer produce the integrated Run.

    Resumable: an existing Run is only collected, and an existing integration card is reused.
    """
    state = _load(storage, task_id)
    run_id = state.get("integration_run_id")
    if run_id and manager.ledger.get_run(run_id) is not None:
        return DeliveryService(manager).collect(run_id)
    record = _record(manager, state)
    _require(record.grant_id is not None, "The joint card has not been approved", 10)
    worker_grant = manager.ledger.get_grant(record.grant_id)
    # Integration inherits the user's one approval of the joint card, so that approval must still hold.
    _require(worker_grant["status"] in ("ACTIVE", "EXHAUSTED")
             and worker_grant["expires_at"] > timestamp(_now(manager)),
             "The joint approval has expired or closed; ask the user to approve a new joint card", 12)
    if not state.get("integration_card_id"):
        _create_integration_card(manager, storage, task_id, state, record)
    card_id, card_sha, run_id = state["integration_card_id"], state["integration_card_sha256"], state["integration_run_id"]
    grant = _grant_for(manager, card_id)
    if grant is None:
        _require(worker_grant["approved_via"] == "codex_prompt",
                 f"Approve integration card {card_id} ({card_sha}) the same way the joint card was approved, "
                 "then run integrate again", 10)
        grant_id = manager.ledger.approve(card_id, card_sha, via="codex_prompt")
    else:
        grant_id = grant["grant_id"]
    scope = _scope(manager, card_id)
    snapshot = _snapshot(scope)
    joint = scope["joint_task"]
    sealed = candidate_review.SealedCandidate(record.task_id, joint["integrated_task_sha256"],
                                              Path(joint["integrated_review_path"]), joint["integrated_review_sha256"])
    candidate_review.verify_candidate(sealed)
    edits = _changed(sealed.path / "candidate", snapshot.workspace, sorted(scope["write_scope"]))
    task = _integration_task(record.task_id, sealed.receipt_sha256)
    task_hash = sha256(task).hexdigest()
    manager.ledger.check_and_reserve(
        grant_id, run_id, repo_root=record.repo, template=DELEGATE_TEMPLATE,
        adapter=INTEGRATOR["adapter"], model=INTEGRATOR["model"], effort="low",
        workspace_kind="disposable_worktree", workspace_path=snapshot.workspace,
        task_sha256=task_hash, timeout_seconds=INTEGRATION_TIMEOUT_SECONDS,
    )
    run = manager.ledger.get_run(run_id)
    authorization = artifact_authorization(dict(run) | {
        "card_sha256": card_sha,
        "permission_profile_sha256": dw._digest(scope["profile"]),
        "delivery_limits": asdict(DeliveryLimits()),
    }, snapshot)
    invocation = dw.canonical({
        "run_id": run_id, "task_sha256": task_hash,
        "cwd": str(snapshot.workspace), "workspace_path": str(snapshot.workspace),
        "workspace_format": "directory-v1", "template": DELEGATE_TEMPLATE,
        "authorization_sha256": dw._digest(authorization),
        "snapshot_receipt_sha256": snapshot.receipt_sha256,
        "timeout_s": INTEGRATION_TIMEOUT_SECONDS, "synthetic": True,
        "integration": True, "review_receipt_sha256": sealed.receipt_sha256,
    })
    try:
        manager.prepare(run_id, task)
        manager.claim_launch(run_id, invocation=invocation)
    except (OSError, ValueError, KeyboardInterrupt):
        current = manager.ledger.get_run(run_id)
        if current is not None and current["state"] in ("RESERVED", "PREPARED"):
            manager.cancel(run_id)
        raise
    collaboration._run_offline_writer(
        manager, run_id=run_id, workspace=snapshot.workspace, task_sha256=task_hash,
        timeout_seconds=INTEGRATION_TIMEOUT_SECONDS, invocation_hash=dw._hash(invocation),
        edits=edits, scenario="success", summary="Deterministic joint integration",
    )
    return DeliveryService(manager).collect(run_id)


def accept(manager, storage, task_id):
    """Independent acceptance of the integrated candidate against the plan frozen at approval."""
    state = _load(storage, task_id)
    run_id = state.get("integration_run_id")
    _require(run_id, "Integrate first", 10)
    scope = _scope(manager, state["integration_card_id"])
    run = manager.ledger.get_run(run_id)
    tests = _verify(manager, storage, task_id, run_id, task_sha256=run["task_sha256"], plan=scope["acceptance_plan"])
    if tests is not None:
        state["acceptance_tests"] = [{k: t[k] for k in ("test_id", "status", "exit_code", "stdout_sha256",
                                                         "stderr_sha256")} for t in tests]
        state["accepted_at"] = timestamp(_now(manager))
        _save(storage, task_id, state)
    return state.get("acceptance_tests")


def _default_summary(record, joint, state):
    def side(files):
        return {"goal": "修改 " + "、".join(files), "changes": ["修改 " + f for f in files], "self_tests": []}
    return {
        "goal": "共同開發任務 " + record.task_id,
        "controller": side(joint["controller"]["write_scope"]),
        "worker": side(joint["worker"]["write_scope"]),
        "risks": [], "objections": [],
        "unknowns": ["用時、用量與費用未記錄"],
    }


def report(manager, storage, task_id, *, summary=None):
    """Build the one report the user decides on and persist it next to the integrated Run."""
    state = _load(storage, task_id)
    run_id = state.get("integration_run_id")
    _require(run_id and state.get("acceptance_tests") is not None, "Run accept first", 10)
    record = _record(manager, state)
    scope = _scope(manager, state["integration_card_id"])
    joint = scope["joint_task"]
    service = DeliveryService(manager)
    view = service.result(run_id)["delivery"]
    _require(view is not None and view["verified"], "Integrated delivery is not verified", 10)
    history = service.history(view["delivery_id"])
    check = next(e["payload"] for e in reversed(history) if e["kind"] == "check_finished")
    verified = next(e["payload"] for e in reversed(history) if e["kind"] == "verified")
    sealed = candidate_review.SealedCandidate(record.task_id, joint["integrated_task_sha256"],
                                              Path(joint["integrated_review_path"]), joint["integrated_review_sha256"])
    review = candidate_review.verify_candidate(sealed)
    subject = joint_report.subject_from_review(review, candidate_sha256=sealed.receipt_sha256,
                                               task_sha256=record.task_sha256, source_sha256=record.baseline)
    subject_sha = joint_report.digest(subject)
    plan = {t["test_id"]: joint_report.test_spec_sha256(t) for t in scope["acceptance_plan"]}
    findings = sorted({f.get("finding_id") or f.get("id") for m in check["result"]["modules"]
                       for f in m.get("findings", [])} - {None})
    gate = {"check": {
        "subject_sha256": subject_sha,
        "check_id": view["check_id"],
        "check_receipt_sha256": check["check_receipt_sha256"],
        "validity": view["validity"],
        "core_checks": check["core_checks"],
        "verdict": "READY" if view["gate"] == "ready" else "BLOCKED",
        "category": check["result"].get("category"),
        "finding_ids": findings,
    }, "override": None}
    now = _now(manager)
    acceptance = {
        "kind": "independent_acceptance",
        "frozen": True,
        "confirmed": True,
        "verified_at": verified["verified_at"],
        "expires_at": timestamp(now + timedelta(minutes=ACCEPTANCE_MINUTES)),
        "subject_sha256": subject_sha,
        "actual_manifest_sha256": subject["candidate_manifest_sha256"],
        "actual_modes_sha256": subject["candidate_modes_sha256"],
        "gate_sha256": joint_report.digest(gate),
        "plan_sha256": joint_report.digest(plan),
        "verification_receipt_sha256": verified["verification_receipt_sha256"],
        "tests": [{
            "test_id": t["test_id"],
            "spec_sha256": plan[t["test_id"]],
            "status": t["status"],
            "exit_code": t["exit_code"],
            "stdout_sha256": t["stdout_sha256"],
            "stderr_sha256": t["stderr_sha256"],
        } for t in state["acceptance_tests"]],
    }
    built = joint_report.build_report(
        subject=subject, summary=summary or _default_summary(record, joint, state), acceptance_plan=plan,
        gate=gate, acceptance=acceptance, reported_at=timestamp(now),
    )
    joint_report.verify_report(built)
    folder = manager._directory(run_id) / "joint"
    folder.mkdir(parents=True, exist_ok=True)
    _publish(folder / f"{built['report_sha256']}.json", dw.canonical(built))
    state.update(report_sha256=built["report_sha256"], report_acceptance_sha256=built["receipt"]["acceptance_sha256"],
                 report_expires_at=acceptance["expires_at"])
    _save(storage, task_id, state)
    return built


def _report(manager, state):
    folder = manager._directory(state["integration_run_id"]) / "joint"
    document = json.loads((folder / f"{state['report_sha256']}.json").read_bytes())
    joint_report.verify_report(document)
    _require(document["report_sha256"] == state["report_sha256"], "Stored report does not match", 20)
    return document


def _decision_file(storage, task_id, payload):
    path = _root(storage, task_id) / "decisions" / (payload["operation_id"] + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(dw.canonical(payload))
    return path


def apply(manager, storage, task_id, *, decision_ref, reason, approved_via="codex_prompt"):
    """Record the user's one final 'accept and apply' and write the integrated candidate back."""
    state = _load(storage, task_id)
    _require(state.get("report_sha256"), "Build the report first", 10)
    report_doc = _report(manager, state)
    receipt = report_doc["receipt"]
    now = timestamp(_now(manager))
    reply = {
        "kind": "joint_final_decision", "actor": "user", "task_id": task_id,
        "decision": "accept_and_apply", "decision_ref": decision_ref, "decided_at": now,
        "report_sha256": report_doc["report_sha256"], "acceptance_sha256": receipt["acceptance_sha256"],
    }
    pins = {"task_id": task_id, "report_sha256": report_doc["report_sha256"]} | {
        k: receipt[k] for k in ("subject_sha256", "plan_sha256", "gate_sha256", "acceptance_sha256")}
    validated = joint_report.validate_decision(
        report_doc, reply, user_decision_sha256=joint_report.digest(reply), current=pins,
        prior_decisions=state.get("decisions", []), now=now,
    )
    _require(validated["can_apply"], "The report does not allow apply", 10)
    run_id = state["integration_run_id"]
    service = DeliveryService(manager)
    view = service.result(run_id)["delivery"]
    verified = next(e["payload"] for e in reversed(service.history(view["delivery_id"])) if e["kind"] == "verified")
    operation_id = "joint-apply-" + uuid4().hex[:16]
    service.decide(run_id, _decision_file(storage, task_id, {
        "operation_id": operation_id, "delivery_id": view["delivery_id"], "decision": "accept_and_apply",
        "reason": reason, "approved_via": approved_via, "decision_ref": decision_ref,
        "verification_receipt_sha256": verified["verification_receipt_sha256"],
        "expires_at": state["report_expires_at"],
        "report_sha256": validated["report_sha256"], "acceptance_sha256": validated["acceptance_sha256"],
    }), accepted=True)
    state.setdefault("decisions", []).append(reply)
    _save(storage, task_id, state)
    decision = service.history(view["delivery_id"])[-1]["payload"]
    return safe_apply.apply_accepted(service, run_id, approval=safe_apply.ApplyDecision(
        action="accept_and_apply", delivery_id=view["delivery_id"], receipt_sha256=view["receipt_sha256"],
        verification_receipt_sha256=verified["verification_receipt_sha256"],
        decision_sha256=decision["decision_sha256"], report_sha256=validated["report_sha256"],
        acceptance_sha256=validated["acceptance_sha256"],
    ))


def reject(manager, storage, task_id, *, decision_ref, reason, approved_via="codex_prompt"):
    """Record the user's rejection. Nothing is written back."""
    state = _load(storage, task_id)
    run_id = state.get("integration_run_id")
    _require(run_id, "Nothing to reject: the task was not integrated", 10)
    service = DeliveryService(manager)
    view = service.result(run_id)["delivery"]
    _require(view is not None, "Integrated delivery not collected", 10)
    service.decide(run_id, _decision_file(storage, task_id, {
        "operation_id": "joint-reject-" + uuid4().hex[:16], "delivery_id": view["delivery_id"],
        "decision": "reject", "reason": reason, "approved_via": approved_via, "decision_ref": decision_ref,
        "verification_receipt_sha256": None,
    }), accepted=False)
    return service.result(run_id)


def recover(manager, task_id, storage):
    state = _load(storage, task_id)
    _require(state.get("integration_run_id"), "Nothing to recover", 10)
    return safe_apply.recover(DeliveryService(manager), state["integration_run_id"])
