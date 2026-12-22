"""Only a completed team round with matching evidence can be empty."""
import unittest
from unittest.mock import patch

from mah import delivery_artifact as artifact
from mah.delivery_service import DeliveryService
from mah.ledger import LedgerError
import test_delivery_artifact as artifact_fixtures
import test_delivery_service as service_fixtures


class TeamCollectionTests(unittest.TestCase):
    def fixture(self, case):
        example = case()
        self.addCleanup(example.doCleanups)
        example.setUp()
        return example

    def test_empty_round_requires_complete_execution_and_unchanged_workspace(self):
        example = self.fixture(artifact_fixtures.DeliveryArtifactTests)
        example.prepare()
        example.execute({})

        def collect():
            return artifact.collect_candidate(example.run, example.snapshot, example.binding, allow_no_change=True)

        self.assertIsNone(collect())
        self.assertFalse((example.snapshot.control.parent / 'delivery' / example.snapshot.run_id).exists())
        example.put('a.txt', b'unreported edit\n', root=example.snapshot.workspace)
        with self.assertRaisesRegex(LedgerError, 'changed_files'):
            collect()
        example.put('a.txt', b'before\n', root=example.snapshot.workspace)
        example.document('capture.json', example.document('capture.json') | {'partial': True})
        example.bind()
        with self.assertRaisesRegex(LedgerError, 'execution incomplete'):
            collect()

    def test_empty_result_remains_collection_failure_outside_team_rounds(self):
        example = self.fixture(service_fixtures.DeliveryServiceTests)
        original = DeliveryService.context

        def context(service, run_id):
            run, scope, snapshot, card_hash = original(service, run_id)
            if joint is not None:
                scope['joint_task'] = joint
            return run, scope, snapshot, card_hash

        for joint in (None, {'version': 1}, {'version': 2, 'kind': 'integration', 'integrated': True}):
            with self.subTest(joint=joint), patch.object(DeliveryService, 'context', context):
                with self.assertRaisesRegex(LedgerError, '交付收集失敗'):
                    example.dispatch(edit_plan='no-change')
                result = example.service.result(example.run_id)
                self.assertEqual((result['state'], result['state_reason']), ('FAILED', 'delivery_collection_failed'))
                self.assertIsNone(result['delivery'])
