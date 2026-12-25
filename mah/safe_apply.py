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
When later edits stop recovery, only the author can end the attempt (settle).

Windows and Linux, local filesystems. Assumes trusted controller storage and
stable directory ancestors during each OS call, like directory-v1. Handles
process termination, not arbitrary storage failure or hostile kernel races.

Only contents change. A replaced file keeps its access and a new one gets what
its folder gives (file_access), set while it is still in the private folder.
"""
from contextlib import closing, contextmanager
import ctypes
from dataclasses import asdict, dataclass
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import sys
from uuid import uuid4

from . import delegate_workspace as dw, delivery_artifact as artifact, file_access
from .atomic_io import atomic_write
from .db import transaction
from .delivery_ledger import _decision_grant, _latest_joint_report, _require
from .delivery_service import digest
from .ledger import RUN_ID, SHA256, LedgerError, event, path_identity, timestamp, valid_id
from .ledger_reader import connect_read_only


@dataclass(frozen=True)
class ApplyDecision:
    """Controller attestation bound to the user's final delivery decision."""
    action: str
    delivery_id: str
    receipt_sha256: str
    verification_receipt_sha256: str
    decision_sha256: str
    report_sha256: str | None = None
    acceptance_sha256: str | None = None


@artifact._receipt_errors
def verify_joint_apply_binding(binding, scope, snapshot, source, receipt, view, check, verified, tests,
                               report_sha256, acceptance_sha256, expires_at):
    """Cryptographically bind a joint_task apply to its verified candidate review and joint report."""
    from . import candidate_review, joint_report
    from .delivery_ledger import joint_expiry

    joint = scope['joint_task']
    _require(isinstance(joint, dict) and joint.get('integrated') is True
             and isinstance(joint.get('task_id'), str)
             and valid_id(SHA256, joint.get('integrated_review_sha256'))
             and valid_id(SHA256, joint.get('integrated_task_sha256'))
             and isinstance(joint.get('integrated_review_path'), str)
             and bool(joint['integrated_review_path'].strip()),
             'Joint task must gate, verify and accept the integrated candidate before apply')
    _require(valid_id(SHA256, report_sha256) and valid_id(SHA256, acceptance_sha256),
             'Joint task apply requires bound report and acceptance digests')
    team = joint.get('version') == 2
    if team:
        from .team_delivery import verify_candidate

        review = verify_candidate(joint)
        writes = snapshot['write_scope']
        _require(joint['kind'] == 'integration' and writes == scope['write_scope']
                 and snapshot['read_scope'] == scope['read_scope']
                 == sorted(joint['shared'] + review.get('acceptance_only', []))
                 and all(action == 'modify' for action in writes.values())
                 and review['candidate']['changes'].keys() <= writes.keys()
                 and review['base_modes_sha256'] == receipt['base_modes_sha256']
                 and review['controller_source_sha256'] == joint['baseline']
                 == receipt['source_manifest_sha256'] == dw._digest(source),
                 'Team candidate differs from the integrated source or modify-only scope')
        _require(view['override_seq'] is None and verified['override_seq'] is None
                 and check['result']['verdict'] == 'READY', 'Team writeback requires a passing gate')
    else:
        joint_writes = set(joint['controller']['write_scope']) | set(joint['worker']['write_scope'])
        joint_shared = set(joint.get('shared', ()))
        _require(set(snapshot['write_scope']) == joint_writes and set(snapshot['read_scope']) == joint_shared,
                 'Integrated joint scope must exactly match participant write scopes and shared files')
        sealed_review = candidate_review.SealedCandidate(
            joint['task_id'], joint['integrated_task_sha256'],
            Path(joint['integrated_review_path']), joint['integrated_review_sha256'],
        )
        review = candidate_review.verify_candidate(sealed_review)
    joint_dir = binding.control.parent / 'joint'
    _require(os.path.lexists(joint_dir), 'Missing joint delivery report')
    report_raw = dw._read(joint_dir, f'{report_sha256}.json', 32 * artifact.MIB, check_streams=True)
    _require(report_raw is not None, 'Missing or corrupt joint delivery report')
    report_doc = artifact._json(report_raw, canonical=team)
    try:
        verified_report = joint_report.verify_report(report_doc)
        _require(verified_report['format'] == ('team-report-v1' if team else 'joint-report-v1'),
                 'Report does not belong to this collaboration type')
        if team:
            expected = joint_report.team_subject_from_review(
                review, candidate_sha256=joint['integrated_review_sha256'], source_sha256=joint['baseline'])
            _require(verified_report['subject'] == expected and verified_report['gate']['override'] is None,
                     'Team report differs from the sealed candidate or relies on a gate override')
    except joint_report.ReportError as exc:
        raise LedgerError(20, 'Invalid joint delivery report: ' + str(exc)) from exc
    subject = verified_report['subject']
    report_gate = verified_report['gate']
    report_acceptance = verified_report['acceptance']
    _require(report_doc['report_sha256'] == report_sha256
             and verified_report['acceptance_sha256'] == acceptance_sha256
             and not verified_report['blockers']
             and report_gate is not None and report_acceptance is not None,
             'Joint delivery report does not authorize apply')
    _require(subject['task_id'] == joint['task_id'] == review['task_id']
             and subject['candidate_sha256'] == joint['integrated_review_sha256']
             and subject['source_head'] == review['source_head'] == source['source_head']
             and subject['base_manifest_sha256'] == review['base_manifest_sha256'] == receipt['base_manifest_sha256'],
             'Joint report baseline or review receipt mismatch')
    _require(subject['candidate_manifest_sha256'] == review['candidate']['manifest_sha256']
             == receipt['candidate_manifest_sha256']
             and subject['candidate_modes_sha256'] == joint_report.digest(review['candidate']['modes'])
             == receipt['candidate_modes_sha256']
             and subject['candidate_patch_sha256'] == review['candidate']['patch_sha256']
             == receipt['patch_sha256'],
             'Integrated candidate bytes, modes or patch differ from approved joint report')
    _require(report_gate['check']['check_id'] == view['check_id'] == check['check_id']
             and report_gate['check']['check_receipt_sha256'] == check['check_receipt_sha256']
             and report_acceptance['verification_receipt_sha256'] == verified['verification_receipt_sha256']
             and report_acceptance['verified_at'] == verified['verified_at']
             and report_acceptance['expires_at'] == expires_at == joint_expiry(verified['verified_at'])
             and report_acceptance['tests'] == joint_report.project_tests(tests)
             and verified_report['acceptance_plan'] == {
                 test['test_id']: joint_report.test_spec_sha256(test) for test in scope['acceptance_plan']},
             'Joint report gate or independent verification does not match integrated delivery')
    return review, verified_report


class _JointExpired(LedgerError):
    def __init__(self, seq):
        super().__init__(10, '首次寫回前驗收已過期。未寫回，任務已結束。請重新出卡。')
        self.seq = seq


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
    payload = decision['payload']
    expected_report = payload.get('report_sha256')
    expected_acceptance = payload.get('acceptance_sha256')
    _require(decision['seq'] == view['seq'] and decision['kind'] == 'decision'
             and decision['actor'] == 'user' and payload['decision'] == 'accept_and_apply'
             and isinstance(payload.get('expires_at'), str)
             and approval == ApplyDecision('accept_and_apply', view['delivery_id'], view['receipt_sha256'],
                                           payload['verification_receipt_sha256'],
                                           payload['decision_sha256'],
                                           expected_report, expected_acceptance),
             'Explicit, unexpired accept_and_apply for this delivery and verification is required')
    deadline = None
    if 'joint_task' in scope:
        joint = scope['joint_task']
        _require(isinstance(joint, dict) and joint.get('integrated') is True
                 and valid_id(SHA256, joint.get('integrated_review_sha256')),
                 'Joint task must gate, verify and accept the integrated candidate before apply')
        _require(expected_report is not None and expected_acceptance is not None,
                 'Joint task apply requires bound report and acceptance digests')
        if 'joint_card_id' in joint or joint.get('version') == 2:
            service.journal.require_joint_approval(run_id, payload)
            pending = status(service, run_id)
            _require(pending and pending['phase'] == 'preparing' and pending['started'] == 0
                     and pending['delivery_seq'] == decision['seq'], 'Missing joint writeback authorization')
            deadline = payload['expires_at']
    if datetime.fromisoformat(timestamp(service.ledger.clock())) >= datetime.fromisoformat(payload['expires_at']):
        if deadline:
            raise _JointExpired(view['seq'])
        raise LedgerError(20, 'Explicit, unexpired accept_and_apply for this delivery and verification is required')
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
    _require(bool(scope.get('acceptance_plan')) and bool(tests),
             'Independent acceptance tests are required before apply')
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
    if 'joint_task' in scope:
        verify_joint_apply_binding(
            binding, scope, snapshot, source, receipt, view, check, verified, tests,
            expected_report, expected_acceptance, payload['expires_at'],
        )
    return view, sealed, receipt, snapshot, source, scope, deadline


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
        return _status(db, run_id)


def _status(db, run_id):
    for row in db.execute("SELECT detail_json FROM run_events WHERE run_id=? "
                          "AND (actor='mah' OR (actor='user' AND to_state='ACCEPTED')) "
                          "AND detail_json IS NOT NULL ORDER BY id DESC", (run_id,)):
        detail = json.loads(row[0])
        if 'safe_apply' in detail:
            return detail['safe_apply']
        if detail.get('joint_writeback_pending'):
            # The decision transaction committed, but no preparatory work was journaled.
            return dict(run_id=run_id, phase='preparing', started=0, joint_writeback_pending=True,
                        delivery_seq=detail['delivery_seq'])
    return None


def _checked_status(service, run_id, recovery_sha256):
    result = status(service, run_id)
    if recovery_sha256 is not None:
        _require(result and result['phase'] == 'preparing' and result['started'] == 0
                 and digest(result) == recovery_sha256, 'Pending writeback changed before recovery')
    return result


def _record(service, result, phase, *, first_write_deadline=None, team_source=None, **fields):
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
        if first_write_deadline:
            pin = _latest_joint_report(db, run_id)
            _require(pin and all(pin[key] == result['approval'][key] for key in
                                 ('report_sha256', 'acceptance_sha256', 'verification_receipt_sha256')),
                     'Joint report changed before first write')
            _, joint = _decision_grant(db, run_id)
            _require(joint and (joint.get('version') == 2) == (team_source is not None),
                     'Writeback scope does not match the approved integration')
            if team_source is not None:
                from .team_delivery import require_team_write

                # The decision, original approval and discussion must still agree
                # when committing the first durable intent to touch the project.
                folder, snapshot, source, scope = team_source
                _require(_status(db, run_id) == dict(run_id=run_id, phase='preparing', started=0,
                                                     delivery_seq=result['delivery_seq'], approval=result['approval']),
                         'Team writeback preparation changed before first write')
                decided_at = require_team_write(db, service, run_id, result['approval'])
                plan = _backup(folder, result)
                for number, item in enumerate(plan['files']):
                    _require(item['before'] and item['after'] and scope['write_scope'].get(item['path']) == 'modify',
                             'Team writeback may only modify existing approved files')
                    _expect(folder, f'new-{number}', item['after'])
                _source(_target(plan), snapshot, source, scope=scope)
        now = timestamp(service.ledger.clock())
        if first_write_deadline and team_source is not None:
            _require(now >= decided_at, '團隊寫回時間早於作者決定，請檢查本機時鐘')
        if first_write_deadline and now >= first_write_deadline:
            raise _JointExpired(result['delivery_seq'])
        event(db, run_id, now, run['state'], run['state'], {'safe_apply': result})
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


def _validate_text(raw, limit):
    _require(len(raw) <= limit, 'Snapshot file byte budget exceeded')
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise LedgerError(20, 'Snapshot requires UTF-8 text without secrets, NUL or LFS pointers') from exc
    if ('\0' in text or dw.SECRET_TEXT.search(text)
            or text.lstrip('\ufeff').startswith('version https://git-lfs.github.com/spec/v1')):
        raise LedgerError(20, 'Snapshot requires UTF-8 text without secrets, NUL or LFS pointers')


def _read_fd(fd, limit):
    chunks, total = [], 0
    while total <= limit:
        chunk = os.read(fd, min(65536, limit + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b''.join(chunks)


def _fingerprint(root, path, limit=1024 * 1024):
    """Read bytes and stat metadata from a single open file descriptor/handle."""
    dw._path(path)
    root = dw._directory(root)
    parts = path.split('/')
    if os.name == 'nt':
        current = root
        for part in parts[:-1]:
            current /= part
            if not os.path.lexists(current):
                return None
            dw._info(current, True)
            _require(not os.path.lexists(current / '.git'), 'Snapshot cannot cross a nested Git repository')
        target = root / path
        if not os.path.lexists(target):
            return None
        linfo = dw._info(target)
        try:
            named = dw.has_named_data_stream(target)
        except OSError as exc:
            raise LedgerError(30, '無法完整列舉檔案的 Windows 資料流') from exc
        _require(not named, '檔案含有非預設的 Windows 資料流（ADS）')
        fd = None
        try:
            fd = os.open(target, os.O_RDONLY | getattr(os, 'O_BINARY', 0))
            info = os.fstat(fd)
            _require(stat.S_ISREG(info.st_mode) and bool(info.st_ino) and info.st_nlink == 1
                     and (info.st_dev, info.st_ino) == (linfo.st_dev, linfo.st_ino),
                     'Snapshot refuses links, reparse points and special files')
            _require(info.st_size <= limit, 'Snapshot file byte budget exceeded')
            raw = _read_fd(fd, limit)
            after = os.fstat(fd)
            _require((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                     == (info.st_dev, info.st_ino, len(raw), info.st_mtime_ns),
                     'File changed during fingerprint read')
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise LedgerError(20, 'Snapshot refuses links, reparse points and special files') from exc
        finally:
            if fd is not None:
                os.close(fd)
        try:
            named_after = dw.has_named_data_stream(target)
        except OSError as exc:
            raise LedgerError(30, '無法完整列舉檔案的 Windows 資料流') from exc
        _require(not named_after, '檔案含有非預設的 Windows 資料流（ADS）')
        _validate_text(raw, limit)
        return dict(sha256=sha256(raw).hexdigest(), mode=stat.S_IMODE(info.st_mode),
                    identity=[info.st_dev, info.st_ino], mtime_ns=info.st_mtime_ns)

    dir_flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    file_flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    dfd = None
    fd = None
    try:
        root_info = dw._info(root, True)
        dfd = os.open(root, dir_flags)
        opened_root = os.fstat(dfd)
        _require(stat.S_ISDIR(opened_root.st_mode)
                 and (opened_root.st_dev, opened_root.st_ino) == (root_info.st_dev, root_info.st_ino),
                 'Snapshot refuses links, reparse points and special files')
        for part in parts[:-1]:
            try:
                next_dfd = os.open(part, dir_flags, dir_fd=dfd)
            except FileNotFoundError:
                return None
            os.close(dfd)
            dfd = next_dfd
            dinfo = os.fstat(dfd)
            _require(stat.S_ISDIR(dinfo.st_mode) and bool(dinfo.st_ino),
                     'Snapshot refuses links, reparse points and special files')
            try:
                os.stat('.git', dir_fd=dfd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                _require(False, 'Snapshot cannot cross a nested Git repository')
        try:
            fd = os.open(parts[-1], file_flags, dir_fd=dfd)
        except FileNotFoundError:
            return None
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and bool(info.st_ino) and info.st_nlink == 1,
                 'Snapshot refuses links, reparse points and special files')
        _require(info.st_size <= limit, 'Snapshot file byte budget exceeded')
        raw = _read_fd(fd, limit)
        after = os.fstat(fd)
        _require((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                 == (info.st_dev, info.st_ino, len(raw), info.st_mtime_ns),
                 'File changed during fingerprint read')
    except OSError as exc:
        raise LedgerError(20, 'Snapshot refuses links, reparse points and special files') from exc
    finally:
        if fd is not None:
            os.close(fd)
        if dfd is not None:
            os.close(dfd)
    _validate_text(raw, limit)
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


def _source(repo, snapshot, source, *, scope=None):
    _require(dw._identity(dw._directory(repo)) == snapshot['repo_identity'], 'Source identity changed')
    _require(not any(dw._git_alias(p) for p in repo.parts) and
             Path(dw._git(repo, 'rev-parse', '--show-toplevel').decode().strip()).resolve() == repo,
             'Source is no longer the original Git worktree root')
    actual, raw, modes = dw._source(repo, snapshot['read_scope'], snapshot['write_scope'],
                                    dw._limits(snapshot['limits']), source['excluded'], portable=source.get('portable_ignore'))
    _require(actual == source and modes == snapshot['modes']
             and digest({'files': {p: dw._entry(b) for p, b in raw.items()}}) == snapshot['base_manifest_sha256'],
             'Selected source, common base, HEAD or index changed')
    if isinstance(scope, dict) and 'joint_task' in scope:
        joint = scope['joint_task']
        if joint.get('version') == 2:
            # Team integration snapshots already include all three participants and shared inputs.
            _require(joint['kind'] == 'integration' and raw.keys() == actual['files'].keys()
                     and dw._digest(actual) == joint['baseline'], 'Team common baseline changed')
        else:
            paths = sorted(set(joint['controller']['write_scope']) | set(joint['worker']['write_scope'])
                           | set(joint.get('shared', ())))
            common, blobs, _ = dw._source(repo, paths, {}, dw.SnapshotLimits())
            _require(len(blobs) == len(paths) and dw._digest(common) == joint['baseline'],
                     'Joint common baseline changed')
    return raw


def _stage_parents(folder, repo, path, parents):
    for parent in reversed(Path(path).parents):
        if parent == Path('.'):
            continue
        key = parent.as_posix()
        if key in parents:
            continue
        directory = repo / parent
        stage = access = None
        if not os.path.lexists(directory):
            stage = f'dir-{len(parents)}'
            above = _destination(folder, repo, key, dict(parents=parents))
            directory = folder / stage
            with file_access.as_in(above, folder) as place:
                (place / stage).mkdir()
                (place / stage).rename(directory)
            access = file_access.digest(directory)
        identity = dw._identity(dw._directory(directory))
        _require(identity[0] == dw._identity(folder)[0], 'Cross-volume target directory')
        parents[key] = dict(stage=stage, identity=identity) | (dict(access=access) if stage else {})


def _destination(folder, repo, path, plan):
    """The folder that path goes into: in the project, or still staged next to the new files."""
    parent = Path(path).parent
    stage = parent != Path('.') and plan['parents'][parent.as_posix()]['stage']
    return folder / stage if stage else repo / parent


def _stage_file(folder, number, before, old_mode, new_mode, raw, like=None):
    """like is the file that this one replaces, or the folder that a new file goes into."""
    name = f'new-{number}'
    if os.name == 'nt':
        _require(new_mode == (old_mode or '100644'), 'Cannot change Git executable mode on Windows')
    if like is not None and not before:
        with file_access.as_in(like, folder) as place:
            file_access.create(place / name, raw, executable=new_mode == '100755')
            (place / name).rename(folder / name)
        _require(new_mode != '100755' or os.name == 'nt' or (folder / name).stat().st_mode & 0o111,
                 'Unrepresentable executable mode')
    else:
        atomic_write(folder / name, raw)
        mode = before['mode'] if before else 0o644
        if os.name != 'nt':
            if new_mode != old_mode:
                mode = (mode | ((mode & 0o444) >> 2)) if new_mode == '100755' else mode & ~0o111
            _require(bool(mode & 0o111) == (new_mode == '100755'), 'Unrepresentable executable mode')
            (folder / name).chmod(mode)
        if like is not None:
            file_access.keep(like, folder / name, mode)
    staged = _fingerprint(folder, name)
    _require(staged and staged['sha256'] == sha256(raw).hexdigest(), 'Staging failed')
    return staged


def _prepare(folder, sealed, receipt, snapshot, source, scope=None):
    repo = Path(snapshot['repo_path'])
    originals = _source(repo, snapshot, source, scope=scope)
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
        _stage_parents(folder, repo, path, plan['parents'])
        after, access = None, [file_access.digest(repo / path) if before else None, None]
        if new:
            raw = dw._read(sealed.path / 'candidate', path, check_streams=True)
            _require(raw is not None and dw._entry(raw) == new, 'Candidate changed while staging')
            after = _stage_file(folder, number, before, base.get(path), candidate[path], raw,
                                repo / path if before else _destination(folder, repo, path, plan))
            access[1] = file_access.digest(folder / f'new-{number}')
        plan['files'].append(dict(path=path, before=before, after=after, access=access))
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
            if side == 'after' or not _restored(repo, item['path'], item['before']):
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
            _expect_access(directory, expected.get('access'))
        _require(dw._identity(directory) == expected['identity'] and not os.path.lexists(directory / '.git'),
                 'Parent directory or Git boundary changed')


def _guard(plan, source, count):
    """Compare the evolving worktree with the original source plus exactly our writes."""
    repo = _target(plan)
    trees, _, _, rules = dw._trees(repo)
    _require(all(source[k] == v for k, v in trees.items())
             and dw._ignore_fingerprint(repo, source['files'], rules, portable=source.get('portable_ignore')) == source['ignore_rules_sha256'],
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


def _expect_access(path, expected):
    # A plan of an older version has no such record. It can only be undone, never installed.
    _require(expected is None or file_access.digest(path) == expected,
             f'{path.name} 的存取權限剛剛有變動，或寫入後和預期不同')


def _install(folder, plan, number):
    item = plan['files'][number]
    repo, path = _target(plan), item['path']
    before, after = item.get('access', (None, None))
    _parents(plan, repo, path, install_from=folder)
    if item['before']:
        _expect_access(repo / path, before)
        _take(repo, path, folder, f'old-{number}', item['before'])
    if item['after']:
        _expect(folder, f'new-{number}', item['after'])
        _parents(plan, repo, path)
        _move(folder / f'new-{number}', repo / path)
        _expect_access(repo / path, after)
    _expect(repo, path, item['after'])
    _sync((repo / path).parent)
    _sync(folder)


def _restored(repo, path, before):
    """Whether the file already is what it was before the writeback, whoever put it back, for example with Git."""
    now = before and _fingerprint(repo, path)
    return bool(now) and now['sha256'] == before['sha256'] and bool(now['mode'] & 0o111) == bool(before['mode'] & 0o111)


def _undo(folder, plan, number):
    item = plan['files'][number]
    repo, path = _target(plan), item['path']
    before, after = item['before'], item['after']
    old, new = f'old-{number}', f'new-{number}'
    if _restored(repo, path, before):
        return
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
_ENDED = {'applied', 'rolled_back', 'aborted', 'settled'}  # settled: the author ended it with the project as it was


def recover(service, run_id, *, recovery_sha256=None):
    """Undo only outstanding writes. Safe to repeat, including after a second interruption."""
    with _locked(service, run_id) as folder:
        result = _checked_status(service, run_id, recovery_sha256)
        if result and result.get('joint_writeback_pending'):
            view = service.result(run_id)['delivery']
            if view['validity'] != 'valid':
                return _record(service, dict(run_id=run_id, started=0, delivery_seq=view['seq']),
                               'aborted', failure='delivery_invalidated')
            return result
        if result and result['phase'] in _PENDING:
            return _rollback(service, folder, result, result.get('failure', 'interrupted'))
        return result


def apply_accepted(service, run_id, *, approval, recovery_sha256=None):
    """Apply once. Only phase='applied' indicates success; failures raise.

    Pass the existing DeliveryService and a controller-issued ApplyDecision.
    Only joint recovery may rebuild interrupted staging before any applying event.
    Once writing has started, use recover to undo outstanding work.
    """
    _require(isinstance(approval, ApplyDecision) and approval.action == 'accept_and_apply',
             'Explicit accept_and_apply required')
    with _locked(service, run_id) as folder:
        previous = _checked_status(service, run_id, recovery_sha256)
        pending = previous and previous.get('joint_writeback_pending')
        restarting = recovery_sha256 is not None and not pending
        if previous and not pending and not restarting:
            _require(previous['phase'] == 'applied' and previous['approval'] == asdict(approval),
                     'Attempt already recorded; inspect status or recover')
            return previous
        result = dict(run_id=run_id, approval=asdict(approval), started=0)
        deadline = None
        try:
            view, sealed, receipt, snapshot, source, scope, deadline = _authorized(service, run_id, approval)
            result['delivery_seq'] = view['seq']
            if restarting:
                _require(deadline and previous['approval'] == result['approval']
                         and previous['delivery_seq'] == view['seq'], 'Interrupted preparation changed')
                # No applying event exists. Preserve incomplete staging and rebuild from the seal.
                if os.path.lexists(folder):
                    dw._directory(folder)
                    _move(folder, folder.with_name(run_id + '.interrupted-' + uuid4().hex))
            else:
                result = _record(service, result, 'preparing')
            plan = _prepare(folder, sealed, receipt, snapshot, source, scope)
            result = result | dict(plan_sha256=digest(plan))
            _backup(folder, result)
            # No changes to the target until every backup has been read back.
            _authorized(service, run_id, approval)
            team = scope.get('joint_task', {}).get('version') == 2
            if not team:  # Team sources are rechecked in the first applying transaction.
                _source(_target(plan), snapshot, source, scope=scope)
            for number in range(len(plan['files'])):
                _guard(plan, source, number)
                result = _record(service, result, 'applying', started=number + 1,
                                 first_write_deadline=deadline if number == 0 else None,
                                 team_source=(folder, snapshot, source, scope) if team and number == 0 else None)
                _install(folder, plan, number)
            _guard(plan, source, len(plan['files']))
            for number, item in enumerate(plan['files']):
                if item['before']:
                    _expect(folder, f'old-{number}', item['before'])
                if item['after']:
                    _expect_access(_target(plan) / item['path'], item['access'][1])
            _backup(folder, result)
            return _record(service, result, 'applied')
        except _JointExpired as exc:
            expired = _record(service, result, 'aborted', delivery_seq=exc.seq,
                              failure='acceptance_expired', message=str(exc))
            if recovery_sha256 is not None:
                return expired
            raise
        except BaseException as exc:
            # Re-read the commit point even on an ambiguous SQLite error.
            current = status(service, run_id)
            if (deadline and isinstance(exc, (KeyboardInterrupt, SystemExit))
                    and current and current['phase'] == 'preparing'):
                # Same recovery path as process death before the first project write.
                raise
            if current and current['phase'] in _PENDING and not current.get('joint_writeback_pending'):
                _rollback(service, folder, current, type(exc).__name__)
            raise
