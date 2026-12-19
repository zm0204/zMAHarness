"""Write an accepted directory-v1 delivery to its original worktree.

The trusted controller records ONE explicit "accept and apply" reply with
DeliveryService.decide and passes its ApplyDecision to apply_accepted. Never
synthesize that action from ACCEPTED. Only the final, gated AND independently
verified bytes can be installed. Integrate before sealing, or gate again.

One attempt per Run. Keep the ledger and its private sibling safe-apply/ on
the target volume, outside Git, Worker and Run cleanup. After interruption
call recover(service, run_id). It only undoes outstanding work. verify_backup
checks the original bytes independently of the delivery's retention period.
verify_result also checks the live paths against the recorded outcome.

Windows and Linux, local filesystems. Assumes trusted controller storage and
stable directory ancestors during each OS call, like directory-v1. Handles
process termination, not arbitrary storage failure or hostile kernel races.
"""
from contextlib import closing, contextmanager
import ctypes
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import sys

from . import delegate_workspace as dw, delivery_artifact as artifact
from .atomic_io import atomic_write
from .db import connect_read_only, transaction
from .delivery_ledger import _require
from .delivery_service import digest
from .ledger import RUN_ID, LedgerError, event, path_identity, timestamp, valid_id


@dataclass(frozen=True)
class ApplyDecision:
    """Controller attestation bound to the user's final delivery decision."""
    action: str
    delivery_id: str
    receipt_sha256: str
    verification_receipt_sha256: str
    decision_sha256: str


@artifact._receipt_errors
def _authorized(service, run_id, approval):
    run, scope, binding, card = service.context(run_id)
    view = service.journal.show(approval.delivery_id)
    _require(run['state'] == 'SUCCEEDED' and run['acceptance_status'] == 'ACCEPTED'
             and view['run_id'] == run_id and view['accepted'] == 'accepted'
             and view['validity'] == 'valid' and view['gate'] == 'ready' and view['verified'],
             'A valid, gated, verified and accepted delivery is required')
    history = service.history(approval.delivery_id)
    decision = history[-1]
    _require(decision['seq'] == view['seq'] and decision['kind'] == 'decision'
             and decision['actor'] == 'user' and decision['payload']['decision'] == 'accept'
             and approval == ApplyDecision('accept_and_apply', view['delivery_id'], view['receipt_sha256'],
                                           decision['payload']['verification_receipt_sha256'],
                                           decision['payload']['decision_sha256']),
             'Explicit accept_and_apply for this delivery and verification is required')
    sealed = service.journal._seal(view)
    receipt = artifact.verify_delivery(sealed)
    check = next(e['payload'] for e in reversed(history) if e['kind'] == 'check_finished')
    service.journal._check_evidence(sealed, check)
    verified = next(e['payload'] for e in reversed(history) if e['kind'] == 'verified')
    folder = binding.control.parent / 'verification' / verified['review_sha256']
    frozen = _document(folder, 'verification.receipt.json', approval.verification_receipt_sha256)
    _require(check['check_id'] == verified['check_id'] == view['check_id']
             and verified['override_seq'] == frozen['override_seq'] == view['override_seq']
             and verified['verification_receipt_sha256'] == approval.verification_receipt_sha256
             and verified['actual_tree'] == frozen['actual_tree'] == receipt['candidate_tree']
             and verified['actual_manifest_sha256'] == digest(frozen['actual_manifest'])
             == receipt['candidate_manifest_sha256'] and frozen['actual_modes'] == receipt['candidate_modes']
             and frozen['evidence']['apply_base_source_sha256'] == receipt['source_manifest_sha256']
             and frozen['evidence']['delivery_receipt_sha256'] == sealed.receipt_sha256
             and frozen['evidence']['confirmed'] is True,
             'The final integrated candidate must pass the gate and independent verification unchanged')
    tests = frozen['evidence']['tests']
    _require(digest(tests) == verified['tests_sha256'], 'Verification test binding changed')
    for index, test in enumerate(tests):
        _require(test['exit_code'] == 0, 'Verification failed')
        for stream in ('stdout', 'stderr'):
            raw = dw._read(folder, f'{index}.{stream}.log', 8 * artifact.MIB, check_streams=True)
            _require(raw is not None and sha256(raw).hexdigest() == test[stream + '_sha256'],
                     'Archived verification log changed')

    snapshot, source, base = dw._load(binding, allow_missing=True)
    base_root = binding.control / 'base'
    _require(receipt['snapshot_receipt_sha256'] == binding.receipt_sha256
             and receipt['card_sha256'] == card and snapshot['run_id'] == run_id
             and snapshot['repo_path'] == str(binding.repo) and path_identity(binding.repo) == run['repo_root']
             and snapshot['source_manifest_sha256'] == receipt['source_manifest_sha256']
             and snapshot['base_manifest_sha256'] == receipt['base_manifest_sha256']
             and snapshot['modes'] == receipt['base_modes'] and snapshot['write_scope'] == scope['write_scope']
             and snapshot['read_scope'] == scope['read_scope']
             and dw.inventory(base_root, snapshot['limits'], check_streams=True) == base
             and artifact._modes(base_root, base['files'], snapshot['modes']) == snapshot['modes'],
             'Run, source, common base or scope mismatch')
    return view, sealed, receipt, snapshot, source


def _document(folder, name, expected):
    raw = dw._read(folder, name, 32 * artifact.MIB, check_streams=True)
    _require(raw is not None and sha256(raw).hexdigest() == expected, 'Missing or corrupt ' + name)
    return artifact._json(raw, canonical=True)


@contextmanager
def _locked(service, run_id):
    _require(valid_id(RUN_ID, run_id), 'Invalid Run ID')
    root = dw._outside(service.manager.database.parent / 'safe-apply')
    _require(not any(dw._git_alias(p) for p in root.parts), 'Control storage inside Git metadata')
    root.mkdir(mode=0o700, exist_ok=True)
    dw._directory(root)
    lock = root / 'writer.lock'
    if os.path.lexists(lock):
        dw._info(lock)
    # One controller store, one writer. OS releases the lock even on hard exit.
    with lock.open('a+b') as handle:
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise LedgerError(30, 'Another apply or recovery is active') from exc
        yield root / run_id


def status(service, run_id):
    """Last durable result, separate from the immutable acceptance decision."""
    with closing(connect_read_only(service.manager.database)) as db:
        for row in db.execute("SELECT detail_json FROM run_events WHERE run_id=? AND actor='mah' "
                              "AND detail_json IS NOT NULL ORDER BY id DESC", (run_id,)):
            detail = json.loads(row[0])
            if 'safe_apply' in detail:
                return detail['safe_apply']
    return None


def _record(service, result, phase, **fields):
    result = result | dict(phase=phase) | fields
    run_id = result['run_id']
    with transaction(service.manager.database) as db:
        run = service.manager._run(db, run_id)
        if phase == 'preparing':
            # The OS lock is released by process death. Don't layer another
            # accepted Run over an interrupted transaction for the same repo.
            rows = db.execute(
                "SELECT e.run_id, e.detail_json FROM run_events e JOIN runs r ON r.run_id=e.run_id "
                "WHERE r.repo_root=? AND e.actor='mah' AND e.detail_json LIKE '%\"safe_apply\"%' "
                "ORDER BY e.id DESC", (run['repo_root'],))
            seen = set()
            for previous, raw in rows:
                entry = json.loads(raw).get('safe_apply')
                if entry and previous not in seen:
                    _require(entry['phase'] not in _PENDING, 'Recover the previous apply for this repository')
                    seen.add(previous)
        if phase in {'preparing', 'applying', 'applied'}:
            row = db.execute('SELECT max(seq) FROM delivery_events WHERE delivery_id=?',
                             (result['approval']['delivery_id'],)).fetchone()
            _require(row[0] == result['delivery_seq'] and run['state'] == 'SUCCEEDED'
                     and run['acceptance_status'] == 'ACCEPTED', 'Delivery changed during apply')
        event(db, run_id, timestamp(service.ledger.clock()), run['state'], run['state'],
              {'safe_apply': result})
    return result


def _move(source, destination):
    """Atomic no-clobber move, also for the rollback path. Never emulate with exists + replace."""
    if os.name == 'nt':
        os.rename(source, destination)
    elif sys.platform == 'linux':
        rename = ctypes.CDLL(None, use_errno=True).renameat2
        # AT_FDCWD, RENAME_NOREPLACE
        if rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1):
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
    else:
        raise LedgerError(30, 'No supported no-replace rename on this platform')


def _fingerprint(root, path):
    raw = dw._read(root, path, check_streams=True)
    if raw is None:
        return None
    info = dw._info(root / path)
    return dict(sha256=sha256(raw).hexdigest(), mode=stat.S_IMODE(info.st_mode),
                identity=[info.st_dev, info.st_ino], mtime_ns=info.st_mtime_ns)


def _expect(root, path, expected):
    _require(_fingerprint(root, path) == expected, 'File changed: ' + path)


def _target(plan):
    repo = dw._directory(plan['repo'])
    _require(dw._identity(repo) == plan['identity'], 'Target repository identity changed')
    return repo


def _sync(folder):
    if os.name != 'nt':
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _source(repo, snapshot, source):
    _require(dw._identity(dw._directory(repo)) == snapshot['repo_identity'], 'Source identity changed')
    _require(not any(dw._git_alias(p) for p in repo.parts) and
             Path(dw._git(repo, 'rev-parse', '--show-toplevel').decode().strip()).resolve() == repo,
             'Source is no longer the original Git worktree root')
    actual, raw, modes = dw._source(repo, snapshot['read_scope'], snapshot['write_scope'],
                                    dw._limits(snapshot['limits']), source['excluded'])
    _require(actual == source and modes == snapshot['modes']
             and digest({'files': {p: dw._entry(b) for p, b in raw.items()}}) == snapshot['base_manifest_sha256'],
             'Selected source, common base, HEAD or index changed')
    return raw


def _stage_parents(folder, repo, path, parents):
    for parent in reversed(Path(path).parents):
        if parent == Path('.'):
            continue
        key = parent.as_posix()
        if key in parents:
            continue
        directory = repo / parent
        stage = None
        if not os.path.lexists(directory):
            stage = f'dir-{len(parents)}'
            directory = folder / stage
            directory.mkdir(mode=0o700)
        identity = dw._identity(dw._directory(directory))
        _require(identity[0] == dw._identity(folder)[0], 'Cross-volume target directory')
        parents[key] = dict(stage=stage, identity=identity)


def _stage_file(folder, number, before, old_mode, new_mode, raw):
    name = f'new-{number}'
    atomic_write(folder / name, raw)
    if os.name == 'nt':
        _require(new_mode == (old_mode or '100644'), 'Cannot change Git executable mode on Windows')
    else:
        mode = before['mode'] if before else 0o644
        if new_mode != old_mode:
            mode = (mode | ((mode & 0o444) >> 2)) if new_mode == '100755' else mode & ~0o111
        (folder / name).chmod(mode)
        _require(bool(mode & 0o111) == (new_mode == '100755'), 'Unrepresentable executable mode')
    staged = _fingerprint(folder, name)
    _require(staged and staged['sha256'] == sha256(raw).hexdigest(), 'Staging failed')
    return staged


def _prepare(folder, sealed, receipt, snapshot, source):
    repo = Path(snapshot['repo_path'])
    originals = _source(repo, snapshot, source)
    folder.mkdir(mode=0o700)
    _require(dw._identity(folder)[0] == snapshot['repo_identity'][0], 'Control and target must share a volume')
    plan = dict(version=1, run_id=sealed.run_id, receipt_sha256=sealed.receipt_sha256, repo=str(repo),
                identity=snapshot['repo_identity'], parents={}, files=[])
    base, candidate = receipt['base_modes'], receipt['candidate_modes']
    for path in dw._paths([*base, *candidate]):
        old, new = receipt['files'].get('base/' + path), receipt['files'].get('candidate/' + path)
        if old == new and base.get(path) == candidate.get(path):
            continue
        action = 'create' if old is None else 'delete' if new is None else 'modify'
        _require(not dw._denied(path) and snapshot['write_scope'].get(path) == action,
                 'Change outside the approved write scope')
        number = len(plan['files'])
        before = _fingerprint(repo, path)
        _require((before is None if old is None else before and before['sha256'] == old['sha256']),
                 'Target changed before backup')
        if before:
            _require(not before['mode'] & 0o7000, 'Special permission bits are unsupported')
            atomic_write(folder / f'backup-{number}', originals[path])
        after = None
        if new:
            raw = dw._read(sealed.path / 'candidate', path, check_streams=True)
            _require(raw is not None and dw._entry(raw) == new, 'Candidate changed while staging')
            after = _stage_file(folder, number, before, base.get(path), candidate[path], raw)
        _stage_parents(folder, repo, path, plan['parents'])
        plan['files'].append(dict(path=path, before=before, after=after))
    _require(plan['files'] and len(plan['files']) == len(receipt['changes']), 'Invalid change set')
    atomic_write(folder / 'plan.json', dw.canonical(plan))
    _sync(folder)
    _sync(folder.parent)
    return plan


def _backup(folder, result):
    dw._outside(folder)
    plan = _document(folder, 'plan.json', result['plan_sha256'])
    _require(plan['version'] == 1 and plan['run_id'] == result['run_id']
             and plan['receipt_sha256'] == result['approval']['receipt_sha256'], 'Backup binding mismatch')
    for number, item in enumerate(plan['files']):
        if item['before']:
            raw = dw._read(folder, f'backup-{number}', check_streams=True)
            _require(raw is not None and sha256(raw).hexdigest() == item['before']['sha256'],
                     'Backup verification failed')
    return plan


def verify_backup(service, run_id):
    """Rehash all saved preimages against the independent ledger anchor."""
    with _locked(service, run_id) as folder:
        result = status(service, run_id)
        _require(result and result.get('plan_sha256'), 'No published backup')
        return _backup(folder, result)


def verify_result(service, run_id):
    """Recheck the terminal outcome without replaying any writes or changing history."""
    with _locked(service, run_id) as folder:
        result = status(service, run_id)
        _require(result and result['phase'] in {'applied', 'rolled_back'}, 'No completed apply or recovery')
        plan = _backup(folder, result)
        repo = _target(plan)
        side = 'after' if result['phase'] == 'applied' else 'before'
        for item in plan['files'][:result['started']]:
            if item[side]:
                _parents(plan, repo, item['path'])
            _expect(repo, item['path'], item[side])
        return result


def _parents(plan, repo, path, *, install_from=None):
    for parent in reversed(Path(path).parents):
        if parent == Path('.'):
            continue
        expected = plan['parents'][parent.as_posix()]
        directory = repo / parent
        if install_from and expected['stage'] and not os.path.lexists(directory):
            staged = install_from / expected['stage']
            _require(dw._identity(staged) == expected['identity'] and not any(staged.iterdir()),
                     'Staged directory changed')
            _move(staged, directory)
            _sync(directory.parent)
        _require(dw._identity(directory) == expected['identity'] and not os.path.lexists(directory / '.git'),
                 'Parent directory or Git boundary changed')


def _guard(plan, source, count):
    """Compare the evolving worktree with the original source plus exactly our writes."""
    repo = _target(plan)
    trees, _, _ = dw._trees(repo)
    _require(all(source[k] == v for k, v in trees.items())
             and dw._ignore_fingerprint(repo, source['files']) == source['ignore_rules_sha256'],
             'HEAD, index or ignore rules changed')
    changed = {item['path']: item['after' if i < count else 'before']
               for i, item in enumerate(plan['files'])}
    for path, record in source['files'].items():
        if path in changed:
            _expect(repo, path, changed[path])
        else:
            current, expected = _fingerprint(repo, path), record['worktree']
            if expected is None:
                _require(current is None, 'Absent source changed')
            else:
                _require(current and current['sha256'] == expected['sha256'] and
                         (os.name == 'nt' or bool(current['mode'] & 0o111) == (expected['mode'] == '100755')),
                         'Read-only source changed')


def _take(root, path, folder, name, expected):
    """Retain the displaced inode. A raced edit goes back only into an empty slot."""
    _expect(root, path, expected)
    _move(root / path, folder / name)
    try:
        _expect(folder, name, expected)
    except BaseException:
        dw._directory((root / path).parent)
        _move(folder / name, root / path)
        raise


def _install(folder, plan, number):
    item = plan['files'][number]
    repo, path = _target(plan), item['path']
    _parents(plan, repo, path, install_from=folder)
    if item['before']:
        _take(repo, path, folder, f'old-{number}', item['before'])
    if item['after']:
        _expect(folder, f'new-{number}', item['after'])
        _parents(plan, repo, path)
        _move(folder / f'new-{number}', repo / path)
    _expect(repo, path, item['after'])
    _sync((repo / path).parent)
    _sync(folder)


def _undo(folder, plan, number):
    item = plan['files'][number]
    repo, path = _target(plan), item['path']
    before, after = item['before'], item['after']
    old, new = f'old-{number}', f'new-{number}'
    # The rename itself moves the durable progress marker. A crash may occur
    # between ANY two moves, including the two halves of this rollback.
    if before:
        if not os.path.lexists(folder / old):
            _expect(repo, path, before)  # never taken, or already restored
            return
        _expect(folder, old, before)
    elif _fingerprint(repo, path) is None:
        return
    _parents(plan, repo, path)
    if after and not os.path.lexists(folder / new):
        # Published, so even a subsequent deletion of a modified file is
        # somebody else's change. Never infer "interrupted" from absence alone.
        _take(repo, path, folder, new, after)
    else:
        if after:
            _expect(folder, new, after)
        _expect(repo, path, None)
    if before:
        _parents(plan, repo, path)
        _move(folder / old, repo / path)
    _expect(repo, path, before)
    _sync((repo / path).parent)
    _sync(folder)


def _rollback(service, folder, result, failure):
    result = result | dict(failure=failure)
    if result['phase'] == 'preparing':
        return _record(service, result, 'aborted')
    try:
        plan = _backup(folder, result)
        repo = _target(plan)
    except (ValueError, OSError):
        return _record(service, result, 'recovery_required', conflicts=['backup_or_target'])
    conflicts = []
    for number in reversed(range(result['started'])):
        try:
            _undo(folder, plan, number)
        except (ValueError, OSError):
            conflicts.append(plan['files'][number]['path'])
    for path, parent in sorted(plan['parents'].items(), reverse=True):
        if not parent['stage'] or os.path.lexists(folder / parent['stage']):
            continue
        try:
            _target(plan)
            try:
                _parents(plan, repo, path)
            except FileNotFoundError:
                continue  # An earlier recovery already removed the parent.
            directory = repo / path
            if os.path.lexists(directory):
                _require(dw._identity(directory) == parent['identity'], 'Directory changed')
                directory.rmdir()  # Never recursively remove user files.
        except (ValueError, OSError):
            conflicts.append(path)
    return _record(service, result, 'recovery_required' if conflicts else 'rolled_back', conflicts=conflicts)


_PENDING = {'preparing', 'applying', 'recovery_required'}


def recover(service, run_id):
    """Undo only outstanding writes. Safe to repeat, including after a second interruption."""
    with _locked(service, run_id) as folder:
        result = status(service, run_id)
        if result and result['phase'] in _PENDING:
            return _rollback(service, folder, result, result.get('failure', 'interrupted'))
        return result


def apply_accepted(service, run_id, *, approval):
    """Apply once. Only phase='applied' indicates success; failures raise.

    Pass the existing DeliveryService and a controller-issued ApplyDecision.
    Call status after failure and recover on restart, never retry the writes.
    """
    _require(isinstance(approval, ApplyDecision) and approval.action == 'accept_and_apply',
             'Explicit accept_and_apply required')
    with _locked(service, run_id) as folder:
        previous = status(service, run_id)
        if previous:
            _require(previous['approval'] == asdict(approval) and previous['phase'] == 'applied',
                     'Attempt already recorded; inspect status or recover')
            return previous
        view, sealed, receipt, snapshot, source = _authorized(service, run_id, approval)
        result = _record(service, dict(run_id=run_id, approval=asdict(approval), delivery_seq=view['seq'],
                                       started=0), 'preparing')
        try:
            plan = _prepare(folder, sealed, receipt, snapshot, source)
            result = result | dict(plan_sha256=digest(plan))
            _backup(folder, result)
            # No changes to the target until every backup has been read back.
            _authorized(service, run_id, approval)
            _source(_target(plan), snapshot, source)
            for number in range(len(plan['files'])):
                _guard(plan, source, number)
                result = _record(service, result, 'applying', started=number + 1)
                _install(folder, plan, number)
            _guard(plan, source, len(plan['files']))
            for number, item in enumerate(plan['files']):
                if item['before']:
                    _expect(folder, f'old-{number}', item['before'])
            _backup(folder, result)
            return _record(service, result, 'applied')
        except BaseException as exc:
            # Re-read the commit point even on an ambiguous SQLite error.
            current = status(service, run_id)
            if current and current['phase'] in _PENDING:
                _rollback(service, folder, current, type(exc).__name__)
            raise
