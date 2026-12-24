"""Regression checks for doctor.ps1: V1 unused status, -Offline mode, and 3rd skill directory."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

REPO = Path(__file__).resolve().parents[2]


@unittest.skipUnless(os.name == "nt" and shutil.which("powershell.exe"), "requires Windows PowerShell")
class DoctorNewcomerTests(unittest.TestCase):
    def setUp(self):
        fixture = TemporaryDirectory(prefix="mah-doc-", dir=REPO.parent)
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.engine = self.root / "engine"
        for name in ("setup.ps1", "doctor.ps1", "harness-config.ps1", "harness.local.example.toml",
                     "config/defaults.json", "config/local.example.json"):
            dest = self.engine / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / name, dest)
        shutil.copytree(REPO / ".agents/skills/zmaharness", self.engine / ".agents/skills/zmaharness")
        shutil.copytree(REPO / "mah", self.engine / "mah", ignore=shutil.ignore_patterns("__pycache__"))
        self.profile, self.local, self.roaming = (self.root / n for n in ("profile", "local", "roaming"))
        for directory in (self.profile, self.local, self.roaming):
            directory.mkdir()
        self.env = os.environ | {
            "USERPROFILE": str(self.profile),
            "LOCALAPPDATA": str(self.local),
            "APPDATA": str(self.roaming),
            "PYTHONUSERBASE": str(self.root / "user-site"),
        }
        for name in ("ZMAHARNESS_HOME", "PYTHONPATH", "PYTHONHOME", "PYTHONNOUSERSITE", "VIRTUAL_ENV"):
            self.env.pop(name, None)

    def run_ps(self, command, expected_code=0):
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "RemoteSigned", "-Command",
             f"[Console]::OutputEncoding = [Text.Encoding]::UTF8; {command}; exit $LASTEXITCODE"],
            cwd=self.engine, env=self.env, capture_output=True, encoding="utf-8", errors="replace", timeout=45,
        )
        self.assertEqual(result.returncode, expected_code, (result.stdout, result.stderr))
        return result.stdout

    def test_manual_environment_without_registration(self):
        self.env.update(PYTHONPATH=str(self.engine), ZMAHARNESS_HOME=str(self.local))
        config = self.local / "harness.local.toml"
        shutil.copy2(self.engine / "harness.local.example.toml", config)
        server = sys.getwindowsversion().product_type in (2, 3)
        output = self.run_ps("& ./doctor.ps1 -Offline", expected_code=1 if server else 0)
        self.assertIn("[通過] 目前環境 CLI", output)
        self.assertIn("[未安裝] zMAHarness 跨專案 CLI", output)
        self.assertEqual(output.count("[未安裝]"), 4)
        config.write_bytes(b"broken = [")
        self.assertIn("[失敗] zMAHarness TOML", self.run_ps("& ./doctor.ps1 -Offline", 1))
        del self.env["PYTHONPATH"]
        self.assertIn("[失敗] 目前環境 CLI", self.run_ps("& ./doctor.ps1 -Offline", 1))

    def test_unused_v1_passes_offline_and_checks_all_three_skills(self):
        self.run_ps("& ./setup.ps1")
        shutil.rmtree(self.engine / ".local")
        cache = self.local / "zMAHarness" / "state" / "routing_cache.json"
        self.assertFalse(cache.exists())

        server = sys.getwindowsversion().product_type in (2, 3)
        output = self.run_ps("& ./doctor.ps1 -Offline", expected_code=1 if server else 0)
        self.assertIn("[未使用] 本機設定", output)
        self.assertNotIn("[失敗] 本機設定", output)
        self.assertIn("-Offline", output)
        self.assertIn("[通過] Codex 使用者技能", output)
        self.assertIn("[通過] Claude Code 使用者技能", output)
        self.assertIn("[通過] Antigravity 使用者技能", output)
        self.assertFalse(cache.exists(), "Offline doctor must not write routing_cache.json")

        # Removing the 3rd skill (.gemini) must be caught as a failure
        (self.profile / ".gemini/config/skills/zmaharness/SKILL.md").unlink()
        failed_out = self.run_ps("& ./doctor.ps1 -Offline", expected_code=1)
        self.assertIn("[失敗] Antigravity 使用者技能", failed_out)

    def test_online_mode_announces_cache_and_offline_option(self):
        self.run_ps("& ./setup.ps1")
        shutil.rmtree(self.engine / ".local")
        source = (self.engine / "doctor.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("-Offline", source)
        self.assertIn("routing_cache.json", source)


if __name__ == "__main__":
    unittest.main()
