"""Offline fault injection with real controller, launcher, and checker processes."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha1, sha256
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Event
from time import monotonic, sleep
from types import ModuleType
import unittest
from unittest.mock import patch

import test_delivery_service as fixtures
from mah import audit, db, delivery_service
from mah.delivery_protocol import runner
from mah.ledger import LedgerError
from mah.process_identity import probe_process


CONTROLLER = """
from pathlib import Path
import sys
from time import sleep
from mah import delivery_service as delivery
from mah.delivery_protocol import runner
from mah.ledger import GrantLedger
from mah.run_manager import RunManager

database, run_id, checkpoint, cut = sys.argv[1:]
def interrupt(phase):
    if phase == cut:
        Path(checkpoint).touch()
        sleep(60)

invoke, publish = runner._invoke, delivery._publish
def observe_invoke(*args, observe_launcher, **kwargs):
    def observe(phase, process):
        path = observe_launcher(phase, process)
        interrupt(phase)
        return path
    return invoke(*args, observe_launcher=observe, **kwargs)

def publish_receipt(path, raw):
    publish(path, raw)
    if path.name == 'check.receipt.json':
        interrupt('receipt')

runner._invoke, delivery._publish = observe_invoke, publish_receipt
service = delivery.DeliveryService(RunManager(GrantLedger(database)))
append = service.journal.append
def finish(*args, **kwargs):
    if kwargs['kind'] == 'check_finished':
        interrupt('finish')
    return append(*args, **kwargs)
service.journal.append = finish
service.resolve(run_id)
"""

TRACK_CHECKER = """
import os, subprocess, sys, time
root = Path(__file__).parent
with (root / 'scans').open('a', encoding='ascii') as log:
    print(r['scan_id'], file=log)
if (root / 'hang').exists():
    child = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(60)'],
                             start_new_session=os.name != 'nt')
    (root / 'child.tmp').write_text(str(child.pid), encoding='ascii')
    (root / 'child.tmp').replace(root / 'child')
    time.sleep(60)
"""


class DeliveryRecoveryTests(unittest.TestCase):
    setUp = fixtures.DeliveryServiceTests.setUp
    git = fixtures.DeliveryServiceTests.git
    prepare = fixtures.DeliveryServiceTests.prepare
    set_mode = fixtures.DeliveryServiceTests.set_mode
    dispatch = fixtures.DeliveryServiceTests.dispatch

    def seal(self, mode='clean'):
        self.script.write_text(fixtures.CHECKER.replace("if config['mode']", TRACK_CHECKER + "if config['mode']", 1),
                               encoding='utf-8')
        self.set_mode(mode)
        with patch.object(delivery_service.DeliveryService, 'check'):
            self.dispatch(modules=True)

    def scans(self):
        log = self.deployed / 'scans'
        return log.read_text(encoding='ascii').splitlines() if log.exists() else []

    def wait_for(self, predicate):
        deadline = monotonic() + 20
        while not predicate():
            self.assertLess(monotonic(), deadline, 'process checkpoint timed out')
            sleep(0.02)

    def kill(self, process):
        if process.poll() is None:
            process.kill()
        process.wait(timeout=10)

    def start(self, cut):
        checkpoint = self.root / 'checkpoint'
        with open(self.root / 'controller.log', 'wb') as log:
            process = self.original_popen([sys.executable, '-B', '-c', CONTROLLER, str(self.ledger.database),
                self.run_id, str(checkpoint), cut], stdout=log, stderr=log)
        self.addCleanup(self.kill, process)
        self.wait_for(lambda: checkpoint.exists() or process.poll() is not None)
        self.assertTrue(checkpoint.exists(), (self.root / 'controller.log').read_text(errors='replace'))
        old = self.service.show(self.run_id)['check_id']
        checks = self.manager.root / self.run_id / 'checks'
        folder = checks / (old if cut == 'finish' else old + '.pending')
        return process, folder, old, json.loads((folder / 'LAUNCHED').read_bytes())

    def refuse(self):
        before, scans = self.service.history(self.run_id), self.scans()
        with self.assertRaises(LedgerError):
            self.service.resolve(self.run_id)
        target = self.root / 'pending.patch'
        self.assertEqual(self.service.export(self.run_id, target)['exit_code'], 30)
        self.assertFalse(target.exists())
        self.assertEqual(self.service.history(self.run_id), before)
        self.assertEqual(self.scans(), scans)

    def recovered(self, old, result):
        self.assertEqual(result['gate'], 'ready')
        new = result['delivery']['check_id']
        self.assertNotEqual(old, new)
        history = self.service.history(self.run_id)
        self.assertEqual([e['kind'] for e in history],
                         ['sealed', 'check_started', 'check_started', 'check_finished'])
        self.assertEqual(history[1]['payload']['check_id'], old)
        restarted = history[2]['payload']
        self.assertEqual(restarted['previous_check_id'], old)
        self.assertEqual(restarted['check_id'], new)
        self.assertEqual(restarted['predecessor_seq'], history[1]['seq'])
        marker = self.manager.root / self.run_id / 'checks' / (old + '.pending') / 'LAUNCHED'
        self.assertEqual(restarted['interrupted_launch_sha256'], sha256(marker.read_bytes()).hexdigest())
        self.assertEqual(audit._delivery_description('check_started', restarted), '確認前次檢查程序樹已清空，重新檢查')
        return new

    def stop_before_release(self):
        process, folder, old, record = self.start('created')
        self.kill(process)
        pid = record['launchers'][0]['process']['pid']
        self.wait_for(lambda: probe_process(pid) == ('gone', None))
        return folder, old

    def test_fc6743e_v4_opens_before_and_after_atomic_restart(self):
        # Check the original Git blob ID so shallow CI can run the exact old
        # module independently without fetching history or duplicating its DDL.
        source = Path(db.__file__).read_bytes().replace(b'\r\n', b'\n')
        self.assertEqual(sha1(f'blob {len(source)}\0'.encode() + source).hexdigest(),
                         '1cb5955f41817d388ff6b32d46b86681c92d655f')
        old_db = ModuleType('mah._fc6743e_db')
        exec(compile(source, db.__file__, 'exec'), old_db.__dict__)
        database = self.ledger.database.with_name('original-v4.sqlite3')
        old_db.initialize(database)

        def schema():
            with closing(db.connect_read_only(database)) as connection:
                return [tuple(row) for row in connection.execute(
                    'SELECT type,name,sql FROM sqlite_master ORDER BY type,name')]

        original_schema = schema()
        statements = []
        connect = db.connect

        def trace_connect(*args, **kwargs):
            connection = connect(*args, **kwargs)
            connection.set_trace_callback(statements.append)
            return connection

        with patch.object(db, 'connect', side_effect=trace_connect):
            self.ledger = fixtures.GrantLedger(database, clock=lambda: self.now)
        self.assertTrue(statements)
        self.assertFalse({'CREATE', 'ALTER', 'DROP', 'REINDEX', 'VACUUM'} &
                         {sql.split()[0].upper() for sql in statements if sql.strip()})
        self.assertEqual(schema(), original_schema)
        self.manager = fixtures.RunManager(self.ledger)
        self.service = delivery_service.DeliveryService(self.manager)
        self.seal()
        _, old = self.stop_before_release()
        self.recovered(old, self.service.resolve(self.run_id))
        old_db.initialize(database)
        self.assertEqual(schema(), original_schema)
        with closing(db.connect_read_only(database)) as connection:
            self.assertEqual(connection.execute(
                "SELECT value FROM schema_meta WHERE key='ledger_schema_version'").fetchone()[0], '4')

    def test_invalid_restart_payloads_are_rejected(self):
        self.seal()
        folder, old = self.stop_before_release()
        marker = (folder / 'LAUNCHED').read_bytes()
        wrong = folder.with_name('wrong.pending')
        wrong.mkdir()
        (wrong / 'LAUNCHED').write_bytes(marker)
        started = self.service.history(self.run_id)[-1]
        payload = started['payload'] | dict(check_id='replacement', predecessor_seq=started['seq'])
        restart = dict(previous_check_id=old, interrupted_launch_sha256=sha256(marker).hexdigest())

        def denied(fields, reason):
            before = self.service.history(self.run_id)
            with self.assertRaisesRegex(LedgerError, reason):
                self.service.journal.append(self.run_id, expected_seq=before[-1]['seq'],
                    operation_id='invalid-replacement', kind='check_started',
                    payload=payload | fields | dict(predecessor_seq=before[-1]['seq']))
            self.assertEqual(self.service.history(self.run_id), before)

        for key, value in restart.items():
            with self.subTest(only=key):
                denied({key: value}, 'whitelist')
        denied({}, 'pending')
        denied(restart | dict(previous_check_id='wrong'), 'pending')
        denied(restart | dict(interrupted_launch_sha256='0' * 64), 'hash mismatch')
        record = json.loads(marker)
        binding = record['binding']
        for bad in (b'1', b'\x01', b'{', json.dumps(record | {'version': True}).encode(),
                    json.dumps(record | {'version': 2}).encode(), *(
                        json.dumps(record | {'binding': binding | {key: 'wrong'}}).encode() for key in binding)):
            with self.subTest(marker=bad):
                (folder / 'LAUNCHED').write_bytes(bad)
                denied(restart | dict(interrupted_launch_sha256=sha256(bad).hexdigest()), 'launch record')
                self.assertEqual((folder / 'LAUNCHED').read_bytes(), bad)
        # Even a matching replacement payload and record cannot change the original policy.
        changed = dict(policy_sha256='0' * 64)
        bad = json.dumps(record | {'binding': binding | changed}).encode()
        (folder / 'LAUNCHED').write_bytes(bad)
        denied(restart | changed | dict(interrupted_launch_sha256=sha256(bad).hexdigest()), 'pending')
        (folder / 'LAUNCHED').write_bytes(marker)
        self.recovered(old, self.service.resolve(self.run_id))
        denied(restart, 'pending')

    def test_second_interruption_cannot_split_the_restart_commit(self):
        self.seal()
        _, old = self.stop_before_release()
        append = self.service.journal.append
        prior = self.service.history(self.run_id)

        def interrupt(*args, **kwargs):
            self.assertEqual(kwargs['kind'], 'check_started')
            self.assertEqual(kwargs['payload']['previous_check_id'], old)
            if after_commit:
                append(*args, **kwargs)
            raise RuntimeError('interrupted at replacement append')

        for after_commit in (False, True):
            with patch.object(self.service.journal, 'append', side_effect=interrupt):
                with self.assertRaisesRegex(RuntimeError, 'at replacement append'):
                    self.service.resolve(self.run_id)
            history = self.service.history(self.run_id)
            view = self.service.show(self.run_id)
            self.assertEqual(view['gate'], 'pending')
            self.assertEqual(history[:len(prior)], prior)
            self.assertEqual(len(history), len(prior) + int(after_commit))
            self.assertEqual(history[-1]['kind'], 'check_started')
            self.assertEqual(view['check_id'], history[-1]['payload']['check_id'])
            self.assertEqual(self.scans(), [])
        new = self.recovered(old, self.service.resolve(self.run_id))
        self.assertEqual(self.scans(), [new])

    def test_unreleased_launcher_and_unreliable_process_queries(self):
        self.seal()
        process, folder, old, record = self.start('created')
        launcher = record['launchers'][0]['process']
        self.assertEqual(probe_process(launcher['pid']), ('alive', launcher['identity']))
        self.refuse()
        self.assertEqual(probe_process(launcher['pid']), ('alive', launcher['identity']))
        self.kill(process)
        self.wait_for(lambda: probe_process(launcher['pid']) == ('gone', None))
        self.assertEqual(self.scans(), [])
        marker = folder / 'LAUNCHED'
        original = marker.read_bytes()
        record['binding']['receipt_sha256'] = '0' * 64
        marker.write_text(json.dumps(record), encoding='ascii')
        self.refuse()
        marker.write_bytes(original)
        for uncertain in [('alive', launcher['identity']), ('alive', 'reused'), ('unknown', None),
                          PermissionError('access denied')]:
            with self.subTest(uncertain=uncertain):
                def probe(pid):
                    if pid == launcher['pid']:
                        if isinstance(uncertain, Exception):
                            raise uncertain
                        return uncertain
                    return probe_process(pid)
                with patch.object(delivery_service, 'probe_process', side_effect=probe):
                    self.refuse()
        new = self.recovered(old, self.service.resolve(self.run_id))
        self.assertEqual(self.scans(), [new])

    def test_owner_dies_with_checker_tree_and_two_resolves(self):
        self.seal()
        hang = self.deployed / 'hang'
        hang.touch()
        process, folder, old, record = self.start('released')
        launcher = record['launchers'][0]
        pid = launcher['process']['pid']
        child_file = self.deployed / 'child'
        self.wait_for(child_file.exists)
        child = int(child_file.read_text(encoding='ascii'))
        if sys.platform == 'linux':
            os.kill(pid, signal.SIGSTOP)
            def resume_launcher():
                if probe_process(pid) == ('alive', launcher['process']['identity']):
                    os.kill(pid, signal.SIGCONT)
            self.addCleanup(resume_launcher)
            self.wait_for(lambda: Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0] == 'T')
        self.kill(process)
        if sys.platform == 'linux':
            self.refuse()
            self.assertEqual(probe_process(child)[0], 'alive')
            resume_launcher()
            receipt = folder / (launcher['id'] + '.tree-empty')
            self.wait_for(receipt.exists)
        else:
            self.assertTrue(launcher['job_assigned'])
            self.assertFalse(launcher['job_empty'])
        self.wait_for(lambda: all(probe_process(p) == ('gone', None) for p in (pid, child)))
        if sys.platform == 'linux':
            receipt.unlink()
            self.refuse()  # Even a gone launcher needs the matching tree receipt.
            receipt.touch()
        hang.unlink()
        self.assertEqual(self.scans(), [old])
        entered, proceed = Event(), Event()
        run_gate = runner.run_gate
        def pause(*args, **kwargs):
            entered.set()
            self.assertTrue(proceed.wait(20))
            return run_gate(*args, **kwargs)
        with patch.object(runner, 'run_gate', side_effect=pause) as gate, ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.service.resolve, self.run_id)
            try:
                self.assertTrue(entered.wait(20))
                self.refuse()
            finally:
                proceed.set()
            new = self.recovered(old, first.result(timeout=20))
            self.assertEqual(gate.call_count, 1)
        self.assertEqual(self.scans(), [old, new])
        self.assertEqual(self.service.resolve(self.run_id)['delivery']['check_id'], new)

    def test_full_receipts_replay_from_staging_and_published_folders(self):
        for cut in ['receipt', 'finish']:
            with self.subTest(cut=cut):
                self.seal()
                (self.root / 'checkpoint').unlink(missing_ok=True)
                process, _, old, _ = self.start(cut)
                self.kill(process)
                scans = self.scans()
                with patch.object(runner, 'run_gate', side_effect=AssertionError('duplicate scan')):
                    self.assertEqual(self.service.resolve(self.run_id)['delivery']['check_id'], old)
                self.assertEqual(self.scans(), scans)
                self.assertEqual([e['kind'] for e in self.service.history(self.run_id)],
                                 ['sealed', 'check_started', 'check_finished'])

    def test_legacy_marker_stays_pending_until_mark_failed(self):
        self.seal()
        folder, _ = self.stop_before_release()
        marker = folder / 'LAUNCHED'
        marker.write_bytes(b'1')
        self.refuse()
        self.assertEqual(marker.read_bytes(), b'1')
        self.assertEqual(self.service.resolve(self.run_id, action='mark_failed', reason='fixture')['state'], 'FAILED')

    def test_checker_crash_and_high_risk_remain_blocked(self):
        self.seal('error')
        self.assertEqual(self.service.resolve(self.run_id)['gate'], 'blocked')
        self.assertEqual(self.service.history(self.run_id)[-1]['payload']['result']['category'], 'checker_error')
        self.set_mode('high')
        self.assertEqual(self.service.check(self.run_id)['gate'], 'blocked')
        self.assertEqual(self.service.history(self.run_id)[-1]['payload']['result']['category'], 'finding_high')
        self.assertEqual(len(self.scans()), 2)
