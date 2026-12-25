"""Task-wide retention for managed team and single-worker development.

Never pass a member to ordinary Run cleanup. Commit the report and a resumable
inventory before deleting any files. Only retire temporary SQL payloads and
discard the inventory once every root is absent.
"""
from contextlib import closing, ExitStack
from dataclasses import asdict
from datetime import UTC, datetime
import json
from pathlib import Path
import re
import sqlite3

from . import candidate_review, delegate_workspace as dw, delivery_ledger
from . import import_context, joint_handoff, joint_report, team_stage
from . import safe_apply, task_archive, task_files, team_discussion, team_plan
from .db import transaction
from .ledger import (EXECUTION_TERMINAL_STATES, IDENTIFIER, RUN_ID, SHA256, _approved_scope,
                     digest, dump, timestamp, valid_id)
from .ledger_reader import connect_read_only
from .retention_files import inspect_tree, present, remove_tree, require
from .task_retention import retention_elapsed


def _joint(card):
    return (card.get("delivery_scope") or {}).get("joint_task")


def _tables(db):
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def discover(db, runs, state):
    """Use both sides of the binding so damage to a card cannot expose an integration."""
    tasks, protected, members = set(), set(), set()
    grants = {r["card_id"]: r["grant_id"] for r in db.execute("SELECT card_id,grant_id FROM grants")}
    for row in db.execute("SELECT card_id,task_key,content_json FROM cards"):
        try:
            card = json.loads(row["content_json"])
            if _joint(card) is None:
                continue
            snapshot = card["delivery_scope"].get("snapshot")
            if snapshot:
                protected.add(snapshot["run_id"])
        except (TypeError, KeyError, AttributeError, ValueError):
            pass
        tasks.add(row["task_key"])
        members.add(grants.get(row["card_id"]))
    for run in runs:
        path = Path(run["workspace_path"])
        if (run["grant_id"] and run["grant_id"] in members
                or any(path.is_relative_to(state / part) for part in ("joint", "team"))):
            protected.add(run["run_id"])
    return sorted(tasks), protected


def _bindings(db, tid):
    cards = []
    for row in db.execute("SELECT * FROM cards WHERE task_key=? COLLATE NOCASE ORDER BY rowid", (tid,)):
        card = json.loads(row["content_json"])
        joint = _joint(card)
        if joint is None:
            continue
        require(digest(row["content_json"]) == row["content_sha256"] and
                row["card_id"] == card["card_id"] and row["repo_root"] == card["repo_root"] and
                tid == joint["task_id"] == row["task_key"] == card["task_key"], "card_mismatch")
        grants = db.execute("SELECT * FROM grants WHERE card_id=?", (row["card_id"],)).fetchall()
        require(len(grants) == int(row["status"] == "APPROVED"), "grant_mismatch")
        grant = grants[0] if grants else None
        if grant:
            _approved_scope(db, grant)
        cards.append((row, card, joint, grant))
    require(cards and valid_id(IDENTIFIER, tid), "invalid_task")
    row, card, joint, grant = cards[0]
    team = joint["version"] == 2 and joint.get("kind") == "team"
    require(team or (joint["version"] == 1 and not joint.get("integrated")), "unknown_origin")
    if team and grant:
        team_plan._parent(db, grant["grant_id"])
    for _, child, link, derived in cards[1:]:
        require(grant and link["joint_card_id"] == row["card_id"]
                and link["joint_card_sha256"] == row["content_sha256"]
                and link["joint_grant_id"] == grant["grant_id"]
                and link["version"] == joint["version"] and child["repo_root"] == card["repo_root"]
                and (link.get("integrated") or team and link["kind"] == "round"), "foreign_card")
        if team:
            require(derived and derived["approval_evidence"] == "derived:" + grant["grant_id"], "foreign_grant")
    if grant and team:
        actual = {r[0] for r in db.execute("SELECT card_id FROM grants WHERE approval_evidence=?",
                                          ("derived:" + grant["grant_id"],))}
        require(actual == {r[0]["card_id"] for r in cards[1:]}, "missing_derived_card")
    return team, cards


def _denied(db, run, grant):
    """Replay the waiting, refusal and terminal refund evidence as one chain."""
    rid = run["run_id"]
    rows = db.execute("""SELECT from_state,to_state,actor,detail_json,ts FROM run_events
                         WHERE run_id=? AND to_state IN ('RUNNING','CANCELLED') ORDER BY id""", (rid,)).fetchall()
    require(run["state"] == "CANCELLED" and run["dispatch_consumed"] == grant["used_dispatches"] == 0
            and run["exit_code"] is None and run["result_sha256"] is None and run["acceptance_status"] == "PENDING"
            and not db.execute("SELECT 1 FROM deliveries WHERE run_id=?", (rid,)).fetchone()
            and len(rows) == 3 and [row["to_state"] for row in rows] == ["RUNNING", "RUNNING", "CANCELLED"]
            and rows[0]["from_state"] == "LAUNCHING" and rows[1]["from_state"] == "RUNNING"
            and rows[1]["actor"] == "adapter" and rows[2]["from_state"] in ("RUNNING", "SUBMISSION_UNKNOWN")
            and rows[2]["ts"] == run["finished_at"], "refund_mismatch")
    waiting, denied, cancelled = (json.loads(row["detail_json"]) for row in rows)
    process, launch = denied["process"], denied["write_launch"]
    require(process["pid"] == run["pid"] and process["identity"] and denied.get("refusal")
            and launch["stage"] == "denied" and launch["containment"] in ("windows-job", "linux-subreaper")
            and waiting == dict(reason=None, refund=False, process=process, conversation_id=None,
                                write_launch=launch | {"stage": "waiting"})
            and cancelled.get("refund") is True and cancelled.get("tree_empty") is True
            and cancelled.get("reason") == "write_release_denied"
            and all(cancelled.get(k) == v for k, v in denied.items()), "refund_mismatch")


def _history(db, run, dates, tables):
    rid = run["run_id"]
    require(run["state"] in EXECUTION_TERMINAL_STATES and run["finished_at"], "run_not_finished")
    dates.extend([run["created_at"], run["finished_at"]])
    rows = db.execute("SELECT ts,to_state FROM run_events WHERE run_id=? ORDER BY id", (rid,)).fetchall()
    require(any(r[1] == run["state"] for r in rows), "run_history_mismatch")
    dates.extend(r[0] for r in rows)
    if "team_dev_containers" in tables:
        for start, end in db.execute("SELECT recorded_at,removed_at FROM team_dev_containers WHERE run_id=?", (rid,)):
            require(end, "container_removal_unconfirmed")
            dates.extend([start, end])
    if "team_dev_results" in tables:
        for row in db.execute("SELECT * FROM team_dev_results WHERE run_id=?", (rid,)):
            require(digest(dump(list(row)[:-1])) == row["result_sha256"], "self_test_changed")
            dates.append(row["recorded_at"])
    delivery = db.execute("SELECT * FROM deliveries WHERE run_id=?", (rid,)).fetchone()
    events = delivery_ledger._events(db, delivery["delivery_id"]) if delivery else []
    if delivery:
        require(events and events[0]["kind"] == "sealed" and
                all(e["seq"] == n for n, e in enumerate(events, 1)), "delivery_history_mismatch")
        dates.extend(e["ts"] for e in events)
        checks = [e["kind"] for e in events if e["kind"].startswith("check_")]
        require(checks == ["check_started", "check_finished"] * (len(checks) // 2), "check_pending")
    else:
        require(run["state"] not in ("SUCCEEDED", "DELIVERED"), "missing_delivery")
    return events


def _discussion(db, database, record, dates):
    tid = record["task_id"]
    store = team_discussion.TeamDiscussion(database, tid, record["card_sha256"])
    journal = team_discussion._read(db, store._empty, record["card_sha256"])
    require(journal and not journal.audit.missing_refs, "discussion_incomplete")
    audit = journal.audit
    dates.extend(r["at"] for r in audit.records)
    for processed, closed in db.execute("SELECT processed_at,closed_at FROM team_post_receipts WHERE task_id=?", (tid,)):
        dates.append(processed)
        if closed:
            dates.append(closed)
    # Message/progress summaries share the temporary row with their detail.
    # Keep the verified summary separately without changing the original chain.
    payloads = dict(db.execute("SELECT seq,payload_json FROM team_discussion_payloads WHERE task_id=?", (tid,)))
    messages = []
    for seq, row in enumerate(audit.records, 1):
        summary = row["summary"] if "summary" in row else json.loads(payloads[seq])["summary"]
        messages.append(dict(ref=row["ref"], actor=row["actor"], kind=row["kind"], at=row["at"], summary=summary))
    record.update(discussion=dict(head=asdict(audit.head), messages=messages), payloads=len(payloads))


def _conclusion(db, record, grant, failed, dates, now):
    """Expiry cannot terminate a renewable verification or a pending author decision."""
    end = db.execute("SELECT value FROM schema_meta WHERE key=?", ("card.ended." + record["card_id"],)).fetchone()
    if end:
        dates.append(end[0])
    if not grant:
        require(record["card_status"] == "REJECTED" and end, "approval_pending_or_end_unknown")
        return "rejected"
    closed = grant["status"] in ("CLOSED", "SUPERSEDED")
    if grant["status"] == "SUPERSEDED":
        successor = db.execute("SELECT approved_at FROM grants WHERE grant_id=?", (grant["superseded_by"],)).fetchone()
        require(successor, "missing_successor")
        dates.append(successor[0])
    if grant["status"] == "CLOSED" and not end:
        # Earlier ledgers allowed close only before expiry.
        dates.append(grant["expires_at"])
    if record["decision"]:
        decision = record["decision"]["decision"]
        if decision == "reject":
            require(not record["writeback"], "writeback_conflict")
            return "rejected"
        require(decision == "accept_and_apply" and record["writeback"], "writeback_pending")
        return {"applied": "completed", "rolled_back": "rolled_back", "aborted": "aborted"}[
            record["writeback"]["phase"]]
    require(not record["writeback"], "writeback_conflict")
    if failed:
        return failed
    if closed:
        return grant["status"].lower()
    require(not record["integration_run_id"], "awaiting_acceptance_or_decision")
    require(grant["status"] in ("ACTIVE", "EXHAUSTED", "EXPIRED") and grant["expires_at"] <= now, "task_in_progress")
    dates.append(grant["expires_at"])
    return "expired"


def _assess(db, database, tid, team, cards, now):
    row, card, joint, grant = cards[0]
    record = dict(task_id=tid, kind="team" if team else "joint", card_id=row["card_id"],
                  card_sha256=row["content_sha256"], card_status=row["status"], runs=[],
                  grant_id=grant["grant_id"] if grant else None, integration_run_id=None,
                  decision=None, writeback=None, report_sha256=None)
    if "imports" in joint:
        require(import_context.valid_metadata(joint["imports"]), "invalid_imports")
        record["imports"] = joint["imports"]
    dates, tables = [], _tables(db)
    head, packets, saved = joint_handoff._journal(db, tid)
    if head:
        require(saved["card_sha256"] == record["card_sha256"], "handoff_mismatch")
        record.update(controller_id=head.controller_id, handoff_epoch=head.handoff_epoch)
        for packet, _ in packets:
            dates.append(timestamp(datetime.fromtimestamp(json.loads(packet)["created_at"], UTC)))
    if team:
        _discussion(db, database, record, dates)
    failed = None
    for binding, content, link, auth in cards:
        dates.append(binding["created_at"])
        if not auth:
            continue
        dates.append(auth["approved_at"])
        rows = db.execute("SELECT * FROM runs WHERE grant_id=?", (auth["grant_id"],)).fetchall()
        require(len(rows) <= 1 and sum(r["dispatch_consumed"] for r in rows) == auth["used_dispatches"],
                "dispatch_history_mismatch")
        for run in rows:
            rid = run["run_id"]
            require(rid == content["delivery_scope"]["snapshot"]["run_id"]
                    and run["workspace_path"] == content["workspace_path"] and run["repo_root"] == card["repo_root"]
                    and run["template"] == "delegate-implement" and run["workspace_kind"] == "disposable_worktree"
                    and run["task_sha256"] == content["task_sha256"], "run_mismatch")
            events = _history(db, run, dates, tables)
            if run["state_reason"] == "write_release_denied":
                _denied(db, run, auth)
            write = safe_apply._status(db, rid)
            # The project may no longer hold what the backup has, so nobody but the author may remove it.
            require(not write or write["phase"] != "settled", "writeback_settled")
            require(not write or write["phase"] in ("applied", "rolled_back", "aborted"), "writeback_pending")
            integrated = bool(link.get("integrated"))
            record["runs"].append(dict(run_id=rid, state=run["state"], acceptance_status=run["acceptance_status"],
                                       kind="integration" if integrated else "round"))
            if team and not run["dispatch_consumed"]:
                # An unused reservation may have been replaced by a later round.
                require(run["state"] in ("CANCELLED", "FAILED_PRE_SUBMIT") and not events and not write,
                        "refund_mismatch")
                continue
            if run["state"] in ("FAILED", "CANCELLED", "FAILED_PRE_SUBMIT", "ABANDONED"):
                if not (team and run["state_reason"] == "no_change"):
                    failed = "round_failed"
            if team and run["state"] == "DELIVERED" and team_plan.terminal_gate(events):
                failed = "gate_blocked"
            if any(e["kind"] in ("discarded", "invalidated") and e["payload"]["reason"] == "verification_failed"
                   for e in events):
                failed = "acceptance_failed"
            if not integrated:
                require(not write, "unexpected_writeback")
                continue
            require(not record["integration_run_id"], "multiple_integrations")
            record.update(integration_run_id=rid, writeback=write)
            decisions = [e["payload"] for e in events if e["kind"] == "decision"]
            require(len(decisions) <= 1, "decision_conflict")
            if decisions:
                decision = decisions[0]
                expected = "REJECTED" if decision["decision"] == "reject" else "ACCEPTED"
                require(run["acceptance_status"] == expected, "decision_conflict")
                record.update(decision=decision, report_sha256=decision.get("report_sha256"))
            else:
                require(run["acceptance_status"] not in ("ACCEPTED", "REJECTED"), "decision_missing")
    record["stage"] = _conclusion(db, record, grant, failed, dates, timestamp(now))
    instants = [datetime.fromisoformat(s) for s in dates]
    require(all(t.utcoffset() is not None for t in instants), "invalid_time")
    record["last_event_at"] = timestamp(max(instants))
    return record


def reference_time(db, database, card_id, sha, review_id, context_sha, now):
    """A review link must identify the original card, even after task retirement."""
    tid = db.execute("SELECT task_key FROM cards WHERE card_id=?", (card_id,)).fetchone()
    require(tid, "missing_card")
    tid = tid[0]
    team, cards = _bindings(db, tid)
    row, _, joint, grant = cards[0]
    require(row["card_id"] == card_id and row["content_sha256"] == sha
            and import_context.valid_metadata(joint.get("imports"))
            and any(p["review_id"] == review_id and p["context_sha256"] == context_sha
                    for p in joint["imports"]["reviews"]), "review_link_mismatch")
    record = task_archive.lookup(db, tid)
    if record:
        require(record["task_id"] == tid and record["card_id"] == card_id and record["card_sha256"] == sha
                and record["imports"] == joint["imports"], "retired_card_mismatch")
    elif row["status"] == "PROPOSED" and not grant and len(cards) == 1:
        # Only the reference ages out. The proposal itself remains on the ledger.
        return datetime.fromisoformat(row["created_at"])
    else:
        record = _assess(db, database, tid, team, cards, now)
    return datetime.fromisoformat(record["last_event_at"])


def _roots(db, manager, team, cards, record):
    """Reconstruct all deletion roots locally. Card paths are comparisons only."""
    state, tid = manager.database.parent, record["task_id"]
    task = state / ("team" if team else "joint") / (("task-" if team else "pair-") + tid)
    repo = Path(cards[0][1]["repo_root"]).resolve()
    ctrl = cards[0][2]["controller"]
    bindings = [dw.SnapshotBinding(repo, task / "work", manager.root if team else task / "control",
                                   ctrl["run_id"], ctrl["receipt_sha256"])]
    for _, card, link, _ in cards[int(team):]:
        binding = team_plan._binding(card["delivery_scope"])
        folder = ("integration" if team else "integrated-work") if link.get("integrated") else "work"
        require(binding.repo == repo and binding.runs_root == manager.root and binding.worktree_root == task / folder
                and Path(card["workspace_path"]) == binding.workspace, "outside_state")
        if link.get("integrated"):
            review = Path(link["integrated_review_path"])
            require(review.is_relative_to(task / ("reviews" if team else "review-archive"))
                    and ".." not in review.parts, "foreign_review")
        bindings.append(binding)
    ids = {b.run_id.casefold() for b in bindings}
    require(len(ids) == len(bindings) and all(valid_id(RUN_ID, b.run_id) for b in bindings), "shared_run")
    roots = [task, *(manager.root / b.run_id for b in bindings if b.runs_root == manager.root)]
    for member in record["runs"]:
        backup = state / "safe-apply" / member["run_id"]
        if record["writeback"] and member["run_id"] == record["integration_run_id"]:
            roots.append(backup)
        else:
            require(not present(backup), "unconfirmed_backup")
    owners = {r["run_id"] for r in record["runs"]}
    own_cards = {r["card_id"] for r, *_ in cards}

    def disjoint(path):
        path = Path(path).resolve()
        require(all(not root.is_relative_to(path) and not path.is_relative_to(root) for root in roots),
                "shared_or_project_path")

    for path, raw, cid in db.execute("SELECT repo_root,content_json,card_id FROM cards"):
        disjoint(path)
        if cid in own_cards:
            continue
        other = json.loads(raw)
        if other.get("workspace_path"):
            disjoint(other["workspace_path"])
        scope = other.get("delivery_scope") or {}
        other_joint = scope.get("joint_task") or {}
        for ref in (scope.get("snapshot"), other_joint.get("controller"), *other_joint.get("inputs", [])):
            require(not ref or ref.get("run_id", "").casefold() not in ids, "shared_snapshot")
    for rid, path, source in db.execute("SELECT run_id,workspace_path,repo_root FROM runs"):
        disjoint(source)
        if rid not in owners:
            require(rid.casefold() not in ids, "shared_run")
            disjoint(path)
    return roots, bindings


def _children(tree, folder="."):
    return {Path(key).name for key in tree if key != "." and Path(key).parent == Path(folder)}


def _review_files(review, tree, prefix, item, team):
    """Identify foreign paths before the full archive verifiers reject the layout."""
    trees = team_stage.TREES if team else ("controller", "candidate")
    patches = team_stage.PATCHES if team else candidate_review.PATCHES
    expected = {team_stage.RECEIPT if team else candidate_review.RECEIPT, "SEALED",
                *candidate_review.CONTROLS, *patches.values()}
    for role in trees:
        name = role + ".manifest.json"
        expected.add(name)
        expected.update(role + "/" + path for path in candidate_review._document(review, name)["files"])
    for role in team_stage.WORKERS if team else ("worker",):
        receipt = candidate_review._document(review / role, "delivery.receipt.json")
        expected.update(role + "/" + path for path in (*receipt["files"], "delivery.receipt.json", "SEALED"))
    if team and "confirmations" in item:
        for row in item["confirmations"]:
            role = row["participant"]
            require(role in team_stage.WORKERS, "foreign_confirmation")
            base = "confirmations/" + role + "/"
            expected.add(base + "snapshot.receipt.json")
            snapshot = candidate_review._document(review, base + "snapshot.receipt.json")
            expected.update(base + "workspace/" + path for path in snapshot["modes"])
    task_files.known(task_files.files(tree, prefix), expected, prefix)


def _controller_changes(task, tree, binding, reference):
    workspace = binding.workspace.relative_to(task)
    if reference is None:
        reference = dw._load(binding, allow_missing=True)[2]["files"]
    current = task_files.files(tree, workspace)
    changed = current.symmetric_difference(reference)
    for name in current.intersection(reference):
        expected = reference[name]
        size = tree[(workspace / name).as_posix()][2]
        if size != expected["bytes"] or dw._hash(task_files.read(binding.workspace, name)) != expected["sha256"]:
            changed.add(name)
    return dict(controller_changes=sorted(changed)[:20], controller_change_count=len(changed))


def _reviews(task, tree, cards, team, controller):
    """A randomized preflight folder alone is not evidence of ownership."""
    tid = cards[0][0]["task_key"]
    pinned = {Path(link["integrated_review_path"]): link["integrated_review_sha256"]
              for _, _, link, _ in cards if link.get("integrated")}
    folder = "reviews" if team else "review-archive"
    name = team_stage.RECEIPT if team else candidate_review.RECEIPT
    candidates = {}
    reference = None
    latest = None
    for key in _children(tree, folder):
        base = task / folder / key
        if not team and key == tid:
            review = base
        else:
            prefix = base.relative_to(task)
            require(re.fullmatch("[a-f0-9]{32}", key), "無法確認審查目錄 " + prefix.as_posix())
            task_files.known(_children(tree, prefix), {tid}, prefix)
            require(_children(tree, prefix) == {tid}, "缺少審查紀錄 " + prefix.as_posix())
            review = base / tid
        raw = dw._read(review, name, 32 * 1024 * 1024, check_streams=True)
        item = json.loads(raw)
        require(item["task_id"] == tid and item["controller_snapshot_sha256"] == controller.receipt_sha256
                and item["controller_run_id"] == controller.run_id, "foreign_review")
        # A failed preflight may have sealed a candidate before a card could be issued.
        sha = pinned.get(review, dw._hash(raw))
        prefix = review.relative_to(task)
        _review_files(review, tree, prefix, item, team)
        if team:
            team_stage.verify_team_candidate(team_stage.SealedTeamCandidate(review, sha))
        else:
            candidate_review.verify_candidate(candidate_review.SealedCandidate(tid, cards[0][1]["task_sha256"],
                                                                              review, sha))
        manifest = candidate_review._document(review, "candidate.manifest.json")
        candidates[dw._digest(manifest)] = manifest["files"]
        # Prefer the integration card. Without one use the most recent verified preflight seal.
        order = (review in pinned, tree[(prefix / "SEALED").as_posix()][3], key)
        if latest is None or order > latest:
            latest = order
            reference = candidate_review._document(review, "controller.manifest.json")["files"]
    return candidates, reference


def _ownership(db, manager, roots, trees, bindings, record, cards):
    task, team = roots[0], record["kind"] == "team"
    tid = record["task_id"]
    tree = trees[0]
    allowed = ({"work", "integration", "reviews", "preflight", "pair-" + tid} if team else
               {"work", "integrated-work", "review-archive", "control", "acceptance", "decisions",
                "service.json", "staging"})
    task_files.known(_children(tree), allowed)
    pair = Path("pair-" + tid) if team else Path(".")
    if team:
        task_files.known(_children(tree, pair), {"acceptance", "decisions"}, pair)
    else:
        task_files.known(_children(tree, "control"), {"pair.json", bindings[0].run_id}, "control")
        task_files.read(task, "control/pair.json", cards[0][2]["pair_receipt_sha256"])
        task_files.known(_children(tree, "staging"), set(), "staging")
        if "service.json" in tree:
            service = json.loads(dw._read(task, "service.json", 32 * 1024 * 1024, check_streams=True))
            require(all(service[k] == record[k] for k in ("task_id", "card_id", "card_sha256")), "foreign_service")
    for name in _children(tree, pair / "decisions"):
        require(re.fullmatch(r"(?:team|joint)-(?:apply|reject)-[0-9a-f]{16,32}\.json", name),
                "無法確認決定檔 " + (pair / "decisions" / name).as_posix())
        item = json.loads(dw._read(task / pair / "decisions", name, check_streams=True))
        require(item["operation_id"] + ".json" == name and db.execute(
            "SELECT 1 FROM deliveries WHERE run_id=? AND delivery_id=?",
            (record["integration_run_id"], item["delivery_id"])).fetchone(), "foreign_decision")
    for folder in ("work", "integration", "integrated-work"):
        task_files.known(_children(tree, folder), {b.run_id for b in bindings if b.worktree_root == task / folder},
                         folder)
    candidates, reference = _reviews(task, tree, cards, team, bindings[0])
    inventories = dict(zip(roots, trees))
    accepted = {}
    record["snapshot_extra_files"] = 0
    for binding in bindings:
        folder = binding.control.parent
        local = folder in inventories
        inventory = inventories[folder] if local else tree
        prefix = Path("snapshot") if local else binding.control.relative_to(task)
        record["snapshot_extra_files"] += task_files.snapshot(binding, inventory, prefix, task, tree)
        run = next((r for r in record["runs"] if r["run_id"] == binding.run_id), None)
        if not run:
            parent = Path(".") if local else folder.relative_to(task)
            task_files.known(task_files.files(inventory, parent),
                             {"snapshot/" + k for k in task_files.files(inventory, prefix)}, parent)
            continue
        task_files.run_files(db, manager, binding, inventory, accepted)
        sealed = folder / "delivery" / binding.run_id
        if present(sealed):
            manifest = candidate_review._document(sealed, "candidate.manifest.json")
            candidates[dw._digest(manifest)] = manifest["files"]
        process = dw._read(folder, "process.receipt.json", check_streams=True)
        stored = manager._run(db, binding.run_id)
        if stored["state_reason"] == "write_release_denied":
            names = _children(inventory)
            require({"invocation.json", "task.md", "snapshot"} <= names
                    and names <= {"invocation.json", "task.md", "snapshot", "claude.prompt.txt"},
                    "拒絕放行與執行產物不符")
            invocation = json.loads(task_files.read(folder, "invocation.json"))
            proof = manager.write_launch_end_evidence(db, stored)
            require(proof["write_launch"]["stage"] == "denied" and proof["process"]["pid"] == stored["pid"]
                    and invocation["task_sha256"] == stored["task_sha256"]
                    and invocation["snapshot_receipt_sha256"] == binding.receipt_sha256
                    and invocation["workspace_path"] == invocation["cwd"] == str(binding.workspace)
                    and binding.workspace == Path(stored["workspace_path"]), "拒絕放行的啟動紀錄不符")
        elif process:
            evidence = json.loads(process)
            invocation = dw._read(folder, "invocation.json", check_streams=True)
            require(evidence["tree_empty"] is True and evidence["run_id"] == binding.run_id
                    and evidence["task_sha256"] == stored["task_sha256"] and invocation
                    and evidence["invocation_sha256"] == dw._hash(invocation), "process_unconfirmed")
        elif run["state"] == "FAILED" and present(folder / "termination.receipt.json"):
            proof = manager.write_launch_end_evidence(db, stored)
            event = manager._last_event_detail(db, stored, "FAILED")
            require(proof.get("termination_receipt_sha256") and
                    proof["termination_receipt_sha256"] == event.get("termination_receipt_sha256"), "process_unconfirmed")
        else:
            require(run["state"] in ("CANCELLED", "FAILED_PRE_SUBMIT") and
                    not present(folder / "invocation.json"), "process_unconfirmed")
    for folder in ("preflight", pair / "acceptance"):
        for key in _children(tree, folder):
            require(re.fullmatch("[a-f0-9]{32}", key), "unknown_copy: " + str(folder) + "/" + key)
            base = Path(folder) / key
            expected = {"logs", "copy"}
            if folder == "preflight":
                plan = cards[0][2]["integration_acceptance_plan"]
                logs = {test["test_id"] + "." + stream for test in plan for stream in ("stdout", "stderr")}
                task_files.known(task_files.files(tree, base / "logs"), logs, base / "logs")
                require(task_files.files(tree, base / "logs") == logs, "missing_preflight_logs")
                possible = list(candidates.values())
            else:
                expected.add("evidence.json")
                sha = task_files.acceptance(task, tree, base, accepted)
                possible = [candidates[sha]]
            task_files.known(_children(tree, base), expected, base)
            require(_children(tree, base) == expected, "missing_copy")
            actual = task_files.files(tree, base / "copy")
            task_files.known(actual, set().union(*possible), base / "copy")
            require(any(actual == set(manifest) and all(
                dw._hash(task_files.read(task, (base / "copy" / name).as_posix())) == item["sha256"]
                for name, item in manifest.items()) for manifest in possible), "驗收副本與清單不符 " + base.as_posix())
    for root, inventory in zip(roots[1:], trees[1:]):
        if root.parent.name == "safe-apply":
            if inventory:
                plan = safe_apply._backup(root, record["writeback"])
                names = {"plan.json"} | {f"{prefix}-{i}" for prefix in ("old", "new", "backup")
                                         for i in range(len(plan["files"]))}
                names.update(p["stage"] for p in plan["parents"].values() if p["stage"])
                task_files.known(_children(inventory), names)
                task_files.known(task_files.files(inventory), names)
                for i, entry in enumerate(plan["files"]):
                    for label, field in (("old", "before"), ("backup", "before"), ("new", "after")):
                        name = f"{label}-{i}"
                        if name in inventory:
                            task_files.read(root, name, entry[field]["sha256"])
    return reference


def _reports(db, manager, record, saved=None):
    """Reconcile every publication in event order, including superseded acceptances."""
    rid = record["integration_run_id"]
    pins = task_files.pins(db, rid)
    decision_sha = record["report_sha256"]
    if decision_sha:
        require(pins and pins[-1]["report_sha256"] == decision_sha, "決定與最後發布的報告不符")
    else:
        require(record["stage"] not in ("completed", "rolled_back", "aborted"), "missing_report_pin")
    existing = {doc["report_sha256"]: doc for doc in task_archive.documents(saved)}
    documents = []
    for pin in pins:
        sha = pin["report_sha256"]
        require(valid_id(SHA256, sha), "報告雜湊無效")
        document = existing.pop(sha, None)
        if document is None:
            document = json.loads(task_files.read(manager._directory(rid), "joint/" + sha + ".json"))
        receipt = joint_report.verify_report(document)
        require(receipt.get("imports") == record.get("imports"), "報告與匯入參考資料不符")
        require(document["report_sha256"] == sha and
                all(pin[k] == receipt[k] for k in ("acceptance_sha256", "subject_sha256", "plan_sha256", "gate_sha256"))
                and pin["verification_receipt_sha256"] == receipt["acceptance"]["verification_receipt_sha256"]
                and ("discussion_head" not in pin or pin["discussion_head"] == receipt["summary"]["discussion"]["head"]),
                "報告與發布紀錄不符 " + sha)
        documents.append(document)
    require(not existing, "歷史報告缺少發布紀錄")
    if decision_sha:
        require(documents[-1]["receipt"]["acceptance_sha256"] == record["decision"]["acceptance_sha256"],
                "報告與決定的驗收資料不符")
    return documents


def _plan(db, manager, tid, now, days, *, preview=None):
    saved = task_archive.lookup(db, tid)
    require(not saved or saved["cleanup"] == "pending", "already_cleaned")
    team, cards = _bindings(db, tid)
    record = _assess(db, manager.database, tid, team, cards, now)
    require(retention_elapsed(datetime.fromisoformat(record["last_event_at"]), now, days), "not_expired")
    roots, bindings = _roots(db, manager, team, cards, record)
    trees = [inspect_tree(path) for path in roots]
    require(not any(dw._git_alias(Path(key).name) for tree in trees for key in tree), "nested_repository")
    if saved:
        require(all(saved[k] == v for k, v in record.items() if k != "report_sha256"), "task_changed")
        prior = json.loads(db.execute("SELECT manifest FROM task_retirements WHERE task_id=?", (tid,)).fetchone()[0])
        require(len(prior) == len(trees), "tree_changed")
        for old, tree in zip(prior, trees):
            for key, identity in tree.items():
                require(old.get(key) == identity, "清理清單已變動 " + key)
        if "snapshot_extra_files" in saved:
            record["snapshot_extra_files"] = saved["snapshot_extra_files"]
    else:
        reference = _ownership(db, manager, roots, trees, bindings, record, cards)
        if preview is not None:
            preview.update(_controller_changes(roots[0], trees[0], bindings[0], reference))
    task_archive.attach(record, _reports(db, manager, record, saved))
    return record, roots, trees


def _retire(db, record):
    tid = record["task_id"]
    db.execute("PRAGMA secure_delete=ON")
    if record["kind"] == "team":
        db.execute("DELETE FROM team_discussion_payloads WHERE task_id=?", (tid,))
    if "team_dev_results" in _tables(db):
        for run in record["runs"]:
            db.execute("DELETE FROM team_dev_results WHERE run_id=?", (run["run_id"],))
    db.execute("UPDATE task_retirements SET manifest=NULL WHERE task_id=?", (tid,))


def _apply(manager, tid, now, days, expected):
    from .delivery_service import DeliveryService

    with ExitStack() as stack:
        stack.enter_context(joint_handoff._writer(manager, tid))
        if expected["kind"] == "team":
            board = "posts-" + digest(tid)[:48]
            stack.enter_context(joint_handoff._writer(manager, board))
            for run in expected["runs"]:
                key = "dev-" + digest(run["run_id"])[:48]
                if present(manager.database.parent / "joint-locks" / ("writer-" + key + ".lock")):
                    stack.enter_context(joint_handoff._writer(manager, key))
        if expected["writeback"]:
            stack.enter_context(safe_apply._locked(DeliveryService(manager), expected["integration_run_id"]))
        with transaction(manager.database) as db:
            record, roots, trees = _plan(db, manager, tid, now, days)
            require(record == expected, "task_changed")
            db.execute("""CREATE TABLE IF NOT EXISTS task_retirements (
                       task_id TEXT PRIMARY KEY, receipt TEXT NOT NULL, sha256 TEXT NOT NULL, manifest TEXT)""")
            raw = dump(record)
            inserted = db.execute("INSERT OR IGNORE INTO task_retirements VALUES (?,?,?,?)",
                                  (tid, raw, digest(raw), dump(trees))).rowcount
            if not inserted:
                # A pre-upgrade interruption may have saved only the decision. Append
                # missing publications without changing that original receipt.
                prior = task_archive.lookup(db, tid)
                if task_archive.documents(prior) != task_archive.documents(record):
                    db.execute("INSERT INTO schema_meta VALUES (?,?)", ("task.reports." + tid,
                               dump(dict(documents=task_archive.documents(record), receipt_sha256=digest(raw)))))
        # A failure from here leaves the committed receipt and the original inventory for retry.
        with transaction(manager.database) as db:
            require(_plan(db, manager, tid, now, days)[0] == record, "task_changed")
            for root, tree in zip(roots, trees):
                remove_tree(root, tree)
            require(all(not present(path) for path in roots), "delete_failed")
            _retire(db, record)


def process(manager, tasks, *, now, days, apply):
    for tid in tasks:
        entry = dict(task_id=tid, action="keep")
        try:
            with closing(connect_read_only(manager.database)) as db:
                db.execute("BEGIN")
                record, roots, trees = _plan(db, manager, tid, now, days, preview=entry)
            entry.update(stage=record["stage"], last_event_at=record["last_event_at"],
                         run_ids=[r["run_id"] for r in record["runs"]],
                         snapshot_extra_files=record.get("snapshot_extra_files", 0),
                         files=sum(len(v) == 4 for tree in trees for v in tree.values()),
                         bytes=sum(v[2] for tree in trees for v in tree.values() if len(v) == 4))
            if apply:
                _apply(manager, tid, now, days, record)
            entry.update(action="deleted" if apply else "delete")
        except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError, OverflowError,
                RecursionError, sqlite3.Error) as exc:
            entry["reason"] = str(exc) or type(exc).__name__
            if entry["reason"] == "already_cleaned":
                continue
            if apply and "stage" in entry:
                entry.update(reason="delete_failed", delete_error=str(exc))
        yield entry
