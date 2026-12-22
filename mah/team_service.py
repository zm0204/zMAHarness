"""Command services for a controller and two Workers under one team approval.

The card, its derived grants and their Runs are the recovery journal. A caller
identifies a dispatch by (task, participant, round), never by 'next available'.
Only RESERVED and PREPARED can be launched. After the claim, retries can
observe or collect evidence but must never run the Worker a second time.
"""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

from . import collaboration, delegate_workspace as dw, delivery_artifact, joint_service, team_plan
from .db import connect_read_only
from .delegate_card import delegate_card_text
from .delegate_prepare import check_t5_cooldown, check_write_version, claude_write_adapter
from .delivery_service import DeliveryService
from .joint_handoff import _writer
from .ledger import (DELEGATE_TEMPLATE, IDENTIFIER, LedgerError, _approved_scope, digest, dump,
                     path_identity, valid_id)
from .run_manager import check_write_task


def _require(condition, message, code=10):
    if not condition:
        raise LedgerError(code, message)


def _root(manager, task_id):
    _require(valid_id(IDENTIFIER, task_id), "請指定有效的團隊任務代號", 2)
    return dw._outside(manager.database.parent / "team" / ("task-" + task_id))


def _card_id(task_id, controller_id):
    # Even a crash immediately after propose_team must leave the controller bound.
    return "team-" + digest(dump([task_id, controller_id]))[:48]


def _find(manager, task_id, controller_id):
    """Resolve case aliases and reject foreign joint tasks before touching storage."""
    with closing(connect_read_only(manager.database)) as db:
        db.execute("BEGIN")
        found = None
        for row in db.execute("SELECT * FROM cards WHERE task_key=? COLLATE NOCASE", (task_id,)):
            card = json.loads(row["content_json"])
            team = (card.get("delivery_scope") or {}).get("joint_task")
            if not team:
                continue
            _require(team.get("version") == 2 and team["task_id"] == task_id == row["task_key"],
                     "任務代號已由其他任務使用，單一 Worker 任務請用 mah joint")
            if team.get("kind") != "team":
                continue
            _require(found is None and row["card_id"] == card["card_id"] == _card_id(task_id, controller_id)
                     and digest(row["content_json"]) == row["content_sha256"],
                     "團隊卡或主控代號不符，請核對原始提案")
            grant = db.execute("SELECT grant_id FROM grants WHERE card_id=?", (row["card_id"],)).fetchone()
            if grant:
                found = team_plan._parent(db, grant[0])
            else:
                _require(row["status"] != "APPROVED", "團隊卡缺少授權紀錄，請檢查帳本")
                found = dict(card=card, card_id=row["card_id"], team=team, sha=row["content_sha256"], grant_id=None)
            found["card_status"] = row["status"]
        return found


def _parent(manager, task_id, controller_id):
    parent = _find(manager, task_id, controller_id)
    _require(parent and parent["grant_id"], "請先用 mah team prepare 建立團隊卡，再由作者核准")
    return parent


def _children(manager, parent):
    children = []
    with closing(connect_read_only(manager.database)) as db:
        db.execute("BEGIN")
        for grant in db.execute("SELECT * FROM grants WHERE approval_evidence=? ORDER BY rowid",
                                ("derived:" + parent["grant_id"],)):
            scope, card = _approved_scope(db, grant)
            delivery = card["delivery_scope"]
            joint = delivery["joint_task"]
            _require(all(joint.get(k) == v for k, v in team_plan._origin_fields(parent).items()),
                     "衍生授權與原始團隊卡不符，請檢查帳本")
            run = db.execute("SELECT * FROM runs WHERE grant_id=?", (grant["grant_id"],)).fetchone()
            if run:
                _require(run["run_id"] == delivery["snapshot"]["run_id"]
                         and run["task_sha256"] == card["task_sha256"]
                         and run["workspace_path"] == card["workspace_path"]
                         and run["repo_root"] == card["repo_root"]
                         and run["workspace_kind"] == "disposable_worktree" and run["template"] == DELEGATE_TEMPLATE
                         and card["allowed_targets"] == [dict(adapter=run["adapter"], model=run["model_requested"],
                                                              effort_max=run["effort_requested"])],
                         "Run 與衍生卡不一致，請核對執行紀錄")
            children.append(dict(card=card, card_sha256=scope["card_sha256"], grant_id=grant["grant_id"],
                                 grant_status=grant["status"], run=dict(run) if run else None))
    return children


def _controller_snapshot(manager, card):
    team = card["delivery_scope"]["joint_task"]
    spec = team["controller"]
    root = _root(manager, team["task_id"])
    snapshot = dw.SnapshotBinding(Path(card["repo_root"]).resolve(), root / "work", manager.root,
                                  spec["run_id"], spec["receipt_sha256"])
    receipt = dw._load(snapshot)[0]
    _require(receipt["source_manifest_sha256"] == team["baseline"]
             and receipt["write_scope"] == dict.fromkeys(spec["write_scope"], "modify")
             and receipt["read_scope"] == sorted(set(team_plan._all_paths(team)) - set(spec["write_scope"])),
             "主控快照與原卡不一致，請核對封存與帳本")
    return snapshot


def _overlays(manager, inputs):
    return [dw.OverlaySource(pin["participant"], pin["round"], delivery_artifact.SealedDelivery(
        pin["run_id"], manager._directory(pin["run_id"]) / "delivery" / pin["run_id"], pin["receipt_sha256"]))
        for pin in inputs]


def _prepare_workers(manager, repo, task, workers, config, existing):
    _require(isinstance(workers, list) and len(workers) == 2, "請指定兩位 Worker", 2)
    specs = []
    limit = min(config.values["limits"]["max_task_bytes"], collaboration._MAX_TASK_BYTES)
    for item in workers:
        _require(isinstance(item, dict) and not {"profile", "cli_version"}.intersection(item),
                 "請用 adapter 指定 Worker，不可自行提供權限或版本", 2)
        spec = item.copy()
        if spec.get("adapter") == "claude-print":
            spec.setdefault("timeout_seconds", 180)
            spec["profile"] = "claude-write-v1"
            if existing:
                spec["cli_version"] = next((w.get("cli_version") for w in existing["team"]["workers"]
                                            if w["participant"] == spec["participant"]), None)
            else:
                check_t5_cooldown(config, now=manager.ledger.clock())
                adapter = claude_write_adapter(config, spec.get("model"), spec.get("effort"))
                limit = min(limit, adapter.max_task_bytes)
                check_write_task(task, limit)
                spec["cli_version"] = check_write_version(adapter, config, repo, manager.database.parent / "team",
                                                          manager.root)
        specs.append(team_plan._worker(spec, manager.ledger.limits))
    return sorted(specs, key=lambda spec: spec["participant"]), limit


def prepare(manager, repo, *, task_id, controller_id, task, controller_files, shared, workers, plan,
            ttl_minutes, config):
    with _writer(manager, task_id):
        ledger = manager.ledger
        _require(valid_id(IDENTIFIER, controller_id) and 1 <= ttl_minutes <= ledger.limits.ttl_minutes,
                 "請核對主控代號與有效期間", 2)
        root = _root(manager, task_id)
        repo = dw._directory(repo)
        existing = _find(manager, task_id, controller_id)
        specs, limit = _prepare_workers(manager, repo, task, workers, config, existing)
        if existing:
            card = existing["card"]
            team = existing["team"]
            requested = team_plan._team_card(card["card_id"], path_identity(repo), task_id, ttl_minutes,
                                             task, team["controller"] | dict(write_scope=controller_files),
                                             shared, specs, team["baseline"], plan, ledger.limits, limit)
            _require(dump(requested) == dump(card), "同一任務的提案內容不同，請核對原卡或改用新任務代號")
        else:
            joint_service.normalize_plan(plan)
            paths = [*controller_files, *shared, *(p for w in specs for p in w["write_scope"])]
            _require(len(dw._paths(paths)) == len(paths), "團隊檔案範圍重複，請重新分配", 2)
            snapshot = dw.prepare_snapshot(
                repo, "controller-" + uuid4().hex, sorted(set(paths) - set(controller_files)),
                [dict(path=p, action="modify") for p in controller_files],
                worktree_root=root / "work", runs_root=manager.root)
            team_plan.propose_team(ledger, controller=snapshot, task_id=task_id, task=task, workers=specs,
                                   integration_acceptance_plan=plan, shared=shared, ttl_minutes=ttl_minutes,
                                   card_id=_card_id(task_id, controller_id), max_task_bytes=limit)
            existing = _find(manager, task_id, controller_id)
        return _proposal(manager, existing)


def _proposal(manager, parent):
    card = parent["card"]
    next_step = "mah team status"
    if parent["card_status"] == "PROPOSED":
        next_step = f"mah grant approve {parent['card_id']} --sha {parent['sha']} --via <codex_prompt|manual_cli>"
    elif not parent["grant_id"]:
        next_step = "請改用新任務代號重新提案"
    return dict(task_id=card["task_key"], card_id=card["card_id"], card_sha256=parent["sha"],
                card_status=parent["card_status"], card_text=delegate_card_text(card),
                controller_workspace=str(_controller_snapshot(manager, card).workspace), next_step=next_step)


def _state(manager, parent):
    state = team_plan.team_status(manager.ledger, parent["grant_id"])
    if state["stopped"]:
        reason = state["stop_reason"]
        raise LedgerError(12 if reason in ("expired", "closed") else 10, team_plan.REASONS[reason])
    return state


def status(manager, task_id, controller_id):
    parent = _find(manager, task_id, controller_id)
    _require(parent, "找不到團隊卡，請先執行 mah team prepare", 2)
    result = _proposal(manager, parent)
    if not parent["grant_id"]:
        return result
    state = team_plan.team_status(manager.ledger, parent["grant_id"])
    runs = []
    for child in _children(manager, parent):
        scope = child["card"]["delivery_scope"]
        joint, run = scope["joint_task"], child["run"]
        runs.append(dict(kind=joint["kind"], participant=joint.get("participant"), round=joint.get("round"),
                         run_id=scope["snapshot"]["run_id"], card_id=child["card"]["card_id"],
                         state=run["state"] if run else "unreserved", grant_status=child["grant_status"],
                         reason=run["state_reason"] if run else None))
    for spec in parent["team"]["workers"]:
        worker = state["workers"][spec["participant"]]
        worker["depends"] = spec["depends"]
        worker["message"] = team_plan.REASONS.get(worker["reason"])
    return result | state | dict(runs=runs, next_step=_next(state, runs))


def _next(state, runs):
    if state["stopped"]:
        return team_plan.REASONS[state["stop_reason"]]
    for run in runs:
        if run["state"] in ("RUNNING", "LAUNCHING", "SUBMISSION_UNKNOWN"):
            return "僅可查看現有 Run，請勿重派"
        if run["state"] in ("RESERVED", "PREPARED", "COLLECTING", "unreserved") and run["grant_status"] != "CLOSED":
            return "請以原參數續跑 mah team " + ("integrate" if run["kind"] == "integration" else "dispatch")
    if state["integration_run_id"]:
        return "請查看整合 Run 與交付閘門結果"
    for run in runs:
        if run["state"] == "DELIVERED":
            return "mah team accept-worker --run-id " + run["run_id"]
    if state["can_integrate"]:
        return "mah team integrate"
    for role, worker in state["workers"].items():
        if worker["can_dispatch"] and (not worker["latest"] or worker["stale"]):
            return f"mah team dispatch --worker {role} --round {worker['used'] + 1}"
    return team_plan.REASONS[state["integration_reason"]]


def _run_fake(manager, child, task, edits):
    card = child["card"]
    scope, target = card["delivery_scope"], card["allowed_targets"][0]
    snapshot = team_plan._binding(scope)
    run_id = snapshot.run_id
    _require(target["adapter"] == "fake" and dw._hash(task) == card["task_sha256"],
             "離線派工與衍生卡不符，請檢查任務")
    dw.check_snapshot(snapshot)
    if child["run"] is None:
        manager.ledger.check_and_reserve(
            child["grant_id"], run_id, repo_root=snapshot.repo, template=DELEGATE_TEMPLATE, adapter="fake",
            model=target["model"], effort=target["effort_max"], workspace_kind="disposable_worktree",
            workspace_path=snapshot.workspace, task_sha256=card["task_sha256"], timeout_seconds=card["timeout_seconds"])
    run = dict(manager.ledger.get_run(run_id))
    authorization = delivery_artifact._authorization(run | dict(
        card_sha256=child["card_sha256"], permission_profile_sha256=dw._digest(scope["profile"]),
        delivery_limits=scope["limits"]), snapshot)
    metadata = dict(run_id=run_id, task_sha256=card["task_sha256"], cwd=str(snapshot.workspace),
                    workspace_path=str(snapshot.workspace), workspace_format=scope["workspace_format"],
                    template=DELEGATE_TEMPLATE, authorization_sha256=dw._digest(authorization),
                    snapshot_receipt_sha256=snapshot.receipt_sha256, timeout_s=card["timeout_seconds"],
                    synthetic=True)
    joint = scope["joint_task"]
    if joint["kind"] == "integration":
        metadata.update(integration=True, review_receipt_sha256=joint["integrated_review_sha256"])
    invocation = dw.canonical(metadata)
    manager.prepare(run_id, task)
    manager.claim_launch(run_id, invocation=invocation)
    collaboration._run_offline_writer(
        manager, run_id=run_id, workspace=snapshot.workspace, task_sha256=card["task_sha256"],
        timeout_seconds=card["timeout_seconds"], invocation_hash=dw._hash(invocation), edits=edits,
        scenario="success", summary="Offline team " + joint["kind"])


def _collect(manager, run_id):
    service = DeliveryService(manager)
    result = service.result(run_id)
    if result["state"] == "COLLECTING" and not result["delivery"]:
        result = service.collect(run_id)
    if result["delivery"] and result["gate"] == "pending":
        service.check(result["delivery"]["delivery_id"], resume=True)
        result = service.result(run_id)
    return result


def _round_card(manager, parent, spec, state, number, instructions):
    ledger, role, team = manager.ledger, spec["participant"], parent["team"]
    for child in _children(manager, parent):
        card = child["card"]
        joint = card["delivery_scope"]["joint_task"]
        if (joint.get("participant"), joint.get("round")) != (role, number):
            continue
        if child["run"] and not child["run"]["dispatch_consumed"]:
            continue
        _require(joint["instructions"] == instructions, "這一輪的指示已凍結，請使用原指示重跑")
        if child["run"] and child["run"]["state"] not in ("RESERVED", "PREPARED"):
            return child, None
        _require(child["grant_status"] == "ACTIVE", "這張輪次卡已失效，請核對團隊授權")
        task = team_plan._round_bytes(team, spec, number, joint["inputs"], joint["instructions"], b"")
        return child, task
    reason = state["reason"]
    if reason:
        raise LedgerError(12 if reason == "insufficient_time" else 10,
                          "、".join([role, *spec["depends"]]) + " " + team_plan.REASONS[reason])
    _require(number == state["used"] + 1, f"請指定 {role} 第 {state['used'] + 1} 輪", 2)
    controller = _controller_snapshot(manager, parent["card"])
    writes = spec["write_scope"]
    snapshot = dw.prepare_snapshot(
        controller.repo, role + "-" + uuid4().hex, sorted(set(team_plan._all_paths(team)) - set(writes)),
        [dict(path=p, action="modify") for p in writes], worktree_root=controller.worktree_root,
        runs_root=manager.root, overlays=_overlays(manager, state["inputs"]))
    _require(dw.check_snapshot(snapshot).get("overlay_sources", []) == state["inputs"],
             "疊加來源與最新成果不符，請核對輪次")
    issued = team_plan.derive_round(ledger, parent["grant_id"], participant=role, snapshot=snapshot,
                                    instructions=instructions, inputs=state["inputs"])
    child = next(c for c in _children(manager, parent) if c["grant_id"] == issued["grant_id"])
    return child, issued["task"]


def dispatch(manager, task_id, controller_id, *, worker, number, instructions, edits, config):
    with _writer(manager, task_id):
        parent = _parent(manager, task_id, controller_id)
        state = _state(manager, parent)["workers"][worker]
        spec = next(w for w in parent["team"]["workers"] if w["participant"] == worker)
        if spec["adapter"] == "fake":
            _require(isinstance(edits, dict) and all(path in spec["write_scope"] and isinstance(text, str)
                                                    for path, text in edits.items()),
                     "離線替身需要 --edits-file，內容為授權檔案到文字的對照表，未改檔請用 {}", 2)
        else:
            _require(edits is None, "claude-print 不接受離線修改", 2)
        child, task = _round_card(manager, parent, spec, state, number, instructions)
        card = child["card"]
        scope = card["delivery_scope"]
        snapshot = team_plan._binding(scope)
        if task is not None:
            inputs = scope["joint_task"]["inputs"]
            _require(dw._hash(task) == card["task_sha256"] and snapshot.runs_root == manager.root
                     and inputs == state["inputs"] == dw.check_snapshot(snapshot).get("overlay_sources", []),
                     "任務或疊加來源與輪次卡不符，請檢查快照和目前已驗收的交付")
            for source in _overlays(manager, inputs):
                delivery_artifact.verify_delivery(source.delivery)
            if spec["adapter"] == "fake":
                _run_fake(manager, child, task, edits)
            else:
                adapter = claude_write_adapter(config, spec["model"], spec["effort"], manager=manager)
                manager.dispatch(adapter, grant_id=child["grant_id"], run_id=snapshot.run_id, repo_root=snapshot.repo,
                                 template=DELEGATE_TEMPLATE, model=spec["model"], effort=spec["effort"], task=task,
                                 workspace=snapshot.workspace, worktree_root=manager.database.parent / "team",
                                 timeout_s=spec["timeout_seconds"])
        result = _collect(manager, snapshot.run_id)
        _check_worker(manager, result)
        return dict(run_id=snapshot.run_id, state=result["state"], reason=result["state_reason"],
                    gate=result["gate"], worker=worker, round=number,
                    next_step="mah team accept-worker --run-id " + snapshot.run_id)


def _check_worker(manager, result):
    run_id = result["run_id"]
    no_change = result["state"] == "FAILED" and result["state_reason"] == "no_change"
    _require(no_change or (result["state"] in ("DELIVERED", "SUCCEEDED") and result["gate"] == "ready"),
             f"Run {run_id} {result['state']} {result['state_reason']}，請查看執行紀錄，不可重派", 30)
    sealed = receipt = None
    if not no_change:
        view, sealed, receipt = DeliveryService(manager)._observe(result["delivery"]["delivery_id"])
        _require(view["validity"] == "valid" and view["accepted"] != "rejected", "交付已失效，請核對封存", 30)
    observed = result | dict(completion_evidence=manager._completion(result)[0])
    _, error = collaboration._read_worker_result(manager, observed, worker_sealed=sealed,
                                                 delivery_receipt=receipt, has_delivery=not no_change)
    _require(not error, error, 30)
    return no_change


def accept_worker(manager, task_id, controller_id, *, run_id):
    with _writer(manager, task_id):
        parent = _parent(manager, task_id, controller_id)
        _state(manager, parent)
        child = next((c for c in _children(manager, parent) if c["run"] and c["run"]["run_id"] == run_id
                      and c["card"]["delivery_scope"]["joint_task"]["kind"] == "round"), None)
        _require(child, "請從 mah team status 選擇本任務的 Worker Run")
        result = _collect(manager, run_id)
        no_change = _check_worker(manager, result)
        if not no_change and result["state"] != "SUCCEEDED":
            joint_service._verify(manager, _root(manager, task_id), task_id, run_id,
                                  task_sha256=child["card"]["task_sha256"], plan=[])
        return dict(run_id=run_id, no_change=no_change, accepted=True, next_step="mah team status")
