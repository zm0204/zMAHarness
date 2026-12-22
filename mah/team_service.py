"""Command services for a controller and two Workers under one team approval.

The card, its derived grants and their Runs are the recovery journal. A caller
identifies a dispatch by (task, participant, round), never by 'next available'.
Only RESERVED and PREPARED can be launched. After the claim, retries can
observe or collect evidence but must never run the Worker a second time.
"""
from contextlib import closing
from dataclasses import asdict
from datetime import datetime
import json
from pathlib import Path
from uuid import uuid4

from . import candidate_review, collaboration, delegate_workspace as dw, delivery_artifact, delivery_ledger
from . import joint_service, run_manager, shared_discussion, team_discussion, team_handoff, team_plan, team_posts, team_stage
from .db import connect_read_only, transaction
from .delegate_card import delegate_card_text
from .delegate_prepare import check_t5_cooldown, check_write_version, claude_write_adapter
from .delivery_service import DeliveryService
from .handoff_packet import identifier
from .joint_handoff import _writer
from .ledger import (DELEGATE_TEMPLATE, IDENTIFIER, LedgerError, _approved_scope, digest, dump,
                     path_identity, timestamp, valid_id)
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


def _find(manager, task_id, controller_id, *, lease=None, read=False):
    """Resolve case aliases and reject foreign joint tasks before touching storage."""
    with closing(connect_read_only(manager.database)) as db:
        db.execute("BEGIN")
        head, packet, origin = team_handoff.identity(db, task_id, controller_id, lease, read=read)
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
            _require(found is None and row["card_id"] == card["card_id"] == _card_id(task_id, origin)
                     and digest(row["content_json"]) == row["content_sha256"],
                     "團隊卡或主控代號不符，請核對原始提案")
            grant = db.execute("SELECT grant_id FROM grants WHERE card_id=?", (row["card_id"],)).fetchone()
            if grant:
                found = team_plan._parent(db, grant[0])
            else:
                _require(row["status"] != "APPROVED", "團隊卡缺少授權紀錄，請檢查帳本")
                found = dict(card=card, card_id=row["card_id"], team=team, sha=row["content_sha256"], grant_id=None)
            found.update(card_status=row["status"], origin=origin, head=head, packet=packet)
        if head:
            _require(found and found["grant_id"] and found["sha"] == packet["card_sha256"]
                     and team_handoff.grant_digest(found) == packet["grant_sha256"],
                     "交接紀錄與原團隊卡或授權不符，請檢查帳本")
            _check_controller(db, task_id, origin)
        return found


def _parent(manager, task_id, controller_id, *, lease=None, action=None):
    parent = _find(manager, task_id, controller_id, lease=lease)
    _require(parent and parent["grant_id"], "請先用 mah team prepare 建立團隊卡，再由作者核准")
    _controller(manager.ledger, parent, controller_id)
    if parent["head"] and action != "handoff":
        team_handoff.guard(manager, parent, action)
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
            delivery_id = db.execute("SELECT delivery_id FROM deliveries WHERE run_id=?",
                                     (run["run_id"],)).fetchone() if run else None
            gate = delivery_ledger.project(delivery_ledger._events(db, delivery_id[0]))["gate"] if delivery_id else None
            children.append(dict(card=card, gate=gate, card_sha256=scope["card_sha256"], grant_id=grant["grant_id"],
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
            ttl_minutes, config, lease=None):
    with _writer(manager, task_id):
        ledger = manager.ledger
        _validate_controller(task_id, controller_id)
        _require(1 <= ttl_minutes <= ledger.limits.ttl_minutes, "請核對有效期間", 2)
        existing = _find(manager, task_id, controller_id, lease=lease)
        _require(not existing or not existing["head"], "已交接的任務只能接續原卡，請用 mah team takeover")
        root = _root(manager, task_id)
        repo = dw._directory(repo)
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
        _discussion_init(ledger, task_id, existing["sha"], controller_id)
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


def status(manager, task_id, controller_id, *, lease=None):
    parent = _find(manager, task_id, controller_id, lease=lease, read=True)
    _require(parent, "找不到團隊卡，請先執行 mah team prepare", 2)
    result = _proposal(manager, parent)
    discussion = _discussion_status(manager.ledger, parent)
    result["discussion"] = discussion
    if parent["head"]:
        discussion.update(controller_id=controller_id, handoff_epoch=parent["head"].handoff_epoch)
    if not parent["grant_id"]:
        return result
    state = team_plan.team_status(manager.ledger, parent["grant_id"])
    runs = []
    for child in _children(manager, parent):
        scope = child["card"]["delivery_scope"]
        joint, run = scope["joint_task"], child["run"]
        runs.append(dict(kind=joint["kind"], participant=joint.get("participant"), round=joint.get("round"),
                         run_id=scope["snapshot"]["run_id"], card_id=child["card"]["card_id"],
                         state=run["state"] if run else "unreserved", grant_status=child["grant_status"], gate=child["gate"],
                         reason=run["state_reason"] if run else None))
    for spec in parent["team"]["workers"]:
        worker = state["workers"][spec["participant"]]
        worker["depends"] = spec["depends"]
        worker["message"] = team_plan.REASONS.get(worker["reason"])
    next_step = _next(state, runs)
    if not state["stopped"] and not state["integration_run_id"]:
        if discussion["unprocessed"]:
            next_step = "mah team accept-worker --run-id " + discussion["unprocessed"][0]
        elif discussion["needs_review"]:
            next_step = ("檢查留言後執行 mah team accept-worker --run-id "
                         + discussion["needs_review"][0] + " --close-reason <理由>")
        elif discussion["open_disputes"]:
            issue = discussion["open_disputes"][0]
            action = "decide" if issue["status"] == "pending_user" else "post"
            next_step = f"請用 mah team {action} 處理 {issue['ref']}"
        if discussion["unprocessed"] or discussion["needs_review"] or discussion["open_disputes"]:
            state.update(can_integrate=False, integration_reason=state["integration_reason"] or "discussion")
        if discussion["unprocessed"]:
            for worker in state["workers"].values():
                if worker["can_dispatch"]:
                    worker.update(can_dispatch=False, reason="unprocessed", message=next_step)
    return result | state | dict(runs=runs, next_step=next_step)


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


def _run_fake(manager, child, task, edits, *, posts=None):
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
        scenario="success", summary="Offline team " + joint["kind"], posts_raw=posts)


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
    waiting = _discussion_status(ledger, parent)["unprocessed"]
    for child in _children(manager, parent):
        card = child["card"]
        joint = card["delivery_scope"]["joint_task"]
        if (joint.get("participant"), joint.get("round")) != (role, number):
            if joint["kind"] == "round" and not child["run"] and child["grant_status"] == "ACTIVE":
                raise LedgerError(10, f"請先接續 {joint['participant']} 第 {joint['round']} 輪的未使用卡片")
            continue
        if child["run"] and not child["run"]["dispatch_consumed"]:
            continue
        _require(joint["instructions"] == _round_instructions(instructions), "這一輪的指示已凍結，請使用原指示重跑")
        if child["run"] and child["run"]["state"] not in ("RESERVED", "PREPARED"):
            return child, None
        _require(child["grant_status"] == "ACTIVE", "這張輪次卡已失效，請核對團隊授權")
        _require(not waiting, "先用 mah team accept-worker 處理留言 " + "、".join(waiting))
        data = _restore_discussion(ledger, parent, joint)
        task = team_plan._round_bytes(team, spec, number, joint["inputs"], joint["instructions"], data)
        return child, task
    reason = state["reason"]
    if reason:
        raise LedgerError(12 if reason == "insufficient_time" else 10,
                          "、".join([role, *spec["depends"]]) + " " + team_plan.REASONS[reason])
    _require(number == state["used"] + 1, f"請指定 {role} 第 {state['used'] + 1} 輪", 2)
    _require(not waiting, "先用 mah team accept-worker 處理留言 " + "、".join(waiting))
    discussion = _round_discussion(ledger, parent, role, instructions)
    controller = _controller_snapshot(manager, parent["card"])
    writes = spec["write_scope"]
    snapshot = dw.prepare_snapshot(
        controller.repo, role + "-" + uuid4().hex, sorted(set(team_plan._all_paths(team)) - set(writes)),
        [dict(path=p, action="modify") for p in writes], worktree_root=controller.worktree_root,
        runs_root=manager.root, overlays=_overlays(manager, state["inputs"]))
    _require(dw.check_snapshot(snapshot).get("overlay_sources", []) == state["inputs"],
             "疊加來源與最新成果不符，請核對輪次")
    issued = team_plan.derive_round(ledger, parent["grant_id"], participant=role, snapshot=snapshot,
                                    inputs=state["inputs"], **discussion)
    child = next(c for c in _children(manager, parent) if c["grant_id"] == issued["grant_id"])
    return child, issued["task"]


def dispatch(manager, task_id, controller_id, *, worker, number, instructions, edits, config, posts=None, lease=None):
    with team_handoff.DispatchLock(manager, task_id, controller_id, lease) as lock:
        parent = _parent(manager, task_id, controller_id, lease=lease, action="dispatch")
        state = _state(manager, parent)["workers"][worker]
        spec = next(w for w in parent["team"]["workers"] if w["participant"] == worker)
        if spec["adapter"] == "fake":
            _require(posts is None or len(posts) <= 1024 * 1024, "請將離線留言輸入限制在 1 MiB 以內", 16)
            _require(isinstance(edits, dict) and all(path in spec["write_scope"] and isinstance(text, str)
                                                    for path, text in edits.items()),
                     "離線替身需要 --edits-file，內容為授權檔案到文字的對照表，未改檔請用 {}", 2)
        else:
            _require(edits is None and posts is None, "claude-print 不接受離線修改或留言", 2)
        # Release the publication lock before launching. A ruling can arrive while a Worker runs.
        with _board_writer(manager, task_id):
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
            launch = lock.launch
            if spec["adapter"] == "fake":
                _run_fake(launch, child, task, edits, posts=posts)
            else:
                adapter = claude_write_adapter(config, spec["model"], spec["effort"], manager=launch)
                launch.dispatch(adapter, grant_id=child["grant_id"], run_id=snapshot.run_id, repo_root=snapshot.repo,
                                template=DELEGATE_TEMPLATE, model=spec["model"], effort=spec["effort"], task=task,
                                workspace=snapshot.workspace, worktree_root=manager.database.parent / "team",
                                timeout_s=spec["timeout_seconds"])
        lock.resume()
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


def accept_worker(manager, task_id, controller_id, *, run_id, close_reason=None, lease=None):
    with _writer(manager, task_id):
        parent = _parent(manager, task_id, controller_id, lease=lease, action="accept-worker")
        _state(manager, parent)
        child = next((c for c in _children(manager, parent) if c["run"] and c["run"]["run_id"] == run_id
                      and c["card"]["delivery_scope"]["joint_task"]["kind"] == "round"), None)
        _require(child, "請從 mah team status 選擇本任務的 Worker Run")
        if close_reason is not None:
            posts = _close_review(manager.ledger, parent, controller_id, run_id, close_reason)
            return dict(run_id=run_id, posts=posts, next_step="mah team status")
        result = _collect(manager, run_id)
        no_change = _check_worker(manager, result)
        if not no_change and result["state"] != "SUCCEEDED":
            joint_service._verify(manager, _root(manager, task_id), task_id, run_id,
                                  task_sha256=child["card"]["task_sha256"], plan=[])
        posts = _process_posts(manager.ledger, parent, run_id, manager)
        return dict(run_id=run_id, no_change=no_change, accepted=True, posts=posts, next_step="mah team status")


def _board_writer(manager, task_id):
    return _writer(manager, "posts-" + digest(task_id)[:48])


def integrate(manager, task_id, controller_id, *, lease=None, confirmation=None):
    with _writer(manager, task_id), _board_writer(manager, task_id):
        parent = _parent(manager, task_id, controller_id, lease=lease, action="integrate")
        state = _state(manager, parent)
        discussion = _discussion_status(manager.ledger, parent)
        _require(not discussion["unprocessed"], "尚有留言未處理，請先執行 mah team accept-worker")
        _require(not discussion["needs_review"], "請檢查不合格留言並以 --close-reason 結案")
        _require(not discussion["open_disputes"], "尚有技術異議或需求歧義，請由主控裁決或記錄作者決定")
        team_handoff.confirm_integration(manager, parent, state, confirmation)
        return _integrate(manager, parent, state)


def post(manager, task_id, controller_id, *, request_id, body, decision=False, manual=False, confirm=None, lease=None):
    with team_handoff.publication_lock(manager, task_id, lease):
        parent = _parent(manager, task_id, controller_id, lease=lease, action="decide" if decision else "post")
        state = _state(manager, parent)
        _require(not state["integration_run_id"], "整合已開始，請查看整合 Run")
        if decision:
            _require(isinstance(body, dict) and request_id and body.get("approval_ref", request_id) == request_id,
                     "請提供作者這次決定的識別碼", 2)
            body = body | dict(approval_ref=request_id)
            if manual or parent["approved_via"] == "manual_cli":
                # Avoid a second confirmation if the first command committed before interruption.
                with closing(connect_read_only(manager.database)) as db:
                    existing = db.execute("""SELECT 1 FROM team_publications WHERE task_id=?
                                             AND actor='user' AND request_id=?""", (task_id, request_id)).fetchone()
                if not existing:
                    _require(confirm and confirm(task_id, parent["repo_root"], body) == "interactive_terminal_confirmation",
                             "需要作者在終端機確認決定")
        receipt = _publish(manager.ledger, parent, controller_id, body, request_id=request_id, decision=decision)
        return receipt | dict(next_step="mah team status")


# A Worker may have no publishable posts. In particular, a batch consisting only
# of late positions has no journal rows but must still have a durable receipt.
_DISCUSSION_STORAGE = (
    """CREATE TABLE IF NOT EXISTS team_controllers (
        task_id TEXT PRIMARY KEY NOT NULL REFERENCES team_discussions(task_id),
        controller_id TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS team_publications (
        task_id TEXT NOT NULL REFERENCES team_controllers(task_id), actor TEXT NOT NULL,
        request_id TEXT NOT NULL, request_sha256 TEXT NOT NULL, ref TEXT NOT NULL,
        PRIMARY KEY(task_id, actor, request_id))""",
    """CREATE TABLE IF NOT EXISTS team_post_receipts (
        run_id TEXT PRIMARY KEY NOT NULL REFERENCES runs(run_id),
        task_id TEXT NOT NULL REFERENCES team_controllers(task_id), result_json TEXT NOT NULL,
        processed_at TEXT NOT NULL, closed_reason TEXT, closed_at TEXT)""",
)


def _validate_controller(task_id, controller_id):
    shared_discussion.Discussion(task_id, "controller", team_plan.WORKERS)
    team_discussion.Source("controller", controller_id=controller_id, handoff_epoch=0).validate()


def _discussion_init(ledger, task_id, card_sha256, controller_id):
    _validate_controller(task_id, controller_id)
    with transaction(ledger.database) as db:
        team_discussion.TeamDiscussion(ledger.database, task_id, card_sha256, clock=ledger.clock).create(db=db)
        for statement in _DISCUSSION_STORAGE:
            db.execute(statement)
        db.execute("INSERT OR IGNORE INTO team_controllers VALUES (?,?)", (task_id, controller_id))
        _check_controller(db, task_id, controller_id)


def _check_controller(db, task_id, controller_id, parent=None):
    if parent:
        team_handoff.recheck(db, parent, controller_id)
        controller_id = parent["origin"]
    row = db.execute("SELECT controller_id FROM team_controllers WHERE task_id=?", (task_id,)).fetchone()
    if not row or row[0] != controller_id:
        raise LedgerError(10, "主控代號與團隊紀錄不符，請使用出卡時的代號")


def _controller(ledger, parent, controller_id):
    with closing(connect_read_only(ledger.database)) as db:
        db.execute("BEGIN")
        _check_controller(db, parent["team"]["task_id"], controller_id, parent)


def _board(ledger, parent, db=None):
    store = team_discussion.TeamDiscussion(ledger.database, parent["team"]["task_id"],
                                           parent["sha"], clock=ledger.clock)
    snapshot = store.load(db=db)
    if snapshot is None:
        raise LedgerError(10, "找不到討論紀錄，若出卡中斷請以原參數重跑 mah team prepare，否則請檢查帳本")
    return store, snapshot


def _round_instructions(instructions):
    return (
        f"結果可省略 posts，也可附最多 {team_posts.MAX_POSTS} 則公開留言。每則都要有 kind、parent"
        "（本輪討論可見的 ref）、summary（至多 512 字），可附 detail（至多 2048 字）。"
        "沒有可引用的 ref 就省略 posts。一般訊息用 message，可加 to 指定 controller、worker-1 或 "
        "worker-2，進度用 progress。技術異議用 technical，需求歧義用 ambiguity。"
        "對未決爭議表態用 position，parent 指向該爭議。不要附私人對話、推理過程或憑證。\n"
        + instructions
    )


def _render(board, participant, count, budget):
    try:
        return team_posts.render_discussion(board, participant, record_count=count, max_bytes=max(0, budget))
    except team_posts.SectionTooLarge as exc:
        raise LedgerError(16, f"{participant} 放不下必讀討論，請縮短指示或待發布內容") from exc


def _round_discussion(ledger, parent, participant, instructions):
    instructions = _round_instructions(instructions)
    budget = team_plan.discussion_budget(ledger, parent["grant_id"], participant=participant,
                                         instructions=instructions)
    _, snapshot = _board(ledger, parent)
    section = _render(snapshot.discussion, participant, snapshot.head.seq, budget)
    metadata = dict(record_count=section.record_count, max_bytes=budget, sha256=section.sha256)
    return dict(instructions=instructions, discussion=metadata, discussion_data=section.data)


def _restore_discussion(ledger, parent, joint):
    # New posts may follow card issuance. Reproduce only the authenticated prefix.
    metadata = team_plan._discussion(joint["discussion"])
    if not metadata:
        raise LedgerError(10, "輪次卡缺少討論紀錄，請檢查原卡")
    _, snapshot = _board(ledger, parent)
    count = metadata["record_count"]
    original = team_posts._at_dispatch(snapshot.discussion, count)
    section = _render(original, joint["participant"], count, metadata["max_bytes"])
    return team_plan._section(metadata, section.data)


def _check_publication_budget(team, board):
    # The other Worker can still be running or waiting on a dependency. Use
    # team_plan's longest header as in _check_headroom, plus room for the guide
    # and 1 KiB of controller instructions even after new overlays arrive.
    for worker in team["workers"]:
        roles = list(worker["depends"])
        if worker["max_rounds"] > 1:
            roles.append(worker["participant"])
        inputs = [dict(participant=p, round=1) for p in sorted(roles)]
        fixed = team_plan._round_bytes(team, worker, worker["max_rounds"], inputs, _round_instructions(""), b"")
        _render(board, worker["participant"], len(board.records), team["max_task_bytes"] - len(fixed) - 1024)


def _discussion_time(ledger, board):
    # Clamp a clock rollback exactly as the journal does before persisting.
    now = ledger.clock()
    return max(now, datetime.fromisoformat(board.records[-1].at)) if board.records else now


def _publish(ledger, parent, controller_id, body, *, request_id, decision=False):
    task = parent["team"]["task_id"]
    actor = "user" if decision else "controller"
    allowed = ("user_decision",) if decision else ("requirement", "constraint", "contract", "message", "ruling")
    if type(body) is not dict or body.get("kind") not in allowed:
        raise LedgerError(10, "發布權限不符，技術異議由主控裁決，需求歧義請用 team decide")
    if decision:
        if not request_id or request_id != body.get("approval_ref"):
            raise LedgerError(2, "請指定與作者這次決定相符的識別碼")
    elif not identifier(request_id):
        raise LedgerError(2, "請提供有效的發布識別碼")
    key = (task, actor, request_id)
    request_sha = digest(dump(body))
    with transaction(ledger.database) as db:
        _check_controller(db, task, controller_id, parent)
        store, snapshot = _board(ledger, parent, db)
        saved = db.execute("""SELECT request_sha256, ref FROM team_publications
                              WHERE task_id=? AND actor=? AND request_id=?""", key).fetchone()
        if saved:
            if saved[0] != request_sha:
                raise LedgerError(10, "發布識別碼已用於其他內容，請檢查原紀錄")
            return dict(request_id=request_id, ref=saved[1])
        board = snapshot.discussion
        try:
            preview = board.post(task, actor, _discussion_time(ledger, board), body)
        except shared_discussion.DiscussionError as exc:
            raise LedgerError(10, f"無法發布，請確認內容、裁決權與引用的發言（{exc}）") from exc
        if body["kind"] != "message":
            _check_publication_budget(parent["team"], preview)
        if decision:
            receipt = store.post_user_decision(body, expected=snapshot.head, db=db)
        else:
            epoch = parent["head"].handoff_epoch if parent["head"] else 0
            receipt = store.post_controller(controller_id, epoch, [body], expected=snapshot.head, db=db)
        ref, = receipt.refs
        db.execute("INSERT INTO team_publications VALUES (?,?,?,?,?)", (*key, request_sha, ref))
        return dict(request_id=request_id, ref=ref)


def _finished_rounds(db, parent):
    if not parent.get("grant_id"):
        return
    rows = db.execute("""SELECT r.*, d.delivery_id, c.content_json FROM runs r
                         JOIN grants g USING(grant_id) JOIN cards c USING(card_id)
                         LEFT JOIN deliveries d USING(run_id)
                         WHERE g.approval_evidence=? AND r.dispatch_consumed=1
                         AND r.state IN ('DELIVERED', 'SUCCEEDED', 'FAILED') ORDER BY r.rowid""",
                      ("derived:" + parent["grant_id"],))
    for row in rows:
        joint = json.loads(row["content_json"])["delivery_scope"]["joint_task"]
        if joint["kind"] == "round" and not team_plan._failed(db, row):
            yield row


def _saved_posts(db, task, run_id):
    saved = db.execute("SELECT result_json, closed_reason FROM team_post_receipts WHERE task_id=? AND run_id=?",
                       (task, run_id)).fetchone()
    if saved:
        result = json.loads(saved[0])
        if saved[1] is not None:
            result.update(status="closed", reason=saved[1])
        return result


def _discussion_status(ledger, parent):
    task = parent["team"]["task_id"]
    with closing(connect_read_only(ledger.database)) as db:
        db.execute("BEGIN")
        _, snapshot = _board(ledger, parent, db)
        controller_id = db.execute("SELECT controller_id FROM team_controllers WHERE task_id=?", (task,)).fetchone()
        if not controller_id:
            raise LedgerError(10, "主控紀錄遺失，請檢查帳本")
        processed, unprocessed = {}, []
        for row in _finished_rounds(db, parent):
            run = row["run_id"]
            saved = _saved_posts(db, task, run)
            if saved is None:
                unprocessed.append(run)
            else:
                processed[run] = saved
    board = snapshot.discussion
    messages = [row | board.detail(task, "controller", row["ref"]) for row in board.summaries(task, "controller")]
    return dict(controller_id=controller_id[0], messages=messages, processed=processed, unprocessed=unprocessed,
                needs_review=[run for run, result in processed.items() if result["status"] == "needs_review"],
                open_disputes=[m for m in messages if m.get("status") in ("pending_user", "pending_controller")])


def _process_posts(ledger, parent, run_id, manager):
    for attempt in range(2):
        try:
            with transaction(ledger.database) as db:
                return _record_posts(db, ledger, parent, run_id, manager)
        except team_discussion.StaleHead:
            if attempt:
                raise


def _record_posts(db, ledger, parent, run_id, manager):
    task = parent["team"]["task_id"]
    saved = _saved_posts(db, task, run_id)
    if saved is not None:
        return saved
    row = next((r for r in _finished_rounds(db, parent) if r["run_id"] == run_id), None)
    if not row or row["state"] == "DELIVERED":
        raise LedgerError(10, "只處理已驗收或正常未改檔的團隊輪次，請先查看 team status")
    grant = db.execute("SELECT * FROM grants WHERE grant_id=?", (row["grant_id"],)).fetchone()
    origin, card = team_plan.require_origin(db, grant)
    scope = card["delivery_scope"]
    joint = scope["joint_task"]
    if (origin["sha"] != parent["sha"] or scope["snapshot"]["run_id"] != run_id
            or row["task_sha256"] != card["task_sha256"] or not joint.get("discussion")):
        raise LedgerError(10, "留言與輪次卡不符，請核對原卡與執行紀錄")
    store, snapshot = _board(ledger, parent, db)
    output, issues = run_manager.read_round_output(manager, run_id, db=db)
    worker = joint["participant"]
    at = _discussion_time(ledger, snapshot.discussion)
    if issues:
        batch = team_posts.Batch(issues=issues)
    else:
        batch = team_posts.read_posts(snapshot.discussion, worker, at, output, **joint["discussion"])
    refs = []
    if batch.posts:
        receipt = store.post_worker(worker, run_id, batch.posts, expected=snapshot.head, db=db)
        refs = list(receipt.refs)
    result = dict(status=batch.status, refs=refs, issues=[asdict(n) for n in batch.issues],
                  late=[asdict(n) for n in batch.late])
    db.execute("INSERT INTO team_post_receipts(run_id,task_id,result_json,processed_at) VALUES (?,?,?,?)",
               (run_id, task, dump(result), timestamp(at)))
    return result


def _close_review(ledger, parent, controller_id, run_id, reason):
    task = parent["team"]["task_id"]
    reason = shared_discussion._text(reason, 2048)
    if not reason.replace("[REDACTED]", "").strip():
        raise LedgerError(2, "請附上可公開的結案理由")
    with transaction(ledger.database) as db:
        _check_controller(db, task, controller_id, parent)
        saved = _saved_posts(db, task, run_id)
        if saved and saved.get("reason") == reason:
            return saved
        if not saved or saved["status"] != "needs_review":
            raise LedgerError(10, "此輪沒有待檢查的留言，請查看 team status")
        db.execute("UPDATE team_post_receipts SET closed_reason=?, closed_at=? WHERE task_id=? AND run_id=?",
                   (reason, timestamp(ledger.clock()), task, run_id))
        return dict(saved, status="closed", reason=reason)


def _seal_integration(manager, parent, status, controller, archive):
    team = parent["team"]
    proofs = []
    for confirmation in status["confirmations"]:
        _, scope, snapshot, _ = DeliveryService(manager).context(confirmation["run_id"])
        joint = scope["joint_task"]
        if (joint["joint_grant_id"] != parent["grant_id"] or joint["participant"] != confirmation["participant"]
                or joint["round"] != confirmation["round"]
                or snapshot.receipt_sha256 != confirmation["snapshot_receipt_sha256"]):
            raise LedgerError(20, "未改檔輪次與帳本的確認紀錄不符，請核對該輪快照")
        proofs.append(team_stage.WorkerConfirmation(joint["participant"], joint["round"], snapshot))
    return team_stage.seal_team_candidate(
        controller, _overlays(manager, status["integration_inputs"]), confirmations=proofs,
        dependencies={w["participant"]: w["depends"] for w in team["workers"]},
        task_id=team["task_id"], task_sha256=digest(team["task"]), archive_root=archive,
    )


def _check_integration(sealed, team, inputs, confirmations):
    """Bind the detached three-way archive to the parent and its accepted Runs."""
    review = team_stage.verify_team_candidate(sealed)
    pins = [dict(participant=role, round=item["round"], run_id=item["run_id"],
                 receipt_sha256=item["receipt_sha256"]) for role, item in review["workers"].items()]
    if (review["task_id"] != team["task_id"] or review["task_sha256"] != digest(team["task"])
            or review["controller_source_sha256"] != team["baseline"]
            or review["controller_snapshot_sha256"] != team["controller"]["receipt_sha256"]
            or review["dependencies"] != {w["participant"]: w["depends"] for w in team["workers"]}
            or pins != inputs or review.get("confirmations", []) != confirmations):
        raise LedgerError(20, "整合封存不符團隊卡或輪次收據，請檢查封存及授權")
    return review


def _controller_unchanged(controller, review):
    # Live bytes are only a freshness check. Never copy them into the writer's edits.
    receipt, _, _ = dw._load(controller)
    manifest, modes = candidate_review._tree(controller.workspace, dw._limits(receipt["limits"]), receipt["modes"])
    return (dw._digest(manifest) == review["controller"]["manifest_sha256"]
            and modes == review["controller"]["modes"])


def _preflight(sealed, review, plan, work):
    logs = work / "logs"
    logs.mkdir(parents=True)
    manifest = candidate_review._document(sealed.path, "candidate.manifest.json")
    if dw._digest(manifest) != review["candidate"]["manifest_sha256"]:
        raise LedgerError(20, "候選清單已變動，請檢查封存")
    limits = dw._limits(candidate_review._document(sealed.path, "controller.snapshot.json")["limits"])
    delivery_artifact._copy(sealed.path / "candidate", work / "copy", manifest, review["candidate"]["modes"], limits)
    tests = joint_service._run_tests(work / "copy", plan, logs)
    failed = [t["test_id"] + " (" + t["status"] + ")" for t in tests if t["status"] != "passed"]
    if failed:
        raise LedgerError(30, f"候選預跑未通過 {'、'.join(failed)}，請依 {logs} 修正後重試整合")
    team_stage.verify_team_candidate(sealed)


def _integration_result(manager, run_id, review):
    result = _collect(manager, run_id)
    if result["gate"] != "ready" or not result["delivery"]:
        raise LedgerError(30, f"整合 {run_id} 未通過閘門，請查閱該 Run 的檢查結果")
    receipt = delivery_artifact.verify_delivery(DeliveryService(manager).journal._seal(result["delivery"]))
    if (receipt["candidate_manifest_sha256"] != review["candidate"]["manifest_sha256"]
            or receipt["candidate_modes"] != review["candidate"]["modes"]):
        raise LedgerError(30, "整合交付與三方封存不符，請停止驗收並檢查證據")
    return result | {"next_step": "整合已通過閘門，請交由主控驗收整合交付"}


def _integration_child(manager, parent, reserved):
    candidates = []
    for item in _children(manager, parent):
        if item["card"]["delivery_scope"]["joint_task"]["kind"] != "integration":
            continue
        if reserved:
            if item["run"] and item["run"]["run_id"] == reserved:
                candidates.append(item)
        elif not item["run"] and item["grant_status"] == "ACTIVE":
            candidates.append(item)
    if len(candidates) > 1 or (reserved and not candidates):
        raise LedgerError(20, "找不到唯一的整合授權，請核對團隊卡和 Run")
    return candidates[0] if candidates else None


def _integrate(manager, parent, status):
    """Resume the same integration. Only a stale, unlaunched grant may be retired."""
    if status["stopped"]:
        raise LedgerError(10, team_plan.REASONS[status["stop_reason"]])
    reserved = status["integration_run_id"]
    if not reserved and not status["can_integrate"]:
        raise LedgerError(10, team_plan.REASONS[status["integration_reason"]])
    team = parent["team"]
    inputs, confirmations = status["integration_inputs"], status["confirmations"]
    child = _integration_child(manager, parent, reserved)
    if child:
        scope = child["card"]["delivery_scope"]
        joint = scope["joint_task"]
        sealed = team_stage.SealedTeamCandidate(Path(joint["integrated_review_path"]),
                                                joint["integrated_review_sha256"])
        review = _check_integration(sealed, team, joint["inputs"], joint["confirmations"])
        if reserved:
            state = child["run"]["state"]
            if state in ("COLLECTING", "DELIVERED", "SUCCEEDED"):
                return _integration_result(manager, reserved, review)
            if state not in ("RESERVED", "PREPARED"):
                raise LedgerError(10, f"整合 {reserved} 狀態為 {state}，請查看執行紀錄，不可重派")

    root = _root(manager, team["task_id"])
    controller = _controller_snapshot(manager, parent["card"])
    if child and (joint["inputs"] != inputs or joint["confirmations"] != confirmations
                  or not _controller_unchanged(controller, review)):
        if reserved:
            # cancel rechecks RESERVED/PREPARED and refunds atomically. A claim
            # made in the meantime must stop us, never launch a second writer.
            manager.cancel(reserved)
            status = _state(manager, parent)
            if not status["can_integrate"]:
                raise LedgerError(10, team_plan.REASONS[status["integration_reason"]])
            inputs, confirmations = status["integration_inputs"], status["confirmations"]
        else:
            manager.ledger.close(child["grant_id"])
        child = None

    if not child:
        sealed = _seal_integration(manager, parent, status, controller, root / "reviews" / uuid4().hex)
        review = _check_integration(sealed, team, inputs, confirmations)
    team_handoff.check_seal(parent, review)
    writes = sorted(set(team_plan._all_paths(team)) - set(team["shared"]))
    edits = joint_service._changed(sealed.path / "candidate", sealed.path / "base", writes)
    changes = review["candidate"]["changes"]
    if ({p: digest(text) for p, text in edits.items()} != {p: c["after_sha256"] for p, c in changes.items()}
            or any(c["before_mode"] != c["after_mode"] for c in changes.values())):
        raise LedgerError(20, "離線整合只能寫入已封存的文字差異，請檢查檔案內容與權限")
    # Recheck even a recovered card before launch. A card pins the archive but
    # cannot by itself attest to a successful run of the frozen plan.
    _preflight(sealed, review, team["integration_acceptance_plan"], root / "preflight" / uuid4().hex)
    if not child:
        snapshot = dw.prepare_snapshot(
            controller.repo, "integrated-" + uuid4().hex, team["shared"],
            [{"path": p, "action": "modify"} for p in writes],
            worktree_root=root / "integration", runs_root=manager.root,
        )
        if not _controller_unchanged(controller, review):
            raise LedgerError(20, "預跑期間主控內容已變更，請重跑整合以重新封存及預跑")
        grant = team_plan.derive_integration(
            manager.ledger, parent["grant_id"], snapshot=snapshot,
            integrated_review_sha256=sealed.receipt_sha256, integrated_review_path=sealed.path,
            inputs=inputs, confirmations=confirmations,
        )
        child = _integration_child(manager, parent, None)
        if not child or child["grant_id"] != grant["grant_id"]:
            raise LedgerError(20, "整合授權已變動，請查看團隊狀態")
    else:
        snapshot = team_plan._binding(scope)
    receipt = dw.check_snapshot(snapshot)
    if (receipt["base_manifest_sha256"] != review["base_manifest_sha256"]
            or dw._digest(receipt["modes"]) != review["base_modes_sha256"] or receipt.get("overlay_sources")):
        raise LedgerError(20, "整合快照與封存基準不符，請核對快照收據")
    if not _controller_unchanged(controller, review):
        raise LedgerError(20, "主控內容已變更，請重跑整合以重新檢查封存")
    task = joint_service._integration_task(team["task_id"], sealed.receipt_sha256)
    _run_fake(manager, child, task, edits)
    return _integration_result(manager, snapshot.run_id, review)
