"""Offline directory delivery orchestration. Files/Git/checkers run outside SQL locks."""
from contextlib import closing
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from . import delegate_workspace as dw, delivery_artifact as artifact
from .atomic_io import atomic_write
from .db import connect, transaction
from .delivery_ledger import DeliveryLedger, CORE, _events, _require
from .delivery_protocol import runner, validator
from .ledger import LedgerError, event, timestamp, path_identity
from .run_manager import _publish, _result_document


def digest(value):
    return sha256(dw.canonical(value)).hexdigest()


def snapshot_scope(snapshot, policy, acceptance_plan):
    receipt = dw.check_snapshot(snapshot)
    return dict(snapshot={k: str(v) if isinstance(v, Path) else v for k, v in asdict(snapshot).items()},
                workspace_format='directory-v1', read_scope=receipt['read_scope'], write_scope=receipt['write_scope'],
                profile='offline-fake-v1', policy=policy, limits=asdict(artifact.DeliveryLimits()),
                acceptance_plan=acceptance_plan)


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
        binding = scope['snapshot']
        snapshot = dw.SnapshotBinding(**{k: Path(v) if k in {'repo', 'worktree_root', 'runs_root'} else v
                                         for k, v in binding.items()})
        _require(snapshot.run_id == run_id and snapshot.runs_root == self.manager.root
                 and path_identity(snapshot.workspace) == run['workspace_path'], '快照與 Run 不符')
        return dict(run), scope, snapshot, card['content_sha256']

    def history(self, delivery_id):
        with closing(connect(self.manager.database)) as db:
            return _events(db, delivery_id)

    def _append(self, delivery_id, kind, payload, *, actor='mah', operation_id=None):
        view = self.journal.show(delivery_id)
        saved = self.journal.append(delivery_id, expected_seq=view['seq'], operation_id=operation_id or uuid4().hex,
            kind=kind, actor=actor, payload=dict(schema_version=1, receipt_sha256=view['receipt_sha256']) | payload)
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
        return dict(self.ledger.get_run(run_id)) | dict(delivery=view, execution_complete=view is not None,
            gate=view['gate'] if view else 'pending', verification_pending=not view or not view['verified'])

    def collect(self, run_id, *, replay_output=False):
        _require(not replay_output, '實作交付不接受 --replay-output')
        run, scope, snapshot, card_hash = self.context(run_id)
        existing = self._find(run_id)
        if existing:
            self._observe(existing, source=False)
            return self.result(run_id)
        _require(run['state'] == 'COLLECTING', '需要已完成執行的 COLLECTING Run')
        authorization = run | dict(card_sha256=card_hash, permission_profile_sha256=digest(scope['profile']),
                                   delivery_limits=scope['limits'])
        try:
            raw = [dw._read(snapshot.control.parent, name, 8 * artifact.MIB) for name in artifact.EVIDENCE_FILES[:-1]]
            _require(all(isinstance(b, bytes) for b in raw), '缺少執行證據')
            _require(_result_document(raw[2], run, self.manager.max_summary_chars) is not None,
                     '執行結果不符合共通 schema')
            binding = artifact.ExecutionBinding(*(sha256(b).hexdigest() for b in raw))
            sealed = artifact.collect_candidate(authorization, snapshot, binding)
        except (LedgerError, OSError, ValueError) as exc:
            with transaction(self.manager.database) as db:
                current = self.manager._run(db, run_id)
                if current['state'] == 'COLLECTING':
                    self.manager._change(db, current, 'FAILED', reason='delivery_collection_failed',
                                         evidence={'diagnostic_sha256': digest(str(exc))})
            raise LedgerError(30, '交付收集失敗，診斷證據已保留') from exc
        modules = [dict(name=m.identity[0], version=m.identity[1], ruleset_sha256=m.identity[2],
                        config_sha256=m.config_sha256) for m in runner.parse_modules(scope['policy']['modules'])]
        self.journal.seal(sealed, delivery_id=run_id, operation_id='seal:' + run_id,
                          policy_sha256=digest(scope['policy']), modules=modules)
        self.check(run_id)
        return self.result(run_id)

    def check(self, delivery_id, *, resume=False):
        view, sealed, receipt = self._observe(delivery_id)
        run, scope, snapshot, _ = self.context(view['run_id'])
        _require(view['validity'] == 'valid', '此交付不可重掃')
        policy = scope['policy']
        policy_hash = digest(policy)
        kind = policy['kind']
        inputs = {kind: validator.compute_input_digest(kind, *(receipt[k] for k in
                  ('patch_sha256', 'base_manifest_sha256', 'candidate_manifest_sha256')))}
        history = self.history(delivery_id)
        pending = view['gate'] == 'pending' and view['check_id'] is not None
        if pending:
            if not resume:
                raise LedgerError(30, '檢查仍待完成，請使用 resolve')
            started = next(e for e in reversed(history) if e['kind'] == 'check_started')
        else:
            payload = dict(check_id=uuid4().hex, predecessor_seq=view['seq'], input_digests=inputs,
                policy_sha256=policy_hash, source_manifest_sha256=receipt['source_manifest_sha256'], base_tree=receipt['base_tree'])
            started = self._append(delivery_id, 'check_started', payload)
        check_id = started['payload']['check_id']
        parent = self.manager.root / run['run_id'] / 'checks'
        parent.mkdir(exist_ok=True)
        folder, staging = parent / check_id, parent / (check_id + '.pending')
        if not folder.exists():
            # A started checker without a published receipt is uncertain, even if its controller died.
            _require(not (staging / 'LAUNCHED').exists(), '舊 checker 的程序樹尚未確認結束')
            staging.mkdir(exist_ok=True)
            atomic_write(staging / 'policy.json', dw.canonical(policy))
            core = dict(schema_version=1, receipt_sha256=sealed.receipt_sha256, check_id=check_id,
                        input_digests=inputs, policy_sha256=policy_hash, checks=dict.fromkeys(CORE, True))
            # C2 rehashes the full archive, paths, scope, D6 and secret policy before every scan.
            _publish(staging / 'core.receipt.json', dw.canonical(core))
            request = dict(schema_version='1.0', scan_id=check_id,
                artifact=dict(kind=kind, path=str(sealed.path / ('artifact.patch' if kind == 'diff' else 'candidate'))),
                base_manifest_path=str(sealed.path / 'base.manifest.json'),
                candidate_manifest_path=str(sealed.path / 'candidate.manifest.json'), input_digest=inputs[kind],
                policy=dict(id='delivery-v1', config_path=str(staging / 'policy.json')))
            (staging / 'reports').mkdir(exist_ok=True)
            def save(raw, metadata):
                _publish(staging / 'reports' / (sha256(raw).hexdigest() + '.sarif'), raw)
            _publish(staging / 'LAUNCHED', b'1')
            result = runner.run_gate(request, policy['modules'], sealed.path / 'artifact.patch',
                dict(input_digest=inputs[kind], policy_sha256=policy_hash, checks=core['checks']),
                save_report=save, module_roots=policy['module_roots'], source_roots=[snapshot.repo, snapshot.workspace])
            _require(not any('cleanup' in m.get('reason', '') for m in result['modules']),
                     'checker 程序樹清理未確認，保留 pending')
            payload = dict(schema_version=1, receipt_sha256=sealed.receipt_sha256, check_id=check_id,
                predecessor_seq=started['seq'], input_digests=inputs, policy_sha256=policy_hash,
                core_receipt_sha256=digest(core), core_checks=core['checks'], checker_exited=True, result=result)
            _publish(staging / 'check.receipt.json', dw.canonical(payload))
            staging.rename(folder)
        payload = validator.decode_json(dw._read(folder, 'check.receipt.json', 32 * artifact.MIB))
        payload['check_receipt_sha256'] = sha256(dw._read(folder, 'check.receipt.json', 32 * artifact.MIB)).hexdigest()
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
        raw = validator.read_file(path, 65536, '主控證據')
        value = validator.decode_json(raw)
        _require(isinstance(value, dict), '證據必須是 JSON object')
        return value, sha256(raw).hexdigest()

    def export(self, delivery_id, output):
        view, sealed, receipt = self._observe(delivery_id)
        current = self.journal.show(delivery_id)
        if current['seq'] != view['seq'] or current['validity'] != 'valid' or current['gate'] != 'ready':
            return dict(exit_code=30, findings=self.show(delivery_id)['findings'])
        output = self._external(view['run_id'], output)
        raw = dw._read(sealed.path, 'artifact.patch', artifact.MIB)
        _publish(output, raw)
        record = dict(delivery_id=delivery_id, check_id=view['check_id'], override_seq=view['override_seq'],
                      receipt_sha256=sealed.receipt_sha256, patch_sha256=receipt['patch_sha256'], output=str(output))
        folder = self.manager.root / view['run_id'] / 'exports'
        folder.mkdir(exist_ok=True)
        _publish(folder / (uuid4().hex + '.json'), dw.canonical(record))
        return dict(exit_code=0, patch_path=str(output), patch_sha256=receipt['patch_sha256'])

    def override(self, delivery_id, decision_file):
        view = self.journal.show(delivery_id)
        document, decision_hash = self._document(view['run_id'], decision_file)
        operation = document.pop('operation_id')
        _require(document.pop('delivery_id') == delivery_id, '決定屬於另一份交付')
        self._append(delivery_id, 'override', document | dict(decision_sha256=decision_hash),
                     actor='user', operation_id=operation)
        return self.show(delivery_id)

    def verify(self, run_id, evidence_file=None):
        delivery_id = self._find(run_id)
        _require(delivery_id is not None, '沒有封存交付可驗收')
        view, sealed, receipt = self._observe(delivery_id)
        if evidence_file is None:
            return self.result(run_id)
        data, evidence_hash = self._document(run_id, evidence_file)
        required = {'run_id', 'delivery_id', 'task_sha256', 'result_sha256', 'delivery_receipt_sha256', 'check_id',
                    'reviewed_patch_sha256', 'confirmed', 'apply_base_source_sha256', 'applied_manifest_sha256',
                    'applied_modes_sha256', 'tests', 'acceptance_root'}
        expected = dict(run_id=run_id, delivery_id=delivery_id, task_sha256=receipt['task_sha256'],
            result_sha256=receipt['result_sha256'], delivery_receipt_sha256=sealed.receipt_sha256,
            check_id=view['check_id'], reviewed_patch_sha256=receipt['patch_sha256'],
            apply_base_source_sha256=receipt['source_manifest_sha256'])
        _require(all(data[k] == v for k, v in expected.items() if k in data), '驗收證據交付或雜湊不符')
        if not required <= data.keys():
            return self.result(run_id)
        if view['verified']:
            previous = next(e['payload'] for e in reversed(self.history(delivery_id)) if e['kind'] == 'verified')
            _require(previous['review_sha256'] == evidence_hash, '已凍結不同驗收證據')
            return self.result(run_id)
        _require(view['gate'] == 'ready' and view['validity'] == 'valid', '交付尚未通過檢查')
        run, scope, _, _ = self.context(run_id)
        _require(run['state'] == 'DELIVERED' and type(data['confirmed']) is bool, '驗收狀態或 confirmed 不正確')
        tests, plan = data['tests'], scope['acceptance_plan']
        fields = {'test_id', 'argv', 'cwd_relative', 'environment_policy_sha256', 'exit_code',
                  'stdout_path', 'stderr_path', 'stdout_sha256', 'stderr_sha256'}
        if isinstance(tests, list) and any(isinstance(t, dict) and not fields <= t.keys() for t in tests):
            return self.result(run_id)
        _require(isinstance(tests, list) and len(tests) == len(plan)
                 and {t['test_id'] for t in tests} == {t['test_id'] for t in plan}, '測試清單不符')
        for test in tests:
            approved = next(t for t in plan if t['test_id'] == test['test_id'])
            _require(all(test[k] == approved[k] for k in ('argv', 'cwd_relative', 'environment_policy_sha256'))
                     and type(test['exit_code']) is int, '測試 argv/cwd/env 不符')
            for stream in ('stdout', 'stderr'):
                log = self._external(run_id, test[stream + '_path'])
                _require(sha256(validator.read_file(log, 8 * artifact.MIB, '測試 log')).hexdigest()
                         == test[stream + '_sha256'], '測試 log 雜湊不符')
        if not data['confirmed'] or any(t['exit_code'] != 0 for t in tests):
            self._append(delivery_id, 'discarded', dict(reason='verification_failed', observation_sha256=evidence_hash))
            return self.result(run_id)
        root = self._external(run_id, data['acceptance_root'], directory=True)
        _require(not any(Path(t[s + '_path']).absolute().is_relative_to(root)
                         for t in tests for s in ('stdout', 'stderr')), '測試 log 必須位於驗收目錄以外')
        manifest = dw.inventory(root, allow_empty=True)
        modes = artifact._modes(root, manifest['files'], receipt['candidate_modes'])
        _require(digest(manifest) == data['applied_manifest_sha256'] and digest(modes) == data['applied_modes_sha256'],
                 '主控實際驗收目錄與證據不符')
        _require((manifest == validator.decode_json(dw._read(sealed.path, 'candidate.manifest.json'))
                  and modes == receipt['candidate_modes']) or
                 (isinstance(data.get('difference_reason'), str) and bool(data['difference_reason'].strip())), '請說明主控修改')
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
        self._append(delivery_id, 'verified', dict(check_id=view['check_id'], override_seq=view['override_seq'],
            verification_receipt_sha256=digest(verification), review_sha256=evidence_hash,
            apply_sha256=digest(dict(tree=tree, manifest=manifest, modes=modes)), tests_sha256=digest(tests),
            actual_manifest_sha256=digest(manifest), actual_tree=tree, verified_at=timestamp(self.ledger.clock())), actor='controller')
        return self.result(run_id)

    def decide(self, run_id, decision_file, *, accepted):
        delivery_id = self._find(run_id)
        data, decision_hash = self._document(run_id, decision_file)
        operation = data.pop('operation_id')
        _require(data.pop('delivery_id') == delivery_id and data['decision'] == ('accept' if accepted else 'reject'),
                 '決定與交付不符')
        if delivery_id is None:
            _require(not accepted and data.get('verification_receipt_sha256') is None
                     and data.get('approved_via') in {'codex_prompt', 'manual_cli', 'windows_gui'}
                     and all(isinstance(data.get(k), str) and bool(data[k].strip()) for k in ('reason', 'decision_ref'))
                     and not data['decision_ref'].startswith(('card:', 'grant:')), '需要使用者明確拒絕')
            with transaction(self.manager.database) as db:
                run = self.manager._run(db, run_id)
                detail = dict(operation_id=operation, decision_sha256=decision_hash, decision=data)
                history = db.execute('SELECT detail_json FROM run_events WHERE run_id=?', (run_id,)).fetchall()
                previous = [validator.decode_json(e[0].encode()) for e in history if e[0] is not None]
                replay = next((e for e in previous if e.get('operation_id') == operation), None)
                if replay is not None:
                    _require(replay == detail, '同一操作的決定內容不同')
                else:
                    _require(run['acceptance_status'] == 'PENDING' and run['state'] in {'COLLECTING', 'FAILED'}, '結果不可拒絕')
                    if run['state'] == 'COLLECTING':
                        self.manager._change(db, run, 'FAILED', reason='user_rejected')
                    db.execute("UPDATE runs SET acceptance_status='REJECTED', acceptance_reason=? WHERE run_id=?",
                               (data['reason'], run_id))
                    event(db, run_id, timestamp(self.ledger.clock()), run['state'], 'REJECTED', detail, actor='user')
            return self.result(run_id)
        if accepted:
            view, sealed, _ = self._observe(delivery_id, source=False)
            _require(view['verified'] and self.ledger.get_run(run_id)['state'] == 'SUCCEEDED', '需要已凍結且成功的驗收收據')
            verified = next(e['payload'] for e in reversed(self.history(delivery_id)) if e['kind'] == 'verified')
            folder = self.manager.root / run_id / 'verification' / verified['review_sha256']
            raw = dw._read(folder, 'verification.receipt.json', 32 * artifact.MIB)
            _require(raw is not None and sha256(raw).hexdigest() == data['verification_receipt_sha256'], '驗收收據已損毀')
            for index, test in enumerate(validator.decode_json(raw)['evidence']['tests']):
                for stream in ('stdout', 'stderr'):
                    log = dw._read(folder, f'{index}.{stream}.log', 8 * artifact.MIB)
                    _require(log is not None and sha256(log).hexdigest() == test[stream + '_sha256'], '封存測試 log 已損毀')
        self._append(delivery_id, 'decision', data | dict(decision_sha256=decision_hash), actor='user', operation_id=operation)
        return self.result(run_id)

    def resolve(self, run_id, *, action=None, reason=None):
        run = self.ledger.get_run(run_id)
        _require(action in {None, 'mark_failed'}, '實作交付不可重新 attach 或派工')
        delivery_id = self._find(run_id)
        if action == 'mark_failed':
            _require(isinstance(reason, str) and bool(reason.strip()) and run['state'] in {'COLLECTING', 'DELIVERED', 'FAILED'},
                     '只有未驗收交付可附原因標為失敗')
            if delivery_id:
                self._append(delivery_id, 'discarded', dict(reason=reason, observation_sha256=digest(reason)))
            elif run['state'] != 'FAILED':
                with transaction(self.manager.database) as db:
                    self.manager._change(db, self.manager._run(db, run_id), 'FAILED', reason=reason)
            return self.result(run_id)
        if delivery_id:
            if self.journal.show(delivery_id)['gate'] == 'pending':
                self.check(delivery_id, resume=True)
            return self.result(run_id)
        return self.collect(run_id) if run['state'] == 'COLLECTING' else self.result(run_id)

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
