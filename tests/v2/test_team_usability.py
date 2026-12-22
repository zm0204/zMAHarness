"""Exercise team guidance through the public CLI with local fixtures."""
from contextlib import redirect_stdout
import io
import json
import shlex
from unittest.mock import patch

from mah import team_delivery, team_discussion, team_plan, team_service
from mah.cli import main
from test_team_service import TeamCase


class TeamUsabilityTests(TeamCase):
    def follow(self, key="next_step", **values):
        text = self.raw_result[key]
        for old, new in values.items():
            text = text.replace(old, new)
        command = shlex.split(text)
        self.assertEqual(command[:6], ["python", "-B", "-m", "mah", "--config", str(self.config)])
        with redirect_stdout(io.StringIO()) as out:
            code = main(command[4:])
        self.assertEqual(code, 0, out.getvalue())
        return out.getvalue()

    def test_first_dispatch_after_transfer_and_author_answer(self):
        self.task.write_bytes(b"Read /private/example only in the task.")
        self.start()
        (self.controller / "main.txt").write_text("main", encoding="utf-8")
        state = self.call("status")
        self.assertNotIn("card_text", state)
        self.assertIn("worker-1", self.follow("show_card"))
        self.call("handoff", "--to", "second", "--operation-id", "move")
        takeover = json.loads(self.follow())
        self.common = ["--task-id", "sample", "--controller-id", "second", "--lease", takeover["lease"]]
        issue = dict(kind="ambiguity", summary="同日如何排序？", parent="sample:1")
        args = (1, "worker-1", {"one.txt": "one"}, [issue])
        run = self.dispatch(*args)["run_id"]
        self.assertEqual(self.dispatch(*args)["run_id"], run)
        prompt = (self.manager.root / run / "task.md").read_text(encoding="utf-8")
        self.assertIn("作者已核准團隊任務", prompt)
        self.assertIn("sample:1", prompt)
        self.assertIn("notes", prompt)
        self.assertEqual(prompt.count("/private/example"), 1)
        self.assertEqual(json.loads(self.follow())["posts"]["refs"], ["sample:2"])
        self.round(1, "worker-2", {"two.txt": "two"})
        self.call("integrate", code=10)
        self.assertFalse(self.call("status")["can_integrate"])
        answer = self.json_file(dict(kind="user_decision", summary="照原順序", parent="sample:2"))
        self.call("decide", "--decision-ref", "answer", "--body-file", answer)
        self.assertTrue(self.call("status")["can_integrate"])
        self.publish(issue, "ask-again")
        self.assertFalse(self.call("status")["can_integrate"])
        audit = team_discussion.TeamDiscussion(self.ledger.database, "sample", self.prepared["card_sha256"]).audit()
        self.assertEqual([r["kind"] for r in audit.records], ["requirement", "ambiguity", "user_decision", "ambiguity"])
        self.assertEqual([(s.controller_id, s.handoff_epoch) for s in audit.sources if s.actor == "controller"],
                         [("second", 1), ("second", 1)])

    def test_default_contract_and_explicit_author_refs(self):
        self.start()
        body = dict(kind="contract", summary="介面", detail="輸入為文字")
        self.assertEqual(self.publish(body, "api")["ref"], "sample:2")
        self.assertEqual(self.publish(body, "api")["ref"], "sample:2")
        self.publish(dict(kind="message", parent="sample:1", summary="已開始"), "started")
        for kind in ("requirement", "constraint"):
            bad = self.json_file(body | dict(kind=kind))
            error = self.call("post", "--request-id", kind, "--body-file", bad, code=2)
            self.assertIn("approval_ref", error["error"])
        for ref in ("card:bad", "grant:bad", "a" * 64):
            bad = self.json_file(body | dict(approval_ref=ref))
            self.call("post", "--request-id", "invalid", "--body-file", bad, code=10)
        board = team_discussion.TeamDiscussion(self.ledger.database, "sample", self.prepared["card_sha256"])
        first, contract, message = board.audit().records
        self.assertEqual(first["approval_ref"], contract["approval_ref"])
        self.assertEqual(message["parent"], first["ref"])

    def test_multiline_instructions_and_exclusion(self):
        self.start()
        path = self.root / "本輪 指示.txt"
        data = "第一行\r\n第二行\n"
        path.write_bytes(data.encode())
        args = ("dispatch", "--worker", "worker-1", "--round", 1, "--edits-file", self.json_file({}))
        self.call(*args, "--instructions-file", path, "--instructions", "other", code=2)
        self.assertEqual(self.call("status")["runs"], [])
        run = self.call(*args, "--instructions-file", path)["run_id"]
        self.assertIn(data.encode(), (self.manager.root / run / "task.md").read_bytes())
        self.assertEqual(self.call(*args, "--instructions", data)["run_id"], run)
        self.call(*args, "--instructions", data.strip(), code=10)

    def test_resume_old_empty_prefix_and_reopen_old_pinned_report(self):
        self.start()
        derive = team_plan.derive_round

        def interrupt(*args, **kwargs):
            self.assertEqual(kwargs["discussion"]["record_count"], 0)
            derive(*args, **kwargs)
            raise KeyboardInterrupt

        args = (1, "worker-1", {"one.txt": "one"})
        with (patch.object(team_service, "_ensure_task_post"),
              patch.object(team_service, "_round_instructions", team_service._legacy_instructions),
              patch.object(team_plan, "derive_round", interrupt), self.assertRaises(KeyboardInterrupt)):
            self.dispatch(*args)
        self.publish(dict(kind="requirement", summary="增加一列", detail="放在最後", approval_ref="extra"), "extra")
        run = self.round(*args)["run_id"]
        self.assertNotIn("增加一列", (self.manager.root / run / "task.md").read_text(encoding="utf-8"))
        self.round(1, "worker-2", {"two.txt": "two"})
        (self.controller / "main.txt").write_bytes(b"main")
        self.call("integrate")
        self.call("accept")
        build = team_delivery._build

        def old_build(*args, **kwargs):
            result = build(*args, **kwargs)
            receipt = result["receipt"]
            del receipt["summary"]["discussion"]["requirements"]
            return team_delivery.joint_report._seal(receipt, [])

        def downgrade(*args, **kwargs):
            return (old_build if kwargs.get("publishing") else build)(*args, **kwargs)

        with patch.object(team_delivery, "_build", downgrade):
            self.call("report", code=10)
        with patch.object(team_delivery, "_build", old_build):
            pinned = self.call("report")
        self.assertEqual(self.call("report"), pinned)
        self.call("apply", "--report-sha256", pinned["report_sha256"], "--decision-ref", "final:yes",
                  "--reason", "同意")
        self.assertEqual((self.repo / "one.txt").read_bytes(), b"one")
