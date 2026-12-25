"""Offline directory delivery orchestration. Checkers run outside SQL locks."""
from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict
import errno
from hashlib import sha256
import os
from os.path import lexists, normcase
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Lock
from uuid import uuid4

from . import delegate_workspace as dw, delivery_artifact as artifact
from .atomic_io import atomic_write
from .db import connect, transaction
from .delivery_ledger import (CORE, FIELDS, ID, TEAM_ONLY, DeliveryLedger, _decision_grant, _events,
                              _payload, _require, joint_expiry, require_manual_discard, require_unused_ref)
from .delivery_protocol import runner, validator
from .ledger import SHA256, LedgerError, event, path_identity, timestamp, valid_id
from .ledger_reader import connect_read_only
from .process_identity import probe_process
from .run_manager import _publish, _result_document
from .worker_result import annotate


def digest(value):
    return sha256(dw.canonical(value)).hexdigest()


def _timeout_evidence(folder, run):
    def read(name):
        raw = dw._read(folder, name, check_streams=True)
        _require(raw is not None, f'缺少 {name}，無法確認逾時紀錄')
        try:
            doc = artifact._json(raw)
        except (ValueError, RecursionError, LedgerError) as exc:
            raise LedgerError(20, f'{name} 格式無效') from exc
        _require(isinstance(doc, dict) and doc.get('run_id') == run['run_id']
                 and doc.get('task_sha256') == run['task_sha256'], f'{name} 與本 Run 不符')
        return doc, sha256(raw).hexdigest()

    process, receipt_hash = read('process.receipt.json')
    _require(process.get('tree_empty') is True, '程序收據未確認程序樹清空')
    capture, capture_hash = read('capture.json')
    _require(process.get('capture_sha256') == capture_hash, '程序收據與 capture.json 雜湊不符')
    _require(valid_id(SHA256, process.get('invocation_sha256'))
             and process['invocation_sha256'] == capture.get('invocation_sha256'), '程序收據與 capture.json 的派工雜湊不符')
    _require(capture.get('termination') == 'timeout' and capture.get('timed_out') is True,
             'capture.json 不是逾時紀錄')
    return dict(process_receipt_sha256=receipt_hash, capture_sha256=capture_hash)


_UNCERTAIN_CHECK = '舊 checker 的程序樹尚未確認結束'
_COLLECT_IN_PROGRESS = '收集進行中，請稍後再查狀態'
_COLLECT_GUARD = Lock()
_ACTIVE_COLLECTS = set()


class CollectionInProgress(LedgerError):
    def __init__(self, hint=''):
        super().__init__(30, _COLLECT_IN_PROGRESS + hint)


@contextmanager
def _collect_lock(parent, *, probe=False):
    # Combine an in-process guard (for same-thread or multi-thread re-entry) with
    # a non-inherited OS lock that releases automatically when the process exits.
    if not probe:
        parent.mkdir(parents=True, exist_ok=True)
    lock_path = parent / '.collect.lock'
    key = normcase(str(lock_path.resolve()))
    with _COLLECT_GUARD:
        if key in _ACTIVE_COLLECTS:
            raise CollectionInProgress()
        _ACTIVE_COLLECTS.add(key)
    try:
        with lock_path.open('rb' if probe else 'a+b') as lock:
            locked = False
            try:
                if os.name == 'nt':
                    import msvcrt
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                raise CollectionInProgress() from exc
            try:
                yield
            finally:
                if locked and os.name == 'nt':
                    try:
                        lock.seek(0)
                        msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
    finally:
        with _COLLECT_GUARD:
            _ACTIVE_COLLECTS.discard(key)


@contextmanager
def _check_lock(parent):
    # Use a non-inherited OS lock that releases on controller exit. Keep the inode
    # in place so every contender locks the same file, including during recovery.
    with (parent / '.check.lock').open('a+b') as lock:
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise LedgerError(30, '已有主控正在檢查此交付') from exc
        yield


def _process_record(pid):
    status, identity = probe_process(pid)
    _require(status == 'alive' and identity, _UNCERTAIN_CHECK)
    return dict(pid=pid, identity=identity)


def _tree_empty(staging, launcher, *, owner_gone=False):
    if launcher['phase'] == 'created':
        return launcher['job_assigned'] is False
    if launcher['phase'] == 'assigned':
        return sys.platform == 'win32' and launcher['job_assigned'] is True
    if launcher['phase'] not in {'releasing', 'released'}:
        return False
    if sys.platform == 'win32':
        return launcher['job_assigned'] is True and (launcher['job_empty'] is True or owner_gone)
    return (sys.platform == 'linux'
            and dw._read(staging, launcher['id'] + '.tree-empty', 0) == b'')


def _interrupted_launch(staging, binding):
    try:
        raw = dw._read(staging, 'LAUNCHED')
        _require(raw is not None, _UNCERTAIN_CHECK)
        record = validator.decode_json(raw)
        _require(type(record['version']) is int and record['version'] == 1
                 and record['binding'] == binding and record['platform'] == sys.platform, _UNCERTAIN_CHECK)

        def gone(process):
            pid, identity = process['pid'], process['identity']
            prefix = 'win:' if sys.platform == 'win32' else 'proc:'
            return (type(pid) is int and 0 < pid < 2**32 and isinstance(identity, str)
                    and identity.startswith(prefix) and len(identity) > len(prefix)
                    and probe_process(pid) == ('gone', None))

        _require(gone(record['owner']) and isinstance(record['launchers'], list), _UNCERTAIN_CHECK)
        ids = set()
        for launcher in record['launchers']:
            key = launcher['id']
            _require(len(key) == 32 and valid_id(ID, key) and key not in ids
                     and gone(launcher['process']) and _tree_empty(staging, launcher, owner_gone=True),
                     _UNCERTAIN_CHECK)
            ids.add(key)
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise LedgerError(30, _UNCERTAIN_CHECK) from exc
    return sha256(raw).hexdigest()


def _launch_observer(staging, binding):
    record = dict(version=1, binding=binding, platform=sys.platform, owner=_process_record(os.getpid()),
                  launchers=[])

    def persist():
        atomic_write(staging / 'LAUNCHED', dw.canonical(record))

    def observe(phase, process):
        # Persist a slot before Popen. After Popen, bind its identity, then record
        # successful Job assignment. Persist release intent before writing the
        # pipe and treat that intent as release even if the final write is lost.
        if phase == 'creating':
            launcher = dict(id=uuid4().hex, phase=phase, job_assigned=False, job_empty=False)
            record['launchers'].append(launcher)
        else:
            launcher = record['launchers'][-1]
            if phase == 'created':
                launcher['process'] = _process_record(process.pid)
            if phase == 'job_empty':
                launcher['job_empty'] = True  # Emitted after verified Stop and successful CloseHandle.
            else:
                launcher['phase'] = phase
                if phase == 'assigned':
                    launcher['job_assigned'] = True
        persist()
        return staging / (launcher['id'] + '.tree-empty')

    persist()
    return observe, record['launchers']


def checked_snapshot(scope, run_id, runs_root, workspace_path, *, before_dispatch=False):
    code = 10 if before_dispatch else 20
    try:
        snapshot = dw.SnapshotBinding(**{
            k: Path(v) if k in {'repo', 'worktree_root', 'runs_root'} else v
            for k, v in scope['snapshot'].items()
        })
    except (KeyError, TypeError, AttributeError) as exc:
        raise LedgerError(code, '缺少有效的快照綁定，請重新出卡') from exc
    if snapshot.run_id != run_id:
        reason = 'Run ID 和卡片綁定的不同，這次核准沒有用掉。請改用卡片的 Run ID 或不要帶 --run-id。'
    elif snapshot.runs_root != runs_root or path_identity(snapshot.workspace) != workspace_path:
        reason = 'Run 儲存目錄或工作目錄與卡片不符，這次核准沒有用掉。請使用出卡時的目錄。'
    else:
        return snapshot
    raise LedgerError(code, reason if before_dispatch else '快照與 Run 不符')


def snapshot_scope(snapshot, policy, acceptance_plan, *, profile='offline-fake-v1', cli_version=None,
                   limits=None):
    receipt = dw.check_snapshot(snapshot)
    scope = dict(snapshot={k: str(v) if isinstance(v, Path) else v for k, v in asdict(snapshot).items()},
                 workspace_format='directory-v1', read_scope=receipt['read_scope'], write_scope=receipt['write_scope'],
                 profile=profile, policy=policy, limits=asdict(artifact._limits(limits)),
                 acceptance_plan=acceptance_plan)
    if cli_version is not None:
        scope['cli_version'] = cli_version
    return scope


def _only_line_endings_differ(root, candidate, actual_files, sealed_files):
    if actual_files.keys() != sealed_files.keys() or actual_files == sealed_files:
        return False
    for path, entry in actual_files.items():
        if entry == sealed_files[path]:
            continue
        actual, expected = dw._read(root, path), dw._read(candidate, path)
        if (actual is None or expected is None or dw._entry(actual) != entry
                or dw._entry(expected) != sealed_files[path]
                or actual.replace(b'\r\n', b'\n') != expected.replace(b'\r\n', b'\n')):
            return False
    return True


def _verify_document(data, *, executed=False):
    hashes = ('task_sha256', 'result_sha256', 'delivery_receipt_sha256', 'reviewed_patch_sha256',
              'apply_base_source_sha256', 'applied_manifest_sha256', 'applied_modes_sha256')
    _require(all(valid_id(ID, data.get(key)) for key in ('run_id', 'delivery_id', 'check_id'))
             and all(valid_id(SHA256, data.get(key)) for key in hashes)
             and type(data.get('confirmed')) is bool
             and isinstance(data.get('acceptance_root'), str) and bool(data['acceptance_root'].strip())
             and isinstance(data.get('difference_reason', ''), str)
             and isinstance(data.get('tests'), list), '驗收證據缺少必要欄位或欄位格式錯誤')
    stopped = False
    for test in data['tests']:
        _require(isinstance(test, dict)
                 and isinstance(test.get('test_id'), str) and bool(test['test_id'].strip())
                 and isinstance(test.get('argv'), list) and bool(test['argv'])
                 and all(isinstance(arg, str) for arg in test['argv'])
                 and all(isinstance(test.get(key), str) and bool(test[key].strip())
                         for key in ('cwd_relative', 'stdout_path', 'stderr_path'))
                 and all(valid_id(SHA256, test.get(key))
                         for key in ('environment_policy_sha256', 'stdout_sha256', 'stderr_sha256'))
                 and ((type(test.get('exit_code')) is int and 'execution_error' not in test)
                      or ('exit_code' in test and test['exit_code'] is None
                          and (test.get('execution_error') in ('timed_out', 'error')
                               or (stopped and test.get('execution_error') == 'not_run')))),
                 '測試證據缺少必要欄位或欄位格式錯誤')
        if stopped:
            _require(test.get('execution_error') == 'not_run', '驗收副本變動後不得繼續測試')
        if executed and test.get('changed_files'):
            _require(not data['confirmed'] and isinstance(test['changed_files'], list)
                     and all(isinstance(path, str) and path for path in test['changed_files']),
                     '驗收副本變動紀錄不符')
            stopped = True


class DeliveryService:
    def __init__(self, manager):
        self.manager, self.ledger = manager, manager.ledger
        self.journal = DeliveryLedger(self.ledger, manager.root)

    def context(self, run_id):
        run = self.ledger.get_run(run_id)
        _require(run is not None and run['template'] == 'delegate-implement', '需要實作交付 Run')
        grant = self.ledger.get_grant(run['grant_id'])
        card = self.ledger.get_card(grant['card_id'])
        content = validator.decode_json(card['content_json'].encode())
        scope = content.get('delivery_scope')
        _require(isinstance(scope, dict) and scope.get('workspace_format') == 'directory-v1', '缺少交付授權範圍')
        _require(sha256(card['content_json'].encode()).hexdigest() == card['content_sha256']
                 and validator.decode_json(grant['dispatch_scope_json'].encode())['delivery_scope'] == scope,
                 '卡片或交付政策已變動，必須重新出卡')
        snapshot = checked_snapshot(scope, run_id, self.manager.root, run['workspace_path'])
        return dict(run), scope, snapshot, card['content_sha256']

    def history(self, delivery_id):
        with closing(connect(self.manager.database)) as db:
            return _events(db, delivery_id)

    def _append(self, delivery_id, kind, payload, *, actor='mah', operation_id=None, joint_confirmation=None):
        view = self.journal.show(delivery_id)
        saved = self.journal.append(delivery_id, expected_seq=view['seq'], operation_id=operation_id or uuid4().hex,
            kind=kind, actor=actor, payload=dict(schema_version=1, receipt_sha256=view['receipt_sha256']) | payload,
            joint_confirmation=joint_confirmation)
        return saved | dict(payload=validator.decode_json(saved['payload_json'].encode()))

    def _find(self, run_id):
        with closing(connect(self.manager.database)) as db:
            row = db.execute('SELECT delivery_id FROM deliveries WHERE run_id=?', (run_id,)).fetchone()
        return row[0] if row else None

    def _observe(self, delivery_id, *, source=True):
        view = self.journal.show(delivery_id)
        sealed = self.journal._seal(view)
        try:
            receipt = artifact.verify_delivery(sealed)
        except (LedgerError, OSError, ValueError) as exc:
            self._append(delivery_id, 'invalidated', dict(reason='corrupt', observation_sha256=digest(str(exc))))
            raise LedgerError(30, '交付封存已損毀') from exc
        if source:
            try:
                self.journal._source_binding(sealed)
            except (LedgerError, OSError, ValueError) as exc:
                self._append(delivery_id, 'invalidated', dict(reason='stale', observation_sha256=digest(str(exc))))
                raise LedgerError(30, '選中來源或 HEAD/index 已變動') from exc
        return view, sealed, receipt

    def show(self, delivery_id):
        view = self.journal.show(delivery_id)
        findings = [f for e in self.history(delivery_id) if e['kind'] == 'check_finished'
                    and e['payload']['check_id'] == view['check_id']
                    for m in e['payload']['result']['modules'] for f in m.get('findings', [])]
        return view | dict(findings=findings)

    def result(self, run_id):
        delivery_id = self._find(run_id)
        view = self.show(delivery_id) if delivery_id else None
        run = dict(self.ledger.get_run(run_id))
        return run | dict(delivery=view, execution_complete=view is not None, gate=view['gate'] if view else 'pending',
            verification_pending=not view or not view['verified']) | annotate(
                self.manager.root / run_id, run, self.ledger.clock())

    @contextmanager
    def collect_lock(self, run_id, *, probe=False):
        with _collect_lock(self.manager._directory(run_id), probe=probe):
            yield

    def collection_pending(self, run_id):
        """Read-only hint. Only collect() can decide from fresh evidence under the lock."""
        run_dir = self.manager._directory(run_id)
        try:
            guard = self.collect_lock(run_id, probe=True) if lexists(run_dir / '.collect.lock') else nullcontext()
            with guard:
                return self._pending_collection_active(run_dir, run_id)
        except CollectionInProgress:
            return True

    def _pending_collection_active(self, run_dir, run_id):
        # The owner is published before staging, so it can outlive an early interruption.
        pending = run_dir / '.pending' / ('delivery-' + run_id)
        if lexists(pending / 'SEALED'):
            return False
        owner_path = run_dir / '.collect.owner'
        if not lexists(owner_path):
            return False
        try:
            raw = dw._read(run_dir, '.collect.owner', 65536, check_streams=True)
            record = validator.decode_json(raw) if raw is not None else None
            owner = record.get('owner') if isinstance(record, dict) and record.get('run_id') == run_id else None
            pid = owner.get('pid') if isinstance(owner, dict) else None
            identity = owner.get('identity') if isinstance(owner, dict) else None
            if (type(pid) is not int or not 0 < pid <= 0xFFFFFFFF
                    or not isinstance(identity, str) or not identity.strip()):
                return True
            status, actual = probe_process(pid)
        except (LedgerError, OSError, ValueError, TypeError):
            return True
        if actual and actual != identity:
            return False
        return status != 'gone'

    def collect(self, run_id, *, replay_output=False, _locked=False, closeout=False):
        _require(not replay_output, '實作交付不接受 --replay-output')
        self.context(run_id)
        guard = nullcontext() if _locked else self.collect_lock(run_id)
        with guard:
            run, scope, snapshot, card_hash = self.context(run_id)
            run_dir = snapshot.control.parent
            owner_path = run_dir / '.collect.owner'
            existing = self._find(run_id)
            if existing:
                owner_path.unlink(missing_ok=True)
                self._observe(existing, source=False)
                return self.result(run_id)
            _require(run['state'] == 'COLLECTING', '需要已完成執行的 COLLECTING Run')
            if self._pending_collection_active(run_dir, run_id):
                raise CollectionInProgress()
            pending_path = run_dir / '.pending' / ('delivery-' + run_id)
            wrote_owner = False
            if not lexists(pending_path):
                status, identity = probe_process(os.getpid())
                if status != 'alive' or not identity:
                    raise CollectionInProgress()
                atomic_write(owner_path, dw.canonical({
                    'run_id': run_id,
                    'owner': {'pid': os.getpid(), 'identity': identity},
                }))
                wrote_owner = True
            authorization = run | dict(card_sha256=card_hash, permission_profile_sha256=digest(scope['profile']),
                                       delivery_limits=scope['limits'], relay='relay_task' in scope)
            verified_exit = False
            try:
                raw = [dw._read(run_dir, name, 8 * artifact.MIB) for name in artifact.EVIDENCE_FILES[:-1]]
                _require(all(isinstance(b, bytes) for b in raw), '缺少執行證據')
                _require(_result_document(raw[2], run, self.manager.max_summary_chars) is not None,
                         '執行結果不符合共通 schema')
                binding = artifact.ExecutionBinding(*(sha256(b).hexdigest() for b in raw))
                joint = scope.get('joint_task')
                team_round = (isinstance(joint, dict) and joint.get('version') == 2
                              and joint.get('kind') == 'round' and run['exit_code'] == 0)
                if closeout:
                    _require(team_round and self.manager._completion(run)[0] == "verified", "缺少完成證據")
                    artifact._execution(run, snapshot, binding, artifact._authorization(authorization, snapshot))
                    process = artifact._json(raw[4])
                    with closing(connect_read_only(self.manager.database)) as db:
                        detail = self.manager._last_event_detail(db, run, "RUNNING")
                    launcher = detail.get("process") or {}
                    launch = detail.get("write_launch") or {}
                    _require(launch.get("stage") == "release_pending" and launcher.get("pid") == run["pid"]
                             and process["containment"] == launch.get("containment")
                             and process["owner_identity"] == dict(pid=run["pid"], creation_identity=launcher.get("identity")),
                             "放行與程序身分不符")
                    verified_exit = True
                sealed = artifact.collect_candidate(authorization, snapshot, binding, allow_no_change=team_round)
            except (LedgerError, OSError, ValueError) as exc:
                if wrote_owner:
                    owner_path.unlink(missing_ok=True)
                if closeout and not verified_exit:
                    raise LedgerError(30, "原 Run 退出證據不完整或與放行紀錄不符，保留待查，勿重派") from exc
                with transaction(self.manager.database) as db:
                    current = self.manager._run(db, run_id)
                    if current['state'] == 'COLLECTING':
                        self.manager._change(db, current, 'FAILED', reason='delivery_collection_failed',
                                             evidence={'diagnostic_sha256': digest(str(exc))})
                reason = '交付收集失敗，診斷證據已保留'
                if isinstance(exc, LedgerError) and str(exc).startswith('Delivery: ' + artifact.PATCH_TOO_LARGE):
                    reason = artifact.PATCH_TOO_LARGE + '，' + reason
                elif isinstance(exc, artifact.LineLimit):
                    reason = f'{exc}。{reason}'
                raise LedgerError(30, reason) from exc
            owner_path.unlink(missing_ok=True)
            if sealed is None:
                with transaction(self.manager.database) as db:
                    current = self.manager._run(db, run_id)
                    _require(current['state'] == 'COLLECTING', '收集期間 Run 狀態已變動，請重新查詢')
                    self.manager._change(db, current, 'FAILED', reason='no_change',
                                         evidence={'no_change_execution_sha256': digest(asdict(binding))})
                return self.result(run_id)
            modules = [dict(name=m.identity[0], version=m.identity[1], ruleset_sha256=m.identity[2],
                            config_sha256=m.config_sha256) for m in runner.parse_modules(scope['policy']['modules'])]
            self.journal.seal(sealed, delivery_id=run_id, operation_id='seal:' + run_id,
                              policy_sha256=digest(scope['policy']), modules=modules)
            self.check(run_id)
            return self.result(run_id)

    def check(self, delivery_id, *, resume=False):
        run_id = self.journal.show(delivery_id)['run_id']
        parent = self.manager.root / run_id / 'checks'
        parent.mkdir(exist_ok=True)
        with _check_lock(parent):
            return self._check_locked(delivery_id, parent, resume)

    def _check_locked(self, delivery_id, parent, resume):
        view, sealed, receipt = self._observe(delivery_id)
        _, scope, snapshot, _ = self.context(view['run_id'])
        _require(view['validity'] == 'valid', '此交付不可重掃')
        if resume and view['gate'] != 'pending':
            return self.show(delivery_id)  # A concurrent resolve already finished.
        policy = scope['policy']
        policy_hash = digest(policy)
        kind = policy['kind']
        inputs = {kind: validator.compute_input_digest(kind, *(receipt[k] for k in
                  ('patch_sha256', 'base_manifest_sha256', 'candidate_manifest_sha256')))}
        history = self.history(delivery_id)
        last = history[-1]
        binding = dict(delivery_id=delivery_id, receipt_sha256=sealed.receipt_sha256,
                       input_digests=inputs, policy_sha256=policy_hash)
        if view['gate'] == 'pending' and view['check_id'] is not None and not resume:
            raise LedgerError(30, '檢查仍待完成，請使用 resolve')
        restart = {}
        if last['kind'] == 'check_started':
            old_id = last['payload']['check_id']
            staging = parent / (old_id + '.pending')
            launch = staging / 'LAUNCHED'
            # The receipt is published atomically before the directory rename.
            if (lexists(launch) and not lexists(staging / 'check.receipt.json')
                    and not lexists(parent / old_id)):
                restart = dict(previous_check_id=old_id,
                    interrupted_launch_sha256=_interrupted_launch(staging, binding | dict(check_id=old_id)))
        if last['kind'] == 'check_started' and not restart:
            started = last
        else:
            payload = dict(check_id=uuid4().hex, predecessor_seq=last['seq'], input_digests=inputs,
                policy_sha256=policy_hash, source_manifest_sha256=receipt['source_manifest_sha256'], base_tree=receipt['base_tree'])
            started = self._append(delivery_id, 'check_started', payload | restart)
        check_id = started['payload']['check_id']
        folder, staging = parent / check_id, parent / (check_id + '.pending')
        if not lexists(folder) and not lexists(staging / 'check.receipt.json'):
            staging.mkdir(exist_ok=True)
            atomic_write(staging / 'policy.json', dw.canonical(policy))
            core = dict(schema_version=1, receipt_sha256=sealed.receipt_sha256, check_id=check_id,
                        input_digests=inputs, policy_sha256=policy_hash, checks=dict.fromkeys(CORE, True))
            # The collector rehashes the full archive, paths, scope, delivery limits and secret policy before every scan.
            _publish(staging / 'core.receipt.json', dw.canonical(core))
            request = dict(schema_version='1.0', scan_id=check_id,
                artifact=dict(kind=kind, path=str(sealed.path / ('artifact.patch' if kind == 'diff' else 'candidate'))),
                base_manifest_path=str(sealed.path / 'base.manifest.json'),
                candidate_manifest_path=str(sealed.path / 'candidate.manifest.json'), input_digest=inputs[kind],
                policy=dict(id='delivery-v1', config_path=str(staging / 'policy.json')))
            (staging / 'reports').mkdir(exist_ok=True)
            def save(raw, metadata):
                _publish(staging / 'reports' / (sha256(raw).hexdigest() + '.sarif'), raw)
            observe, launchers = _launch_observer(staging, binding | dict(check_id=check_id))
            result = runner.run_gate(request, policy['modules'], sealed.path / 'artifact.patch',
                dict(input_digest=inputs[kind], policy_sha256=policy_hash, checks=core['checks']),
                save_report=save, module_roots=policy['module_roots'], source_roots=[snapshot.repo, snapshot.workspace],
                observe_launcher=observe)
            _require(all(_tree_empty(staging, item) for item in launchers)
                     and not any('cleanup' in m.get('reason', '') for m in result['modules']),
                     'checker 程序樹清理未確認，保留 pending')
            payload = dict(schema_version=1, receipt_sha256=sealed.receipt_sha256, check_id=check_id,
                predecessor_seq=started['seq'], input_digests=inputs, policy_sha256=policy_hash,
                core_receipt_sha256=digest(core), core_checks=core['checks'], checker_exited=True, result=result)
            _publish(staging / 'check.receipt.json', dw.canonical(payload))
        published = lexists(folder)
        raw = dw._read(folder if published else staging, 'check.receipt.json', 32 * artifact.MIB)
        _require(raw is not None, '缺少已發布的檢查收據')
        payload = validator.decode_json(raw)
        if not published:
            staging.rename(folder)
        payload['check_receipt_sha256'] = sha256(raw).hexdigest()
        self._observe(delivery_id)
        self.journal.append(delivery_id, expected_seq=started['seq'], operation_id='finish:' + check_id,
                            kind='check_finished', payload=payload)
        return self.show(delivery_id)

    def _external(self, run_id, path, *, directory=False):
        run, _, snapshot, _ = self.context(run_id)
        path = Path(path).absolute()
        path = dw._directory(path) if directory else dw._directory(path.parent) / path.name
        _require(not any(path.is_relative_to(p) for p in (snapshot.repo, snapshot.workspace, self.manager.root)),
                 '證據與輸出必須位於來源、Worker、Run 與掃描根以外')
        return path

    def _document(self, run_id, path):
        path = self._external(run_id, path)
        try:
            raw = validator.read_file(path, 65536, '主控證據')
            value = validator.decode_json(raw)
        except validator.ProtocolError as exc:
            raise LedgerError(20, '無法讀取主控決定或證據的 JSON 檔案') from exc
        _require(isinstance(value, dict), '主控決定或證據必須是 JSON 物件')
        return value, sha256(raw).hexdigest()

    def _decision_document(self, run_id, delivery_id, path, kind):
        data, decision_hash = self._document(run_id, path)
        fields = (FIELDS[kind] - {'decision_sha256'}) | {'operation_id', 'delivery_id'}
        if kind == 'decision' and data.get('decision') == 'accept_and_apply':
            fields |= {'expires_at'}
            if {'report_sha256', 'acceptance_sha256'} & data.keys():
                fields |= {'report_sha256', 'acceptance_sha256'}
        _require(data.keys() == fields and valid_id(ID, data['operation_id']),
                 '決定檔缺少必要欄位、含有未知欄位或操作識別碼格式錯誤')
        _require(data.pop('delivery_id') == delivery_id, '決定屬於另一份交付')
        _require(all(isinstance(data[k], str) and 0 < len(data[k].strip()) and len(data[k]) <= 2048
                     for k in ('reason', 'decision_ref'))
                 and data['approved_via'] in ('codex_prompt', 'manual_cli', 'windows_gui'),
                 '決定檔的原因、核准來源或參照格式錯誤')
        _require(not data['decision_ref'].lower().startswith(('card:', 'grant:')),
                 '派工卡或授權不能作為使用者決定')
        operation = data.pop('operation_id')
        return data, operation, decision_hash

    def export(self, delivery_id, output):
        view, sealed, receipt = self._observe(delivery_id)
        current = self.journal.show(delivery_id)
        if current['seq'] != view['seq'] or current['validity'] != 'valid' or current['gate'] != 'ready':
            return dict(exit_code=30, findings=self.show(delivery_id)['findings'])
        output = self._external(view['run_id'], output)
        raw = dw._read(sealed.path, 'artifact.patch', artifact.MIB, check_streams=True)
        _publish(output, raw)
        record = dict(delivery_id=delivery_id, check_id=view['check_id'], override_seq=view['override_seq'],
                      receipt_sha256=sealed.receipt_sha256, patch_sha256=receipt['patch_sha256'], output=str(output))
        folder = self.manager.root / view['run_id'] / 'exports'
        folder.mkdir(exist_ok=True)
        _publish(folder / (uuid4().hex + '.json'), dw.canonical(record))
        return dict(exit_code=0, patch_path=str(output), patch_sha256=receipt['patch_sha256'])

    def override(self, delivery_id, decision_file):
        view = self.journal.show(delivery_id)
        document, operation, decision_hash = self._decision_document(view['run_id'], delivery_id, decision_file, 'override')
        payload = document | dict(decision_sha256=decision_hash)
        try:
            _payload('override', 'user', payload | dict(schema_version=1, receipt_sha256=view['receipt_sha256']))
        except LedgerError as exc:
            raise LedgerError(20, '覆寫決定檔欄位格式錯誤') from exc
        self._append(delivery_id, 'override', payload, actor='user', operation_id=operation)
        return self.show(delivery_id)

    def verify(self, run_id, evidence_file=None, *, renew_joint=None, executed=None):
        if executed is None:
            self._guard_team_command(run_id)
        delivery_id = self._find(run_id)
        _require(delivery_id is not None, '沒有封存交付可驗收')
        _require(renew_joint is None or executed is not None, '共同開發重驗必須使用本輪執行結果，請執行 mah joint accept')
        if evidence_file is None:
            _require(executed is None, '缺少本輪驗收證據路徑')
            self._observe(delivery_id)
            return self.result(run_id)
        if executed is None:
            data, evidence_hash = self._document(run_id, evidence_file)
        else:
            # Freeze the controller's execution before consulting any mutable file.
            _require(isinstance(executed, bytes) and len(executed) <= 65536, '本輪驗收證據格式或大小錯誤')
            data, evidence_hash = validator.decode_json(executed), sha256(executed).hexdigest()
            _require(isinstance(data, dict), '本輪驗收證據必須是 JSON 物件')
            evidence_file = self._external(run_id, evidence_file)
        _verify_document(data, executed=executed is not None)
        view, sealed, receipt = self._observe(delivery_id)
        expected = dict(run_id=run_id, delivery_id=delivery_id, task_sha256=receipt['task_sha256'],
            result_sha256=receipt['result_sha256'], delivery_receipt_sha256=sealed.receipt_sha256,
            check_id=view['check_id'], reviewed_patch_sha256=receipt['patch_sha256'],
            apply_base_source_sha256=receipt['source_manifest_sha256'])
        _require(all(data[k] == v for k, v in expected.items()), '驗收證據交付或雜湊不符')
        if view['verified'] and renew_joint is None:
            previous = next(e['payload'] for e in reversed(self.history(delivery_id)) if e['kind'] == 'verified')
            _require(previous['review_sha256'] == evidence_hash, '已凍結不同驗收證據')
            return self.result(run_id)
        _require(view['gate'] == 'ready' and view['validity'] == 'valid', '交付尚未通過檢查')
        run, scope, _, _ = self.context(run_id)
        if renew_joint is None:
            _require(run['state'] == 'DELIVERED', '交付狀態不允許驗收')
        else:
            _require((scope.get('relay_task') or scope.get('joint_task', {}).get('integrated') is True)
                     and run['state'] == 'SUCCEEDED'
                     and view['verified'] and view['accepted'] == 'pending'
                     and timestamp(self.ledger.clock()) >= joint_expiry(view['verified_at'])
                     and self.history(delivery_id)[-1]['payload'].get('verification_receipt_sha256') == renew_joint,
                     '只能重驗已過期且尚未決定的共同開發交付')
        tests, plan = data['tests'], scope['acceptance_plan']
        _require(len(tests) == len(plan)
                 and {t['test_id'] for t in tests} == {t['test_id'] for t in plan}, '測試清單不符')
        for test in tests:
            approved = next(t for t in plan if t['test_id'] == test['test_id'])
            _require(all(test[k] == approved[k] for k in ('argv', 'cwd_relative', 'environment_policy_sha256')),
                     '測試指令、工作目錄或環境不符')
            for stream in ('stdout', 'stderr'):
                log = self._external(run_id, test[stream + '_path'])
                _require(sha256(validator.read_file(log, 8 * artifact.MIB, '測試 log')).hexdigest()
                         == test[stream + '_sha256'], '測試 log 雜湊不符')
        if not data['confirmed'] or any(t['exit_code'] != 0 or t.get('changed_files') for t in tests):
            if executed is not None:
                # Preserve the failed execution even if an older pass replaced its working file.
                archive = self.manager.root / run_id / 'verification' / evidence_hash
                archive.mkdir(parents=True, exist_ok=True)
                _publish(archive / 'failed.json', executed)
            self._append(delivery_id, 'discarded' if renew_joint is None else 'invalidated',
                         dict(reason='verification_failed', observation_sha256=evidence_hash))
            return self.result(run_id)
        if executed is not None:
            _require(validator.read_file(evidence_file, 65536, '本輪驗收證據') == executed,
                     '驗收檔案與本輪執行結果不符')
        root = self._external(run_id, data['acceptance_root'], directory=True)
        _require(not any(Path(t[s + '_path']).absolute().is_relative_to(root)
                         for t in tests for s in ('stdout', 'stderr')), '測試 log 必須位於驗收目錄以外')
        manifest = dw.inventory(root, allow_empty=True)
        modes = artifact._modes(root, manifest['files'], receipt['candidate_modes'])
        candidate = validator.decode_json(dw._read(sealed.path, 'candidate.manifest.json', check_streams=True))
        if modes == receipt['candidate_modes'] and _only_line_endings_differ(
                root, sealed.path / 'candidate', manifest['files'], candidate['files']):
            raise LedgerError(20, '驗收目錄的換行被 Git 轉換（core.autocrlf），請以 core.autocrlf=false 重新建立驗收目錄')
        _require(digest(manifest) == data['applied_manifest_sha256'] and digest(modes) == data['applied_modes_sha256'],
                 '主控實際驗收目錄與證據不符')
        if manifest != candidate or modes != receipt['candidate_modes']:
            _require(scope.get('joint_task', {}).get('version') != 2, '團隊驗收的檔案與模式必須符合封存交付')
            _require(isinstance(data.get('difference_reason'), str) and data['difference_reason'].strip(), '請說明主控修改')
        with TemporaryDirectory() as temporary:
            store = artifact._Git(Path(temporary) / 'actual')
            tree, _ = store.tree(root, manifest, modes, 'actual')
        _require(dw.inventory(root, allow_empty=True) == manifest
                 and artifact._modes(root, manifest['files'], receipt['candidate_modes']) == modes, '驗收目錄在驗證期間變動')
        verification = dict(evidence=data, evidence_sha256=evidence_hash, actual_tree=tree,
                            actual_manifest=manifest, actual_modes=modes, override_seq=view['override_seq'])
        folder = self.manager.root / run_id / 'verification' / evidence_hash
        folder.mkdir(parents=True, exist_ok=True)
        for index, test in enumerate(tests):
            for stream in ('stdout', 'stderr'):
                raw = validator.read_file(Path(test[stream + '_path']), 8 * artifact.MIB, '測試 log')
                _require(sha256(raw).hexdigest() == test[stream + '_sha256'], '封存時測試 log 已變動')
                _publish(folder / f'{index}.{stream}.log', raw)
        _publish(folder / 'verification.receipt.json', dw.canonical(verification))
        payload = dict(check_id=view['check_id'], override_seq=view['override_seq'],
            verification_receipt_sha256=digest(verification), review_sha256=evidence_hash,
            apply_sha256=digest(dict(tree=tree, manifest=manifest, modes=modes)), tests_sha256=digest(tests),
            actual_manifest_sha256=digest(manifest), actual_tree=tree, verified_at=timestamp(self.ledger.clock()))
        if renew_joint is not None:
            payload['previous_verification_sha256'] = renew_joint
        self._append(delivery_id, 'verified', payload, actor='controller')
        return self.result(run_id)

    def verified_tests(self, run_id, verified):
        return self.read_verification(self.manager.root, run_id, verified)['evidence']['tests']

    @staticmethod
    def read_verification(runs_root, run_id, verified):
        """Rehash the frozen receipt and its streams, including from a ledger transaction."""
        verification_hash = verified['verification_receipt_sha256']
        folder = runs_root / run_id / 'verification' / verified['review_sha256']
        raw = dw._read(folder, 'verification.receipt.json', 32 * artifact.MIB, check_streams=True)
        _require(raw is not None and sha256(raw).hexdigest() == verification_hash, '驗收收據已損毀')
        try:
            frozen = validator.decode_json(raw)
        except validator.ProtocolError as exc:
            raise LedgerError(20, '驗收收據的 JSON 格式錯誤') from exc
        _require(isinstance(frozen, dict) and isinstance(frozen.get('evidence'), dict), '驗收收據缺少驗收證據')
        _verify_document(frozen['evidence'])
        for index, test in enumerate(frozen['evidence']['tests']):
            for stream in ('stdout', 'stderr'):
                log = dw._read(folder, f'{index}.{stream}.log', 8 * artifact.MIB, check_streams=True)
                _require(log is not None and sha256(log).hexdigest() == test[stream + '_sha256'], '封存測試 log 已損毀')
        tests = frozen['evidence']['tests']
        _require(digest(tests) == verified['tests_sha256'], '驗收測試雜湊不符')
        return frozen

    def _guard_team_command(self, run_id):
        with closing(connect(self.manager.database)) as db:
            _, joint = _decision_grant(db, run_id)
            _require(not joint or joint.get('version') != 2, TEAM_ONLY)

    def decide(self, run_id, decision_file, *, accepted, joint_confirmation=None):
        if joint_confirmation is None:
            self._guard_team_command(run_id)
        delivery_id = self._find(run_id)
        data, operation, decision_hash = self._decision_document(run_id, delivery_id, decision_file, 'decision')
        _require((data['decision'] in {'accept', 'accept_and_apply'}) if accepted else data['decision'] == 'reject',
                 '決定與交付不符')
        if data['decision'] == 'accept':
            # A joint task never has a standalone accept, even before verification.
            with closing(connect(self.manager.database)) as db:
                self.journal.require_direct_decision(db, run_id)
        verification_hash = data['verification_receipt_sha256']
        _require(valid_id(SHA256, verification_hash) if accepted else verification_hash is None,
                 '決定檔的驗收收據雜湊格式錯誤')
        if delivery_id is None:
            _require(not accepted, '沒有封存交付可採納')
            with transaction(self.manager.database) as db:
                run = self.manager._run(db, run_id)
                self.journal.require_direct_decision(db, run_id)
                detail = dict(operation_id=operation, decision_sha256=decision_hash, decision=data)
                history = db.execute('SELECT detail_json FROM run_events WHERE run_id=?', (run_id,)).fetchall()
                previous = [validator.decode_json(e[0].encode()) for e in history if e[0] is not None]
                replay = next((e for e in previous if e.get('operation_id') == operation), None)
                if replay is not None:
                    _require(replay == detail, '同一操作的決定內容不同')
                else:
                    require_unused_ref(db, data['decision_ref'])
                    _require(run['acceptance_status'] == 'PENDING' and run['state'] in {'COLLECTING', 'FAILED'}, '結果不可拒絕')
                    if run['state'] == 'COLLECTING':
                        self.manager._change(db, run, 'FAILED', reason='user_rejected')
                    db.execute("UPDATE runs SET acceptance_status='REJECTED', acceptance_reason=? WHERE run_id=?",
                               (data['reason'], run_id))
                    event(db, run_id, timestamp(self.ledger.clock()), run['state'], 'REJECTED', detail, actor='user')
            return self.result(run_id)
        if accepted:
            view = self.journal.show(delivery_id)
            _require(view['verified'] and self.ledger.get_run(run_id)['state'] == 'SUCCEEDED', '需要已凍結且成功的驗收收據')
            verified = next(e['payload'] for e in reversed(self.history(delivery_id)) if e['kind'] == 'verified')
            _require(verification_hash == verified['verification_receipt_sha256'], '決定檔的驗收收據雜湊不符')
            tests = self.verified_tests(run_id, verified)
            self._observe(delivery_id, source=False)
            if data['decision'] == 'accept_and_apply':
                _, scope, binding, _ = self.context(run_id)
                if 'joint_task' in scope:
                    from .safe_apply import verify_joint_apply_binding
                    sealed = self.journal._seal(view)
                    receipt = artifact.verify_delivery(sealed)
                    history = self.history(delivery_id)
                    check = next(e['payload'] for e in reversed(history) if e['kind'] == 'check_finished')
                    snapshot, source, _ = dw._load(binding, allow_missing=True)
                    verify_joint_apply_binding(
                        binding, scope, snapshot, source, receipt, view, check, verified, tests,
                        data.get('report_sha256'), data.get('acceptance_sha256'), data.get('expires_at'),
                    )
        self._append(delivery_id, 'decision', data | dict(decision_sha256=decision_hash), actor='user',
                     operation_id=operation, joint_confirmation=joint_confirmation)
        return self.result(run_id)

    def resolve(self, run_id, *, action=None, reason=None):
        _require(action in {None, 'mark_failed'}, '實作交付不可重新 attach 或派工')
        if action == 'mark_failed':
            return self._mark_failed(run_id, reason)
        run = self.ledger.get_run(run_id)
        delivery_id = self._find(run_id)
        if delivery_id:
            if self.journal.show(delivery_id)['gate'] == 'pending':
                self.check(delivery_id, resume=True)
            return self.result(run_id)
        return self.collect(run_id) if run['state'] == 'COLLECTING' else self.result(run_id)

    def _mark_failed(self, run_id, reason):
        with transaction(self.manager.database) as db:
            run = self.manager._run(db, run_id)
            _require(run['template'] == 'delegate-implement', '需要實作交付 Run')
            require_manual_discard(db, run)
            _require(isinstance(reason, str) and bool(reason.strip()), '標記失敗必須附原因')
            state = run['state']
            _require(state != 'FAILED', 'Run 已結案')
            delivery = db.execute('SELECT delivery_id FROM deliveries WHERE run_id=?', (run_id,)).fetchone()
            if self.manager.refund_denied_write(db, run):
                pass  # The committed denial, not a manual failure, determines the debit.
            elif state in {'SUBMISSION_UNKNOWN', 'LAUNCHING', 'LAUNCHED', 'RUNNING', 'TIMED_OUT'}:
                folder = self.manager._directory(run_id)
                _require(delivery is None and not lexists(folder / 'delivery' / run_id)
                         and not lexists(folder / '.pending' / ('delivery-' + run_id) / 'SEALED'),
                         '已有封存交付，不能以啟動中斷或逾時標記失敗')
                evidence = (_timeout_evidence(folder, run) if state == 'TIMED_OUT'
                            else self.manager.write_launch_end_evidence(db, run))
                failure = 'process_not_started' if 'termination_receipt_sha256' in evidence else reason
                self.manager._change(db, run, 'FAILED', reason=failure, evidence=evidence | {'user_reason': reason})
            else:
                _require(state in {'COLLECTING', 'DELIVERED'}, '只有未驗收交付可附原因標為失敗')
                if delivery is None:
                    self.manager._change(db, run, 'FAILED', reason=reason)
        if delivery:
            try:
                self._append(delivery[0], 'discarded', dict(reason=reason, observation_sha256=digest(reason)))
            except LedgerError:
                _require(self.ledger.get_run(run_id)['state'] != 'FAILED', 'Run 已結案')
                raise
        return self.result(run_id)

    def command(self, args):
        """CLI routing only; no real Adapter factory is involved."""
        group = args.group
        if group == 'delivery':
            action, delivery_id = args.action, args.delivery_id
            if action == 'export':
                report = self.export(delivery_id, args.output)
            elif action == 'override':
                report = self.override(delivery_id, args.decision_file)
            else:
                report = getattr(self, action)(delivery_id)
            return report, report.get('exit_code', 30 if action == 'check' and report['gate'] != 'ready' else 0)
        run_id = args.run_id
        if group == 'collect':
            report = self.collect(run_id, replay_output=args.replay_output)
        elif group == 'verify':
            report = self.verify(run_id, args.evidence_file)
        elif group in {'accept', 'reject', 'reject-result'}:
            _require(args.decision_file is not None, '需要使用者最終決定檔 --decision-file')
            report = self.decide(run_id, args.decision_file, accepted=group == 'accept')
        else:
            report = self.resolve(run_id, action=args.resolution, reason=args.reason)
        return report, 30 if group == 'verify' and report['state'] != 'SUCCEEDED' else 0
