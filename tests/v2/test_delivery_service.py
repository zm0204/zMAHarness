"""Offline service integration: real edits, Git, contained checker and controller tests."""
from contextlib import closing, redirect_stdout, redirect_stderr
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from io import StringIO
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from mah import cli, delegate_workspace as dw, delivery_artifact as artifact, fake_adapter
from mah.cleanup import cleanup
from mah.db import connect, transaction
from mah.delivery_service import DeliveryService, digest, snapshot_scope
from mah.delivery_protocol import runner, validator
from mah.fake_adapter import FakeAdapter
from mah.ledger import GrantLedger, LedgerError
from mah.run_manager import RunManager

FIXTURES = Path(__file__).parent / 'fixtures'
FAKE_WORKER = Path(fake_adapter.__file__).resolve().with_name('_fake_worker.py')
TOY_TEST = [sys.executable, '-I', '-B', '-c', "from pathlib import Path; assert Path('answer.txt').read_text().strip() == '42'"]
CHECKER = '''import argparse, json
from pathlib import Path
p=argparse.ArgumentParser(); p.add_argument('--request'); p.add_argument('--output'); a=p.parse_args()
r=json.loads(Path(a.request).read_bytes()); config=json.loads(Path(__file__).with_name('mode.json').read_bytes())
if config['mode']=='error': raise SystemExit(7)
report=config['report']; run=report['runs'][0]
run['properties'].update(scan_id=r['scan_id'], input_digest=r['input_digest'])
if config['mode']=='clean': run['results']=[]
Path(a.output).write_text(json.dumps(report),encoding='utf-8')
'''


class DeliveryServiceTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix='c5-offline-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / 'source'
        self.repo.mkdir()
        self.git('init', '-q', cwd=self.repo)
        self.git('config', 'user.name', 'Fixture', cwd=self.repo)
        self.git('config', 'user.email', 'fixture@example.invalid', cwd=self.repo)
        (self.repo / 'answer.txt').write_bytes(b'41\n')
        (self.repo / 'obsolete.txt').write_bytes(b'old\n')
        self.git('add', '.', cwd=self.repo)
        self.git('commit', '-qm', 'base', cwd=self.repo)
        self.now = datetime.now(timezone.utc)
        (self.root / 'state').mkdir()
        self.ledger = GrantLedger(self.root / 'state/ledger.sqlite3', clock=lambda: self.now)
        self.manager = RunManager(self.ledger)
        self.service = DeliveryService(self.manager)
        self.worktrees = self.root / 'workspaces'
        self.deployed = self.root / 'deployed'
        self.deployed.mkdir()
        self.script = self.deployed / 'checker.py'
        self.script.write_text(CHECKER, encoding='utf-8')
        report = json.loads((FIXTURES.parent.parent / 'delivery_protocol/fixtures/valid/high.sarif').read_bytes())
        report['runs'][0]['results'][0]['locations'][0]['physicalLocation'] = dict(
            artifactLocation=dict(uri='answer.txt'), region=dict(startLine=1))
        second = deepcopy(report['runs'][0]['results'][0])
        second['properties']['severity'] = 'critical'
        second['ruleId'] = 'test.R2'
        report['runs'][0]['results'].append(second)
        self.mode = dict(mode='high', report=report)
        self.set_mode('high')
        self.config = SimpleNamespace(values={'privacy': {'retain_run_dirs_days': 1},
            'paths': {'worktree_root': self.worktrees}})
        self.traps = dict(network=0, real_cli=0)
        self.original_popen = subprocess.Popen
        def popen(argv, *args, **kwargs):
            if str(FAKE_WORKER) in argv:
                index = argv.index(str(FAKE_WORKER))
                self.assertEqual(argv[index - 3:index], [sys.executable, '-I', '-B'])
                self.assertEqual(Path(kwargs['cwd']), self.snapshot.workspace)
            executable = Path(argv[0]).resolve()
            allowed = executable == Path(dw.TRUSTED_GIT).resolve() or (
                executable == Path(sys.executable).resolve() and
                (str(runner.LAUNCHER) in argv or list(argv) == TOY_TEST))
            if not allowed:
                self.traps['real_cli'] += 1
                raise AssertionError('unexpected real CLI launch')
            return self.original_popen(argv, *args, **kwargs)
        def network(*args, **kwargs):
            self.traps['network'] += 1
            raise AssertionError('unexpected network')
        self.addCleanup(patch.stopall)
        patch('subprocess.Popen', side_effect=popen).start()
        patch('socket.socket.connect', side_effect=network).start()
        patch('socket.create_connection', side_effect=network).start()
        patch('mah.adapters.registry.create_adapter', side_effect=network).start()
        self.addCleanup(lambda: self.assertEqual(self.traps, dict(network=0, real_cli=0)))

    def git(self, *args, cwd):
        return subprocess.run([dw.TRUSTED_GIT, '-c', 'core.autocrlf=false', *args],
                              cwd=cwd, check=True, capture_output=True).stdout

    def set_mode(self, mode):
        self.mode['mode'] = mode
        (self.deployed / 'mode.json').write_bytes(dw.canonical(self.mode))

    def prepare(self, *, modules=False, run_id=None, extra_reads=(), limits=None):
        self.run_id = run_id or 'run-' + uuid4().hex
        self.snapshot = dw.prepare_snapshot(self.repo, self.run_id, ['answer.txt', 'obsolete.txt', *extra_reads],
            [dict(path=p, action=a) for p, a in
             {'answer.txt': 'modify', 'created.txt': 'create', 'obsolete.txt': 'delete'}.items()],
            worktree_root=self.worktrees, runs_root=self.manager.root)
        self.task = '實作固定玩具變更'.encode()
        (self.snapshot.control.parent / 'task.md').write_bytes(self.task)
        config = [dict(argv=[sys.executable, '-I', '-B', str(self.script)], name='fixture-checker',
                       version='1.2', ruleset_sha256='a' * 64)] if modules else []
        self.policy = dict(kind='diff', modules=config, module_roots=[str(self.deployed)],
                           core_version='directory-v1', limits=vars(limits or artifact.DeliveryLimits()))
        self.plan = [dict(test_id='answer', argv=TOY_TEST, cwd_relative='.', environment_policy_sha256=digest({}))]
        scope = snapshot_scope(self.snapshot, self.policy, self.plan, limits=limits)
        card_id = 'card-' + uuid4().hex
        card = self.ledger.create_card(card_id, repo_root=self.repo, task_key='toy-' + uuid4().hex,
            trigger_ids=['T5'], prepare_mode='explicit', allowed_templates=['delegate-implement'],
            allowed_targets=[dict(adapter='fake', model='toy', effort_max='low')], max_dispatches=1,
            ttl_minutes=10, timeout_seconds=30, workspace_path=self.snapshot.workspace,
            task_sha256=sha256(self.task).hexdigest(), delivery_scope=scope)
        self.grant = self.ledger.approve(card_id, card, via='codex_prompt')
        self.original_source = dw.check_source(self.snapshot)
        return self.run_id

    def dispatch(self, *, modules=False, edit_plan='toy-update'):
        self.prepare(modules=modules)
        return FakeAdapter(payload={}).dispatch_delivery(self.manager, self.grant, self.run_id, edit_plan=edit_plan)

    def dispatch_from_install(self, *, missing=False):
        install = self.root / 'install'
        shutil.copytree(FAKE_WORKER.parent, install / 'mah', ignore=shutil.ignore_patterns('__pycache__'))
        if missing:
            (install / 'mah' / FAKE_WORKER.name).unlink()
        script = '''
import json
from pathlib import Path
import sys
from unittest.mock import patch

install, database, grant, run_id = sys.argv[1:]
sys.path.insert(0, install)
from mah import fake_adapter, ledger, run_manager
from mah.delivery_protocol import runner

assert list(Path(install).iterdir()) == [Path(install) / 'mah']
assert Path(fake_adapter.__file__).parent == Path(install) / 'mah'
manager = run_manager.RunManager(ledger.GrantLedger(database))
with patch.object(runner, '_invoke', wraps=runner._invoke) as invoke, patch.object(
    manager.ledger, 'check_and_reserve', wraps=manager.ledger.check_and_reserve
) as reserve:
    try:
        result = fake_adapter.FakeAdapter(payload={}).dispatch_delivery(manager, grant, run_id)
        report = dict(state=result['state'], gate=result['gate'])
    except ledger.LedgerError as exc:
        report = dict(code=exc.code, error=str(exc))
    report.update(reservations=reserve.call_count, launches=invoke.call_count)
    if invoke.called:
        report.update(argv=invoke.call_args.args[0], cwd=str(invoke.call_args.kwargs['working_directory']))
report.update(run_exists=manager.ledger.get_run(run_id) is not None,
              used_dispatches=manager.ledger.get_grant(grant)['used_dispatches'])
print(json.dumps(report))
'''
        command = [sys.executable, '-I', '-B', '-S', '-c', script, str(install), str(self.ledger.database),
                   self.grant, self.run_id]
        with patch('subprocess.Popen', self.original_popen):
            child = subprocess.run(command, cwd=self.root, capture_output=True, timeout=90)
        self.assertEqual(child.returncode, 0, child.stderr.decode('utf-8', errors='replace'))
        return json.loads(child.stdout)

    def test_packaged_fake_worker_ignores_snapshot_scripts(self):
        decoys = ('delivery_worker.py', FAKE_WORKER.name)
        for name in decoys:
            (self.repo / name).write_bytes(b"raise SystemExit('unexpected workspace worker')\n")
        self.git('add', *decoys, cwd=self.repo)
        self.git('commit', '-qm', 'snapshot decoys', cwd=self.repo)
        self.prepare(extra_reads=decoys)
        workspace = self.snapshot.workspace
        self.assertTrue(all((workspace / name).is_file() for name in decoys))
        report = self.dispatch_from_install()
        self.assertEqual(report, dict(state='DELIVERED', gate='ready', reservations=1, launches=1,
            argv=[sys.executable, '-I', '-B', str(self.root / 'install' / 'mah' / FAKE_WORKER.name), 'toy-update'],
            cwd=str(workspace), run_exists=True, used_dispatches=1))
        self.assertEqual((workspace / 'answer.txt').read_bytes(), b'42\n')
        self.assertEqual((workspace / 'created.txt').read_bytes(), '新增\n'.encode())
        self.assertFalse((workspace / 'obsolete.txt').exists())
        directory = self.snapshot.control.parent
        invocation = json.loads((directory / 'invocation.json').read_bytes())
        self.assertIs(invocation['synthetic'], True)
        payload = json.loads((directory / 'result.json').read_bytes())['template_payload']
        self.assertEqual(payload['changed_files'], ['answer.txt', 'created.txt', 'obsolete.txt'])

    def test_missing_packaged_fake_worker_fails_before_reservation(self):
        self.prepare()
        report = self.dispatch_from_install(missing=True)
        self.assertEqual(report, dict(code=20, error='缺少 fake Adapter 的內部資源 mah/_fake_worker.py',
            reservations=0, launches=0, run_exists=False, used_dispatches=0))
        self.assertEqual((self.snapshot.workspace / 'answer.txt').read_bytes(), b'41\n')

    def test_unknown_fake_edit_plan_is_refused_before_reservation(self):
        self.prepare()
        with self.assertRaisesRegex(LedgerError, '未知的具名編輯') as denied:
            FakeAdapter(payload={}).dispatch_delivery(self.manager, self.grant, self.run_id, edit_plan='unknown')
        self.assertEqual(denied.exception.code, 2)
        self.assertIsNone(self.ledger.get_run(self.run_id))
        self.assertEqual(self.ledger.get_grant(self.grant)['used_dispatches'], 0)

    def write(self, name, document):
        path = self.root / name
        path.write_bytes(dw.canonical(document))
        return path

    def override_document(self):
        view = self.service.show(self.run_id)
        history = self.service.history(self.run_id)
        finished = next(e['payload'] for e in reversed(history) if e['kind'] == 'check_finished')
        receipt = artifact.verify_delivery(self.service.journal._seal(view))
        return dict(operation_id=uuid4().hex, delivery_id=self.run_id, check_id=view['check_id'],
            patch_sha256=receipt['patch_sha256'], input_digests=finished['input_digests'],
            report_sha256s={m['name']: m['report_sha256'] for m in finished['result']['modules'] if 'report_sha256' in m},
            policy_sha256=digest(self.policy), finding_ids=[f['id'] for f in view['findings']],
            reason='使用者明確同意全部風險', approved_via='codex_prompt', decision_ref='chat:override-reply',
            source_manifest_sha256=receipt['source_manifest_sha256'], base_tree=receipt['base_tree'])
    def override(self, *, changes=None):
        return self.service.override(self.run_id, self.write('override.json', self.override_document() | (changes or {})))

    def evidence(self, *, changed=False):
        view = self.service.show(self.run_id)
        sealed = self.service.journal._seal(view)
        receipt = artifact.verify_delivery(sealed)
        exported = self.root / 'export.patch'
        self.assertEqual(self.service.export(self.run_id, exported)['exit_code'], 0)
        self.assertEqual(exported.read_bytes(), (sealed.path / 'artifact.patch').read_bytes())
        self.actual = self.root / ('actual-' + uuid4().hex)
        shutil.copytree(sealed.path / 'base', self.actual)
        self.git('apply', '--check', str(exported), cwd=self.actual)
        self.git('apply', str(exported), cwd=self.actual)
        if changed:
            (self.actual / 'controller.txt').write_bytes(b'controller change\n')
        environment = {
            k: v for k, v in os.environ.items() if k.upper() in {'SYSTEMROOT', 'WINDIR'}}
        result = subprocess.run(TOY_TEST, cwd=self.actual, env=environment, capture_output=True)
        out = self.root / ('stdout-' + uuid4().hex)
        err = self.root / ('stderr-' + uuid4().hex)
        out.write_bytes(result.stdout)
        err.write_bytes(result.stderr)
        manifest = dw.inventory(self.actual)
        modes = artifact._modes(self.actual, manifest['files'], receipt['candidate_modes'])
        data = dict(run_id=self.run_id, delivery_id=self.run_id, task_sha256=receipt['task_sha256'],
            result_sha256=receipt['result_sha256'], delivery_receipt_sha256=sealed.receipt_sha256,
            check_id=view['check_id'], reviewed_patch_sha256=receipt['patch_sha256'], confirmed=True,
            apply_base_source_sha256=receipt['source_manifest_sha256'], applied_manifest_sha256=digest(manifest),
            applied_modes_sha256=digest(modes), acceptance_root=str(self.actual),
            difference_reason='主控自行補正' if changed else '', tests=[self.plan[0] | dict(exit_code=result.returncode,
                stdout_sha256=sha256(result.stdout).hexdigest(), stderr_sha256=sha256(result.stderr).hexdigest(),
                stdout_path=str(out), stderr_path=str(err))])
        return self.write('evidence.json', data), data

    def decision_document(self, accepted):
        verified = next((e['payload'] for e in reversed(self.service.history(self.run_id)) if e['kind'] == 'verified'), {})
        return dict(operation_id='decision', delivery_id=self.run_id, decision='accept' if accepted else 'reject',
            verification_receipt_sha256=verified.get('verification_receipt_sha256') if accepted else None,
            reason='使用者最終決定', approved_via='codex_prompt', decision_ref='chat:final-reply')

    def decide(self, accepted=True, **changes):
        document = self.decision_document(accepted) | changes
        return self.service.decide(self.run_id, self.write('decision.json', document), accepted=accepted)

    def test_patch_over_limit_survives_locked_scratch_and_later_cleanup(self):
        self.prepare(limits=artifact.DeliveryLimits(max_patch_bytes=1))
        cleanup_now = TemporaryDirectory.cleanup
        attempts = []
        held = []

        def busy(folder):
            path = Path(folder.name)
            if path.parent.name == 'collector':
                attempts.append(path)
                held.append(folder)
                raise PermissionError('in use')
            cleanup_now(folder)

        with patch.object(TemporaryDirectory, 'cleanup', busy), self.assertRaisesRegex(LedgerError, '補丁大小超過上限') as caught:
            FakeAdapter(payload={}).dispatch_delivery(self.manager, self.grant, self.run_id, edit_plan='toy-update')
        self.assertEqual(caught.exception.code, 30)
        self.assertGreater(len(attempts), 1)
        self.assertEqual(self.ledger.get_run(self.run_id)['state'], 'FAILED')
        self.assertFalse(self.service._find(self.run_id))
        self.assertFalse(list(self.snapshot.control.parent.rglob('SEALED')))
        self.now += timedelta(days=3)
        self.assertEqual(cleanup(self.manager, self.config, apply=True)['runs'][0]['action'], 'deleted')
        self.assertFalse(attempts[0].exists())
        held[0].cleanup()

    def test_e1_core_export_verify_accept_idempotent_and_busy(self):
        result = self.dispatch()
        self.assertEqual((result['state'], result['gate'], result['execution_complete']), ('DELIVERED', 'ready', True))
        self.assertTrue(result['verification_pending'])
        before = artifact.verify_delivery(self.service.journal._seal(self.service.show(self.run_id)))
        (self.snapshot.workspace / 'answer.txt').write_bytes(b'late worker edit\n')
        self.assertEqual(self.service.collect(self.run_id)['delivery']['receipt_sha256'], result['delivery']['receipt_sha256'])
        self.assertEqual(self.service.verify(self.run_id)['state'], 'DELIVERED')
        path, data = self.evidence()
        data.pop('difference_reason')  # Only controller changes require an explanation.
        path = self.write('evidence.json', data)
        delivered_at = self.ledger.get_run(self.run_id)['finished_at']
        self.assertEqual(self.service.verify(self.run_id, path)['state'], 'SUCCEEDED')
        self.assertEqual(self.ledger.get_run(self.run_id)['finished_at'], delivered_at)
        # Source integration after verify is allowed before final acceptance.
        (self.repo / 'answer.txt').write_bytes(b'42\n')
        self.assertEqual(self.decide()['acceptance_status'], 'ACCEPTED')
        self.assertEqual(self.decide()['acceptance_status'], 'ACCEPTED')
        with self.assertRaises(LedgerError):
            self.decide(reason='changed operation contents')
        self.assertEqual(self.ledger.get_grant(self.grant)['used_dispatches'], 1)

    def test_delivered_is_not_busy_and_cleanup_keeps_assets(self):
        self.dispatch()
        delivered = self.run_id
        self.now += timedelta(days=3)
        report = cleanup(self.manager, self.config, apply=True)
        self.assertEqual(report['runs'][0]['action'], 'keep')
        self.assertTrue(self.snapshot.workspace.exists())
        self.prepare()
        self.ledger.check_and_reserve(self.grant, self.run_id, repo_root=self.repo, template='delegate-implement',
            adapter='fake', model='toy', effort='low', workspace_kind='disposable_worktree',
            workspace_path=self.snapshot.workspace, task_sha256=sha256(self.task).hexdigest(), timeout_seconds=30)
        self.assertEqual(self.ledger.get_run(delivered)['state'], 'DELIVERED')

    def test_e2_blocked_export_returns_only_findings_then_reject(self):
        self.assertEqual(self.dispatch(modules=True)['gate'], 'blocked')
        output = self.root / 'blocked.patch'
        report = self.service.export(self.run_id, output)
        self.assertEqual(set(report), {'exit_code', 'findings'})
        self.assertEqual(report['exit_code'], 30)
        self.assertEqual(len(report['findings']), 2)
        self.assertFalse(output.exists())
        self.assertEqual(self.decide(False)['acceptance_status'], 'REJECTED')
        with self.assertRaises(LedgerError):
            self.decide()
        self.assertEqual(dw.check_source(self.snapshot), self.original_source)

    def test_e3_full_override_then_verify_accept(self):
        self.dispatch(modules=True)
        ids = [f['id'] for f in self.service.show(self.run_id)['findings']]
        for changes in ({'finding_ids': ids[:1]}, {'check_id': 'old'}, {'policy_sha256': '0' * 64},
                        {'input_digests': {'diff': '0' * 64}}, {'decision_ref': 'card:old'}):
            with self.subTest(changes=changes), self.assertRaises(LedgerError):
                self.override(changes=changes)
        self.assertTrue(self.override()['override_applied'])
        path, _ = self.evidence()
        self.assertEqual(self.service.verify(self.run_id, path)['state'], 'SUCCEEDED')
        with self.assertRaises(LedgerError):
            self.decide(decision_ref=self.ledger.get_grant(self.grant)['card_id'])
        self.assertEqual(self.decide()['acceptance_status'], 'ACCEPTED')
        with self.assertRaises(LedgerError):
            self.decide(False)

    def test_e4_partial_cannot_be_collected_resolve_cleanup_without_linked_git(self):
        self.assertEqual(self.dispatch(edit_plan='partial')['state'], 'COLLECTING')
        self.assertIsNone(self.service._find(self.run_id))
        self.assertEqual(self.service.resolve(self.run_id, action='mark_failed', reason='半成品')['state'], 'FAILED')
        self.now += timedelta(days=3)
        with patch('mah.cleanup._linked_worktree_of', side_effect=AssertionError('directory is not worktree')):
            report = cleanup(self.manager, self.config, apply=True)
        self.assertEqual(report['runs'][0]['action'], 'deleted', report)
        self.assertFalse(self.snapshot.workspace.exists())
        self.assertTrue((self.repo / '.git').is_dir())
        self.assertEqual(self.ledger.get_grant(self.grant)['used_dispatches'], 1)

    def test_v1_same_policy_checker_repair_and_new_check_invalidates_override(self):
        self.set_mode('error')
        self.assertEqual(self.dispatch(modules=True)['gate'], 'blocked')
        old = self.service.show(self.run_id)['check_id']
        with self.assertRaises(LedgerError):
            self.override()
        self.set_mode('clean')
        view = self.service.check(self.run_id)
        self.assertEqual(view['gate'], 'ready')
        self.assertNotEqual(view['check_id'], old)
        self.assertFalse(view['override_applied'])

    def test_v2_selected_base_drift_invalidates_and_fails_run(self):
        self.dispatch()
        (self.repo / 'answer.txt').write_bytes(b'drift\n')
        with self.assertRaises(LedgerError):
            self.service.export(self.run_id, self.root / 'stale.patch')
        self.assertEqual(self.service.show(self.run_id)['validity'], 'stale')
        self.assertEqual(self.ledger.get_run(self.run_id)['state'], 'FAILED')
        self.assertEqual(self.service.history(self.run_id)[-1]['kind'], 'invalidated')
        self.assertEqual(self.decide(False)['acceptance_status'], 'REJECTED')

    def test_v3_seal_started_and_preverify_recovery(self):
        self.prepare()
        original = self.service.journal.seal
        with patch('mah.delivery_service.DeliveryLedger.seal', side_effect=RuntimeError('after filesystem seal')):
            with self.assertRaises(RuntimeError):
                FakeAdapter(payload={}).dispatch_delivery(self.manager, self.grant, self.run_id)
        self.assertIsNone(self.service._find(self.run_id))
        # Reentry uses the already sealed artifact even if the Worker changes afterwards.
        (self.snapshot.workspace / 'answer.txt').write_bytes(b'late\n')
        with patch.object(DeliveryService, 'check', side_effect=RuntimeError('after ledger seal')):
            with self.assertRaises(RuntimeError):
                self.service.collect(self.run_id)
        append = self.service.journal.append
        def crash_started(*args, **kwargs):
            saved = append(*args, **kwargs)
            if kwargs['kind'] == 'check_started':
                raise RuntimeError('after check_started')
            return saved
        with patch.object(self.service.journal, 'append', side_effect=crash_started), self.assertRaises(RuntimeError):
            self.service.resolve(self.run_id)
        self.service = DeliveryService(self.manager)
        self.assertEqual(self.service.resolve(self.run_id)['state'], 'DELIVERED')
        path, _ = self.evidence()
        with patch.object(self.service, '_append', side_effect=RuntimeError('before verified event')):
            with self.assertRaises(RuntimeError):
                self.service.verify(self.run_id, path)
        self.assertEqual(DeliveryService(self.manager).verify(self.run_id, path)['state'], 'SUCCEEDED')

    def test_v4_actual_controller_tree_may_differ(self):
        self.dispatch()
        path, _ = self.evidence(changed=True)
        self.assertEqual(self.service.verify(self.run_id, path)['state'], 'SUCCEEDED')
        receipt = validator.decode_json((self.manager.root / self.run_id / 'verification' /
            sha256(path.read_bytes()).hexdigest() / 'verification.receipt.json').read_bytes())
        candidate = artifact.verify_delivery(self.service.journal._seal(self.service.show(self.run_id)))
        self.assertNotEqual(receipt['actual_tree'], candidate['candidate_tree'])
        self.assertIn('controller.txt', receipt['actual_manifest']['files'])
        self.assertEqual(self.decide()['acceptance_status'], 'ACCEPTED')

    def assert_malformed_documents_refused(self, document, call):
        history = self.service.history(self.run_id)
        run = dict(self.ledger.get_run(self.run_id))
        for key, value in document.items():
            wrong_type = [] if isinstance(value, bool) else False
            for malformed in ({k: v for k, v in document.items() if k != key}, document | {key: wrong_type}):
                with self.subTest(field=key, missing=key not in malformed), self.assertRaisesRegex(LedgerError, '[一-龥]'):
                    call(self.write('malformed.json', malformed))
        self.assertEqual(self.service.history(self.run_id), history)
        self.assertEqual(dict(self.ledger.get_run(self.run_id)), run)

    def test_override_rejects_each_missing_or_mistyped_field_without_writes(self):
        self.set_mode('high')
        self.dispatch(modules=True)
        self.assert_malformed_documents_refused(self.override_document(),
                                               lambda path: self.service.override(self.run_id, path))
        self.assertEqual(self.service.show(self.run_id)['gate'], 'blocked')

    def test_decide_rejects_each_missing_or_mistyped_field_without_writes(self):
        self.dispatch()
        document = self.decision_document(False)
        self.assert_malformed_documents_refused(document,
                                               lambda path: self.service.decide(self.run_id, path, accepted=False))

    def test_verify_rejects_wrong_hash_and_exact_test_identity(self):
        self.dispatch()
        _, data = self.evidence()
        for key in ('delivery_id', 'reviewed_patch_sha256', 'delivery_receipt_sha256', 'apply_base_source_sha256'):
            wrong = dict(data, **{key: 'wrong'})
            with self.subTest(key=key), self.assertRaises(LedgerError):
                self.service.verify(self.run_id, self.write('wrong.json', wrong))
        for key, value in [('argv', TOY_TEST + ['extra']), ('cwd_relative', 'other'), ('environment_policy_sha256', '0' * 64)]:
            wrong = deepcopy(data)
            wrong['tests'][0][key] = value
            with self.subTest(key=key), self.assertRaises(LedgerError):
                self.service.verify(self.run_id, self.write('wrong-test.json', wrong))
        self.assertFalse((self.manager.root / self.run_id / 'verification').exists())

    def test_verify_rejects_malformed_evidence_before_observing_stale_source(self):
        self.dispatch()
        _, data = self.evidence()
        del data['difference_reason']
        (self.repo / 'answer.txt').write_bytes(b'stale\n')
        verify = lambda path: self.service.verify(self.run_id, path)
        self.assert_malformed_documents_refused(data, verify)
        self.assert_malformed_documents_refused(data['tests'][0],
            lambda path: verify(self.write('nested.json', data | {'tests': [json.loads(path.read_bytes())]})))
        for test in (None, [], {'test_id': []}):
            with self.subTest(test=test), self.assertRaisesRegex(LedgerError, '測試證據'):
                verify(self.write('test-entry.json', data | {'tests': [test]}))
        self.assertFalse((self.manager.root / self.run_id / 'verification').exists())

    def test_final_decisions_reject_card_and_grant_references(self):
        self.dispatch()
        path, _ = self.evidence()
        self.service.verify(self.run_id, path)
        history = self.service.history(self.run_id)
        for accepted in (False, True):
            for prefix in ('card:', 'grant:', 'CARD:', 'GRANT:'):
                with self.subTest(accepted=accepted, prefix=prefix), self.assertRaisesRegex(LedgerError, '派工卡或授權'):
                    self.decide(accepted, decision_ref=prefix + 'previous-consent')
        self.assertEqual(self.service.history(self.run_id), history)
        self.assertEqual(self.service.result(self.run_id)['acceptance_status'], 'PENDING')

    def test_verify_evidence_location_size_and_links_are_refused(self):
        self.dispatch()
        path, data = self.evidence()
        for root in (self.repo, self.snapshot.workspace, self.snapshot.control.parent):
            target = root / 'evidence.json'
            target.write_bytes(path.read_bytes())
            with self.assertRaises((LedgerError, validator.ProtocolError)):
                self.service.verify(self.run_id, target)
            with self.assertRaises((LedgerError, validator.ProtocolError)):
                self.service.verify(self.run_id, root / '..' / root.name / 'evidence.json')
            target.unlink()
        with self.assertRaises(LedgerError):
            self.service.verify(self.run_id, self.write('large.json', {'pad': 'x' * 65536}))
        linked = self.root / 'linked.json'
        try:
            linked.symlink_to(path)
        except OSError:
            # Windows directory junction still exercises an ancestor reparse check.
            import _winapi
            directory = self.root / 'links'
            directory.mkdir()
            (directory / 'evidence.json').write_bytes(path.read_bytes())
            linked = self.root / 'junction'
            _winapi.CreateJunction(str(directory), str(linked))
            linked /= 'evidence.json'
        with self.assertRaises((LedgerError, validator.ProtocolError)):
            self.service.verify(self.run_id, linked)

    def test_confirmed_false_fails_without_refund(self):
        self.dispatch()
        _, data = self.evidence()
        self.assertEqual(self.service.verify(self.run_id, self.write('failed.json', data | {'confirmed': False}))['state'], 'FAILED')
        self.assertEqual(self.ledger.get_grant(self.grant)['used_dispatches'], 1)

    def test_failed_test_fails_and_corrupt_log_rejected(self):
        self.dispatch()
        _, data = self.evidence()
        broken = deepcopy(data)
        broken['tests'][0]['stdout_sha256'] = '0' * 64
        with self.assertRaises(LedgerError):
            self.service.verify(self.run_id, self.write('log-corrupt.json', broken))
        data['tests'][0]['exit_code'] = 1
        self.assertEqual(self.service.verify(self.run_id, self.write('failed-test.json', data))['state'], 'FAILED')

    def test_pending_launched_check_does_not_unlock(self):
        self.dispatch()
        append = self.service.journal.append
        def crash(*args, **kwargs):
            result = append(*args, **kwargs)
            if kwargs['kind'] == 'check_started':
                folder = self.manager.root / self.run_id / 'checks' / (kwargs['payload']['check_id'] + '.pending')
                folder.mkdir()
                (folder / 'LAUNCHED').write_bytes(b'1')
                raise RuntimeError('checker may still be alive')
            return result
        with patch.object(self.service.journal, 'append', side_effect=crash), self.assertRaises(RuntimeError):
            self.service.check(self.run_id)
        with self.assertRaises(LedgerError):
            self.service.resolve(self.run_id)
        with self.assertRaises(LedgerError) as blocked:
            self.service.check(self.run_id)
        self.assertEqual(blocked.exception.code, 30)
        self.assertEqual(self.service.export(self.run_id, self.root / 'pending.patch'), dict(exit_code=30, findings=[]))

    def test_export_rechecks_latest_gate_after_source_observation(self):
        self.dispatch()
        original = self.service._observe
        def newer_check(delivery_id, **kwargs):
            observed = original(delivery_id, **kwargs)
            started = next(e['payload'] for e in self.service.history(delivery_id) if e['kind'] == 'check_started')
            fields = {k: v for k, v in started.items() if k not in {'schema_version', 'receipt_sha256'}}
            fields.update(check_id='concurrent-check', predecessor_seq=self.service.show(delivery_id)['seq'])
            self.service._append(delivery_id, 'check_started', fields)
            return observed
        output = self.root / 'old-gate.patch'
        with patch.object(self.service, '_observe', side_effect=newer_check):
            self.assertEqual(self.service.export(self.run_id, output)['exit_code'], 30)
        self.assertFalse(output.exists())

    def test_shared_transition_refuses_legacy_delegate_success(self):
        self.dispatch(edit_plan='partial')
        with self.assertRaises(LedgerError):
            self.ledger.transition(self.run_id, 'COLLECTING', 'SUCCEEDED')
        self.assertEqual(self.ledger.get_run(self.run_id)['state'], 'COLLECTING')

    def test_no_change_fails_without_creating_delivery(self):
        with self.assertRaises(LedgerError):
            self.dispatch(edit_plan='no-change')
        self.assertEqual(self.ledger.get_run(self.run_id)['state'], 'FAILED')
        self.assertIsNone(self.service._find(self.run_id))

    def test_resolve_delivered_allows_retained_directory_cleanup(self):
        self.dispatch()
        self.assertEqual(self.service.resolve(self.run_id, action='mark_failed', reason='放棄交付')['state'], 'FAILED')
        self.now += timedelta(days=3)
        with patch('mah.cleanup._linked_worktree_of', side_effect=AssertionError('directory is not worktree')):
            report = cleanup(self.manager, self.config, apply=True)
        self.assertEqual(report['runs'][0]['action'], 'deleted')
        self.assertEqual(self.ledger.get_grant(self.grant)['used_dispatches'], 1)

    def test_reject_partial_without_delivery_is_explicit_and_idempotent(self):
        self.dispatch(edit_plan='partial')
        document = self.decision_document(False) | {'delivery_id': None}
        decide = lambda path: self.service.decide(self.run_id, path, accepted=False)
        self.assert_malformed_documents_refused(document, decide)
        for prefix in ('card:', 'grant:'):
            with self.subTest(prefix=prefix), self.assertRaisesRegex(LedgerError, '派工卡或授權'):
                decide(self.write('prefixed.json', document | {'decision_ref': prefix + 'previous-consent'}))
        decision = self.write('reject.json', document)
        self.assertEqual(self.service.decide(self.run_id, decision, accepted=False)['state'], 'FAILED')
        self.assertEqual(self.service.decide(self.run_id, decision, accepted=False)['acceptance_status'], 'REJECTED')
        self.assertEqual(self.ledger.get_grant(self.grant)['used_dispatches'], 1)

    def test_bound_policy_cannot_change_and_git_file_work_does_not_hold_writer_lock(self):
        original_git, original_inventory = dw._git, dw.inventory
        def unlocked(function):
            def checked(*args, **kwargs):
                with transaction(self.ledger.database):
                    pass
                return function(*args, **kwargs)
            return checked
        with patch.object(dw, '_git', side_effect=unlocked(original_git)), \
             patch.object(dw._Blobs, 'read', unlocked(dw._Blobs.read)), patch.object(dw, 'inventory', side_effect=unlocked(original_inventory)):
            self.dispatch()
            self.service.export(self.run_id, self.root / 'outside-lock.patch')
            path, _ = self.evidence()
            self.assertEqual(self.service.verify(self.run_id, path)['state'], 'SUCCEEDED')
        # Changing both copies still cannot change the approved card hash.
        with transaction(self.ledger.database) as db:
            card = db.execute('SELECT content_json,card_id FROM cards JOIN grants USING(card_id) WHERE grant_id=?', (self.grant,)).fetchone()
            value = json.loads(card[0])
            value['delivery_scope']['policy']['modules'] = []
            value['delivery_scope']['policy']['kind'] = 'worktree'
            db.execute('UPDATE cards SET content_json=? WHERE card_id=?', (json.dumps(value), card[1]))
        with self.assertRaises(LedgerError):
            self.service.check(self.run_id)

    def test_disabled_delegate_targets_refused_at_card_approval_reserve_launch(self):
        self.prepare()
        targets = [('agy-print', 'gemini-4-neon-high'),
                   ('codex-exec', 'gpt-6.2-sol'), ('openai-api', 'ollama:toy'),
                   ('gui-terra', 'gpt-6.1-terra'), ('agy-print', 'gemini-pro-orchestrator')]
        grant = self.ledger.get_grant(self.grant)
        original_card = self.ledger.get_card(grant['card_id'])
        for adapter, model in targets:
            with self.subTest(adapter=adapter, model=model, stage='card'), self.assertRaises(LedgerError):
                self.ledger.create_card('real-' + uuid4().hex, repo_root=self.repo, task_key='real', trigger_ids=['T5'],
                    prepare_mode='explicit', allowed_templates=['delegate-implement'],
                    allowed_targets=[dict(adapter=adapter, model=model, effort_max='low')], max_dispatches=1, ttl_minutes=10)
            legacy = json.loads(original_card['content_json'])
            legacy['allowed_targets'] = [dict(adapter=adapter, model=model, effort_max='low')]
            text = json.dumps(legacy)
            with transaction(self.ledger.database) as db:
                db.execute("UPDATE cards SET status='PROPOSED',content_json=?,content_sha256=? WHERE card_id=?",
                           (text, sha256(text.encode()).hexdigest(), grant['card_id']))
            with self.subTest(adapter=adapter, model=model, stage='approve'), self.assertRaises(LedgerError):
                self.ledger.approve(grant['card_id'], sha256(text.encode()).hexdigest(), via='codex_prompt')
            with transaction(self.ledger.database) as db:
                db.execute("UPDATE cards SET status='APPROVED',content_json=?,content_sha256=? WHERE card_id=?",
                           (original_card['content_json'], original_card['content_sha256'], grant['card_id']))
            with self.subTest(adapter=adapter, model=model, stage='reserve'), self.assertRaises(LedgerError):
                self.ledger.check_and_reserve(self.grant, self.run_id, repo_root=self.repo, template='delegate-implement',
                    adapter=adapter, model=model, effort='low', workspace_kind='disposable_worktree',
                    workspace_path=self.snapshot.workspace, task_sha256=sha256(self.task).hexdigest(), timeout_seconds=30)
        self.ledger.check_and_reserve(self.grant, self.run_id, repo_root=self.repo, template='delegate-implement',
            adapter='fake', model='toy', effort='low', workspace_kind='disposable_worktree',
            workspace_path=self.snapshot.workspace, task_sha256=sha256(self.task).hexdigest(), timeout_seconds=30)
        self.manager.prepare(self.run_id, self.task)
        for adapter, model in targets:
            with transaction(self.ledger.database) as db:
                db.execute('UPDATE runs SET adapter=? WHERE run_id=?', (adapter, self.run_id))
            with self.subTest(adapter=adapter, model=model, stage='launch'), self.assertRaises(LedgerError):
                self.manager.claim_launch(self.run_id, invocation=b'{}')

    def test_replay_accept_without_verification_and_succeeded_resolve_refused(self):
        self.dispatch()
        with self.assertRaises(LedgerError):
            self.service.collect(self.run_id, replay_output=True)
        with self.assertRaises(LedgerError):
            self.decide()
        path, _ = self.evidence()
        self.service.verify(self.run_id, path)
        with self.assertRaises(LedgerError):
            self.service.resolve(self.run_id, action='mark_failed', reason='too late')

    def test_cleanup_link_replacement_stops_and_preserves_canary(self):
        self.dispatch(edit_plan='partial')
        self.service.resolve(self.run_id, action='mark_failed', reason='fixture')
        self.now += timedelta(days=3)
        outside = self.root / 'canary'
        outside.mkdir()
        (outside / 'answer.txt').write_bytes(b'keep')
        real = dw.cleanup_snapshot
        def replace(binding, **kwargs):
            for child in binding.workspace.iterdir():
                child.unlink()
            if os.name == 'nt':
                import _winapi
                _winapi.CreateJunction(str(outside), str(binding.workspace / 'link'))
            else:
                (binding.workspace / 'link').symlink_to(outside, target_is_directory=True)
            return real(binding, **kwargs)
        with patch.object(dw, 'cleanup_snapshot', side_effect=replace):
            report = cleanup(self.manager, self.config, apply=True)
        self.assertEqual(report['runs'][0]['action'], 'keep')
        self.assertEqual((outside / 'answer.txt').read_bytes(), b'keep')

    def test_cli_only_routes_delegate_and_parses_new_interfaces(self):
        self.dispatch()
        args = cli.parser().parse_args(['delivery', 'export', self.run_id, '--output', str(self.root / 'cli.patch')])
        self.assertEqual(self.service.command(args)[1], 0)
        self.assertEqual(cli.parser().parse_args(['accept', self.run_id, '--decision-file', 'decision.json']).decision_file, Path('decision.json'))
        self.assertEqual(cli.parser().parse_args(['delivery', 'check', self.run_id]).action, 'check')

    def test_cli_collect_blocked_is_zero_but_export_is_thirty(self):
        self.dispatch(modules=True)
        config = SimpleNamespace(database=self.ledger.database, warnings=[], ledger_limits=self.ledger.limits,
                                 values={'limits': {'max_result_summary_chars': 2000}})
        with patch.object(cli, 'load_config', return_value=config), patch.object(cli, 'create_adapter', side_effect=AssertionError('real adapter')):
            output = StringIO()
            with redirect_stdout(output), redirect_stderr(StringIO()):
                code = cli.main(['collect', self.run_id])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output.getvalue())['gate'], 'blocked')
            output = StringIO()
            with redirect_stdout(output), redirect_stderr(StringIO()):
                code = cli.main(['delivery', 'export', self.run_id, '--output', str(self.root / 'cli-blocked.patch')])
            self.assertEqual(code, 30)
            self.assertEqual(set(json.loads(output.getvalue())), {'exit_code', 'findings'})


if __name__ == '__main__':
    unittest.main()
