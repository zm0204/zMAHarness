"""Regression checks for missing config template hints and loaded-copy diagnostics (mah where)."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mah.cli import main
from mah.config import ConfigError, load_config
from mah.preflight import preflight


REPO = Path(__file__).resolve().parents[2]


class InstallDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def test_missing_explicit_config_includes_template_and_copy_command(self):
        missing = self.root / "missing.toml"
        with self.assertRaises(ConfigError) as ctx:
            load_config(missing)
        message = str(ctx.exception)
        self.assertIn("找不到指定的 TOML 設定檔", message)
        self.assertIn("harness.local.example.toml", message)
        self.assertIn(str(missing), message)
        self.assertIn("Copy-Item" if os.name == "nt" else "cp ", message)

    def test_preflight_missing_config_includes_template_and_copy_command(self):
        home = self.root / "empty-home"
        home.mkdir()
        with patch.dict(os.environ, {"ZMAHARNESS_HOME": str(home)}):
            report = preflight(REPO, "agy-print")
        joined = "\n".join(report["reasons"])
        self.assertIn("harness.local.example.toml", joined)
        self.assertIn(str(home / "harness.local.toml"), joined)
        self.assertIn("Copy-Item" if os.name == "nt" else "cp ", joined)

    def test_where_deduplicates_paths_and_respects_disabled_user_site(self):
        from mah.config import where_report

        package = REPO / "mah"
        with (patch("site.getusersitepackages", return_value=str(self.root)),
              patch("sys.flags", no_user_site=1),
              patch("mah.__path__", [str(package), str(package / ".." / "mah")]) as paths):
            self.assertFalse(where_report(None)["copy_mismatch"])
            paths.append(str(self.root / "mah"))
            other = where_report(None)
            self.assertTrue(other["copy_mismatch"])
            self.assertNotIn("python -s", other["warning"])
            self.assertEqual(other["warning"].count(str(package)), 1)

    def test_where_reports_loaded_copy_and_detects_pth_mismatch(self):
        home = self.root / "mah-home"
        home.mkdir()
        fake_site = self.root / "site-packages"
        fake_site.mkdir()
        other_copy = self.root / "other-copy"
        other_copy.mkdir()
        (fake_site / "zmaharness.pth").write_text(
            f"import sys; p = {ascii(str(other_copy))}; sys.path.append(p) if p not in sys.path else None\n",
            encoding="ascii",
        )

        out, err = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, {"ZMAHARNESS_HOME": str(home)}),
              patch("site.getusersitepackages", return_value=str(fake_site)),
              redirect_stdout(out), redirect_stderr(err)):
            code = main(["where"])
        self.assertEqual(code, 0, err.getvalue())
        data = json.loads(out.getvalue())
        self.assertEqual(Path(data["repo_root"]).resolve(), REPO.resolve())
        self.assertEqual(Path(data["package_path"]).resolve(), (REPO / "mah").resolve())
        self.assertEqual(Path(data["example_config_path"]).resolve(), (REPO / "harness.local.example.toml").resolve())
        self.assertEqual(data["config_source"], "ZMAHARNESS_HOME")
        self.assertFalse(data["config_found"])
        self.assertTrue(data["copy_mismatch"])
        self.assertIn(str(other_copy), data["user_site_target"])
        self.assertIn("warning", data)
        self.assertIn("python -s -B", data["warning"])

        # Explicit --config works even if the file does not exist yet.
        custom = self.root / "custom.toml"
        out2, err2 = io.StringIO(), io.StringIO()
        with (patch("site.getusersitepackages", return_value=str(fake_site)),
              redirect_stdout(out2), redirect_stderr(err2)):
            code2 = main(["--config", str(custom), "where"])
        self.assertEqual(code2, 0, err2.getvalue())
        data2 = json.loads(out2.getvalue())
        self.assertEqual(data2["config_source"], "--config")
        self.assertEqual(Path(data2["config_path"]).resolve(), custom.resolve())
        self.assertFalse(data2["config_found"])


if __name__ == "__main__":
    unittest.main()
