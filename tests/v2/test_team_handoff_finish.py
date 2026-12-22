"""Follow transferred team commands from a synthetic working copy through writeback."""
from contextlib import closing
import json
import shlex
import sqlite3
import sys
from unittest.mock import DEFAULT, patch

from mah import joint_service, safe_apply
from test_team_service import TeamCase


class TeamHandoffFinishTests(TeamCase):
    files = {"main.txt": b"controller\n", "one.txt": b"one\n", "two.txt": b"two\n"}

    def setUp(self):
        super().setUp()
        self.workers[1]["depends"] = ["worker-1"]
        self.fail = self.root / "fail-check"
        check = (f"from pathlib import Path; assert all(Path(k).read_bytes() == v for k,v in {self.files!r}.items()); "
                 f"assert not Path({str(self.fail)!r}).exists()")
        self.start([dict(test_id="combined", argv=[sys.executable, "-I", "-B", "-c", check])])
        (self.controller / "main.txt").write_bytes(self.files["main.txt"])
        self.round(1, "worker-1", {"one.txt": "one\n"})

    def project(self):
        return {p.name: p.read_bytes() for p in self.repo.iterdir() if p.is_file()}

    def follow(self, result, action, *, edits=None):
        # Supply only the offline input file or a synthetic author's actual reply.
        # In particular, do not reconstruct task, controller, lease or report pins.
        command = result["decision_steps"]["apply"] if action == "apply" else result["next_step"]
        argv = shlex.split(command)
        self.assertEqual(argv[:3], ["mah", "team", action])
        for flag, value in zip(self.common[::2], self.common[1::2]):
            self.assertEqual(argv.count(flag), 1, command)
            self.assertEqual(argv[argv.index(flag) + 1], value, command)
        if edits is not None:
            argv[argv.index("<修改檔.json>")] = self.json_file(edits)
        if action == "apply":
            self.assertEqual(argv[argv.index("--report-sha256") + 1], result["report_sha256"])
            argv[argv.index("final:<決定代號>")] = "final:reviewed"
            argv[argv.index("<作者理由>")] = "作者確認三份成果"
        return self.cli(*argv[1:])

    def transfer(self, to, stage):
        sent = self.call("handoff", "--to", to, "--operation-id", "move-" + to)
        self.common = ["--task-id", "sample", "--controller-id", to, "--lease", sent["lease"]]
        view = self.follow(sent, "takeover")
        self.assertEqual(view["lease"], sent["lease"])
        state = self.call("status")
        self.assertEqual(state["stage"], stage)
        self.assertEqual(view["next_step"], state["next_step"])
        return view

    def pending_report(self):
        self.round(1, "worker-2", {"two.txt": "two\n"})
        self.call("integrate")
        self.call("accept")

    def check_decision(self, report):
        # Observe the actual count independently of the CLI's projection.
        with closing(sqlite3.connect(self.ledger.database.as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute("SELECT payload_json FROM delivery_events WHERE kind='decision'").fetchall()
        self.assertEqual(len(rows), 1)
        decision = json.loads(rows[0][0])
        self.assertEqual(decision["decision"], "accept_and_apply")
        self.assertEqual(decision["decision_ref"], "final:reviewed")
        self.assertEqual(decision["report_sha256"], report["report_sha256"])

    def test_first_round_and_pending_acceptance_handoffs_apply_all_three_changes(self):
        view = self.transfer("second", "developing")
        run = self.follow(view, "dispatch", edits={"two.txt": "two\n"})
        accepted = self.follow(run, "accept-worker")
        self.assertEqual(accepted["run_id"], run["run_id"])
        self.assertEqual(self.follow(accepted, "integrate")["stage"], "pending_acceptance")
        view = self.transfer("third", "pending_acceptance")
        verified = self.follow(view, "accept")
        self.assertEqual(verified["tests"][0]["status"], "passed")
        report = self.follow(verified, "report")
        self.assertEqual(self.project(), dict.fromkeys(self.files, b"base\n"))
        self.assertEqual(self.follow(report, "apply")["stage"], "completed")
        self.assertEqual(self.call("status")["stage"], "completed")
        self.assertEqual(self.project(), self.files)
        self.check_decision(report)

    def test_pending_report_then_two_decision_handoffs_and_lost_apply_reply(self):
        self.pending_report()
        report = self.follow(self.transfer("second", "pending_report"), "report")
        for successor in ("third", "fourth"):
            view = self.transfer(successor, "awaiting_decision")
            self.assertEqual(view["packet"]["report_sha256"], report["report_sha256"])
        same = self.follow(view, "report")
        for key in ("report_sha256", "text", "patch_path"):
            self.assertEqual(same[key], report[key])
        with patch.object(safe_apply, "_install", wraps=safe_apply._install) as install:
            for _ in range(2):
                result = self.follow(same, "apply")
                self.assertEqual(result["stage"], "completed")
                self.assertEqual(result["phase"], "applied")
                self.assertEqual(self.project(), self.files)
                self.check_decision(report)
        self.assertEqual(install.call_count, len(self.files))
        self.call("apply", "--decision-ref", "final:other", "--reason", "另一個決定",
                  "--report-sha256", report["report_sha256"], code=10)
        self.check_decision(report)

    def test_failed_acceptance_after_handoff_only_reopens_bound_logs(self):
        self.round(1, "worker-2", {"two.txt": "two\n"})
        self.call("integrate")
        self.transfer("second", "pending_acceptance")
        self.fail.touch()
        failed = self.call("accept", code=30)
        self.assertEqual(failed["stage"], "acceptance_failed")
        self.fail.unlink()
        with patch.object(joint_service, "_run_tests", side_effect=AssertionError("second execution")):
            view = self.call("takeover")
            self.assertEqual(view["next_step"], failed["next_step"])
            self.assertEqual(self.cli(*shlex.split(view["next_step"])[1:], code=30), failed)
            self.call("handoff", "--to", "third", "--operation-id", "failed", code=10)
        self.assertEqual(self.project(), dict.fromkeys(self.files, b"base\n"))

    def test_handoff_before_first_write_resumes_without_another_decision(self):
        self.pending_report()
        report = self.call("report")
        with patch.object(safe_apply, "apply_accepted", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.call("apply", "--report-sha256", report["report_sha256"],
                      "--decision-ref", "final:reviewed", "--reason", "作者確認三份成果")
        self.assertEqual(self.project(), dict.fromkeys(self.files, b"base\n"))
        view = self.transfer("second", "write_pending")
        replay = self.call("apply", "--report-sha256", report["report_sha256"],
                           "--decision-ref", "final:reviewed", "--reason", "作者確認三份成果")
        self.assertEqual(replay["stage"], "write_pending")
        self.assertEqual(replay["next_step"], view["next_step"])
        self.assertEqual(self.project(), dict.fromkeys(self.files, b"base\n"))
        self.assertEqual(self.follow(view, "recover")["stage"], "completed")
        self.assertEqual(self.project(), self.files)
        self.check_decision(report)

    def test_handoff_after_partial_write_undoes_only_installed_files(self):
        self.pending_report()
        report = self.call("report")
        with (patch.object(safe_apply, "_install", wraps=safe_apply._install, side_effect=[DEFAULT, KeyboardInterrupt]),
              patch.object(safe_apply, "_rollback", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            self.call("apply", "--report-sha256", report["report_sha256"],
                      "--decision-ref", "final:reviewed", "--reason", "作者確認三份成果")
        self.assertEqual(sum(value != b"base\n" for value in self.project().values()), 1)
        view = self.transfer("second", "write_pending")
        self.assertEqual(self.follow(view, "recover")["stage"], "rolled_back")
        self.assertEqual(self.project(), dict.fromkeys(self.files, b"base\n"))
        self.check_decision(report)
