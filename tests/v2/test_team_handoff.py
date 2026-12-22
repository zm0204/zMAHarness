"""Controller changes through the public team CLI, with local synthetic repositories."""
from contextlib import closing
from hashlib import sha256
import json
import shlex
from unittest.mock import patch

from mah import team_discussion, team_stage
from mah.db import connect_read_only, transaction
from mah.joint_handoff import _key
from mah.ledger import GrantLedger
from test_team_messages import ONE, TWO, REQUIREMENT, TECHNICAL, MESSAGE, RULING
from test_team_service import TeamCase


class TeamHandoffTests(TeamCase):
    def move(self, to, operation, *options):
        sent = self.call("handoff", "--to", to, "--operation-id", operation, *options)
        self.common = ["--task-id", "sample", "--controller-id", to]
        view = self.call("takeover")
        self.assertEqual(view["lease"], sent["lease"])
        self.common.extend(["--lease", sent["lease"]])
        if view["next"] == "dispatch":
            # Validate the whole executable command, then expose just the
            # assignment to the round-selection assertions below.
            args = shlex.split(view["next_step"])
            self.assertEqual(args[:3], ["mah", "team", "dispatch"])
            self.assertEqual(args[3:9], self.common)
            self.assertEqual(args[-2:], ["--edits-file", "<修改檔.json>"])
            self.assertEqual(view["next_step"], self.call("status")["next_step"])
            view = view | {"next_step": shlex.join(args[:3] + args[9:-2])}
        return view

    def other_task(self):
        other = TeamCase()
        other.setUp()
        self.addCleanup(other.doCleanups)
        other.config = self.config
        other.common[1] = "another"
        other.start()
        reply = other.call("handoff", "--to", "second", "--operation-id", "first")
        other.common[3] = "second"
        other.common.extend(["--lease", reply["lease"]])
        return other

    def test_two_transfers_preserve_rounds_and_stale_inputs_through_integration(self):
        self.workers[1]["depends"] = [ONE]
        self.start()
        (self.controller / "main.txt").write_bytes(b"controller\n")
        self.round(1, ONE, {"one.txt": "one\n"})
        self.round(1, TWO, {"two.txt": "two\n"})
        view = self.move("second", "first")
        self.assertEqual(view["workers"][ONE]["used"], 1)
        self.assertEqual(view["workers"][TWO]["depends"], [ONE])
        self.assertEqual(view["workers"][TWO]["write_scope"], ["two.txt"])
        self.round(2, ONE, {"one.txt": "new\n"})
        previous = self.common.copy()
        view = self.move("third", "second")
        self.assertEqual(view["epoch"], 2)
        self.assertEqual(view["stale"], [TWO])
        self.assertEqual(view["workers"][ONE]["latest"]["round"], 2)
        self.assertEqual(view["workers"][ONE]["remaining"], 0)
        self.assertEqual(view["next_step"], "mah team dispatch --worker worker-2 --round 2")
        self.cli("team", "integrate", *previous, code=10)
        self.dispatch(3, ONE, {}, code=10)
        self.assertTrue(self.round(2, TWO, {})["no_change"])
        self.assertEqual(self.call("takeover")["next"], "integrate")
        self.assertEqual(self.call("integrate")["gate"], "ready")
        self.assertEqual(self.call("takeover")["next"], "accept")
        self.assertEqual(self.call("status")["card_id"], self.prepared["card_id"])

    def test_stale_controller_cannot_advance_or_bypass_through_collect(self):
        self.start()
        run = self.dispatch(1, ONE, {"one.txt": "one\n"})["run_id"]
        old = self.common.copy()
        self.move("second", "first")
        current = self.common.copy()
        before = self.call("status")
        original = self.ledger.database.read_bytes()
        with (patch("mah.cli.require_unsandboxed_dispatch", side_effect=AssertionError("write probe")),
              patch("mah.team_service._prepare_workers", side_effect=AssertionError("version probe")),
              patch("mah.team_service._run_fake", side_effect=AssertionError("launched")),
              patch("mah.team_service._collect", side_effect=AssertionError("collected")),
              patch("mah.team_service._publish", side_effect=AssertionError("published"))):
            self.common = old
            self.prepare(code=10)
            self.dispatch(1, TWO, {"two.txt": "bad"}, code=10)
            self.call("accept-worker", "--run-id", run, code=10)
            self.call("post", "--request-id", "post", "--body-file", self.json_file(REQUIREMENT), code=10)
            self.call("post", "--request-id", "post", "--body-file", self.root / "absent", code=10)
            self.call("decide", "--decision-ref", "reply", "--body-file", self.json_file({}), code=10)
            self.call("integrate", code=10)
            self.call("handoff", "--to", "third", "--operation-id", "more", code=10)
            self.cli("collect", run, code=10)
        self.assertEqual(self.ledger.database.read_bytes(), original)
        self.assertEqual((self.controller / "main.txt").read_bytes(), b"base\n")
        self.common = current
        self.assertEqual(self.call("status"), before)
        self.assertTrue(self.call("accept-worker", "--run-id", run)["received"])

    def test_missing_foreign_and_reused_alias_leases(self):
        self.start()
        other = self.other_task()
        first = self.move("second", "first")
        self.assertRegex(first["lease"], r"^1\.[0-9a-f]{64}$")
        self.move("lead", "second")
        latest = self.move("second", "third")
        for options in ([], ["--lease", other.common[-1]], ["--lease", first["lease"]]):
            with self.subTest(options=options):
                self.cli("team", "post", *self.common[:4], *options, "--request-id", "new",
                         "--body-file", self.json_file(REQUIREMENT), code=10)
        self.call("takeover", "--lease", first["lease"], code=10)
        self.assertEqual(latest["epoch"], 3)
        self.publish(REQUIREMENT, "new")
        self.assertEqual(self.call("status")["discussion"]["controller_id"], "second")

    def test_lost_reply_replays_only_identical_latest_request(self):
        self.start()
        first = ("handoff", "--to", "second", "--operation-id", "move")
        sent = self.call(*first)
        (self.controller / "main.txt").write_bytes(b"later\n")
        self.assertEqual(sent, self.call(*first))
        self.call(*first, "--to", "third", code=10)
        self.call(*first, "--confirm-controller-sha256", "0" * 64, code=10)
        (self.controller / "main.txt").write_bytes(b"base\n")
        self.common[3] = "second"
        self.common += ["--lease", sent["lease"]]
        self.call(*first, "--to", "third", code=10)
        self.move("third", "next")
        self.cli("team", *first, "--task-id", "sample", "--controller-id", "lead", code=10)
        self.call(*first, code=10)
        self.assertEqual(self.call("takeover")["epoch"], 2)

    def test_messages_disputes_and_review_follow_successor_exactly_once(self):
        self.task.write_bytes(b"Update files.\nPrivate material: /private/example")
        self.start()
        self.publish(REQUIREMENT, "brief")
        posts = [TECHNICAL, TECHNICAL | dict(kind="ambiguity", summary="Choice", detail="Unshared detail")]
        run = self.dispatch(1, ONE, {"one.txt": "one"}, posts=posts)["run_id"]
        view = self.move("second", "first")
        self.assertEqual(view["discussion"]["unprocessed"], [run])
        accept = ("accept-worker", "--run-id", run)
        self.assertEqual(self.call(*accept), self.call(*accept))
        result = self.round(1, TWO, {"two.txt": "two"}, posts=[MESSAGE | dict(actor="user")])
        view = self.move("third", "second")
        self.assertEqual(view["discussion"]["needs_review"], [result["run_id"]])
        for private in ("Unshared detail", "Private material", str(self.root), "controller_workspace", "argv"):
            self.assertNotIn(private, json.dumps(view, ensure_ascii=False))
        self.assertEqual([i["status"] for i in view["discussion"]["open_disputes"]],
                         ["pending_controller", "pending_user"])
        close = ("accept-worker", "--run-id", result["run_id"], "--close-reason", "Reviewed")
        self.assertEqual(self.call(*close), self.call(*close))
        self.publish(RULING, "ruling")
        self.call("post", "--request-id", "other", "--body-file",
                  self.json_file(RULING | dict(parent="sample:4")), code=10)
        self.call("integrate", code=10)
        self.assertEqual(self.call("takeover")["next"], "await_user_decision")
        body = dict(kind="user_decision", parent="sample:4", summary="Stable")
        decide = ("decide", "--decision-ref", "user-choice", "--body-file", self.json_file(body))
        self.assertEqual(self.call(*decide), self.call(*decide))
        board = team_discussion.TeamDiscussion(self.ledger.database, "sample", self.prepared["card_sha256"])
        sources = board.audit().sources
        self.assertEqual([(s.controller_id, s.handoff_epoch) for s in sources if s.actor == "controller"],
                         [("lead", 0), ("lead", 0), ("third", 2)])
        self.assertEqual(len(sources), 6)
        self.assertFalse(self.call("takeover")["discussion"]["open_disputes"])

    def test_changed_files_require_current_review_even_on_retransfer_and_seal(self):
        self.start()
        path = self.controller / "main.txt"
        path.write_bytes(b"first\n")
        self.round(1, ONE, {"one.txt": "one"})
        self.round(1, TWO, {"two.txt": "two"})
        self.move("second", "first")
        path.write_bytes(b"second\n")
        view = self.call("takeover")
        self.assertEqual(view["next"], "review_controller_changes")
        self.assertEqual(view["controller_diff"][0]["before_sha256"], sha256(b"first\n").hexdigest())
        self.call("integrate", code=10)
        self.call("handoff", "--to", "third", "--operation-id", "next", code=10)
        flag = "--confirm-controller-sha256"
        self.move("third", "next", flag, view["controller_review_sha256"])
        path.write_bytes(b"third\n")
        self.call("integrate", flag, view["controller_review_sha256"], code=10)
        pin = self.call("takeover")["controller_review_sha256"]
        seal = team_stage.seal_team_candidate

        def change_before_seal(*args, **kwargs):
            path.write_bytes(b"fourth\n")
            return seal(*args, **kwargs)

        with patch.object(team_stage, "seal_team_candidate", change_before_seal):
            self.call("integrate", flag, pin, code=10)
        self.assertIsNone(self.call("status")["integration_run_id"])
        self.assertEqual(self.call("integrate", flag, self.call("takeover")["controller_review_sha256"])["gate"],
                         "ready")

    def test_changed_missing_reordered_history_only_blocks_affected_task(self):
        self.start()
        other = self.other_task()
        self.move("second", "first")
        self.move("third", "second")
        with closing(connect_read_only(self.ledger.database)) as db:
            packets = db.execute("SELECT * FROM joint_packets WHERE task=? ORDER BY epoch", (_key("sample"),)).fetchall()
        for change in ("changed", "missing", "reordered"):
            with self.subTest(change=change):
                with transaction(self.ledger.database) as db:
                    if change == "changed":
                        db.execute("UPDATE joint_packets SET packet=x'01' WHERE task=? AND epoch=1", (_key("sample"),))
                    elif change == "missing":
                        db.execute("DELETE FROM joint_packets WHERE task=? AND epoch=2", (_key("sample"),))
                    else:
                        db.executemany("UPDATE joint_packets SET packet=? WHERE task=? AND epoch=?",
                                       [(row[2], row[0], 3 - row[1]) for row in packets])
                self.assertIn("交接", self.call("takeover", code=10)["error"])
                self.call("handoff", "--to", "fourth", "--operation-id", "next", code=10)
                self.dispatch(1, ONE, {}, code=10)
                self.assertEqual(other.call("takeover")["epoch"], 1)
                with transaction(self.ledger.database) as db:
                    db.execute("DELETE FROM joint_packets WHERE task=?", (_key("sample"),))
                    db.executemany("INSERT INTO joint_packets VALUES (?,?,?)", packets)
        self.assertEqual(self.call("takeover")["epoch"], 2)

    def test_controller_first_edit_and_interrupted_reservation_need_fresh_confirmation(self):
        self.start()
        self.round(1, ONE, {"one.txt": "one"})
        self.round(1, TWO, {"two.txt": "two"})
        self.move("second", "first")
        path = self.controller / "main.txt"
        path.write_bytes(b"first")
        flag = "--confirm-controller-sha256"
        pin = self.call("takeover")["controller_review_sha256"]
        self.call("integrate", code=10)
        reserve = GrantLedger.check_and_reserve

        def interrupt(*args, **kwargs):
            reserve(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(GrantLedger, "check_and_reserve", interrupt), self.assertRaises(KeyboardInterrupt):
            self.call("integrate", flag, pin)
        path.write_bytes(b"delayed edit")
        view = self.call("takeover")
        self.assertEqual(view["runs"][-1]["state"], "RESERVED")
        self.assertEqual(view["next"], "review_controller_changes")
        self.call("integrate", flag, pin, code=10)
        self.call("integrate", code=10)
        self.assertEqual(self.call("integrate", flag, view["controller_review_sha256"])["gate"], "ready")
