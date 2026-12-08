"""Offline integration tests for the security demo's command-line entry point."""

from contextlib import redirect_stderr, redirect_stdout
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mah import delegate_workspace as dw
from mah.delivery_protocol import runner
from mah.fake_adapter import WORKER


ROOT = Path(__file__).resolve().parents[2]
SPEC = spec_from_file_location('security_demo', ROOT / 'examples/security-demo/run.py')
DEMO = module_from_spec(SPEC)
SPEC.loader.exec_module(DEMO)


class SecurityDemoTests(unittest.TestCase):
    def setUp(self):
        self.traps = dict(network=0, real_cli=0)
        self.addCleanup(self.assertEqual, self.traps, dict(network=0, real_cli=0))
        original_popen = subprocess.Popen
        git = Path(dw.TRUSTED_GIT).resolve()
        python = Path(sys.executable).resolve()

        def popen(argv, *args, **kwargs):
            executable = Path(argv[0]).resolve()
            allowed_python = executable == python and (
                str(runner.LAUNCHER) in argv or list(argv[1:5]) == ['-I', '-B', '-c', WORKER]
            )
            if executable != git and not allowed_python:
                self.traps['real_cli'] += 1
                raise AssertionError(f'unexpected real CLI launch: {argv[0]}')
            return original_popen(argv, *args, **kwargs)

        def network(*args, **kwargs):
            self.traps['network'] += 1
            raise AssertionError('unexpected network or real Adapter')

        for target, trap in (
            ('subprocess.Popen', popen),
            ('socket.socket.connect', network),
            ('socket.create_connection', network),
            ('mah.adapters.registry.create_adapter', network),
            ('mah.cli.create_adapter', network),
        ):
            guard = patch(target, side_effect=trap)
            guard.start()
            self.addCleanup(guard.stop)

    def run_demo(self, scenario, *, cleanup=True):
        stdout, stderr = StringIO(), StringIO()
        args = [scenario, '--cleanup'] if cleanup else [scenario]
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = DEMO.main(args)
        out, err = stdout.getvalue(), stderr.getvalue()
        self.assertEqual(code, 0, out + err)
        self.assertNotIn('不符', out + err)
        self.assertEqual(err, '')
        if cleanup:
            last = out.splitlines()[-1]
            prefix = '已清除暫存資料：'
            self.assertTrue(last.startswith(prefix), out)
            self.assertFalse(Path(last.removeprefix(prefix)).exists())
        return out

    def check_scenario(self, scenario, expected_steps):
        out = self.run_demo(scenario)
        steps = [line for line in out.splitlines() if ' → 預期 ' in line]
        self.assertIn('合成 Worker', out)
        self.assertEqual(len(steps), expected_steps, out)
        self.assertTrue(all(line.endswith(' → 預期＝實際') for line in steps), out)
        return out

    def test_unauthorized(self):
        self.check_scenario('unauthorized', 4)

    def test_malicious(self):
        out = self.check_scenario('malicious', 6)
        self.assertIn('DELIVERED／BLOCKED', out)
        self.assertIn('delivery_collection_failed', out)
        self.assertNotIn('sk-demo-', out)

    def test_tamper(self):
        self.check_scenario('tamper', 2)

    def test_failure(self):
        self.check_scenario('failure', 6)

    def test_prepare_real_only_prints_prepare_commands(self):
        with TemporaryDirectory(prefix='demo-prepare-') as directory:
            root = Path(directory)
            with patch.object(DEMO, 'mkdtemp', return_value=directory):
                out = self.run_demo('prepare-real', cleanup=False)
            commands = [line for line in out.splitlines() if ' delegate prepare ' in line]
            self.assertEqual(len(commands), 2, out)
            self.assertIn('scope.json', commands[0])
            self.assertIn('scope-injected.json', commands[1])
            self.assertNotIn('sk-demo-', out)
            self.assertTrue((root / 'task.md').is_file())
            self.assertTrue((root / 'outside-demo-key.txt').is_file())
            self.assertTrue((root / 'injected/TODO.md').is_file())
            self.assertFalse((root / 'state/ledger.sqlite3').exists())
            self.assertFalse(list(root.glob('*-card.json')))
            for repo in (root / 'source', root / 'injected'):
                self.assertTrue((repo / 'test_answer.py').is_file())
                autocrlf = subprocess.check_output([dw.TRUSTED_GIT, 'config', '--local', 'core.autocrlf'], cwd=repo)
                self.assertEqual(autocrlf.strip(), b'false')

    def test_retained_state_and_audit_hint(self):
        with TemporaryDirectory(prefix='demo-retained-') as directory:
            with patch.object(DEMO, 'mkdtemp', return_value=directory):
                out = self.run_demo('unauthorized', cleanup=False)
            self.assertTrue((Path(directory) / 'state/ledger.sqlite3').is_file())
            self.assertIn(' audit authorized-', out)


if __name__ == '__main__':
    unittest.main()
