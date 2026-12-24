"""Run the team's documented offline example against a disposable project."""

from contextlib import chdir
import json
import os
from pathlib import Path
import re
import shlex
import sys
from unittest.mock import patch

from test_team_service import TeamCase


GUIDE = Path(__file__).resolve().parents[2] / ".agents/skills/zmaharness/references/team.md"


class TeamExamplesTests(TeamCase):
    def test_documented_team_workflow(self):
        guide = GUIDE.read_text(encoding="utf-8")
        files = re.findall(r"^`([\w-]+\.json)`\n\n```json\n(.*?)\n```$", guide, re.M | re.S)
        self.assertEqual(len(files), guide.count("```json"))
        skill = (GUIDE.parents[1] / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("references/team.md", skill)
        kinds = set()
        for _, content in files:
            loaded = json.loads(content)
            items = loaded if isinstance(loaded, list) else [loaded]
            for item in items:
                if isinstance(item, dict) and "kind" in item:
                    kinds.add(item["kind"])
        self.assertEqual(kinds,
                         {"requirement", "constraint", "contract", "message", "progress", "technical",
                          "ambiguity", "position", "ruling", "user_decision"})
        for name, content in files:
            (self.root / name).write_bytes(content.encode())
        workers = json.loads((self.root / "workers.json").read_bytes())
        self.assertEqual([w["adapter"] for w in workers], ["fake", "fake"])
        task = re.search(r"```markdown\n(.*?)```", guide, re.S)[1]
        self.task.write_bytes(task.encode())
        controller_edit = re.search(r"```txt\n(.*?)```", guide, re.S)[1].encode()
        (self.repo / "unrelated.txt").write_bytes(b"keep\n")
        # Supply the documented python command even on a python3-only host.
        if os.name == "posix":
            (self.root / "python").symlink_to(sys.executable)
            self.enterContext(patch.dict(os.environ, {"PATH": str(self.root) + os.pathsep + os.environ["PATH"]}))
        self.enterContext(chdir(self.root))

        commands = re.findall(r"^python -B -m mah (.+)$", guide, re.M)
        used, ids = set(), {}
        for line in commands:
            args = [ids.get(arg, arg) for arg in shlex.split(line)]
            used.update(arg for arg in args if arg.endswith(".json"))
            action = args[1]
            result = self.cli(*args)
            if action == "prepare":
                self.assertIn("worker-2", result["card_text"])
                ids["<card_id>"] = result["card_id"]
                ids["<card_sha256>"] = result["card_sha256"]
                index = Path(result["controller_workspace"]) / "main.txt"
            elif action == "dispatch":
                ids["<run_id>"] = result["run_id"]
            elif action == "accept-worker":
                self.assertEqual(result["posts"]["status"], "ok")
                self.assertTrue(result["received"])
                self.assertNotIn("accepted", result)
                self.assertIn("沒有執行測試", result["notice"])
                self.assertTrue(Path(result["patch_path"]).read_bytes().startswith(b"diff --git "))
                self.assertGreaterEqual(result["duration_seconds"], 0)
                self.assertEqual((result["total_tokens"], result["cost_usd"]), ("未知", "未知"))
                change, = result["changes"]
                self.assertEqual((change["added_lines"], change["deleted_lines"]), (1, 1))
                self.assertIn(change["path"], ("one.txt", "two.txt"))
            elif action == "decide":
                index.write_bytes(controller_edit)
                self.assertEqual(index.read_bytes(), b"Zebra\nApple\n")
            elif action == "integrate":
                self.assertEqual(result["adapter"], "mah 本機整合")
                self.assertEqual(result["gate"], "ready")
            elif action == "accept":
                test, = result["tests"]
                self.assertEqual(test["status"], "passed")
                self.assertIn("index OK", test["stdout_tail"])
            elif action == "report":
                self.assertEqual(result["blockers"], [])
                self.assertNotIn("作者已核准團隊任務", result["text"])
                for field in ("sample:2", "sample:3", "check-index-order", "第 2 輪", "answer-1", "answer-2",
                              "名稱之間可插入空行嗎？", "名稱之間不加空行。", "brief-1", "每個名稱獨占一行。",
                              "case-1", "名稱不可轉換大小寫。"):
                    self.assertIn(field, result["text"])
                self.assertTrue(Path(result["patch_path"]).is_file())
                ids["<report_sha256>"] = result["report_sha256"]
                for name in ("main.txt", "one.txt", "two.txt"):
                    self.assertEqual((self.repo / name).read_bytes(), b"base\n")

        self.assertEqual(used, {name for name, _ in files})
        self.assertEqual(result["stage"], "completed")
        self.assertEqual({p.name: p.read_bytes() for p in self.repo.iterdir() if p.is_file()}, {
            "main.txt": b"Zebra\nApple\n", "one.txt": b"Zebra\n", "two.txt": b"Apple\n", "unrelated.txt": b"keep\n",
        })
