"""Managed write outputs through Python stand-ins only."""
from unittest.mock import patch

from test_proposal_flows import JointCase, StandInCase, ONE, edit
from test_output_imports import MULTILINE


def statement():
    return dict(summary="password: CANARYPW1", blocked_reason="token: |\n  CANARYPW2",
                open_questions=["api_key=CANARYPW3", *MULTILINE],
                template_payload=dict(changed_files=[], commands_run=[], notes="Authorization: Bearer CANARYPW4"))


class JointOutputTests(JointCase):
    def test_accepted_statement_and_sealed_result(self):
        self.reply("worker", edits=[edit("one.txt", ("base", "CANARY_EDIT"))], result=statement())
        self.approve()
        self.send()
        received = self.joint("accept-worker")
        run = self.worker_run()
        self.assertIn(b"CANARY_EDIT", self.workspace()["one.txt"])
        self.assertNotIn("CANARY", str(received["worker_self_report"]))
        for name in ("result.json", f"delivery/{run}/evidence/result.json"):
            self.assertNotIn("CANARY", str(self.evidence(run, name)))

    def test_earlier_unmasked_result_is_displayed_safely_without_rewriting(self):
        self.reply("worker", edits=[edit("one.txt", ("base", "changed"))], result=statement())
        self.approve()
        with patch("mah.worker_result.masked_result", side_effect=lambda doc, **kw: doc):
            self.send()
        run = self.worker_run()
        path = self.root / "state/runs" / run / "delivery" / run / "evidence/result.json"
        original = path.read_bytes()
        self.assertIn(b"CANARY", original)
        self.assertNotIn("CANARY", str(self.joint("accept-worker")["worker_self_report"]))
        self.assertEqual(path.read_bytes(), original)


class TeamOutputTests(StandInCase):
    def test_accepted_statement_and_sealed_result(self):
        self.workers[0].update(adapter="claude-print", model="sonnet", effort="low")
        self.reply(ONE, result=statement(), write={"one.txt": "changed"})
        self.start()
        run = self.call("dispatch", "--worker", ONE, "--round", 1)["run_id"]
        received = self.call("accept-worker", "--run-id", run)
        self.assertNotIn("CANARY", str(received))
        self.assertTrue(received["worker_statement"]["risks"])
        for name in ("result.json", f"delivery/{run}/evidence/result.json"):
            self.assertNotIn("CANARY", str(self.evidence(run, name)))
