from contextlib import redirect_stdout
from dataclasses import asdict, replace
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mah.cli import read_card, show_card
from mah.delivery_artifact import DeliveryLimits
from mah.ledger import GrantLedger, LedgerError, policy_for


GOLDEN = """【zMAHarness 委派實作】
【觸發原因】T5 · 使用者明確要求
【寫入檔案】修改 app.py、新增 tests/test_app.py、刪除 舊檔.py
【唯讀檔案】README.md
【規模上限】20 個變更檔案、2,000 行新增與刪除合計、1,048,576 位元組每檔、5,242,880 位元組變更檔案合計、1,048,576 位元組修補檔
【檢查政策】核心檢查。未做外掛程式分析
【模型】sonnet
【Claude CLI 版本】2.1.336
【授權限制】僅派工 1 次
Worker 只能讀寫這些檔案，不能執行指令或連網；測試由主控跑
"""


class DelegateCardTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ledger = GrantLedger(self.root / 'ledger.db')
        self.workspace = self.root / 'worker'
        self.workspace.mkdir()
        self.card = dict(card_id='card', repo_root=str(self.root), task_key='toy', trigger_ids=['T5'],
            prepare_mode='explicit', allowed_templates=['delegate-implement'],
            allowed_targets=[dict(adapter='claude-print', model='sonnet', effort_max='low')],
            max_dispatches=1, ttl_minutes=10, timeout_seconds=30, workspace_path=str(self.workspace),
            task_sha256='a' * 64, delivery_scope=dict(workspace_format='directory-v1', cli_version='2.1.336',
                write_scope={'app.py': 'modify', 'tests/test_app.py': 'create', '舊檔.py': 'delete'},
                read_scope=['README.md', 'app.py', '舊檔.py'], limits=asdict(DeliveryLimits()), policy={'modules': []}))
        # The production capability remains locked pending real Claude acceptance.
        self.policy = replace(policy_for('claude-print'), allows_delegate_implement=True)

    def create(self, **changes):
        path = self.root / 'card.json'
        path.write_text(json.dumps(self.card | changes), encoding='utf-8')
        with patch('mah.ledger.policy_for', return_value=self.policy):
            self.ledger.create_card(**read_card(path, SimpleNamespace(ledger_limits=self.ledger.limits)))
        return self.ledger.get_card('card')

    def test_delegate_card_core_only_golden(self):
        card = self.create()
        output = io.StringIO()
        with redirect_stdout(output):
            show_card(card)
        self.assertEqual(output.getvalue(), GOLDEN)

    def test_delegate_card_lists_configured_checkers(self):
        scope = self.card['delivery_scope'] | {'policy': {'modules': [{'name': 'Semgrep'}]}}
        card = self.create(delivery_scope=scope)
        output = io.StringIO()
        with redirect_stdout(output):
            show_card(card)
        self.assertEqual(output.getvalue(), GOLDEN.replace('未做外掛程式分析', '外掛程式分析（Semgrep）'))

    def test_delegate_card_requires_valid_trigger_mode_and_claude_version(self):
        for changes in ({'trigger_ids': ['T4']}, {'trigger_ids': ['T4', 'T5']}, {'prepare_mode': 'card'},
                        {'delivery_scope': self.card['delivery_scope'] | {'cli_version': None}}):
            with self.subTest(changes=changes), self.assertRaisesRegex(LedgerError, '委派實作'):
                self.create(**changes)
        self.assertIsNone(self.ledger.get_card('card'))

    def t4(self):
        return dict(trigger_ids=['T4'], prepare_mode='card', trigger_evidence=dict(
            controller_pool='chatgpt', worker_pool='claude', threshold=70, evaluated_at='2026-12-10T01:00:00+00:00',
            snapshot=dict(source='app_server', stale=False, window='five_hour', used_percent=70,
                          fetched_at='2026-12-10T00:59:00+00:00', resets_at='2026-12-10T02:00:00+00:00')))

    def test_t4_rejects_mixed_triggers_wrong_adapter_and_invalid_evidence(self):
        t4 = self.t4()
        evidence = t4['trigger_evidence']
        for changes in (
            {'trigger_ids': ['T4', 'T5']},
            {'allowed_targets': [self.card['allowed_targets'][0] | {'adapter': 'fake'}]},
            {'allowed_targets': [self.card['allowed_targets'][0] | {'adapter': 'codex-exec'}]},
            {'trigger_evidence': evidence | {'worker_pool': 'chatgpt'}},
            {'trigger_evidence': evidence | {'evaluated_at': 'yesterday'}},
            {'trigger_evidence': evidence | {'snapshot': evidence['snapshot'] | {'used_percent': 69}}},
            {'trigger_evidence': evidence | {'snapshot': evidence['snapshot'] | {'resets_at': '2026-12-10'}}},
        ):
            with self.subTest(changes=changes), self.assertRaises(LedgerError):
                self.create(**(t4 | changes))
        self.assertIsNone(self.ledger.get_card('card'))

    def test_t4_approval_creates_a_single_grant_only_after_consent(self):
        card = self.create(**self.t4())
        self.assertEqual(self.ledger.list_grants(), [])
        with patch('mah.ledger.policy_for', return_value=self.policy):
            grant_id = self.ledger.approve('card', card['content_sha256'], via='codex_prompt')
            with self.assertRaisesRegex(LedgerError, 'not pending approval'):
                self.ledger.approve('card', card['content_sha256'], via='codex_prompt')
        self.assertEqual(self.ledger.get_grant(grant_id)['max_dispatches'], 1)
        self.assertEqual(len(self.ledger.list_grants()), 1)
