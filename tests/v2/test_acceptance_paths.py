"""New proposal checks do not participate in approved-card reconstruction."""
from contextlib import closing
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import test_joint_review
import test_team_plan
from test_team_service import TeamCase
from mah import acceptance_paths, joint_service
from mah.db import connect_read_only
from mah.ledger import LedgerError


def plan(argv, cwd="."):
    return [dict(test_id="independent", argv=argv, cwd_relative=cwd)]


def forms(path):
    folder, _, name = path.rpartition("/")
    yield [sys.executable, "-I", "-B", path], "."
    yield ["python", "-m", "unittest", path[:-3].replace("/", ".") + ".Tests.test_one"], "."
    yield ["python", "-m", "pytest", "-q", path + "::test_one"], "."
    yield ["python", "-B", "./" + name], folder or "."
    yield ["python", "-m", "unittest", name[:-3]], folder or "."


class DiscoveryTests(unittest.TestCase):
    """The listed files must be exactly the ones the runner would collect from the acceptance copy."""

    FILES = ["app.py", "test_root.py", "test-hyphen.py", "tests/__init__.py", "tests/test_a.py", "tests/check_b.py",
             "tests/deep/__init__.py", "tests/deep/test_c.py", "loose/test_d.py", "loose/e_test.py", "build/test_f.py",
             "src/app/test_g.py", "docs/test_notes.txt"]

    def selected(self, argv, cwd=".", files=None, read=None):
        """Every file that would be refused if a participant could edit it."""
        files, found = files or self.FILES, set()
        for path in files:
            try:
                acceptance_paths.check(plan(argv, cwd), [path], [f for f in files if f != path], read)
            except LedgerError as exc:
                self.assertIn(path, str(exc))
                found.add(path)
        return found

    def test_unittest_matches_the_real_loader(self):
        """Run the real loader on harmless copies and compare it with the static answer."""
        script = ("import json, sys, unittest, unittest.loader as l; seen = []; "
                  "f = l.TestLoader._find_test_path; "
                  "l.TestLoader._find_test_path = lambda s, p, *a: (lambda r: (seen.append(p) if r[0] is not None else 0, r)[1])(f(s, p, *a)); "
                  "sys.argv[0] = 'unittest'; "
                  "unittest.main(module=None, exit=False, argv=['unittest', *sys.argv[1:]]); print(json.dumps(seen))")
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            for name in self.FILES:
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_bytes(b"")
            for args, cwd in (([], "."), (["-v"], "."), (["discover"], "."), (["discover", "-s", "tests"], "."),
                              (["discover", "tests", "check_*.py"], "."), (["discover", "-stests", "-p", "*.py"], "."),
                              (["discover", "--start-directory=loose"], "."), (["discover"], "tests"),
                              (["discover", "-s", "tests.deep"], "."), (["discover", "-s", "tests", "-t", "."], "."),
                              (["discover", "-k", "one", "-s", "src/app"], ".")):
                with self.subTest(args=args, cwd=cwd):
                    done = subprocess.run([sys.executable, "-B", "-c", script, *args], cwd=root / cwd, check=True,
                                          capture_output=True, text=True, timeout=60)
                    real = {(p / "__init__.py" if p.is_dir() else p).relative_to(root).as_posix()
                            for p in map(Path, json.loads(done.stdout.splitlines()[-1]))}
                    self.assertTrue(real)
                    self.assertEqual(self.selected(["python", "-m", "unittest", *args], cwd), real)

    def test_pytest_defaults_and_options(self):
        everything = {"test_root.py", "test-hyphen.py", "tests/test_a.py", "tests/deep/test_c.py", "loose/test_d.py",
                      "loose/e_test.py", "src/app/test_g.py", "docs/test_notes.txt"} - {"test-hyphen.py"}
        for argv, cwd, expected in (
            (["pytest"], ".", everything),
            (["python", "-m", "pytest", "-q", "-k", "tests", "--tb", "short"], ".", everything),
            (["pytest", "tests"], ".", {"tests/test_a.py", "tests/deep/test_c.py"}),
            (["pytest", "-x"], "loose", {"loose/test_d.py", "loose/e_test.py"}),
            (["pytest", "tests/test_a.py::T::test_one", "loose"], ".", {"tests/test_a.py", "loose/test_d.py", "loose/e_test.py"}),
            (["pytest", "tests", "--ignore=tests/deep"], ".", {"tests/test_a.py"}),
            (["pytest", "build"], ".", {"build/test_f.py"}),
            (["pytest", "-o", "python_files=check_*.py", "tests"], ".", {"tests/check_b.py"}),
        ):
            with self.subTest(argv=argv):
                self.assertEqual(self.selected(argv, cwd), expected)

    def test_pytest_settings_and_hooks(self):
        files = [*self.FILES, "conftest.py", "tests/conftest.py", "loose/conftest.py", "pyproject.toml", "setup.cfg"]
        texts = {"pyproject.toml": b"[project]\nname = 'x'\n",
                 "setup.cfg": b"[tool:pytest]\ntestpaths = tests\npython_files = check_*.py\naddopts = -q --ignore=tests/deep\n"}
        fixed = {"conftest.py", "pyproject.toml", "setup.cfg"}
        self.assertEqual(self.selected(["pytest"], files=files, read=texts.get),
                         fixed | {"tests/conftest.py", "tests/check_b.py"})
        self.assertEqual(self.selected(["pytest", "loose/test_d.py"], files=files, read=texts.get),
                         fixed | {"loose/conftest.py", "loose/test_d.py"})
        texts["pyproject.toml"] = b"[tool.pytest.ini_options]\npython_files = ['*_test.py']\n"
        self.assertEqual(self.selected(["pytest", "loose"], files=files, read=texts.get),
                         fixed | {"loose/conftest.py", "loose/e_test.py"})

    def test_what_cannot_be_named_is_a_notice_on_the_card(self):
        for argv in (["npm", "test"], ["make", "check"], ["python", "-c", "pass"], ["pytest", "missing.py"],
                     ["pytest", "@args.txt"], ["pytest", "--pyargs", "tests"], ["pytest", "--plugin-option", "tests"],
                     ["pytest", "-qk", "tests"], ["python", "-m", "unittest", "missing.Tests"],
                     ["python", "-m", "unittest", "discover", "-s", "elsewhere"], ["pytest", ".."]):
            with self.subTest(argv=argv):
                notice, = acceptance_paths.check(plan(argv), ["app.py"], self.FILES[1:])["notices"]
                self.assertRegex(notice, "無法確認 independent")
        broken = acceptance_paths.check(plan(["pytest"]), ["app.py"], [*self.FILES[1:], "pytest.ini"], lambda _: b"[x")
        self.assertIn("無法確認", broken["notices"][0])

    def test_an_unresolved_target_does_not_hide_a_participant_file(self):
        for argv in (["pytest", "missing.py", "app.py"], ["python", "-m", "unittest", "missing.T", "app.T"]):
            with self.subTest(argv=argv), self.assertRaisesRegex(LedgerError, "app.py"):
                acceptance_paths.check(plan(argv), ["app.py"], self.FILES[1:])


class AcceptancePaths(unittest.TestCase):
    def test_all_team_writers_blocked_without_dev_tests(self):
        c = test_team_plan.TeamPlanTests()
        self.addCleanup(c.doCleanups)
        c.setUp()
        before = c.count()
        for path in test_team_plan.FILES.values():
            for argv, cwd in forms(path):
                with self.subTest(path=path, argv=argv), self.assertRaisesRegex(LedgerError, "共用唯讀.*呼叫"):
                    c.propose(integration_acceptance_plan=plan(argv, cwd))
                self.assertEqual(c.count(), before)

    def test_joint_controller_worker_and_relative_commands(self):
        c = test_joint_review.JointReviewTests()
        self.addCleanup(c.doCleanups)
        c.setUp()
        for path in ("src/api.py", "ui.py"):
            for argv, cwd in forms(path):
                with self.subTest(path=path, argv=argv), self.assertRaisesRegex(LedgerError, "共用唯讀.*呼叫"):
                    c.prepare(argv, cwd)
        with self.assertRaisesRegex(LedgerError, "共用唯讀"):
            c.prepare(["pytest", "..\\UI.py"], "src")
        with closing(connect_read_only(c.f.manager.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM cards").fetchone()[0], 0)
        # Nothing on the card matches pytest's own file names, so the author is told on the card.
        card = c.prepare(["python", "-m", "pytest", "-q"])
        self.assertIn("找不到測試檔", card["card_text"])
        self.assertNotIn("warnings", card)

    def test_shared_paths_and_implicit_discovery(self):
        path = "tests/test_menu.py"
        for argv, cwd in forms(path):
            self.assertEqual(acceptance_paths.check(plan(argv, cwd), ["app.py"], [path]), {})
        for argv in (["python", "-m", "unittest", "discover", "-s", "tests"], ["pytest"], ["python", "-m", "pytest", "-q"]):
            self.assertEqual(acceptance_paths.check(plan(argv), ["app.py"], [path]), {})
            with self.assertRaisesRegex(LedgerError, "tests/test_menu.py.*共用唯讀.*呼叫"):
                acceptance_paths.check(plan(argv), [path], ["app.py"])
        # unittest only enters folders that are packages, so this command would run nothing.
        self.assertIn("找不到測試檔", acceptance_paths.check(plan(["python", "-m", "unittest"]), ["app.py"], [path])["notices"][0])

    def test_approved_joint_card_completes_with_original_hash(self):
        c = test_joint_review.JointReviewTests()
        self.addCleanup(c.doCleanups)
        c.setUp()
        with patch.object(acceptance_paths, "check", return_value={}):
            card = c.prepare([sys.executable, "-I", "-B", "ui.py"])
        c.worker(card)
        joint_service.integrate(*c.args)
        joint_service.accept(*c.args)
        self.assertEqual(c.f.ledger.get_card(card["card_id"])["content_sha256"], card["card_sha256"])


class TeamProposalTests(TeamCase):
    def test_team_notice_is_part_of_the_card_the_author_approves(self):
        proposal = self.prepare(plan(["npm", "test"]))
        self.assertRegex(proposal["card_text"], "無法確認 independent 會執行哪些檔案")
        self.assertNotIn("warnings", proposal)
        self.assertEqual(proposal, self.prepare(plan(["npm", "test"])))
        self.assertEqual(self.cli("card", "show", proposal["card_id"]).strip(), proposal["card_text"])
        approved = json.loads(self.cli("grant", "approve", proposal["card_id"], "--sha", proposal["card_sha256"],
                                       "--via", "codex_prompt"))
        self.assertTrue(approved["grant_id"])

    def test_team_discovery_names_the_participant_file(self):
        self.commit({"tests/__init__.py": "", "tests/test_index.py": "", "tests/test_owned.py": ""})
        self.shared = ["tests/__init__.py", "tests/test_index.py"]
        self.workers[1]["write_scope"].append("tests/test_owned.py")
        for argv in (["python", "-m", "unittest", "discover"], ["python", "-m", "pytest"]):
            error = self.prepare(plan(argv), code=2)["error"]
            self.assertIn("tests/test_owned.py", error)
            self.assertNotIn("test_index", error)
        self.workers[1]["write_scope"].remove("tests/test_owned.py")
        self.shared.append("tests/test_owned.py")
        proposal = self.prepare(plan(["python", "-m", "unittest", "discover"]))
        self.assertNotIn("warnings", proposal)
        self.assertNotIn("驗收測試來源", proposal["card_text"])

    def commit(self, files):
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(text, encoding="utf-8")
        for args in (["add", "."], ["-c", "user.name=Fixture", "-c", "user.email=test@example.com",
                                    "-c", "commit.gpgSign=false", "-c", "core.hooksPath=disabled",
                                    "commit", "-qm", "fixture"]):
            subprocess.run(["git", "-C", self.repo, *args], check=True, timeout=20)

    def test_approved_team_card_completes_with_original_hash(self):
        (self.repo / "suite").mkdir()
        script = "suite/check.py"
        (self.repo / script).write_bytes(b"# fixture\n")
        for args in (["add", script], ["-c", "user.name=Fixture", "-c", "user.email=test@example.com",
                                      "-c", "commit.gpgSign=false", "-c", "core.hooksPath=disabled",
                                      "commit", "-qm", "fixture"]):
            subprocess.run(["git", "-C", self.repo, *args], check=True, timeout=20)
        self.workers[1]["write_scope"].append(script)
        tests = plan([sys.executable, "-I", "-B", "check.py"], "suite")
        self.assertIn("共用唯讀", self.prepare(tests, code=2)["error"])
        self.call("status", code=2)
        with patch.object(acceptance_paths, "check", return_value={}):
            self.start(tests)
        self.assertEqual(self.prepare(tests)["card_sha256"], self.prepared["card_sha256"])
        (Path(self.controller) / "main.txt").write_bytes(b"combined")
        self.round(1, "worker-1", {"one.txt": "first"})
        self.round(1, "worker-2", {"two.txt": "second"})
        self.assertEqual(self.call("integrate")["gate"], "ready")
        self.call("accept")
        self.assertFalse(self.call("report")["blockers"])
        self.assertEqual(self.call("status")["card_sha256"], self.prepared["card_sha256"])
