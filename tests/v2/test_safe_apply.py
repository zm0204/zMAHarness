"""Offline integration with the packaged stand-in and real disposable Git sources."""
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

from mah import delegate_workspace as dw, safe_apply as sa
from mah.ledger import LedgerError, timestamp
import test_delivery_service as fixtures


def git_bytes(repo):
    return {p.relative_to(repo).as_posix(): sha256(p.read_bytes()).hexdigest()
            for p in (repo / '.git').rglob('*') if p.is_file()}


class SafeApplyTests(unittest.TestCase):
    def setUp(self):
        fx = self.fx = fixtures.DeliveryServiceTests()
        self.addCleanup(fx.doCleanups)
        fx.setUp()
        self.service, self.repo, self.root = fx.service, fx.repo, fx.root
        self.answer = self.repo / 'answer.txt'
        self.created = self.repo / 'created.txt'
        self.obsolete = self.repo / 'obsolete.txt'

    def prepare(self, *, changed=False, accept=True, decision='accept_and_apply', expires_minutes=30):
        fx = self.fx
        fx.dispatch()
        self.run_id = fx.run_id
        self.folder = fx.manager.database.parent / 'safe-apply' / self.run_id
        path, _ = fx.evidence(changed=changed)
        fx.service.verify(self.run_id, path)
        if accept:
            extra = dict(decision=decision)
            if decision == 'accept_and_apply':
                extra['expires_at'] = timestamp(fx.now + timedelta(minutes=expires_minutes))
            fx.decide(**extra)
            history = fx.service.history(self.run_id)
            dec = history[-1]['payload']
            self.approval = sa.ApplyDecision('accept_and_apply', self.run_id, dec['receipt_sha256'],
                                             dec['verification_receipt_sha256'], dec['decision_sha256'],
                                             dec.get('report_sha256'), dec.get('acceptance_sha256'))
        self.git_before = git_bytes(self.repo)
        self.addCleanup(lambda: self.assertEqual(git_bytes(self.repo), self.git_before))

    def apply(self):
        return sa.apply_accepted(self.service, self.run_id, approval=self.approval)

    def status(self):
        return sa.status(self.service, self.run_id)

    def recover(self):
        return sa.recover(self.service, self.run_id)

    def original(self):
        self.assertEqual(self.answer.read_bytes(), b'41\n')
        self.assertFalse(self.created.exists())
        self.assertEqual(self.obsolete.read_bytes(), b'old\n')

    def test_apply_exact_bytes_no_git_writes_or_execution(self):
        self.prepare()
        before = self.service.history(self.run_id)
        (self.fx.snapshot.workspace / 'answer.txt').write_bytes(b'late worker change')
        original_command, commands = dw._git_command, set()

        # Every source query is built here, including the batched blob reader.
        def read_only(repo, command, *args):
            self.assertEqual(repo, self.repo)
            self.assertIn(command, {'rev-parse', 'ls-tree', 'ls-files', 'config', 'cat-file', 'check-ignore'})
            commands.add(command)
            return original_command(repo, command, *args)

        with patch.object(dw, '_git_command', side_effect=read_only):
            result = self.apply()
        self.assertIn('cat-file', commands)
        self.assertEqual(result['phase'], 'applied')
        self.assertEqual(self.answer.read_bytes(), b'42\n')
        self.assertEqual(self.created.read_bytes(), '新增\n'.encode())
        self.assertFalse(self.obsolete.exists())
        plan = sa.verify_backup(self.service, self.run_id)
        self.assertEqual(plan['files'][0]['before']['sha256'], sha256(b'41\n').hexdigest())
        self.assertEqual((self.folder / 'backup-0').read_bytes(), b'41\n')
        self.assertEqual(self.service.history(self.run_id), before)
        self.assertEqual(sa.verify_result(self.service, self.run_id), result)
        self.answer.write_bytes(b'later')
        with self.assertRaises(LedgerError):
            sa.verify_result(self.service, self.run_id)
        self.assertEqual(self.apply(), result)
        self.assertEqual(self.recover(), result)
        self.assertEqual(self.answer.read_bytes(), b'later')

    def test_unbound_or_implicit_approval_and_concurrent_writer(self):
        self.prepare()
        with sa._locked(self.service, self.run_id):
            with self.assertRaisesRegex(LedgerError, 'active'):
                self.apply()
            with self.assertRaisesRegex(LedgerError, 'active'):
                self.recover()
        for invalid in (None, True, replace(self.approval, action='accept'),
                        replace(self.approval, receipt_sha256='a' * 64),
                        replace(self.approval, delivery_id='other'),
                        replace(self.approval, verification_receipt_sha256='b' * 64),
                        replace(self.approval, decision_sha256='c' * 64)):
            with self.subTest(invalid=invalid), self.assertRaises(LedgerError):
                sa.apply_accepted(self.service, self.run_id, approval=invalid)
        self.assertIsNone(self.status())
        self.service._append(self.run_id, 'invalidated', dict(reason='stale', observation_sha256='d' * 64))
        with self.assertRaises(LedgerError):
            self.apply()
        self.original()

    def test_verification_and_dispatch_approval_cannot_authorize_writes(self):
        self.prepare(accept=False)
        self.approval = sa.ApplyDecision('accept_and_apply', self.run_id, 'a' * 64, 'b' * 64, 'c' * 64)
        with self.assertRaises(LedgerError):
            self.apply()
        self.fx.decide(accepted=False)
        with self.assertRaises(LedgerError):
            self.apply()
        self.assertIsNone(self.status())
        self.original()

    def test_ungated_controller_edits_refused(self):
        self.prepare(changed=True)
        with self.assertRaisesRegex(LedgerError, 'integrated candidate'):
            self.apply()
        self.original()
        self.assertFalse((self.repo / 'controller.txt').exists())

    def test_tampered_evidence_or_sealed_bytes_refused(self):
        self.prepare()
        base = self.fx.snapshot.control.parent
        for path in (next((base / 'verification').glob('*/verification.receipt.json')),
                     next((base / 'verification').glob('*/0.stdout.log')),
                     next((base / 'checks').glob('*/core.receipt.json')),
                     base / 'snapshot/base/answer.txt',
                     base / 'snapshot/source.manifest.json',
                     base / 'delivery' / self.run_id / 'base/answer.txt',
                     base / 'delivery' / self.run_id / 'candidate/answer.txt'):
            with self.subTest(path=path):
                content = path.read_bytes()
                path.write_bytes(content + b'x')
                with self.assertRaises(LedgerError):
                    self.apply()
                path.write_bytes(content)
                self.assertIsNone(self.status())
                self.original()

    def test_stale_create_prevents_all_writes(self):
        self.prepare()
        self.created.write_bytes(b'user')
        with self.assertRaises(LedgerError):
            self.apply()
        self.assertEqual(self.status()['phase'], 'aborted')
        self.assertEqual(self.created.read_bytes(), b'user')
        self.assertEqual(self.answer.read_bytes(), b'41\n')
        self.assertEqual(self.obsolete.read_bytes(), b'old\n')

    def test_unrelated_staged_change_invalidates_common_base(self):
        self.prepare()
        (self.repo / 'other').write_bytes(b'staged')
        self.fx.git('add', 'other', cwd=self.repo)
        self.git_before = git_bytes(self.repo)
        with self.assertRaises(LedgerError):
            self.apply()
        self.original()

    def test_dirty_source_and_late_drift_after_backup(self):
        initial = b'\xef\xbb\xbfdirty\r\n'
        self.answer.write_bytes(initial)
        self.prepare()
        save = sa._backup

        def drift(folder, result):
            checked = save(folder, result)
            self.assertEqual((folder / 'backup-0').read_bytes(), initial)
            self.obsolete.write_bytes(b'new content')
            return checked

        with patch.object(sa, '_backup', side_effect=drift), patch.object(sa, '_move') as move:
            with self.assertRaises(LedgerError):
                self.apply()
            move.assert_not_called()
        self.assertEqual(self.answer.read_bytes(), initial)
        self.assertEqual(self.obsolete.read_bytes(), b'new content')
        self.assertEqual(self.status()['phase'], 'aborted')

    def test_corrupt_backup_blocks_first_mutation(self):
        self.prepare()
        stage = sa._prepare

        def corrupt(folder, *args):
            plan = stage(folder, *args)
            (folder / 'backup-2').write_bytes(b'broken')
            return plan

        with patch.object(sa, '_prepare', side_effect=corrupt), patch.object(sa, '_move') as move:
            with self.assertRaisesRegex(LedgerError, 'Backup'):
                self.apply()
            move.assert_not_called()
        self.original()

    def test_injected_failure_after_last_change_undoes_all_without_unaccepting(self):
        initial = b'\xef\xbb\xbfdirty\r\n'
        self.answer.write_bytes(initial)
        if os.name != 'nt':
            self.answer.chmod(0o750)
        self.prepare()
        before = sa._fingerprint(self.repo, self.answer.name)
        original = sa._install

        def fail(folder, plan, number):
            self.assertEqual(self.status()['started'], number + 1)
            self.assertEqual((folder / 'backup-2').read_bytes(), b'old\n')
            original(folder, plan, number)
            if number == 2:
                self.assertFalse(self.obsolete.exists())
                raise OSError('injected')

        with patch.object(sa, '_install', side_effect=fail), self.assertRaisesRegex(OSError, 'injected'):
            self.apply()
        self.assertEqual(sa._fingerprint(self.repo, self.answer.name), before)
        self.assertFalse(self.created.exists())
        self.assertEqual(self.obsolete.read_bytes(), b'old\n')
        self.assertEqual(self.status()['phase'], 'rolled_back')
        self.assertEqual(self.fx.ledger.get_run(self.run_id)['acceptance_status'], 'ACCEPTED')
        self.assertEqual(self.service.show(self.run_id)['accepted'], 'accepted')
        with self.assertRaises(LedgerError):
            self.apply()


    def crash(self, at, *, recovery=False):
        # A real separate controller process dies immediately after rename,
        # before the next Python instruction, without running finally blocks.
        program = """
import json, os, sys
sys.path.insert(0, sys.argv[1])
from mah import safe_apply as sa
from mah.delivery_service import DeliveryService
from mah.ledger import GrantLedger
from mah.run_manager import RunManager

service = DeliveryService(RunManager(GrantLedger(sys.argv[2])))
move, remaining = sa._move, int(sys.argv[4])
def cut(*args):
    global remaining
    move(*args)
    remaining -= 1
    if not remaining:
        os._exit(73)
sa._move = cut
if sys.argv[5] == 'recover':
    sa.recover(service, sys.argv[3])
else:
    sa.apply_accepted(service, sys.argv[3], approval=sa.ApplyDecision(**json.loads(sys.argv[5])))
"""
        args = [sys.executable, '-I', '-B', '-c', program, str(Path(sa.__file__).resolve().parents[1]),
                str(self.fx.manager.database), self.run_id, str(at),
                'recover' if recovery else json.dumps(vars(self.approval))]
        with patch('subprocess.Popen', self.fx.original_popen):
            result = subprocess.run(args, cwd=self.root, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 73, result.stderr)
        self.assertEqual(self.status()['phase'], 'applying')

    def test_hard_exit_between_displacement_and_publication(self):
        self.prepare()
        self.crash(1)
        self.assertFalse(self.answer.exists())
        self.assertEqual(self.recover()['phase'], 'rolled_back')
        self.original()

    def test_restart_after_interrupted_rollback_and_run_cleanup(self):
        self.prepare()
        self.crash(4)
        self.assertFalse(self.obsolete.exists())
        self.assertTrue(self.created.exists())
        self.assertEqual(self.answer.read_bytes(), b'42\n')
        shutil.rmtree(self.fx.snapshot.control.parent)
        self.crash(3, recovery=True)
        self.assertFalse(self.answer.exists())
        result = self.recover()
        self.assertEqual(result['phase'], 'rolled_back')
        self.assertEqual(result['failure'], 'interrupted')
        self.original()
        self.assertEqual(sa.verify_result(self.service, self.run_id), result)
        self.answer.write_bytes(b'newer')
        self.assertEqual(self.recover(), result)
        self.assertEqual(self.answer.read_bytes(), b'newer')
        sa.verify_backup(self.service, self.run_id)

    def test_restart_never_overwrites_edits_or_recreated_deletions(self):
        self.prepare()
        self.crash(4)
        self.answer.write_bytes(b'late edit')
        self.obsolete.write_bytes(b'user recreated')
        self.created.unlink()
        self.created.write_bytes('新增\n'.encode())  # same bytes, different file
        result = self.recover()
        self.assertEqual(result['phase'], 'recovery_required')
        self.assertCountEqual(result['conflicts'], ['answer.txt', 'created.txt', 'obsolete.txt'])
        self.assertEqual(self.answer.read_bytes(), b'late edit')
        self.assertEqual(self.obsolete.read_bytes(), b'user recreated')
        self.assertTrue(self.created.exists())
        self.assertEqual(self.recover(), result)
        self.assertEqual(self.service.show(self.run_id)['accepted'], 'accepted')

    def test_restart_respects_user_deletion_and_recovers_uncontested_paths(self):
        self.prepare()
        self.crash(4)
        self.answer.unlink()
        result = self.recover()
        self.assertEqual(result['phase'], 'recovery_required')
        self.assertEqual(result['conflicts'], ['answer.txt'])
        self.assertFalse(self.answer.exists())
        self.assertFalse(self.created.exists())
        self.assertEqual(self.obsolete.read_bytes(), b'old\n')

    def test_files_that_the_author_put_back_count_as_undone(self):
        self.prepare()
        self.crash(4)
        # New files with the old contents, as `git checkout -- .` makes them.
        self.answer.unlink()
        self.answer.write_bytes(b'41\n')
        self.obsolete.write_bytes(b'old\n')
        result = self.recover()
        self.assertEqual((result['phase'], result['conflicts']), ('rolled_back', []))
        self.original()
        self.assertEqual(sa.verify_result(self.service, self.run_id), result)
        self.answer.write_bytes(b'something else')
        with self.assertRaises(LedgerError):
            sa.verify_result(self.service, self.run_id)

    def test_broken_backup_or_plan_never_used_for_recovery(self):
        self.prepare()
        self.crash(3)
        for name in ['backup-0', 'plan.json', 'old-0']:
            path = self.folder / name
            saved = path.read_bytes()
            times = (path.stat().st_atime_ns, path.stat().st_mtime_ns)
            path.write_bytes(b'corrupt')
            if name != 'old-0':
                with self.assertRaises(LedgerError):
                    sa.verify_backup(self.service, self.run_id)
            self.assertEqual(self.recover()['phase'], 'recovery_required')
            self.assertEqual(self.answer.read_bytes(), b'42\n')
            path.write_bytes(saved)
            os.utime(path, ns=times)
        self.assertEqual(self.recover()['phase'], 'rolled_back')
        self.original()

    def test_racing_create_cannot_be_clobbered(self):
        self.prepare()
        move = sa._move

        def race(source, target):
            if target == self.created:
                self.created.write_bytes(b'arrived after check')
            move(source, target)

        with patch.object(sa, '_move', side_effect=race), self.assertRaises(FileExistsError):
            self.apply()
        self.assertEqual(self.created.read_bytes(), b'arrived after check')
        self.assertEqual(self.answer.read_bytes(), b'41\n')
        self.assertEqual(self.status()['conflicts'], ['created.txt'])

    def test_racing_rollback_cannot_clobber_user_file(self):
        self.prepare()
        self.crash(2)
        move = sa._move

        def race(source, target):
            if target == self.answer:
                self.answer.write_bytes(b'arrived during undo')
            move(source, target)

        with patch.object(sa, '_move', side_effect=race):
            self.assertEqual(self.recover()['phase'], 'recovery_required')
        self.assertEqual(self.answer.read_bytes(), b'arrived during undo')
        self.assertEqual((self.folder / 'old-0').read_bytes(), b'41\n')

    def test_recovery_refuses_hardlink_after_crash(self):
        self.prepare()
        self.crash(2)
        canary = self.root / 'external'
        os.link(self.answer, canary)
        self.assertEqual(self.recover()['phase'], 'recovery_required')
        self.assertEqual(canary.read_bytes(), b'42\n')
        self.assertEqual(self.answer.read_bytes(), b'42\n')
        canary.unlink()
        self.assertEqual(self.recover()['phase'], 'rolled_back')
        self.original()


    def test_stale_head_with_unchanged_tree_and_index(self):
        self.prepare()
        self.fx.git('commit', '--allow-empty', '-qm', 'different HEAD', cwd=self.repo)
        self.git_before = git_bytes(self.repo)
        with self.assertRaises(LedgerError):
            self.apply()
        self.original()

    def test_intervening_write_stops_next_step_and_undoes_earlier_one(self):
        self.prepare()
        install = sa._install

        def intervene(folder, plan, number):
            install(folder, plan, number)
            self.obsolete.write_bytes(b'later')

        with patch.object(sa, '_install', side_effect=intervene), self.assertRaises(LedgerError):
            self.apply()
        self.assertEqual(self.status()['started'], 1)
        self.assertEqual(self.status()['phase'], 'rolled_back')
        self.assertEqual(self.answer.read_bytes(), b'41\n')
        self.assertEqual(self.obsolete.read_bytes(), b'later')
        self.assertFalse(self.created.exists())

    def test_source_race_at_displacement(self):
        self.prepare()
        move = sa._move

        def race(source, target):
            if source == self.answer:
                self.answer.write_bytes(b'last moment change')
            move(source, target)

        with patch.object(sa, '_move', side_effect=race), self.assertRaises(LedgerError):
            self.apply()
        self.assertEqual(self.answer.read_bytes(), b'last moment change')
        self.assertFalse(self.created.exists())
        self.assertEqual(self.obsolete.read_bytes(), b'old\n')

    def test_alternate_stream_or_symlink_source_rejected(self):
        self.prepare()
        if os.name == 'nt':
            extra = Path(str(self.answer) + ':other')
            extra.write_bytes(b'keep')
        else:
            extra = self.root / 'canary'
            self.answer.rename(extra)
            self.answer.symlink_to(extra)
        with self.assertRaises(LedgerError):
            self.apply()
        self.assertFalse(self.created.exists())
        self.assertEqual(extra.read_bytes(), b'keep' if os.name == 'nt' else b'41\n')

    def test_failed_final_record_and_interrupted_undo(self):
        self.prepare()
        record, undo = sa._record, sa._undo

        def fail(service, result, phase, **fields):
            if phase == 'applied':
                raise OSError('could not commit result')
            return record(service, result, phase, **fields)

        def interrupt(*args):
            undo(*args)
            raise KeyboardInterrupt

        with patch.object(sa, '_record', side_effect=fail), patch.object(sa, '_undo', side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.apply()
        self.assertEqual(self.status()['phase'], 'applying')
        self.assertEqual(self.recover()['phase'], 'rolled_back')
        self.original()

    def test_nested_creation_parent_redirect_and_nonempty_directory(self):
        # Exercise the filesystem primitive with a nested create. The packaged
        # fixture deliberately only emits changes at the root.
        folder = self.root / 'control'
        folder.mkdir()
        path = 'new/deep/中文.txt'
        target = self.repo / path
        staged = sa._stage_file(folder, 0, None, None, '100644', b'data')
        plan = dict(repo=str(self.repo), identity=dw._identity(self.repo), parents={},
                    files=[dict(path=path, before=None, after=staged)])
        sa._stage_parents(folder, self.repo, path, plan['parents'])
        moved = self.root / 'moved'
        moved.mkdir()
        alias = self.repo / 'new'
        if os.name == 'nt':
            with patch('subprocess.Popen', self.fx.original_popen):
                subprocess.run(['cmd.exe', '/d', '/c', 'mklink', '/J', str(alias), str(moved)],
                               check=True, capture_output=True, timeout=10)
        else:
            alias.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(LedgerError):
            sa._install(folder, plan, 0)
        self.assertFalse(list(moved.iterdir()))
        if os.name == 'nt':
            alias.rmdir()
        else:
            alias.unlink()
        sa._install(folder, plan, 0)
        self.assertEqual(target.read_bytes(), b'data')
        sibling = target.with_name('user')
        sibling.write_bytes(b'keep')
        with patch.object(sa, '_backup', return_value=plan), patch.object(sa, '_record') as record:
            sa._rollback(self.service, folder, dict(phase='applying', started=1), 'interrupted')
        self.assertEqual(record.call_args.args[2], 'recovery_required')
        self.assertFalse(target.exists())
        self.assertEqual(sibling.read_bytes(), b'keep')
        sibling.unlink()
        with patch.object(sa, '_backup', return_value=plan), patch.object(sa, '_record') as record:
            for _ in range(2):
                sa._rollback(self.service, folder, dict(phase='applying', started=1), 'interrupted')
                self.assertEqual(record.call_args.args[2], 'rolled_back')
        self.assertFalse(alias.exists())

    def test_plain_accept_cannot_authorize_writes(self):
        # Plain 'accept' (without explicit 'accept_and_apply') cannot authorize writes.
        self.prepare(decision='accept')
        with self.assertRaises(LedgerError):
            self.apply()
        self.assertIsNone(self.status())
        self.original()

    def test_expired_decision_and_ads_evidence_refused(self):
        # Expired 'accept_and_apply' cannot authorize writes.
        self.prepare(decision='accept_and_apply', expires_minutes=5)
        self.fx.now += timedelta(minutes=6)
        with self.assertRaises(LedgerError):
            self.apply()
        self.assertIsNone(self.status())
        self.original()

        # On Windows, ADS attached to archived delivery or check receipts must block apply.
        if os.name == 'nt':
            self.fx.now -= timedelta(minutes=6)
            base = self.fx.snapshot.control.parent
            for target in (base / 'delivery' / self.run_id / 'delivery.receipt.json',
                           next((base / 'checks').glob('*/core.receipt.json'))):
                with self.subTest(target=target):
                    ads = Path(str(target) + ':extra')
                    ads.write_bytes(b'hidden')
                    try:
                        with self.assertRaises(LedgerError):
                            self.apply()
                        self.assertIsNone(self.status())
                        self.original()
                    finally:
                        ads.unlink()

    def test_cleanup_protects_pending_accept_and_apply_and_recovery_required(self):
        # Cross-module review #2: mah cleanup --apply must protect unapplied accept_and_apply and
        # unfinished/recovery_required safe_apply runs.
        from types import SimpleNamespace
        from mah.cleanup import cleanup

        self.prepare(decision='accept_and_apply', expires_minutes=30)
        cfg = SimpleNamespace(values={'privacy': {'retain_run_dirs_days': 30},
                                      'paths': {'worktree_root': self.fx.worktrees}})
        run_dir = self.fx.snapshot.control.parent
        # Pending unapplied accept_and_apply MUST stay protected even with older_than_days=0.
        rep = cleanup(self.fx.manager, cfg, older_than_days=0, apply=True)
        entry = next(r for r in rep['runs'] if r['run_id'] == self.run_id)
        self.assertEqual((entry['action'], entry['reason']), ('keep', 'writeback_pending'))
        self.assertTrue((run_dir / 'delivery' / self.run_id / 'delivery.receipt.json').is_file())

        # Crashed applying / recovery_required MUST stay protected even after expires_at passes.
        self.crash(2)
        self.fx.now += timedelta(days=40)
        rep2 = cleanup(self.fx.manager, cfg, older_than_days=0, apply=True)
        entry2 = next(r for r in rep2['runs'] if r['run_id'] == self.run_id)
        self.assertEqual((entry2['action'], entry2['reason']), ('keep', 'writeback_pending'))
        self.assertTrue(run_dir.is_dir())
        # Recovery still works cleanly.
        self.assertEqual(self.recover()['phase'], 'rolled_back')
        self.original()
        # Once settled as rolled_back and expired, cleanup may delete runs/<run_id>.
        rep3 = cleanup(self.fx.manager, cfg, older_than_days=0, apply=True)
        entry3 = next(r for r in rep3['runs'] if r['run_id'] == self.run_id)
        self.assertEqual(entry3['action'], 'deleted')
        sa.verify_backup(self.service, self.run_id)
