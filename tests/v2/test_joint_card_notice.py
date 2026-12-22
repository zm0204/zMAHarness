"""Only acceptance plans run locally by mah carry the host execution notice."""
import unittest

from mah.delegate_card import delegate_card_text
from test_team_plan_display import example_card


NOTICE = "測試在你的電腦上執行，沒有隔離"


def joint_card(*, integrated=False):
    card = example_card()
    scope = card["delivery_scope"]
    team = scope["joint_task"]
    plan = team["integration_acceptance_plan"]
    joint = dict(version=1, task_id="menu", controller=team["controller"], shared=team["shared"],
                 worker=team["workers"][0])
    if integrated:
        joint["integrated"] = True
    else:
        joint["integration_acceptance_plan"] = plan
    writes = ["app.py", "api.py"] if integrated else ["api.py"]
    scope.update(joint_task=joint, acceptance_plan=plan if integrated else [],
                 read_scope=["contract.txt"], write_scope=dict.fromkeys(writes, "modify"))
    card.update(timeout_seconds=30, allowed_targets=card["allowed_targets"][:1])
    return card


class AcceptanceCardTests(unittest.TestCase):
    def assert_notice_by_plan(self, card):
        text = delegate_card_text(card)
        self.assertEqual(text.count(NOTICE), 1)
        line, = (line for line in text.splitlines() if line.startswith("【整合後獨立驗收】"))
        self.assertIn('menu-test（工作目錄 .）["python", "-B", "-m", "unittest", "test_menu"]', line)
        self.assertIn(NOTICE, line)

    def test_joint_and_integration_cards_show_local_execution(self):
        self.assert_notice_by_plan(joint_card())
        self.assert_notice_by_plan(joint_card(integrated=True))

    def test_team_and_derived_integration_cards_show_local_execution(self):
        card = example_card()
        self.assert_notice_by_plan(card)
        scope = card["delivery_scope"]
        scope["acceptance_plan"] = scope["joint_task"]["integration_acceptance_plan"]
        scope["joint_task"] = dict(version=2, kind="integration", integrated=True, task_id="menu",
                                   joint_card_id="team", joint_grant_id="origin")
        self.assert_notice_by_plan(card)

    def test_empty_plan_and_round_cards_have_no_notice(self):
        card = joint_card()
        del card["delivery_scope"]["joint_task"]["integration_acceptance_plan"]
        self.assertNotIn(NOTICE, delegate_card_text(card))
        card["delivery_scope"]["joint_task"] = dict(version=2, kind="round", task_id="menu",
            participant="worker-1", round=1, joint_card_id="team", joint_grant_id="origin")
        self.assertNotIn(NOTICE, delegate_card_text(card))

    def test_standalone_delegate_uses_controller_supplied_evidence(self):
        card = joint_card(integrated=True)
        del card["delivery_scope"]["joint_task"]
        text = delegate_card_text(card)
        self.assertIn("測試由主控跑", text)
        self.assertNotIn(NOTICE, text)
