"""Offline Docker transcript. Candidate bytes are inert and never imported."""
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import patch
from uuid import uuid4

from mah import delegate_workspace as dw
from mah import isolated_output, isolated_runner as ir


IMAGE = "sha256:" + "a" * 64
CID = "b" * 64
DEV = ir.DevelopmentTest("unit", "tests/test_dev.py")
WIN = ir.DevelopmentTest("native", "tests/test_windows.py", "windows")
ENV = ["PATH=/usr/local/bin:/usr/bin:/bin", "LANG=C.UTF-8", "HOME=/tmp"]


class Engine:
    """Simulate a pinned local Linux image, independent of the CLI flags."""

    def __init__(self):
        self.calls = []
        self.work = None
        self.inspect = {
            "Id": CID, "Image": IMAGE, "Platform": "linux", "State": {"Status": "created"},
            "Config": dict(User="65534:65534", Hostname="self-test", WorkingDir="/",
                           Entrypoint=["/usr/local/bin/python3"], Cmd=list(ir._WATCHDOG),
                           Env=ENV.copy(), Healthcheck={"Test": ["NONE"]}, Volumes=None),
            "HostConfig": dict(NetworkMode="none", PortBindings={}, PublishAllPorts=False,
                               Privileged=False, CapAdd=None, CapDrop=["ALL"], Devices=[],
                               DeviceRequests=None, GroupAdd=None, PidMode="", IpcMode="none",
                               CgroupnsMode="private", UsernsMode="", UTSMode="",
                               SecurityOpt=["no-new-privileges=true"], ReadonlyRootfs=True,
                               Binds=None, VolumesFrom=None, Tmpfs={"/tmp": ir._TMPFS},
                               Mounts=[dict(Type="bind", Target="/work", ReadOnly=True,
                                            BindOptions={"NonRecursive": True})],
                               Memory=268435456, MemorySwap=268435456, NanoCpus=1000000000,
                               PidsLimit=64, LogConfig={"Type": "none"}, RestartPolicy={"Name": "no"}),
            "Mounts": [dict(Type="bind", Destination="/work", RW=False, Propagation="rprivate")],
        }
        self.live = dict(platform="linux", environment=True, interfaces=["lo"], uid=65534, gid=65534,
                         groups=[], no_new_privs=1, seccomp=2, no_caps=True, root_ro=True, work_ro=True,
                         work_mounts=["/work"], memory=268435456, swap=0, pids=64, cpu=["100000", "100000"])
        self.overrides = {}
        self.faults = {}
        self.stdout = self.stderr = b""

    @property
    def steps(self):
        return [step for step, _, _ in self.calls]

    def __call__(self, argv, **kwargs):
        args = argv[5:]
        step = args[0]
        if step == "exec":
            step = "probe" if ir._PROBE in args else "test"
        self.calls.append((step, argv, kwargs))
        if step == "test":
            for data in (self.stdout, self.stderr):
                if data:
                    os.write(kwargs["stdout"], data)
        result = self.faults.get(step, 0)
        if isinstance(result, Exception):
            raise result
        if step == "version":
            raw = b"linux\n"
        elif step == "create":
            self.work = kwargs["cwd"] / "work"
            self.files = {p.relative_to(self.work).as_posix(): p.read_bytes()
                          for p in self.work.rglob("*") if p.is_file()}
            self.inspect["Mounts"][0].setdefault("Source", str(self.work))
            for mount in self.inspect["HostConfig"]["Mounts"]:
                mount.setdefault("Source", str(self.work))
            raw = CID.encode() + b"\n"
        elif step == "inspect":
            raw = json.dumps([self.inspect]).encode()
        elif step == "probe":
            compile(args[-2], "<probe>", "exec")
            hashes = {path: sha256(data).hexdigest() for path, data in self.files.items()}
            live = dict(challenge=args[-1], inputs_sha256=sha256(dw.canonical(hashes)).hexdigest())
            raw = dw.canonical(live | self.live)
        elif step == "test":
            compile(args[-2], "<test driver>", "exec")
            raw = b""
        elif step in ("start", "rm", "ps"):
            raw = b""
        else:
            raise AssertionError(f"Unexpected command {step}")
        return subprocess.CompletedProcess(argv, result, self.overrides.get(step, raw), b"private diagnostic")


class DriverTests(unittest.TestCase):
    def test_driver_codes_are_independent_of_printed_output(self):
        # Run only these synthetic fixtures, never a staged Worker file.
        folder = Path(self.enterContext(TemporaryDirectory()))
        path = folder / "test_fixture.py"
        case = "import unittest\nclass Case(unittest.TestCase):\n"
        skip = "    @unittest.skip('platform')\n    def test_skip(self): pass\n"
        passed = "    def test_ok(self): pass\n"
        failure = ("    def test_failure(self):\n"
                   "        print('11\\n12\\n13\\nRan 0 tests in 0s\\nOK (skipped=1)')\n"
                   "        self.fail('Failed to import test module: demo ModuleNotFoundError: No module named x')\n")
        for source, code in (
            ("import missing_synthetic_dependency_xyz\n", 11),
            ("raise ImportError('other')\n", 10),
            ("VALUE = 1\n", 12),
            (case + skip, 13),
            (case + skip + passed, 5),
            (case + failure, 10),
            (case + "    def test_body(self): import missing_synthetic_dependency_xyz\n", 10),
            (case + passed, 0),
        ):
            with self.subTest(code=code, source=source):
                path.write_text(source, encoding="utf-8")
                done = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", ir._TEST, str(path)],
                                      cwd=folder, timeout=15, capture_output=True)
                self.assertEqual(done.returncode, code, done.stderr)


class IsolatedRunnerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.repo = self.root / "source"
        self.repo.mkdir()
        self.workers = self.root / "worker"
        self.runs = self.root / "control with spaces"
        self.blobs = {"src.py": b"base", DEV.path: b"development", WIN.path: b"windows", "other": b"more"}
        source = ({"excluded": []}, self.blobs, {path: "100644" for path in self.blobs})
        writes = [{"path": "src.py", "action": "modify"}, {"path": "new.py", "action": "create"}]
        with patch.object(dw, "_git", return_value=str(self.repo).encode()), patch.object(dw, "_source", return_value=source):
            self.snapshot = dw.prepare_snapshot(self.repo, "run-" + uuid4().hex, list(self.blobs), writes,
                                                worktree_root=self.workers, runs_root=self.runs)
        self.acceptance = [dict(test_id="independent", argv=["private-check"], cwd_relative=".",
                                environment_policy_sha256="d" * 64)]
        self.policy = dict(acceptance_plan=self.acceptance, acceptance_paths=["checks/spec.py"],
                           inputs=["src.py"], tests=[DEV, WIN], image_id=IMAGE)
        self.engine = Engine()
        self.call = self.enterContext(patch("subprocess.run", side_effect=self.engine))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("unexpected host process")))

    def runner(self, **changes):
        return ir.IsolatedRunner(self.snapshot, **(self.policy | changes))

    def blocked(self, report, reason=None):
        self.assertEqual(report["mode"], "僅受限實作與討論")
        self.assertTrue(report["reason"])
        if reason:
            self.assertEqual(report["reason"], reason)
        self.assertEqual(report["acceptance"], "not_run")
        self.assertNotIn("test", self.engine.steps)
        self.assertNotIn("private", json.dumps(report))

    def reset_engine(self):
        self.engine = Engine()
        self.call.side_effect = self.engine

    def test_mount_sources_and_home_are_masked_in_output(self):
        def emit(argv, **kwargs):
            if argv[5] == "exec" and ir._PROBE not in argv:
                root = str(kwargs["cwd"])
                self.engine.stdout = (root + r"/work C:\Users\Example /mnt/c/Users/Example"
                                      r" /run/desktop/mnt/host/c/Users/Example" + "\nOK").encode()
            return self.engine(argv, **kwargs)

        self.call.side_effect = emit
        with patch.object(Path, "home", return_value=Path(r"C:\Users\Example")):
            result = self.runner().run("unit")
        self.assertTrue(result["output_redacted"])
        self.assertEqual(result["output_tail"], "[STAGING]/work [HOME] [HOME] [HOME]\nOK")

    def test_only_staged_copy_exact_flags_clean_process_and_no_acceptance(self):
        self.engine.stdout = b"x" * (16 * 1024)
        self.engine.stderr = b"end"
        (self.snapshot.workspace / "src.py").write_bytes(b"candidate")
        (self.snapshot.workspace / ".env").write_bytes(b"not-an-input")
        with patch.dict(os.environ, {"DOCKER_HOST": "tcp://invalid", "DOCKER_CONFIG": "private",
                                    "HTTP_PROXY": "private", "OPENAI_API_KEY": "private", "OTHER": "private"}):
            report = self.runner().run("unit")
        self.assertEqual(report["mode"], ir.ISOLATED)
        self.assertIs(report["scope_safe"], True)
        self.assertEqual(report["snapshot_sha256"], self.snapshot.receipt_sha256)
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["acceptance"], "not_run")
        self.assertEqual(report["acceptance_plan_sha256"], sha256(dw.canonical(self.acceptance)).hexdigest())
        self.assertEqual(report["not_run"], {"native": "unsupported_platform"})
        self.assertEqual(report["uncovered_platforms"], ["windows"])
        self.assertEqual(report["evidence"]["runtime"]["interfaces"], ["lo"])
        self.assertEqual(report["evidence"]["image_id"], IMAGE)
        self.assertEqual(report["cleanup"], "removed")
        self.assertEqual(self.engine.steps, ["version", "create", "inspect", "start", "probe", "test", "rm"])
        self.assertEqual(self.engine.files, {"src.py": b"candidate", DEV.path: b"development"})
        self.assertFalse(self.engine.work.exists())
        for step, argv, kw in self.engine.calls:
            self.assertTrue(Path(argv[0]).is_absolute())
            self.assertEqual(Path(argv[0]).name, "docker.exe" if os.name == "nt" else "docker")
            self.assertEqual(argv[1:5], ["--host", ir._ENDPOINT, "--config", str(kw["cwd"] / "config")])
            self.assertFalse(kw["shell"])
            self.assertEqual(kw["stdin"], subprocess.DEVNULL)
            self.assertEqual(kw["stderr"], subprocess.STDOUT if step == "test" else subprocess.DEVNULL)
            if step != "test":
                self.assertEqual(kw["stdout"], subprocess.PIPE)
            self.assertEqual(kw["timeout"], 60 if step == "test" else 10)
            self.assertEqual(set(kw["env"]), {"HOME", "USERPROFILE", "SystemRoot"} if os.name == "nt" else {"HOME"})
            self.assertNotIn("private-check", argv)
            self.assertNotIn("tcp://", str(argv))
            self.assertNotIn(str(self.snapshot.workspace), str(argv))
            self.assertNotIn(str(self.repo), str(argv))
        create = self.engine.calls[1][1][5:]
        for flag in ("--pull=never", "--read-only", "--network=none", "--no-healthcheck", "--cap-drop=ALL",
                     "--security-opt=no-new-privileges=true", "--cpus=1", "--memory=256m", "--memory-swap=256m",
                     "--pids-limit=64", "--log-driver=none", "--ipc=none", "--cgroupns=private"):
            self.assertIn(flag, create)
        self.assertEqual(create[create.index("--user") + 1], "65534:65534")
        self.assertEqual(create.count("--mount"), 1)
        self.assertEqual(create[create.index("--mount") + 1],
                         f"type=bind,src={self.engine.work},dst=/work,readonly,bind-recursive=disabled")
        self.assertCountEqual([a[6:] for a in create if a.startswith("--env=")], ENV)
        self.assertEqual(create[create.index(IMAGE) + 1:], list(ir._WATCHDOG))
        self.assertNotIn(DEV.path, str(create))
        self.assertEqual(self.engine.calls[2][1][5:], ["inspect", "--type=container", CID])
        self.assertEqual(self.engine.calls[3][1][5:], ["start", CID])
        self.assertEqual(self.engine.calls[4][1][5:], ["exec", CID, "/usr/local/bin/python3",
                         "-I", "-S", "-B", "-c", ir._PROBE, report["evidence"]["runtime"]["challenge"]])
        _, test, kw = self.engine.calls[-2]
        self.assertEqual(test[5:], ["exec", "--workdir=/work", CID, "/usr/local/bin/python3",
                                    "-I", "-S", "-B", "-c", ir._TEST, "/work/" + DEV.path])
        self.assertIs(type(kw["stdout"]), int)
        self.assertGreaterEqual(kw["stdout"], 0)
        self.assertEqual(report["output_tail"], "x" * (16 * 1024 - 3) + "end")
        self.assertIs(report["output_truncated"], True)
        self.assertEqual(self.engine.calls[-1][1][5:], ["rm", "--force", "--volumes", CID])
        self.assertNotIn("private", json.dumps(report))

    def test_explicit_degradation_without_backend_does_not_relax_scope(self):
        report = self.runner(image_id=None).probe()
        self.blocked(report, "pinned_image_required")
        self.assertIs(report["scope_safe"], True)
        conflict = self.runner(image_id=None, acceptance_paths=["new.py"]).probe()
        self.blocked(conflict, "acceptance_in_scope")
        self.assertIs(conflict["scope_safe"], False)
        self.call.assert_not_called()

    def test_untrusted_backend_and_mount_option_injection_are_rejected(self):
        with patch.object(ir, "_DOCKER", self.snapshot.workspace / "docker"):
            self.blocked(self.runner().run("unit"), "unsafe_backend")
        self.call.assert_not_called()
        for path in ('work",dst=/', "work,readonly", "work\nextra"):
            with self.assertRaisesRegex(ValueError, "unsafe_mount_path"):
                ir._create("name", self.root / path, IMAGE)

    def test_only_windows_tests_do_not_advertise_linux_readiness(self):
        self.blocked(self.runner(tests=[WIN]).probe(), "unsupported_platform")
        self.call.assert_not_called()

    def test_named_creation_staged_without_touching_original(self):
        (self.snapshot.workspace / "new.py").write_bytes(b"new")
        report = self.runner(inputs=["src.py", "new.py"]).run("unit")
        self.assertEqual(report["status"], "passed")
        self.assertEqual(self.engine.files["new.py"], b"new")
        self.assertEqual((self.snapshot.workspace / "new.py").read_bytes(), b"new")
        self.assertFalse((self.repo / "new.py").exists())

    def test_probe_does_not_cache_or_authorize_and_replay_is_rejected(self):
        runner = self.runner()
        capability = runner.probe()
        self.assertEqual(capability["status"], "ready")
        self.assertNotIn("test", self.engine.steps)
        self.assertEqual(capability["uncovered_platforms"], ["linux", "windows"])
        self.reset_engine()
        self.engine.overrides["probe"] = dw.canonical(capability["evidence"]["runtime"])
        self.blocked(runner.run("unit"), "runtime_mismatch")
        self.assertEqual(self.engine.steps[-1], "rm")
        self.reset_engine()
        self.engine.faults["version"] = FileNotFoundError()
        self.blocked(runner.run("unit"), "backend_missing")
        self.assertEqual(self.engine.steps, ["version"])

    def test_unavailable_or_wrong_backend_never_runs_a_host_test(self):
        for failure, reason in [(1, "backend_unavailable"), (PermissionError(), "backend_unavailable"),
                                (subprocess.TimeoutExpired("private", 1), "backend_timeout")]:
            with self.subTest(reason=reason):
                self.reset_engine()
                self.engine.faults["version"] = failure
                self.blocked(self.runner().run("unit"), reason)
                self.assertEqual(self.engine.steps, ["version"])
        self.reset_engine()
        self.engine.overrides["version"] = b"windows"
        self.blocked(self.runner().run("unit"), "backend_platform")
        self.assertEqual(self.engine.steps, ["version"])

    def test_only_pinned_images_and_named_development_tests(self):
        for image in (None, "latest", "image:tag", "-v", "sha256:" + "A" * 64):
            self.blocked(self.runner(image_id=image).run("unit"), "pinned_image_required")
        for value in (None, [], "independent", "--privileged", "unit; whoami", "../src.py"):
            self.blocked(self.runner().run(value), "unknown_development_test")
        for cases in ([DEV, DEV], [replace(DEV, test_id="independent")], [replace(DEV, path="src.py")]):
            self.blocked(self.runner(tests=cases).probe(), "invalid_test_policy")
        self.blocked(self.runner(tests=[replace(DEV, path="../test.py")]).probe())
        self.call.assert_not_called()

    def test_windows_only_request_is_explicitly_uncovered(self):
        result = self.runner().run("native")
        self.blocked(result, "unsupported_platform")
        self.assertEqual(result["not_run"]["native"], "unsupported_platform")
        self.assertIn("windows", result["uncovered_platforms"])
        self.call.assert_not_called()

    def test_frozen_criteria_and_reserved_paths(self):
        runner = self.runner()
        self.acceptance[0]["argv"].append("changed")
        self.blocked(runner.run("unit"), "acceptance_changed")
        for path in ("SRC.py", "new.py"):
            self.blocked(self.runner(acceptance_paths=[path]).probe(), "acceptance_in_scope")
        self.call.assert_not_called()
        for path in ("tests", "tests/TEST_DEV.py"):
            self.reset_engine()
            result = self.runner(acceptance_paths=[path]).probe()
            self.assertIs(result["scope_safe"], True)
            self.assertEqual(result["status"], "ready")

    def test_acceptance_overlaps_write_scope_in_both_directions(self):
        writes = [{"path": "src/\u1fb7.py", "action": "create"}]
        source = ({"excluded": []}, self.blobs, {path: "100644" for path in self.blobs})
        with patch.object(dw, "_git", return_value=str(self.repo).encode()), patch.object(dw, "_source", return_value=source):
            self.snapshot = dw.prepare_snapshot(self.repo, "run-" + uuid4().hex, list(self.blobs), writes,
                                                worktree_root=self.workers, runs_root=self.runs)
        for path in ("src/\u1fb7.py", "SRC/\u1fb7.PY", "src/\u1fb6\u03b9.py", "src", "src/\u1fb7.py/child"):
            with self.subTest(path=path):
                self.blocked(self.runner(acceptance_paths=[path]).run("unit"), "acceptance_in_scope")
        self.call.assert_not_called()

    def test_readonly_acceptance_file_is_development_only_and_id_is_reserved(self):
        self.acceptance[0]["argv"] = ["python", DEV.path]
        for plan in (self.acceptance, {"independent": "e" * 64}):
            self.reset_engine()
            policy = dict(acceptance_plan=plan, acceptance_paths=[DEV.path])
            same_id = replace(DEV, test_id="independent")
            self.blocked(self.runner(**policy, tests=[same_id]).run("independent"), "invalid_test_policy")
            self.assertEqual(self.engine.steps, [])
            result = self.runner(**policy).run("unit")
            self.assertEqual((result["purpose"], result["status"], result["acceptance"]),
                             ("development", "passed", "not_run"))
            self.assertEqual(self.engine.files[DEV.path], self.blobs[DEV.path])

    def test_expected_hashes_bind_all_and_only_the_staged_files(self):
        (self.snapshot.workspace / "src.py").write_bytes(b"candidate")
        hashes = {"src.py": sha256(b"candidate").hexdigest(), DEV.path: sha256(self.blobs[DEV.path]).hexdigest()}
        for expected in ({}, {"src.py": hashes["src.py"]}, hashes | {"other": "0" * 64},
                         hashes | {"src.py": sha256(b"base").hexdigest()}, hashes | {DEV.path: "0" * 64}):
            self.blocked(self.runner().run("unit", expected_hashes=expected), "input_hash_mismatch")
        # Simulate corruption of the actual staging copy, not the Worker tree.
        write = Path.write_bytes
        with patch.object(Path, "write_bytes", lambda p, data: write(p, b"other")):
            self.blocked(self.runner().probe(expected_hashes=hashes), "input_hash_mismatch")
        self.call.assert_not_called()
        result = self.runner().run("unit", expected_hashes=hashes)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["evidence"]["runtime"]["inputs_sha256"], sha256(dw.canonical(hashes)).hexdigest())

    def test_record_name_before_create_and_retry_only_that_removal(self):
        saved = []

        def record(name):
            saved.append((name, self.engine.steps))

        self.engine.faults.update(create=subprocess.TimeoutExpired("private", 10), rm=1)
        result = self.runner().run("unit", before_create=record)
        self.assertEqual(result["cleanup"], "unconfirmed")
        name = self.engine.calls[1][1][7]
        self.assertEqual(saved, [(name, ["version"])])
        self.assertEqual(result["container_name"], name)
        self.reset_engine()
        self.assertEqual(self.runner().cleanup(name), dict(cleanup="removed", reason=None))
        self.assertEqual(self.engine.steps, ["rm"])
        self.assertEqual(self.engine.calls[0][1][5:], ["rm", "--force", "--volumes", name])

    def test_failed_name_recording_prevents_create(self):
        def fail(name):
            raise OSError("private")

        for recorder in (fail, lambda name: False):
            self.reset_engine()
            self.blocked(self.runner().probe(before_create=recorder), "name_not_recorded")
            self.assertEqual(self.engine.steps, ["version"])

    def test_cleanup_requires_generated_name_and_confirmed_absence(self):
        name = "mah-test-" + uuid4().hex
        for invalid in (name + "\n", name.upper(), "", None, CID, "mah-test-" + "a" * 32, "--force", name + "/x"):
            self.assertEqual(self.runner().cleanup(invalid), dict(cleanup="rejected", reason="invalid_container_name"))
        self.call.assert_not_called()
        self.engine.faults["rm"] = 1
        self.assertEqual(self.runner().cleanup(name), dict(cleanup="removed", reason=None))
        self.assertEqual(self.engine.steps, ["rm", "ps"])
        self.assertEqual(self.engine.calls[1][1][5:], ["ps", "--all", "--filter", "name=" + name, "--quiet"])
        for step, fault in (("rm", FileNotFoundError()), ("rm", subprocess.TimeoutExpired("private", 10)),
                            ("ps", 1), ("ps", subprocess.TimeoutExpired("private", 10)), ("ps", 0)):
            self.reset_engine()
            self.engine.faults["rm"] = 1
            self.engine.faults[step] = fault
            self.engine.overrides["ps"] = CID.encode()
            result = self.runner().cleanup(name)
            self.assertEqual(result["cleanup"], "unconfirmed")
            self.assertTrue(result["reason"])

    def test_unavailable_driver_outcomes_are_distinct(self):
        for code, message in ((11, "缺少模組"), (12, "沒有找到"), (13, "全數略過")):
            with self.subTest(code=code):
                self.reset_engine()
                self.engine.faults["test"] = code
                self.engine.stdout = b"arbitrary output"
                result = self.runner().run("unit")
                self.assertEqual((result["status"], result["exit_code"]), ("not_run", code))
                self.assertIn(message, result["reason"])
                self.assertEqual(result["not_run"]["unit"], result["reason"])
                self.assertEqual(result["acceptance"], "not_run")
                self.assertEqual(result["uncovered_platforms"], ["linux", "windows"])

    def test_failed_test_returns_combined_diagnostics(self):
        self.engine.stdout = b"running unit\n"
        self.engine.stderr = b"AssertionError: 3 != 4\n"
        self.engine.faults["test"] = 10
        result = self.runner().run("unit")
        self.assertEqual((result["status"], result["exit_code"]), ("failed", 10))
        self.assertEqual(result["output_tail"], "running unit\nAssertionError: 3 != 4\n")
        self.assertFalse(result["output_truncated"] or result["output_sanitized"] or result["output_redacted"])

    def test_failure_summary_precedes_tail_and_survives_feedback_budget(self):
        from mah.team_posts import feedback

        lines = []
        for n in range(30):
            lines.extend(["=" * 70, f"FAIL: test_case_{n} (demo.Case.test_case_{n})", "-" * 70,
                          "Traceback (most recent call last):", "x" * 6900, f"AssertionError: value {n}", ""])
        lines.extend(["-" * 70, "Ran 30 tests in 0.2s", "", "FAILED (failures=30)", "last line"])
        self.engine.stdout = "\n".join(lines).encode()
        self.engine.faults["test"] = 10
        result = self.runner().run("unit")
        text = result["output_tail"]
        self.assertTrue(text.startswith("【自測失敗摘要】"))
        self.assertLessEqual(len(text.encode()), isolated_output.LIMIT)
        self.assertTrue(text.endswith("last line"))
        summary = text.split("【輸出結尾】")[0]
        for n in range(30):
            self.assertIn(f"test_case_{n} ", summary)
            self.assertIn(f"AssertionError: value {n}", summary)
        prompt = feedback([dict(result, test_id="unit")], 1200)
        self.assertIn("test_case_0 ", prompt)
        self.assertLessEqual(len(prompt.encode()), 1200)

    def test_unittest_error_redaction_and_pytest_short_summary(self):
        self.engine.stdout = ("ERROR: test_load (demo.Load.test_load)\n" + "-" * 70 +
                              "\ntoken\n=CANARY\n" + "-" * 70 + "\nRan 1 test in 0.1s\n"
                              "FAILED (errors=1)\n"
                              "==== short test summary info ====\n"
                              "FAILED demo.py::Test::test_item[2] - AssertionError: mismatch\n"
                              "ERROR demo.py::test_read - OSError: missing\n"
                              "==== 1 failed, 1 error in 1s ====\n").encode()
        self.engine.faults["test"] = 10
        result = self.runner().run("unit")
        text = result["output_tail"]
        self.assertNotIn("CANARY", text)
        summary, sep, _ = text.partition("【輸出結尾】")
        self.assertTrue(sep)
        self.assertIn("test_load (demo.Load.test_load) — [REDACTED]", summary)
        self.assertIn("demo.py::Test::test_item[2] — AssertionError: mismatch", summary)
        self.assertIn("demo.py::test_read — OSError: missing", summary)

    def test_long_failure_lines_do_not_delay_or_change_verdict(self):
        for code, status in ((0, "passed"), (10, "failed")):
            with self.subTest(code=code):
                self.reset_engine()
                self.engine.faults["test"] = code
                self.engine.stdout = (b"FAILED " + b"::a" * 10000 + b"\n") * 2
                runner = self.runner()
                start = monotonic()
                result = runner.run("unit")
                self.assertEqual(result["status"], status)
                self.assertLess(monotonic() - start, 1)
                self.assertNotIn("output_summary_chars", result)

    def test_summary_is_optional_and_only_parsed_after_failure(self):
        for code, status in ((0, "passed"), (10, "failed")):
            self.reset_engine()
            self.engine.faults["test"] = code
            self.engine.stdout = b"FAILED a::b - message\n"
            with patch.object(isolated_output.FailureSummary, "feed", side_effect=ValueError) as feed:
                result = self.runner().run("unit")
            self.assertEqual(feed.called, code == 10)
            self.assertEqual(result["status"], status)
            self.assertEqual(result["output_tail"], self.engine.stdout.decode())

    def test_printed_failures_cannot_change_success(self):
        self.engine.stdout = b"FAILED tests.py::test_fake - AssertionError: fake\n"
        result = self.runner().run("unit")
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["output_tail"], self.engine.stdout.decode())

    def test_output_exact_byte_boundary_and_long_line_suffix(self):
        limit = 16 * 1024
        for length in (limit, limit + 1, 128 * limit + 3):
            self.reset_engine()
            data = b"x" * (length - 3) + b"END"
            self.engine.stdout, self.engine.stderr = data[:-3], data[-3:]
            result = self.runner().run("unit")
            self.assertEqual(result["output_tail"].encode(), data[-limit:])
            self.assertEqual(result["output_truncated"], length > limit)
        self.reset_engine()
        self.engine.stdout, self.engine.stderr = b"\xff" * limit, b"END"
        result = self.runner().run("unit")
        self.assertTrue(result["output_sanitized"] and result["output_truncated"])
        self.assertLessEqual(len(result["output_tail"].encode()), limit)
        self.assertTrue(result["output_tail"].endswith("END"))

    def test_safe_text_and_line_redaction_preserve_next_error(self):
        self.engine.stdout = (b"before\n\xff\x00\x1b\x7f" + (
            "ok\u034f\u200b\u202e\u2066\ufeff\n"
            "token=synthetic\n"
            "to\u200bken\uff1dhidden\n"
            "Bearer\rsynthetic\n"
            "--token\u2028synthetic\n"
            "to\rken=synthetic\n"
            "assistant: synthetic\n"
            "mail demo@example.invalid\n"
            "AssertionError: visible\n").encode())
        result = self.runner().run("unit")
        self.assertEqual(result["output_tail"], "before\n\ufffdok\n" + "[REDACTED]\n" * 7 + "AssertionError: visible\n")
        self.assertTrue(result["output_sanitized"] and result["output_redacted"])
        self.assertFalse(result["output_truncated"])

    def test_mask_spans_fragments_and_multiline_private_keys(self):
        limit = 16 * 1024
        for raw in (b"token=" + b"x" * (3 * limit) + b"synthetic\n",
                    b"token" + b" " * (2 * limit) + b"=synthetic\n",
                    b"x" * (limit - 2) + b"token=synthetic\n",
                    b"-----BEGIN RSA PRIVATE KEY-----\n" + b"x" * (3 * limit)
                    + b"\nsynthetic\n-----END RSA PRIVATE KEY-----\n"):
            self.reset_engine()
            self.engine.stdout = raw + b"AssertionError: visible"
            result = self.runner().run("unit")
            self.assertTrue(result["output_redacted"] and result["output_truncated"])
            self.assertEqual(set(result["output_tail"].splitlines()), {"[REDACTED]", "AssertionError: visible"})

    def test_terminal_sequences_and_split_field_values(self):
        limit = isolated_output.LIMIT
        for raw in (b"pass\x1b[31mword\x1b[0m=\x1b[2Khidden\n",
                    b"x" * (limit - 7) + b"token\x1b[0m=hidden\n",
                    b"x" * (limit - 3) + b"token=\n\n \t\n\x1b[1mhidden\x1b[0m\n",
                    b"token=" + b" " * (limit * 3) + b"\n\nhidden\n",
                    b"tok\x1b]0;title\x1b\\en\x1b[5D=hidden\n",
                    b"pass\x1b]0;line one\nline two\x1b\\word=hidden\n",
                    b"token\x1b[31=hidden\n", b"pass\x9b0mword=hidden\n", "api\u009b2K_key=hidden\n".encode(),
                    b"token=\n \n" + b"h" * (limit * 2) + b"hidden\n",
                    b"token=\x1b[31m\n\nhidden\n", b"--token\nhidden\n"):
            with self.subTest(prefix=raw[:40]):
                report = isolated_output.read_tail(BytesIO(raw + b"visible\n"))
                self.assertTrue(report["output_redacted"])
                self.assertNotIn("hidden", report["output_tail"])
                self.assertTrue(report["output_tail"].endswith("visible\n"))
        for raw in (b"\x1b]title;hidden", b"token=hidden\x1b[31", b"\x1bPpayload\nhidden"):
            result = isolated_output.read_tail(BytesIO(raw))
            self.assertNotIn("hidden", result["output_tail"])
            self.assertTrue(result["output_sanitized"] and result["output_redacted"])

    def test_color_and_cursor_controls_preserve_normal_text(self):
        class ShortReads(BytesIO):
            def readline(self, size):
                return super().readline(min(2, size))

        raw = (b"\x1b]0;title\a\x1b[32mPASS\x1b[0m \x1b[?25lunit\x1b[?25h\n"
               b"\x1b]0;title\x1b\\tail\x1b[2K\x1b[5D\n")
        result = isolated_output.read_tail(ShortReads(raw))
        self.assertEqual(result, dict(output_tail="PASS unit\ntail\n", output_sanitized=True,
                                      output_redacted=False, output_truncated=False))
        for raw in (b"token=hidden\n", b"token=\x1b[32mhidden\x1b[0m\n",
                    b"token=\n\nhidden\n", b"token=\n \ntoken=\nhidden\n"):
            text = isolated_output.read_tail(BytesIO(raw + b"next\nlast"))["output_tail"]
            self.assertNotIn("hidden", text)
            self.assertTrue(text.endswith("\nnext\nlast"))

    def test_utf8_boundary_and_unclosed_key(self):
        raw = b"x" * (16 * 1024 - 1) + "界\n".encode()
        result = isolated_output.read_tail(BytesIO(raw))
        self.assertEqual(result["output_tail"].encode(), raw[-16 * 1024:])
        self.assertFalse(result["output_sanitized"])
        raw = b"start\n-----BEGIN PRIVATE KEY-----\nsynthetic\n"
        result = isolated_output.read_tail(BytesIO(raw))
        self.assertEqual(result["output_tail"], "start\n[REDACTED]\n[REDACTED]\n")
        self.assertTrue(result["output_redacted"])

    def test_leaked_pipe_writer_cannot_block_cleanup_or_claim_success(self):
        engine = self.engine

        def leak(argv, **kwargs):
            if ir._TEST in argv:
                self.addCleanup(os.close, os.dup(kwargs["stdout"]))
            return engine(argv, **kwargs)

        self.call.side_effect = leak
        start = monotonic()
        result = self.runner().run("unit")
        self.assertLess(monotonic() - start, 5)
        self.assertEqual((result["reason"], result["status"], result["cleanup"]),
                         ("output_capture_failed", "unknown", "removed"))

    def test_continuous_output_has_bounded_reads_timeout_and_cleanup(self):
        class CheckedStream(BytesIO):
            def readline(self, limit=-1):
                if not 0 < limit <= 16 * 1024:
                    raise AssertionError("unbounded read")
                return super().readline(limit)

        output = isolated_output.read_tail(CheckedStream(b"x" * (128 * 1024)))
        self.assertEqual(len(output["output_tail"]), 16 * 1024)
        engine = self.engine

        def flood(argv, **kwargs):
            result = engine(argv, **kwargs)
            if ir._TEST in argv:
                end = monotonic() + kwargs["timeout"]
                while monotonic() < end:
                    os.write(kwargs["stdout"], b"." * 4096)
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            return result

        self.call.side_effect = flood
        start = monotonic()
        with patch.object(ir, "_TIMEOUT", 0.25):
            report = self.runner().run("unit")
        self.assertLess(monotonic() - start, 5)
        self.assertEqual((report["status"], report["reason"], report["cleanup"]), ("unknown", "test_timeout", "removed"))
        self.assertEqual(report["output_tail"], "." * (16 * 1024))
        self.assertTrue(report["output_truncated"])
        self.assertEqual(self.engine.steps[-2:], ["test", "rm"])

    def test_snapshot_receipt_drift_blocks_before_docker(self):
        runner = self.runner()
        (self.snapshot.control / "snapshot.receipt.json").write_bytes(b"{}")
        self.blocked(runner.run("unit"))
        self.call.assert_not_called()

    def test_untrusted_or_unapproved_files_block_before_create(self):
        for path in ("../secret", ".git/config", "other/new", "C:/data", "/tmp/data", "unknown"):
            self.blocked(self.runner(inputs=[path]).run("unit"))
        (self.snapshot.workspace / DEV.path).write_bytes(b"changed")
        self.blocked(self.runner().run("unit"), "input_changed_outside_scope")
        (self.snapshot.workspace / DEV.path).write_bytes(self.blobs[DEV.path])
        (self.snapshot.workspace / "src.py").write_bytes(b'password = "synthetic-sample-value"')
        self.blocked(self.runner().run("unit"))
        (self.snapshot.workspace / "src.py").unlink()
        self.blocked(self.runner().run("unit"), "input_missing")
        self.call.assert_not_called()

    def test_linked_file_rejected(self):
        linked = self.snapshot.workspace / "src.py"
        linked.unlink()
        os.link(self.snapshot.workspace / "other", linked)
        self.blocked(self.runner().run("unit"))
        self.call.assert_not_called()

    @unittest.skipIf(os.name == "nt", "POSIX symlink")
    def test_symlink_ancestor_rejected(self):
        folder = self.snapshot.workspace / "tests"
        folder.rename(self.root / "outside")
        folder.symlink_to(self.root / "outside", target_is_directory=True)
        self.blocked(self.runner().run("unit"))
        self.call.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows named streams")
    def test_windows_stream_rejected(self):
        Path(str(self.snapshot.workspace / "src.py") + ":data").write_bytes(b"synthetic")
        self.blocked(self.runner().run("unit"))
        self.call.assert_not_called()

    def test_static_mismatches_prevent_start(self):
        changes = {
            "HostConfig": dict(NetworkMode="host", PortBindings={"1": []}, PidMode="host", IpcMode="host",
                               Privileged=True, CapAdd=["ALL"], CapDrop=[], SecurityOpt=[], Devices=[{}],
                               DeviceRequests=[{}], ReadonlyRootfs=False, Binds=["/tmp:/tmp"], PidsLimit=0,
                               Memory=0, MemorySwap=-1, NanoCpus=0, Tmpfs={}, Mounts=[{}, {}],
                               RestartPolicy={"Name": "always"}),
            "Config": dict(Env=ENV + ["TOKEN=private"], User="0", Entrypoint=["sh"], Cmd=["other"],
                           Healthcheck={"Test": ["CMD", "sh"]}, Volumes={"/data": {}}),
            "mount": dict(Source="/", Destination="/home", RW=True, Type="volume", Propagation="shared"),
            "container": dict(Id="wrong", Image="tag", Mounts=[{}, {}], Platform="windows"),
        }
        for section, entries in changes.items():
            for key, value in entries.items():
                with self.subTest(section=section, key=key):
                    self.reset_engine()
                    item = self.engine.inspect
                    target = item if section == "container" else item["Mounts"][0] if section == "mount" else item[section]
                    target[key] = value
                    self.blocked(self.runner().run("unit"))
                    self.assertEqual(self.engine.steps, ["version", "create", "inspect", "rm"])

    def test_live_mismatches_block_even_after_clean_inspect(self):
        for key, value in dict(platform="win32", environment=1, uid=0, gid=0, groups=[0],
                               no_new_privs=0, seccomp=0, no_caps=False, work_ro=False, root_ro=False,
                               interfaces=["lo", "eth0"], work_mounts=["/work", "/work/extra"],
                               inputs_sha256="wrong", challenge="stale", cpu=["max", "100000"],
                               pids=128, memory=0, swap=1, extra="private").items():
            with self.subTest(key=key):
                self.reset_engine()
                self.engine.live[key] = value
                self.blocked(self.runner().run("unit"), "runtime_mismatch")
                self.assertEqual(self.engine.steps[-2:], ["probe", "rm"])

    def test_malformed_evidence_and_partial_failure_cleanup(self):
        for step, raw in [("create", b"--privileged"), ("inspect", b"[{}]"), ("inspect", b"invalid"),
                          ("probe", b'{"uid":0,"uid":65534}'), ("probe", b"\xff"), ("probe", b"x" * 131073)]:
            with self.subTest(step=step):
                self.reset_engine()
                self.engine.overrides[step] = raw
                self.blocked(self.runner().run("unit"))
                self.assertEqual(self.engine.steps[-1], "rm")
                self.assertNotIn("--privileged", self.engine.calls[-1][1])
        for step in ("create", "inspect", "start", "probe"):
            with self.subTest(step=step):
                self.reset_engine()
                self.engine.faults[step] = 1
                self.blocked(self.runner().run("unit"), step + "_failed")
                self.assertEqual(self.engine.steps[-1], "rm")

    def test_fail_incomplete_timeout_and_cleanup_failure_never_retry(self):
        for failure, status, reason in [
            (10, "failed", None), (5, "incomplete", None), (1, "unknown", "test_execution_unknown"),
            (subprocess.TimeoutExpired("private", 60), "unknown", "test_timeout"),
        ]:
            with self.subTest(status=status):
                self.reset_engine()
                self.engine.faults["test"] = failure
                report = self.runner().run("unit")
                self.assertEqual(report["status"], status)
                self.assertEqual(report["reason"], reason)
                self.assertEqual(report["mode"], ir.RESTRICTED if reason else ir.ISOLATED)
                self.assertEqual(report["acceptance"], "not_run")
                self.assertEqual(self.engine.steps[-2:], ["test", "rm"])
                self.assertEqual(self.engine.steps.count("test"), 1)
        self.reset_engine()
        self.engine.faults["rm"] = 1
        report = self.runner().run("unit")
        self.assertEqual(report["mode"], ir.RESTRICTED)
        self.assertEqual(report["cleanup"], "unconfirmed")
        self.assertEqual(report["reason"], "cleanup_unconfirmed")
        self.assertEqual(report["status"], "unknown")
        self.assertIsNone(report["platform"])
        self.assertEqual(report["uncovered_platforms"], ["linux", "windows"])
        self.assertEqual(report["not_run"]["unit"], "cleanup_unconfirmed")
        self.assertEqual(self.engine.steps.count("test"), 1)

    def test_lost_create_response_preserves_primary_fault_and_cleanup_uncertainty(self):
        self.engine.faults.update(create=subprocess.TimeoutExpired("private", 10), rm=1)
        report = self.runner().probe()
        self.blocked(report, "backend_timeout")
        self.assertEqual(report["cleanup"], "unconfirmed")
        self.assertEqual(self.engine.steps, ["version", "create", "rm"])
        self.assertEqual(self.engine.calls[-1][1][-1], self.engine.calls[1][1][7])

    def test_redteam_unicode_nfc_casefold_overlap_dict_plan_and_staging_outside_run_dir(self):
        # Cross-module review #7 & #8:
        # 1) NFC(NFC(path).casefold()) catches "\u1fb7" vs "\u1fb6\u03b9" overlap.
        self.assertTrue(ir._overlap("tests/\u1fb7.py", "tests/\u1fb6\u03b9.py"))
        with self.assertRaises(dw.LedgerError):
            dw._paths(["tests/\u1fb7.py", "tests/\u1fb6\u03b9.py"])
        # 2) Empty acceptance_paths / acceptance_plan are rejected, while joint_report dict plan works.
        self.blocked(self.runner(acceptance_paths=[]).probe(), "acceptance_paths_required")
        self.blocked(self.runner(acceptance_plan=[]).probe(), "invalid_acceptance_plan")
        dict_plan = {"independent": "e" * 64}
        report = self.runner(acceptance_plan=dict_plan).run("unit")
        self.assertEqual(report["mode"], ir.ISOLATED)
        self.assertEqual(report["status"], "passed")
        # 3) Staging directory is outside runs/<run_id> so control dir stays clean.
        self.assertFalse(self.engine.work.is_relative_to(self.snapshot.control.parent))
