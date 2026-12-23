"""mah cleanup: list (the default) or delete expired Run directories and Disposable Worktrees (spec 2d).

Nothing is removed unless --apply is given. Only what the Harness itself created is touched: Run
directories under the state directory and Disposable Worktrees at worktree_root/<run_id> whose snapshot
is verified. Ledger rows are kept as the audit record, so `mah status <run_id>` still answers afterwards.

Team and joint development are assessed as whole tasks by task_cleanup. Their report and pending
inventory are committed before unlinking. Ordinary Run cleanup requires all of the following checks:
- run_not_finished: the Run is not in a terminal state;
- acceptance_pending: a SUCCEEDED Run whose result was never accepted or rejected (never cleaned);
- not_expired: finished_at is not older than the threshold;
- outside_state / link_refused / contains_link: the directory escapes the state directory, is a symbolic
  link or junction, or contains one;
- worktree_present: the Run still has a worktree that is not verified for removal, or its removal failed;
- worktree_contains_link: the worktree holds a symbolic link, junction or other reparse point at any depth
  (ignored files included), or a path in it could not be inspected;
- worktree_dirty: git status --porcelain=v1 -z --untracked-files=all reports anything in the worktree;
- delete_failed: deleting the Run directory failed part way (for example a locked file); delete_error holds
  the error and the other entries are still processed.

A Disposable Worktree is never handed to `git worktree remove`: Git for Windows follows a junction inside the
worktree, with or without --force, and deletes the files it points to. Cleanup deletes the directory itself
without following any link (stopping as soon as it meets one) and leaves the stale registration to the
guarded `git worktree prune` below. An orphan worktree (no Run row) that an open card or a live Grant still
names is kept as awaiting_dispatch.

Listing opens the Ledger read-only (SQLite mode=ro) and previews the git worktree prune that
--apply would run (status "將執行") without running it.
"""
from contextlib import closing
from datetime import datetime, timedelta
from hashlib import sha256
import json
import os
from os.path import normcase
from pathlib import Path
import shutil
import stat
from types import SimpleNamespace

from .context_bundle import _git, _git_path, _head
from .db import connect_read_only
from .ledger import EXECUTION_TERMINAL_STATES, RUN_ID, TERMINAL_STATES, LedgerError, timestamp, utc_now, valid_id
from .run_manager import RunManager, _read

UNACCEPTED_CLEANABLE = {"FAILED", "FAILED_PRE_SUBMIT", "CANCELLED", "ABANDONED"}
WORKTREE_KINDS = {"worktree", "disposable_worktree"}
DISABLED = "privacy.retain_run_dirs_days = 0 停用清理：只能列出，不能 --apply"


def _is_link(path):
    """A symbolic link, a junction or any other reparse point."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        # PermissionError and the like: what the path is cannot be told, so it is refused like a link.
        return True
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _scan(directory):
    """(bytes, contains_link) without following any link. A directory that cannot be listed or an entry
    that cannot be inspected counts as a link, because what it holds is unknown."""
    size, linked = 0, False

    def unreadable(error):
        nonlocal linked
        linked = True

    for root, directories, files in os.walk(directory, onerror=unreadable, followlinks=False):
        for name in directories + files:
            path = os.path.join(root, name)
            if _is_link(path):
                linked = True
                continue
            if name in files:
                try:
                    size += os.lstat(path).st_size
                except OSError:
                    linked = True
        directories[:] = [name for name in directories if not _is_link(os.path.join(root, name))]
    return size, linked


class _LinkFound(OSError):
    pass


def _delete_tree(path):
    """Delete path bottom-up without following any link; raise _LinkFound on meeting one."""
    if _is_link(path):
        raise _LinkFound(f"link inside the worktree: {path}")
    with os.scandir(path) as listing:
        # .git goes last, so a deletion stopped part way still leaves a worktree Git recognizes.
        children = sorted((entry.path for entry in listing), key=lambda child: os.path.basename(child) == ".git")
    for child in children:
        if _is_link(child):
            raise _LinkFound(f"link inside the worktree: {child}")
        info = os.lstat(child)
        if stat.S_ISDIR(info.st_mode):
            _delete_tree(child)
            continue
        if not info.st_mode & stat.S_IWRITE:
            os.chmod(child, stat.S_IWRITE | stat.S_IREAD)
        os.unlink(child)
    os.rmdir(path)


def _worktree_refusal(path):
    """None when the worktree may be deleted, otherwise the reason to keep it. The link scan runs first,
    so git status never walks a tree that holds a link."""
    if _is_link(path) or _scan(path)[1]:
        return "worktree_contains_link"
    try:
        status = _git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all", timeout=60)
    except (OSError, ValueError):
        return "worktree_dirty"
    return "worktree_dirty" if status else None


def _same_path(left, right):
    return normcase(str(Path(left).resolve())) == normcase(str(Path(right).resolve()))


def _linked_worktree_of(path, repo):
    """True when path is a linked worktree (not the main one) of repo's object store."""
    try:
        return ((path / ".git").is_file() and _same_path(_git_path(path, "--show-toplevel"), path)
                and _same_path(_git_path(path, "--git-common-dir"), _git_path(repo, "--git-common-dir"))
                and not _same_path(_git_path(path, "--git-dir"), _git_path(repo, "--git-dir")))
    except (OSError, ValueError):
        return False


def _snapshot_verified(path, run_id, baseline):
    """The worktree HEAD is the Harness snapshot commit, or the commit the Run was launched on."""
    try:
        if _git(path, "log", "-1", "--format=%s").decode("utf-8", "replace").strip() == f"mah-snapshot:{run_id}":
            return True
        # A clean launch baseline is sha256(HEAD + NUL + empty status), see context_bundle._workspace_snapshot.
        return baseline is not None and sha256(_head(path).encode("ascii") + b"\0").hexdigest() == baseline
    except (OSError, ValueError, UnicodeError):
        return False


def _launch_baseline(directory):
    try:
        return json.loads(_read(directory / "invocation.json"))["workspace_baseline_sha256"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _remove_worktree(repo, path):
    """Delete the worktree directory without following links. The registration it leaves behind becomes
    prunable and goes with the guarded git worktree prune (prune_entries). True when the directory is gone."""
    try:
        _delete_tree(path)
    except OSError:
        pass
    return not os.path.lexists(path)


def _prunable(repo):
    entries, current = [], None
    for line in _git(repo, "worktree", "list", "--porcelain").decode("utf-8", "replace").splitlines():
        if line.startswith("worktree "):
            current = line[len("worktree "):]
        elif line == "prunable" or line.startswith("prunable "):
            entries.append(current)
    return entries


def _check_options(config, older_than_days, apply):
    retain = config.values["privacy"]["retain_run_dirs_days"]
    if older_than_days is not None and (type(older_than_days) is not int or older_than_days < 0):
        raise LedgerError(2, "--older-than-days 必須是非負整數")
    if apply and retain == 0:
        raise LedgerError(2, DISABLED)
    return retain


def _writer_lock_busy(database):
    """Non-blocking probe of safe-apply/writer.lock (called only when --apply is set)."""
    lock = database.parent / "safe-apply" / "writer.lock"
    if not os.path.lexists(lock):
        return False
    try:
        with lock.open("r+b") as handle:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(handle, fcntl.LOCK_UN)
        return False
    except OSError:
        return True


class Cleanup:
    def __init__(self, manager, config, *, older_than_days=None, apply=False):
        retain = _check_options(config, older_than_days, apply)
        # Without a Ledger (state never created) only orphan worktrees can be listed.
        self.manager = manager
        self.apply = apply
        self.days = retain if older_than_days is None else older_than_days
        self.disabled = retain == 0
        self.now = manager.ledger.clock() if manager is not None else utc_now()
        self.cutoff = timestamp(self.now - timedelta(days=self.days))
        self.worktree_root = config.values["paths"]["worktree_root"].resolve()
        self.repos = {}
        self.removing = {}  # repo key -> worktrees this cleanup deletes (or would delete when listing)
        self.awaiting = (set(), set())  # bound workspace paths; repos of unscoped open cards or live Grants
        self.delivery_pending, self.writeback_pending, self.directory_bindings = set(), set(), {}

    def remove(self, repo, path):
        self.repos.setdefault(normcase(str(repo)), repo)
        self.removing.setdefault(normcase(str(repo)), []).append(path)

    def awaits_dispatch(self, path, repo):
        paths, repos = self.awaiting
        return (normcase(str(path.resolve())) in paths
                or (repo is not None and normcase(str(repo.resolve())) in repos))

    def load_awaiting(self, db):
        """Worktrees an open card or a live Grant may still dispatch to. A card or Grant without a bound
        workspace_path could target any worktree of its repository, so the whole repository counts."""
        paths, repos = self.awaiting
        rows = [*db.execute("SELECT repo_root, content_json AS scope FROM cards WHERE status = 'PROPOSED'"),
                *db.execute("""SELECT repo_root, dispatch_scope_json AS scope FROM grants
                               WHERE status = 'ACTIVE' AND expires_at > ? AND used_dispatches < max_dispatches""",
                            (timestamp(self.now),))]
        for row in rows:
            try:
                scope = json.loads(row["scope"]) if row["scope"] else {}
            except ValueError:
                scope = {}
            workspace = scope.get("workspace_path") if isinstance(scope, dict) else None
            if isinstance(workspace, str) and workspace:
                paths.add(normcase(str(Path(workspace).resolve())))
            else:
                repos.add(normcase(str(Path(row["repo_root"]).resolve())))

    def expired(self, finished_at):
        # Ledger timestamps share one ISO format in UTC, so they compare as text.
        return finished_at is not None and finished_at < self.cutoff

    def run_entry(self, run):
        run_id = run["run_id"]
        entry = {"run_id": run_id, "state": run["state"], "acceptance_status": run["acceptance_status"],
                 "finished_at": run["finished_at"]}
        try:
            directory = self.manager._directory(run_id)
        except LedgerError:
            return entry | {"action": "keep", "reason": "outside_state", "run_directory": None}
        workspace = Path(run["workspace_path"])
        has_worktree = (run["workspace_kind"] in WORKTREE_KINDS and not workspace.is_relative_to(directory)
                        and os.path.lexists(workspace))
        has_directory = os.path.lexists(directory)
        if not has_directory and not has_worktree:
            return None
        entry["run_directory"] = str(directory) if has_directory else None
        entry["worktree"] = str(workspace) if has_worktree else None
        reason = None
        if run["state"] not in TERMINAL_STATES:
            reason = "run_not_finished"
        elif run["acceptance_status"] == "PENDING" and run["state"] not in UNACCEPTED_CLEANABLE:
            reason = "acceptance_pending"
        elif run_id in self.writeback_pending:
            reason = "writeback_pending"
        elif run_id in self.delivery_pending:
            reason = 'delivery_pending'
        elif not self.expired(run["finished_at"]):
            reason = "not_expired"
        elif has_directory and _is_link(directory):
            reason = "link_refused"
        if has_directory and reason != "link_refused":
            entry["bytes"], linked = _scan(directory)
            if reason is None and linked:
                reason = "contains_link"
        directory_format = run_id in self.directory_bindings
        if reason is None and has_worktree and directory_format:
            from . import delegate_workspace as dw
            try:
                process = json.loads(dw._read(directory, 'process.receipt.json'))
                result = dw.cleanup_snapshot(self.directory_bindings[run_id], apply=self.apply,
                    state=run['state'], acceptance_status=run['acceptance_status'], expired=True,
                    tree_empty=process.get('tree_empty') is True, active_checks=run_id in self.delivery_pending)
                if not result['eligible']:
                    reason = 'delivery_pending'
                elif self.apply:
                    entry['worktree_removed'] = True
            except (OSError, LedgerError, ValueError, TypeError):
                reason = 'worktree_contains_link'
        if reason is None and has_worktree and not directory_format:
            repo = Path(run["repo_root"])
            if not (run["workspace_kind"] == "disposable_worktree"
                    and _same_path(workspace, self.worktree_root / run_id) and not _is_link(workspace)
                    and _linked_worktree_of(workspace, repo)
                    and _snapshot_verified(workspace, run_id, _launch_baseline(directory))):
                reason = "worktree_present"
            else:
                reason = _worktree_refusal(workspace)
            if reason is None and self.apply:
                # Checked again right before the irreversible step.
                reason = _worktree_refusal(workspace)
                if reason is None and not _remove_worktree(repo, workspace):
                    reason = "worktree_contains_link" if _scan(workspace)[1] else "worktree_present"
                    entry["worktree_error"] = "deleting the worktree directory failed"
                if reason is None:
                    entry["worktree_removed"] = True
            if reason is None:
                self.remove(repo, workspace)
        if reason is not None:
            return entry | {"action": "keep", "reason": reason}
        if self.apply and has_directory:
            # Checked again right before the irreversible step.
            if _is_link(directory) or _scan(directory)[1] or self.manager._directory(run_id) != directory:
                return entry | {"action": "keep", "reason": "link_refused"}
            try:
                (_delete_tree if directory_format else shutil.rmtree)(directory)
            except OSError as error:
                return entry | {"action": "keep", "reason": "delete_failed", "delete_error": str(error)}
        return entry | {"action": "deleted" if self.apply else "delete"}

    def orphan_entries(self, known):
        entries = []
        if not self.worktree_root.is_dir():
            return entries
        for path in sorted(self.worktree_root.iterdir()):
            name = path.name
            if not valid_id(RUN_ID, name) or name in known or _is_link(path) or not path.is_dir():
                continue
            try:
                modified = timestamp(datetime.fromtimestamp(path.stat().st_mtime, self.now.tzinfo))
            except OSError:
                entries.append({"worktree": str(path), "action": "keep", "reason": "worktree_contains_link"})
                continue
            entry = {"worktree": str(path), "modified_at": modified}
            repo = None
            try:
                if (path / ".git").is_file():
                    repo = _git_path(path, "--git-common-dir").parent
            except (OSError, ValueError):
                repo = None
            if self.awaits_dispatch(path, repo):
                reason = "awaiting_dispatch"
            elif not self.expired(modified):
                reason = "not_expired"
            elif (repo is None or not _linked_worktree_of(path, repo)
                  or not _snapshot_verified(path, name, None)):
                reason = "snapshot_unverified"
            else:
                reason = _worktree_refusal(path)
            if reason is None and self.apply:
                # Checked again right before the irreversible step.
                reason = _worktree_refusal(path)
                if reason is None and not _remove_worktree(repo, path):
                    reason = "worktree_contains_link" if _scan(path)[1] else "delete_failed"
            if reason is not None:
                entries.append(entry | {"action": "keep", "reason": reason}
                               | ({"repo": str(repo)} if repo is not None else {}))
                continue
            self.remove(repo, path)
            entries.append(entry | {"action": "deleted" if self.apply else "delete", "repo": str(repo)})
        return entries

    def prune_entries(self):
        """git worktree prune is repository-wide: run it only when every prunable entry is ours.
        status: 將執行 (listing, --apply would run it), 已執行, 執行失敗, 不執行 (an entry is not ours)."""
        entries = []
        for repo in self.repos.values():
            try:
                prunable = _prunable(repo)
            except (OSError, ValueError):
                entries.append({"repo": str(repo), "pruned": False, "reason": "worktree_list_failed"})
                continue
            # A listing also previews the registrations its deletions would leave prunable.
            listed = {normcase(str(Path(item).resolve())) for item in prunable if item}
            prunable += [str(path) for path in self.removing.get(normcase(str(repo)), [])
                         if normcase(str(path.resolve())) not in listed]
            if not prunable:
                continue
            ours = all(item and Path(item).resolve().is_relative_to(self.worktree_root) for item in prunable)
            pruned, status = False, "不執行"
            if ours and not self.apply:
                status = "將執行"
            elif ours:
                try:
                    _git(repo, "worktree", "prune", timeout=60)
                    pruned, status = True, "已執行"
                except (OSError, ValueError):
                    status = "執行失敗"
            entries.append({"repo": str(repo), "prunable": prunable, "command": "git worktree prune",
                            "status": status, "pruned": pruned,
                            **({} if ours else {"reason": "prunable_outside_worktree_root"})})
        return entries

    def run(self):
        from . import isolated_staging, task_cleanup
        runs, tasks, protected, staging = [], [], set(), []
        if self.manager is not None:
            with closing(connect_read_only(self.manager.database)) as db:
                runs = db.execute("SELECT * FROM runs ORDER BY created_at, run_id").fetchall()
                tasks, protected = task_cleanup.discover(db, runs, self.manager.database.parent)
                self.load_awaiting(db)
                from . import delegate_workspace as dw
                from .delivery_ledger import _events, project
                writer_busy = self.apply and _writer_lock_busy(self.manager.database)
                safe_apply_root = self.manager.database.parent / 'safe-apply'
                for run in runs:
                    if run['run_id'] in protected or run['template'] != 'delegate-implement':
                        continue
                    row = db.execute('SELECT content_json FROM cards JOIN grants USING(card_id) WHERE grant_id=?',
                                     (run['grant_id'],)).fetchone()
                    try:
                        binding = json.loads(row[0])['delivery_scope']['snapshot']
                        self.directory_bindings[run['run_id']] = dw.SnapshotBinding(**{
                            k: Path(v) if k in {'repo', 'worktree_root', 'runs_root'} else v for k, v in binding.items()})
                    except (KeyError, TypeError, ValueError):
                        self.delivery_pending.add(run['run_id'])
                    sa_phase = None
                    sa_corrupt = False
                    for (detail_raw,) in db.execute(
                        "SELECT detail_json FROM run_events WHERE run_id=? AND actor='mah' "
                        "AND detail_json IS NOT NULL ORDER BY id DESC", (run['run_id'],)):
                        try:
                            detail = json.loads(detail_raw)
                        except ValueError:
                            sa_corrupt = True
                            break
                        if isinstance(detail, dict) and 'safe_apply' in detail:
                            entry_sa = detail['safe_apply']
                            sa_phase = entry_sa.get('phase') if isinstance(entry_sa, dict) else None
                            if sa_phase is None:
                                sa_corrupt = True
                            break
                    if (writer_busy or sa_corrupt or sa_phase in {'preparing', 'applying', 'recovery_required'}
                            or (os.path.lexists(safe_apply_root / run['run_id'])
                                and sa_phase not in {'applied', 'rolled_back', 'aborted'})):
                        self.writeback_pending.add(run['run_id'])
                    delivery = db.execute('SELECT delivery_id FROM deliveries WHERE run_id=?', (run['run_id'],)).fetchone()
                    if delivery:
                        history = _events(db, delivery[0])
                        view = project(history)
                        started = max((e['seq'] for e in history if e['kind'] == 'check_started'), default=0)
                        finished = max((e['seq'] for e in history if e['kind'] == 'check_finished'), default=0)
                        if started > finished or (view['validity'] == 'valid' and view['accepted'] == 'pending'):
                            self.delivery_pending.add(run['run_id'])
                        last_decision = next((e['payload'] for e in reversed(history) if e['kind'] == 'decision'), None)
                        if (view['validity'] == 'valid' and isinstance(last_decision, dict)
                                and last_decision.get('decision') == 'accept_and_apply'
                                and sa_phase not in {'applied', 'rolled_back', 'aborted'}):
                            expires = last_decision.get('expires_at')
                            try:
                                unexpired = isinstance(expires, str) and self.now < datetime.fromisoformat(expires)
                            except ValueError:
                                unexpired = True
                            if unexpired:
                                self.writeback_pending.add(run['run_id'])
            staging = isolated_staging.sweep(self.manager.root / ".isolated-staging", apply=self.apply)
        grouped = list(task_cleanup.process(self.manager, tasks, now=self.now, days=self.days, apply=self.apply))
        entries = [entry for run in runs if run["run_id"] not in protected
                   and (entry := self.run_entry(run)) is not None]
        orphans = self.orphan_entries({run["run_id"] for run in runs})
        report = {
            "apply": self.apply, "disabled": self.disabled, "older_than_days": self.days, "cutoff": self.cutoff,
            "tasks": grouped, "isolated_staging": staging,
            "runs": entries, "orphan_worktrees": orphans, "prune": self.prune_entries(),
        }
        action = "deleted" if self.apply else "delete"

        def worktree_removed(entry):
            # A Run's worktree can be gone although its directory was kept (delete_failed).
            if self.apply:
                return entry.get("worktree_removed", False)
            return entry["action"] == action and entry.get("worktree") is not None

        report["summary"] = {
            # A Run whose directory was already gone removes only its worktree.
            "runs": sum(entry["action"] == action and entry.get("run_directory") is not None for entry in entries),
            "worktrees": sum(worktree_removed(entry) for entry in entries)
            + sum(entry["action"] == action for entry in orphans),
            "bytes": sum(entry.get("bytes", 0) for entry in entries + grouped + staging if entry["action"] == action),
            "kept": sum(entry["action"] == "keep" for entry in entries + orphans + grouped + staging),
        }
        if grouped:
            report["summary"]["tasks"] = sum(t["action"] == action for t in grouped)
            report["summary"]["runs"] += sum(len(t["run_ids"]) for t in grouped if t["action"] == action)
        # Preserve the active Run view for callers tracking parallel Workers. These
        # are informational only. The task has already been counted once above.
        for run in runs:
            if run["run_id"] in protected and run["state"] not in EXECUTION_TERMINAL_STATES:
                entries.append(dict(run_id=run["run_id"], state=run["state"], action="keep",
                                    acceptance_status=run["acceptance_status"], finished_at=run["finished_at"],
                                    reason="run_not_finished"))
        return report


def cleanup(manager, config, *, older_than_days=None, apply=False):
    return Cleanup(manager, config, older_than_days=older_than_days, apply=apply).run()


def read_only_manager(config):
    """A Run Manager over the existing Ledger that never creates, migrates or writes it; None without one.
    Cleanup only reads the runs table, so it needs no GrantLedger initialization."""
    if not config.database.is_file():
        return None
    return RunManager(SimpleNamespace(database=config.database, clock=utc_now))


def doctor_summary(config):
    """Counts for doctor.ps1: what `mah cleanup --apply` would remove right now. Never deletes anything."""
    report = cleanup(read_only_manager(config), config)
    return report["summary"] | {"older_than_days": report["older_than_days"], "disabled": report["disabled"]}
