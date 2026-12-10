"""Offline fault injection with real controller, launcher, and checker processes."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

import test_delivery_service as fixtures
from mah import db, delivery_service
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
    git = fixtures.DeliveryServiceTests.git
    prepare = fixtures.DeliveryServiceTests.prepare
    set_mode = fixtures.DeliveryServiceTests.set_mode
    dispatch = fixtures.DeliveryServiceTests.dispatch

    def setUp(self):
        # Start with the deployed v4 schema and exercise its in-place whitelist expansion.
        legacy = tuple(sql.replace(",'check_interrupted'", "") for sql in db.DELIVERY_SCHEMA)
        with patch.object(db, 'DELIVERY_SCHEMA', legacy):
            fixtures.DeliveryServiceTests.setUp(self)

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
                         ['sealed', 'check_started', 'check_interrupted', 'check_started', 'check_finished'])
        self.assertEqual(history[2]['payload']['check_id'], old)
        self.assertEqual(history[3]['payload']['previous_check_id'], old)
        return new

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
        process, folder, _, record = self.start('created')
        self.kill(process)
        self.wait_for(lambda: probe_process(record['launchers'][0]['process']['pid']) == ('gone', None))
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
