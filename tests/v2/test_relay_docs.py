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
        text = (REPO / name).read_text(encoding="utf-8")
        found = [block for block in re.findall(r"```powershell\n(.*?)```", text, re.S) if "mah relay start" in block]
        self.assertEqual(len(found), 1, name)
        return found[0]

    def run_example(self, name, shell):
        program = shutil.which(shell)
        if os.name != "nt" or program is None:
            self.skipTest(f"需要 Windows 的 {shell}")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
            root = Path(temporary).resolve()
            (root / "home").mkdir()
            script = self.example(name).replace(r"C:\temp\mah-relay", str(root / "work"))
            env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_CONFIG")}
            env |= dict(ZMAHARNESS_HOME=str(root / "home"), PYTHONPATH=str(REPO), GIT_AUTHOR_NAME="Fixture",
                        GIT_COMMITTER_NAME="Fixture", GIT_AUTHOR_EMAIL="test@example.com",
                        GIT_COMMITTER_EMAIL="test@example.com")
            path = root / "example.ps1"
            path.write_text(script, encoding="utf-8-sig")
            done = subprocess.run([program, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(path)], env=env,
                                  capture_output=True, timeout=240)
            output = done.stdout.decode("utf-8", "replace") + done.stderr.decode("utf-8", "replace")
            self.assertIn("【接力報告】relay-1", output)
            self.assertIn("VALUE = 2", (root / "work/demo/src/app.py").read_text(encoding="ascii"), output)

    def test_chinese_example_in_windows_powershell(self):
        self.run_example("README.md", "powershell")

    def test_english_example_in_powershell_7(self):
        self.run_example("README.en.md", "pwsh")

    def test_guide_commands_parse_and_the_skill_leads_to_the_guide(self):
        guide = (SKILL / "references/relay.md").read_text(encoding="utf-8")
        skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("references/relay.md", skill)
        for words in ("接手", "換你做", "額度快沒了", "不主動推銷"):
            self.assertIn(words, skill)
        lines = re.findall(r"python -B -m mah (relay .+)", guide)
        self.assertTrue(any(line.startswith("relay rebase ") for line in lines))
        self.assertGreaterEqual(len(lines), 5)
        for line in lines:
            words = [word.strip('"') for word in line.split()]
            args, extra = parser().parse_known_args(words)
            self.assertEqual((args.group, extra), ("relay", []), line)


if __name__ == "__main__":
    unittest.main()
