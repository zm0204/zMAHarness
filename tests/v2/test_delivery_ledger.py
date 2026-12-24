"""Ledger migration/fault/CAS fixtures with real delivery bytes and checker reports, no models."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4

from mah import db as storage, delivery_artifact as artifact, delivery_ledger as journal
from mah.cleanup import cleanup
from mah.delivery_protocol import runner, validator
from mah.ledger import GrantLedger, LedgerError, timestamp
from mah.run_manager import RunManager
import test_delivery_artifact as c2


class MigrationTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='c4-migration-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / 'ledger.sqlite3'

    def legacy(self, version=3):
        with closing(storage.connect(self.path)) as db, db:
            for statement in storage.SCHEMA:
                if version == 1:
                    statement = statement.replace(', dispatch_scope_json TEXT', '')
                if version < 3:
                    statement = statement.replace(", 'windows_gui'", '')
                db.execute(statement)
            db.execute('INSERT INTO schema_meta VALUES (?,?)', ('ledger_schema_version', str(version)))
            db.execute("INSERT INTO cards VALUES ('card','time','repo','task','[]','card','{}',?,'APPROVED')", ('a' * 64,))
            db.execute("""INSERT INTO grants (grant_id,card_id,repo_root,status,approved_at,approved_via,
                expires_at,allowed_templates,allowed_targets,max_dispatches,used_dispatches)
                VALUES ('grant','card','repo','EXHAUSTED','time','manual_cli','future','[]','[]',1,1)""")
            db.execute("""INSERT INTO runs (run_id,grant_id,template,adapter,model_requested,state,repo_root,
                workspace_kind,workspace_path,task_sha256,created_at,finished_at,result_sha256)
                VALUES ('old-run','grant','review','legacy','model','SUCCEEDED','repo','read_only','path',?,'time','time',?)""",
                ('b' * 64, 'c' * 64))
            db.execute("INSERT INTO run_events (run_id,ts,to_state,actor) VALUES ('old-run','time','SUCCEEDED','mah')")
            db.execute('CREATE TABLE receipts (id TEXT, raw BLOB)')
            db.execute('INSERT INTO receipts VALUES (?,?)', ('v1', b'raw\x00receipt'))

    def rows(self, path=None):
        with closing(storage.connect(path or self.path)) as db:
            return {table: [dict(row) for row in db.execute('SELECT * FROM ' + table)]
                    for table in ('cards', 'grants', 'runs', 'run_events', 'receipts')}

    def version(self, path=None):
        with closing(storage.connect(path or self.path)) as db:
            return db.execute("SELECT value FROM schema_meta WHERE key='ledger_schema_version'").fetchone()[0]

    def test_fresh_schema_four_constraints_and_no_parent(self):
        storage.initialize(self.path)
        self.assertEqual(self.version(), '4')
        self.assertFalse(list(self.root.glob('*.bak.*')))
        with closing(storage.connect(self.path)) as db:
            self.assertEqual([r['name'] for r in db.execute('PRAGMA table_info(deliveries)')],
                             ['delivery_id', 'run_id', 'created_at', 'receipt_sha256'])
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertEqual(names - {'schema_meta','cards','grants','runs','run_events','sqlite_sequence'},
                             {'deliveries', 'delivery_events'})
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE schema_meta SET value='3' WHERE key='ledger_schema_version'")

    def test_v3_wal_migration_preserves_all_rows_and_reentry(self):
        self.legacy()
        with closing(storage.connect(self.path)) as wal:
            wal.execute('PRAGMA journal_mode=WAL')
            wal.execute("INSERT INTO receipts VALUES ('wal', X'010203')")
            wal.commit()
            before = self.rows()
            storage.initialize(self.path)
            backups = list(self.root.glob('*.v3.bak.*'))
            self.assertEqual(len(backups), 1)
            self.assertEqual(self.rows(backups[0]), before)
        self.assertEqual(self.rows(), before)
        storage.initialize(self.path)
        self.assertEqual(len(list(self.root.glob('*.v3.bak.*'))), 1)
        self.assertEqual(self.version(), '4')

    def test_v1_and_v2_follow_existing_migration_then_v4(self):
        for version in (1, 2):
            with self.subTest(version=version):
                self.path = self.root / f'legacy-{version}.sqlite3'
                self.legacy(version)
                before = self.rows()
                storage.initialize(self.path)
                after = self.rows()
                for table, rows in before.items():
                    for old, new in zip(rows, after[table]):
                        self.assertEqual(old, {key: new[key] for key in old})
                self.assertEqual(self.version(), '4')
                self.assertEqual(len(list(self.root.glob(f'legacy-{version}.sqlite3.v3.bak.*'))), 1)

    def test_each_ddl_failure_rolls_back_without_half_tables_and_can_retry(self):
        self.legacy()
        before = self.rows()
        for index in range(len(storage.DELIVERY_SCHEMA) + 1):
            with self.subTest(ddl=index):
                statements = (*storage.DELIVERY_SCHEMA[:index], 'SELECT * FROM missing_c4_fault_table')
                with patch.object(storage, 'DELIVERY_SCHEMA', statements), self.assertRaises(sqlite3.Error):
                    storage.initialize(self.path)
                self.assertEqual(self.version(), '3')
                self.assertEqual(self.rows(), before)
                with closing(storage.connect(self.path)) as db:
                    self.assertFalse(db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'deliver%' OR name LIKE 'schema_v4%'").fetchall())
        storage.initialize(self.path)
        self.assertEqual(self.version(), '4')

    def test_commit_boundary_failure_restores_v3(self):
        self.legacy()
        before = self.rows()
        original = storage.transaction
        @contextmanager
        def fail_commit(*args, **kwargs):
            with original(*args, **kwargs) as db:
                yield db
                if db.execute("SELECT value FROM schema_meta WHERE key='ledger_schema_version'").fetchone()[0] == '4':
                    raise sqlite3.OperationalError('injected before commit')
        with patch.object(storage, 'transaction', fail_commit), self.assertRaises(sqlite3.Error):
            storage.initialize(self.path)
        self.assertEqual(self.version(), '3')
        self.assertEqual(self.rows(), before)
        storage.initialize(self.path)
        self.assertEqual(self.version(), '4')

    def test_unknown_and_incomplete_versions_refused_without_writes(self):
        self.legacy()
        with closing(storage.connect(self.path)) as db, db:
            db.execute("UPDATE schema_meta SET value='99'")
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            storage.initialize(self.path)
        self.assertEqual(self.path.read_bytes(), before)
        with closing(storage.connect(self.path)) as db, db:
            db.execute("UPDATE schema_meta SET value='4'")
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            storage.initialize(self.path)

    def test_active_or_uncertain_worker_refused_and_probe_is_outside_transaction(self):
        self.legacy()
        with closing(storage.connect(self.path)) as db, db:
            db.execute("UPDATE runs SET state='RUNNING',pid=?", (os.getpid(),))
        def probe(pid):
            with storage.transaction(self.path):
                pass  # A second writer can acquire the lock while OS observations run.
            return 'alive', 'identity'
        with patch('mah.process_identity.probe_process', side_effect=probe), self.assertRaisesRegex(ValueError, 'Workers'):
            storage.initialize(self.path)
        self.assertEqual(self.version(), '3')
        with patch('mah.process_identity.probe_process', return_value=('gone', None)):
            storage.initialize(self.path)
        self.assertEqual(self.version(), '4')

    def test_offline_rollback_preserves_v4_and_restores_exact_pre_upgrade_v3(self):
        self.legacy()
        before = self.rows()
        storage.initialize(self.path)
        original = next(self.root.glob('*.v3.bak.*'))
        with closing(storage.connect(self.path)) as db, db:
            db.execute("INSERT INTO deliveries VALUES ('audit','old-run','time',?)", ('d' * 64,))
        with self.assertRaises(ValueError):
            storage.restore_v3(self.path, original)
        preserved = storage.restore_v3(self.path, original, writers_stopped=True)
        self.assertEqual(self.version(), '3')
        self.assertEqual(self.rows(), before)
        self.assertEqual(self.version(preserved), '4')
        with closing(storage.connect(preserved)) as db:
            self.assertEqual(db.execute('SELECT delivery_id FROM deliveries').fetchone()[0], 'audit')
        with self.assertRaises(ValueError):
            storage.restore_v3(self.path, preserved, writers_stopped=True)

    def test_worker_race_refuses_legacy_migration_before_any_ddl(self):
        self.legacy(1)
        with closing(storage.connect(self.path)) as db, db:
            db.execute("UPDATE runs SET state='RUNNING',pid=1")
        def changed(pid):
            with storage.transaction(self.path) as db:
                db.execute('UPDATE runs SET pid=2')
            return 'gone', None
        with patch('mah.process_identity.probe_process', side_effect=changed), self.assertRaisesRegex(ValueError, 'state changed'):
            storage.initialize(self.path)
        self.assertEqual(self.version(), '1')
        self.assertFalse(list(self.root.glob('*.bak.*')))

    def test_fresh_commit_failure_has_no_half_schema_and_retry_is_direct_v4(self):
        original = storage.transaction
        @contextmanager
        def fail_commit(*args, **kwargs):
            with original(*args, **kwargs) as db:
                yield db
                raise sqlite3.OperationalError('injected commit failure')
        with patch.object(storage, 'transaction', fail_commit), self.assertRaises(sqlite3.Error):
            storage.initialize(self.path)
        with closing(storage.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [])
        storage.initialize(self.path)
        self.assertEqual(self.version(), '4')
        self.assertFalse(list(self.root.glob('*.bak.*')))


class DeliveryLedgerTests(unittest.TestCase):
    def setUp(self):
        self.c2 = c2.DeliveryArtifactTests()
        self.c2.setUp()
        self.addCleanup(self.c2.doCleanups)
        self.root = self.c2.root
        self.c2.prepare()
        self.run_id = self.c2.snapshot.run_id
        self.now = datetime.now(UTC)
        self.ledger = GrantLedger(self.root / 'ledger.sqlite3', clock=lambda: self.now)
        card_hash = self.ledger.create_card('card', repo_root=self.c2.repo, task_key='task', trigger_ids=['T5'],
            prepare_mode='explicit', allowed_templates=['delegate-implement'],
            allowed_targets=[dict(adapter='fake', model='toy', effort_max='low')], max_dispatches=1, ttl_minutes=10,
            timeout_seconds=30, workspace_path=self.c2.snapshot.workspace, task_sha256=self.c2.run['task_sha256'])
        self.grant = self.ledger.approve('card', card_hash, via='manual_cli')
        self.ledger.check_and_reserve(self.grant, self.run_id, repo_root=self.c2.repo, template='delegate-implement',
            adapter='fake', model='toy', effort='low', workspace_kind='disposable_worktree',
            workspace_path=self.c2.snapshot.workspace, task_sha256=self.c2.run['task_sha256'], timeout_seconds=30)
        with storage.transaction(self.ledger.database) as db:
            for state in ('PREPARED', 'LAUNCHING', 'RUNNING', 'COLLECTING'):
                run = db.execute('SELECT * FROM runs WHERE run_id=?', (self.run_id,)).fetchone()
                self.ledger._transition(db, run, state)
        self.c2.run.update(grant_id=self.grant, card_sha256=card_hash)
        self.c2.execute()
        self.sealed = self.c2.collect()
        self.receipt = artifact.verify_delivery(self.sealed)
        self.journal = journal.DeliveryLedger(self.ledger, self.root / 'runs')
        self.policy_path = self.root / 'policy.json'
        self.policy_path.write_bytes(b'{"name":"ledger fixture"}')
        self.policy = sha256(self.policy_path.read_bytes()).hexdigest()
        self.inputs = {'diff': validator.compute_input_digest('diff', *(self.receipt[k] for k in
                       ('patch_sha256', 'base_manifest_sha256', 'candidate_manifest_sha256')))}
        self.request = dict(schema_version='1.0', scan_id='c4-check',
            artifact=dict(kind='diff', path=str(self.sealed.path / 'artifact.patch')),
            base_manifest_path=str(self.sealed.path / 'base.manifest.json'),
            candidate_manifest_path=str(self.sealed.path / 'candidate.manifest.json'), input_digest=self.inputs['diff'],
            policy=dict(id='delivery-v1', config_path=str(self.policy_path)))
        self.core = dict(input_digest=self.inputs['diff'], policy_sha256=self.policy, checks=dict.fromkeys(journal.CORE, True))
        self.ready = runner.run_gate(self.request, [], core_evidence=self.core)
        self.assertEqual(self.ready['verdict'], 'READY', self.ready)
        self.module = dict(name='fixture-checker', version='1.2', ruleset_sha256='a' * 64, config_sha256='b' * 64)
        self.raw_reports = {}

    def common(self, **values):
        return dict(schema_version=1, receipt_sha256=self.sealed.receipt_sha256) | values

    def seal(self, modules=False, **changes):
        args = dict(delivery_id='delivery', operation_id='seal', policy_sha256=self.policy,
                    modules=[self.module] if modules else [])
        return self.journal.seal(self.sealed, **(args | changes))

    def add(self, kind, payload, **changes):
        args = dict(expected_seq=self.journal.show('delivery')['seq'], operation_id=uuid4().hex,
                    kind=kind, payload=self.common(**payload))
        return self.journal.append('delivery', **(args | changes))

    def start(self, check_id='check-1', **changes):
        return self.add('check_started', dict(check_id=check_id, predecessor_seq=self.journal.show('delivery')['seq'],
            input_digests=self.inputs, policy_sha256=self.policy,
            source_manifest_sha256=self.receipt['source_manifest_sha256'], base_tree=self.receipt['base_tree']) | changes)

    def finish(self, result=None, **changes):
        return self.add('check_finished', self.stage(self.finish_payload(result, **changes)))

    def finish_payload(self, result=None, **changes):
        with closing(storage.connect(self.ledger.database)) as db:
            started = next(e for e in reversed(journal._events(db, 'delivery')) if e['kind'] == 'check_started')
        payload = self.common(**(dict(check_id=started['payload']['check_id'], predecessor_seq=started['seq'],
            input_digests=self.inputs, policy_sha256=self.policy, core_receipt_sha256='c' * 64,
            check_receipt_sha256='d' * 64, core_checks=dict.fromkeys(journal.CORE, True),
            checker_exited=True, result=deepcopy(result or self.ready)) | changes))
        return payload

    def stage(self, payload):
        payload = journal._payload('check_finished', 'mah', payload)
        folder = self.root / 'runs' / self.run_id / 'checks' / payload['check_id']
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'reports').mkdir(exist_ok=True)
        (folder / 'policy.json').write_bytes(self.policy_path.read_bytes())
        core = {k: payload[k] for k in ('schema_version', 'receipt_sha256', 'check_id', 'input_digests', 'policy_sha256')}
        core['checks'] = payload['core_checks']
        raw = validator.canonical_json(core)
        (folder / 'core.receipt.json').write_bytes(raw)
        payload['core_receipt_sha256'] = sha256(raw).hexdigest()
        raw = validator.canonical_json({k: v for k, v in payload.items() if k != 'check_receipt_sha256'})
        (folder / 'check.receipt.json').write_bytes(raw)
        payload['check_receipt_sha256'] = sha256(raw).hexdigest()
        for module in payload['result']['modules']:
            if module.get('report_sha256') in self.raw_reports:
                (folder / 'reports' / (module['report_sha256'] + '.sarif')).write_bytes(self.raw_reports[module['report_sha256']])
        return payload

    def high_result(self):
        fixture = Path(__file__).resolve().parents[1] / 'delivery_protocol/fixtures/valid/high.sarif'
        document = json.loads(fixture.read_bytes())
        run = document['runs'][0]
        run['properties'].update(scan_id=self.journal.show('delivery')['check_id'], input_digest=self.inputs['diff'])
        finding = run['results'][0]
        finding['locations'][0]['physicalLocation'] = dict(artifactLocation=dict(uri='a.txt'), region=dict(startLine=1))
        critical = deepcopy(finding)
        critical['ruleId'] = 'test.R2'
        critical['properties']['severity'] = 'critical'
        run['results'].append(critical)
        raw = validator.canonical_json(document)
        request = self.request | {'scan_id': self.journal.show('delivery')['check_id']}
        report = asdict(validator.validate_report(raw, validator.validate_input(request),
                                                ('fixture-checker', '1.2', 'a' * 64)))
        self.raw_reports[report['report_sha256']] = raw
        module = self.module | report | dict(verdict='BLOCKED', category='finding_high',
                                             material_sha256s={'fixture': 'e' * 64})
        return self.ready | dict(verdict='BLOCKED', category='finding_high', coverage=['diff'], modules=[module])

    def override_payload(self, result):
        module = result['modules'][0]
        return dict(check_id=self.journal.show('delivery')['check_id'], patch_sha256=self.receipt['patch_sha256'],
            input_digests=self.inputs, report_sha256s={module['name']: module['report_sha256']},
            policy_sha256=self.policy, finding_ids=[f['id'] for f in module['findings']], reason='Explicit fixture approval',
            approved_via='codex_prompt', decision_ref='chat:explicit-reply', decision_sha256='f' * 64,
            source_manifest_sha256=self.receipt['source_manifest_sha256'], base_tree=self.receipt['base_tree'])

    def verified_payload(self):
        view = self.journal.show('delivery')
        return dict(check_id=view['check_id'], override_seq=view['override_seq'], verification_receipt_sha256='1' * 64,
            review_sha256='2' * 64, apply_sha256='3' * 64, tests_sha256='4' * 64,
            actual_manifest_sha256='5' * 64, actual_tree='6' * 40, verified_at=timestamp(self.now))

    def test_sealed_bytes_reentry_single_delivery_and_immutable_tables(self):
        barrier = Barrier(2)
        def concurrent_seal(_index):
            barrier.wait(timeout=10)
            return self.seal()
        with ThreadPoolExecutor(max_workers=2) as pool:
            reentries = list(pool.map(concurrent_seal, (1, 2)))
        self.assertEqual(reentries[0], reentries[1])
        first = reentries[0]
        self.assertEqual(first, self.seal())
        self.assertEqual(self.journal.show('delivery')['gate'], 'pending')
        with self.assertRaises(LedgerError):
            self.seal(delivery_id='other', operation_id='other')
        with self.assertRaises(LedgerError):
            self.seal(operation_id='seal', policy_sha256='0' * 64)
        with storage.transaction(self.ledger.database) as db:
            for table in ('deliveries', 'delivery_events'):
                for sql in (f'DELETE FROM {table}', f'UPDATE {table} SET delivery_id=delivery_id'):
                    with self.assertRaises(sqlite3.IntegrityError):
                        db.execute(sql)

    def test_c2_hash_and_authorization_tampering_rejected_before_insert(self):
        with self.assertRaises(LedgerError):
            self.journal.seal(replace(self.sealed, receipt_sha256='0' * 64), delivery_id='delivery',
                              operation_id='seal', policy_sha256=self.policy)
        with storage.transaction(self.ledger.database) as db:
            db.execute("UPDATE runs SET task_sha256=? WHERE run_id=?", ('0' * 64, self.run_id))
        with self.assertRaises(LedgerError):
            self.seal()
        with closing(storage.connect(self.ledger.database)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM deliveries').fetchone()[0], 0)

    def test_payload_whitelist_ids_hashes_and_actor_are_strict(self):
        self.seal()
        self.start()
        for changes in ({'unknown': True}, {'schema_version': True}, {'receipt_sha256': 'A' * 64},
                        {'checker_exited': False}, {'core_checks': {'integrity': True}}):
            with self.subTest(changes=changes), self.assertRaises(LedgerError):
                self.finish(**changes)
        self.assertEqual(self.journal.show('delivery')['seq'], 2)
        with self.assertRaises(LedgerError):
            self.add('cleanup_started', {})
        with self.assertRaises(LedgerError):
            self.start('bad/id')

    def test_ready_delivered_releases_busy_without_refund_or_second_debit(self):
        self.seal()
        self.start()
        self.finish()
        run = self.ledger.get_run(self.run_id)
        self.assertEqual(run['state'], 'DELIVERED')
        self.assertEqual(self.ledger.get_grant(self.grant)['used_dispatches'], 1)
        self.assertEqual(self.ledger.get_grant(self.grant)['status'], 'EXHAUSTED')
        manager = RunManager(self.ledger)
        self.assertEqual(manager.status(), [])
        with self.assertRaises(LedgerError):
            manager.claim_launch(self.run_id)
        report = cleanup(manager, type('Config', (), {'values': {'privacy': {'retain_run_dirs_days': 1},
                          'paths': {'worktree_root': self.root / 'workers'}}})(), older_than_days=0, apply=True)
        self.assertTrue((self.root / 'runs' / self.run_id).exists())
        self.assertEqual(next(x for x in report['runs'] if x['run_id'] == self.run_id)['action'], 'keep')
        content = self.ledger.create_card('next', repo_root=self.c2.repo, task_key='next', trigger_ids=['T5'],
            prepare_mode='explicit', allowed_templates=['review'], allowed_targets=[dict(adapter='fake', model='toy', effort_max='low')],
            max_dispatches=1, ttl_minutes=10)
        grant = self.ledger.approve('next', content, via='manual_cli')
        self.ledger.check_and_reserve(grant, 'next-' + uuid4().hex, repo_root=self.c2.repo, template='review', adapter='fake',
            model='toy', effort='low', workspace_kind='read_only', workspace_path=self.c2.repo, task_sha256='a' * 64)

    def test_every_evidence_free_delivered_transition_is_refused(self):
        self.seal()
        self.start()
        for state in ('RESERVED', 'PREPARED', 'LAUNCHING', 'RUNNING', 'COLLECTING', 'FAILED', 'SUCCEEDED', 'DELIVERED'):
            with self.subTest(state=state):
                with self.assertRaises(LedgerError):
                    self.ledger.transition(self.run_id, state, 'DELIVERED')
                with storage.transaction(self.ledger.database) as db:
                    run = dict(db.execute('SELECT * FROM runs WHERE run_id=?', (self.run_id,)).fetchone()) | {'state': state}
                    for evidence in (None, {}, {'delivery_id': 'delivery', 'delivery_seq': 2,
                                                'receipt_sha256': self.sealed.receipt_sha256}):
                        with self.assertRaises(LedgerError):
                            self.ledger._transition(db, run, 'DELIVERED', evidence=evidence)
        with self.assertRaises(LedgerError):
            self.finish(checker_exited=False)
        self.assertEqual(self.ledger.get_run(self.run_id)['state'], 'COLLECTING')

    def test_check_and_verification_commit_faults_roll_back_run_and_event_together(self):
        insert = self.journal._insert
        def seal_fault(*args, **kwargs):
            insert(*args, **kwargs)
            raise sqlite3.OperationalError('seal commit boundary')
        with patch.object(self.journal, '_insert', side_effect=seal_fault), self.assertRaises(sqlite3.Error):
            self.seal()
        with closing(storage.connect(self.ledger.database)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM deliveries').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM delivery_events').fetchone()[0], 0)
        artifact.verify_delivery(self.sealed)  # SQL rollback must not remove the delivery seal.
        self.seal()
        before = self.journal.show('delivery')
        with patch.object(self.journal, '_insert', side_effect=sqlite3.OperationalError('start fault')):
            with self.assertRaises(sqlite3.Error):
                self.start()
        self.assertEqual(self.journal.show('delivery'), before)
        self.start()
        original = self.ledger._transition
        def fail_after(*args, **kwargs):
            original(*args, **kwargs)
            raise sqlite3.OperationalError('commit boundary')
        with patch.object(self.ledger, '_transition', side_effect=fail_after), self.assertRaises(sqlite3.Error):
            self.finish()
        self.assertEqual((self.journal.show('delivery')['seq'], self.ledger.get_run(self.run_id)['state']), (2, 'COLLECTING'))
        self.finish()
        with patch.object(self.ledger, '_transition', side_effect=fail_after), self.assertRaises(sqlite3.Error):
            self.add('verified', self.verified_payload(), actor='controller')
        self.assertFalse(self.journal.show('delivery')['verified'])
        self.assertEqual(self.ledger.get_run(self.run_id)['state'], 'DELIVERED')
        self.add('verified', self.verified_payload(), actor='controller')
        self.assertEqual(self.ledger.get_run(self.run_id)['state'], 'SUCCEEDED')

    def test_two_check_starts_cas_conflict_and_same_operation_reentry(self):
        self.seal()
        barrier = Barrier(2)
        def start(index):
            payload = self.common(check_id=f'check-{index}', predecessor_seq=1, input_digests=self.inputs,
                policy_sha256=self.policy, source_manifest_sha256=self.receipt['source_manifest_sha256'], base_tree=self.receipt['base_tree'])
            barrier.wait(timeout=10)
            try:
                return self.journal.append('delivery', expected_seq=1, operation_id=f'check-{index}:started',
                                            kind='check_started', payload=payload)
            except LedgerError as exc:
                return exc
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(start, (1, 2)))
        self.assertEqual(sum(isinstance(x, LedgerError) for x in results), 1)
        winner = next(x for x in results if isinstance(x, dict))
        self.assertEqual(winner, self.journal.append('delivery', expected_seq=1, operation_id=winner['operation_id'],
            kind='check_started', payload=json.loads(winner['payload_json'])))
        with self.assertRaises(LedgerError):
            self.start('third')
        self.finish()
        self.assertEqual(self.journal.show('delivery')['seq'], 3)

    def test_interrupted_check_recovery_new_id_and_late_finished_refused(self):
        self.seal()
        self.start()
        error = dict(verdict='BLOCKED', category='checker_error', reason='interrupted', modules=[],
                     protocol_revision=validator.PROTOCOL_REVISION)
        first = self.finish(error)
        self.assertEqual(self.ledger.get_run(self.run_id)['state'], 'DELIVERED')
        self.start('check-2')
        self.assertEqual(self.journal.show('delivery')['gate'], 'pending')
        with self.assertRaises(LedgerError):
            self.add('check_finished', {k: v for k, v in json.loads(first['payload_json']).items() if k not in journal.COMMON})
        self.finish()
        with self.assertRaises(LedgerError):
            self.start('check-1')
        self.assertEqual(self.journal.show('delivery')['gate'], 'ready')

    def test_high_and_critical_override_requires_every_bound_finding_and_explicit_reply(self):
        self.seal(modules=True)
        self.start()
        result = self.high_result()
        self.finish(result)
        self.assertEqual(self.journal.show('delivery')['gate'], 'blocked')
        payload = self.override_payload(result)
        for changes in ({'finding_ids': payload['finding_ids'][:1]}, {'reason': ''}, {'decision_ref': ''},
                        {'decision_ref': 'card:card'}, {'decision_ref': 'card'}, {'approved_via': 'card'},
                        {'report_sha256s': {'fixture-checker': '0' * 64}}, {'input_digests': {'diff': '0' * 64}},
                        {'policy_sha256': '0' * 64}, {'patch_sha256': '0' * 64}, {'check_id': 'old'},
                        {'source_manifest_sha256': '0' * 64}, {'base_tree': '0' * 40}):
            with self.subTest(changes=changes), self.assertRaises(LedgerError):
                self.add('override', payload | changes, actor='user')
        overridden = self.add('override', payload, actor='user', operation_id='decision')
        view = self.journal.show('delivery')
        self.assertTrue(view['override_applied'])
        self.assertEqual(view['gate'], 'ready')
        self.assertEqual(overridden, self.journal.append('delivery', expected_seq=3, operation_id='decision',
                         kind='override', actor='user', payload=self.common(**payload)))
        with closing(storage.connect(self.ledger.database)) as db:
            finished = next(e for e in journal._events(db, 'delivery') if e['kind'] == 'check_finished')
            self.assertEqual(finished['payload']['result']['verdict'], 'BLOCKED')
        self.start('rescan')
        self.assertFalse(self.journal.show('delivery')['override_applied'])
        self.assertEqual(self.journal.show('delivery')['gate'], 'pending')
        self.finish(self.high_result())
        with self.assertRaises(LedgerError):
            self.add('override', payload, actor='user')

    def test_checker_errors_and_unknown_categories_are_never_overridable(self):
        self.seal(modules=True)
        self.start()
        result = self.high_result()
        result['category'] = 'checker_error'
        result['modules'][0].update(reason='scanner failed', category='checker_error', failed=True)
        self.finish(result)
        with self.assertRaises(LedgerError):
            self.add('override', self.override_payload(result), actor='user')
        self.start('fixed-checker')
        unknown = self.high_result() | {'category': 'unknown'}
        with self.assertRaises(LedgerError):
            self.finish(unknown)
        changed = self.high_result()
        changed['modules'][0]['ruleset_sha256'] = '0' * 64
        with self.assertRaises(LedgerError):
            self.finish(changed)

    def test_core_secret_scope_or_artifact_failure_is_invalid_and_failed_not_delivered(self):
        self.seal()
        self.start()
        result = dict(verdict='BLOCKED', category='core_failed', modules=[], reason='secret rule',
                      protocol_revision=validator.PROTOCOL_REVISION)
        self.finish(result, core_checks=dict.fromkeys(journal.CORE, False))
        self.assertEqual(self.ledger.get_run(self.run_id)['state'], 'FAILED')
        self.assertEqual(self.journal.show('delivery')['validity'], 'invalid')
        with self.assertRaises(LedgerError):
            self.start('cannot-revive')
        self.assertEqual(self.ledger.get_grant(self.grant)['used_dispatches'], 1)

    def test_verified_uses_actual_controller_tree_preserves_finished_at_and_blocks_rescan(self):
        self.seal()
        self.start()
        self.finish()
        finished = self.ledger.get_run(self.run_id)['finished_at']
        self.now += timedelta(minutes=1)
        payload = self.verified_payload()
        self.assertNotEqual(payload['actual_tree'], self.receipt['candidate_tree'])
        self.add('verified', payload, actor='controller')
        self.assertEqual(self.ledger.get_run(self.run_id)['finished_at'], finished)
        self.assertEqual(self.journal.show('delivery')['verified_at'], timestamp(self.now))
        with self.assertRaises(LedgerError):
            self.start('too-late')

    def test_decision_and_invalidation_do_not_reverse_success_history(self):
        self.seal()
        self.start()
        self.finish()
        self.add('verified', self.verified_payload(), actor='controller')
        decision = dict(decision='accept', reason='explicit final approval', approved_via='manual_cli',
            decision_ref='reply:final', decision_sha256='a' * 64, verification_receipt_sha256='1' * 64)
        self.add('decision', decision, actor='user', operation_id='accept')
        self.assertEqual(self.journal.show('delivery')['accepted'], 'accepted')
        with self.assertRaises(LedgerError):
            self.add('decision', decision | {'decision': 'reject', 'verification_receipt_sha256': None}, actor='user')
        self.add('invalidated', dict(reason='corrupt', observation_sha256='0' * 64))
        self.assertEqual(self.journal.show('delivery')['validity'], 'invalid')
        self.assertEqual(self.ledger.get_run(self.run_id)['state'], 'SUCCEEDED')
        self.assertEqual(self.ledger.get_run(self.run_id)['acceptance_status'], 'ACCEPTED')

    def test_stale_delivered_run_fails_atomically_without_refund(self):
        self.seal()
        self.start()
        self.finish()
        self.add('invalidated', dict(reason='stale', observation_sha256='0' * 64))
        self.assertEqual((self.journal.show('delivery')['validity'], self.ledger.get_run(self.run_id)['state']), ('stale', 'FAILED'))
        self.assertEqual(self.ledger.get_grant(self.grant)['used_dispatches'], 1)

    def test_rehash_and_git_source_checks_do_not_hold_writer_lock_or_launch_scanners(self):
        original = journal.verify_delivery
        def outside_lock(sealed):
            with storage.transaction(self.ledger.database):
                pass
            return original(sealed)
        def outside(git):
            def checked(*args, **kwargs):
                with storage.transaction(self.ledger.database):
                    pass
                return git(*args, **kwargs)
            return checked
        blobs = journal.dw._Blobs
        with patch.object(journal, 'verify_delivery', side_effect=outside_lock), \
             patch.object(journal.dw, '_git', side_effect=outside(journal.dw._git)), \
             patch.object(blobs, 'read', outside(blobs.read)), \
             patch.object(runner, '_invoke', side_effect=AssertionError('no scanner launcher in the ledger')):
            self.seal()
            self.start()
            self.finish()

    def race(self, first, second, *, expected_seq):
        barrier = Barrier(2)
        def write(args):
            barrier.wait(timeout=10)
            try:
                return self.journal.append('delivery', expected_seq=expected_seq, **args)
            except LedgerError as exc:
                return exc
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(write, (first, second)))

    def test_concurrent_finished_and_verified_cas_do_not_double_insert_or_debit(self):
        self.seal()
        self.start()
        payload = self.common(check_id='check-1', predecessor_seq=2, input_digests=self.inputs,
            policy_sha256=self.policy, core_receipt_sha256='c' * 64, check_receipt_sha256='d' * 64,
            core_checks=dict.fromkeys(journal.CORE, True), checker_exited=True, result=self.ready)
        args = dict(kind='check_finished', payload=self.stage(payload))
        results = self.race(args | {'operation_id': 'finish-a'}, args | {'operation_id': 'finish-b'}, expected_seq=2)
        self.assertEqual(sum(isinstance(x, LedgerError) for x in results), 1)
        args = dict(kind='verified', actor='controller', payload=self.common(**self.verified_payload()))
        results = self.race(args | {'operation_id': 'verify-a'}, args | {'operation_id': 'verify-b'}, expected_seq=3)
        self.assertEqual(sum(isinstance(x, LedgerError) for x in results), 1)
        self.assertEqual(self.journal.show('delivery')['seq'], 4)
        self.assertEqual(self.ledger.get_grant(self.grant)['used_dispatches'], 1)

    def test_same_operation_race_returns_one_identical_event(self):
        self.seal()
        args = dict(kind='check_started', operation_id='same-check:started', payload=self.common(check_id='same-check',
            predecessor_seq=1, input_digests=self.inputs, policy_sha256=self.policy,
            source_manifest_sha256=self.receipt['source_manifest_sha256'], base_tree=self.receipt['base_tree']))
        results = self.race(args, args, expected_seq=1)
        self.assertIsInstance(results[0], dict)
        self.assertEqual(results[0], results[1])
        self.assertEqual(self.journal.show('delivery')['seq'], 2)

    def test_override_racing_rescan_never_revives_old_gate(self):
        self.seal(modules=True)
        self.start()
        result = self.high_result()
        self.finish(result)
        override = dict(kind='override', actor='user', operation_id='override-race', payload=self.common(**self.override_payload(result)))
        rescan = dict(kind='check_started', operation_id='rescan-race', payload=self.common(check_id='new-check',
            predecessor_seq=3, input_digests=self.inputs, policy_sha256=self.policy,
            source_manifest_sha256=self.receipt['source_manifest_sha256'], base_tree=self.receipt['base_tree']))
        results = self.race(override, rescan, expected_seq=3)
        self.assertEqual(sum(isinstance(x, LedgerError) for x in results), 1)
        if self.journal.show('delivery')['gate'] == 'ready':
            self.start('new-check')
        self.assertEqual(self.journal.show('delivery')['gate'], 'pending')
        self.assertFalse(self.journal.show('delivery')['override_applied'])
        with self.assertRaises(LedgerError):
            self.journal.append('delivery', expected_seq=self.journal.show('delivery')['seq'],
                                **(override | {'operation_id': 'new-stale-decision'}))

    def test_rejection_is_atomic_discard_final_and_idempotent(self):
        self.seal()
        self.start()
        self.finish()
        with self.assertRaises(LedgerError):
            self.ledger.transition(self.run_id, 'DELIVERED', 'FAILED')
        decision = dict(decision='reject', reason='explicit rejection', approved_via='codex_prompt',
                        decision_ref='reply:no', decision_sha256='7' * 64, verification_receipt_sha256=None)
        event = self.add('decision', decision, actor='user', operation_id='reject')
        self.assertEqual(self.journal.show('delivery')['validity'], 'discarded')
        self.assertEqual(self.journal.show('delivery')['accepted'], 'rejected')
        self.assertEqual(self.ledger.get_run(self.run_id)['state'], 'FAILED')
        self.assertEqual(self.ledger.get_grant(self.grant)['used_dispatches'], 1)
        self.assertEqual(event, self.journal.append('delivery', expected_seq=3, operation_id='reject', kind='decision',
                                                  payload=self.common(**decision), actor='user'))

    def test_changed_input_or_corrupt_bytes_never_enter_journal_or_accept(self):
        self.seal()
        with self.assertRaises(LedgerError):
            self.start(input_digests={'diff': '0' * 64})
        self.assertEqual(self.journal.show('delivery')['seq'], 1)
        self.start()
        self.finish()
        self.add('verified', self.verified_payload(), actor='controller')
        (self.sealed.path / 'artifact.patch').write_bytes(b'changed')
        decision = dict(decision='accept', reason='approval', approved_via='manual_cli',
            decision_ref='reply:yes', decision_sha256='8' * 64, verification_receipt_sha256='1' * 64)
        with self.assertRaises(LedgerError):
            self.add('decision', decision, actor='user')
        self.assertEqual(self.ledger.get_run(self.run_id)['acceptance_status'], 'PENDING')

    def test_check_receipts_raw_report_bytes_and_projection_must_all_match(self):
        self.seal(modules=True)
        self.start()
        result = self.high_result()
        payload = self.stage(self.finish_payload(result))
        folder = self.root / 'runs' / self.run_id / 'checks' / 'check-1'
        for name in ('core.receipt.json', 'check.receipt.json', 'policy.json',
                     'reports/' + result['modules'][0]['report_sha256'] + '.sarif'):
            with self.subTest(name=name):
                self.stage(self.finish_payload(result))
                path = folder / name
                path.write_bytes(path.read_bytes() + b' ')
                with self.assertRaises(LedgerError):
                    self.journal.append('delivery', expected_seq=2, operation_id='finish', kind='check_finished', payload=payload)
                self.assertEqual(self.journal.show('delivery')['seq'], 2)
        projected = deepcopy(result)
        projected['modules'][0]['findings'][0]['message'] = 'forged projection'
        payload = self.stage(self.finish_payload(projected))
        with self.assertRaises(LedgerError):
            self.journal.append('delivery', expected_seq=2, operation_id='finish', kind='check_finished', payload=payload)

    def test_real_source_drift_blocks_override_then_invalidation_fails_delivered(self):
        self.seal(modules=True)
        self.start()
        result = self.high_result()
        self.finish(result)
        (self.c2.repo / 'a.txt').write_bytes(b'changed source\n')
        with self.assertRaisesRegex(LedgerError, 'source'):
            self.add('override', self.override_payload(result), actor='user')
        self.assertFalse(self.journal.show('delivery')['override_applied'])
        self.add('invalidated', dict(reason='stale', observation_sha256=sha256(b'changed source\n').hexdigest()))
        self.assertEqual(self.ledger.get_run(self.run_id)['state'], 'FAILED')


if __name__ == '__main__':
    unittest.main()
