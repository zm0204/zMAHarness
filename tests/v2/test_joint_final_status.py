"""Terminal status must not project a development check over the written tree."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from mah import joint_service as joint


class FinalStatusTests(unittest.TestCase):
    def test_only_terminal_views_hide_observations(self):
        reader = SimpleNamespace(ledger=None)
        for step in ("done", "rejected", "writeback_stopped", "expired_unapplied", "recover_apply"):
            with self.subTest(step=step):
                raw = dict(next=step, task_id="demo", card_id="card", integration=dict(run_id="integrated"),
                           applied=None, joint=dict(action="stop_and_inspect", worker_state="invalid_result"))
                with (patch.object(joint, "status_reader", return_value=reader),
                      patch.object(joint, "stable_read", side_effect=lambda _, read: read()),
                      patch.object(joint, "_status", return_value=raw)):
                    view = joint.status(reader, None, "demo")
                    self.assertEqual(view["next"], step)
                    if step == "recover_apply":
                        self.assertEqual(view["joint"]["worker_state"], "invalid_result")
                    else:
                        self.assertNotIn("joint", view)
                        self.assertIn("mah audit integrated", view["next_instruction"])
                    self.assertIn("joint", joint.status(reader, None, "demo", include_checkpoint=True))
