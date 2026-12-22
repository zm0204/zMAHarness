"""Lease, author consent and expiry boundaries through the public offline CLI."""
from datetime import datetime
from io import StringIO
import shlex
import unittest
from unittest.mock import DEFAULT, patch

from mah import cli
import test_team_commands as commands
from test_team_service import TeamCase


def transfer(case, to="second"):
    sent = case.call("handoff", "--to", to, "--operation-id", "move-" + to)
    case.common = ["--task-id", "sample", "--controller-id", to]
    view = case.call("takeover")
    case.assertEqual(view["lease"], sent["lease"])
    case.common += ["--lease", view["lease"]]
    case.assertEqual(view["next_step"], case.call("status")["next_step"])
    for flag in ("--controller-id " + to, "--lease " + view["lease"]):
        case.assertIn(flag, view["next_step"])
    return view


def decision(report):
    return (*commands.DECISION, "--report-sha256", report["report_sha256"])


class TeamHandoffProtectionTests(TeamCase):
    def setUp(self):
        super().setUp()
        self.start()
        (self.controller / "main.txt").write_bytes(b"main\n")
        self.first = self.round(1, "worker-1", {"one.txt": "one\n"})["run_id"]
        self.round(1, "worker-2", {"two.txt": "two\n"})
        self.call("integrate")

    def at(self, expiry):
        instant = datetime.fromisoformat(expiry)
        self.enterContext(patch("mah.cli.GrantLedger", return_value=self.ledger))
        self.enterContext(patch.object(self.ledger, "clock", return_value=instant))
        self.enterContext(patch("mah.cleanup.utc_now", return_value=instant))

    def follow(self, view, action):
        program, group, command, *args = shlex.split(view["next_step"])
        self.assertEqual((program, group, command), ("mah", "team", action))
        return self.cli(group, command, *args)

    def unchanged(self):
        files = {p.name: p.read_bytes() for p in self.repo.iterdir() if p.is_file()}
        self.assertEqual(files, dict.fromkeys(("main.txt", "one.txt", "two.txt"), b"base\n"))
        self.assertEqual((self.controller / "main.txt").read_bytes(), b"main\n")

    def test_all_team_writers_fence_old_controllers_and_missing_or_stale_leases(self):
        self.call("accept")
        report = self.call("report")
        transfer(self)
        old = self.common.copy()
        transfer(self, "third")
        current = self.common
        absent = self.root / "missing.json"
        writers = (
            ("prepare", "--repo", self.repo, "--task-file", absent, "--controller-file", "main.txt",
             "--workers-file", absent, "--plan-file", absent),
            ("dispatch", "--worker", "worker-1", "--round", 2, "--edits-file", absent),
            ("accept-worker", "--run-id", self.first),
            ("post", "--request-id", "post", "--body-file", absent),
            ("decide", "--decision-ref", "choice", "--body-file", absent),
            ("integrate",), ("accept",), ("report", "--self-tests-file", absent),
            ("apply", *decision(report)), ("reject", *decision(report)), ("recover",),
            ("handoff", "--to", "fourth", "--operation-id", "next"),
        )
        before = self.call("status")
        original = self.ledger.database.read_bytes()
        identities = (old[:4], old, old[:4] + current[4:], current[:4], current[:4] + old[4:])
        with (patch("mah.cli.require_unsandboxed_dispatch", side_effect=AssertionError("write probe")),
              patch("mah.cli._team_json", side_effect=AssertionError("file read")),
              patch("mah.team_service._run_fake", side_effect=AssertionError("worker launch")),
              patch("mah.team_service._collect", side_effect=AssertionError("collection"))):
            for identity in identities:
                for action, *options in writers:
                    with self.subTest(identity=identity, action=action):
                        denied = self.cli("team", action, *identity, *options, code=10)
                        self.assertRegex(denied["error"], "交接|主控|租約")
                        if identity[3] == current[3]:
                            self.assertIn("mah team takeover", denied["error"] + denied["next_step"])
                        self.assertEqual(self.ledger.database.read_bytes(), original)
                        self.unchanged()
        self.assertEqual(self.call("status"), before)

    def test_transfer_after_precheck_still_fences_apply(self):
        self.call("accept")
        report = self.call("report")
        transfer(self)

        def during_probe(*args):
            transfer(self, "third")
            return DEFAULT

        with patch("mah.cli.require_unsandboxed_dispatch", wraps=cli.require_unsandboxed_dispatch,
                   side_effect=during_probe) as probe:
            self.call("apply", *decision(report), code=10)
        probe.assert_called_once()
        self.assertEqual(self.call("status")["stage"], "awaiting_decision")
        self.unchanged()

    def test_reject_before_acceptance_and_replay_only_same_decision(self):
        transfer(self)
        self.call("reject", *commands.DECISION, "--report-sha256", "0" * 64, code=10)
        self.assertEqual(self.call("reject", *commands.DECISION)["stage"], "rejected")
        saved = self.ledger.database.read_bytes()
        self.assertEqual(self.call("reject", *commands.DECISION)["stage"], "rejected")
        self.call("reject", "--decision-ref", "final:other", "--reason", "不同決定", code=10)
        self.assertEqual(self.ledger.database.read_bytes(), saved)
        self.unchanged()

    def test_reject_expired_acceptance_still_requires_original_report(self):
        self.call("accept")
        report = self.call("report")
        transfer(self)
        self.at(report["expires_at"])
        self.assertEqual(self.call("status")["stage"], "acceptance_expired")
        self.call("apply", *decision(report), code=10)
        self.call("reject", *commands.DECISION, code=10)
        self.call("reject", *commands.DECISION, "--report-sha256", "0" * 64, code=10)
        self.assertEqual(self.call("reject", *decision(report))["stage"], "rejected")
        self.unchanged()

    def test_unverified_expired_grant_offers_rejection_with_and_without_handoff(self):
        self.at(self.call("status")["grant_expires_at"])
        status = self.call("status")
        self.assertEqual(status["stop_reason"], "expired")
        self.assertIn("mah team reject", status["next_step"])
        self.assertNotIn("--lease", status["next_step"])
        view = transfer(self)
        self.assertIn("mah team reject", view["next_step"])
        self.assertNotIn("mah team accept", view["next_step"])
        self.assertEqual(self.call("reject", *commands.DECISION)["stage"], "rejected")
        self.unchanged()

    def test_unverified_grant_expiring_after_transfer_only_allows_rejection(self):
        transfer(self)
        self.at(self.call("status")["grant_expires_at"])
        view = self.call("takeover")
        self.assertEqual(self.call("status")["next_step"], view["next_step"])
        self.assertIn("mah team reject", view["next_step"])
        self.call("accept", code=12)
        self.assertEqual(self.call("reject", *commands.DECISION)["stage"], "rejected")
        self.unchanged()

    def test_reopen_pinned_report_and_refuse_changed_self_tests(self):
        self.call("accept")
        notes = self.json_file({"controller": [dict(test_id="initial", status="passed")]})
        other = self.json_file({"controller": [dict(test_id="different", status="passed")]})
        original = self.call("report", "--self-tests-file", notes)
        view = transfer(self)
        self.assertEqual(view["packet"]["report_sha256"], original["report_sha256"])
        before = self.ledger.database.read_bytes()
        reopened = self.follow(view, "report")
        same = self.call("report", "--self-tests-file", notes)
        denied = self.call("report", "--self-tests-file", other, code=10)
        self.assertIn("自測", denied["error"])
        for copy in (reopened, same, self.call("report")):
            for key in ("text", "report_sha256", "patch_path", "blockers"):
                self.assertEqual(copy[key], original[key])
        self.assertEqual(self.ledger.database.read_bytes(), before)
        self.unchanged()

    def test_renew_expired_acceptance_after_handoff_then_transfer_new_report(self):
        self.call("accept")
        first = self.call("report")
        transfer(self)
        self.at(first["expires_at"])
        expired = transfer(self, "third")
        self.call("apply", *decision(first), code=10)
        accepted = self.follow(expired, "accept")
        self.assertEqual(accepted["stage"], "pending_report")
        self.call("apply", *decision(first), code=10)
        new = self.follow(accepted, "report")
        self.assertNotEqual(first["report_sha256"], new["report_sha256"])
        self.assertEqual(new["stage"], "awaiting_decision")
        latest = transfer(self, "fourth")
        self.assertEqual(latest["packet"]["report_sha256"], new["report_sha256"])
        self.call("apply", *decision(first), code=10)
        self.call("reject", *decision(first), code=10)
        self.unchanged()
        self.assertEqual(self.call("apply", *decision(new))["stage"], "completed")
        for name in ("main", "one", "two"):
            self.assertEqual((self.repo / (name + ".txt")).read_bytes(), (name + "\n").encode())


class TeamHandoffTerminalTests(unittest.TestCase):
    def test_original_manual_card_still_needs_terminal_for_apply_and_reject(self):
        for action in ("apply", "reject"):
            with self.subTest(action=action):
                case = commands.TeamCommandTests()
                self.addCleanup(case.doCleanups)
                case.setUp()
                report = case.ready(manual_card=True)
                transfer(case)
                with patch("sys.stdin", StringIO()):
                    self.assertIn("終端", case.call(action, *decision(report), code=10)["error"])
                args = ("team", action, *case.common, *decision(report))
                options = dict(challenge=action.upper() + " sample", report=report)
                case.terminal(*args, **options, wrong=True)
                self.assertEqual(case.call("status")["stage"], "awaiting_decision")
                case.assert_project()
                case.terminal(*args, **options)
                self.assertEqual(case.call("status")["stage"], "completed" if action == "apply" else "rejected")
                case.assert_project(applied=action == "apply")
