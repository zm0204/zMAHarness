"""One entry point for a joint task: the CLI and the Skill call only this module.

The user decides twice at most: once on the joint card before any Worker runs, and once on the
final report (accept and apply, or reject). Every step in between is Controller work bound to
that first approval:

    prepare -> dispatch_worker -> (Controller edits its own copy) -> accept_worker
    -> integrate (seal review, deterministic writer, gate) -> accept (frozen plan, fresh copy)
    -> report -> apply | reject

The Worker defaults to an offline double. Only explicit Claude or Codex cards use the managed
write path. Integration always uses mah's deterministic writer.
"""

from contextlib import closing
from copy import copy
from dataclasses import asdict
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
from uuid import uuid4

from . import candidate_review, collaboration, delegate_workspace as dw, import_context, joint_checkpoint
from . import import_echo, joint_report, safe_apply
from .adapters.registry import PROPOSAL_PROFILE, WRITE_PROFILES
from .atomic_io import atomic_write
from .delegate_card import SHARED_QUOTA_NOTICE, delegate_card_text, delegate_card_view
from .delegate_prepare import check_t5_cooldown, check_write_version, write_adapter
from .delivery_artifact import DeliveryLimits, check_state_path, _modes, _authorization as artifact_authorization
from .delivery_ledger import (CLOCK_ERROR, ENDED, bind_joint_verification, current_report, joint_expiry,
                              previous_decision)
from .delivery_service import DeliveryService, digest as service_digest, snapshot_scope
from .joint_integration_recovery import pending_proposal
from .ledger import DELEGATE_TEMPLATE, IDENTIFIER, SHA256, TEMPLATE_TIMEOUTS, LedgerError, timestamp, valid_id
from .ledger_reader import connect_read_only
from .proposal import check_card as check_prompt_size
from .run_manager import _publish, check_write_task
from .worker_result import failure_text, masked_result, model_info, report_of

STATE = "service.json"
INTEGRATOR = {"adapter": "fake", "model": "mah-integrator", "effort_max": "low"}
INTEGRATION_TIMEOUT_SECONDS = 60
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
    return delegate_card_text(content, database=manager.database)


def prepare(manager, storage, repo, *, task_id, task, controller_files, worker_files, shared=(),
            acceptance_plan, ttl_minutes=120, timeout_seconds=None, worker_adapter="fake", worker_model=None,
            worker_effort=None, config=None, import_refs=None):
    """Reserve the pair, then create (but never approve) the joint card."""
    from . import task_archive
    with closing(connect_read_only(manager.database)) as db:
        task_archive.block(task_archive.lookup(db, task_id))
    controller_files, worker_files, shared = list(controller_files), list(worker_files), list(shared)
    check_state_path(manager.database.parent, [*controller_files, *worker_files, *shared], joint=task_id)
    owners = {}
    for owner, files in (("主控", controller_files), ("Worker", worker_files), ("共用唯讀", shared)):
        for path in files:
            key = path.replace("\\", "/")
            owners.setdefault(key.casefold() if os.name == "nt" else key, (key, []))[1].append(owner)
    for path, names in owners.values():
        _require(len(names) == 1, f"檔案 {path} 重複列出（{'、'.join(names)}），每個檔案只能分給一方")
    from .acceptance_paths import check
    plan = normalize_plan(acceptance_plan)
    notices = check(plan, controller_files + worker_files, shared,
                    lambda path: dw._read(Path(repo).resolve(), path)).get("notices", [])
    if timeout_seconds is None:
        timeout_seconds = 180 if worker_adapter in WRITE_PROFILES else 60
    limit = TEMPLATE_TIMEOUTS[DELEGATE_TEMPLATE]
    _require(type(timeout_seconds) is int and 1 <= timeout_seconds <= limit,
             f"Worker 逾時必須是 1～{limit} 的整數秒數", 2)
    target = {}
    imports = import_context.prepare(manager.ledger, import_refs)
    if imports:
        limit = collaboration._MAX_TASK_BYTES
        if config:
            limit = min(limit, config.values["limits"]["max_task_bytes"])
        extra = import_context.overhead(dict(version=1, imports=imports))
        _require(len(task) + extra <= limit, "任務與參考資料合計超過任務輸入上限，請縮短任務或減少引用", 16)
        target["imports"] = imports
    if worker_adapter in WRITE_PROFILES:
        notices = [SHARED_QUOTA_NOTICE, *notices]
        _require(config is not None and worker_model is not None and worker_effort is not None,
                 f"{worker_adapter} 需要本機設定、--worker-model 及 --worker-effort", 2)
        _require(valid_id(IDENTIFIER, task_id) and type(ttl_minutes) is int
                 and 1 <= ttl_minutes <= config.ledger_limits.ttl_minutes,
                 "任務識別碼或有效期間不符設定", 2)
        check_t5_cooldown(config, now=_now(manager), adapter=worker_adapter)
        adapter = write_adapter(worker_adapter, config, worker_model, worker_effort)
        check_write_task(task, adapter.max_task_bytes)
        if imports:
            _require(len(task) + extra <= adapter.max_task_bytes, "任務與參考資料超過 Worker 上限", 16)
        if WRITE_PROFILES[worker_adapter] == PROPOSAL_PROFILE:
            # The Worker's snapshot holds every file of the pair, the Controller's included.
            check_prompt_size(repo, dw._paths([*controller_files, *worker_files, *shared]), worker_files,
                              len(task) + (extra if imports else 0))
        version = check_write_version(adapter, config, repo, storage, manager.root)
        target.update(adapter=adapter.id, model=worker_model, effort=worker_effort, cli_version=version)
    else:
        _require(worker_adapter == "fake" and worker_model is None and worker_effort is None,
                 "只有明確指定 claude-print 或 codex-exec 才能選擇 Worker 模型與思考程度", 2)
    pair = collaboration.prepare_pair(
        repo, storage, task_id=task_id, controller_files=controller_files,
        worker_files=worker_files, shared=shared,
        worker_runs_root=manager.root, shared_visibility=True,
    )
    proposal = collaboration.propose_joint_task(
        manager, pair, task=task, ttl_minutes=ttl_minutes, timeout_seconds=timeout_seconds,
        integration_plan=plan, notices=notices,
        integration=dict(max_runs=1, timeout_seconds=INTEGRATION_TIMEOUT_SECONDS), **target,
    )
    state = {"version": 1, "task_id": task_id, "card_id": proposal.card_id, "card_sha256": proposal.card_sha256}
    _save(storage, task_id, state)
    content = json.loads(manager.ledger.get_card(proposal.card_id)["content_json"])
    return (state | {"controller_workspace": str(pair.controller.workspace)}
            | delegate_card_view(content, manager.database))


def _can_continue(record, now, *, verified=False):
    if record.card_status != "APPROVED" or record.grant_status not in ("ACTIVE", "EXHAUSTED"):
        return False
    if record.grant_expires_at > now:
        return True
    # The completed dispatch stays spent. Only local review of an already
    # verified integration can proceed after its Worker's deadline.
    return (verified and record.grant_status == "EXHAUSTED"
            and record.grant_used_dispatches == record.grant_max_dispatches == 1)


class _StatusLedger:
    """Read a joint task without creating, migrating or expiring any ledger entries."""
    def __init__(self, ledger):
        self.database = ledger.database
        self.instant = ledger.clock()

    def clock(self):
        return self.instant

    def get_run(self, run_id):
        with closing(connect_read_only(self.database)) as db:
            return db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()

    def get_card(self, card_id):
        with closing(connect_read_only(self.database)) as db:
            return db.execute("SELECT * FROM cards WHERE card_id=?", (card_id,)).fetchone()


def status_reader(manager):
    """Freeze the clock for the whole query, including nested collaboration checks."""
    if isinstance(manager.ledger, _StatusLedger):
        return manager
    reader = copy(manager)
    reader.ledger = _StatusLedger(manager.ledger)
    return reader


def stable_read(manager, read):
    # The single-worker projection has independent legacy readers. Compare
    # data_version on one observer connection outside their transactions.
    with closing(connect_read_only(manager.database)) as observer:
        for _ in range(3):
            version = observer.execute("PRAGMA data_version").fetchone()[0]
            result = read()
            if observer.execute("PRAGMA data_version").fetchone()[0] == version:
                return result
    raise LedgerError(30, "帳本持續更新，請稍後重新查詢狀態")


def status(manager, storage, task_id, *, include_checkpoint=False):
    reader = status_reader(manager)
    if isinstance(manager.ledger, _StatusLedger):
        result = _status(reader, storage, task_id, include_checkpoint)
    else:
        result = stable_read(reader, lambda: _status(reader, storage, task_id, include_checkpoint))
    # Handoff observation needs the full evidence even when the public view is final.
    if include_checkpoint or result.get("next") not in ("done", "rejected", "expired_unapplied", "writeback_stopped"):
        return result
    if not result.get("integration"):
        return result
    run = result["integration"]["run_id"]
    hint = result.get("next_instruction", "") + f"請用 mah audit {run} 查看整合與決定。"
    final = dict(task_id=task_id, card_id=result["card_id"], next=result["next"], applied=result["applied"],
                 integration_run_id=run, next_instruction=hint)
    if "imports" in result:
        final.update(import_context.display(reader.database, result))
    return final


def _status(manager, storage, task_id, include_checkpoint):
    from . import task_archive
    with closing(connect_read_only(manager.database)) as db:
        archived = task_archive.lookup(db, task_id)
        if archived and archived["kind"] == "joint":
            return task_archive.display(archived, manager.database)
    state = _load(storage, task_id)
    joint = collaboration.inspect_joint_task(manager, storage, card_id=state["card_id"])
    now = timestamp(_now(manager))
    out = {"task_id": task_id, "card_id": state["card_id"], "joint": asdict(joint),
           "controller_workspace": None, "integration": None, "applied": None}
    out.update(import_context.display(manager.database, _scope(manager, state["card_id"])["joint_task"], full=True))
    try:
        _, pair = collaboration.open_joint_pair(manager, storage, card_id=state["card_id"])
    except LedgerError:
        pass
    else:
        out["controller_workspace"] = str(pair.controller.workspace)
        if include_checkpoint and joint.controller_state in ("ready", "pending"):
            out.update(joint_checkpoint.capture(pair))
    run_id = state.get("integration_run_id")
    if not run_id and joint.worker_run and joint.worker_run["state"] == "SUCCEEDED":
        # A status query previews the verified binding only. The writer will
        # re-read it under the task lock before repairing the service cache.
        try:
            pending = pending_proposal(manager, storage, task_id, state)
        except LedgerError:
            return out | dict(next="stop_and_inspect", integration_conflict=True,
                              reasons=["invalid_integration_proposal"])
        if pending:
            out["pending_integration"] = pending
    if run_id and manager.ledger.get_run(run_id) is not None:
        service = DeliveryService(manager)
        result = service.result(run_id)
        view = result["delivery"]
        expiry = joint_expiry(view["verified_at"]) if view and view["verified"] else None
        expired = bool(expiry and now >= expiry)
        current = False
        tests = state.get("acceptance_tests")
        if view and view["verified"] and view["validity"] == "valid":
            verified, tests = _verified_results(service, run_id, view)
            pin = service.journal.latest_joint_report(run_id)
            current = (pin and not expired and pin["report_sha256"] == state.get("report_sha256")
                       and pin["verification_receipt_sha256"] == verified["verification_receipt_sha256"]
                       and state.get("report_expires_at") == expiry)
        out["integration"] = {"run_id": run_id, "state": result["state"], "gate": result["gate"],
                              "verified": bool(view and view["verified"]),
                              "accepted": view["accepted"] if view else None,
                              "report_sha256": state["report_sha256"] if current else None,
                              "acceptance_expires_at": expiry, "acceptance_expired": expired,
                              "acceptance_tests": tests}
        out["applied"] = safe_apply.status(service, run_id)
    if (out["integration"] and view and view["accepted"] == "pending"
            and view["verified"] and now < view["verified_at"]):
        return out | dict(next="clock_error", next_instruction=CLOCK_ERROR)
    worker = joint.worker_run or {}
    if "worker_report" in worker:
        out["review_reminder"] = f"{worker['worker_report']['label']}，請先核對缺少的部分。"
    out["next"] = _next_step(out)
    if out["next"] == "blocked" and "failure" in worker:
        out["next_instruction"] = (f"{failure_text(worker['failure'])}。請用 {worker['failure']['next_step']} 查看原因，"
                                   "不可重派。需繼續時重新出卡。")
    if out["next"] in ("accept", "report", "await_user_decision") and not _can_continue(
            _record(manager, state), now, verified=out["integration"]["verified"]):
        out["next"] = "blocked"
    if out["next"] == "stop_and_inspect" and joint.baseline_state == "stale":
        from .joint_messages import changed_files, describe_change

        files = changed_files(manager, storage, task_id)
        if files is not None:
            out["changed_project_files"] = files
        ready = joint.worker_state == "ready"
        out["next_instruction"] = (
            describe_change(files) + "，已經停止。" + ("Worker 的成果沒有問題。" if ready else "")
            + ("作者可以拒絕整合成果並保留現有編輯。" if out["integration"] else "")
            + f"還原專案檔案後可再執行 mah joint status --task-id {task_id} ，否則請用新的任務代號重新出卡。")
    elif out["next"] == "stop_and_inspect" and out["integration"] and joint.baseline_state != "fresh":
        out["next_instruction"] = "請核對專案來源。作者可拒絕整合成果，保留專案現有編輯。"
    if out["next"] == "expired_unapplied":
        out["next_instruction"] = "首次寫回前驗收已過期。未寫回，任務已結束。如要繼續，請重新出卡。"
    if out["next"] == "writeback_stopped" and not out["applied"]:
        out["next_instruction"] = "舊決定缺少共同開發確認紀錄，請重新出卡。"
    if out["next"] == "await_user_decision":
        try:
            out.update(_blocked_step(task_id, _report(manager, state)["receipt"]))
        except (OSError, KeyError, TypeError, ValueError):
            pass  # apply and reject still require the stored report and name the actual fault.
    if out["next"] == "accept" and out["integration"]["acceptance_expired"]:
        out["next_instruction"] = (f"獨立驗收已過期。執行 mah joint accept --task-id {task_id} 重驗封存候選，"
                                   f"再執行 mah joint report --task-id {task_id}。不需重新派工、整合或核准卡片。")
    return out


def _writeback_step(accepted, applied):
    if accepted == "rejected":
        return "rejected"
    if accepted == "accepted":
        if applied and applied["phase"] == "aborted" and applied.get("failure") == "acceptance_expired":
            return "expired_unapplied"
        if not applied or applied["phase"] in ("aborted", "rolled_back", "settled"):
            return "writeback_stopped"
        return "done" if applied["phase"] == "applied" else "recover_apply"


def _next_step(out):
    joint, integration, applied = out["joint"], out["integration"], out["applied"]
    worker = joint["worker_run"]
    if integration is None:
        if joint["action"] in ("blocked", "stop_and_inspect", "observe_running"):
            return joint["action"]
        if worker is None:
            return "dispatch_worker" if joint["can_dispatch"] else "await_user_approval"
        if joint["can_stage"]:
            return "integrate" if worker["state"] == "SUCCEEDED" else "accept_worker"
        return "controller_edit_then_accept_worker_and_integrate"
    writeback = _writeback_step(integration["accepted"], applied)
    if writeback:
        return writeback
    # The sealed candidate may be retested after the dispatch grant expires.
    if joint["baseline_state"] != "fresh":
        return "stop_and_inspect"
    tests = integration["acceptance_tests"] or []
    if any(t["status"] != "passed" for t in tests):
        return "acceptance_failed"
    if integration["gate"] != "ready":
        return "inspect_integration_gate"
    if not integration["verified"] or integration["acceptance_expired"]:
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
    if record.adapter in WRITE_PROFILES:
        _require(config is not None, f"{record.adapter} 需要本機設定", 2)
        adapter = write_adapter(record.adapter, config, record.model, record.effort, manager=manager)
    return asdict(collaboration.dispatch_joint_worker(
        manager, storage, grant_id=record.grant_id, task=task, edits=edits, scenario=scenario, adapter=adapter,
    ))


def _clean_env():
    return {k: os.environ[k] for k in ("SystemRoot", "PATH") if k in os.environ}


def _candidate_changes(root, manifest, modes):
    expected = manifest["files"]
    try:
        observed = dw.inventory(root, allow_empty=True, check_streams=True, include_directories=True)
        files = observed["files"]
        actual = _modes(root, files, modes)
    except (OSError, ValueError) as exc:
        # Invalid paths, links and unreadable files must also stop the plan.
        return [f"無法核對驗收副本 ({exc})"]
    # Sealed file-only manifests forbid empty directories, so every parent is implied.
    parents = {parent.as_posix() for name in expected for parent in Path(name).parents if parent != Path(".")}
    directories = set(manifest.get("directories", parents))
    changed = {p for p in expected.keys() | files.keys()
               if expected.get(p) != files.get(p) or modes.get(p) != actual.get(p)}
    changed.update(d + "/" for d in directories.symmetric_difference(observed["directories"]))
    return sorted(changed)


def _run_tests(root, plan, logs, manifest, modes, remaining=None):
    results = []
    stopped = False
    for test in plan:
        changes = []
        code, out, err, status = None, b"", b"", "not_run"
        if not stopped:
            changes = _candidate_changes(root, manifest, modes)
            if changes:
                status = "error"
            else:
                cwd = root if test["cwd_relative"] == "." else root / test["cwd_relative"]
                try:
                    timeout = TEST_TIMEOUT_SECONDS
                    if remaining is not None:
                        timeout = min(timeout, remaining())
                        if timeout <= 0:
                            raise LedgerError(12, "整合預跑剩餘時間不足（insufficient_time）")
                    done = subprocess.run(test["argv"], cwd=cwd, env=_clean_env(), capture_output=True,
                                          timeout=timeout, check=False)
                    code, out, err = done.returncode, done.stdout, done.stderr
                    status = "passed" if code == 0 else "failed"
                except subprocess.TimeoutExpired as exc:
                    out, err, status = exc.stdout or b"", exc.stderr or b"", "timed_out"
                except OSError as exc:
                    err, status = str(exc).encode("utf-8"), "error"
                changes = _candidate_changes(root, manifest, modes)
            if changes:
                stopped = True
                if status == "passed":
                    status = "failed"
        out_log, err_log = logs / f"{test['test_id']}.stdout", logs / f"{test['test_id']}.stderr"
        out_log.write_bytes(out)
        err_log.write_bytes(err)
        results.append(test | {
            "exit_code": code,
            "stdout_sha256": sha256(out).hexdigest(),
            "stderr_sha256": sha256(err).hexdigest(),
            "stdout_path": str(out_log),
            "stderr_path": str(err_log),
            "status": status,
            **({"changed_files": changes} if changes else {}),
        })
    return results


def _verify(manager, storage, task_id, run_id, *, task_sha256, plan, renew_joint=None):
    """Copy the sealed candidate to a fresh directory, run the frozen plan there, record evidence."""
    service = DeliveryService(manager)
    result = service.result(run_id)
    view = result["delivery"]
    _require(view is not None and result["gate"] == "ready", "Delivery is not gate-ready", 30)
    if view["verified"] and renew_joint is None:
        return None
    view, sealed, receipt = service._observe(view["delivery_id"])
    _require(view["accepted"] == "pending" and view["gate"] == "ready", "Delivery no longer pending", 30)
    if renew_joint is not None:
        history = service.history(view["delivery_id"])
        _require(history[-1]["kind"] == "verified"
                 and history[-1]["payload"]["verification_receipt_sha256"] == renew_joint,
                 "Joint verification changed", 30)
        check = next(e["payload"] for e in reversed(history) if e["kind"] == "check_finished")
        service.journal._check_evidence(sealed, check)
    work = _root(storage, task_id) / "acceptance" / uuid4().hex
    copy, logs = work / "copy", work / "logs"
    logs.mkdir(parents=True)
    shutil.copytree(sealed.path / "candidate", copy)
    manifest = candidate_review._document(sealed.path, "candidate.manifest.json")
    _require(dw._digest(manifest) == receipt["candidate_manifest_sha256"], "候選清單已變動", 20)
    tests = _run_tests(copy, plan, logs, manifest, receipt["candidate_modes"])
    evidence = work / "evidence.json"
    executed = dw.canonical({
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
        "confirmed": not any(t.get("changed_files") for t in tests),
        "acceptance_root": str(copy),
        "tests": [{k: v for k, v in t.items() if k != "status"}
                  | ({"execution_error": t["status"]} if t["exit_code"] is None else {})
                  | ({"status": "failed"} if t.get("changed_files") else {}) for t in tests],
    })
    evidence.write_bytes(executed)
    with bind_joint_verification(run_id, executed):
        service.verify(run_id, evidence, renew_joint=renew_joint, executed=executed)
    # Project exactly the submitted records, including timeouts and launch errors.
    return [dict(t, status=_test_status(t)) for t in json.loads(executed)["tests"]]


def _test_status(test):
    if test.get("changed_files"):
        return "failed"
    return test.get("execution_error", "passed" if test["exit_code"] == 0 else "failed")


def accept_worker(manager, storage, task_id):
    """Controller acceptance of the Worker's part. This is not the user's decision."""
    state = _load(storage, task_id)
    record = _record(manager, state)
    _require(manager.ledger.get_run(record.worker_run_id) is not None, "Worker has not run", 10)
    _require(_can_continue(record, timestamp(_now(manager))), "Joint approval expired or closed", 12)
    if record.adapter in WRITE_PROFILES:
        worker = collaboration.inspect_joint_task(manager, storage, card_id=record.card_id)
        _require(worker.worker_state == "ready", "；".join(worker.reasons) or "Worker delivery is not ready", 30)
    service = DeliveryService(manager)
    result = service.collect(record.worker_run_id)
    _require(result["gate"] == "ready", "Worker delivery did not pass the gate", 30)
    _verify(manager, storage, task_id, record.worker_run_id, task_sha256=record.task_sha256, plan=[])
    accepted = service.result(record.worker_run_id)
    sealed = service.journal._seal(accepted["delivery"])
    receipt = safe_apply._document(sealed.path, "delivery.receipt.json", sealed.receipt_sha256)

    def evidence(name):
        raw = dw._read(sealed.path, f"evidence/{name}.json", 8 * 1024 * 1024, check_streams=True)
        _require(raw and dw._hash(raw) == receipt[name + "_sha256"], "Worker 封存紀錄不符")
        return json.loads(raw)

    result, capture = masked_result(evidence("result")), evidence("capture")
    payload = result["template_payload"]
    # The delegate template puts free-form caveats and assumptions in notes.
    accepted["worker_self_report"] = dict(
        label="Worker 自述", summary=result["summary"], notes=payload.get("notes"),
        risks=payload.get("risks", payload.get("notes")), open_questions=result["open_questions"],
        boundary_attempts=capture.get("boundary_attempts"),
    )
    accepted.update(import_echo.file_matches(manager.database, _scope(manager, record.card_id)["joint_task"], sealed, receipt))
    return accepted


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


def _create_integration_card(manager, storage, task_id, state, record, *, checkpoint=None):
    root = _root(storage, task_id)
    archive = root / "review-archive"
    if checkpoint is not None:
        # A save during sealing must not occupy the only archive slot for a
        # later, reviewed attempt. Only the checked seal can become a card.
        archive /= uuid4().hex
    sealed = collaboration.seal_joint_review(manager, storage, grant_id=record.grant_id,
                                             archive_root=archive)
    joint_checkpoint.verify_seal(candidate_review.verify_candidate(sealed), checkpoint)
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
    card_id = "joint-int-" + uuid4().hex[:16]
    card_sha = manager.ledger.create_card(card_id, **_integration_proposal(record, joint, sealed, snapshot))
    state.update(integration_card_id=card_id, integration_card_sha256=card_sha, integration_run_id=run_id)
    _save(storage, task_id, state)


def _integration_proposal(record, joint, sealed, snapshot):
    """Build the same exact proposal from the original approval for creation and recovery."""
    plan = joint["integration_acceptance_plan"]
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
        **{key: joint[key] for key in ("imports", "integration") if key in joint},
        "joint_card_id": record.card_id,
        "joint_card_sha256": record.card_sha256,
        "joint_grant_id": record.grant_id,
    }}
    return dict(
        repo_root=str(record.repo), task_key=record.task_id, trigger_ids=["T5"],
        prepare_mode="explicit", allowed_templates=[DELEGATE_TEMPLATE], allowed_targets=[INTEGRATOR],
        max_dispatches=1, ttl_minutes=60, timeout_seconds=INTEGRATION_TIMEOUT_SECONDS,
        workspace_path=str(snapshot.workspace),
        task_sha256=sha256(_integration_task(record.task_id, sealed.receipt_sha256)).hexdigest(),
        delivery_scope=scope,
    )


def _sealed_review(record, scope):
    joint = scope["joint_task"]
    return candidate_review.SealedCandidate(record.task_id, joint["integrated_task_sha256"],
                                            Path(joint["integrated_review_path"]), joint["integrated_review_sha256"])


def integrate(manager, storage, task_id, *, approval_mode="codex_prompt"):
    """Seal the joint review, then have mah's deterministic writer produce the integrated Run.

    Resumable: an existing Run is only collected, and an existing integration card is reused.
    """
    state = _load(storage, task_id)
    run_id = state.get("integration_run_id")
    record = _record(manager, state)
    _require(record.grant_id is not None, "The joint card has not been approved", 10)
    _require(_can_continue(record, timestamp(_now(manager))), "Joint approval expired or closed", 12)
    existing = run_id if run_id and manager.ledger.get_run(run_id) is not None else None
    checkpoint = joint_checkpoint.expected(task_id, existing)
    if existing:
        return DeliveryService(manager).collect(run_id)
    worker_grant = manager.ledger.get_grant(record.grant_id)
    # Integration inherits the user's one approval of the joint card, so that approval must still hold.
    _require(worker_grant["status"] in ("ACTIVE", "EXHAUSTED")
             and worker_grant["expires_at"] > timestamp(_now(manager)),
             "The joint approval has expired or closed; ask the user to approve a new joint card", 12)
    if not state.get("integration_card_id"):
        pending = pending_proposal(manager, storage, task_id, state)
        if pending:
            state.update(pending)
            _save(storage, task_id, state)
        else:
            _create_integration_card(manager, storage, task_id, state, record, checkpoint=checkpoint)
    card_id, card_sha, run_id = state["integration_card_id"], state["integration_card_sha256"], state["integration_run_id"]
    scope = _scope(manager, card_id)
    sealed = _sealed_review(record, scope)
    review = candidate_review.verify_candidate(sealed)
    joint_checkpoint.verify_seal(review, checkpoint)
    snapshot = _snapshot(scope)
    edits = _changed(sealed.path / "candidate", snapshot.workspace, sorted(scope["write_scope"]))
    _require({p: sha256(text.encode("utf-8")).hexdigest() for p, text in edits.items()}
             == {p: c["after_sha256"] for p, c in review["candidate"]["changes"].items()},
             "Integration edits differ from the sealed review", 10)
    grant = _grant_for(manager, card_id)
    terminal = worker_grant["approved_via"] != "codex_prompt"
    # A card that lists its one local integration covers it. Earlier cards still need their own approval.
    listed = "integration" in scope["joint_task"]
    manual = not listed and (approval_mode != "codex_prompt" or terminal)
    if grant is None and listed and terminal:
        grant_id = manager.ledger.inherit_integration(card_id, card_sha)
    elif grant is None:
        _require(not manual, f"Approve integration card {card_id} in an interactive terminal: "
                 f"mah grant approve {card_id} --sha {card_sha} --via manual_cli", 10)
        grant_id = manager.ledger.approve(card_id, card_sha, via="codex_prompt")
    else:
        _require(not manual or (grant["approved_via"] == "manual_cli"
                                and grant["approval_evidence"] == "interactive_terminal_confirmation"),
                 "整合卡必須由使用者在終端親手核准", 10)
        grant_id = grant["grant_id"]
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


def _integrated_scope(service, state, record, task_id):
    run, scope, _, card_sha = service.context(state["integration_run_id"])
    joint = scope["joint_task"]
    approved = _scope(service.manager, record.card_id)["joint_task"]
    _require(joint.get("integrated") is True and joint["task_id"] == record.task_id == task_id
             and joint["joint_card_id"] == record.card_id and joint["joint_card_sha256"] == record.card_sha256
             and joint["joint_grant_id"] == record.grant_id and card_sha == state["integration_card_sha256"]
             and scope["acceptance_plan"] == approved["integration_acceptance_plan"] and scope["acceptance_plan"],
             "Integrated delivery or frozen plan differs from the approved joint card")
    return run, scope


def _review(joint):
    sealed = candidate_review.SealedCandidate(joint["task_id"], joint["integrated_task_sha256"],
                                              Path(joint["integrated_review_path"]), joint["integrated_review_sha256"])
    return sealed, candidate_review.verify_candidate(sealed)


def _test_results(tests):
    keys = ("test_id", "status", "exit_code", "stdout_sha256", "stderr_sha256")
    return [{k: t[k] for k in keys} | ({"changed_files": t["changed_files"]} if t.get("changed_files") else {})
            for t in tests]


def acceptance_failure(tests):
    """Name each failed test. Used by the accept command and by every later command on the ended task."""
    words = {"timed_out": "逾時", "error": "無法執行", "not_run": "沒有執行"}
    failed = [f"{t['test_id']} {words.get(t['status']) or '結束碼 ' + str(t['exit_code'])}"
              + (f"，改動了 {'、'.join(t['changed_files'])}" if t.get("changed_files") else "")
              for t in tests or () if t["status"] != "passed"]
    return ("獨立驗收沒有通過" + (f"（{'；'.join(failed)}）" if failed else "")
            + "，任務已結束")


def _require_acceptance_open(service, state, view, code):
    """A failed acceptance ends the task. Say so instead of reporting a missing verification."""
    if view and any(e["kind"] in ("discarded", "invalidated") and e["payload"]["reason"] == "verification_failed"
                    for e in service.history(view["delivery_id"])):
        raise LedgerError(code, acceptance_failure(state.get("acceptance_tests")))


def _verified_results(service, run_id, view):
    history = service.history(view["delivery_id"])
    verified = next(e["payload"] for e in reversed(history) if e["kind"] == "verified")
    return verified, _test_results(joint_report.project_tests(service.verified_tests(run_id, verified)))


def acceptance_output(manager, storage, task_id, tests):
    """Add local logs only to command output. Never copy them into a report or handoff."""
    run_id = _load(storage, task_id)["integration_run_id"]
    service = DeliveryService(manager)
    event = service.history(service.result(run_id)["delivery"]["delivery_id"])[-1]
    payload = event["payload"]
    root = manager._directory(run_id) / "verification"
    passed = event["kind"] == "verified"
    if passed:
        folder = root / payload["review_sha256"]
        evidence = service.verified_tests(run_id, payload)
    else:
        _require(payload.get("reason") == "verification_failed", "驗收紀錄已變動")
        digest = payload["observation_sha256"]
        evidence = safe_apply._document(root / digest, "failed.json", digest)["tests"]
    _require(len(evidence) == len(tests), "驗收測試清單已變動")
    rows = []
    for index, (test, original) in enumerate(zip(tests, evidence)):
        row = test.copy()
        _require(test["test_id"] == original["test_id"], "驗收測試已變動")
        for stream in ("stdout", "stderr"):
            path = folder / f"{index}.{stream}.log" if passed else Path(original[stream + "_path"])
            raw = dw._read(path.parent, path.name, 8 * 1024 * 1024, check_streams=True)
            _require(raw is not None and dw._hash(raw) == test[stream + "_sha256"], "驗收測試紀錄已變動")
            row[stream + "_path"] = str(path)
            row[stream + "_tail"] = raw[-4096:].decode("utf-8", "replace").splitlines()[-5:]
        rows.append(row)
    return rows


def accept(manager, storage, task_id):
    """Independent acceptance of the integrated candidate against the plan frozen at approval."""
    state = _load(storage, task_id)
    run_id = state.get("integration_run_id")
    _require(run_id, "Integrate first", 10)
    service = DeliveryService(manager)
    record = _record(manager, state)
    run, scope = _integrated_scope(service, state, record, task_id)
    view = service.result(run_id)["delivery"]
    _require_acceptance_open(service, state, view, 30)
    _require(view and view["accepted"] == "pending" and view["gate"] == "ready",
             "Delivery is not pending and gate-ready", 30)
    _require(_can_continue(record, timestamp(_now(manager)), verified=view["verified"]),
             "Joint approval expired or closed", 12)
    renew = None
    if view["verified"]:
        if timestamp(_now(manager)) < joint_expiry(view["verified_at"]):
            return _verified_results(service, run_id, view)[1]
        current, _, evidence = _current_evidence(service, state, record, task_id)
        _require(current["seq"] == view["seq"], "Joint verification changed", 30)
        renew = evidence["acceptance"]["verification_receipt_sha256"]
    tests = _verify(manager, storage, task_id, run_id, task_sha256=run["task_sha256"],
                    plan=scope["acceptance_plan"], renew_joint=renew)
    if tests is None:
        return _verified_results(service, run_id, view)[1]
    for key in ("report_sha256", "report_acceptance_sha256", "report_expires_at"):
        state.pop(key, None)
    state["acceptance_tests"] = _test_results(tests)
    state["accepted_at"] = timestamp(_now(manager))
    _save(storage, task_id, state)
    return state["acceptance_tests"]


def _default_summary(record, joint):
    def side(files):
        return {"goal": "修改 " + "、".join(files), "changes": ["修改 " + f for f in files], "self_tests": []}
    return {
        "goal": "共同開發任務 " + record.task_id,
        "controller": side(joint["controller"]["write_scope"]),
        "worker": side(joint["worker"]["write_scope"]),
        "risks": [], "objections": [],
        "unknowns": ["主控沒有獨立的執行紀錄，缺少完整用量與費用"],
    }


def _elapsed(start, end):
    try:
        first, last = datetime.fromisoformat(start), datetime.fromisoformat(end)
    except (TypeError, ValueError):
        return None
    if first.tzinfo is None or last.tzinfo is None or last < first:
        return None
    return (last - first).total_seconds()


def _measured_summary(manager, record, run, sealed, summary, *, shown=None):
    """shown is the Worker section of the current report. Its reminders are kept as published."""
    summary = joint_report.validate_summary(summary)
    worker = manager.ledger.get_run(record.worker_run_id)
    metrics = {"duration_seconds": _elapsed(worker["launched_at"], worker["finished_at"]),
               "total_tokens": None, "cost_usd": None}
    observed = {}
    if record.adapter in WRITE_PROFILES:
        # The reviewed worker archive, including this capture, was rehashed by verify_candidate.
        capture = json.loads(dw._read(sealed.path / "worker", "evidence/capture.json", check_streams=True))
        if "models_observed" in capture:
            published = dict(series=shown.get("model_info", {}).get("series")) if shown else {}
            observed["model_info"] = model_info(record.model, capture["models_observed"], record.adapter, **published)
        for key in ("total_tokens", "cost_usd"):
            metrics[key] = capture.get(key)
    # Both evidence files were rehashed by verify_candidate. The summary author cannot set or drop this label.
    result = json.loads(dw._read(sealed.path / "worker", "evidence/result.json", 8 * 1024 * 1024, check_streams=True))
    reported = report_of(result, for_report=True,
                         legacy=bool(shown) and "masking" not in shown.get("worker_report", {}))
    if shown:
        if "import_file_matches" in shown:
            observed["import_file_matches"] = shown["import_file_matches"]
    else:
        # The archived copy of the Worker delivery, whose hashes verify_candidate has just rechecked.
        receipt = json.loads(dw._read(sealed.path / "worker", "delivery.receipt.json", 32 * 1024 * 1024, check_streams=True))
        observed.update(import_echo.file_matches(
            manager.database, _scope(manager, record.card_id)["joint_task"],
            SimpleNamespace(path=sealed.path / "worker"), receipt))
    side = {key: value for key, value in summary["worker"].items()
            if key not in ("worker_report", "model_info", "import_file_matches")}
    return summary | {
        "controller": summary["controller"] | dict.fromkeys(metrics),
        "worker": side | observed | metrics | {"duration_basis": "launch_to_delivery"}
        | ({"worker_report": reported} if reported else {}),
        "integration": {"duration_seconds": _elapsed(run["launched_at"], run["finished_at"])},
        "duration_seconds": _elapsed(worker["launched_at"], run["finished_at"]),
        "total_tokens": None, "cost_usd": None,
    }


def _current_evidence(service, state, record, task_id, *, source=True):
    """Reconstruct the pins from live ledger entries and rechecked archives, independent of any report."""
    run_id = state.get("integration_run_id")
    _require(run_id, "Run accept first", 10)
    _, scope = _integrated_scope(service, state, record, task_id)
    view = service.result(run_id)["delivery"]
    _require_acceptance_open(service, state, view, 10)
    _require(view and view["verified"] and view["gate"] == "ready" and view["accepted"] == "pending",
             "Integrated delivery is not pending and verified", 10)
    _require(_can_continue(record, timestamp(_now(service.manager)), verified=True),
             "Joint approval closed or superseded", 12)
    view, delivery, receipt = service._observe(view["delivery_id"], source=source)
    history = service.history(view["delivery_id"])
    _require(history[-1]["seq"] == view["seq"] and history[-1]["kind"] == "verified",
             "Verification changed while loading the delivery")
    check = next(e["payload"] for e in reversed(history) if e["kind"] == "check_finished")
    service.journal._check_evidence(delivery, check)
    verified = history[-1]["payload"]
    tests = service.verified_tests(run_id, verified)
    sealed, evidence = _report_evidence(record, scope, view, receipt, check, verified, tests)
    return view, sealed, evidence


def _report_evidence(record, scope, view, receipt, check, verified, tests):
    """Read-only reconstruction shared with handoff, which already holds the ledger writer lock."""
    sealed, review = _review(scope["joint_task"])
    subject = joint_report.subject_from_review(review, candidate_sha256=sealed.receipt_sha256,
                                               task_sha256=record.task_sha256, source_sha256=record.baseline)
    subject_sha = joint_report.digest(subject)
    _require(verified["check_id"] == check["check_id"] == view["check_id"]
             and verified["actual_tree"] == receipt["candidate_tree"]
             and verified["actual_manifest_sha256"] == receipt["candidate_manifest_sha256"]
             == subject["candidate_manifest_sha256"]
             and receipt["candidate_modes_sha256"] == subject["candidate_modes_sha256"]
             and receipt["patch_sha256"] == subject["candidate_patch_sha256"],
             "Joint candidate and independent verification differ")
    plan = {t["test_id"]: joint_report.test_spec_sha256(t) for t in scope["acceptance_plan"]}
    _require(len(tests) == len(plan) and {t["test_id"]: joint_report.test_spec_sha256(t) for t in tests} == plan
             and all(t["exit_code"] == 0 for t in tests), "Verified tests differ from the frozen acceptance plan")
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
    acceptance = {
        "kind": "independent_acceptance",
        "frozen": True,
        "confirmed": True,
        "verified_at": verified["verified_at"],
        "expires_at": joint_expiry(verified["verified_at"]),
        "subject_sha256": subject_sha,
        "actual_manifest_sha256": subject["candidate_manifest_sha256"],
        "actual_modes_sha256": subject["candidate_modes_sha256"],
        "gate_sha256": joint_report.digest(gate),
        "plan_sha256": joint_report.digest(plan),
        "verification_receipt_sha256": verified["verification_receipt_sha256"],
        "tests": joint_report.project_tests(tests),
    }
    return sealed, dict(subject=subject, acceptance_plan=plan, gate=gate, acceptance=acceptance,
                        imports=scope["joint_task"].get("imports"))


def _evidence_pins(evidence):
    return dict(subject_sha256=joint_report.digest(evidence["subject"]),
                plan_sha256=joint_report.digest(evidence["acceptance_plan"]),
                gate_sha256=joint_report.digest(evidence["gate"]),
                acceptance_sha256=joint_report.digest(evidence["acceptance"]))


def report(manager, storage, task_id, *, summary=None):
    """Build the one report the user decides on and persist it next to the integrated Run."""
    state = _load(storage, task_id)
    record = _record(manager, state)
    service = DeliveryService(manager)
    view, sealed, evidence = _current_evidence(service, state, record, task_id, source=False)
    run_id = view["run_id"]
    run = manager.ledger.get_run(run_id)
    acceptance = evidence["acceptance"]
    now = timestamp(_now(manager))
    _require(now >= acceptance["verified_at"], CLOCK_ERROR, 10)
    _require(now < acceptance["expires_at"], "獨立驗收已過期，請先執行 mah joint accept 重新驗收", 10)
    pin = current_report(service.journal.latest_joint_report(run_id), acceptance["verification_receipt_sha256"])
    previous = _report(manager, state | dict(report_sha256=pin["report_sha256"])) if pin else None
    if summary is None:
        summary = (previous["receipt"]["summary"] if previous else
                   _default_summary(record, _scope(manager, record.card_id)["joint_task"]))
    def measure(shown=None):
        return joint_report.validate_summary(_measured_summary(manager, record, run, sealed, summary, shown=shown))

    if previous and previous["receipt"]["summary"] == measure(previous["receipt"]["summary"]["worker"]):
        receipt = previous["receipt"]
        _require(all(receipt[k] == pin[k] == v for k, v in _evidence_pins(evidence).items()),
                 "報告與目前驗收證據不符")
        built = previous
    else:
        service.journal._source_binding(service.journal._seal(view))
        built = joint_report.build_report(**evidence, summary=measure(), reported_at=now)
    joint_report.verify_report(built)
    folder = manager._directory(run_id) / "joint"
    folder.mkdir(parents=True, exist_ok=True)
    _publish(folder / f"{built['report_sha256']}.json", dw.canonical(built))
    service.journal.record_joint_report(view, built)
    state.update(acceptance_tests=_test_results(acceptance["tests"]), accepted_at=acceptance["verified_at"],
                 report_sha256=built["report_sha256"], report_acceptance_sha256=built["receipt"]["acceptance_sha256"],
                 report_expires_at=acceptance["expires_at"])
    _save(storage, task_id, state)
    return built


def _report(manager, state):
    folder = manager._directory(state["integration_run_id"]) / "joint"
    _require(valid_id(SHA256, state.get("report_sha256")), "Invalid joint report reference")
    document = json.loads(dw._read(folder, f"{state['report_sha256']}.json", 32 * 1024 * 1024, check_streams=True))
    joint_report.verify_report(document)
    _require(document["report_sha256"] == state["report_sha256"], "Stored report does not match", 20)
    return document


def report_output(manager, state, document):
    """Render local review aids outside the immutable report, including on takeover."""
    service = DeliveryService(manager)
    view = service.result(state["integration_run_id"])["delivery"]
    sealed = service.journal._seal(view)
    receipt = safe_apply._document(sealed.path, "delivery.receipt.json", sealed.receipt_sha256)
    patch = dw._read(sealed.path, "artifact.patch", DeliveryLimits().max_patch_bytes, check_streams=True)
    _require(patch and dw._hash(patch) == receipt["patch_sha256"]
             == document["receipt"]["subject"]["candidate_patch_sha256"], "修補檔與報告不符")
    return dict(report_sha256=document["report_sha256"], blockers=document["receipt"]["blockers"],
                text=document["text"], patch_path=str(sealed.path / "artifact.patch"),
                changes=[{k: item[k] for k in ("path", "added_lines", "deleted_lines")}
                         for item in receipt["changes"]],
                **_blocked_step(state["task_id"], document["receipt"]))


def _blocked_step(task_id, receipt):
    """What the Controller must do before the author can adopt this report. Empty when nothing blocks."""
    if not receipt["blockers"]:
        return {}
    return dict(next_instruction=(
        "目前不能採納：" + "、".join(receipt["blockers"]) + "。解決後在摘要檔把該則異議的 status 改成 resolved，"
        f"用 resolution 寫明怎麼解決，再執行 mah joint report --task-id {task_id} --summary-file <摘要檔> 。作者仍可拒絕"))


def _decision_file(storage, task_id, payload):
    path = _root(storage, task_id) / "decisions" / (payload["operation_id"] + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(dw.canonical(payload))
    return path


def _confirm_manual(service, state, approved_via, confirm, action, task_id, record, document, verification=None):
    from .delivery_ledger import JointConfirmation, TERMINAL_EVIDENCE
    from .ledger import DESKTOP_APPROVAL_EVIDENCE

    run, _ = _integrated_scope(service, state, record, task_id)
    _require(approved_via in ("codex_prompt", "manual_cli"), "未知的共同開發核准方式", 10)
    evidence = DESKTOP_APPROVAL_EVIDENCE
    if service.journal.joint_requires_manual(run["run_id"]) or approved_via == "manual_cli":
        approved_via = "manual_cli"
        _require(confirm is not None and confirm(action, task_id, record.repo, document) == TERMINAL_EVIDENCE,
                 "必須由使用者在互動終端確認", 10)
        evidence = TERMINAL_EVIDENCE
    return JointConfirmation(
        run["run_id"], "accept_and_apply" if action == "apply" else "reject", approved_via, evidence,
        document["report_sha256"] if document else None,
        document["receipt"]["acceptance_sha256"] if document else None, verification_sha256=verification,
    )


def _replay(service, state, task_id, action, ref, reason, sha):
    run_id = state["integration_run_id"]
    with closing(connect_read_only(service.manager.database)) as db:
        if not previous_decision(db, run_id, action, ref, reason, sha, conflict_code=20 if action == "reject" else 10):
            return None
    _integrated_scope(service, state, _record(service.manager, state), task_id)
    return service.result(run_id) if action == "reject" else safe_apply.status(service, run_id)


def apply(manager, storage, task_id, *, decision_ref, reason, approved_via="codex_prompt", report_sha256=None,
          confirm=None):
    """Record the user's one final 'accept and apply' and write the integrated candidate back."""
    state = _load(storage, task_id)
    service = DeliveryService(manager)
    if state.get("integration_run_id"):
        replay = _replay(service, state, task_id, "accept_and_apply", decision_ref, reason, report_sha256)
        if replay is not None:
            return replay
        view = service.result(state["integration_run_id"])["delivery"]
        if view and view["verified"]:
            _require(timestamp(_now(manager)) >= view["verified_at"], CLOCK_ERROR, 10)
    _require(state.get("report_sha256"), "Build the report first", 10)
    run_id = state["integration_run_id"]
    pin = service.journal.latest_joint_report(run_id)
    _require(pin and pin["report_sha256"] == state["report_sha256"] == report_sha256,
             "請用 --report-sha256 指定使用者已確認的最新報告", 10)
    report_doc = _report(manager, state)
    blocked = _blocked_step(task_id, report_doc["receipt"])
    _require(not blocked, blocked.get("next_instruction"), 10)
    record = _record(manager, state)
    consent = _confirm_manual(service, state, approved_via, confirm, "apply", task_id, record, report_doc)
    view, _, evidence = _current_evidence(service, state, record, task_id, source=False)
    service.journal.check_joint_source(service.journal._seal(view))
    acceptance = evidence["acceptance"]
    now = timestamp(_now(manager))
    reply = {
        "kind": "joint_final_decision", "actor": "user", "task_id": task_id,
        "decision": "accept_and_apply", "decision_ref": decision_ref, "decided_at": now,
        "report_sha256": report_sha256, "acceptance_sha256": pin["acceptance_sha256"],
    }
    pins = dict(task_id=record.task_id, report_sha256=pin["report_sha256"], **_evidence_pins(evidence))
    validated = joint_report.validate_decision(
        report_doc, reply, user_decision_sha256=joint_report.digest(reply), current=pins,
        prior_decisions=state.get("decisions", []), now=now,
    )
    _require(validated["can_apply"], "The report does not allow apply", 10)
    operation_id = "joint-apply-" + uuid4().hex[:16]
    service.decide(run_id, _decision_file(storage, task_id, {
        "operation_id": operation_id, "delivery_id": view["delivery_id"], "decision": "accept_and_apply",
        "reason": reason, "approved_via": consent.approved_via, "decision_ref": decision_ref,
        "verification_receipt_sha256": acceptance["verification_receipt_sha256"],
        "expires_at": acceptance["expires_at"],
        "report_sha256": validated["report_sha256"], "acceptance_sha256": validated["acceptance_sha256"],
    }), accepted=True, joint_confirmation=consent)
    state.setdefault("decisions", []).append(reply)
    _save(storage, task_id, state)
    return _apply_recorded(service, view, report_sha256=validated["report_sha256"])


def reject(manager, storage, task_id, *, decision_ref, reason, approved_via="codex_prompt", confirm=None,
           report_sha256=None, controller=None, lease=None):
    """Record the user's rejection. Nothing is written back."""
    state = _load(storage, task_id)
    run_id = state.get("integration_run_id")
    _require(run_id, "Nothing to reject: the task was not integrated", 10)
    service = DeliveryService(manager)
    view = service.result(run_id)["delivery"]
    _require(view is not None, "Integrated delivery not collected", 10)
    replay = _replay(service, state, task_id, "reject", decision_ref, reason, report_sha256)
    if replay is not None:
        return replay
    record = _record(manager, state)
    history = service.history(view["delivery_id"])
    _require(record.grant_status not in ("CLOSED", "SUPERSEDED") and not any(
        e["kind"] in ("discarded", "invalidated") and e["payload"]["reason"] == "verification_failed"
        for e in history), ENDED, 10)
    verified = next((e["payload"] for e in reversed(history) if e["kind"] == "verified"), None)
    verification = verified and verified["verification_receipt_sha256"]
    _require(not verified or timestamp(_now(manager)) >= verified["verified_at"], CLOCK_ERROR, 10)
    pin = current_report(service.journal.latest_joint_report(run_id), verification)
    message = "請用 --report-sha256 指定最新報告完整雜湊，再確認拒絕"
    if not pin and report_sha256 is not None:
        flags = f" --controller {controller} --lease {lease}" if lease else ""
        raise LedgerError(10, f"目前驗收沒有適用的報告，請省略雜湊。mah joint reject --task-id {task_id}{flags}"
                              " --decision-ref final:<決定代號> --reason <作者理由>")
    document = None
    if pin:
        _require(report_sha256 == pin["report_sha256"] == state.get("report_sha256"), message, 10)
        document = _report(manager, state)
        receipt = document["receipt"]
        _require(verified and all(pin[k] == receipt[k] for k in
                                  ("acceptance_sha256", "subject_sha256", "plan_sha256", "gate_sha256"))
                 and pin["acceptance_sha256"] == state.get("report_acceptance_sha256")
                 and pin["verification_receipt_sha256"] == verified["verification_receipt_sha256"]
                 == receipt["acceptance"]["verification_receipt_sha256"], message, 10)
    consent = _confirm_manual(service, state, approved_via, confirm, "reject", task_id, record, document, verification)
    service.decide(run_id, _decision_file(storage, task_id, {
        "operation_id": "joint-reject-" + uuid4().hex[:16], "delivery_id": view["delivery_id"],
        "decision": "reject", "reason": reason, "approved_via": consent.approved_via, "decision_ref": decision_ref,
        "verification_receipt_sha256": None,
    }), accepted=False, joint_confirmation=consent)
    return service.result(run_id)


def _apply_recorded(service, view, *, report_sha256=None, recovery_sha256=None):
    """Only the final ledger decision and its pinned report may authorize a write."""
    run_id = view["run_id"]
    decision = service.history(view["delivery_id"])[-1]
    payload = decision["payload"]
    pin = service.journal.latest_joint_report(run_id)
    _require(decision["kind"] == "decision" and decision["actor"] == "user"
             and payload["decision"] == "accept_and_apply" and payload["receipt_sha256"] == view["receipt_sha256"]
             and (recovery_sha256 is not None or payload["report_sha256"] == report_sha256)
             and pin and all(pin[k] == payload.get(k) for k in (
                 "report_sha256", "acceptance_sha256", "verification_receipt_sha256")),
             "決定與帳本最新報告不符，請重新出卡")
    approval = safe_apply.ApplyDecision(
        action=payload["decision"], delivery_id=view["delivery_id"], receipt_sha256=view["receipt_sha256"],
        verification_receipt_sha256=payload["verification_receipt_sha256"],
        decision_sha256=payload["decision_sha256"], report_sha256=payload["report_sha256"],
        acceptance_sha256=payload["acceptance_sha256"],
    )
    if recovery_sha256 is not None:
        return safe_apply.apply_accepted(service, run_id, approval=approval, recovery_sha256=recovery_sha256)
    return safe_apply.apply_accepted(service, run_id, approval=approval)


def _recover_unstarted(service, run_id, recovery_sha256):
    """Use the Run checked under the task lock, never the cached report or decision."""
    view = service.result(run_id)["delivery"]
    if view["validity"] != "valid":
        return safe_apply.recover(service, run_id, recovery_sha256=recovery_sha256)
    return _apply_recorded(service, view, recovery_sha256=recovery_sha256)


def recover(manager, task_id, storage):
    """Service callers without a lease can recover only tasks with no handoff history."""
    from .joint_handoff import recover as recover_task

    return recover_task(manager, storage, task_id, allow_terminal=True)
