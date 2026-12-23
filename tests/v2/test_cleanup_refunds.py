"""An unreleased launcher needs a complete refusal and refund chain."""
from datetime import timedelta
import unittest
from unittest.mock import patch

from mah.cleanup import cleanup
from mah.config import load_config
from mah.db import transaction
import test_team_parallel


class RefundCleanup(unittest.TestCase):
    def denied(self, reason, *, damage=False):
        case = test_team_parallel.ParallelTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.deny_release(reason)
        instant = case.ledger.clock() + timedelta(days=60)
        with patch.object(case.ledger, "clock", return_value=instant):
            config = load_config(case.config)
            preview, = cleanup(case.manager, config, apply=False)["tasks"]
            self.assertEqual(preview["action"], "delete", preview)
            if damage:
                with transaction(case.manager.database) as db:
                    db.execute("UPDATE run_events SET detail_json=json_remove(detail_json,'$.refund') "
                               "WHERE to_state='CANCELLED'")
            entry, = cleanup(case.manager, config, apply=True)["tasks"]
            self.assertEqual(entry["action"], "keep" if damage else "deleted", entry)

    def test_peer_failure(self):
        self.denied("failed")

    def test_close(self):
        self.denied("closed")

    def test_expiry(self):
        self.denied("expired")

    def test_missing_refund(self):
        self.denied("closed", damage=True)
