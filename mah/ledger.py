"""Offline Grant validation, reservation, and launch bookkeeping."""
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from hmac import compare_digest
import json
from math import isfinite
from os.path import lexists, normcase
from pathlib import Path
import re
from stat import S_ISDIR
from uuid import uuid4

from .adapters.registry import (AGY_WORKTREE_REFUSED, WRITE_PROFILES, can_implement, policy_for, refused_model_reason,
                                workspace_support)
from .db import connect, initialize, transaction

BRAND_NAME = "zMAHarness"
SUGGESTION_CARD_TITLE = f"【{BRAND_NAME} 協作建議】"
TEMPLATE_TIMEOUTS = {"review": 900, "second-opinion": 900, "research": 1200, "delegate-implement": 2700}
TEMPLATES = set(TEMPLATE_TIMEOUTS)
READ_ONLY_TEMPLATES = frozenset({"review", "second-opinion", "research"})
DESKTOP_APPROVAL_EVIDENCE = "codex_desktop_decision"
# A manually approved joint card also covers its one local integration. The integration grant records which.
INHERITED = "inherited:"
# A relay task sends nothing to any model, so no approval is claimed. Its local copy step names the task instead.
RELAY_EVIDENCE = "relay:"
RELAY_WRITER = {"adapter": "fake", "model": "mah-relay", "effort_max": "low"}


def relay_note(task_id):
    return f"mah 的本機紀錄（接力 {task_id}）。沒有送給任何模型，不需要也沒有作者核准"


def relay_record(grant):
    """What every output must say about a relay's local copy step, or None for a real authorization."""
    evidence = grant["approval_evidence"] or ""
    return relay_note(evidence.removeprefix(RELAY_EVIDENCE)) if evidence.startswith(RELAY_EVIDENCE) else None


def without_approval(grant):
    """The table needs approval columns for every row. Never show them for a step that nobody approved."""
    note = relay_record(grant)
    if note is None:
        return grant
    kept = {key: value for key, value in grant.items() if key not in ("approved_at", "approved_via", "approval_evidence")}
    return kept | dict(recorded_at=grant["approved_at"], local_record=note)


DISPATCH_SCOPE_FIELDS = {"timeout_seconds", "workspace_path", "task_sha256"}
BOUND_SCOPE_FIELDS = DISPATCH_SCOPE_FIELDS | {"workspace_identity"}
# Optional: the snapshot commit a Disposable Worktree card was approved for (spec 2e). Old cards lack it.
SNAPSHOT_HEAD_FIELD = "snapshot_head"
SNAPSHOT_HEAD = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max", "ultra")
TERMINAL_STATES = ("SUCCEEDED", "FAILED", "FAILED_PRE_SUBMIT", "CANCELLED", "ABANDONED")
# Execution may be over while delivery verification is still pending. Keep the
# old terminal set for cleanup; DELIVERED assets must never become cleanable.
EXECUTION_TERMINAL_STATES = (*TERMINAL_STATES, "DELIVERED")
REFUND_STATES = {"CANCELLED", "FAILED_PRE_SUBMIT"}
PRE_SUBMIT_REASONS = {"auth_missing", "unknown_flag", "model_not_found", "config_parse_error", "process_not_started"}
AGY_OUTPUT_CONFLICT = "structured_output_conflict"
DELEGATE_TEMPLATE = "delegate-implement"
DELEGATE_DEFERRED = ("目前只有 claude-print 支援委派實作（delegate-implement）。"
                     "codex-exec 只能在 mah joint 或 mah team 以提案式實作")
TRANSITIONS = {
    "RESERVED": {"PREPARED", "CANCELLED"},
    "PREPARED": {"LAUNCHING", "CANCELLED"},
    "LAUNCHING": {"RUNNING", "SUBMISSION_UNKNOWN", "FAILED_PRE_SUBMIT", "CANCELLED"},
    "RUNNING": {"COLLECTING", "TIMED_OUT", "SUBMISSION_UNKNOWN"},
    "COLLECTING": {"SUCCEEDED", "FAILED", "DELIVERED"},
    "DELIVERED": {"SUCCEEDED", "FAILED"},
    "TIMED_OUT": {"COLLECTING", "FAILED", "RUNNING"},
    "SUBMISSION_UNKNOWN": {"COLLECTING", "ABANDONED", "FAILED", "RUNNING"},
}
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
TARGET_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}")
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}-[0-9a-f]{32}")
SHA256 = re.compile(r"[0-9a-f]{64}")
BUSY_QUERY = ("SELECT 1 FROM runs WHERE state NOT IN (" + ",".join("?" for _ in EXECUTION_TERMINAL_STATES)
              + ") AND NOT (template = 'delegate-implement' AND state = 'TIMED_OUT')")
GRANTS_WITH_CARD_HASH = "SELECT grants.*, cards.content_sha256 FROM grants JOIN cards USING (card_id)"


class LedgerError(ValueError):
    """A domain error carrying the exit code defined by the V2 plan."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def grant_failure(grant, now, repo):
    if grant is None or grant["repo_root"] != repo or grant["status"] == "SUPERSEDED":
        return LedgerError(10, "An active grant for this repository is required")
    if grant["status"] in ("CLOSED", "EXPIRED") or grant["expires_at"] <= now:
        return LedgerError(12, "Grant has expired or closed")
    if grant["status"] == "EXHAUSTED" or grant["used_dispatches"] >= grant["max_dispatches"]:
        return LedgerError(11, "Grant has no remaining dispatches")
    return None


@dataclass(frozen=True)
class Limits:
    max_dispatches: int = 5
    ttl_minutes: int = 240
    max_effort: str = "high"

    def __post_init__(self):
        if (type(self.max_dispatches) is not int or self.max_dispatches < 1
                or type(self.ttl_minutes) is not int or self.ttl_minutes < 1
                or self.max_effort not in EFFORT_LEVELS):
            raise ValueError("Invalid Ledger limits")


def utc_now():
    return datetime.now(UTC)


def timestamp(value):
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(text):
    return sha256(text.encode("utf-8")).hexdigest()


def validate_trigger_evidence(evidence):
    message = "委派實作的 T4 trigger_evidence 格式錯誤"
    if not isinstance(evidence, dict) or evidence.keys() != {
            "controller_pool", "worker_pool", "threshold", "snapshot", "evaluated_at"}:
        raise LedgerError(2, message)
    snapshot, threshold = evidence["snapshot"], evidence["threshold"]
    if (evidence["controller_pool"] != "chatgpt" or evidence["worker_pool"] == "chatgpt"
            or not valid_id(TARGET_ID, evidence["worker_pool"]) or type(threshold) is not int
            or not 0 <= threshold <= 100 or not isinstance(snapshot, dict) or snapshot.keys() != {
                "source", "fetched_at", "stale", "window", "used_percent", "resets_at"}):
        raise LedgerError(2, message)
    percent, window = snapshot["used_percent"], snapshot["window"]
    try:
        fetched, reset, evaluated = (datetime.fromisoformat(value) for value in (
            snapshot["fetched_at"], snapshot["resets_at"], evidence["evaluated_at"]))
        valid = (snapshot["source"] == "app_server" and type(snapshot["stale"]) is bool
                 and isinstance(window, str) and window.isprintable() and bool(window.strip())
                 and type(percent) in (int, float) and isfinite(percent) and percent >= threshold
                 and all(moment.tzinfo is not None for moment in (fetched, reset, evaluated))
                 and reset > max(fetched, evaluated))
    except (TypeError, ValueError, OverflowError):
        valid = False
    if not valid:
        raise LedgerError(2, message)


def path_identity(value):
    if not value:
        raise LedgerError(2, "A local path is required")
    return normcase(str(Path(value).resolve()))


def workspace_binding(value):
    """Resolve aliases and identify the physical directory that will be passed to the OS."""
    try:
        path = Path(value).resolve(strict=True)
        info = path.stat()
        if S_ISDIR(info.st_mode) and info.st_ino:
            return {"workspace_path": normcase(str(path)), "workspace_identity": [info.st_dev, info.st_ino]}
    except (OSError, RuntimeError, TypeError, ValueError):
        pass
    raise LedgerError(2, "Worktree must be an identifiable local directory")


def inside_git_workspace(path: Path) -> bool:
    return any(lexists(parent / ".git") for parent in (path, *path.parents))


def require_bound_workspace(value, scope):
    try:
        binding = workspace_binding(value)
    except LedgerError:
        binding = {}
    if any(binding.get(key) != scope[key] for key in ("workspace_path", "workspace_identity")):
        raise LedgerError(10, "Worktree path or directory identity differs from the approved scope")


def bound_scope(content, card_sha256):
    """The Grant scope an approved card binds; snapshot_head joins it only when the card carries one."""
    if _team_kind(content) == "team":
        return {"card_sha256": card_sha256, "delivery_scope": content["delivery_scope"]}
    scope = {key: content[key] for key in BOUND_SCOPE_FIELDS} | {"card_sha256": card_sha256}
    if SNAPSHOT_HEAD_FIELD in content:
        scope[SNAPSHOT_HEAD_FIELD] = content[SNAPSHOT_HEAD_FIELD]
    if 'delivery_scope' in content:
        scope['delivery_scope'] = content['delivery_scope']
    return scope


def check_card_task(content):
    """A single-Worker card that carries its task shows exactly the bytes its approval binds."""
    joint = (content.get("delivery_scope") or {}).get("joint_task")
    if isinstance(joint, dict) and joint.get("version") == 1 and "task" in joint:
        if not isinstance(joint["task"], str) or digest(joint["task"]) != content.get("task_sha256"):
            raise LedgerError(10, "卡片上的任務原文與雜湊不符，沒有核准也沒有派工。請重新出卡")


def _team_kind(content):
    joint = content.get("delivery_scope", {}).get("joint_task")
    if isinstance(joint, dict) and joint.get("version") == 2:
        return joint.get("kind") or "invalid"


def require_dispatch_scope(db, grant, adapter, *, workspace_path, task_sha256, timeout_seconds):
    via, evidence = grant["approved_via"], grant["approval_evidence"]
    policy = policy_for(adapter)
    scope, content = _approved_scope(db, grant) if grant["dispatch_scope_json"] is not None else (None, None)
    if (content and policy.implements_by_proposal and DELEGATE_TEMPLATE in content["allowed_templates"]
            and _team_kind(content) != "team"):
        from .proposal import check_binding
        check_binding(content)
    kind = _team_kind(scope) if scope else None
    if (evidence or "").startswith(INHERITED):
        _inherited_origin(db, content, via, evidence)
    if kind == "team":
        raise LedgerError(10, "團隊授權不能直接派工，請先建立輪次卡或整合卡")
    if kind:
        from .team_plan import require_origin
        require_origin(db, grant)
    elif (evidence or "").startswith(RELAY_EVIDENCE):
        relay = ((content or {}).get("delivery_scope") or {}).get("relay_task") or {}
        if (evidence != RELAY_EVIDENCE + str(relay.get("task_id")) or grant["max_dispatches"] != 1
                or content["allowed_targets"] != [RELAY_WRITER]):
            raise LedgerError(10, "接力的本機紀錄與任務不符")
    elif via == "codex_prompt":
        if evidence != DESKTOP_APPROVAL_EVIDENCE or grant["max_dispatches"] != 1:
            raise LedgerError(10, "Invalid Desktop approval source or dispatch limit")
    elif policy.attended_approval_only and (
            via != "manual_cli" or evidence not in (None, "interactive_terminal_confirmation")):
        raise LedgerError(10, f"Unsupported {adapter} approval source; local window interaction is synthetic-only")
    if scope is None:
        row = db.execute("SELECT content_json FROM cards WHERE card_id=?", (grant["card_id"],)).fetchone()
        if (evidence or "").startswith("derived:") or (row and _team_kind(json.loads(row[0]))):
            raise LedgerError(10, "團隊授權缺少卡片範圍，請重新出卡")
        if policy.requires_dispatch_scope or via == "codex_prompt":
            raise LedgerError(10, "This grant lacks dispatch scope; create and approve a new card")
        return None
    if type(timeout_seconds) is not int or timeout_seconds != scope["timeout_seconds"]:
        raise LedgerError(10, "Timeout differs from the approved scope")
    if not valid_id(SHA256, task_sha256) or not compare_digest(task_sha256, scope["task_sha256"]):
        raise LedgerError(10, "Task SHA-256 differs from the approved scope")
    require_bound_workspace(workspace_path, scope)
    return scope


def _approved_scope(db, grant):
    """Recheck the saved scope against the approved card without touching the filesystem."""
    card = db.execute("SELECT status, content_json, content_sha256 FROM cards WHERE card_id = ?",
                      (grant["card_id"],)).fetchone()
    try:
        scope = json.loads(grant["dispatch_scope_json"])
        content = json.loads(card["content_json"])
        expected_scope = bound_scope(content, card["content_sha256"])
        if (card["status"] != "APPROVED" or digest(card["content_json"]) != card["content_sha256"]
                or dump(scope) != dump(expected_scope)
                or grant["repo_root"] != content["repo_root"]
                or grant["max_dispatches"] != content["max_dispatches"]
                or json.loads(grant["allowed_templates"]) != content["allowed_templates"]
                or json.loads(grant["allowed_targets"]) != content["allowed_targets"]):
            raise ValueError("Grant differs from the approved card")
    except (KeyError, TypeError, ValueError) as exc:
        raise LedgerError(10, "Grant scope no longer matches its approved card") from exc
    return scope, content


def _joint_worker_grant(db, grant_id, card_sha256, now, *, verifying_run=None):
    """Validate the original, already spent authorization inside the caller's write transaction."""
    grant = db.execute("SELECT * FROM grants WHERE grant_id=?", (grant_id,)).fetchone()
    if not grant:
        raise LedgerError(10, "Missing original joint grant")
    # DELIVERED marks the single-use grant exhausted. Reservation already charged the dispatch.
    if grant["status"] != "EXHAUSTED" or grant["superseded_by"] or grant["expires_at"] <= now:
        raise LedgerError(12, "Joint approval expired or closed")
    scope, content = _approved_scope(db, grant)
    try:
        joint = scope["delivery_scope"]["joint_task"]
        run_id = joint["worker"]["run_id"]
        worker = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        deadline = datetime.fromisoformat(grant["approved_at"]) + timedelta(minutes=content["ttl_minutes"])
        if (scope["card_sha256"] != card_sha256 or grant["card_id"] != content["card_id"]
                or grant["max_dispatches"] != 1 or grant["used_dispatches"] != 1
                or grant["expires_at"] != timestamp(deadline)
                or joint["task_id"] != content["task_key"] or not worker or worker["grant_id"] != grant_id
                or worker["repo_root"] != grant["repo_root"] or worker["task_sha256"] != scope["task_sha256"]
                or worker["workspace_path"] != scope["workspace_path"] or not worker["dispatch_consumed"]
                or worker["state"] != ("DELIVERED" if verifying_run else "SUCCEEDED")
                or (verifying_run and run_id != verifying_run) or worker["template"] != DELEGATE_TEMPLATE
                or content["allowed_targets"] != [dict(adapter=worker["adapter"], model=worker["model_requested"],
                                                       effort_max=worker["effort_requested"])]):
            raise ValueError
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise LedgerError(10, "Worker Run or grant differs from the joint approval") from exc
    return grant, joint, scope["task_sha256"]


def _integration_origin(db, scope, repo, now, *, run_id=None):
    """A derived integration card never outlives or widens its Worker's authorization."""
    joint = scope.get("joint_task", {})
    if not {"joint_grant_id", "joint_card_id", "joint_card_sha256"}.intersection(joint):
        return
    grant, original, task_sha = _joint_worker_grant(
        db, joint.get("joint_grant_id"), joint.get("joint_card_sha256"), now,
    )
    try:
        writes = original["controller"]["write_scope"] + original["worker"]["write_scope"]
        if (joint["integrated"] is not True or grant["card_id"] != joint["joint_card_id"]
                or joint["integrated_task_sha256"] != task_sha or grant["repo_root"] != repo
                or (run_id and scope["snapshot"]["run_id"] != run_id)
                or any(joint.get(k) != original.get(k) for k in ("imports", "integration"))
                or any(joint[k] != original[k] for k in ("task_id", "baseline", "shared"))
                or any(joint[k]["write_scope"] != original[k]["write_scope"] for k in ("controller", "worker"))
                or scope["write_scope"] != dict.fromkeys(writes, "modify")
                or sorted(scope["read_scope"]) != sorted(original["shared"])
                or scope["acceptance_plan"] != original["integration_acceptance_plan"]):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise LedgerError(10, "Integration scope differs from the joint approval") from exc
    return grant


def _inherited_origin(db, content, via, evidence):
    """One integration, exactly as listed on the original card, under the original approval's own strength."""
    joint = ((content or {}).get("delivery_scope") or {}).get("joint_task") or {}
    original = db.execute("SELECT g.*, c.content_json FROM grants g JOIN cards c USING(card_id) WHERE grant_id=?",
                          (joint.get("joint_grant_id"),)).fetchone()
    listed = (json.loads(original["content_json"])["delivery_scope"]["joint_task"].get("integration")
              if original else None)
    if (not listed or listed != joint.get("integration") or joint.get("integrated") is not True
            or evidence != INHERITED + original["grant_id"]
            or not via == original["approved_via"] == "manual_cli"
            or original["approval_evidence"] != "interactive_terminal_confirmation"
            or not content["max_dispatches"] == listed["max_runs"] == 1
            or content["timeout_seconds"] != listed["timeout_seconds"]):
        raise LedgerError(10, "整合授權與原共同開發卡不符，沒有執行整合。請重新出卡")


def _require_joint_verification(db, run, evidence, now):
    """The same transaction already checked this Run and inserted its first verification."""
    row = db.execute("SELECT payload_json FROM delivery_events WHERE delivery_id=? AND seq=1 AND kind='sealed'",
                     (evidence["delivery_id"],)).fetchone()
    try:
        sealed = json.loads(row["payload_json"])
        if (sealed["receipt_sha256"] != evidence["receipt_sha256"] or sealed["grant_id"] != run["grant_id"]
                or sealed["task_sha256"] != run["task_sha256"] or not valid_id(SHA256, sealed["card_sha256"])):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise LedgerError(10, "Missing or inconsistent delivery seal") from exc
    card = db.execute("SELECT content_json FROM cards JOIN grants USING(card_id) "
                      "WHERE grant_id=? AND content_sha256=?", (sealed["grant_id"], sealed["card_sha256"])).fetchone()
    if not card or digest(card["content_json"]) != sealed["card_sha256"]:
        raise LedgerError(10, "Delivery no longer matches its approved card")
    scope = json.loads(card["content_json"]).get("delivery_scope", {})
    joint = scope.get("joint_task")
    if _team_kind({"delivery_scope": scope}):
        from .team_plan import verify_run
        verify_run(db, run, sealed, now)
    elif joint and not joint.get("integrated"):
        _joint_worker_grant(db, sealed["grant_id"], sealed["card_sha256"], now, verifying_run=run["run_id"])
    elif joint:
        _integration_origin(db, scope, run["repo_root"], now, run_id=run["run_id"])


def valid_id(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def delegate_deferred(templates, adapters, delivery_scope=None):
    """True when delegate-implement is requested for any Adapter that is not allowed to run it."""
    return DELEGATE_TEMPLATE in templates and any(not can_implement(adapter, delivery_scope) for adapter in adapters)


def expire_grants(db, now):
    db.execute("UPDATE grants SET status = 'EXPIRED' WHERE status = 'ACTIVE' AND expires_at <= ?", (now,))


def execution_busy(db, *, grant=None, parent=None, role=None, ignore=()):
    """Use the caller's transaction. Only one authenticated sibling can share the ledger."""
    active = [row for row in db.execute(BUSY_QUERY.replace("SELECT 1", "SELECT *"), EXECUTION_TERMINAL_STATES)
              if row["run_id"] not in ignore]
    if not active:
        return False
    if len(active) != 1 or active[0]["template"] != DELEGATE_TEMPLATE or not active[0]["dispatch_consumed"]:
        return True
    from .team_plan import WORKERS, parallel_rounds, require_origin

    if grant is not None:
        if not (grant["approval_evidence"] or "").startswith("derived:"):
            return True
        parent, card = require_origin(db, grant)
        joint = card["delivery_scope"]["joint_task"]
        role = joint.get("participant") if joint["kind"] == "round" else None
    if not parent or role not in WORKERS or not parallel_rounds(parent["team"]):
        return True
    run = active[0]
    sibling = db.execute("SELECT * FROM grants WHERE grant_id=? AND approval_evidence=?",
                         (run["grant_id"], "derived:" + parent["grant_id"])).fetchone()
    if not sibling or sibling["used_dispatches"] != 1:
        return True
    _, card = require_origin(db, sibling)
    scope = card["delivery_scope"]
    joint = scope["joint_task"]
    return not (joint["kind"] == "round" and joint.get("participant") in WORKERS
                and joint["participant"] != role and scope["snapshot"]["run_id"] == run["run_id"]
                and card["workspace_path"] == run["workspace_path"] and card["task_sha256"] == run["task_sha256"]
                and run["repo_root"] == parent["repo_root"] and run["workspace_kind"] == "disposable_worktree")


def inactive_team_reservations(db, now, *, failed_grant=None):
    """Only unclaimed team debits whose authorization ended or whose peer failed."""
    rows = db.execute("""
        SELECT r.*, g.dispatch_scope_json, p.grant_id AS parent_id
        FROM runs r JOIN grants g USING(grant_id)
        JOIN grants p ON p.grant_id=substr(g.approval_evidence,9)
        WHERE g.approval_evidence GLOB 'derived:*'
          AND r.state IN ('RESERVED','PREPARED') AND r.dispatch_consumed=1
          AND r.template='delegate-implement' AND r.launched_at IS NULL AND r.pid IS NULL
          AND NOT EXISTS (SELECT 1 FROM run_events e WHERE e.run_id=r.run_id
                          AND e.to_state NOT IN ('RESERVED','PREPARED'))
          AND (g.status IN ('CLOSED','EXPIRED','SUPERSEDED') OR g.expires_at<=?
               OR p.status IN ('CLOSED','EXPIRED','SUPERSEDED') OR p.expires_at<=?
               OR g.approval_evidence=(SELECT approval_evidence FROM grants WHERE grant_id=?))
        """, (now, now, failed_grant))
    stale = {}
    for run in rows:
        scope = json.loads(run["dispatch_scope_json"] or "{}")
        if (_team_kind(scope) in ("round", "integration")
                and scope["delivery_scope"]["joint_task"]["joint_grant_id"] == run["parent_id"]):
            stale[run["run_id"]] = run
    return stale


def event(db, run_id, now, previous, state, detail=None, *, actor="mah"):
    db.execute(
        """INSERT INTO run_events (run_id, ts, from_state, to_state, actor, detail_json)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (run_id, now, previous, state, actor, dump(detail) if detail is not None else None),
    )


def _record_end(db, card_id, now):
    db.execute("INSERT INTO schema_meta VALUES (?,?)", ("card.ended." + card_id, now))


class GrantLedger:
    """Persist the core authorization checks before any worker may be started."""

    def __init__(self, database, *, limits=Limits(), clock=utc_now):
        self.database = Path(database).resolve()
        self.limits = limits
        self.clock = clock
        initialize(self.database)

    def create_card(self, card_id, *, repo_root, task_key, trigger_ids, prepare_mode,
                    allowed_templates, allowed_targets, max_dispatches, ttl_minutes,
                    override_suggestion_limit=False, enabled_adapters=None,
                    timeout_seconds=None, workspace_path=None, task_sha256=None, snapshot_head=None, delivery_scope=None,
                    trigger_evidence=None, controller=None, proposal_task=None):
        if isinstance(delivery_scope, dict) and _team_kind({"delivery_scope": delivery_scope}):
            raise LedgerError(2, "一般出卡不接受團隊任務，請由團隊計畫建立卡片")
        if isinstance(delivery_scope, dict) and "relay_task" in delivery_scope:
            raise LedgerError(2, "一般出卡不接受接力任務，請用 mah relay start")
        if not valid_id(IDENTIFIER, card_id) or not valid_id(IDENTIFIER, task_key):
            raise LedgerError(2, "Invalid card or task identifier")
        if prepare_mode not in ("card", "prep_then_card", "explicit"):
            raise LedgerError(2, "Invalid card preparation mode")
        if (not isinstance(trigger_ids, (list, tuple)) or not trigger_ids
                or any(item not in ("T1", "T2", "T3", "T4", "T5", "T6") for item in trigger_ids)):
            raise LedgerError(2, "A valid trigger is required")
        if (not isinstance(allowed_templates, (list, tuple)) or not allowed_templates
                or any(not isinstance(item, str) or item not in TEMPLATES for item in allowed_templates)):
            raise LedgerError(2, "A valid template scope is required")
        if not isinstance(allowed_targets, (list, tuple)) or not allowed_targets:
            raise LedgerError(2, "A model target is required")
        for target in allowed_targets:
            if (not isinstance(target, dict) or target.keys() != {"adapter", "model", "effort_max"}
                    or not valid_id(TARGET_ID, target["adapter"]) or not valid_id(TARGET_ID, target["model"])
                    or target["effort_max"] not in EFFORT_LEVELS):
                raise LedgerError(2, "Invalid model target")
            refused = refused_model_reason(target["adapter"], target["model"])
            if refused is not None:
                raise LedgerError(2, refused)
            if enabled_adapters is not None and target["adapter"] not in enabled_adapters:
                raise LedgerError(14, "Adapter is not enabled in local settings")
            if EFFORT_LEVELS.index(target["effort_max"]) > EFFORT_LEVELS.index(self.limits.max_effort):
                raise LedgerError(16, "Requested effort exceeds the hard limit")
        if delegate_deferred(allowed_templates, [target["adapter"] for target in allowed_targets], delivery_scope):
            raise LedgerError(2, DELEGATE_DEFERRED)
        t4_delegate = DELEGATE_TEMPLATE in allowed_templates and "T4" in trigger_ids
        if t4_delegate:
            if (tuple(trigger_ids) != ("T4",) or prepare_mode != "card" or delivery_scope is None
                    or [target["adapter"] for target in allowed_targets] != ["claude-print"]):
                raise LedgerError(2, "委派實作的 T4 卡須單獨觸發並綁定單一 claude-print 目標")
            validate_trigger_evidence(trigger_evidence)
        elif trigger_evidence is not None:
            raise LedgerError(2, "trigger_evidence 僅適用於委派實作的 T4 卡")
        if controller is not None and (controller != "claude" or delivery_scope is None
                                       or tuple(trigger_ids) != ("T5",) or prepare_mode != "explicit"):
            raise LedgerError(2, "controller 僅記錄 Claude 主控的 T5 委派實作")
        if delivery_scope is not None or (DELEGATE_TEMPLATE in allowed_templates
                                          and any(target["adapter"] != "fake" for target in allowed_targets)):
            if not t4_delegate and (tuple(trigger_ids) != ("T5",) or prepare_mode != "explicit"):
                raise LedgerError(2, "委派實作僅接受使用者明確要求的 T5 派工")
            if any(target["adapter"] in WRITE_PROFILES for target in allowed_targets):
                version = delivery_scope.get("cli_version") if isinstance(delivery_scope, dict) else None
                if not isinstance(version, str) or not version.strip() or not version.isprintable():
                    raise LedgerError(2, "委派實作須記錄 Worker 的 CLI 版本")
        if snapshot_head is not None and not valid_id(SNAPSHOT_HEAD, snapshot_head):
            raise LedgerError(2, "snapshot_head must be a 40- or 64-digit lowercase commit ID")
        if type(max_dispatches) is not int or type(ttl_minutes) is not int or min(max_dispatches, ttl_minutes) < 1:
            raise LedgerError(2, "Dispatch limit and duration must be positive integers")
        if max_dispatches > self.limits.max_dispatches or ttl_minutes > self.limits.ttl_minutes:
            raise LedgerError(16, "Card exceeds the dispatch or duration hard limit")
        repo = path_identity(repo_root)
        scope = {}
        if any(policy_for(target["adapter"]).requires_dispatch_scope for target in allowed_targets) or any(
            value is not None for value in (timeout_seconds, workspace_path, task_sha256, snapshot_head)
        ):
            if (type(timeout_seconds) is not int
                    or not 1 <= timeout_seconds <= min(TEMPLATE_TIMEOUTS[template] for template in allowed_templates)
                    or not workspace_path or not valid_id(SHA256, task_sha256)):
                raise LedgerError(2, "Card requires a valid timeout_seconds, workspace_path and task_sha256")
            scope = {"timeout_seconds": timeout_seconds, "task_sha256": task_sha256} | workspace_binding(workspace_path)
            if ("worktree" not in workspace_support("agy-print")
                    and any(target["adapter"] == "agy-print" for target in allowed_targets)
                    and (snapshot_head is not None or inside_git_workspace(Path(scope["workspace_path"])))):
                raise LedgerError(17, AGY_WORKTREE_REFUSED)
            if snapshot_head is not None:
                scope[SNAPSHOT_HEAD_FIELD] = snapshot_head
        if delivery_scope is not None:
            if (allowed_templates != ['delegate-implement'] or len(allowed_targets) != 1 or max_dispatches != 1
                    or not scope or not isinstance(delivery_scope, dict)
                    or delivery_scope.get('workspace_format') != 'directory-v1'):
                raise LedgerError(2, '實作交付需要單次、單模板、單目標與純目錄快照')
            scope['delivery_scope'] = delivery_scope
        if t4_delegate:
            scope["trigger_evidence"] = trigger_evidence
        if controller is not None:
            scope["controller"] = controller
        content = {
            "card_id": card_id, "repo_root": repo, "task_key": task_key, "trigger_ids": trigger_ids,
            "prepare_mode": prepare_mode, "allowed_templates": allowed_templates,
            "allowed_targets": allowed_targets, "max_dispatches": max_dispatches, "ttl_minutes": ttl_minutes,
        } | scope
        if delivery_scope and policy_for(allowed_targets[0]["adapter"]).implements_by_proposal:
            from .proposal import check_binding
            check_binding(content, creating=True, task=proposal_task)
        with transaction(self.database) as db:
            return self._insert_card(db, content, timestamp(self.clock()), override=override_suggestion_limit)

    @staticmethod
    def _insert_card(db, data, now, *, override=False, derived=False):
        card_id, repo, task_key = data["card_id"], data["repo_root"], data["task_key"]
        if db.execute("SELECT 1 FROM cards WHERE card_id = ?", (card_id,)).fetchone():
            raise LedgerError(2, "Card ID already exists")
        # Task storage is shared across repositories. Only a new root claims a name.
        joint = data.get("delivery_scope", {}).get("joint_task")
        if isinstance(joint, dict) and joint.get("task_id") and (
                _team_kind(data) == "team" or (joint.get("version") == 1 and not joint.get("integrated"))):
            if joint.get("version") == 1 and joint.get("integration_acceptance_plan"):
                from .acceptance_paths import check
                from .delegate_workspace import _read
                check(joint["integration_acceptance_plan"],
                      [*joint["controller"]["write_scope"], *joint["worker"]["write_scope"]], joint["shared"],
                      lambda path: _read(Path(repo), path))
            check_card_task(data)
            if joint["task_id"] != task_key:
                raise LedgerError(2, "任務代號與卡片不符")
            for row in db.execute("SELECT content_json FROM cards WHERE task_key=? COLLATE NOCASE", (task_key,)):
                other = (json.loads(row[0]).get("delivery_scope") or {}).get("joint_task")
                if (isinstance(other, dict) and other.get("task_id")
                        and other.get("version") in (1, 2) and other["version"] != joint["version"]):
                    raise LedgerError(10, "任務代號已由另一種共同開發任務使用，請改用新代號")
        if not derived and not override:
            proposals = db.execute(
                """SELECT * FROM cards c WHERE repo_root = ? AND task_key = ?
                   AND NOT EXISTS (SELECT 1 FROM grants g WHERE g.card_id=c.card_id
                                   AND g.approval_evidence GLOB 'derived:*')""", (repo, task_key),
            )
            if (isinstance(joint, dict) and joint.get("version") == 1 and joint.get("integrated") is True
                    and joint.get("joint_card_id")):
                from .team_plan import unrelated_team_card

                # Legacy collisions must not consume the original task's second proposal.
                proposals = (row for row in proposals if not unrelated_team_card(row, joint["joint_card_id"]))
            if next(proposals, None) is not None and next(proposals, None) is not None:
                raise LedgerError(2, "Task already has two proposals; --override-suggestion-limit is required")
        content = dump(data)
        content_hash = digest(content)
        db.execute(
            """INSERT INTO cards (card_id, created_at, repo_root, task_key, trigger_ids, prepare_mode,
                                  content_json, content_sha256, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (card_id, now, repo, task_key, dump(data["trigger_ids"]), data["prepare_mode"],
             content, content_hash, "APPROVED" if derived else "PROPOSED"),
        )
        if joint and "imports" in joint and "joint_card_id" not in joint:
            from .import_context import resolve
            database = Path(db.execute("PRAGMA database_list").fetchone()[2])
            resolve(database, joint["imports"], link=(card_id, content_hash), now=datetime.fromisoformat(now))
        return content_hash

    def get_card(self, card_id):
        with closing(connect(self.database)) as db:
            return db.execute("SELECT * FROM cards WHERE card_id = ?", (card_id,)).fetchone()

    def reject_card(self, card_id):
        with transaction(self.database) as db:
            if not db.execute(
                "UPDATE cards SET status = 'REJECTED' WHERE card_id = ? AND status = 'PROPOSED'",
                (card_id,),
            ).rowcount:
                raise LedgerError(2, "Card is not pending")
            _record_end(db, card_id, timestamp(self.clock()))

    def _approval_card(self, db, card_id, content_sha256, via, *, window=False):
        allowed = ("windows_gui",) if window else ("manual_cli", "codex_prompt")
        if via not in allowed:
            raise LedgerError(10, "Unsupported approval source")
        if not valid_id(SHA256, content_sha256):
            raise LedgerError(10, "Card hash is missing or invalid")
        card = db.execute("SELECT * FROM cards WHERE card_id = ?", (card_id,)).fetchone()
        if card is None or card["status"] != "PROPOSED":
            raise LedgerError(10, "Card is not pending approval")
        if not (compare_digest(card["content_sha256"], content_sha256)
                and compare_digest(digest(card["content_json"]), content_sha256)):
            raise LedgerError(10, "Card hash does not match")
        content = json.loads(card["content_json"])
        check_card_task(content)
        joint = content.get("delivery_scope", {}).get("joint_task", {})
        if joint and "imports" in joint:
            from .import_context import resolve
            if window:
                raise LedgerError(10, "引用匯入紀錄的卡片請使用對話或互動終端核准")
            resolve(self.database, joint["imports"])
        if _team_kind(content):
            from .team_plan import validate_team
            if window or _team_kind(content) != "team":
                raise LedgerError(10, "請只在對話或終端核准完整的團隊卡，衍生卡不另核准")
            validate_team(content, self.limits)
            if any(card[k] != content[k] for k in ("repo_root", "task_key", "card_id")):
                raise LedgerError(10, "團隊卡識別資料不符，請重新出卡")
            return card
        if isinstance(joint, dict) and joint.get("integrated") and "joint_grant_id" in joint:
            original = db.execute("SELECT approved_via, card_id FROM grants WHERE grant_id=?",
                                  (joint["joint_grant_id"],)).fetchone()
            if not original or original["card_id"] != joint.get("joint_card_id"):
                raise LedgerError(10, "整合卡與原共同開發授權不符")
            if original["approved_via"] != "codex_prompt" and via != "manual_cli":
                raise LedgerError(10, "原共同開發卡由終端核准，整合卡也必須使用 manual_cli")
        # A card stored before delegate-implement was deferred is refused at approval.
        if delegate_deferred(content["allowed_templates"], [target["adapter"] for target in content["allowed_targets"]],
                             content.get("delivery_scope")):
            raise LedgerError(10, DELEGATE_DEFERRED)
        if DELEGATE_TEMPLATE in content["allowed_templates"] and any(
                policy_for(t["adapter"]).implements_by_proposal for t in content["allowed_targets"]):
            from .proposal import check_binding
            check_binding(content)
        if SNAPSHOT_HEAD_FIELD in content and (not BOUND_SCOPE_FIELDS <= content.keys()
                                                or not valid_id(SNAPSHOT_HEAD, content[SNAPSHOT_HEAD_FIELD])):
            raise LedgerError(10, "Card snapshot_head is invalid; create a new card")
        if BOUND_SCOPE_FIELDS <= content.keys():
            require_bound_workspace(content["workspace_path"], content)
        elif BOUND_SCOPE_FIELDS & content.keys() or any(
            policy_for(target["adapter"]).requires_dispatch_scope for target in content["allowed_targets"]
        ):
            raise LedgerError(10, "Card lacks a complete dispatch scope; create a new card")
        if via == "codex_prompt" and (content["max_dispatches"] != 1 or not BOUND_SCOPE_FIELDS <= content.keys()):
            raise LedgerError(10, "Desktop approval requires a fully scoped single-dispatch card")
        if window and (content["max_dispatches"] != 1 or not BOUND_SCOPE_FIELDS <= content.keys()
                       or any(not policy_for(target["adapter"]).window_approval
                              for target in content["allowed_targets"])):
            raise LedgerError(10, "核准視窗僅接受已綁定範圍的單次 Fake Adapter 卡片")
        return card

    def approval_candidate(self, card_id, content_sha256, *, via):
        with closing(connect(self.database)) as db:
            return self._approval_card(db, card_id, content_sha256, via)

    def approve(self, card_id, content_sha256, *, via, evidence=None):
        """Record a trusted Controller decision or the existing terminal confirmation."""
        expected = DESKTOP_APPROVAL_EVIDENCE if via == "codex_prompt" else "interactive_terminal_confirmation"
        if evidence not in (None, expected):
            raise LedgerError(2, "Invalid approval evidence")
        if via == "codex_prompt":
            evidence = DESKTOP_APPROVAL_EVIDENCE
        return self._record_approval(card_id, content_sha256, via, evidence)

    def inherit_integration(self, card_id, content_sha256):
        """Grant the integration that a terminal-approved joint card already lists. No new consent is recorded."""
        card = self.get_card(card_id)
        joint = json.loads(card["content_json"])["delivery_scope"]["joint_task"] if card else {}
        return self._record_approval(card_id, content_sha256, "manual_cli",
                                     INHERITED + str(joint.get("joint_grant_id")))

    def _check_window_scope(self, card):
        content = json.loads(card["content_json"])
        state = self.database.parent
        repo = Path(content["repo_root"])
        workspace = Path(content["workspace_path"])
        runs = state / "runs"
        if (not repo.is_relative_to(state) or repo == state or repo.is_relative_to(runs)
                or any((parent / ".git").exists() for parent in (repo, *repo.parents))
                or workspace.parent.parent != runs or workspace.name != "workspace"
                or not valid_id(RUN_ID, workspace.parent.name)):
            raise LedgerError(10, "核准視窗須使用獨立的合成來源及 Fake Adapter 工作目錄")

    def _window_candidate(self, card_id, content_sha256):
        with closing(connect(self.database)) as db:
            card = self._approval_card(db, card_id, content_sha256, "windows_gui", window=True)
            self._check_window_scope(card)
            return card

    def _record_window_decision(self, card_id, content_sha256, *, reject, check_deadline):
        return self._record_approval(card_id, content_sha256, "windows_gui", "local_window_interaction",
                                     window=True, reject=reject, check_deadline=check_deadline)

    def _record_approval(self, card_id, content_sha256, via, evidence, *,
                         window=False, reject=False, check_deadline=None):
        with transaction(self.database) as db:
            card = self._approval_card(db, card_id, content_sha256, via, window=window)
            if window:
                self._check_window_scope(card)
                check_deadline()
            if reject:
                db.execute("UPDATE cards SET status = 'REJECTED' WHERE card_id = ?", (card_id,))
                _record_end(db, card_id, timestamp(self.clock()))
                return None
            content = json.loads(card["content_json"])
            scope = None
            if BOUND_SCOPE_FIELDS <= content.keys() or _team_kind(content) == "team":
                scope = bound_scope(content, content_sha256)
            now = self.clock()
            approved = timestamp(now)
            expires = timestamp(now + timedelta(minutes=content["ttl_minutes"]))
            grant_id = uuid4().hex
            expire_grants(db, approved)
            original = _integration_origin(db, content.get("delivery_scope", {}), content["repo_root"], approved)
            if (evidence or "").startswith(INHERITED):
                _inherited_origin(db, content, via, evidence)
            if original:
                expires = min(expires, original["expires_at"])
            db.execute(
                """UPDATE grants SET status = 'SUPERSEDED', superseded_by = ?
                   WHERE repo_root = ? AND status = 'ACTIVE'""",
                (grant_id, content["repo_root"]),
            )
            db.execute(
                """INSERT INTO grants (grant_id, card_id, repo_root, status, approved_at, approved_via,
                                       approval_evidence, expires_at, allowed_templates, allowed_targets,
                                       max_dispatches, dispatch_scope_json)
                   VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?)""",
                (grant_id, card_id, content["repo_root"], approved, via, evidence, expires,
                 dump(content["allowed_templates"]), dump(content["allowed_targets"]), content["max_dispatches"],
                 dump(scope) if scope else None),
            )
            self._cancel_inactive_teams(db, approved)
            db.execute("UPDATE cards SET status = 'APPROVED' WHERE card_id = ?", (card_id,))
        return grant_id

    def get_grant(self, grant_id):
        with transaction(self.database) as db:
            expire_grants(db, timestamp(self.clock()))
            return db.execute(GRANTS_WITH_CARD_HASH + " WHERE grant_id = ?", (grant_id,)).fetchone()

    def list_grants(self):
        with transaction(self.database) as db:
            expire_grants(db, timestamp(self.clock()))
            return db.execute(GRANTS_WITH_CARD_HASH + " ORDER BY approved_at, grant_id").fetchall()

    def _cancel_inactive_teams(self, db, now, *, failed_grant=None):
        for run in inactive_team_reservations(db, now, failed_grant=failed_grant).values():
            self._transition(db, run, "CANCELLED", reason="team_stopped_before_launch")

    def clear_inactive_teams(self):
        with transaction(self.database) as db:
            self._cancel_inactive_teams(db, timestamp(self.clock()))

    def close(self, grant_id):
        with transaction(self.database) as db:
            now = timestamp(self.clock())
            if not db.execute(
                "UPDATE grants SET status = 'CLOSED' WHERE grant_id = ? AND status = 'ACTIVE' AND expires_at > ?",
                (grant_id, now),
            ).rowcount:
                raise LedgerError(12, "Grant is not active")
            card_id = db.execute("SELECT card_id FROM grants WHERE grant_id=?", (grant_id,)).fetchone()[0]
            _record_end(db, card_id, now)
            self._cancel_inactive_teams(db, now)

    def get_run(self, run_id):
        with closing(connect(self.database)) as db:
            return db.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()

    def check_and_reserve(self, grant_id, run_id, *, repo_root, template, adapter, model, effort,
                          workspace_kind, workspace_path, task_sha256, timeout_seconds=None):
        if not valid_id(RUN_ID, run_id) or not valid_id(SHA256, task_sha256):
            raise LedgerError(2, "Invalid run ID or task hash")
        if workspace_kind not in ("read_only", "worktree", "disposable_worktree", "gui_fixed"):
            raise LedgerError(2, "Invalid workspace kind")
        repo, workspace = path_identity(repo_root), path_identity(workspace_path)
        with transaction(self.database) as db:
            now = timestamp(self.clock())
            expire_grants(db, now)
            self._cancel_inactive_teams(db, now)
            grant = db.execute("SELECT * FROM grants WHERE grant_id = ?", (grant_id,)).fetchone()
            failure = self._reservation_failure(db, grant, now, run_id, repo, template, adapter, model, effort)
            if failure is None:
                try:
                    scope = require_dispatch_scope(db, grant, adapter, workspace_path=workspace_path,
                                                   task_sha256=task_sha256, timeout_seconds=timeout_seconds)
                    joint = (scope or {}).get("delivery_scope", {}).get("joint_task", {})
                    if joint and "imports" in joint and not joint.get("integrated"):
                        from .import_context import resolve
                        resolve(self.database, joint["imports"])
                    if scope and _team_kind(scope):
                        from .team_plan import check_reservation
                        check_reservation(db, grant, now, run_id, workspace_kind, adapter, model, effort)
                    elif scope:
                        _integration_origin(db, scope.get("delivery_scope", {}), repo, now, run_id=run_id)
                except LedgerError as exc:
                    failure = exc
            if failure is None:
                db.execute("UPDATE grants SET used_dispatches = used_dispatches + 1 WHERE grant_id = ?", (grant_id,))
                db.execute(
                    """INSERT INTO runs (run_id, grant_id, template, adapter, model_requested, effort_requested,
                                         state, repo_root, workspace_kind, workspace_path, task_sha256, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, 'RESERVED', ?, ?, ?, ?, ?)""",
                    (run_id, grant_id, template, adapter, model, effort, repo,
                     workspace_kind, workspace, task_sha256, now),
                )
                event(db, run_id, now, None, "RESERVED")
        if failure is not None:
            raise failure
        return run_id

    @staticmethod
    def _reservation_failure(db, grant, now, run_id, repo, template, adapter, model, effort):
        failure = grant_failure(grant, now, repo)
        # Scope and duplicate Run ID errors take precedence over exhaustion.
        if failure is not None and failure.code != 11:
            return failure
        templates = json.loads(grant["allowed_templates"])
        targets = json.loads(grant["allowed_targets"])
        # A Grant approved before delegate-implement was deferred cannot reserve it.
        scope = json.loads(grant["dispatch_scope_json"] or "{}").get("delivery_scope")
        if delegate_deferred([template], [adapter], scope):
            return LedgerError(10, DELEGATE_DEFERRED)
        if template not in templates or effort not in EFFORT_LEVELS or not any(
            target["adapter"] == adapter and target["model"] == model
            and EFFORT_LEVELS.index(effort) <= EFFORT_LEVELS.index(target["effort_max"])
            for target in targets
        ):
            return LedgerError(10, "Request is outside the grant scope")
        if db.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone():
            return LedgerError(2, "Run ID has already been reserved")
        if failure is not None:
            return failure
        if execution_busy(db, grant=grant):
            return LedgerError(13, "Another run is still active")
        return None

    def transition(self, run_id, expected, state, *, reason=None):
        """Transition existing offline callers; evidence-bearing steps use RunManager."""
        if state in ("RUNNING", "COLLECTING", "SUCCEEDED", "DELIVERED"):
            raise LedgerError(20, "Run Manager evidence is required")
        if reason is not None and state != "FAILED_PRE_SUBMIT":
            raise LedgerError(2, "This transition does not accept a reason")
        with transaction(self.database) as db:
            run = db.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if run is None or run["state"] != expected:
                raise LedgerError(20, "Run is missing or has already changed state")
            self._transition(db, run, state, reason=reason)

    def _transition(self, db, run, state, *, reason=None, evidence=None, pid=None,
                    conversation_id=None, exit_code=None, result_sha256=None, at=None):
        expected = run["state"]
        if run['template'] == 'delegate-implement' and state == 'SUCCEEDED' and expected != 'DELIVERED':
            raise LedgerError(30, '實作交付必須先 DELIVERED 再驗收')
        if state == "DELIVERED" or (expected == "DELIVERED" and state in {"SUCCEEDED", "FAILED"}):
            from .delivery_ledger import require_run_evidence
            require_run_evidence(db, run, state, evidence)
        replaying_output = (
            expected == "FAILED" and state == "COLLECTING" and reason == "agy_output_recollected"
            and policy_for(run["adapter"]).replays_structured_output and run["state_reason"] == AGY_OUTPUT_CONFLICT
            and run["acceptance_status"] == "PENDING" and run["result_sha256"] is None
            and run["exit_code"] == 0 and run["dispatch_consumed"] == 1
            and valid_id(SHA256, result_sha256)
            and valid_id(SHA256, (evidence or {}).get("agy_replay_sha256"))
        )
        delegate_launch_failure = (run["template"] == DELEGATE_TEMPLATE and state == "FAILED"
                                   and expected in {"LAUNCHING", "LAUNCHED", "RUNNING"})
        refused_write = (run["template"] == DELEGATE_TEMPLATE and expected in ("RUNNING", "SUBMISSION_UNKNOWN")
                         and state == "CANCELLED" and reason == "write_release_denied"
                         and (evidence or {}).get("tree_empty") is True
                         and evidence.get("write_launch", {}).get("stage") == "denied"
                         and evidence.get("process", {}).get("pid") == run["pid"])
        if refused_write:
            launches = db.execute("""SELECT detail_json FROM run_events WHERE run_id=? AND to_state='RUNNING'
                                     ORDER BY id""", (run["run_id"],)).fetchall()
            launch = evidence["write_launch"]
            waiting = dict(process=evidence["process"], conversation_id=None, write_launch=launch | {"stage": "waiting"})
            refused_write = (len(launches) == 2 and launch.get("containment") in ("windows-job", "linux-subreaper")
                             and bool(evidence.get("refusal"))
                             and json.loads(launches[0][0]) == {"reason": None, "refund": False} | waiting
                             and json.loads(launches[1][0]) | {"tree_empty": True} == evidence)
        if state not in TRANSITIONS.get(expected, ()) and not (
                replaying_output or delegate_launch_failure or refused_write):
            raise LedgerError(20, "Invalid run transition")
        if state == "FAILED_PRE_SUBMIT" and reason not in PRE_SUBMIT_REASONS:
            raise LedgerError(20, "Known pre-submit evidence is required for a refund")
        # The shared CLI Worker base binds "capture_sha256"; agy-print keeps its historical key.
        if state == "FAILED_PRE_SUBMIT" and reason == "process_not_started" and (
            not policy_for(run["adapter"]).refunds_unstarted_process
            or not valid_id(SHA256, (evidence or {}).get("capture_sha256") or (evidence or {}).get("agy_capture_sha256"))
        ):
            raise LedgerError(20, "Local process failure requires a bound agy capture")
        if (state == "CANCELLED" and expected == "LAUNCHING"
                and (not policy_for(run["adapter"]).gui_submission or reason != "gui_not_submitted")):
            raise LedgerError(20, "A GUI launch needs explicit not-submitted evidence")
        refund = state in REFUND_STATES
        finished = state in EXECUTION_TERMINAL_STATES or (run["template"] == DELEGATE_TEMPLATE and state == "TIMED_OUT")
        if refund and not run["dispatch_consumed"]:
            raise LedgerError(20, "Run debit was already returned")
        now = at or timestamp(self.clock())
        run_id = run["run_id"]
        if expected == "DELIVERED" and state == "SUCCEEDED":
            # Failure rolls back both the verified event and the Run. Local renewals leave SUCCEEDED intact.
            _require_joint_verification(db, run, evidence, now)
        if reason == "no_change" and run["template"] == DELEGATE_TEMPLATE:
            row = db.execute("SELECT approval_evidence FROM grants WHERE grant_id=?", (run["grant_id"],)).fetchone()
            if row and (row[0] or "").startswith("derived:") and not (
                expected == "COLLECTING" and state == "FAILED"
                and valid_id(SHA256, (evidence or {}).get("no_change_execution_sha256"))
            ):
                raise LedgerError(20, "沒有本輪未改檔的收集證據，請重新收集或記錄實際失敗原因")
        changed = db.execute(
            """UPDATE runs SET state = ?, state_reason = ?,
               launched_at = COALESCE(?, launched_at),
               finished_at = CASE WHEN ? THEN NULL ELSE COALESCE(finished_at, ?) END,
               dispatch_consumed = ?, pid = COALESCE(?, pid), conversation_id = COALESCE(?, conversation_id),
               exit_code = COALESCE(?, exit_code), result_sha256 = COALESCE(?, result_sha256)
               WHERE run_id = ? AND state = ?""",
            (state, reason, now if state == "LAUNCHING" else None, replaying_output,
             now if finished else None, 0 if refund else run["dispatch_consumed"],
             pid, conversation_id, exit_code, result_sha256, run_id, expected),
        ).rowcount
        if not changed:
            raise LedgerError(20, "Run has already changed state")
        if refund and not db.execute(
            "UPDATE grants SET used_dispatches = used_dispatches - 1 WHERE grant_id = ? AND used_dispatches > 0",
            (run["grant_id"],),
        ).rowcount:
            raise LedgerError(20, "Run debit could not be returned")
        expire_grants(db, now)
        detail = {"refund": refund, "reason": reason} | (evidence or {})
        if refund:
            grant = db.execute("SELECT max_dispatches FROM grants WHERE grant_id = ?", (run["grant_id"],)).fetchone()
            if (
                grant is not None
                and (grant["max_dispatches"] == 1 or policy_for(run["adapter"]).closes_grant_on_refund)
                and db.execute(
                    """UPDATE grants SET status = 'CLOSED'
                       WHERE grant_id = ? AND status = 'ACTIVE'""",
                    (run["grant_id"],),
                ).rowcount
            ):
                detail["grant_closed"] = True
        if exit_code is not None:
            detail["exit_code"] = exit_code
        if result_sha256 is not None:
            detail["result_sha256"] = result_sha256
        event(db, run_id, now, expected, state, detail)
        if finished and not refund:
            db.execute(
                """UPDATE grants SET status = 'EXHAUSTED'
                   WHERE grant_id = ? AND status = 'ACTIVE' AND used_dispatches = max_dispatches""",
                (run["grant_id"],),
            )
        if (run["template"] == DELEGATE_TEMPLATE and state in ("FAILED", "TIMED_OUT", "SUBMISSION_UNKNOWN")
                and reason != "no_change"):
            # A sibling can be parked at PREPARED after its dispatch process exited.
            # Claimed launchers must still prove refusal and tree emptiness themselves.
            self._cancel_inactive_teams(db, now, failed_grant=run["grant_id"])
