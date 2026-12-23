"""A blocked team gate ends the retention wait, an unfinished gate never does."""
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from mah.cleanup import cleanup
from mah.config import load_config
from mah.delivery_protocol import runner
from test_import_retention import RetentionCase


class GateRetention(RetentionCase):
    def blocked(self, integration):
        ref = self.review()
        card = self.propose(ref)
        self.approve(card)
        if integration:
            (Path(card["controller_workspace"]) / "main.txt").write_bytes(b"new")
            self.round(1, "worker-1", {"one.txt": "one"})
            self.round(1, "worker-2", {"two.txt": "two"})
        gate = runner.run_gate

        def block(*args, **kwargs):
            # The ledger has only check_started while the checker is running.
            self.assertEqual(self.tasks()[0]["action"], "keep")
            self.assertFalse(self.cleanup(ref, 400)["removed"])
            return gate(*args, **kwargs) | dict(verdict="BLOCKED", category="checker_error", reason="interrupted")

        with patch.object(runner, "run_gate", block):
            if integration:
                self.call("integrate", code=30)
            else:
                self.dispatch(1, "worker-1", {"one.txt": "first"}, code=30)
        state = self.call("status")
        self.assertEqual(state["stop_reason"], "failed")
        if integration:
            self.assertEqual(state["stage"], "gate_blocked")
        with patch("mah.cleanup.utc_now", return_value=self.now + timedelta(days=60)):
            self.assertEqual(self.call("status")["stop_reason"], "failed")
        with patch.object(self.ledger, "clock", return_value=self.now + timedelta(days=60)):
            entry, = cleanup(self.manager, load_config(self.config), apply=False)["tasks"]
            self.assertEqual(entry["action"], "delete", entry)
            self.assertLess(entry["last_event_at"], state["grant_expires_at"])
        self.boundary(ref, "gate_blocked")

    def test_terminal_worker_gate(self):
        self.blocked(False)

    def test_terminal_integration_gate(self):
        self.blocked(True)
