"""Offline run lifecycle. This module never starts or reattaches a worker."""
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import datetime
from errno import EACCES, ENOENT, ENOEXEC
from hashlib import sha256
import json
from os import getpid
from os.path import lexists
from pathlib import Path
from stat import S_ISREG
from subprocess import TimeoutExpired

from .adapters.registry import WRITE_PROFILES, can_implement, policy_for
from .atomic_io import atomic_write
from .catalog import load_catalog
from .context_bundle import _head, bundle_manifest
from .db import connect, transaction
from .executable_path import refuse_inside_roots
from .ledger import (READ_ONLY_TEMPLATES, BUSY_QUERY, RELAY_WRITER, RUN_ID, SHA256, SNAPSHOT_HEAD_FIELD, TARGET_ID, TEMPLATE_TIMEOUTS,
                     EXECUTION_TERMINAL_STATES as TERMINAL_STATES,
                     LedgerError, _approved_scope, _team_kind, dump, event, execution_busy, grant_failure, path_identity,
                     relay_record, require_dispatch_scope, timestamp, valid_id)
from .process_identity import probe_process
from .worker_result import annotate

RESULT_STATES = {"RUNNING", "TIMED_OUT", "SUBMISSION_UNKNOWN", "COLLECTING"}
# States a resolve call may recover a Worker result from; that result takes priority over the action.
RECOVERABLE_STATES = ("SUBMISSION_UNKNOWN", "TIMED_OUT")
RECOVERED_NOTICE = ("已救回結果，Run 停在 COLLECTING 等待驗收（mah verify）；這次沒有標記失敗或放棄。"
                    "需要的話再執行一次 mah resolve {run_id} --mark-failed --reason \"<原因>\"")
COLLECTING_ABANDON_NOTICE = ("Run 已有 Worker 結果，處於 COLLECTING，--abandon 不適用，狀態沒有改變。"
                             "請以 mah verify 驗收，或執行 mah resolve {run_id} --mark-failed --reason \"<原因>\"")


class WriteReleaseDenied(LedgerError):
    """A committed refusal, distinct from an ambiguous launcher error."""


def _read(path):
    if path.is_symlink():
        raise OSError("Run artifacts must not be symbolic links")
    return path.read_bytes()


def _publish(path, content):
    try:
        if path.is_symlink():
            raise OSError("Run artifacts must not be symbolic links")
        with path.open("rb") as source:
            previous = source.read(len(content) + 1)
    except FileNotFoundError:
        atomic_write(path, content)
    else:
        if previous != content:
            raise FileExistsError(f"Run artifact already contains different bytes: {path.name}")


def _bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")


def _definite_spawn_error(errno, winerror):
    return ((type(errno) is int and errno in (ENOENT, EACCES, ENOEXEC))
            or (type(winerror) is int and winerror in (2, 3, 5, 193)))


def _write_tree_is_empty(marker):
    try:
        info = marker.lstat()
    except OSError:
        return False
    return S_ISREG(info.st_mode) and info.st_size == 0


def check_write_task(task, max_bytes):
    if not isinstance(task, bytes) or not 0 < len(task) <= max_bytes:
        raise LedgerError(16, "實作任務是空檔案或超過設定大小")
    task_text = task.decode("utf-8-sig")
    if "\0" in task_text or not task_text.strip() or bundle_manifest(task) is not None:
        raise LedgerError(2, "實作任務需要非空白的 UTF-8 提示文字")


LEDGER_TEXT_CHARS = 200


def _ledger_text(value):
    """An observed single-line value for the Ledger columns; "unknown", empty or malformed values are NULL."""
    if (not isinstance(value, str) or not value.strip() or value == "unknown" or len(value) > LEDGER_TEXT_CHARS
            or any(ord(character) < 32 or ord(character) == 127 for character in value)):
        return None
    return value


def record_observation(db, run_id, observed):
    """Write model_observed and effort_observed once (COALESCE), inside the caller's collect transaction."""
    observed = observed or {}
    model, effort = (_ledger_text(observed.get(key)) for key in ("model_observed", "effort_observed"))
    if model is not None or effort is not None:
        db.execute("""UPDATE runs SET model_observed = COALESCE(model_observed, ?),
                      effort_observed = COALESCE(effort_observed, ?) WHERE run_id = ?""", (model, effort, run_id))


SAVED_EVIDENCE_ERROR_CHARS = 1000
TRUNCATED_MARKER = " …[truncated]… "


def _truncate_error(message, limit=SAVED_EVIDENCE_ERROR_CHARS):
    """Keep the exception type at the head and the file name at the tail, marking the cut."""
    if len(message) <= limit:
        return message
    head = 100
    return message[:head] + TRUNCATED_MARKER + message[-(limit - head - len(TRUNCATED_MARKER)):]


def _result_document(data, run, max_summary_chars):
    try:
        result = json.loads(data.decode("utf-8"))
    except (UnicodeError, ValueError):
        return None
    if (not isinstance(result, dict) or result.keys() != {
        "schema_version", "run_id", "template", "status", "summary",
        "blocked_reason", "open_questions", "template_payload",
    } or result["schema_version"] != "2.0" or result["run_id"] != run["run_id"]
        or result["template"] != run["template"]
        or result["status"] not in ("completed", "partial", "blocked", "failed")
        or not isinstance(result["summary"], str) or len(result["summary"]) > max_summary_chars
        or (result["blocked_reason"] is not None and not isinstance(result["blocked_reason"], str))
        or not isinstance(result["open_questions"], list)
        or any(not isinstance(item, str) for item in result["open_questions"])
        or not isinstance(result["template_payload"], dict)):
        return None
    return result


def _publish_round_posts(directory, capture, raw):
    """Keep the optional posts envelope separate from the strict common result."""
    _publish(directory / "posts.json", raw)
    capture["posts_sha256"] = sha256(raw).hexdigest()


def _decode_round_posts(raw):
    """Reject the complete batch on duplicate keys, retaining one-based post indices."""
    from .adapters.cli_common import _invalid_constant, _unique_fields
    from .team_posts import Notice

    duplicate, found = object(), False

    def unique(pairs):
        nonlocal found
        try:
            return _unique_fields(pairs)
        except ValueError:
            found = True
            return duplicate

    try:
        output = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        return {}, (Notice(0, "invalid_posts"),)
    if found:
        def has_duplicate(post):
            pending = [post]
            while pending:
                value = pending.pop()
                if value is duplicate:
                    return True
                if isinstance(value, list):
                    pending.extend(value)
                elif isinstance(value, dict):
                    pending.extend(value.values())
            return False

        posts = output.get("posts") if isinstance(output, dict) else None
        indices = [i for i, post in enumerate(posts, 1) if has_duplicate(post)] if isinstance(posts, list) else []
        return {}, tuple(Notice(i, "duplicate_key") for i in indices or [0])
    if not isinstance(output, dict) or output.keys() - {"posts"}:
        return {}, (Notice(0, "invalid_posts"),)
    return output, ()


def read_round_output(manager, run_id, *, db):
    """Authenticate posts through either the delivery seal or a no-change Run event."""
    from . import delegate_workspace as dw, delivery_artifact as artifact
    from .delivery_ledger import DeliveryLedger
    from .ledger import _approved_scope

    run = manager._run(db, run_id)
    grant = db.execute("SELECT * FROM grants WHERE grant_id=?", (run["grant_id"],)).fetchone()
    scope, _ = _approved_scope(db, grant)
    if (_team_kind(scope) != "round" or scope["delivery_scope"]["snapshot"]["run_id"] != run_id
            or run["exit_code"] != 0):
        raise LedgerError(20, "只能檢查正常結束的團隊輪次留言")
    directory = manager._directory(run_id)

    def evidence(folder, name):
        raw = dw._read(folder, name, 8 * artifact.MIB, check_streams=True)
        if raw is None:
            raise LedgerError(20, f"缺少團隊輪次證據 {name}，請保留 Run 檢查")
        return raw

    delivery = db.execute("SELECT * FROM deliveries WHERE run_id=?", (run_id,)).fetchone()
    if delivery and run["state"] in ("DELIVERED", "SUCCEEDED"):
        sealed = DeliveryLedger(manager.ledger, manager.root)._seal(delivery)
        receipt = artifact.verify_delivery(sealed)
        capture_raw = evidence(sealed.path / "evidence", "capture.json")
        if sha256(capture_raw).hexdigest() != receipt["capture_sha256"]:
            raise LedgerError(20, "團隊輪次封存證據不符，請保留 Run 檢查")
    elif not delivery and run["state"] == "FAILED" and run["state_reason"] == "no_change":
        detail = manager._last_event_detail(db, run, "FAILED")
        raw = {name: evidence(directory, name) for name in artifact.EVIDENCE_FILES[:-1]}
        binding = artifact.ExecutionBinding(*(sha256(data).hexdigest() for data in raw.values()))
        if dw._digest(asdict(binding)) != detail.get("no_change_execution_sha256"):
            raise LedgerError(20, "未改檔輪次執行證據與帳本不符，請保留 Run 檢查")
        capture_raw = raw["capture.json"]
    else:
        raise LedgerError(20, "缺少正常結束的團隊輪次證據，請檢查 Run 狀態")
    capture = artifact._json(capture_raw)
    posts = evidence(directory, "posts.json")
    if (capture.get("run_id") != run_id or capture.get("task_sha256") != run["task_sha256"]
            or capture.get("posts_sha256") != sha256(posts).hexdigest()):
        raise LedgerError(20, "留言與團隊輪次證據不符，請保留 Run 檢查")
    return _decode_round_posts(posts)


class RunManager:
    def __init__(self, ledger, *, process_probe=probe_process, max_summary_chars=2000, catalog=None):
        self.ledger = ledger
        self.database = ledger.database
        self.root = self.database.parent / "runs"
        self.process_probe = process_probe
        self.max_summary_chars = max_summary_chars
        self.catalog = catalog

    def _directory(self, run_id):
        if not valid_id(RUN_ID, run_id):
            raise LedgerError(2, "Invalid run ID")
        path = self.root / run_id
        if path.resolve() != path:
            raise LedgerError(20, "Run directory must stay within the state directory")
        return path

    @staticmethod
    def _run(db, run_id):
        run = db.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if run is None:
            raise LedgerError(2, "Run does not exist")
        return run

    def _change(self, db, run, state, **details):
        if state == "FAILED" and run["adapter"] == "agy-print":
            # Keep the legacy stderr fallback limited to failures predating this check.
            details["evidence"] = (details.get("evidence") or {}) | {"worker_failure_checked": True}
        self.ledger._transition(db, run, state, **details)
        changed = self._run(db, run["run_id"])
        if state == "FAILED":
            self._record_worker_failure(db, changed)
        return changed

    def _record_worker_failure(self, db, run):
        # The Ledger already chose the timestamp and inserted the event in this transaction.
        transition = db.execute(
            """SELECT id, ts, detail_json FROM run_events WHERE run_id = ? ORDER BY id DESC LIMIT 1""",
            (run["run_id"],),
        ).fetchone()
        try:
            from .worker_failure import WORKER_FAILURE_CLASSIFIER, classify_worker_failure

            catalog = self.catalog
            if catalog is None and run["adapter"] == "agy-print":
                catalog, _warnings = load_catalog()
            failure = classify_worker_failure(
                dict(run, finished_at=transition["ts"]), self._directory(run["run_id"]), catalog=catalog,
            )
            if failure is None:
                return
            record = asdict(failure) | {"classifier": WORKER_FAILURE_CLASSIFIER}
            if failure.reset_source == "estimated":
                # Store the missing reset so derivation can apply its configured estimate.
                record.update(reset_at=None, reset_source=None)
            detail = dump(json.loads(transition["detail_json"]) | {"worker_failure": record})
        except Exception:
            # Classification is optional and must never prevent a FAILED transition.
            return
        db.execute("UPDATE run_events SET detail_json = ? WHERE id = ?", (detail, transition["id"]))

    def prepare(self, run_id, task):
        directory = self._directory(run_id)
        task.decode("utf-8")
        bundle = bundle_manifest(task)
        observed = self.ledger.get_run(run_id)
        delegate = observed is not None and observed["template"] == "delegate-implement"
        if delegate and bundle is None and observed["state"] in ("RESERVED", "PREPARED"):
            if sha256(task).hexdigest() != observed["task_sha256"]:
                raise LedgerError(20, "Task does not match the reservation")
            if observed["state"] == "RESERVED":
                directory.mkdir(parents=True, exist_ok=True)
                _publish(directory / "task.md", task)
            elif self._task_evidence(observed) != "verified":
                raise LedgerError(20, "Published task is missing or changed")
        with transaction(self.database) as db:
            run = self._run(db, run_id)
            if bundle is not None and run["template"] not in READ_ONLY_TEMPLATES:
                raise LedgerError(30, "Context-Bundle requires a read-only analysis template")
            if run["state"] not in ("RESERVED", "PREPARED") or sha256(task).hexdigest() != run["task_sha256"]:
                raise LedgerError(20, "Task does not match the reservation")
            if run["state"] == "PREPARED":
                if not delegate and self._task_evidence(run) != "verified":
                    raise LedgerError(20, "Published task is missing or changed")
                return
            if not delegate:
                directory.mkdir(parents=True, exist_ok=True)
                _publish(directory / "task.md", task)
            self._change(db, run, "PREPARED", reason="task_published")

    def _cancel_stopped_team(self, db, run, grant, now):
        from .team_plan import launch_failure

        failure = launch_failure(db, grant, now)
        if failure is not None:
            self._change(db, run, "CANCELLED", reason="team_stopped_before_launch")
            return failure

    @contextmanager
    def _launch_transaction(self, run_id):
        with transaction(self.database) as db:
            run = self._run(db, run_id)
            grant = db.execute("SELECT * FROM grants WHERE grant_id = ?", (run["grant_id"],)).fetchone()
            now = failure = None
            if run["state"] == "CANCELLED" and run["state_reason"] == "team_stopped_before_launch":
                raise LedgerError(10, "團隊授權已結束或同隊輪次失敗，未啟動的輪次已退回")
            if (run["state"] in ("RESERVED", "PREPARED") and grant
                    and (grant["approval_evidence"] or "").startswith("derived:")):
                now = timestamp(self.ledger.clock())
                failure = self._cancel_stopped_team(db, run, grant, now)
            elif run["template"] == "delegate-implement" and run["state"] == "PREPARED" and grant:
                now = timestamp(self.ledger.clock())
                failure = self._write_failure(db, grant, now, claim=run)
                if failure:
                    self._change(db, run, "CANCELLED", reason="grant_inactive_before_launch",
                                 evidence={"refusal": str(failure)})
            if failure is None:
                yield db, run, grant, now
                return
        # Propagate refusal only after the cancellation and refund commit.
        raise failure

    def claim_launch(self, run_id, *, invocation=None):
        directory = self._directory(run_id)
        observed = self.ledger.get_run(run_id)
        delegate = observed is not None and observed['template'] == 'delegate-implement'
        if delegate:
            grant = self.ledger.get_grant(observed['grant_id'])
            scope = json.loads(grant['dispatch_scope_json']) if grant['dispatch_scope_json'] else None
            if not can_implement(observed['adapter'], (scope or {}).get('delivery_scope')):
                raise LedgerError(10, '正式 Worker 尚未開放實作派工')
            if observed['state'] != 'PREPARED' or self._task_evidence(observed) != 'verified':
                raise LedgerError(20, "A prepared run with an intact task is required")
            self._require_snapshot_head(observed, scope, observed['workspace_path'])
        with self._launch_transaction(run_id) as (db, run, grant, now):
            if run["state"] != "PREPARED" or (not delegate and self._task_evidence(run) != "verified"):
                raise LedgerError(20, "A prepared run with an intact task is required")
            for name in ("DONE", "result.json"):
                try:
                    (directory / name).lstat()
                except FileNotFoundError:
                    continue
                raise LedgerError(20, "Result artifacts already exist; do not launch")
            scope = None
            if (invocation is not None or policy_for(run["adapter"]).requires_dispatch_scope
                    or (grant and grant["dispatch_scope_json"])):
                if (not grant or grant["status"] != "ACTIVE"
                        or grant["expires_at"] <= (now or timestamp(self.ledger.clock()))):
                    raise LedgerError(12, "Grant is no longer active at launch")
                if invocation is None:
                    raise LedgerError(10, "A bound invocation is required to claim launch")
                metadata = json.loads(invocation)
                if ((metadata.get("run_id"), metadata.get("task_sha256")) != (run_id, run["task_sha256"])
                        or path_identity(metadata.get("cwd")) != run["workspace_path"]):
                    raise LedgerError(10, "Invocation differs from the reserved task or worktree")
                scope = require_dispatch_scope(
                    db, grant, run["adapter"], workspace_path=metadata["cwd"], task_sha256=run["task_sha256"],
                    timeout_seconds=metadata.get("timeout_s"),
                )
                if run['template'] != 'delegate-implement':
                    self._require_snapshot_head(run, scope, metadata["cwd"])
                _publish(directory / "invocation.json", invocation)
                # Written once at the claim; receipts are unchanged and terminal Runs are never backfilled.
                version = _ledger_text(metadata.get("cli_version"))
                if version is not None:
                    db.execute("UPDATE runs SET cli_version = COALESCE(cli_version, ?) WHERE run_id = ?",
                               (version, run_id))
            owner = self._process(getpid())
            # Publication and process observation can cross the approval deadline.
            at = timestamp(self.ledger.clock())
            failure = self._write_failure(db, grant, at, claim=run) if delegate else None
            if not failure:
                self._change(db, run, "LAUNCHING", evidence={"process": owner}, at=at)
                return scope
            self._change(db, run, "CANCELLED", reason="grant_inactive_before_launch",
                         evidence={"refusal": str(failure)})
        raise failure

    @staticmethod
    def _require_snapshot_head(run, scope, cwd):
        """A card bound to a snapshot commit launches only on that commit (spec 2e); still PREPARED, so the
        caller cancels the Run and the Grant is refunded."""
        if run['template'] == 'delegate-implement' and scope and 'delivery_scope' in scope:
            from .delegate_workspace import SnapshotBinding, check_snapshot
            binding = scope['delivery_scope']['snapshot']
            snapshot = SnapshotBinding(**{k: Path(v) if k in {'repo', 'worktree_root', 'runs_root'} else v
                                         for k, v in binding.items()})
            if snapshot.run_id != run['run_id'] or path_identity(snapshot.workspace) != run['workspace_path']:
                raise LedgerError(10, '交付快照與保留的 Run 不符')
            check_snapshot(snapshot)
            return
        if not scope or SNAPSHOT_HEAD_FIELD not in scope:
            return
        if run["workspace_kind"] != "disposable_worktree":
            raise LedgerError(10, "snapshot_head only applies to a Disposable Worktree")
        try:
            head = _head(Path(cwd))
        except (OSError, ValueError):
            head = None
        if head != scope[SNAPSHOT_HEAD_FIELD]:
            raise LedgerError(10, "Disposable worktree HEAD differs from the approved snapshot_head")

    def dispatch(self, adapter, *, grant_id, run_id, repo_root, template, model, effort, task,
                 workspace, worktree_root, timeout_s=None, requirements=None):
        """Reserve once, publish the task and synchronously collect through the Adapter."""
        if adapter.manager is not self:
            raise LedgerError(20, "Adapter is bound to a different Run Manager")
        self._directory(run_id)
        policy = policy_for(adapter.id)
        if (template == "delegate-implement" and adapter.id in WRITE_PROFILES
                and (policy.allows_delegate_implement or policy.implements_by_proposal)):
            return self._dispatch_write(adapter, grant_id, run_id, repo_root, model, effort, task,
                                        workspace, worktree_root, timeout_s)
        # Before prepare_invocation, whose --version/--help probe already runs the executable.
        find_executable = getattr(adapter, "find_executable", None)
        if find_executable is not None:
            refuse_inside_roots(find_executable(), (repo_root, workspace, worktree_root, self.root))
        plan = adapter.prepare_invocation(
            run_id=run_id, repo_root=repo_root, template=template, model=model, effort=effort,
            task=task, workspace=workspace, worktree_root=worktree_root,
            timeout_s=timeout_s, requirements=requirements,
        )
        self.ledger.check_and_reserve(
            grant_id, run_id, repo_root=repo_root, template=template, adapter=adapter.id, model=model,
            effort=effort, workspace_kind=plan.workspace_kind, workspace_path=plan.cwd,
            task_sha256=sha256(task).hexdigest(), timeout_seconds=plan.timeout_s,
        )
        try:
            self.prepare(run_id, task)
            handle = adapter.launch(plan)
        except (OSError, ValueError, KeyboardInterrupt):
            # Only work that never reached LAUNCHING can be cancelled here.
            run = self.ledger.get_run(run_id)
            if run["state"] in ("RESERVED", "PREPARED"):
                self.cancel(run_id)
            raise
        try:
            capture = adapter.observe(handle)
            adapter.persist_capture(handle, capture)
        except (OSError, TimeoutExpired) as exc:
            with transaction(self.database) as db:
                run = self._run(db, run_id)
                if run["state"] in ("LAUNCHING", "RUNNING"):
                    self._change(db, run, "SUBMISSION_UNKNOWN", reason="process_observation_unsealed")
            raise LedgerError(21, "Cannot seal the process observation; keep the partial evidence") from exc
        return adapter.collect_saved(run_id)

    def _check_reserved_round(self, grant, run_id, adapter, model, effort, task, workspace, timeout_s):
        """Recheck the exact existing debit. Claiming launch still requires PREPARED under lock."""
        from . import team_plan

        with self._launch_transaction(run_id) as (db, run, current, now):
            self.ledger._cancel_inactive_teams(db, now)
            expected = dict(grant_id=grant["grant_id"], repo_root=grant["repo_root"], template="delegate-implement",
                            workspace_kind="disposable_worktree", workspace_path=path_identity(workspace),
                            task_sha256=sha256(task).hexdigest(), dispatch_consumed=1,
                            adapter=adapter, model_requested=model, effort_requested=effort)
            if (run["state"] not in ("RESERVED", "PREPARED") or current["used_dispatches"] != 1
                    or any(run[key] != value for key, value in expected.items())
                    or execution_busy(db, grant=current, ignore=(run_id,))):
                raise LedgerError(10, "僅可接續原先保留且尚未啟動的團隊輪次，請查閱 Run")
            require_dispatch_scope(db, current, adapter, workspace_path=workspace,
                                   task_sha256=run["task_sha256"], timeout_seconds=timeout_s)
            parent, card = team_plan.require_origin(db, current)
            if card["allowed_targets"] != [dict(adapter=adapter, model=model, effort_max=effort)]:
                raise LedgerError(10, "請依原輪次卡的模型與思考程度接續派工")
            team_plan._check_card(db, parent, card, now, verifying=run_id)

    def _dispatch_write(self, adapter, grant_id, run_id, repo_root, model, effort, task,
                        workspace, worktree_root, timeout_s):
        from .delivery_service import DeliveryService, checked_snapshot

        grant = self.ledger.get_grant(grant_id)
        failure = grant_failure(grant, timestamp(self.ledger.clock()), path_identity(repo_root))
        if failure is not None and (failure.code != 11 or grant["status"] != "ACTIVE"
                                    or not (grant["approval_evidence"] or "").startswith("derived:")):
            raise failure
        scope = json.loads(grant["dispatch_scope_json"] or "{}")
        team_round = _team_kind(scope) == "round"
        if failure is not None and not team_round:
            raise failure
        delivery_scope = scope.get("delivery_scope", {})
        if not can_implement(adapter.id, delivery_scope):
            raise LedgerError(10, "實作授權缺少完整的共同開發範圍，請重新出卡")
        if delivery_scope.get("workspace_format") != "directory-v1":
            raise LedgerError(10, "缺少 directory-v1 實作快照授權")
        profile = WRITE_PROFILES[adapter.id]
        if delivery_scope.get("profile") != profile:
            raise LedgerError(10, f"授權必須使用 {profile} 設定，請重新出卡")
        snapshot = checked_snapshot(delivery_scope, run_id, self.root, path_identity(workspace), before_dispatch=True)
        timeout_s = scope["timeout_seconds"] if timeout_s is None else timeout_s
        if type(timeout_s) is not int or not 1 <= timeout_s <= TEMPLATE_TIMEOUTS["delegate-implement"]:
            raise LedgerError(2, "Worker timeout exceeds template limits")
        if not valid_id(TARGET_ID, model) or effort not in adapter.efforts:
            raise LedgerError(2, f"Invalid {adapter.write_label} model or effort")
        check_write_task(task, adapter.max_task_bytes)
        from .import_context import worker_task
        entries = []
        expanded = worker_task(self.database, delivery_scope.get("joint_task", {}), task, entries=entries)
        if expanded != task:
            check_write_task(expanded, adapter.max_task_bytes)
        if failure is not None:
            self._check_reserved_round(grant, run_id, adapter.id, model, effort, task, workspace, timeout_s)
        executable = adapter.resolve_executable()
        refuse_inside_roots(executable, (repo_root, workspace, worktree_root, self.root))
        version = adapter.check_write_version(executable)
        if delivery_scope.get("cli_version") != version:
            raise LedgerError(10, f"{adapter.write_label} CLI 版本與核准卡片不同，請重新出卡")
        adapter.preflight_write(run_id, expanded, snapshot, model=model, effort=effort, executable=executable,
                                version=version)
        if failure is None:
            self.ledger.check_and_reserve(grant_id, run_id, repo_root=repo_root, template="delegate-implement",
                adapter=adapter.id, model=model, effort=effort, workspace_kind="disposable_worktree",
                workspace_path=workspace, task_sha256=sha256(task).hexdigest(), timeout_seconds=timeout_s)
        try:
            self.prepare(run_id, task)
            # Archive the original task and bind the expanded bytes in the prompt hash.
            return adapter.dispatch_write(DeliveryService(self), run_id, expanded, executable, version, timeout_s,
                                          entries=entries)
        except (OSError, ValueError, KeyboardInterrupt):
            if not team_round and self.ledger.get_run(run_id)["state"] in ("RESERVED", "PREPARED"):
                self.cancel(run_id)
            raise

    def record_write_exit(self, run_id, exit_code, termination, failure):
        with transaction(self.database) as db:
            run = self._run(db, run_id)
            if run["template"] != "delegate-implement" or run["state"] != "RUNNING":
                raise LedgerError(20, "Recording a Claude exit requires a running delegate")
            if termination != "exited":
                state = "FAILED" if termination in {"timeout", "interrupted"} else "SUBMISSION_UNKNOWN"
                self._change(db, run, state, reason=termination, exit_code=exit_code)
            elif failure is not None:
                self._change(db, run, "FAILED", reason=failure, exit_code=exit_code)
            else:
                self._change(db, run, "COLLECTING", reason="process_exited", exit_code=exit_code)

    def record_write_not_started(self, run_id, invocation, error):
        with transaction(self.database) as db:
            run = self._run(db, run_id)
            if (run["template"] != "delegate-implement" or run["state"] != "LAUNCHING"
                    or run["pid"] is not None or not _definite_spawn_error(**error)):
                raise LedgerError(20, "A claimed launch with a definite spawn error is required")
            directory = self._directory(run_id)
            if (db.execute("SELECT 1 FROM deliveries WHERE run_id=?", (run_id,)).fetchone()
                    or lexists(directory / "delivery" / run_id)
                    or lexists(directory / ".pending" / ("delivery-" + run_id) / "SEALED")
                    or _read(directory / "invocation.json") != invocation):
                raise LedgerError(20, "Spawn failure conflicts with the Run evidence")
            receipt = _bytes(dict(run_id=run_id, invocation_sha256=sha256(invocation).hexdigest(),
                                  termination="not_started", **error))
            _publish(directory / "termination.receipt.json", receipt)
            self._change(db, run, "FAILED", reason="process_not_started",
                         evidence={"termination_receipt_sha256": sha256(receipt).hexdigest()})

    def mark_write_submission_unknown(self, run_id, *, tree_empty=False):
        if type(tree_empty) is not bool:
            raise LedgerError(2, "tree_empty must be a boolean")
        with transaction(self.database) as db:
            run = self._run(db, run_id)
            if run["state"] in {"LAUNCHING", "RUNNING"}:
                evidence = None
                if tree_empty:
                    detail = self._last_event_detail(db, run, "RUNNING")
                    process = detail.get("process")
                    launch = self._write_launch_detail(db, run, process)
                    if (run["template"] != "delegate-implement" or run["state"] != "RUNNING"
                            or not isinstance(process, dict)
                            or launch.get("containment") not in {"windows-job", "linux-subreaper"}
                            or launch.get("stage") not in {"waiting", "release_pending"}):
                        raise LedgerError(20, "Invalid confirmed write tree-empty state")
                    evidence = {"process": process, "write_launch": launch, "tree_empty": True}
                run = self._change(db, run, "SUBMISSION_UNKNOWN", reason="process_observation_unsealed",
                                   evidence=evidence)
            return run["state"]

    def mark_running(self, run_id, *, pid=None, conversation_id=None, write_containment=None):
        if conversation_id is not None and not valid_id(TARGET_ID, conversation_id):
            raise LedgerError(2, "Invalid conversation ID")
        if pid is None and conversation_id is None:
            raise LedgerError(20, "A process or conversation receipt is required")
        with transaction(self.database) as db:
            run = self._run(db, run_id)
            if run["state"] != "LAUNCHING":
                raise LedgerError(20, "Launch receipt requires LAUNCHING")
            process = self._process(pid) if pid is not None else None
            evidence = {"process": process, "conversation_id": conversation_id}
            if write_containment is not None:
                if (run["template"] != "delegate-implement" or process is None
                        or write_containment not in {"windows-job", "linux-subreaper"}):
                    raise LedgerError(20, "Invalid write launcher containment")
                evidence["write_launch"] = dict(containment=write_containment, stage="waiting")
            self._change(db, run, "RUNNING", pid=pid, conversation_id=conversation_id,
                         evidence=evidence)
            return process

    @staticmethod
    def _write_failure(db, grant, now, *, claim=None):
        # A reservation already spent the debit. Do not demand a second one.
        derived = (grant["approval_evidence"] or "").startswith("derived:")
        if derived != bool(_team_kind(json.loads(grant["dispatch_scope_json"] or "{}"))):
            raise LedgerError(20, "團隊授權來源與卡片不符，無法放行")
        if derived:
            from .team_plan import launch_failure
            return launch_failure(db, grant, now)
        if grant["status"] != "ACTIVE" or grant["superseded_by"] or grant["expires_at"] <= now:
            return LedgerError(12, "寫入授權已關閉、被取代或到期，未放行 Worker")

        # Legacy verifier fixtures claim a private fake workspace with no
        # delivery scope or approved timeout. They never authorize a writer.
        if (claim is not None and claim["adapter"] == "fake" and claim["workspace_kind"] == "worktree"
                and grant["dispatch_scope_json"] is None):
            return None
        from .team_plan import enough_time, REASONS
        scope, _ = _approved_scope(db, grant)
        if not enough_time(grant["expires_at"], now, scope["timeout_seconds"]):
            return LedgerError(12, REASONS["insufficient_time"])

    def team_write_expiry(self, run_id):
        """All writers use the approval deadline, including non-derived grants."""
        with closing(connect(self.database)) as db:
            row = db.execute("""SELECT expires_at FROM grants JOIN runs USING(grant_id)
                                WHERE run_id=?""", (run_id,)).fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def write_remaining(self, deadline, clock, expiry):
        remaining = deadline - clock()
        if expiry is not None:
            remaining = min(remaining, (expiry - self.ledger.clock()).total_seconds())
        return remaining

    def refund_denied_write(self, db, run):
        """A contained launcher waiting for stdin cannot spawn children before release."""
        if run["template"] != "delegate-implement" or run["state"] not in ("RUNNING", "SUBMISSION_UNKNOWN"):
            return False
        detail = self._last_event_detail(db, run, "RUNNING")
        if detail.get("write_launch", {}).get("stage") != "denied":
            return False
        evidence = self.write_launch_end_evidence(db, run)
        rid = run["run_id"]
        folder = self._directory(rid)
        if (evidence["process"]["pid"] != run["pid"] or not detail.get("refusal")
                or any(lexists(folder / name) for name in ("DONE", "result.json", "capture.json",
                                                         "process.receipt.json", "delivery/" + rid,
                                                         ".pending/delivery-" + rid + "/SEALED"))
                or db.execute("SELECT 1 FROM deliveries WHERE run_id=?", (rid,)).fetchone()):
            raise LedgerError(21, "拒絕放行與執行證據不符，請保留 Run 待查")
        self._change(db, run, "CANCELLED", reason="write_release_denied", evidence=detail | {"tree_empty": True})
        return True

    @contextmanager
    def write_guard(self, run_id):
        """Only a committed refusal propagated through successful process cleanup can refund."""
        try:
            yield
        except WriteReleaseDenied:
            with transaction(self.database) as db:
                run = self._run(db, run_id)
                if run["state"] == "CANCELLED" and run["state_reason"] == "write_release_denied":
                    raise
                try:
                    if not self.refund_denied_write(db, run):
                        raise LedgerError(21, "缺少拒絕放行紀錄")
                except LedgerError as exc:
                    raise LedgerError(21, "無法確認未放行的啟動器已結束，請保留 Run 檢查") from exc
            raise

    def mark_write_releasing(self, run_id, process):
        with transaction(self.database) as db:
            run = self._run(db, run_id)
            detail = self._last_event_detail(db, run, "RUNNING")
            launch = self._write_launch_detail(db, run, process) if detail.get("process") == process else {}
            if (run["state"] != "RUNNING" or launch.get("stage") != "waiting"
                    or detail.get("process") != process):
                raise LedgerError(20, "Release requires the recorded waiting launcher")
            grant = db.execute("SELECT * FROM grants WHERE grant_id=?", (run["grant_id"],)).fetchone()
            now = timestamp(self.ledger.clock())
            failure = self._write_failure(db, grant, now)
            if not failure and grant["dispatch_scope_json"]:
                # Same order as reservation: ledger writer, then review reader.
                scope, _ = _approved_scope(db, grant)
                joint = scope.get("delivery_scope", {}).get("joint_task", {})
                if "imports" in joint and not joint.get("integrated"):
                    from .import_context import resolve
                    try:
                        resolve(self.database, joint["imports"])
                    except LedgerError:
                        failure = LedgerError(10, "匯入來源無法核對，未放行 Worker。請作者重新匯入、核准並重新出卡")
            stage = "denied" if failure else "release_pending"
            record = dict(process=process, write_launch=launch | {"stage": stage})
            if failure:
                record["refusal"] = str(failure)
            event(db, run_id, now, "RUNNING", "RUNNING", record, actor="adapter")
        if failure:
            raise WriteReleaseDenied(failure.code, str(failure))

    def _process(self, pid):
        if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
            raise LedgerError(2, "Invalid process ID")
        status, identity = self.process_probe(pid)
        if status != "alive" or not identity:
            raise LedgerError(20, "A live process identity could not be established")
        return {"pid": pid, "identity": identity}

    def cancel(self, run_id, *, gui_not_submitted=False):
        with transaction(self.database) as db:
            run = self._run(db, run_id)
            if gui_not_submitted:
                if run["state"] != "LAUNCHING" or not policy_for(run["adapter"]).gui_submission:
                    raise LedgerError(20, "A GUI launch and explicit not-submitted evidence are required")
                self._change(db, run, "CANCELLED", reason="gui_not_submitted")
            elif run["state"] in ("RESERVED", "PREPARED"):
                self._change(db, run, "CANCELLED", reason="cancelled_before_launch")
            else:
                raise LedgerError(20, "Cannot refund a run whose submission is possible")

    def timeout(self, run_id):
        self.ledger.transition(run_id, "RUNNING", "TIMED_OUT")

    def record_exit(self, run_id, exit_code, *, malformed_output=False):
        if type(exit_code) is not int:
            raise LedgerError(2, "Process exit code must be an integer")
        with transaction(self.database) as db:
            run = self._run(db, run_id)
            if run["state"] != "RUNNING":
                raise LedgerError(20, "A running process is required to record an exit")
            run = self._change(db, run, "COLLECTING", reason="process_exited", exit_code=exit_code)
            if malformed_output and exit_code == 0:
                self._change(db, run, "FAILED", reason="schema_invalid")

    def publish_result(self, run_id, result):
        with transaction(self.database) as db:
            return self._publish_result(self._run(db, run_id), result)

    def _publish_result(self, run, result):
        """Publish under the caller's database transaction, with DONE last."""
        directory = self._directory(run["run_id"])
        content = _bytes(result)
        digest = sha256(content).hexdigest()
        if run["state"] not in RESULT_STATES:
            raise LedgerError(20, "Run cannot publish a result in this state")
        if _result_document(content, run, self.max_summary_chars) is None:
            raise LedgerError(30, "Result does not match the common V2 schema")
        existing, previous, _ = self._completion(run)
        if existing == "verified":
            if previous != digest:
                raise LedgerError(20, "A different result is already committed")
            return digest
        if existing != "missing":
            raise LedgerError(20, "Existing completion evidence cannot be overwritten")
        _publish(directory / "result.json", content)
        _publish(directory / "DONE", _bytes({
            "run_id": run["run_id"], "result_sha256": digest, "finished_at": timestamp(self.ledger.clock()),
        }))
        return digest

    def _task_evidence(self, run):
        try:
            task = _read(self._directory(run["run_id"]) / "task.md")
            task.decode("utf-8")
            if sha256(task).hexdigest() != run["task_sha256"]:
                return "mismatch"
            if bundle_manifest(task) is not None and run["template"] not in READ_ONLY_TEMPLATES:
                return "invalid_bundle_template"
            return "verified"
        except FileNotFoundError:
            return "missing"
        except (OSError, UnicodeError, LedgerError):
            return "unreadable"

    def _completion(self, run):
        try:
            directory = self._directory(run["run_id"])
            marker = json.loads(_read(directory / "DONE").decode("utf-8"))
        except FileNotFoundError:
            return "missing", None, None
        except (ValueError, OSError):
            return "unreadable", None, None
        extra = {'capture_sha256', 'invocation_sha256'} if run['template'] == 'delegate-implement' else set()
        if (not isinstance(marker, dict) or marker.keys() - extra != {"run_id", "result_sha256", "finished_at"}
                or marker["run_id"] != run["run_id"] or not valid_id(SHA256, marker["result_sha256"])
                or not isinstance(marker["finished_at"], str)):
            return "invalid_done", None, None
        try:
            if datetime.fromisoformat(marker["finished_at"]).tzinfo is None:
                return "invalid_done", None, None
            data = _read(directory / "result.json")
            digest = sha256(data).hexdigest()
            if digest == marker["result_sha256"] and run["result_sha256"] in (None, digest):
                return "verified", digest, data
            return "result_mismatch", None, None
        except FileNotFoundError:
            return "missing_result", None, None
        except (ValueError, OSError):
            return "unreadable", None, None

    @staticmethod
    def _last_event_detail(db, run, state):
        event = db.execute(
            "SELECT detail_json FROM run_events WHERE run_id = ? AND to_state = ? ORDER BY id DESC LIMIT 1",
            (run["run_id"], state),
        ).fetchone()
        return json.loads(event["detail_json"] or "{}") if event else {}

    @staticmethod
    def _write_launch_detail(db, run, process):
        if not isinstance(process, dict):
            return {}
        rows = db.execute(
            "SELECT detail_json FROM run_events WHERE run_id = ? AND to_state = 'RUNNING' ORDER BY id DESC",
            (run["run_id"],),
        ).fetchall()
        for row in rows:
            detail = json.loads(row["detail_json"] or "{}")
            if detail.get("process") != process:
                return {}
            launch = detail.get("write_launch")
            if isinstance(launch, dict):
                return launch
            if detail.get("reason") != "reattached_observation":
                return {}
        return {}

    def _last_process(self, db, run, state):
        evidence = self._last_event_detail(db, run, state).get("process")
        if evidence is None:
            return "missing", None
        if (not isinstance(evidence, dict) or type(evidence.get("pid")) is not int
                or not 0 < evidence["pid"] <= 0xFFFFFFFF or not isinstance(evidence.get("identity"), str)
                or not evidence["identity"].strip()):
            return "unknown", evidence
        try:
            status, identity = self.process_probe(evidence["pid"])
        except OSError:
            return "unknown", evidence
        if identity and identity != evidence["identity"]:
            status = "reused"
        elif status == "alive" and not identity:
            status = "unknown"
        return status, evidence

    def write_launch_end_evidence(self, db, run):
        """Evaluate a delegate's launch evidence while the caller holds the writer transaction."""
        run_id = run["run_id"]
        status, process = self._last_process(db, run, "RUNNING")
        if status == "missing" and run["pid"] is None:
            directory = self._directory(run_id)
            try:
                raw = _read(directory / "termination.receipt.json")
                receipt = json.loads(raw)
                invocation = _read(directory / "invocation.json")
                error = {key: receipt[key] for key in ("errno", "winerror")}
                if (_definite_spawn_error(**error) and raw == _bytes(dict(run_id=run_id,
                        invocation_sha256=sha256(invocation).hexdigest(), termination="not_started", **error))):
                    return {"termination_receipt_sha256": sha256(raw).hexdigest()}
            except (OSError, ValueError, KeyError, TypeError):
                pass
        if status == "missing":
            raise LedgerError(20, "缺少 launcher 建立身分，主控程序消失無法證明 launcher 已結束")
        if status != "gone":
            raise LedgerError(20, "啟動程序仍存在或無法確認已結束，不能標記失敗")
        launch = self._write_launch_detail(db, run, process)
        stage, containment = launch.get("stage"), launch.get("containment")
        if stage in {"waiting", "denied"} and containment in {"windows-job", "linux-subreaper"}:
            return {"process": process, "write_launch": launch}
        if stage == "release_pending":
            if containment == "windows-job":
                owner_status, owner = self._last_process(db, run, "LAUNCHING")
                if owner_status == "gone":
                    return {"process": process, "write_launch": launch, "job_owner": owner}
                unknown = self._last_event_detail(db, run, "SUBMISSION_UNKNOWN")
                if (run["state"] == "SUBMISSION_UNKNOWN" and unknown.get("tree_empty") is True
                        and unknown.get("process") == process and unknown.get("write_launch") == launch):
                    return {"process": process, "write_launch": launch, "tree_empty": True}
            if containment == "linux-subreaper" and _write_tree_is_empty(self._directory(run_id) / "tree-empty"):
                return {"process": process, "write_launch": launch, "tree_empty": True}
        raise LedgerError(20, "無法確認放行狀態或整棵程序樹已結束，請保留 Run 待處置")

    def recoverable_process(self, run_id):
        """Read-only check for the .pending recovery (spec 2b): (run, recorded Worker) when the Run is RUNNING
        or fell to SUBMISSION_UNKNOWN because that Worker is gone, the Worker is confirmed gone, and the mah
        process that claimed the launch is no longer alive; otherwise None."""
        with closing(connect(self.database)) as db:
            run = self._run(db, run_id)
            if not (run["state"] == "RUNNING"
                    or (run["state"] == "SUBMISSION_UNKNOWN" and run["state_reason"] == "process_gone")):
                return None
            worker_status, worker = self._last_process(db, run, "RUNNING")
            owner_status, _ = self._last_process(db, run, "LAUNCHING")
            if worker_status != "gone" or owner_status not in ("gone", "reused"):
                return None
            return run, worker

    def _delegate_takeover_closeout(self, db, run):
        """Atomically close out a delegate Run only when the original controller and tree have ended
        and the full execution exit evidence on disk is verified inside the caller's writer transaction."""
        from . import delegate_workspace as dw

        if run["template"] != "delegate-implement" or run["state"] not in ("RUNNING", "TIMED_OUT", "SUBMISSION_UNKNOWN"):
            return None
        owner_status, owner = self._last_process(db, run, "LAUNCHING")
        if owner_status != "gone":
            return None
        try:
            launch_evidence = self.write_launch_end_evidence(db, run)
        except LedgerError:
            return None
        if launch_evidence.get("write_launch", {}).get("stage") != "release_pending":
            return None
        if self._task_evidence(run) != "verified":
            return None
        run_id = run["run_id"]
        directory = self._directory(run_id)
        try:
            invocation_raw = dw._read(directory, "invocation.json", 8 * 1024 * 1024, check_streams=True)
            capture_raw = dw._read(directory, "capture.json", 8 * 1024 * 1024, check_streams=True)
            process_raw = dw._read(directory, "process.receipt.json", 8 * 1024 * 1024, check_streams=True)
            if None in (invocation_raw, capture_raw, process_raw):
                return None
            invocation = json.loads(invocation_raw)
            capture = json.loads(capture_raw)
            process_receipt = json.loads(process_raw)
        except (LedgerError, OSError, ValueError):
            return None
        if not all(isinstance(doc, dict) for doc in (invocation, capture, process_receipt)):
            return None
        cwd = invocation.get("cwd")
        try:
            cwd_ok = isinstance(cwd, str) and bool(cwd.strip()) and path_identity(cwd) == run["workspace_path"]
        except (OSError, TypeError, ValueError):
            cwd_ok = False
        invocation_hash = sha256(invocation_raw).hexdigest()
        capture_hash = sha256(capture_raw).hexdigest()
        process_hash = sha256(process_raw).hexdigest()
        recorded_process = launch_evidence["process"]
        expected_owner_identity = {
            "pid": recorded_process["pid"],
            "creation_identity": recorded_process["identity"],
        }
        common_ok = (
            cwd_ok
            and invocation.get("run_id") == run_id
            and invocation.get("task_sha256") == run["task_sha256"]
            and capture.get("run_id") == run_id
            and capture.get("task_sha256") == run["task_sha256"]
            and capture.get("invocation_sha256") == invocation_hash
            and process_receipt.get("run_id") == run_id
            and process_receipt.get("task_sha256") == run["task_sha256"]
            and process_receipt.get("invocation_sha256") == invocation_hash
            and process_receipt.get("capture_sha256") == capture_hash
            and process_receipt.get("tree_empty") is True
            and process_receipt.get("containment") == launch_evidence["write_launch"]["containment"]
            and process_receipt.get("owner_identity") == expected_owner_identity
        )
        if not common_ok:
            return None
        completion, result_hash, result_raw = self._completion(run)
        if completion == "verified":
            try:
                done_raw = dw._read(directory, "DONE", 8 * 1024 * 1024, check_streams=True)
                done = json.loads(done_raw) if done_raw is not None else None
            except (LedgerError, OSError, ValueError):
                return None
            if _result_document(result_raw, run, self.max_summary_chars) is None or not isinstance(done, dict):
                return None
            completed_ok = (
                type(capture.get("exit_code")) is int
                and capture["exit_code"] == 0
                and capture.get("termination") == "exited"
                and capture.get("capture_complete") is True
                and capture.get("result_sha256") == result_hash
                and all(
                    capture.get(flag) is False
                    for flag in ("timed_out", "rate_limited", "cancelled", "partial", "truncated", "command_violation")
                )
                and process_receipt.get("capture_complete") is True
                and done.get("run_id") == run_id
                and done.get("result_sha256") == result_hash
                and done.get("capture_sha256") == capture_hash
                and done.get("invocation_sha256") == invocation_hash
            )
            if not completed_ok:
                return None
            return self._change(
                db,
                run,
                "COLLECTING",
                reason="process_exited",
                exit_code=capture["exit_code"],
                result_sha256=result_hash,
                evidence=launch_evidence | {
                    "job_owner": owner,
                    "invocation_sha256": invocation_hash,
                    "capture_sha256": capture_hash,
                    "process_receipt_sha256": process_hash,
                    "done_sha256": sha256(done_raw).hexdigest(),
                },
            )
        if (completion == "missing"
                and not lexists(directory / "DONE")
                and not lexists(directory / "result.json")
                and not db.execute("SELECT 1 FROM deliveries WHERE run_id=?", (run_id,)).fetchone()
                and not lexists(directory / "delivery" / run_id)
                and not lexists(directory / ".pending" / ("delivery-" + run_id) / "SEALED")
                and capture.get("termination") == "exited"
                and type(capture.get("exit_code")) is int
                and capture.get("result_sha256") is None):
            failure = capture.get("failure_reason")
            reason = (failure if isinstance(failure, str) and failure.strip()
                      else ("worker_exited_nonzero" if capture["exit_code"] != 0 else None))
            if reason is not None:
                return self._change(
                    db,
                    run,
                    "FAILED",
                    reason=reason,
                    exit_code=capture["exit_code"],
                    evidence=launch_evidence | {
                        "job_owner": owner,
                        "invocation_sha256": invocation_hash,
                        "capture_sha256": capture_hash,
                        "process_receipt_sha256": process_hash,
                    },
                )
        return None

    def _reconcile(self, db, run, *, resume_observation=False, for_scan=False):
        state = run["state"]
        if run["template"] == "delegate-implement":
            if for_scan and state in ("RESERVED", "PREPARED"):
                grant = db.execute("SELECT * FROM grants WHERE grant_id=?", (run["grant_id"],)).fetchone()
                if (grant and (grant["approval_evidence"] or "").startswith("derived:")
                        and self._cancel_stopped_team(db, run, grant, timestamp(self.ledger.clock()))):
                    return self._run(db, run["run_id"])
                return run
            if state in ("LAUNCHING", "RUNNING", "TIMED_OUT", "SUBMISSION_UNKNOWN"):
                if for_scan:
                    try:
                        if self.refund_denied_write(db, run):
                            return self._run(db, run["run_id"])
                    except LedgerError:
                        return run  # Keep the denial and conflicting or incomplete evidence for inspection.
                owner_status, _ = self._last_process(db, run, "LAUNCHING")
                worker_status, worker = (self._last_process(db, run, "RUNNING")
                                         if state != "LAUNCHING" else ("missing", None))
                if for_scan and (owner_status in ("alive", "unknown")
                                 or (state == "RUNNING" and worker_status in ("alive", "unknown"))):
                    return run
                closed_out = self._delegate_takeover_closeout(db, run)
                if closed_out is not None:
                    return closed_out
                if for_scan:
                    if state in ("LAUNCHING", "RUNNING"):
                        status, process = (
                            (owner_status, self._last_event_detail(db, run, "LAUNCHING").get("process"))
                            if state == "LAUNCHING"
                            else (worker_status, worker)
                        )
                        if status in ("gone", "reused") or (state == "LAUNCHING" and status == "missing"):
                            completion, _, _ = self._completion(run)
                            return self._change(db, run, "SUBMISSION_UNKNOWN", reason="process_" + status,
                                                evidence={"process": process, "completion": completion})
                    return run
        if state == "RESERVED" and self._task_evidence(run) == "verified":
            return self._change(db, run, "PREPARED", reason="recovered_task")
        if state not in ("LAUNCHING", "RUNNING", "TIMED_OUT", "SUBMISSION_UNKNOWN"):
            return run
        completion, digest, _ = self._completion(run)
        if completion == "verified":
            if state == "LAUNCHING":
                run = self._change(db, run, "SUBMISSION_UNKNOWN", reason="missing_launch_receipt")
            return self._change(db, run, "COLLECTING", reason="verified_done", result_sha256=digest)
        if state in ("LAUNCHING", "RUNNING"):
            status, process = self._last_process(db, run, state)
            if status in ("gone", "reused") or (state == "LAUNCHING" and status == "missing"):
                return self._change(db, run, "SUBMISSION_UNKNOWN", reason="process_" + status,
                                    evidence={"process": process, "completion": completion})
        elif resume_observation:
            status, process = self._last_process(db, run, "RUNNING")
            if status == "alive":
                evidence = {"process": process}
                launch = self._write_launch_detail(db, run, process)
                if launch:
                    evidence["write_launch"] = launch
                return self._change(db, run, "RUNNING", reason="reattached_observation",
                                    evidence=evidence)
        return run

    def _summary(self, db, run):
        from .task_archive import for_run

        summary = dict(run)
        archived = for_run(db, run["run_id"])
        if archived:
            return summary | archived | dict(task_evidence=archived["cleanup"], completion_evidence=archived["cleanup"],
                                             resolution_actions=[])
        summary["task_evidence"] = self._task_evidence(run)
        summary["completion_evidence"] = self._completion(run)[0]
        state = run["state"]
        summary["resolution_actions"] = {
            "SUBMISSION_UNKNOWN": ["mark_failed", "abandon"], "TIMED_OUT": ["mark_failed"],
            # From COLLECTING with --reason, unless verify.json already records a verified result.
            "COLLECTING": ["mark_failed"],
        }.get(state, [])
        if state in ("LAUNCHING", "RUNNING", "SUBMISSION_UNKNOWN", "TIMED_OUT"):
            source = "LAUNCHING" if state == "LAUNCHING" else "RUNNING"
            process_status, process = self._last_process(db, run, source)
            if process_status == "missing" and state == "SUBMISSION_UNKNOWN":
                process_status, process = self._last_process(db, run, "LAUNCHING")
            summary["process_evidence"] = {"status": process_status, "recorded": process}
        if run["model_requested"] == RELAY_WRITER["model"]:
            grant = db.execute("SELECT approval_evidence FROM grants WHERE grant_id=?", (run["grant_id"],)).fetchone()
            note = grant and relay_record(grant)
            if note:
                summary["local_record"] = note
        # Labels, failure explanations and usage are read from local evidence, never stored in the ledger.
        return summary | annotate(self.root / run["run_id"], run, self.ledger.clock())

    def status(self, run_id=None):
        with closing(connect(self.database)) as db:
            if run_id is not None:
                return self._summary(db, self._run(db, run_id))
            return [self._summary(db, run) for run in db.execute(BUSY_QUERY.replace("SELECT 1", "SELECT *"),
                                                            TERMINAL_STATES)]

    def scan(self):
        with transaction(self.database) as db:
            runs = db.execute(BUSY_QUERY.replace("SELECT 1", "SELECT *"), TERMINAL_STATES).fetchall()
            return [self._summary(db, self._reconcile(db, self._run(db, run["run_id"]), for_scan=True))
                    for run in runs]

    def _verified_by_report(self, run):
        """True when verify.json already records a verified decision for the current result."""
        completion, digest, _ = self._completion(run)
        try:
            report = json.loads(_read(self._directory(run["run_id"]) / "verify.json"))
            return (completion == "verified" and report["run_id"] == run["run_id"]
                    and report["decision"] == "verified" and report["result_sha256"] == digest)
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def _mark_collecting_failed(self, db, run, reason, extra):
        if reason is None:
            raise LedgerError(2, "從 COLLECTING 標記失敗須以 --reason 說明原因")
        if self._verified_by_report(run):
            raise LedgerError(30, "This result has already been verified; run mah verify again instead of marking it failed")
        return self._change(db, run, "FAILED", reason="user_marked_failed",
                            evidence={"from_state": "COLLECTING", "user_reason": reason} | extra)

    def resolve(self, run_id, *, action=None, reason=None, saved_evidence_error=None, state_before_collect=None):
        """Apply a user resolution.

        `saved_evidence_error` records why the sealed Worker evidence could not be recovered. Only the
        closing actions accept it, and they still end in FAILED or ABANDONED without refunding the Grant.

        `state_before_collect` is the state the caller read before it ran the Adapter's collect_saved. When
        that call recovered the Run from SUBMISSION_UNKNOWN or TIMED_OUT into COLLECTING, the recovery
        belongs to this resolution, so the recovered result takes priority exactly as when this method
        reconciles it itself.
        """
        with transaction(self.database) as db:
            run = self._run(db, run_id)
            if action not in (None, "mark_failed", "abandon"):
                raise LedgerError(2, "Attach and redispatch require a verified external adapter")
            if reason is not None and (action != "mark_failed" or not isinstance(reason, str)
                                       or not reason.strip() or len(reason) > 500):
                raise LedgerError(2, "--reason is only for --mark-failed and must be a short nonempty text")
            if saved_evidence_error is not None and (action is None or not isinstance(saved_evidence_error, str)):
                raise LedgerError(2, "Saved evidence errors are recorded only by --mark-failed or --abandon")
            extra = ({} if saved_evidence_error is None
                     else {"saved_evidence_error": _truncate_error(saved_evidence_error)})
            # Only a run that was already COLLECTING may be marked failed from there. A result that this
            # call recovers from SUBMISSION_UNKNOWN or TIMED_OUT still takes priority over a manual failure,
            # unless the sealed Worker evidence is damaged: that result can never be collected, so the
            # closing action ends the Run in this same call and keeps the error.
            previous_state = run["state"]
            if previous_state == "COLLECTING" and state_before_collect in RECOVERABLE_STATES:
                previous_state = state_before_collect
            run = self._reconcile(db, run, resume_observation=action is None)
            recovered = previous_state in RECOVERABLE_STATES and run["state"] == "COLLECTING"
            if action == "mark_failed" and previous_state == "COLLECTING" and run["state"] == "COLLECTING":
                return self._summary(db, self._mark_collecting_failed(db, run, reason, extra))
            if (action == "mark_failed" and saved_evidence_error is not None and run["state"] == "COLLECTING"
                    and previous_state in ("SUBMISSION_UNKNOWN", "TIMED_OUT")):
                if self._verified_by_report(run):
                    raise LedgerError(30, "This result has already been verified; run mah verify again instead "
                                          "of marking it failed")
                evidence = ({"from_state": "COLLECTING", "recovered_from": previous_state}
                            | ({"user_reason": reason} if reason is not None else {}) | extra)
                return self._summary(db, self._change(db, run, "FAILED", reason="user_marked_failed",
                                                      evidence=evidence))
            if action == "abandon" and run["state"] == "COLLECTING" and saved_evidence_error is not None:
                # The Worker left a result (DONE), so the Run is no longer abandonable, and the damaged sealed
                # evidence means that result can never be collected. Say so instead of stopping in COLLECTING
                # with exit code 0.
                raise LedgerError(20, "這個 Run 已有 Worker 結果（DONE），處於 COLLECTING，不能 --abandon；封存證據損毀，"
                                      f"結果無法驗收（{_truncate_error(saved_evidence_error)}）。請改用 mah resolve "
                                      f"{run_id} --mark-failed --reason \"<原因>\" 收尾")
            if action is not None and run["state"] == "COLLECTING" and self._completion(run)[0] == "verified":
                summary = self._summary(db, run)
                if recovered:
                    summary["resolution_notice"] = RECOVERED_NOTICE.format(run_id=run_id)
                elif action == "abandon":
                    summary["resolution_notice"] = COLLECTING_ABANDON_NOTICE.format(run_id=run_id)
                return summary
            if action == "mark_failed" and recovered:
                # Recovered into COLLECTING without an acceptable result: nothing to give priority to.
                return self._summary(db, self._mark_collecting_failed(db, run, reason, extra | {
                    "recovered_from": previous_state}))
            if action == "mark_failed" and run["state"] in ("SUBMISSION_UNKNOWN", "TIMED_OUT"):
                evidence = ({"user_reason": reason} if reason is not None else {}) | extra
                run = self._change(db, run, "FAILED", reason="user_marked_failed", evidence=evidence or None)
            elif action == "abandon" and run["state"] == "SUBMISSION_UNKNOWN":
                run = self._change(db, run, "ABANDONED", reason="user_abandoned", evidence=extra or None)
            elif action is not None:
                raise LedgerError(20, "Resolution action is not legal for this state")
            return self._summary(db, run)

    def collect(self, run_id, *, verified_sha256=None, required_action_denied=False):
        """Collect locally; adapter-backed runs use the template Verifier for success."""
        with transaction(self.database) as db:
            run = self._run(db, run_id)
            if verified_sha256 is not None and policy_for(run["adapter"]).template_verified:
                raise LedgerError(30, "Template verification is required")
            return self._collect(db, run, verified_sha256=verified_sha256,
                                 required_action_denied=required_action_denied)

    def _collect(self, db, run, *, verified_sha256=None, required_action_denied=False,
                 verification_failure=None):
        run = self._reconcile(db, run)
        if run["state"] != "COLLECTING":
            return self._summary(db, run)
        if required_action_denied:
            completion, digest, _ = self._completion(run)
            return self._summary(db, self._change(
                db, run, "FAILED", reason="required_action_denied",
                result_sha256=digest if completion == "verified" else None,
            ))
        if run["exit_code"] not in (None, 0):
            return self._summary(db, self._change(db, run, "FAILED", reason="process_failed"))
        completion, digest, data = self._completion(run)
        if completion != "verified":
            return self._summary(db, run)
        result = _result_document(data, run, self.max_summary_chars)
        delegate = run["template"] == "delegate-implement"
        if result is None or result["status"] in (("failed",) if delegate else ("blocked", "failed")):
            reason = "schema_invalid" if result is None else "worker_" + result["status"]
            return self._summary(db, self._change(db, run, "FAILED", reason=reason, result_sha256=digest))
        if verified_sha256 is not None:
            if verified_sha256 != digest:
                raise LedgerError(30, "Verifier evidence does not match the result")
            if verification_failure is not None:
                run = self._change(db, run, "FAILED", reason=verification_failure, result_sha256=digest)
            elif result["status"] == "completed" or delegate:
                run = self._change(db, run, "SUCCEEDED", reason="result_verified", result_sha256=digest)
            else:
                raise LedgerError(30, "Verifier evidence does not match a completed result")
        return self._summary(db, run)

    def record_acceptance(self, run_id, *, accepted, reason, adopted=None, total=None):
        with transaction(self.database) as db:
            return self._record_acceptance(db, self._run(db, run_id), accepted=accepted,
                                           reason=reason, adopted=adopted, total=total)

    def _record_acceptance(self, db, run, *, accepted, reason, adopted=None, total=None):
        if run['template'] == 'delegate-implement':
            raise LedgerError(30, '實作交付需要 DeliveryService 與使用者最終決定檔')
        if type(accepted) is not bool or not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
            raise LedgerError(2, "An acceptance decision and a short reason are required")
        if (adopted is not None or total is not None) and (
            not accepted or type(adopted) is not int or type(total) is not int or not 0 <= adopted <= total
        ):
            raise LedgerError(2, "Provide valid adopted and total counts together")
        target = "ACCEPTED" if accepted else "REJECTED"
        if accepted:
            completion, _, data = self._completion(run)
            if run["state"] != "SUCCEEDED" or completion != "verified":
                raise LedgerError(30, "Acceptance requires a verified successful result")
            if (total is not None and policy_for(run["adapter"]).template_verified
                    and run["template"] in ("review", "second-opinion")):
                key = "findings" if run["template"] == "review" else "hypotheses"
                if total != len(json.loads(data)["template_payload"][key]):
                    raise LedgerError(2, "Adoption total does not match the verified result")
        if not accepted and run["state"] not in ("COLLECTING", "SUCCEEDED", "FAILED"):
            raise LedgerError(30, "A result must be collected before rejection")
        current = run["acceptance_status"]
        detail = {"acceptance_from": "PENDING", "acceptance_to": target, "adopted": adopted, "total": total}
        if current == target and run["acceptance_reason"] == reason:
            previous = db.execute(
                "SELECT detail_json FROM run_events WHERE run_id = ? AND actor = 'controller' ORDER BY id DESC LIMIT 1",
                (run["run_id"],),
            ).fetchone()
            if previous and json.loads(previous["detail_json"]) == detail:
                return self._summary(db, run)
        if current != "PENDING":
            raise LedgerError(30, "Acceptance has already been decided")
        db.execute("UPDATE runs SET acceptance_status = ?, acceptance_reason = ? WHERE run_id = ?",
                   (target, reason, run["run_id"]))
        event(db, run["run_id"], timestamp(self.ledger.clock()), run["state"], run["state"],
              detail, actor="controller")
        return self._summary(db, self._run(db, run["run_id"]))
