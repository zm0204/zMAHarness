"""Team succession at the independent acceptance and author decision boundary."""
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from mah import safe_apply, team_delivery, team_service
from mah.delivery_service import DeliveryService
from mah.joint_handoff import _writer
from mah.ledger import LedgerError
from test_team_service import TeamCase


class TeamHandoffDeliveryTests(TeamCase):
    lease = None

    def integrate(self):
        self.start()
        (self.controller / "main.txt").write_bytes(b"controller\n")
        self.round(1, "worker-1", {"one.txt": "one\n"})
        self.round(1, "worker-2", {"two.txt": "two\n"})
        self.delivery_id = self.call("integrate")["delivery"]["delivery_id"]
        # Share one deterministic instant between the CLI and the direct
        # delivery callbacks, including on hosts whose wall clock regresses.
        approved = team_service._find(self.manager, "sample", "lead")["approved_at"]
        now = datetime.fromisoformat(approved) + timedelta(minutes=5)
        self.enterContext(patch.object(self.ledger, "clock", return_value=now))
        self.enterContext(patch("mah.cli.GrantLedger", return_value=self.ledger))

    def advance(self, function, **kwargs):
        # Exercise the same writer boundary as a team command.
        with _writer(self.manager, "sample"):
            parent = team_service._parent(self.manager, "sample", self.common[3],
                                          lease=self.lease, action=function.__name__)
            return function(self.manager, self.root / "delivery", parent["grant_id"], **kwargs)

    def transfer(self, expected, to="second"):
        sent = self.call("handoff", "--to", to, "--operation-id", "move-" + to)
        self.common = ["--task-id", "sample", "--controller-id", to]
        view = self.call("takeover")
        self.assertEqual(view["next"], expected)
        self.assertEqual(view["lease"], sent["lease"])
        self.lease = view["lease"]
        self.common += ["--lease", self.lease]
        return view

    def decision(self):
        report = self.advance(team_delivery.report)
        return dict(report_sha256=report["report_sha256"], decision_ref="final:reviewed", reason="作者已確認")

    def check_decision(self, action, sha):
        events = DeliveryService(self.manager).history(self.delivery_id)
        decisions = [e["payload"] for e in events if e["kind"] == "decision"]
        self.assertEqual([(d["decision"], d["report_sha256"]) for d in decisions], [(action, sha)])

    def test_pending_report_transfers_unchanged_and_applies_once(self):
        self.integrate()
        self.advance(team_delivery.accept)
        decision = self.decision()
        view = self.transfer("await_user_decision")
        self.assertEqual(view["integration"]["report_sha256"], decision["report_sha256"])
        self.assertEqual(view["packet"]["report_sha256"], decision["report_sha256"])
        self.assertIn("main.txt", view["controller_changes"])
        with self.assertRaises(LedgerError):
            self.advance(team_delivery.report)
        for action in ("accept", "report", "apply", "reject", "recover"):
            with self.subTest(action=action), _writer(self.manager, "sample"), self.assertRaises(LedgerError):
                team_service._parent(self.manager, "sample", "lead", lease=self.lease, action=action)
        with self.assertRaises(LedgerError):
            self.advance(team_delivery.apply, **(decision | {"report_sha256": "0" * 64}))
        self.assertEqual(self.advance(team_delivery.apply, **decision)["phase"], "applied")
        self.call("handoff", "--to", "third", "--operation-id", "after-apply", code=10)
        self.check_decision("accept_and_apply", decision["report_sha256"])
        self.assertEqual((self.repo / "one.txt").read_bytes(), b"one\n")

    def test_accept_and_report_after_transfer_then_reject_is_terminal(self):
        self.integrate()
        self.transfer("accept")
        self.advance(team_delivery.accept)
        self.transfer("report", to="third")
        decision = self.decision()
        self.advance(team_delivery.reject, **decision)
        self.call("handoff", "--to", "fourth", "--operation-id", "after-reject", code=10)
        self.check_decision("reject", decision["report_sha256"])
        self.assertEqual((self.repo / "main.txt").read_bytes(), b"base\n")

    def test_interrupted_write_transfers_for_recovery_only(self):
        self.integrate()
        self.advance(team_delivery.accept)
        decision = self.decision()
        install = safe_apply._install

        def interrupt(*args):
            install(*args)
            raise KeyboardInterrupt

        with (patch.object(safe_apply, "_install", interrupt),
              patch.object(safe_apply, "_rollback", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.advance(team_delivery.apply, **decision)
        view = self.transfer("recover_apply")
        self.assertEqual(view["integration"]["report_sha256"], decision["report_sha256"])
        for action in ("accept", "report", "apply", "reject", "dispatch", "integrate"):
            with self.subTest(action=action), _writer(self.manager, "sample"), self.assertRaises(LedgerError):
                team_service._parent(self.manager, "sample", "second", lease=self.lease, action=action)
        self.assertEqual(self.advance(team_delivery.recover)["phase"], "rolled_back")
        self.check_decision("accept_and_apply", decision["report_sha256"])
        for path in ("main.txt", "one.txt", "two.txt"):
            self.assertEqual((self.repo / path).read_bytes(), b"base\n")

    def test_expired_or_closed_grant_cannot_transfer(self):
        self.start()
        args = ("handoff", "--to", "second", "--operation-id", "move")
        with (patch("mah.cli.GrantLedger", return_value=self.ledger),
              patch.object(self.ledger, "clock", return_value=datetime(2099, 1, 1, tzinfo=UTC))):
            self.call(*args, code=12)
        self.ledger.close(team_service._find(self.manager, "sample", "lead")["grant_id"])
        self.call(*args, code=12)
