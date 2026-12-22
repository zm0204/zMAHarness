"""Run every command in the team handoff guide against a fresh offline example."""
from contextlib import chdir
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shlex
import sys
from unittest.mock import patch

from mah import safe_apply
from test_team_service import TeamCase


GUIDES = Path(__file__).resolve().parents[2] / ".agents/skills/zmaharness/references"


class TeamHandoffExamplesTests(TeamCase):
    def example(self, choice):
        guide = (GUIDES / "team.md").read_text(encoding="utf-8")
        handoff = (GUIDES / "handoff.md").read_text(encoding="utf-8").split("## 團隊任務的主控交接\n")[1]
        for name, body in re.findall(r"^`([\w-]+\.json)`\n\n```json\n(.*?)\n```$", guide, re.M | re.S):
            (self.root / name).write_bytes(body.encode())
        workers = json.loads((self.root / "workers.json").read_bytes())
        self.assertEqual([w["adapter"] for w in workers], ["fake", "fake"])
        self.task.write_bytes(re.search(r"```markdown\n(.*?)```", guide, re.S)[1].encode())
        controller = re.search(r"```txt\n(.*?)```", guide, re.S)[1].encode()
        if os.name == "posix":
            (self.root / "python").symlink_to(sys.executable)
            self.enterContext(patch.dict(os.environ, {"PATH": str(self.root) + os.pathsep + os.environ["PATH"]}))
        self.enterContext(chdir(self.root))

        # The example branches after the first round. Both decisions run against
        # their own fresh project. Interrupt only the accept-and-apply branch.
        setup = re.findall(r"^python -B -m mah (.+)$", guide.split("## 3.")[0], re.M)
        lines = re.findall(r"^python -B -m mah (team .+)$", handoff, re.M)
        self.assertEqual(len(lines), handoff.count("python -B -m mah "))
        ids, reports, leases = {}, [], []
        omit = {"reject"} if choice == "apply" else {"apply", "recover"}
        for line in setup + lines:
            argv = [ids.get(arg, arg) for arg in shlex.split(line)]
            action = argv[1]
            if action in omit:
                continue
            if action == "apply":
                with (patch.object(safe_apply, "apply_accepted", side_effect=KeyboardInterrupt),
                      self.assertRaises(KeyboardInterrupt)):
                    self.cli(*argv)
                continue
            if action == "recover":
                self.assertEqual(result["stage"], "write_pending")
            result = self.cli(*argv)
            if action == "prepare":
                ids.update({"<card_id>": result["card_id"], "<card_sha256>": result["card_sha256"]})
                index = Path(result["controller_workspace"]) / "main.txt"
            elif action == "handoff":
                leases.append(result["lease"])
            elif action == "takeover":
                self.assertEqual(result["lease"], leases[-1])
                ids["<租約>" if len(leases) == 1 else "<新租約>"] = result["lease"]
                if "controller_diff" in result:
                    diff, = result["controller_diff"]
                    self.assertEqual(diff["path"], "main.txt")
                    self.assertEqual(diff["before_sha256"], sha256(b"base\n").hexdigest())
                    self.assertEqual(diff["after_sha256"], sha256(controller).hexdigest())
                    self.assertEqual(index.read_bytes(), b"Zebra\nApple\n")
                    ids["<已檢閱的完整雜湊>"] = result["controller_review_sha256"]
            elif action == "dispatch":
                ids["<run_id>"] = result["run_id"]
                worker = result["worker"]
            elif action == "accept-worker":
                self.assertTrue(result["accepted"])
                if worker == "worker-2":
                    index.write_bytes(controller)
            elif action == "integrate":
                self.assertEqual(result["gate"], "ready")
            elif action == "accept":
                self.assertIn("index OK", result["tests"][0]["stdout_tail"])
            elif action == "report":
                reports.append((result["report_sha256"], result["text"]))
                ids["<report_sha256>"] = result["report_sha256"]

        self.assertEqual(len(set(leases)), 2)
        self.assertIn("<已檢閱的完整雜湊>", ids)
        self.assertEqual(len(reports), 2)
        self.assertEqual(reports[0], reports[1])
        self.assertEqual(result["stage"], "completed" if choice == "apply" else "rejected")
        files = {"main.txt": controller, "one.txt": b"Zebra\n", "two.txt": b"Apple\n"}
        self.assertEqual({p.name: p.read_bytes() for p in self.repo.iterdir() if p.is_file()},
                         files if choice == "apply" else dict.fromkeys(files, b"base\n"))

    def test_documented_handoffs_apply_and_recover(self):
        self.example("apply")

    def test_documented_handoffs_reject(self):
        self.example("reject")
