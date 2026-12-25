"""The README examples run exactly as printed, and every command in the relay guide is a real one."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from mah.cli import parser

REPO = Path(__file__).resolve().parents[2]
SKILL = REPO / ".agents/skills/zmaharness"


class RelayDocsTests(unittest.TestCase):
    def example(self, name):
        """Both blocks of the first walkthrough, in the order in which a reader pastes them."""
        text = (REPO / name).read_text(encoding="utf-8")
        heading = "### 第一個離線範例" if name == "README.md" else "### First offline walkthrough"
        section = text.split(heading + "\n", 1)[1].split("\n## ", 1)[0]
        found = re.findall(r"```powershell\n(.*?)```", section, re.S)
        self.assertEqual(len(found), 2, name)
        self.assertIn("mah relay start", found[0])
        self.assertNotIn("decision_steps", found[0])  # The author reads the report before anything is written.
        self.assertIn("decision_steps.apply", found[1])
        return "\n".join(found)

    def run_example(self, name, shell):
        program = shutil.which(shell)
        if os.name != "nt" or program is None:
            self.skipTest(f"需要 Windows 的 {shell}")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
            root = Path(temporary).resolve()
            (root / "home").mkdir()
            script = self.example(name).replace(r"C:\temp", str(root / "work"))
            self.assertNotIn(r"C:\temp", script)
            env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_CONFIG")}
            env |= dict(ZMAHARNESS_HOME=str(root / "home"), PYTHONPATH=str(REPO), GIT_AUTHOR_NAME="Fixture",
                        GIT_COMMITTER_NAME="Fixture", GIT_AUTHOR_EMAIL="test@example.com",
                        GIT_COMMITTER_EMAIL="test@example.com")
            path = root / "example.ps1"
            path.write_text(script, encoding="utf-8-sig")
            done = subprocess.run([program, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(path)], env=env,
                                  capture_output=True, timeout=240)
            output = done.stdout.decode("utf-8", "replace") + done.stderr.decode("utf-8", "replace")
            self.assertIn("【接力報告】relay-", output)
            project, = (root / "work").glob("relay-*/demo/src/app.py")
            self.assertIn("VALUE = 2", project.read_text(encoding="ascii"), output)
            before, after = output.index("VALUE = 1"), output.rindex("VALUE = 2")
            self.assertLess(before, after)

    def test_chinese_example_in_windows_powershell(self):
        self.run_example("README.md", "powershell")

    def test_english_example_in_powershell_7(self):
        self.run_example("README.en.md", "pwsh")

    def test_both_readmes_present_delegation_first_and_the_relay_as_one_feature(self):
        for name, words in (("README.md", ("可以做什麼", "派工", "接力", "接力怎麼保護專案")),
                            ("README.en.md", ("What it can do", "Delegation", "Relay", "How a relay protects your project"))):
            text = (REPO / name).read_text(encoding="utf-8")
            headings = re.findall(r"^#+ (.+)$", text, re.M)
            self.assertEqual(headings[1:5], list(words), name)
            self.assertIn("分工通常不會比較快，也不會比較省" if name == "README.md" else "usually neither faster nor cheaper", text)

    def test_guide_commands_parse_and_the_skill_leads_to_the_guide(self):
        guide = (SKILL / "references/relay.md").read_text(encoding="utf-8")
        skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("references/relay.md", skill)
        for words in ("接手", "換你做", "額度快沒了", "不主動推銷"):
            self.assertIn(words, skill)
        # An AI that is told to take over looks at the relay first, whichever page it opens.
        self.assertLess(skill.index("mah relay list"), skill.index("mah team list"))
        self.assertLess(skill.index("mah relay list"), skill.index("references/handoff.md"))
        self.assertLess(skill.index("## 接力"), skill.index("| T1 |"))
        handoff = (SKILL / "references/handoff.md").read_text(encoding="utf-8")
        self.assertLess(handoff.index("(relay.md)"), handoff.index("mah joint handoff"))
        self.assertIn("## Codex 不能寫入副本".lstrip("# "), guide)
        lines = re.findall(r"python -B -m mah (relay .+)", guide)
        self.assertTrue(any(line.startswith("relay rebase ") for line in lines))
        self.assertGreaterEqual(len(lines), 5)
        for line in lines:
            words = [word.strip('"') for word in line.split()]
            args, extra = parser().parse_known_args(words)
            self.assertEqual((args.group, extra), ("relay", []), line)


if __name__ == "__main__":
    unittest.main()
