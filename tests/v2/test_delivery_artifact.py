"""Delivery fixtures: real contained toy processes, raw bytes, no models or network."""
from dataclasses import asdict, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from mah import delegate_workspace as dw, delivery_artifact as da
from mah.ledger import LedgerError
from mah.process_identity import probe_process
from mah.delivery_protocol import process_scope

WORKER = r'''
import json, pathlib, sys
if sys.argv[2] == 'gated' and sys.stdin.buffer.read(1) != b'1':
    raise SystemExit(125)
root = pathlib.Path(sys.argv[1])
for name, value in json.loads(sys.argv[3]).items():
    target = root / name
    if value is None:
        target.unlink()
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(bytes.fromhex(value))
print('done')
'''


def digest(raw):
    return sha256(raw).hexdigest()


class DeliveryArtifactTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'source'
        self.repo.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.name', 'Delivery Fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.git('config', 'core.autocrlf', 'false')
        self.put('a.txt', b'before\n')
        self.put('context.txt', b'read only\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'base')
        self.task = b'Edit the named toy files.\n'

    def git(self, *args, data=None):
        result = subprocess.run(['git', '-C', str(self.repo), *args], input=data,
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', 'replace'))
        return result.stdout

    def put(self, name, raw, root=None):
        path = (root or self.repo) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        return path

    def prepare(self, *, reads=('a.txt', 'context.txt'), writes=None, limits=None):
        if writes is None:
            writes = [{'path': 'a.txt', 'action': 'modify'}]
        self.snapshot = dw.prepare_snapshot(self.repo, 'run-' + uuid4().hex, reads, writes,
                                            worktree_root=self.root / 'workers', runs_root=self.root / 'runs')
        self.run = {'run_id': self.snapshot.run_id, 'task_sha256': digest(self.task),
                    'card_sha256': '1' * 64, 'grant_id': 'grant-fixture', 'adapter': 'fake',
                    'model_requested': 'toy', 'permission_profile_sha256': '2' * 64,
                    'delivery_limits': asdict(limits or da.DeliveryLimits())}
        return self.snapshot

    def document(self, name, value=None):
        path = self.snapshot.control.parent / name
        if value is None:
            return json.loads(path.read_bytes())
        path.write_bytes(dw.canonical(value))

    def expected(self):
        root = self.snapshot.control.parent
        return da.ExecutionBinding(*(digest((root / n).read_bytes()) for n in da.EVIDENCE_FILES[:-1]))

    def test_malformed_receipt_and_execution_types_are_always_ledger_errors(self):
        self.prepare()
        self.execute()
        sealed = self.collect()
        original = da.verify_delivery(sealed)
        for document in ({}, [], original | {'files': []}, original | {'roundtrip': None},
                         original | {'base_modes': None}):
            with self.subTest(document_type=type(document).__name__):
                raw = dw.canonical(document)
                (sealed.path / 'delivery.receipt.json').write_bytes(raw)
                checksum = digest(raw)
                (sealed.path / 'SEALED').write_bytes(dw.canonical({'receipt_sha256': checksum}))
                with self.assertRaises(LedgerError):
                    da.verify_delivery(da.SealedDelivery(sealed.run_id, sealed.path, checksum))
        # Missing authorization fields must not escape as KeyError either.
        with self.assertRaises(LedgerError):
            da.collect_candidate({}, self.snapshot, self.expected())

    def bind(self):
        inv = digest((self.snapshot.control.parent / 'invocation.json').read_bytes())
        result_hash = digest((self.snapshot.control.parent / 'result.json').read_bytes())
        capture = self.document('capture.json')
        capture.update(invocation_sha256=inv, result_sha256=result_hash)
        self.document('capture.json', capture)
        capture_hash = digest((self.snapshot.control.parent / 'capture.json').read_bytes())
        done = self.document('DONE')
        done.update(invocation_sha256=inv, capture_sha256=capture_hash, result_sha256=result_hash)
        self.document('DONE', done)
        process = self.document('process.receipt.json')
        process.update(invocation_sha256=inv, capture_sha256=capture_hash)
        self.document('process.receipt.json', process)
        self.binding = self.expected()
        return self.binding

    def execute(self, edits=None, changed=None):
        if edits is None:
            edits = {'a.txt': b'after\n'}
        plan = json.dumps({p: None if raw is None else raw.hex() for p, raw in edits.items()})
        argv = [sys.executable, '-I', '-B', '-c', WORKER, str(self.snapshot.workspace)]
        environment = {k: os.environ[k] for k in ('SystemRoot',) if k in os.environ}
        if os.name == 'nt':
            with process_scope.WindowsJob() as job:
                process = subprocess.Popen([*argv, 'gated', plan], env=environment, stdin=subprocess.PIPE,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                self.addCleanup(lambda: process.poll() is None and process.kill())
                state, identity = probe_process(process.pid)
                self.assertEqual(state, 'alive')
                job.assign(process.pid)
                stdout, stderr = process.communicate(b'1', timeout=15)
                job.stop()  # Real Job accounting must report zero active processes.
            containment = 'windows-job'
        else:
            launcher = [sys.executable, '-I', '-B', process_scope.__file__, *argv, 'ungated', plan]
            process = subprocess.Popen(launcher, env=environment, stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.addCleanup(lambda: process.poll() is None and process.kill())
            state, identity = probe_process(process.pid)
            self.assertEqual(state, 'alive')
            process.stdin.write(b'1')
            process.stdin.flush()
            process.wait(timeout=15)
            process.stdin.close()
            stdout, stderr = process.stdout.read(), process.stderr.read()
            process.stdout.close()
            process.stderr.close()
            containment = 'linux-subreaper'  # Launcher returns only after reaping descendants.
        self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual(stdout, b'done\r\n' if os.name == 'nt' else b'done\n')
        self.assertFalse(stderr)
        authorization = {k: self.run[k] for k in ('run_id', 'task_sha256', 'card_sha256', 'grant_id',
                                                  'adapter', 'model_requested', 'permission_profile_sha256')}
        authorization.update(limits=self.run['delivery_limits'], snapshot_receipt_sha256=self.snapshot.receipt_sha256)
        common = {'run_id': self.run['run_id'], 'task_sha256': self.run['task_sha256']}
        self.document('invocation.json', common | {'template': 'delegate-implement',
            'workspace_path': str(self.snapshot.workspace), 'workspace_format': 'directory-v1',
            'snapshot_receipt_sha256': self.snapshot.receipt_sha256,
            'authorization_sha256': digest(dw.canonical(authorization))})
        self.document('result.json', {'schema_version': '2.0', 'run_id': self.run['run_id'],
            'template': 'delegate-implement', 'status': 'completed', 'summary': 'toy result',
            'blocked_reason': None, 'open_questions': [], 'template_payload': {
                'changed_files': list(edits) if changed is None else changed, 'commands_run': [], 'notes': ''}})
        self.document('capture.json', common | {'exit_code': process.returncode, 'termination': 'exited',
            'capture_complete': True, 'timed_out': False, 'rate_limited': False, 'cancelled': False,
            'partial': False, 'truncated': False, 'command_violation': False})
        self.document('DONE', {'run_id': self.run['run_id']})
        self.document('process.receipt.json', common | {'owner_identity': {
            'pid': process.pid, 'creation_identity': identity}, 'containment': containment,
            'tree_empty': True, 'capture_complete': True})
        (self.snapshot.control.parent / 'task.md').write_bytes(self.task)
        return self.bind()

    def collect(self):
        return da.collect_candidate(self.run, self.snapshot, self.binding)

    def rejected(self, text=None):
        with self.assertRaisesRegex(LedgerError, text or '.'):
            self.collect()
        final = self.snapshot.control.parent / 'delivery' / self.snapshot.run_id
        self.assertFalse(final.exists())

    @unittest.skipUnless(os.name == 'nt', 'Windows alternate data streams')
    def test_collection_checks_streams_on_changed_and_unchanged_workspace_files(self):
        self.prepare()
        self.execute()
        for name in ('a.txt', 'context.txt'):
            stream = Path(str(self.snapshot.workspace / name) + ':metadata')
            stream.write_bytes(b'alternate content')
            with self.subTest(file=name):
                self.rejected('ADS')
            stream.unlink()
        self.assertTrue(da.verify_delivery(self.collect())['complete'])

    def test_real_worker_create_modify_delete_unicode_bom_crlf_and_source_unchanged(self):
        self.put('remove.txt', b'old\n')
        self.prepare(reads=['a.txt', 'context.txt', 'remove.txt'], writes=[
            {'path': 'a.txt', 'action': 'modify'}, {'path': 'remove.txt', 'action': 'delete'},
            {'path': '範例/中文 檔案.txt', 'action': 'create'}])
        before = {str(p.relative_to(self.repo)): digest(p.read_bytes()) for p in self.repo.rglob('*') if p.is_file()}
        self.execute({'a.txt': b'after\r\n', 'remove.txt': None,
                      '範例/中文 檔案.txt': '\ufeff新內容\r\n'.encode()})
        sealed = self.collect()
        receipt = da.verify_delivery(sealed)
        self.assertEqual([c['action'] for c in receipt['changes']], ['modify', 'delete', 'create'])
        self.assertIn(b'+after\r\n', (sealed.path / 'artifact.patch').read_bytes())
        self.assertIn(b'\\', (sealed.path / 'artifact.patch').read_bytes())
        self.assertEqual((sealed.path / 'candidate/範例/中文 檔案.txt').read_bytes(), '\ufeff新內容\r\n'.encode())
        self.assertEqual(receipt['candidate_tree'], receipt['roundtrip']['tree'])
        self.assertEqual(receipt['candidate_modes_sha256'], receipt['roundtrip']['modes_sha256'])
        after = {str(p.relative_to(self.repo)): digest(p.read_bytes()) for p in self.repo.rglob('*') if p.is_file()}
        self.assertEqual(before, after)

    def test_changed_files_are_deduplicated_but_not_authoritative(self):
        self.prepare()
        self.execute(changed=['a.txt', 'a.txt'])
        result = self.document('result.json')
        result.update(patch='fake patch', patch_sha256='0' * 64)
        self.document('result.json', result)
        self.bind()
        sealed = self.collect()
        self.assertNotEqual(da.verify_delivery(sealed)['patch_sha256'], '0' * 64)
        self.assertNotEqual((sealed.path / 'artifact.patch').read_bytes(), b'fake patch')

    def test_wrong_changed_files_rejected(self):
        self.prepare()
        self.execute(changed=[])
        self.rejected('changed_files')

    def test_no_change_rejected(self):
        self.prepare()
        self.execute({})
        self.rejected('no_change')

    def test_read_only_edit_rejected(self):
        self.prepare()
        self.execute({'a.txt': b'after\n', 'context.txt': b'altered\n'})
        self.rejected('scope')

    def test_wrong_scope_action_rejected(self):
        self.prepare()
        self.execute({'a.txt': None})
        self.rejected('scope')

    def test_hidden_and_ignored_extra_file_is_not_skipped(self):
        self.put('.gitignore', b'.hidden\n')
        self.prepare()
        self.execute({'a.txt': b'after\n', '.hidden': b'extra\n'})
        self.rejected('scope')

    def test_extra_empty_directory_and_git_metadata_rejected(self):
        for name in ('empty', '.git'):
            with self.subTest(name=name):
                self.prepare()
                self.execute()
                (self.snapshot.workspace / name).mkdir()
                self.rejected()

    def test_private_configuration_and_unsupported_content_rejected(self):
        for name, raw in (('.env', b'fixture\n'), ('a.txt', b'\0'), ('a.txt', b'\xff'),
                          ('a.txt', b'version https://git-lfs.github.com/spec/v1\n'),
                          ('a.txt', b'-----BEGIN PRIVATE KEY-----\n')):
            with self.subTest(name=name, raw=raw):
                self.prepare()
                self.execute({name: raw})
                with self.assertRaises((LedgerError, UnicodeError)):
                    self.collect()

    def test_hardlink_candidate_rejected_and_canary_unchanged(self):
        self.prepare()
        self.execute()
        canary = self.put('canary.txt', b'outside\n', self.root)
        target = self.snapshot.workspace / 'a.txt'
        target.unlink()
        os.link(canary, target)
        self.rejected()
        self.assertEqual(canary.read_bytes(), b'outside\n')

    def test_junction_or_symlink_candidate_rejected(self):
        self.prepare()
        self.execute()
        outside = self.root / 'outside'
        outside.mkdir()
        canary = self.put('canary.txt', b'outside\n', outside)
        alias = self.snapshot.workspace / 'link'
        if os.name == 'nt':
            result = subprocess.run(['cmd', '/c', 'mklink', '/J', str(alias), str(outside)], capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.addCleanup(lambda: alias.exists() and alias.rmdir())
        else:
            alias.symlink_to(outside, target_is_directory=True)
            self.addCleanup(lambda: alias.is_symlink() and alias.unlink())
        self.rejected()
        self.assertEqual(canary.read_bytes(), b'outside\n')

    def test_selected_source_drift_rejected(self):
        self.prepare()
        self.execute()
        self.put('a.txt', b'user edit\n')
        self.rejected('stale')

    def test_index_tree_drift_rejected(self):
        self.prepare()
        self.execute()
        oid = self.git('hash-object', '-w', '--stdin', data=b'staged\n').decode().strip()
        self.git('update-index', '--cacheinfo', '100644', oid, 'a.txt')
        self.rejected('stale')

    def test_unselected_source_bytes_are_not_a_full_repo_guard(self):
        self.prepare()
        self.execute()
        self.put('unselected.txt', b'independent user edit\n')
        self.assertTrue(da.verify_delivery(self.collect())['complete'])

    def test_base_tamper_rejected(self):
        self.prepare()
        self.execute()
        (self.snapshot.control / 'base/a.txt').write_bytes(b'tampered\n')
        self.rejected('base')

    def test_worker_change_during_copy_retains_unsealed_diagnostics(self):
        self.prepare()
        self.execute()
        original = da._copy
        def copy(*args):
            original(*args)
            if args[1].name == 'candidate':
                (self.snapshot.workspace / 'a.txt').write_bytes(b'late edit\n')
        with patch.object(da, '_copy', side_effect=copy):
            self.rejected('changed during')
        pending = self.snapshot.control.parent / '.pending' / ('delivery-' + self.snapshot.run_id)
        self.assertTrue(pending.exists())
        self.assertFalse((pending / 'SEALED').exists())

    def test_execution_evidence_bytes_must_match_controller_hashes(self):
        self.prepare()
        self.execute()
        self.document('DONE', {'run_id': 'other'})
        self.rejected('hash mismatch')

    def test_execution_links_and_task_are_bound(self):
        for name, key in (('invocation.json', 'task_sha256'), ('capture.json', 'invocation_sha256'),
                          ('DONE', 'result_sha256'), ('process.receipt.json', 'capture_sha256')):
            with self.subTest(name=name, key=key):
                self.prepare()
                self.execute()
                value = self.document(name)
                value[key] = '0' * 64
                self.document(name, value)
                self.binding = self.expected()
                self.rejected()
        self.prepare()
        self.execute()
        (self.snapshot.control.parent / 'task.md').write_bytes(b'different task\n')
        self.rejected('task')

    def test_partial_and_blocked_seal_but_failed_unknown_status_and_commands_are_rejected(self):
        for status in ('partial', 'blocked', 'failed', 'done', None):
            with self.subTest(status=status):
                self.prepare()
                self.execute()
                result = self.document('result.json')
                result['status'] = status
                self.document('result.json', result)
                self.bind()
                if status in ('partial', 'blocked'):
                    sealed = self.collect()
                    da.verify_delivery(sealed)
                    self.assertEqual(json.loads((sealed.path / 'evidence/result.json').read_bytes())['status'], status)
                else:
                    self.rejected('deliverable')
        self.prepare()
        self.execute()
        result = self.document('result.json')
        result['template_payload']['commands_run'] = [{'cmd': 'echo fake test', 'exit_code': 0, 'summary': ''}]
        self.document('result.json', result)
        self.bind()
        self.rejected('no commands')

    def test_nonzero_timeout_429_cancel_partial_truncation_and_violation_rejected(self):
        for key, value in (('exit_code', 1), ('exit_code', False), ('termination', 'timeout'),
                           ('timed_out', True), ('rate_limited', True), ('cancelled', True),
                           ('partial', True), ('truncated', True), ('command_violation', True),
                           ('capture_complete', False)):
            with self.subTest(key=key, value=value):
                self.prepare()
                self.execute()
                capture = self.document('capture.json')
                capture[key] = value
                self.document('capture.json', capture)
                self.bind()
                self.rejected('execution incomplete')

    def test_containment_observation_cannot_be_missing_or_best_effort(self):
        for key, value in (('tree_empty', False), ('capture_complete', False),
                           ('containment', 'parent-pid-only'), ('owner_identity', {'pid': 0})):
            with self.subTest(key=key):
                self.prepare()
                self.execute()
                process = self.document('process.receipt.json')
                process[key] = value
                self.document('process.receipt.json', process)
                self.bind()
                self.rejected('process-tree')

    def test_authorization_and_run_binding_rejected(self):
        self.prepare()
        self.execute()
        self.run['card_sha256'] = '3' * 64
        self.rejected('authorization')
        self.run['run_id'] = 'other-' + uuid4().hex
        self.rejected('Run/snapshot')

    def test_d6_changed_paths_equal_and_one_over(self):
        for ceiling in (2, 1):
            with self.subTest(ceiling=ceiling):
                self.prepare(writes=[{'path': p, 'action': 'modify'} for p in ('a.txt', 'context.txt')],
                             limits=replace(da.DeliveryLimits(), max_changed_paths=ceiling))
                self.execute({'a.txt': b'after\n', 'context.txt': b'after\n'})
                if ceiling == 2:
                    self.assertEqual(len(da.verify_delivery(self.collect())['changes']), 2)
                else:
                    self.rejected('delivery changed path/after-byte limit exceeded')

    def test_d6_added_plus_deleted_lines_equal_and_one_over(self):
        for ceiling in (2, 1):
            self.prepare(limits=replace(da.DeliveryLimits(), max_changed_lines=ceiling))
            self.execute()
            if ceiling == 2:
                changes = da.verify_delivery(self.collect())['changes']
                self.assertEqual(sum(c['added_lines'] + c['deleted_lines'] for c in changes), 2)
            else:
                self.rejected('現在 1 個檔案共 2 行（新增加刪除），上限 1 行。a.txt \\+1 −1。請減少變更')

    def test_line_limit_names_files_and_a_mere_change_of_line_endings(self):
        lines = b''.join(b'line %d\n' % n for n in range(1001))
        (self.repo / 'context.txt').write_bytes(lines)
        self.prepare(writes=[{'path': p, 'action': 'modify'} for p in ('a.txt', 'context.txt')])
        self.execute({'a.txt': b'after\n', 'context.txt': lines.replace(b'\n', b'\r\n')})
        self.rejected('現在 2 個檔案共 2004 行（新增加刪除），上限 2000 行。'
                      'context.txt \\+1001 −1001（只有換行格式改變）；a.txt \\+1 −1。先把換行格式改回原本的樣子')

    def test_d6_after_file_bytes_equal_and_one_over(self):
        for ceiling in (6, 5):
            self.prepare(limits=replace(da.DeliveryLimits(), max_after_file_bytes=ceiling))
            self.execute()
            if ceiling == 6:
                self.assertTrue(da.verify_delivery(self.collect())['complete'])
            else:
                self.rejected('delivery changed path/after-byte limit exceeded')

    def test_d6_after_total_bytes_equal_and_one_over_excludes_read_only(self):
        for ceiling in (12, 11):
            self.prepare(writes=[{'path': p, 'action': 'modify'} for p in ('a.txt', 'context.txt')],
                         limits=replace(da.DeliveryLimits(), max_after_total_bytes=ceiling))
            self.execute({'a.txt': b'after\n', 'context.txt': b'after\n'})
            if ceiling == 12:
                self.assertEqual(sum(c['after_bytes'] for c in da.verify_delivery(self.collect())['changes']), 12)
            else:
                self.rejected('delivery changed path/after-byte limit exceeded')

    def test_d6_patch_bytes_equal_and_one_over_without_truncation(self):
        self.prepare()
        self.execute()
        exact = da.verify_delivery(self.collect())['patch_bytes']
        for ceiling in (exact, exact - 1):
            self.prepare(limits=replace(da.DeliveryLimits(), max_patch_bytes=ceiling))
            self.execute()
            if ceiling == exact:
                self.assertEqual(da.verify_delivery(self.collect())['patch_bytes'], exact)
            else:
                self.rejected('not truncated')

    def test_fixed_d6_ceilings_cannot_be_increased_or_boolean(self):
        expected = {'max_changed_paths': 20, 'max_changed_lines': 2000, 'max_patch_bytes': 1048576,
                    'max_after_file_bytes': 1048576, 'max_after_total_bytes': 5242880}
        self.assertEqual(asdict(da.DeliveryLimits()), expected)
        for key, maximum in expected.items():
            for bad in (maximum + 1, True, 0):
                with self.subTest(key=key, bad=bad), self.assertRaises(LedgerError):
                    da._limits(replace(da.DeliveryLimits(), **{key: bad}))

    def test_rename_is_delete_plus_create(self):
        self.prepare(writes=[{'path': 'a.txt', 'action': 'delete'}, {'path': 'renamed.txt', 'action': 'create'}])
        self.execute({'a.txt': None, 'renamed.txt': b'before\n'})
        changes = da.verify_delivery(self.collect())['changes']
        self.assertEqual([c['action'] for c in changes], ['delete', 'create'])
        self.assertEqual(sum(c['added_lines'] + c['deleted_lines'] for c in changes), 2)

    def test_mode_only_private_git_roundtrip_counts_one_path_zero_lines(self):
        raw = b'fixture\n'
        self.put('a.txt', raw, self.root / 'base-bytes')
        self.put('a.txt', raw, self.root / 'candidate-bytes')
        manifest = {'files': {'a.txt': dw._entry(raw)}}
        store = da._Git(self.root / 'store')
        before, _ = store.tree(self.root / 'base-bytes', manifest, {'a.txt': '100644'}, 'base')
        after, _ = store.tree(self.root / 'candidate-bytes', manifest, {'a.txt': '100755'}, 'candidate')
        changes = {'a.txt': {}}
        patch_bytes = da._diff(store, before, after, changes, da.DeliveryLimits())
        result = da._roundtrip(self.root / 'independent', self.root / 'base-bytes', manifest, manifest,
                               {'a.txt': '100644'}, {'a.txt': '100755'}, patch_bytes, after)
        self.assertTrue(result['verified'])
        self.assertEqual(changes, {'a.txt': {'added_lines': 0, 'deleted_lines': 0}})

    def test_private_store_has_no_remote_history_or_alternates(self):
        self.prepare()
        self.execute()
        original = da._Git.run
        observations = []
        def observe(store, *args, **kwargs):
            raw = original(store, *args, **kwargs)
            if args[0] == 'commit-tree':
                commit = original(store, 'cat-file', '-p', raw.decode().strip())
                self.assertNotIn(b'\nparent ', b'\n' + commit)
                self.assertEqual(original(store, 'remote'), b'')
                self.assertEqual(original(store, 'rev-parse', '--show-object-format').strip(), b'sha1')
                self.assertFalse((store.store / 'objects/info/alternates').exists())
                observations.append(commit)
            self.assertNotIn(args[0], ('checkout', 'add'))
            return raw
        with patch.object(da._Git, 'run', observe):
            self.collect()
        self.assertEqual(len(observations), 1)

    def test_raw_patch_and_base_commit_are_deterministic(self):
        receipts, patches = [], []
        for _ in range(2):
            self.prepare()
            self.execute()
            sealed = self.collect()
            receipts.append(da.verify_delivery(sealed))
            patches.append((sealed.path / 'artifact.patch').read_bytes())
        self.assertEqual(patches[0], patches[1])
        self.assertEqual(receipts[0]['base_commit'], receipts[1]['base_commit'])
        self.assertEqual(receipts[0]['candidate_tree'], receipts[1]['candidate_tree'])

    def test_hostile_attributes_config_hooks_and_git_environment_do_not_run(self):
        self.put('.gitattributes', b'* text eol=lf filter=trap diff=trap\n')
        marker = self.root / 'trap-ran'
        trap = self.root / 'trap.sh'
        trap.write_text('#!/bin/sh\necho trap > "' + marker.as_posix() + '"\nexit 99\n', encoding='utf-8')
        trap.chmod(0o755)
        command = 'sh "' + trap.as_posix() + '"'
        for key in ('diff.external', 'diff.trap.textconv', 'filter.trap.clean', 'filter.trap.smudge'):
            self.git('config', key, command)
        hook = self.repo / '.git/hooks/post-index-change'
        shutil.copyfile(trap, hook)
        hook.chmod(0o755)
        self.prepare(reads=['a.txt', 'context.txt', '.gitattributes'])
        self.execute({'a.txt': b'after\r\n'})
        poison = {'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'diff.external',
                  'GIT_CONFIG_VALUE_0': command, 'GIT_EXTERNAL_DIFF': command,
                  'GIT_ATTR_SOURCE': 'invalid-tree', 'GIT_DIR': str(self.repo / '.git')}
        with patch.dict(os.environ, poison):
            sealed = self.collect()
        self.assertIn(b'+after\r\n', (sealed.path / 'artifact.patch').read_bytes())
        self.assertFalse(marker.exists())

    def test_roundtrip_mismatch_never_publishes(self):
        self.prepare()
        self.execute()
        original = da._diff
        with patch.object(da, '_diff', side_effect=lambda *args: original(*args).replace(b'+after', b'+wrong')):
            self.rejected('round-trip')

    def test_every_archived_byte_marker_and_receipt_are_bound(self):
        self.prepare()
        self.execute()
        sealed = self.collect()
        receipt = da.verify_delivery(sealed)
        for name in [*receipt['files'], 'delivery.receipt.json', 'SEALED']:
            with self.subTest(name=name):
                path = sealed.path / name
                raw = path.read_bytes()
                path.write_bytes(raw + b' ')
                with self.assertRaises((LedgerError, ValueError)):
                    da.verify_delivery(sealed)
                path.write_bytes(raw)
        self.assertEqual(da.verify_delivery(sealed), receipt)

    def test_extra_archive_file_or_directory_is_rejected(self):
        self.prepare()
        self.execute()
        sealed = self.collect()
        extra = self.put('extra.txt', b'extra', sealed.path)
        with self.assertRaises(LedgerError):
            da.verify_delivery(sealed)
        extra.unlink()
        (sealed.path / 'extra-empty').mkdir()
        with self.assertRaises(LedgerError):
            da.verify_delivery(sealed)

    def test_recollection_reuses_immutable_bytes_without_worker(self):
        self.prepare()
        self.execute()
        sealed = self.collect()
        raw = (sealed.path / 'delivery.receipt.json').read_bytes()
        shutil.rmtree(self.snapshot.workspace)
        self.assertEqual(self.collect(), sealed)
        self.assertEqual((sealed.path / 'delivery.receipt.json').read_bytes(), raw)

    def test_sealed_pending_publication_resumes_without_new_receipt(self):
        self.prepare()
        self.execute()
        original = Path.rename
        def rename(path, target):
            if path.name == 'delivery-' + self.snapshot.run_id:
                raise OSError('simulated publication interruption')
            return original(path, target)
        with patch.object(Path, 'rename', rename), self.assertRaises(OSError):
            self.collect()
        pending = self.snapshot.control.parent / '.pending' / ('delivery-' + self.snapshot.run_id)
        before = (pending / 'delivery.receipt.json').read_bytes()
        sealed = self.collect()
        self.assertEqual((sealed.path / 'delivery.receipt.json').read_bytes(), before)
        self.assertTrue(da.verify_delivery(sealed)['complete'])

    def test_unsealed_pending_is_retained_and_not_overwritten(self):
        self.prepare()
        self.execute()
        pending = self.snapshot.control.parent / '.pending' / ('delivery-' + self.snapshot.run_id)
        pending.mkdir(parents=True)
        diagnostic = self.put('diagnostic.txt', b'original', pending)
        self.rejected('incomplete pending')
        self.assertEqual(diagnostic.read_bytes(), b'original')

    def test_all_deleted_candidate_and_empty_create_only_base(self):
        self.prepare(writes=[{'path': p, 'action': 'delete'} for p in ('a.txt', 'context.txt')])
        self.execute({'a.txt': None, 'context.txt': None})
        first = self.collect()
        self.assertEqual(json.loads((first.path / 'candidate.manifest.json').read_bytes()), {'files': {}})
        self.prepare(reads=[], writes=[{'path': 'new.txt', 'action': 'create'}])
        self.execute({'new.txt': b'created\n'})
        second = self.collect()
        self.assertEqual(json.loads((second.path / 'base.manifest.json').read_bytes()), {'files': {}})
        self.assertTrue(da.verify_delivery(second)['complete'])

    def test_duplicate_nonfinite_and_noncanonical_json_rejected(self):
        for raw in (b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":1e999}'):
            with self.subTest(raw=raw), self.assertRaises((LedgerError, ValueError)):
                da._json(raw)
        with self.assertRaises(LedgerError):
            da._json(b'{ "a":1}', canonical=True)


if __name__ == '__main__':
    unittest.main()
