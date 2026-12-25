"""Command services for a controller and two Workers under one team approval.

The card, its derived grants and their Runs are the recovery journal. A caller
identifies a dispatch by (task, participant, round), never by 'next available'.
Only RESERVED and PREPARED can be launched. After the claim, retries can
observe or collect evidence but must never run the Worker a second time.
"""
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import datetime
import json
from pathlib import Path
from subprocess import TimeoutExpired
from time import monotonic
from uuid import uuid4

from . import candidate_review, collaboration, delegate_workspace as dw, delivery_artifact, delivery_ledger
from . import import_context, joint_report, joint_service, run_manager, safe_apply, shared_discussion, team_delivery
from . import settle as settle_view
from . import isolated_staging, task_archive, team_dev_tests, team_discussion, team_handoff, team_plan, team_posts, team_stage
from . import import_echo, proposal, retention_files, worker_result
from .adapters.registry import PROPOSAL_PROFILE, WRITE_PROFILES
from .db import transaction
from .delegate_card import delegate_card_view
from .delegate_prepare import check_t5_cooldown, check_write_version, write_adapter
from .delivery_service import DeliveryService
from .handoff_packet import identifier
from .joint_handoff import _lease
from .ledger import (DELEGATE_TEMPLATE, IDENTIFIER, LedgerError, _approved_scope, digest, dump,
                     path_identity, timestamp, valid_id)
from .ledger_reader import connect_read_only
from .preflight import require_unsandboxed_dispatch
from .proposal import check_card as check_prompt_size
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


@contextmanager
def _snapshot(database, db=None):
    if db is not None:
        yield db
        return
    with closing(connect_read_only(database)) as reader:
        reader.execute("BEGIN")
        yield reader


def _find(manager, task_id, controller_id, *, lease=None, read=False, db=None):
    """Resolve case aliases and reject foreign joint tasks before touching storage."""
    with _snapshot(manager.database, db) as db:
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
        if not read:
            task_archive.block(task_archive.lookup(db, task_id))
        return found


def _parent(manager, task_id, controller_id, *, lease=None, action=None, decision=None):
    parent = _find(manager, task_id, controller_id, lease=lease)
    _require(parent and parent["grant_id"], "請先用 mah team prepare 建立團隊卡，再由作者核准")
    _controller(manager.ledger, parent, controller_id)
    if parent["head"] and action != "handoff":
        team_handoff.guard(manager, parent, action, decision)
    return parent


def _children(manager, parent, *, db=None):
    children = []
    with _snapshot(manager.database, db) as db:
        for grant in db.execute("SELECT * FROM grants WHERE approval_evidence=? ORDER BY rowid",
                                ("derived:" + parent["grant_id"],)):
            scope, card = _approved_scope(db, grant)
            delivery = card["delivery_scope"]
            joint = delivery["joint_task"]
            _require(all(joint.get(k) == v for k, v in team_plan._origin_fields(parent, joint["kind"]).items()),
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
    _require(isinstance(workers, list) and len(workers) == 2, "--workers-file 應為含兩位 Worker 的陣列", 2)
    specs = []
    limit = min(config.values["limits"]["max_task_bytes"], collaboration._MAX_TASK_BYTES)
    allowed = (team_plan.DEFAULT_WORKER.keys() - {"profile"}) | {"participant", "write_scope", "depends", "dev_tests"}
    for index, item in enumerate(workers):
        field = f"workers[{index}]"
        _require(isinstance(item, dict), f"{field} 應為含 participant、write_scope 的物件", 2)
        extra = item.keys() - allowed
        _require(not extra, f"{field} 未知欄位 {sorted(extra)}，可用欄位為 {sorted(allowed)}", 2)
        _require(item.get("participant") in team_plan.WORKERS, f"{field}.participant 應為 worker-1 或 worker-2", 2)
        _require(isinstance(item.get("write_scope"), list) and item["write_scope"]
                 and all(isinstance(p, str) for p in item["write_scope"]),
                 f"{field}.write_scope 應為非空的相對檔名陣列", 2)
        spec = item.copy()
        name = spec.get("adapter")
        if isinstance(name, str) and name in WRITE_PROFILES:
            spec.setdefault("timeout_seconds", 180)
            spec["profile"] = WRITE_PROFILES[name]
            if existing:
                spec["cli_version"] = next((w.get("cli_version") for w in existing["team"]["workers"]
                                            if w["participant"] == spec["participant"]), None)
            else:
                check_t5_cooldown(config, now=manager.ledger.clock(), adapter=name)
                adapter = write_adapter(name, config, spec.get("model"), spec.get("effort"))
                limit = min(limit, adapter.max_task_bytes)
                check_write_task(task, limit)
                require_unsandboxed_dispatch(manager.database.parent)
                spec["cli_version"] = check_write_version(adapter, config, repo, manager.database.parent / "team",
                                                          manager.root)
        try:
            specs.append(team_plan._worker(spec, manager.ledger.limits))
        except LedgerError as exc:
            raise LedgerError(exc.code, f"{field} 請檢查 write_scope、depends、max_rounds、timeout_seconds、"
                                        f"adapter、model、effort。{exc}") from exc
    return sorted(specs, key=lambda spec: spec["participant"]), limit


def prepare(manager, repo, *, task_id, controller_id, task, controller_files, shared, workers, plan,
            ttl_minutes, config, lease=None, import_refs=None, acceptance_only=()):
    with team_handoff.command_lock(manager, task_id, "出卡"):
        ledger = manager.ledger
        _validate_controller(task_id, controller_id)
        _require(1 <= ttl_minutes <= ledger.limits.ttl_minutes, "請核對有效期間", 2)
        existing = _find(manager, task_id, controller_id, lease=lease)
        _require(not existing or not existing["head"], "已交接的任務只能接續原卡，請用 mah team takeover")
        root = _root(manager, task_id)
        repo = dw._directory(repo)
        _require(isinstance(plan, list) and plan, "--plan-file 應為至少一項測試的陣列", 2)
        for i, test in enumerate(plan):
            try:
                joint_service.normalize_plan([test])
            except LedgerError as exc:
                raise LedgerError(exc.code, f"plan[{i}] 須含 test_id 和 argv，可選 cwd_relative。{exc}") from exc
        joint_service.normalize_plan(plan)
        imports = import_context.prepare(ledger, import_refs)
        specs, limit = _prepare_workers(manager, repo, task, workers, config, existing)
        if existing:
            card = existing["card"]
            team = existing["team"]
            requested = team_plan._team_card(card["card_id"], path_identity(repo), task_id, ttl_minutes,
                                             task, team["controller"] | dict(write_scope=controller_files),
                                             shared, specs, team["baseline"], plan, ledger.limits, limit,
                                             legacy="parallel_rounds" not in team, imports=imports,
                                             acceptance_only=acceptance_only, notices=team.get("notices", ()))
            _require(dump(requested) == dump(card), "同一任務的提案內容不同，請核對原卡或改用新任務代號")
        else:
            paths = [*controller_files, *shared, *acceptance_only, *(p for w in specs for p in w["write_scope"])]
            delivery_artifact.check_state_path(manager.database.parent, paths, team=task_id)
            _require(len(dw._paths(paths)) == len(paths), "團隊檔案範圍重複，請重新分配", 2)
            for spec in specs:
                if spec["profile"] == PROPOSAL_PROFILE:
                    # A round task may use the whole byte limit, so the first round always fits.
                    check_prompt_size(repo, sorted(set(paths) - set(acceptance_only)), spec["write_scope"], limit, who=spec["participant"])
            snapshot = dw.prepare_snapshot(
                repo, "controller-" + uuid4().hex, sorted(set(paths) - set(controller_files)),
                [dict(path=p, action="modify") for p in controller_files],
                worktree_root=root / "work", runs_root=manager.root)
            team_plan.propose_team(ledger, controller=snapshot, task_id=task_id, task=task, workers=specs,
                                   integration_acceptance_plan=plan, shared=shared, ttl_minutes=ttl_minutes,
                                   card_id=_card_id(task_id, controller_id), max_task_bytes=limit,
                                   manager=manager, imports=imports, acceptance_only=acceptance_only)
            existing = _find(manager, task_id, controller_id)
        _discussion_init(ledger, task_id, existing["sha"], controller_id)
        proposal = _proposal(manager, existing)
        if existing["card_status"] == "PROPOSED":
            conflicts = team_plan.check_private(existing["team"], existing["card"]["repo_root"])
            if conflicts:
                proposal["warnings"] = proposal.get("warnings", []) + conflicts["warnings"]
        if existing["grant_id"]:
            proposal.update(progress(manager, task_id, controller_id))
        return proposal


def _source_warnings(card, team):
    """An earlier card has no notices of its own. Report what it lacks without changing its text."""
    from .acceptance_paths import check

    def read(path):
        try:
            return dw._read(Path(card["repo_root"]), path)
        except (OSError, ValueError):
            return None

    readonly = team_plan.read_only(team)
    try:
        found = check(team["integration_acceptance_plan"], set(team_plan._all_paths(team)) - set(readonly), readonly, read)
    except LedgerError as exc:
        return [str(exc)]
    return [notice for notice in found.get("notices", []) if notice not in team.get("notices", ())]


def _proposal(manager, parent, *, integrated=False):
    card = parent["card"]
    next_step = "mah team status"
    if parent["card_status"] == "PROPOSED":
        next_step = f"mah grant approve {parent['card_id']} --sha {parent['sha']} --via <codex_prompt|manual_cli>"
    elif not parent["grant_id"]:
        next_step = "請改用新任務代號重新提案"
    result = dict(task_id=card["task_key"], card_id=card["card_id"], card_sha256=parent["sha"],
                  card_status=parent["card_status"], next_step=next_step, **delegate_card_view(card, manager.database))
    if parent["card_status"] == "PROPOSED":
        warnings = _source_warnings(card, parent["team"])
        if warnings:
            result["warnings"] = warnings
    # A sealed integration or stopped team no longer needs the development copy.
    if not integrated:
        result["controller_workspace"] = str(_controller_snapshot(manager, card).workspace)
    return result


def _state(manager, parent):
    state = team_plan.team_status(manager.ledger, parent["grant_id"])
    if state["stopped"]:
        reason = state["stop_reason"]
        raise LedgerError(12 if reason in ("expired", "closed") else 10, team_plan.REASONS[reason])
    return state


def progress(manager, task_id, controller_id):
    """Return the same instructions for an action, its retry and a read-only query."""
    current = status(manager, task_id, controller_id)
    fields = ("stage", "next_step", "message", "grant_id", "report_sha256", "expires_at", "blockers",
              "stop_reason", "decision_steps", "unfinished_writeback", "next", "unchanged_controller_files")
    return {key: current[key] for key in fields if key in current}


def status(manager, task_id, controller_id, *, lease=None):
    with _snapshot(manager.database) as db:
        parent = _find(manager, task_id, controller_id, lease=lease, read=True, db=db)
        archived = task_archive.lookup(db, task_id)
        if archived and parent:
            return task_archive.display(archived, manager.database)
        return _status(manager, db, parent, controller_id, timestamp(manager.ledger.clock()))


def _status(manager, db, parent, controller_id, now):
    _require(parent, "找不到團隊卡，請先執行 mah team prepare", 2)
    discussion = _discussion_status(manager.ledger, parent, db=db)
    if parent["head"]:
        discussion.update(controller_id=controller_id, handoff_epoch=parent["head"].handoff_epoch)
    if not parent["grant_id"]:
        return _proposal(manager, parent) | dict(discussion=discussion)
    state = team_plan._project(db, parent, now)
    state.update(grant_id=parent["grant_id"], grant_expires_at=parent["expires_at"])
    runs = []
    for child in _children(manager, parent, db=db):
        scope = child["card"]["delivery_scope"]
        joint, run = scope["joint_task"], child["run"]
        row = dict(kind=joint["kind"], participant=joint.get("participant"), round=joint.get("round"),
                   run_id=scope["snapshot"]["run_id"], card_id=child["card"]["card_id"],
                   state=run["state"] if run else "unreserved", grant_status=child["grant_status"], gate=child["gate"],
                   reason=run["state_reason"] if run else None)
        if run:
            row.update(worker_result.annotate(manager.root / run["run_id"], run, datetime.fromisoformat(now)))
        runs.append(row)
    state.update(team_dev_tests.pending(db, parent, runs, _flags(state["task_id"], controller_id, parent["head"])))
    usage = worker_result.total_usage(row["usage"] for row in runs if "usage" in row)
    if usage:
        state["usage"] = usage
    for spec in parent["team"]["workers"]:
        worker = state["workers"][spec["participant"]]
        worker["depends"] = spec["depends"]
        worker["message"] = team_plan.REASONS.get(worker["reason"])
    if state["stopped"] and not state["integration_run_id"]:
        state.update(_stopped(manager, db, parent, controller_id, state, runs))
    else:
        state.update(_guidance(manager, parent, controller_id, state, runs, discussion, db=db, now=now))
    if discussion["open_disputes"]:
        state.setdefault("blockers", [m["ref"] for m in discussion["open_disputes"]])
    integrated = any(r["run_id"] == state["integration_run_id"] and r["gate"] for r in runs)
    return _approved_status(_proposal(manager, parent, integrated=integrated or state["stopped"]), state, runs, discussion)


def _released(manager, db, run):
    process = manager._last_event_detail(db, run, "RUNNING").get("process")
    return (isinstance(process, dict) and process.get("pid") == run["pid"]
            and manager._write_launch_detail(db, run, process).get("stage") == "release_pending")


def _stopped(manager, db, parent, controller_id, state, rows):
    flags = _flags(state["task_id"], controller_id, parent["head"])
    pending = []
    for row in sorted(rows, key=lambda r: r["state"] != "COLLECTING"):
        if row["kind"] != "round" or row["state"] not in ("RUNNING", "COLLECTING", "SUBMISSION_UNKNOWN"):
            continue
        rid = row["run_id"]
        run = manager._run(db, rid)
        if not _released(manager, db, run):
            continue
        pending.append(dict(run_id=rid, next_step=f"mah team accept-worker{flags} --run-id {rid}"))
    team_dev_tests.progress(db, parent["team"], state)
    if state["failed_runs"]:
        state["failures"] = _failures(manager, parent, state["failed_runs"], db)
    why = _stop_text(state)
    if not pending:
        if state["stop_reason"] == "failed":
            why += _close_hint(parent)
        # After a transfer every next_step is a command that can be run as printed.
        step = "mah team status" + flags if parent["head"] else why
        return dict(stage="stopped", next="inspect", next_step=step, message=why)
    return dict(stage="stopped", next="accept_worker", next_step=pending[0]["next_step"], closeout=pending,
                message=why + "。請等原 Run 結束再收尾，證據不足時保留待查，成果不會被整合。")


def _approved_status(proposal, state, runs, discussion):
    proposal.pop("card_text")
    proposal["show_card"] = "mah card show " + proposal["card_id"]
    processed = discussion["processed"]
    latest = {row["participant"]: row for row in runs if row["kind"] == "round" and row["run_id"] in processed}
    flagged = [row["run_id"] for row in latest.values() if processed[row["run_id"]].get("review_statement")]
    if state["stage"] == "stopped":
        return proposal | state | dict(runs=runs, discussion=discussion)
    if discussion["unprocessed"]:
        proposal["review_reminder"] = "請先收件並查看 Worker 自述的風險和未解問題。"
    if flagged:
        proposal["review_reminder"] = "繼續前請先看 Worker 自述的風險或未解問題，核對收件結果。" + "、".join(flagged)
    labelled = [f"{row['participant']} 第 {row['round']} 輪，{row['worker_report']['label']}"
                for row in latest.values() if "worker_report" in row]
    if labelled:
        proposal["review_reminder"] = "、".join(labelled) + "，請先核對缺少的部分。" + proposal.get("review_reminder", "")
    return proposal | state | dict(runs=runs, discussion=discussion)


def _flags(task_id, controller_id, head):
    flags = f" --task-id {task_id} --controller-id {controller_id}"
    return flags + (f" --lease {_lease(head)}" if head else "")


def _controller_pending(manager, parent, checkpoint=None):
    if checkpoint is None:
        # Use the same file and mode comparison as sealing, including mode-only edits.
        controller = _controller_snapshot(manager, parent["card"])
        receipt, _, base = dw._load(controller)
        manifest, modes = candidate_review._tree(controller.workspace, dw._limits(receipt["limits"]), receipt["modes"])
        paths = sorted(receipt["write_scope"])
        changed = any(manifest["files"].get(p) != base["files"][p] or modes.get(p) != receipt["modes"][p]
                      for p in paths)
    else:
        paths = sorted(checkpoint["controller_files"])
        changed = bool(checkpoint["controller_changes"])
    if not changed:
        return dict(unchanged_controller_files=paths, message="請先修改主控工作副本中的檔案：" + "、".join(paths))


def _guidance(manager, parent, controller_id, state, runs, discussion, *, db, now, checkpoint=None, review=None):
    """One command projection for status, takeover, and all command receipts."""
    head = parent["head"]
    flags = _flags(parent["team"]["task_id"], controller_id, head)
    if state["failed_runs"]:
        state["failures"] = _failures(manager, parent, state["failed_runs"], db)
    result = {}
    pending = team_dev_tests.progress(db, parent["team"], state)
    if pending and not state["stopped"] and not discussion["unprocessed"]:
        message = "隔離自測尚未完成。若收件已中斷，請用原 Run 接續。"
        if team_plan.parallel_rounds(parent["team"]):
            for spec in parent["team"]["workers"]:
                worker = state["workers"][spec["participant"]]
                if _recommend_round(worker):
                    message += "也可同時派工 " + _dispatch_step(flags, spec, worker)
        return dict(stage="developing", next="accept_worker",
                    next_step=f"mah team accept-worker{flags} --run-id {pending[0]}",
                    message=message)
    if state["integration_run_id"]:
        result = _delivery_progress(manager, parent, state, discussion, flags, db=db, now=now)
    if not result:
        result = _next(state, runs, discussion, parent["team"], flags, leased=bool(head))
    if state["stop_reason"] == "failed" and result["stage"] in ("stopped", "gate_blocked", "acceptance_failed"):
        # A command in next_step must stay runnable as printed.
        key = "message" if result["next_step"].startswith("mah ") else "next_step"
        result[key] += _close_hint(parent)
    if result["next_step"].startswith("mah team integrate ") and not state["integration_run_id"]:
        if head and checkpoint is None:
            with team_handoff._checked():
                checkpoint, review = team_handoff._checkpoint(manager, parent)
        pending = _controller_pending(manager, parent, checkpoint)
        if pending:
            state.update(can_integrate=False, integration_reason="controller_edit")
            return dict(stage="developing", next="controller_edit", next_step="mah team status" + flags, **pending)
        if any(post.get("review_statement") for post in discussion["processed"].values()):
            result["message"] = result.get("message", "") + "整合前請核對各輪 Worker 自述的風險或未解問題。"
    if not head:
        return result
    command = result["next_step"]
    if not command.startswith("mah team "):
        # At a stop or a terminal outcome the only safe command is a read.
        result.update(message=command, next_step="mah team status" + flags)
    action = result["next_step"].split()[2]
    if action == "integrate":
        if review is None:
            with team_handoff._checked():
                _, review = team_handoff._checkpoint(manager, parent)
        if review:
            result.update(next="review_controller_changes",
                          next_step=command + " --confirm-controller-sha256 <已檢閱的完整雜湊>",
                          message=result.get("message", "") + "請逐檔檢閱差異，確認後才可填入 controller_review_sha256 整合", **review)
            return result
    labels = {"status": "inspect", "accept-worker": "accept_worker", "decide": "await_user_decision",
              "post": "resolve_dispute", "recover": "recover_apply"}
    outcomes = {"awaiting_decision": "await_user_decision", "completed": "done", "write_expired": "expired_unapplied",
                "rolled_back": "writeback_stopped", "rejected": "rejected"}
    result.setdefault("next", outcomes.get(result["stage"], labels.get(action, action)))
    return result


def _failures(manager, parent, failed_runs, db):
    """Name the participant, the cause and the place to look for every Run that stopped the team."""
    rows = []
    for child in _children(manager, parent, db=db):
        run = child["run"]
        if not run or run["run_id"] not in failed_runs:
            continue
        joint = child["card"]["delivery_scope"]["joint_task"]
        view = worker_result.failure(manager.root / run["run_id"], run)
        if view is None:
            reason = "gate_blocked" if child["gate"] == "blocked" else run["state"].lower()
            view = dict(reason=reason, problems=[], next_step=f"mah audit {run['run_id']}", description={
                "gate_blocked": "交付沒有通過閘門，或已失效"}.get(reason, "執行狀態不明，或驗收沒有通過"))
        who = "整合" if joint["kind"] == "integration" else f"{joint['participant']} 第 {joint['round']} 輪"
        rows.append(view | dict(run_id=run["run_id"], participant=joint.get("participant"), round=joint.get("round"),
                                message=f"{who}：{worker_result.failure_text(view)}，請看 {view['next_step']}"))
    return rows


def _stop_text(state):
    text = team_plan.REASONS[state["stop_reason"]]
    if state["failed_runs"]:
        text += "。" + "；".join(item["message"] for item in state["failures"])
        text += "。需繼續時請作者換新任務代號重新出卡"
    return text


def _close_hint(parent):
    return f"。這份授權不會再使用，作者同意後可執行 mah grant close {parent['grant_id']} 關閉"


def _dispatch_step(flags, spec, worker):
    edits = " --edits-file <修改檔.json>" if spec["adapter"] == "fake" else ""
    return f"mah team dispatch{flags} --worker {spec['participant']} --round {worker['used'] + 1}{edits}"


def _recommend_round(worker):
    due = any(test["status"] != "deferred" for test in worker.get("dev_tests", ()))
    return worker["can_dispatch"] and (not due or worker["stale"] or worker.get("dev_test_reminder"))


def _next(state, runs, discussion, team, flags, *, leased):
    def step(text, stage="developing", **extra):
        return dict(stage=stage, next_step=text, **extra)

    if state["stopped"]:
        return step(_stop_text(state), "stopped")
    running = [r for r in runs if r["state"] in ("RUNNING", "LAUNCHING", "SUBMISSION_UNKNOWN")]
    parallel = team_plan.parallel_rounds(team)

    def observe():
        if leased:
            return step("mah team status" + flags, next="observe", message="等待原 Run，勿重派")
        return step("等待原 Run，勿重派。用 mah team status" + flags + " 查詢")

    if running and (not parallel or len(running) == 2):
        return observe()
    for run in runs:
        if run["state"] in ("RESERVED", "PREPARED", "COLLECTING", "unreserved") and run["grant_status"] != "CLOSED":
            reason = (state["integration_reason"] if run["kind"] == "integration"
                      else state["workers"][run["participant"]]["reason"])
            if run["state"] != "COLLECTING" and reason == "insufficient_time":
                return step(team_plan.REASONS[reason])
            if run["kind"] == "integration":
                return step("mah team integrate" + flags)
            if run["state"] == "COLLECTING" and (leased or parallel):
                return step(f"mah team accept-worker{flags} --run-id {run['run_id']}")
            if leased:
                spec = next(w for w in team["workers"] if w["participant"] == run["participant"])
                edits = " --edits-file <修改檔.json>" if spec["adapter"] == "fake" else ""
                return step(f"mah team dispatch{flags} --worker {run['participant']} --round {run['round']}{edits}",
                            message="請沿用原指示和輸入檔")
            return step(f"以原指示及輸入檔接續 mah team dispatch{flags} --worker {run['participant']} --round {run['round']}")
    pending = discussion["unprocessed"]
    review = discussion["needs_review"]
    issues = discussion["open_disputes"]
    if pending or review or issues:
        state.update(can_integrate=False, integration_reason=state["integration_reason"] or "discussion")
    if pending:
        action = f"mah team accept-worker{flags} --run-id {pending[0]}"
        owners = {r["participant"] for r in runs if r["run_id"] in pending}
        for role, worker in state["workers"].items():
            if worker["can_dispatch"] and (not parallel or role in owners):
                worker.update(can_dispatch=False, reason="unprocessed", message=action)
        return step(action)
    if running:
        for spec in team["workers"]:
            role = spec["participant"]
            worker = state["workers"][role]
            if _recommend_round(worker) and not worker.get("dev_test_reminder"):
                return step(_dispatch_step(flags, spec, worker))
    if review:
        command = f"mah team accept-worker{flags} --run-id {review[0]} --close-reason <公開理由>"
        return step(command, message="請先檢查留言") if leased else step("檢查留言後執行 " + command)
    if issues:
        issue = issues[0]
        if issue["status"] == "pending_user":
            prompt, action = "先詢問作者，再用 ", f"mah team decide{flags} --decision-ref <作者答覆代號>"
        else:
            prompt, action = "主控裁決用 ", f"mah team post{flags} --request-id <發言代號>"
        command = action + " --body-file <JSON檔>"
        message = f"{prompt}{command} 處理 {issue['ref']}"
        if issue["status"] == "pending_user" and any(w["can_dispatch"] for w in state["workers"].values()):
            message += "。等待答覆時，仍可派工給 can_dispatch 為真的 Worker，限不依賴答案的工作。"
        return step(command, message=message) if leased else step(message)
    for spec in team["workers"]:
        role = spec["participant"]
        worker = state["workers"][role]
        if worker.get("dev_test_reminder") and not worker["stale"]:
            if worker["can_dispatch"]:
                advice = "建議修正後再派 " + _dispatch_step(flags, spec, worker)
            elif worker["reason"] == "exhausted":
                advice = "輪數已用完，請主控決定是否整合。"
            else:
                continue
            return step("mah team status" + flags, message=f"請先查看 {role} 的自測結果。{advice}")
    if state["can_integrate"]:
        note = "整合前請先檢閱程式，自測不算驗收。" if any(
            t["status"] != "deferred" for w in state["workers"].values() for t in w.get("dev_tests", ())) else ""
        # Rounds are optional, so only the card can tell whether a planned part is still missing.
        unused = "、".join(f"{role} 還有 {worker['remaining']} 輪" for role, worker in state["workers"].items()
                          if worker["remaining"] > 0)
        if unused:
            note += unused + "沒用，卡上有分段工作請先確認。"
        return step("mah team integrate" + flags, **({"message": note} if note else {}))
    for spec in team["workers"]:
        role = spec["participant"]
        worker = state["workers"][role]
        if worker["can_dispatch"] and (not worker["latest"] or worker["stale"]):
            return step(_dispatch_step(flags, spec, worker))
    if running:
        return observe()
    if state["integration_reason"] in ("missing", "stale"):
        for role, worker in state["workers"].items():
            if (worker["stale"] or not worker["latest"]) and worker["reason"] in ("exhausted", "insufficient_time"):
                return step(f"{role} {team_plan.REASONS[worker['reason']]}。請作者重新出卡")
    return step(team_plan.REASONS[state["integration_reason"]])


def _failed_acceptance(events):
    return any(e["kind"] in ("discarded", "invalidated") and e["payload"]["reason"] == "verification_failed"
               for e in events)


def _source_warning(journal, row):
    try:
        journal._source_binding(journal._seal(row))
    except FileNotFoundError:
        return "找不到專案目錄或核對所需檔案，無法確認專案內容，不能採納。請檢查路徑或拒絕。"
    except delivery_ledger.SourceChanged as exc:
        detail = "變動檔案：" + "、".join(exc.changed_files) + "。" if exc.changed_files else ""
        return detail + "專案已變動，這份報告不能採納；可以拒絕，或把專案還原到出卡時的內容。"
    except LedgerError:
        return "無法核對專案檔案、HEAD 或 index，不能採納。可拒絕，或檢查 Git 狀態並還原出卡時的內容。"
    except (OSError, TimeoutExpired, ValueError, TypeError, KeyError):
        return "無法核對專案內容，不能採納。請檢查路徑、讀取權限與 Git 狀態，或拒絕。"
    return ""


def _delivery_progress(manager, parent, state, discussion, flags, *, db, now):
    """Decisions and interrupted writes outlive both the grant and the acceptance window."""
    run_id = state["integration_run_id"]
    row = db.execute("SELECT * FROM deliveries WHERE run_id=?", (run_id,)).fetchone()
    if not row:
        return {}  # Integration reserved or collection interrupted.
    events = delivery_ledger._events(db, row["delivery_id"])
    view = delivery_ledger.project(events)
    if view["accepted"] == "rejected":
        return dict(stage="rejected", next_step="作者已拒絕，未寫回。若要修改請換新任務代號重新出卡")
    if view["accepted"] == "accepted":
        write = safe_apply._status(db, run_id)
        _require(write, "已採納但缺少寫回紀錄，請保留帳本與備份並停止操作", 20)
        phase = write["phase"]
        if phase in safe_apply._PENDING:
            pending = dict(stage="write_pending", writeback=write, next_step="mah team recover" + flags)
            if write.get("conflicts"):
                pending["message"] = "撤回遇到衝突，請作者保留備份並核對下列項目後再復原。" + "、".join(write["conflicts"])
            open_question = settle_view.attach(pending, DeliveryService(manager), run_id, "mah team settle" + flags,
                                               parent["team"]["task_id"])
            if open_question:
                pending["message"] = settle_view.advice(open_question)
            return pending
        if phase == "applied":
            return dict(stage="completed", writeback=write, next_step="寫回完成。請作者檢查工作目錄，尚未自動提交")
        if phase == "aborted" and write.get("failure") == "acceptance_expired":
            return dict(stage="write_expired", writeback=write, next_step="首次寫入前已到期，未寫回。請作者重新出卡")
        if phase == settle_view.PHASE:
            return dict(stage="rolled_back", writeback=write, next_step=settle_view.ended(write))
        _require(phase in ("aborted", "rolled_back"), "寫回狀態不明，請保留帳本與備份並停止操作", 20)
        outcome = "寫回已撤回" if phase == "rolled_back" else "寫回已中止，未寫入"
        return dict(stage="rolled_back", writeback=write, next_step=f"{outcome}。請核對專案，需繼續時重新出卡")
    if state["stop_reason"] in ("closed", "superseded"):
        return {}
    if _failed_acceptance(events):
        return dict(stage="acceptance_failed", next_step="mah team accept" + flags,
                    message="獨立驗收未通過。此指令只顯示原測試紀錄，請告知作者並重新出卡")
    if view["gate"] == "pending":
        return {}
    if view["gate"] != "ready" or view["override_seq"] is not None:
        check = next((e["payload"]["result"] for e in reversed(events) if e["kind"] == "check_finished"), {})
        cause = check.get("category") or view["validity"]
        return dict(stage="gate_blocked", next_step=f"閘門阻擋（{cause}）。請查閱 mah audit {run_id}，告知作者後重新出卡")
    if state["stop_reason"] == "expired" and view["verified"]:
        # Only an integration verified under its original grant can be renewed.
        team_plan.verify_run(db, manager._run(db, run_id), events[0]["payload"], now, completed_integration=True)
        state.update(team_plan._project(db, parent, now, completed_integration=True))
    if state["stopped"]:
        if state["stop_reason"] == "expired" and not view["verified"] and view["validity"] == "valid":
            reason = "團隊授權已過期，無法首次驗收。請重新提案並核准，或由作者拒絕這份整合"
            reject = f"mah team reject{flags} --decision-ref final:<決定代號> --reason <作者理由>"
            return dict(stage="stopped", message=reason, next_step=reject if parent["head"] else f"{reason}。{reject}")
        return {}
    if not view["verified"]:
        return dict(stage="pending_acceptance", next_step="mah team accept" + flags)
    if now < view["verified_at"]:
        return dict(stage="clock_error", next_step=delivery_ledger.CLOCK_ERROR)
    expires = delivery_ledger.joint_expiry(view["verified_at"])
    if now >= expires:
        return dict(stage="acceptance_expired", expires_at=expires, next_step="mah team accept" + flags,
                    message=f"驗收已過期，重驗同一候選後用 mah team report{flags} 重出報告，請作者重新審閱")
    pin = delivery_ledger._latest_joint_report(db, run_id)
    if (not pin or pin["verification_receipt_sha256"] != events[-1]["payload"]["verification_receipt_sha256"]
            or pin["discussion_head"] != discussion["head"]):
        return dict(stage="pending_report", expires_at=expires, next_step="mah team report" + flags)
    sha = pin["report_sha256"]
    journal = DeliveryService(manager).journal
    document = team_delivery._document(journal, run_id, sha)
    if now < document["receipt"]["reported_at"]:
        return dict(stage="clock_error", next_step=delivery_ledger.CLOCK_ERROR)
    blockers = document["receipt"]["blockers"]
    warning = _source_warning(journal, row)
    args = f"{flags} --report-sha256 {sha} --decision-ref final:<決定代號> --reason <作者理由>"
    if warning:
        return dict(stage="awaiting_decision", report_sha256=sha, expires_at=expires, blockers=blockers,
                    next="stop_and_inspect", next_step="mah team status" + flags, message=warning,
                    decision_steps=dict(reject="mah team reject" + args))
    if parent["head"]:
        commands = dict(reject="mah team reject" + args)
        if not blockers:
            commands["apply"] = "mah team apply" + args
        return dict(stage="awaiting_decision", report_sha256=sha, expires_at=expires, blockers=blockers,
                    next_step="mah team report" + flags, decision_steps=commands,
                    message="請作者審閱原報告。只有作者明確決定後，才可填入該次決定代號和理由。")
    choices = ("仍有未解決項目，不能採納。" if blockers else f"作者明確採納並套用才執行 mah team apply{args}。")
    return dict(stage="awaiting_decision", report_sha256=sha, expires_at=expires, blockers=blockers,
                next_step=f"請作者審閱完整報告（可用 mah team report{flags} 取回）。{choices}若作者拒絕，執行 mah team reject{args}")


def _run_fake(manager, child, task, edits, *, posts=None):
    card = child["card"]
    scope, target = card["delivery_scope"], card["allowed_targets"][0]
    snapshot = team_plan._binding(scope)
    run_id = snapshot.run_id
    _require(target["adapter"] == "fake" and dw._hash(task) == card["task_sha256"],
             "離線派工與衍生卡不符，請檢查任務")
    dw.check_snapshot(snapshot)
    joint = scope["joint_task"]
    entries = []
    expanded = import_context.worker_task(manager.database, joint, task, entries=entries)
    # The offline stand-in echoes this exact JSON frame.
    if entries and posts:
        posts = import_echo.Excerpts(entries).frame(posts)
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
    if joint["kind"] == "integration":
        metadata.update(integration=True, review_receipt_sha256=joint["integrated_review_sha256"])
    if expanded != task:
        metadata["prompt_sha256"] = dw._hash(expanded)
    invocation = dw.canonical(metadata)
    manager.prepare(run_id, task)
    manager.claim_launch(run_id, invocation=invocation)
    collaboration._run_offline_writer(
        manager, run_id=run_id, workspace=snapshot.workspace, task_sha256=card["task_sha256"],
        timeout_seconds=card["timeout_seconds"], invocation_hash=dw._hash(invocation), edits=edits,
        scenario="success", summary="Offline team " + joint["kind"], posts_raw=posts,
        reference_task=expanded if expanded != task else None)


def _collect(manager, run_id, *, closeout=False):
    service = DeliveryService(manager)
    result = service.result(run_id)
    if result["state"] == "RUNNING" or (closeout and result["state"] == "SUBMISSION_UNKNOWN"):
        # A previous dispatch may have died after publishing DONE but before recording exit.
        with transaction(manager.database) as db:
            current = manager._run(db, run_id)
            if current["state"] == result["state"]:
                manager._delegate_takeover_closeout(db, current)
        result = service.result(run_id)
    if closeout:
        _require(result["state"] in ("COLLECTING", "DELIVERED") or result["state_reason"] == "no_change",
                 "原 Run 尚未結束或缺少完整退出證據，保留待查，勿重派")
    _require(result["state"] not in ("LAUNCHING", "RUNNING"), "等待原 Run，勿重派")
    if result["state"] == "COLLECTING" and not result["delivery"]:
        result = service.collect(run_id, closeout=True) if closeout else service.collect(run_id)
    if result["delivery"] and result["gate"] == "pending":
        service.check(result["delivery"]["delivery_id"], resume=True)
        result = service.result(run_id)
    return result


def _round_size_check(manager, team, spec, state, number, discussion):
    if spec["profile"] != PROPOSAL_PROFILE:
        return None
    with _snapshot(manager.database) as db:
        tests = team_dev_tests.results(db, spec, state["latest"], complete=True, output=True)
    task = team_plan._round_task(team, spec, number, state["inputs"], discussion["instructions"],
                                 discussion["discussion_data"], tests)

    def check(files):
        prompt = proposal.prompt(task, files, spec["write_scope"], posts=True)
        proposal.check_size(len(prompt) + import_context.overhead(team), spec["participant"])
    return check


def _discard_unissued(manager, snapshot, identities):
    # The child id was freshly allocated. Refuse any new owner, content or directory.
    roots = (snapshot.workspace, snapshot.control.parent)
    with transaction(manager.database) as db:
        if (db.execute("SELECT 1 FROM runs WHERE run_id=?", (snapshot.run_id,)).fetchone()
                or db.execute("SELECT 1 FROM cards WHERE instr(content_json, ?)", (snapshot.run_id,)).fetchone()):
            return
        if [dw._identity(dw._directory(root)) for root in roots] != identities:
            return
        receipt, _, base = dw._load(snapshot)
        files = set(base["files"])
        records = {"snapshot/" + name for name in ("snapshot.receipt.json", "base.manifest.json",
                                                   "source.manifest.json")}
        records.update("snapshot/base/" + path for path in files)
        trees = [retention_files.inspect_tree(root) for root in roots]
        for tree, paths in zip(trees, (files, records)):
            expected = paths | {parent.as_posix() for path in paths for parent in Path(path).parents}
            if tree.keys() != expected:
                return
        for root in (snapshot.workspace, snapshot.control / "base"):
            dw._check_copy(root, dw._limits(receipt["limits"]), base, receipt["modes"])
        for root, tree in zip(roots, trees):
            retention_files.remove_tree(root, tree)


def _round_card(manager, parent, spec, state, number, instructions):
    ledger, role, team = manager.ledger, spec["participant"], parent["team"]
    waiting = _discussion_status(ledger, parent)["unprocessed"]
    parallel = team_plan.parallel_rounds(team)
    children = _children(manager, parent)
    if parallel:
        peers = {c["run"]["run_id"] for c in children if c["run"]
                 and c["card"]["delivery_scope"]["joint_task"].get("participant") != role}
        waiting = [rid for rid in waiting if rid not in peers]
    for child in children:
        card = child["card"]
        joint = card["delivery_scope"]["joint_task"]
        if parallel and joint["kind"] == "round" and joint["participant"] != role:
            continue
        if (joint.get("participant"), joint.get("round")) != (role, number):
            if joint["kind"] == "round" and not child["run"] and child["grant_status"] == "ACTIVE":
                raise LedgerError(10, f"請先接續 {joint['participant']} 第 {joint['round']} 輪的未使用卡片")
            continue
        if child["run"] and not child["run"]["dispatch_consumed"]:
            continue
        _require(joint["instructions"] in (_worker_instructions(instructions, spec), _round_instructions(instructions),
                                           _legacy_instructions(instructions)),
                 "這一輪的指示已凍結，請使用原指示重跑")
        if child["run"] and child["run"]["state"] not in ("RESERVED", "PREPARED"):
            return child, None
        if state["reason"] == "insufficient_time":
            raise LedgerError(12, team_plan.REASONS[state["reason"]])
        _require(child["grant_status"] == "ACTIVE", "這張輪次卡已失效，請核對團隊授權")
        _require(not waiting, "先用 mah team accept-worker 處理留言 " + "、".join(waiting))
        data = _restore_discussion(ledger, parent, joint)
        args = (team, spec, number, joint["inputs"], joint["instructions"], data)
        if "dev_feedback" in joint:  # Preserve the exact bytes of older signed cards.
            return child, team_plan._round_bytes(*args, joint["dev_feedback"])
        tests = []
        if spec.get("dev_tests"):
            with _snapshot(manager.database) as db:
                tests = team_dev_tests.results(db, spec, state["latest"], complete=True, output=True)
        return child, team_plan._round_task(*args, tests)
    reason = state["reason"]
    if reason:
        raise LedgerError(12 if reason == "insufficient_time" else 10,
                          "、".join([role, *spec["depends"]]) + " " + team_plan.REASONS[reason])
    _require(number == state["used"] + 1, f"請指定 {role} 第 {state['used'] + 1} 輪", 2)
    _require(not waiting, "先用 mah team accept-worker 處理留言 " + "、".join(waiting))
    with transaction(ledger.database) as db:
        _ensure_task_post(db, ledger, parent, parent["head"].controller_id if parent["head"] else parent["origin"])
    discussion = _round_discussion(ledger, parent, role, instructions)
    controller = _controller_snapshot(manager, parent["card"])
    writes = spec["write_scope"]
    check = _round_size_check(manager, team, spec, state, number, discussion)
    snapshot = dw.prepare_snapshot(
        controller.repo, role + "-" + uuid4().hex, sorted(set(team_plan.worker_paths(team)) - set(writes)),
        [dict(path=p, action="modify") for p in writes], worktree_root=controller.worktree_root,
        runs_root=manager.root, overlays=_overlays(manager, state["inputs"]), check_files=check)
    if check:
        identities = [dw._identity(root) for root in (snapshot.workspace, snapshot.control.parent)]
    try:
        _require(dw.check_snapshot(snapshot).get("overlay_sources", []) == state["inputs"],
                 "疊加來源與最新成果不符，請核對輪次")
        issued = team_plan.derive_round(ledger, parent["grant_id"], participant=role, snapshot=snapshot,
                                        inputs=state["inputs"], **discussion)
    except LedgerError as exc:
        if check and exc.code == 16:
            _discard_unissued(manager, snapshot, identities)
        raise
    child = next(c for c in _children(manager, parent) if c["grant_id"] == issued["grant_id"])
    return child, issued["task"]


def dispatch(manager, task_id, controller_id, *, worker, number, instructions, edits, config, posts=None, lease=None):
    with team_handoff.DispatchLock(manager, task_id, controller_id, lease, f"{worker} 第 {number} 輪派工") as lock:
        parent = _parent(manager, task_id, controller_id, lease=lease, action="dispatch")
        entries = []
        if "imports" in parent["team"]:
            import_context.resolve(manager.database, parent["team"]["imports"], entries=entries)
        manager.ledger.clear_inactive_teams()
        team_state = _state(manager, parent)
        state = team_state["workers"][worker]
        team_plan.protect(parent["team"], parent["repo_root"], instructions + "\n" + import_context.plain(entries),
                          rounds=(manager.root, team_state["integration_inputs"]))
        spec = next(w for w in parent["team"]["workers"] if w["participant"] == worker)
        if spec["adapter"] == "fake":
            _require(posts is None or len(posts) <= 1024 * 1024, "請將離線留言輸入限制在 1 MiB 以內", 16)
            _require(isinstance(edits, dict), "--edits-file 應為授權檔案到文字的對照表，未改檔請用 {}", 2)
            for path, text in edits.items():
                _require(path in spec["write_scope"] and isinstance(text, str),
                         f"--edits-file 欄位 {path!r} 應為授權檔名，值須為完整新文字", 2)
        else:
            _require(edits is None and posts is None, f"{spec['adapter']} 不接受離線修改或留言", 2)
        # Release the publication lock before launching. A ruling can arrive while a Worker runs.
        with team_handoff.command_lock(manager, task_id, f"{worker} 第 {number} 輪派工", task=False, board=True):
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
            try:
                if spec["adapter"] == "fake":
                    _run_fake(launch, child, task, edits, posts=posts)
                else:
                    adapter = write_adapter(spec["adapter"], config, spec["model"], spec["effort"], manager=launch)
                    launch.dispatch(adapter, grant_id=child["grant_id"], run_id=snapshot.run_id, repo_root=snapshot.repo,
                                    template=DELEGATE_TEMPLATE, model=spec["model"], effort=spec["effort"], task=task,
                                    workspace=snapshot.workspace, worktree_root=manager.database.parent / "team",
                                    timeout_s=spec["timeout_seconds"])
                lock.resume()
            except team_handoff.HandedOver as exc:
                return _handed_over(manager, exc.controller_id, snapshot.run_id, worker, number)
        stopped = team_plan.team_status(manager.ledger, parent["grant_id"])["stopped"]
        run = manager.ledger.get_run(snapshot.run_id)
        if stopped and run["state"] in ("COLLECTING", "DELIVERED"):
            result = _collect(manager, snapshot.run_id, closeout=True)
            return _archive_result(manager, task_id, controller_id, result) | dict(worker=worker, round=number)
        result = _collect(manager, snapshot.run_id)
        _check_worker(manager, result)
        return dict(run_id=snapshot.run_id, state=result["state"], reason=result["state_reason"],
                    gate=result["gate"], worker=worker, round=number) | _reported(result) | progress(
                        manager, task_id, controller_id)


def _handed_over(manager, controller_id, run_id, worker, number):
    """Tell the previous controller how the Worker ended. Collection belongs to the current one."""
    run = manager.ledger.get_run(run_id)
    folder = manager.root / run_id
    failure = worker_result.failure(folder, run)
    if run["state"] in ("COLLECTING", "DELIVERED", "SUCCEEDED") or run["state_reason"] == "no_change":
        ended = "已做完，由現任主控收件"
    elif run["state"] == "FAILED":
        reason = worker_result.failure_text(failure) if failure else str(run["state_reason"])
        ended = f"已結束但沒有成功（{reason}），由現任主控查核"
    else:
        ended = "已結束但結果不明，由現任主控查核，不可重派"
    unknown = worker_result.UNKNOWN
    usage = worker_result.usage(folder, run) or dict(total_tokens=unknown, cost_usd=unknown)
    extra = dict(failure=failure, model_info=worker_result.model_view(folder, run))
    return dict(handed_over_to=controller_id, run_id=run_id, worker=worker, round=number, state=run["state"],
                usage=usage, message=f"任務已交接給 {controller_id}。{worker} 第 {number} 輪{ended}。"
                f"{worker_result.usage_text(usage)}。這個指令不收件。",
                next_step=f"這個對話不用再操作，請由現任主控 {controller_id} 接續") | {
                    key: value for key, value in extra.items() if value is not None}


def _reported(result):
    return {key: result[key] for key in ("worker_report", "usage", "model_info") if key in result}


def _check_worker(manager, result, *, statement=False, joint=None):
    run_id = result["run_id"]
    no_change = result["state"] == "FAILED" and result["state_reason"] == "no_change"
    why = result.get("failure")
    _require(no_change or (result["state"] in ("DELIVERED", "SUCCEEDED") and result["gate"] == "ready"),
             f"Run {run_id} {result['state']}，" + (worker_result.failure_text(why) if why else str(result["state_reason"]))
             + f"。請用 mah audit {run_id} 查看原因，不可重派", 30)
    sealed = receipt = None
    if not no_change:
        view, sealed, receipt = DeliveryService(manager)._observe(result["delivery"]["delivery_id"])
        _require(view["validity"] == "valid" and view["accepted"] != "rejected", "交付已失效，請核對封存", 30)
    observed = result | dict(completion_evidence=manager._completion(result)[0])
    _, error = collaboration._read_worker_result(manager, observed, worker_sealed=sealed,
                                                 delivery_receipt=receipt, has_delivery=not no_change)
    if error:
        if result["adapter"] in WRITE_PROFILES:
            _, capture = _round_evidence(manager, result, sealed, receipt)
            if capture.get("boundary_attempts"):
                error = f"Worker 越界嘗試 {capture['boundary_attempts']} 次，請停止並交由作者檢查。{error}"
        raise LedgerError(30, error)
    if not statement:
        return
    document, capture = _round_evidence(manager, result, sealed, receipt)
    document = worker_result.masked_result(document)
    notes = document["template_payload"].get("notes")
    usage = {key: capture[key] if capture.get(key) is not None else "未知"
             for key in ("boundary_attempts", "total_tokens", "cost_usd")}
    elapsed = joint_service._elapsed(result["launched_at"], result["finished_at"])
    changes = [{k: change[k] for k in ("path", "added_lines", "deleted_lines")}
               for change in receipt["changes"]] if sealed else []
    details = dict(patch_path=str(sealed.path / "artifact.patch") if sealed else None, changes=changes,
                   duration_seconds=elapsed if elapsed is not None else "未知", **usage)
    if result["adapter"] in WRITE_PROFILES:
        details["model_info"] = worker_result.model_info(result["model_requested"], capture.get("models_observed"),
                                                         result["adapter"])
    if joint:
        details.update(import_echo.file_matches(manager.database, joint, sealed, receipt))
    report = worker_result.report_of(document)
    if report:
        details["worker_report"] = report
    return no_change, details, dict(source="Worker 自述", status=document["status"], summary=document["summary"],
                                    risks=[notes] if notes else [], open_questions=document["open_questions"],
                                    boundary_attempts=usage["boundary_attempts"]), receipt


def _round_evidence(manager, result, sealed, receipt):
    """Use the same two evidence bindings as read_round_output, including no-edit rounds."""
    folder = sealed.path / "evidence" if sealed else manager._directory(result["run_id"])

    def read(name):
        raw = dw._read(folder, name, 8 * delivery_artifact.MIB, check_streams=True)
        _require(raw, f"缺少輪次證據 {name}", 20)
        return raw

    if sealed:
        raw, capture = read("result.json"), read("capture.json")
        _require(dw._hash(raw) == receipt["result_sha256"] and dw._hash(capture) == receipt["capture_sha256"],
                 "Worker 自述與封存結果不符", 20)
    else:
        files = {name: read(name) for name in delivery_artifact.EVIDENCE_FILES[:-1]}
        binding = delivery_artifact.ExecutionBinding(*(dw._hash(data) for data in files.values()))
        with closing(connect_read_only(manager.database)) as db:
            detail = manager._last_event_detail(db, result, "FAILED")
        _require(dw._digest(asdict(binding)) == detail.get("no_change_execution_sha256"),
                 "未改檔輪次的執行紀錄與帳本不符", 20)
        raw, capture = files["result.json"], files["capture.json"]
    return delivery_artifact._json(raw), delivery_artifact._json(capture)


def _archive_result(manager, task_id, controller_id, result):
    no_change = result["state"] == "FAILED" and result["state_reason"] == "no_change"
    _require(no_change or (result["delivery"] and result["gate"] != "pending"), "封存或閘門尚未完成，保留待查")
    notice = "已收尾，本輪未改檔" if no_change else "已封存"
    return dict(run_id=result["run_id"], state=result["state"], gate=result["gate"], archived=not no_change,
                no_change=no_change, notice=notice + "，團隊已停下，這份成果不會被整合") | _reported(
                    result) | progress(manager, task_id, controller_id)


def accept_worker(manager, task_id, controller_id, *, run_id, close_reason=None, lease=None):
    with team_handoff.command_lock(manager, task_id, "主控收件"):
        parent = team_handoff.settled_parent(manager, task_id, controller_id, lease=lease, action="accept-worker")
        isolated_staging.sweep(manager.root / ".isolated-staging", apply=True)
        child = next((c for c in _children(manager, parent) if c["run"] and c["run"]["run_id"] == run_id
                      and c["card"]["delivery_scope"]["joint_task"]["kind"] == "round"), None)
        _require(child, "請從 mah team status 選擇本任務的 Worker Run")
        state = team_plan.team_status(manager.ledger, parent["grant_id"])
        if state["stopped"]:
            _require(not state["integration_run_id"] and close_reason is None, "團隊已停下，只能封存未收尾的輪次")
            with _snapshot(manager.database) as db:
                _check_controller(db, task_id, controller_id, parent)
                run = manager._run(db, run_id)
                _require(_released(manager, db, run), "找不到放行證據，保留待查，勿重派")
                if run["state_reason"] == "no_change":
                    _require(run_id not in state["failed_runs"], "缺少未改檔輪次的結束證據，保留待查")
            result = _collect(manager, run_id, closeout=True)
            return _archive_result(manager, task_id, controller_id, result)
        result = _collect(manager, run_id)
        if team_plan.team_status(manager.ledger, parent["grant_id"])["stopped"]:
            return _archive_result(manager, task_id, controller_id, result)
        joint = child["card"]["delivery_scope"]["joint_task"]
        no_change, details, statement, receipt = _check_worker(manager, result, statement=True, joint=joint)
        if close_reason is not None:
            posts = _close_review(manager.ledger, parent, controller_id, run_id, close_reason)
        else:
            if not no_change and result["state"] != "SUCCEEDED":
                joint_service._verify(manager, _root(manager, task_id), task_id, run_id,
                                      task_sha256=child["card"]["task_sha256"], plan=[])
            posts = _process_posts(manager.ledger, parent, run_id, manager,
                                   bool(statement["risks"] or statement["open_questions"]
                                        or statement["status"] != "completed"))
        role = joint["participant"]
        spec = next(w for w in parent["team"]["workers"] if w["participant"] == role)
        response = dict(run_id=run_id, no_change=no_change, received=True, posts=posts, **details,
                        notice="mah 只核對了檔案範圍和封存，沒有執行測試，請主控看差異並自己跑測試。",
                        worker_statement=statement)
        if not spec.get("dev_tests"):
            return response | progress(manager, task_id, controller_id)
        if no_change:
            prior = next((p for p in joint["inputs"] if p["participant"] == role), None)
            with _snapshot(manager.database) as db:
                previous = team_dev_tests.results(db, spec, prior, complete=True, timed=True)
            response.update(dev_tests=previous,
                            notice="本輪未改檔，沿用上次隔離自測結果（如有），不算驗收。")
            return response | progress(manager, task_id, controller_id)
        pin = dict(run_id=run_id, receipt_sha256=result["delivery"]["receipt_sha256"])
    # The Worker is sealed and its posts committed. Other participants can proceed.
    tests = team_dev_tests.run(manager, parent, child, spec, pin, receipt)
    response.update(dev_tests=tests, notice="隔離自測結果不算驗收，請主控看差異並決定是否另開一輪。")
    return response | progress(manager, task_id, controller_id)


def integrate(manager, task_id, controller_id, *, lease=None, confirmation=None):
    with team_handoff.command_lock(manager, task_id, "整合", board=True):
        parent = _parent(manager, task_id, controller_id, lease=lease, action="integrate")
        manager.ledger.clear_inactive_teams()
        state = _state(manager, parent)
        if state["integration_reason"] == "insufficient_time":
            raise LedgerError(12, team_plan.REASONS["insufficient_time"])
        discussion = _discussion_status(manager.ledger, parent)
        _require(not discussion["unprocessed"], "尚有留言未處理，請先執行 mah team accept-worker")
        _require(not discussion["needs_review"], "請檢查不合格留言並以 --close-reason 結案")
        _require(not discussion["open_disputes"], "尚有技術異議或需求歧義，請由主控裁決或記錄作者決定")
        if state["can_integrate"] and not parent["head"]:
            pending = _controller_pending(manager, parent)
            if pending:
                raise LedgerError(10, pending["message"])
        team_handoff.confirm_integration(manager, parent, state, confirmation)
        return _integrate(manager, parent, state) | progress(manager, task_id, controller_id)


def _test_logs(manager, task_id, run_id, tests):
    """Only show streams bound to this verification, including failed executions."""
    event = DeliveryService(manager).history(run_id)[-1]
    payload = event["payload"]
    passed = event["kind"] == "verified"
    folder = manager._directory(run_id) / "verification"
    if passed:
        folder /= payload["review_sha256"]
        evidence = DeliveryService.read_verification(manager.root, run_id, payload)["evidence"]
    else:
        _require(payload.get("reason") == "verification_failed", "請核對驗收失敗紀錄", 20)
        sha = payload["observation_sha256"]
        raw = dw._read(folder / sha, "failed.json", 65536, check_streams=True)
        _require(raw and dw._hash(raw) == sha, "失敗驗收的封存與帳本不符", 20)
        evidence = delivery_artifact._json(raw)
        if tests is None:
            tests = joint_service._test_results(joint_report.project_tests(evidence["tests"]))
            for item, recorded in zip(tests, evidence["tests"]):
                item["status"] = joint_service._test_status(recorded)
                if recorded.get("changed_files"):
                    item["changed_files"] = recorded["changed_files"]
        root = joint_service._root(_root(manager, task_id), task_id) / "acceptance"
        folder = Path(evidence["acceptance_root"]).parent / "logs"
        _require(folder.parent.parent == root, "失敗測試的紀錄位置不符", 20)
    _require(evidence["run_id"] == run_id and len(tests) == len(evidence["tests"]), "驗收測試紀錄不符", 20)
    for i, (item, recorded) in enumerate(zip(tests, evidence["tests"])):
        _require(item["test_id"] == recorded["test_id"], "驗收測試代號不符", 20)
        item.update(argv=recorded["argv"], cwd_relative=recorded["cwd_relative"])
        for stream in ("stdout", "stderr"):
            name = f"{i}.{stream}.log" if passed else f"{item['test_id']}.{stream}"
            raw = dw._read(folder, name, 8 * delivery_artifact.MIB, check_streams=True)
            _require(raw is not None and dw._hash(raw) == item[stream + "_sha256"], "測試紀錄已變更", 20)
            item[stream + "_path"] = str(folder / name)
            item[stream + "_tail"] = "\n".join(raw[-4096:].decode("utf-8", "replace").splitlines()[-5:])
    return tests


def accept(manager, task_id, controller_id, *, lease=None):
    with team_handoff.command_lock(manager, task_id, "獨立驗收"):
        parent = _parent(manager, task_id, controller_id, lease=lease, action="accept")
        run_id = team_delivery._run_id(manager, parent["grant_id"])
        current = progress(manager, task_id, controller_id)
        tests = None
        if current["stage"] != "acceptance_failed":
            _require(not parent.get("failure_only"), "失敗驗收紀錄已變更，請核對帳本", 20)
            tests = team_delivery.accept(manager, _root(manager, task_id), parent["grant_id"])
            current = progress(manager, task_id, controller_id)
        tests = _test_logs(manager, task_id, run_id, tests)
        if current["stage"] == "acceptance_failed":
            failed = "、".join(_test_failure(t) for t in tests if t["status"] != "passed")
            current["error"] = f"獨立驗收未通過（{failed}），請查看各項測試的輸出"
        return current | dict(run_id=run_id, tests=tests)


def _check_self_tests(tests):
    if tests is None:
        return
    roles = ("controller", *team_plan.WORKERS)
    _require(isinstance(tests, dict), "--self-tests-file 應為按角色列出自測陣列的 JSON 物件", 2)
    for role, entries in tests.items():
        _require(role in roles, f"自測欄位 {role!r} 應為 " + "、".join(roles), 2)
        _require(isinstance(entries, list), f"自測 {role} 應為陣列", 2)
        for i, entry in enumerate(entries):
            field = f"自測 {role}[{i}]"
            _require(isinstance(entry, dict) and entry.keys() == {"test_id", "status"},
                     f"{field} 應為只含 test_id 和 status 的物件", 2)
            _require(joint_report._text(entry["test_id"]), f"{field}.test_id 應為非空白可列印文字", 2)
            _require(entry["status"] in tuple(joint_report._RESULTS),
                     f"{field}.status 應為 " + "、".join(joint_report._RESULTS), 2)


def _existing_report(manager, grant_id, run_id, self_tests):
    """Reopen a committed report after a lost reply without changing its timestamp."""
    journal = DeliveryService(manager).journal
    with closing(connect_read_only(manager.database)) as db:
        db.execute("BEGIN")
        pin = delivery_ledger._latest_joint_report(db, run_id)
        if not pin:
            return None
        state = team_delivery._load(db, journal, run_id, grant_id, source=False)
        if (not state.verified or state.verified["verification_receipt_sha256"] != pin["verification_receipt_sha256"]
                or timestamp(manager.ledger.clock()) >= delivery_ledger.joint_expiry(state.verified["verified_at"])):
            return None
        document = team_delivery._document(journal, run_id, pin["report_sha256"])
        if self_tests is not None:
            summary = document["receipt"]["summary"]
            for role, part in (summary["workers"] | {"controller": summary["controller"]}).items():
                if part["self_tests"] != self_tests.get(role, []):
                    return None
        if team_delivery._discussion(db, journal, state)[1] != pin["discussion_head"]:
            return None
    # Recheck the evidence, report and deadline in the same transaction as publication.
    # The journal suppresses an identical pin.
    journal.record_joint_report(state.view, document)
    return document


def report(manager, task_id, controller_id, *, self_tests=None, lease=None):
    with team_handoff.command_lock(manager, task_id, "出報告"):
        with _snapshot(manager.database) as db:
            archived = task_archive.lookup(db, task_id)
            if archived:
                _require(_find(manager, task_id, controller_id, lease=lease, read=True, db=db), "找不到團隊卡")
                team_handoff.identity(db, task_id, controller_id, lease, read=False)
                return task_archive.display(archived, manager.database, report=True)
            if self_tests is None:
                original = _find(manager, task_id, controller_id, lease=lease, db=db)
                if original and original["team"].get("imports"):
                    saved = task_archive.decided_report(manager, db, task_id, 2, original["sha"])
                    if saved:
                        return saved
        parent = _parent(manager, task_id, controller_id, lease=lease, action="show-report")
        _check_self_tests(self_tests)
        grant_id = parent["grant_id"]
        run_id = team_delivery._run_id(manager, grant_id)
        document = _existing_report(manager, grant_id, run_id, self_tests)
        if parent.get("pinned_report"):
            _require(document and document["report_sha256"] == parent["pinned_report"],
                     "交接後只能取回作者看過的原報告，不可更換自測內容。請省略 --self-tests-file")
        elif document is None:
            document = team_delivery.report(manager, _root(manager, task_id), grant_id, self_tests=self_tests)
        patch = manager._directory(run_id) / "delivery" / run_id / "artifact.patch"
        return progress(manager, task_id, controller_id) | dict(
            text=document["text"], report_sha256=document["report_sha256"], patch_path=str(patch),
            blockers=document["receipt"]["blockers"])


_FINISH = dict(apply="寫回", reject="記錄拒絕", recover="復原寫回", settle="結束中斷的寫回")


def _finish(manager, task_id, controller_id, action, *, lease=None, **kwargs):
    with team_handoff.command_lock(manager, task_id, _FINISH[action]):
        parent = _parent(manager, task_id, controller_id, lease=lease, action=action,
                         decision=None if action == "settle" else kwargs)
        replay = parent.get("decision_replay")
        if replay:
            service = DeliveryService(manager)
            result = safe_apply.status(service, replay) if action == "apply" else service.result(replay)
        else:
            operation = {"apply": team_delivery.apply, "reject": team_delivery.reject, "recover": team_delivery.recover,
                         "settle": team_delivery.settle}
            if action == "reject":
                kwargs["flags"] = _flags(task_id, controller_id, parent["head"])
            result = operation[action](manager, _root(manager, task_id), parent["grant_id"], **kwargs)
        output = (result or {}) | progress(manager, task_id, controller_id)
        if output.get("phase") == "recovery_required":
            output["error"] = output.get("message", "寫回尚未復原，請核對衝突與備份")
        return output


def apply(manager, task_id, controller_id, **decision):
    return _finish(manager, task_id, controller_id, "apply", **decision)


def reject(manager, task_id, controller_id, **decision):
    return _finish(manager, task_id, controller_id, "reject", **decision)


def recover(manager, task_id, controller_id, *, lease=None):
    return _finish(manager, task_id, controller_id, "recover", lease=lease)


def settle(manager, task_id, controller_id, **decision):
    return _finish(manager, task_id, controller_id, "settle", **decision)


def _check_body(body, decision):
    _require(type(body) is dict, "--body-file 應為含 kind 和 summary 的 JSON 物件", 2)
    kind = body.get("kind")
    allowed = ("user_decision",) if decision else ("requirement", "constraint", "contract", "message", "ambiguity", "ruling")
    _require(kind in allowed, "body.kind 應為 " + "、".join(allowed) + "，作者回答需求歧義請用 mah team decide")
    fields = {"kind", "summary", "detail"} | shared_discussion._POST_FIELDS[kind]
    extra = body.keys() - fields
    _require(not extra, f"body 未知欄位 {sorted(extra)}，{kind} 可用欄位為 {sorted(fields)}", 2)
    required = {"summary"}
    if kind in shared_discussion._CONTEXT:
        required.update(("detail", "approval_ref"))
        if kind != "contract":
            _require(body.get("approval_ref") and body["approval_ref"] != team_discussion.TASK_APPROVAL,
                     f"{kind} 須提供作者對這次新增要求的決定代號 body.approval_ref", 2)
        if "readers" in body:
            readers = body["readers"]
            _require(isinstance(readers, list) and readers and all(r in team_plan.WORKERS for r in readers)
                     and len(set(readers)) == len(readers), "body.readers 應為非空且不重複的 Worker 代號陣列", 2)
    else:
        required.add("parent")
    if kind == "ruling":
        required.add("reason")
    for key in sorted(required | (body.keys() - {"readers"})):
        _require(isinstance(body.get(key), str) and body[key].strip(), f"body.{key} 應為非空白文字", 2)


def post(manager, task_id, controller_id, *, request_id, body, decision=False, manual=False, confirm=None, lease=None):
    with team_handoff.publication_lock(manager, task_id, lease, "記錄作者決定" if decision else "主控發言"):
        parent = _parent(manager, task_id, controller_id, lease=lease, action="decide" if decision else "post")
        state = _state(manager, parent)
        _require(not state["integration_run_id"], "整合已開始，請查看整合 Run")
        if decision:
            _check_body(body, decision)
            _require(request_id and body.get("approval_ref", request_id) == request_id,
                     "body.approval_ref 應與 --decision-ref 的作者決定代號相同", 2)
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
        return receipt | progress(manager, task_id, controller_id)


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


def _worker_instructions(instructions, worker):
    if worker["profile"] == PROPOSAL_PROFILE:
        return team_posts.AMBIGUITY_GUIDE + team_posts.PROPOSAL_GUIDE + instructions
    return _round_instructions(instructions)


def _round_instructions(instructions):
    return team_posts.AMBIGUITY_GUIDE + _legacy_instructions(instructions)


def _legacy_instructions(instructions):
    return team_posts.GUIDE + instructions


def _render(board, participant, count, budget):
    try:
        return team_posts.render_discussion(board, participant, record_count=count, max_bytes=max(0, budget))
    except team_posts.SectionTooLarge as exc:
        raise LedgerError(16, f"{participant} 放不下必讀討論，請縮短指示或待發布內容") from exc


def _round_discussion(ledger, parent, participant, instructions):
    worker = next(w for w in parent["team"]["workers"] if w["participant"] == participant)
    instructions = _worker_instructions(instructions, worker)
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
        fixed = team_plan._round_bytes(team, worker, worker["max_rounds"], inputs, _worker_instructions("", worker), b"")
        budget = (team["max_task_bytes"] - len(fixed) - 1024 - team_plan._feedback_reserve(worker)
                  - import_context.overhead(team))
        _render(board, worker["participant"], len(board.records), budget)


def _discussion_time(ledger, board):
    # Clamp a clock rollback exactly as the journal does before persisting.
    now = ledger.clock()
    return max(now, datetime.fromisoformat(board.records[-1].at)) if board.records else now


def _ensure_task_post(db, ledger, parent, controller_id):
    """Only seed an empty journal. Never renumber an existing discussion."""
    _check_controller(db, parent["team"]["task_id"], controller_id, parent)
    store, snapshot = _board(ledger, parent, db)
    if not snapshot.head.seq:
        epoch = parent["head"].handoff_epoch if parent["head"] else 0
        store.post_controller(controller_id, epoch, [team_discussion.TASK_POST], expected=snapshot.head, db=db)
        snapshot = store.load(db=db)
    return store, snapshot


def _publish(ledger, parent, controller_id, body, *, request_id, decision=False):
    task = parent["team"]["task_id"]
    actor = "user" if decision else "controller"
    if isinstance(body, dict) and body.get("kind") == "contract" and "approval_ref" not in body:
        body = body | dict(approval_ref=team_discussion.TASK_APPROVAL)
    _check_body(body, decision)
    if parent["team"].get("acceptance_only"):
        # Kinds, references and participants are fixed labels, not text written by the controller.
        text = "\n".join(str(v) for k, v in body.items() if k not in ("kind", "parent", "to", "readers"))
        accepted = team_plan.team_status(ledger, parent["grant_id"])["integration_inputs"]
        team_plan.protect(parent["team"], parent["repo_root"], text, rounds=(ledger.database.parent / "runs", accepted))
    if decision:
        if not request_id or request_id != body.get("approval_ref"):
            raise LedgerError(2, "請指定與作者這次決定相符的識別碼")
    elif not identifier(request_id):
        raise LedgerError(2, "請提供有效的發布識別碼")
    key = (task, actor, request_id)
    request_sha = digest(dump(body))
    with transaction(ledger.database) as db:
        store, snapshot = _ensure_task_post(db, ledger, parent, controller_id)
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


def _discussion_status(ledger, parent, *, db=None):
    task = parent["team"]["task_id"]
    with _snapshot(ledger.database, db) as db:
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
    return dict(controller_id=controller_id[0], head=asdict(snapshot.head), messages=messages,
                processed=processed, unprocessed=unprocessed,
                needs_review=[run for run, result in processed.items() if result["status"] == "needs_review"],
                open_disputes=[m for m in messages if m.get("status") in ("pending_user", "pending_controller")])


def _process_posts(ledger, parent, run_id, manager, review_statement):
    for attempt in range(2):
        try:
            with transaction(ledger.database) as db:
                return _record_posts(db, ledger, parent, run_id, manager, review_statement)
        except team_discussion.StaleHead:
            if attempt:
                raise


def _require_active_round(db, ledger, parent):
    # Peer exit and grant closure do not take the controller's writer lock.
    current = team_plan._parent(db, parent["grant_id"])
    reason = team_plan._project(db, current, timestamp(ledger.clock()))["stop_reason"]
    if reason:
        raise LedgerError(12 if reason in ("expired", "closed") else 10, team_plan.REASONS[reason])


def _record_posts(db, ledger, parent, run_id, manager, review_statement):
    _require_active_round(db, ledger, parent)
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
        # A Worker never sees the acceptance files. Matching words are a coincidence, not a disclosure.
        team_plan.private_inputs(parent["team"], parent["repo_root"])
        receipt = store.post_worker(worker, run_id, batch.posts, expected=snapshot.head, db=db)
        refs = list(receipt.refs)
    result = dict(status=batch.status, refs=refs, issues=[asdict(n) for n in batch.issues],
                  late=[asdict(n) for n in batch.late])
    if review_statement:
        result["review_statement"] = True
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
        _require_active_round(db, ledger, parent)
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
        acceptance_only=team.get("acceptance_only", ()), worker_baseline=team.get("worker_baseline"),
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
            or review.get("acceptance_only") != team.get("acceptance_only")
            or review.get("worker_baseline") != team.get("worker_baseline")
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


def _test_failure(test):
    files = "、".join(test.get("changed_files", []))
    return f"{test['test_id']} ({test['status']})" + (f" 受驗檔案變動 {files}" if files else "")


def _preflight(sealed, review, plan, work, manager, parent):
    timeout = parent["team"]["integration_timeout_seconds"]
    expiry = datetime.fromisoformat(parent["expires_at"])
    deadline = monotonic() + timeout

    def remaining():
        return manager.write_remaining(deadline, monotonic, expiry)

    logs = work / "logs"
    logs.mkdir(parents=True)
    manifest = candidate_review._document(sealed.path, "candidate.manifest.json")
    if dw._digest(manifest) != review["candidate"]["manifest_sha256"]:
        raise LedgerError(20, "候選清單已變動，請檢查封存")
    limits = dw._limits(candidate_review._document(sealed.path, "controller.snapshot.json")["limits"])
    delivery_artifact._copy(sealed.path / "candidate", work / "copy", manifest, review["candidate"]["modes"], limits)
    if not team_plan.enough_time(parent["expires_at"], timestamp(manager.ledger.clock()), timeout):
        raise LedgerError(12, team_plan.REASONS["insufficient_time"])
    tests = joint_service._run_tests(work / "copy", plan, logs, manifest, review["candidate"]["modes"], remaining)
    failed = [_test_failure(t) for t in tests if t["status"] != "passed"]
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
    return result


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
    writes = sorted(set(team_plan._all_paths(team)) - set(team_plan.read_only(team)))
    edits = joint_service._changed(sealed.path / "candidate", sealed.path / "base", writes)
    changes = review["candidate"]["changes"]
    if ({p: digest(text) for p, text in edits.items()} != {p: c["after_sha256"] for p, c in changes.items()}
            or any(c["before_mode"] != c["after_mode"] for c in changes.values())):
        raise LedgerError(20, "離線整合只能寫入已封存的文字差異，請檢查檔案內容與權限")
    # Recheck even a recovered card before launch. A card pins the archive but
    # cannot by itself attest to a successful run of the frozen plan.
    now = timestamp(manager.ledger.clock())
    if not team_plan.enough_time(parent["expires_at"], now, team["integration_timeout_seconds"]):
        raise LedgerError(12, team_plan.REASONS["insufficient_time"])
    _preflight(sealed, review, team["integration_acceptance_plan"], root / "preflight" / uuid4().hex,
               manager, parent)
    if not child:
        snapshot = dw.prepare_snapshot(
            controller.repo, "integrated-" + uuid4().hex, team_plan.read_only(team),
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
