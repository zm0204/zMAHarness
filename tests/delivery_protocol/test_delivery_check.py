import copy
import base64
import ctypes
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

try:
    from mah.delivery_protocol import runner, validator
except ModuleNotFoundError:
    from delivery_protocol import runner, validator


ROOT = Path(runner.__file__).parent
TESTS = Path(__file__).resolve().parent
FIXTURES = TESTS / "fixtures"
SEMGREP = FIXTURES / "semgrep"
sys.path.insert(0, str(SEMGREP))
from normalize import normalize


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="delivery tests ")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        for source in (FIXTURES / "input").iterdir():
            shutil.copyfile(source, self.root / source.name)
        self.request = self.make_request(self.root, "diff", "fixture-scan", self.root / "artifact.patch")
        self.scan = validator.validate_input(self.request)

    def gate(self, request, modules, **kwargs):
        kwargs.setdefault("core_evidence", {
            "input_digest": request["input_digest"], "policy_sha256": self.scan.policy_sha256,
            "checks": dict.fromkeys(runner.CORE_CHECKS, True)})
        kwargs.setdefault("module_roots", [TESTS])
        return runner.run_gate(request, modules, **kwargs)

    def make_request(self, folder, kind, scan_id, artifact):
        patch = folder / "artifact.patch"
        base = folder / "base-manifest.json"
        candidate = folder / "candidate-manifest.json"
        return {
            "schema_version": "1.0", "scan_id": scan_id,
            "artifact": {"kind": kind, "path": str(artifact)},
            "base_manifest_path": str(base), "candidate_manifest_path": str(candidate),
            "input_digest": validator.compute_input_digest(kind, *(
                validator.sha256(path.read_bytes()) for path in (patch, base, candidate)
            )),
            "policy": {"id": "delivery-v1", "config_path": str(self.root / "policy.json")},
        }

    def fixture(self, name="warning", directory="valid"):
        return (FIXTURES / directory / f"{name}.sarif").read_bytes()

    def run_config(self, mode="report", fixture="clean", directory="valid"):
        return {"argv": [sys.executable, str(TESTS / "checker_fixture.py"), mode,
                         str(FIXTURES / directory / f"{fixture}.sarif"), "marker"],
                "name": "fixture-checker", "version": "1.2", "ruleset_sha256": "a" * 64}

    def worktree_request(self):
        tree = self.root / "sealed copy"
        tree.mkdir()
        shutil.copyfile(SEMGREP / "sample.py", tree / "sample.py")
        return self.make_request(SEMGREP, "worktree", "semgrep-smoke", tree)

    def test_canonical_digest(self):
        self.assertEqual(validator.canonical_json({"z": "測", "a": 1}), '{"a":1,"z":"測"}'.encode())
        digest = validator.compute_input_digest("diff", "1" * 64, "2" * 64, "3" * 64)
        self.assertEqual(digest, "fb429366cce089fe2fcc9cf0d971a3f15c19247adf1a58a730aeb50e426cbbba")
        self.assertNotEqual(digest, validator.compute_input_digest("worktree", "1" * 64, "2" * 64, "3" * 64))

    def test_digest_is_independent_of_deployment_paths(self):
        moved = self.root / "moved"
        moved.mkdir()
        for name in ("artifact.patch", "base-manifest.json", "candidate-manifest.json"):
            shutil.copyfile(self.root / name, moved / name)
        request = self.make_request(moved, "diff", "fixture-scan", moved / "artifact.patch")
        self.assertEqual(validator.validate_input(request).request["input_digest"], self.request["input_digest"])

    def test_request_contract(self):
        for parts, bad in [
            (("schema_version",), "2.0"), (("artifact", "kind"), "repo"),
            (("artifact", "path"), "relative/file"), (("policy", "config_path"), "file:///local"),
            (("new",), "field"), (("scan_id",), "x" * 129), (("input_digest",), "A" * 64),
        ]:
            with self.subTest(field=parts):
                request = copy.deepcopy(self.request)
                target = request
                for item in parts[:-1]:
                    target = target[item]
                target[parts[-1]] = bad
                with self.assertRaises(validator.ProtocolError):
                    validator.validate_input(request)

    def test_changed_sealed_patch(self):
        Path(self.request["artifact"]["path"]).write_bytes(b"changed")
        with self.assertRaisesRegex(validator.ProtocolError, "digest"):
            validator.validate_input(self.request)

    def test_manifest_directory_collision(self):
        path = self.root / "candidate-manifest.json"
        data = validator.decode_json(path.read_bytes())
        data["files"]["SRC/another.py"] = data["files"]["src/demo.py"]
        path.write_bytes(validator.canonical_json(data))
        request = self.make_request(self.root, "diff", "fixture-scan", self.root / "artifact.patch")
        with self.assertRaisesRegex(validator.ProtocolError, "collision"):
            validator.validate_input(request)

    def test_worktree_requires_sealed_patch(self):
        with self.assertRaisesRegex(validator.ProtocolError, "requires the sealed patch"):
            validator.validate_input(self.worktree_request())

    def test_worktree_file_hash_is_verified(self):
        request = self.worktree_request()
        path = Path(request["artifact"]["path"]) / "sample.py"
        path.write_bytes(b"x" + path.read_bytes()[1:])
        with self.assertRaisesRegex(validator.ProtocolError, "manifest"):
            validator.validate_input(request, SEMGREP / "artifact.patch")

    def test_worktree_extra_files_and_git_metadata_are_rejected(self):
        request = self.worktree_request()
        extra = Path(request["artifact"]["path"]) / ".git"
        extra.write_text("unused", encoding="ascii")
        with self.assertRaisesRegex(validator.ProtocolError, "repository path"):
            validator.validate_input(request, SEMGREP / "artifact.patch")

    def test_worktree_links_are_rejected(self):
        request = self.worktree_request()
        link = Path(request["artifact"]["path"]) / "outside"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(SEMGREP), str(link))
        else:
            link.symlink_to(SEMGREP, target_is_directory=True)
        with self.assertRaisesRegex(validator.ProtocolError, "link"):
            validator.validate_input(request, SEMGREP / "artifact.patch")

    def test_valid_fixtures(self):
        blocked = {"high", "critical", "module-error", "false-pass-with-high", "invocation-failure", "complete-with-false",
                   "invocation-error-notification", "multiple-runs-high", "multiple-runs-error"}
        cases = sorted((FIXTURES / "valid").glob("*.sarif"))
        self.assertGreaterEqual(len(cases), 10)
        for case in cases:
            with self.subTest(case=case.stem):
                report = validator.validate_report(case.read_bytes(), self.scan)
                self.assertEqual(report.blocked, case.stem in blocked)
        self.assertEqual(validator.validate_report(self.fixture("critical"), self.scan).findings[0]["severity"],
                         "critical")
        self.assertEqual(validator.validate_report(self.fixture("info"), self.scan).findings[0]["severity"], "info")

    def test_invalid_fixtures(self):
        cases = sorted((FIXTURES / "invalid").glob("*.sarif"))
        self.assertGreaterEqual(len(cases), 10)
        for case in cases:
            with self.subTest(case=case.stem), self.assertRaises(validator.ProtocolError):
                validator.validate_report(case.read_bytes(), self.scan)

    def test_report_size_boundary(self):
        raw = self.fixture("clean")
        capped = raw.ljust(validator.MAX_REPORT_BYTES, b" ")
        self.assertFalse(validator.validate_report(capped, self.scan).blocked)
        with self.assertRaisesRegex(validator.ProtocolError, "exceeds"):
            validator.validate_report(capped + b" ", self.scan)

    def test_finding_count_boundary_across_runs(self):
        data = validator.decode_json(self.fixture("multiple-runs"))
        for run in data["runs"]:
            run["results"] *= 500
        report = validator.validate_report(validator.canonical_json(data), self.scan)
        self.assertEqual(len({finding["id"] for finding in report.findings}), 1000)
        data["runs"][0]["results"].append(data["runs"][0]["results"][0])
        with self.assertRaisesRegex(validator.ProtocolError, "too many findings"):
            validator.validate_report(validator.canonical_json(data), self.scan)

    def test_native_semgrep_is_normalized_then_blocked(self):
        request = self.worktree_request()
        scan = validator.validate_input(request, SEMGREP / "artifact.patch")
        raw = (SEMGREP / "raw.sarif").read_bytes()
        with self.assertRaises(validator.ProtocolError):
            validator.validate_report(raw, scan)
        normalized = normalize(raw, request)
        committed = validator.decode_json((SEMGREP / "normalized.sarif").read_bytes())
        self.assertEqual(normalized, committed)
        identity = ("Semgrep OSS", "1.188.0", validator.sha256((SEMGREP / "rule.yml").read_bytes()))
        validated = validator.validate_report(validator.canonical_json(normalized), scan, identity)
        self.assertTrue(validated.blocked)
        self.assertEqual(len(validated.findings), 1)
        self.assertEqual(validated.findings[0]["severity"], "high")
        self.assertEqual(validated.findings[0]["locations"][0]["start_line"], 9)

    def test_semgrep_reports_failed_invocation(self):
        raw = validator.decode_json((SEMGREP / "raw.sarif").read_bytes())
        raw["runs"][0]["invocations"][0]["executionSuccessful"] = False
        with self.assertRaisesRegex(validator.ProtocolError, "did not complete"):
            normalize(validator.canonical_json(raw), self.worktree_request())

    def test_empty_module_list_requires_bound_core_evidence(self):
        self.assertEqual(self.gate(self.request, [], core_evidence=None)["verdict"], "BLOCKED")
        evidence = {"input_digest": self.request["input_digest"], "policy_sha256": self.scan.policy_sha256,
                    "checks": dict.fromkeys(runner.CORE_CHECKS, True)}
        ready = self.gate(self.request, [], core_evidence=evidence)
        self.assertEqual((ready["verdict"], ready["coverage"], ready["modules"]), ("READY", "core-only", []))
        self.assertEqual(ready["notice"], "未做外掛程式分析")
        evidence["checks"]["scope"] = False
        self.assertEqual(self.gate(self.request, [], core_evidence=evidence)["verdict"], "BLOCKED")

    def test_every_branch_requires_core_before_parsing_or_launch(self):
        for modules in ([], [self.run_config()], [self.run_config(), self.run_config()], "invalid"):
            for evidence in (None, {}, {"input_digest": self.request["input_digest"],
                                       "policy_sha256": self.scan.policy_sha256,
                                       "checks": dict.fromkeys(runner.CORE_CHECKS, 1)}):
                with self.subTest(modules=modules, evidence=evidence), patch.object(runner, "_invoke") as invoke:
                    result = self.gate(self.request, modules, core_evidence=evidence)
                    self.assertEqual(result["category"], "core_failed", result)
                    self.assertEqual(result["modules"], [])
                    invoke.assert_not_called()

    def test_each_core_check_and_binding_is_required(self):
        evidence = {"input_digest": self.request["input_digest"], "policy_sha256": self.scan.policy_sha256,
                    "checks": dict.fromkeys(runner.CORE_CHECKS, True)}
        for name in runner.CORE_CHECKS:
            for value in (False, None, 1, "true"):
                broken = copy.deepcopy(evidence)
                broken["checks"][name] = value
                self.assertEqual(self.gate(self.request, [self.run_config()], core_evidence=broken)["category"],
                                 "core_failed")
        for key in ("input_digest", "policy_sha256"):
            broken = copy.deepcopy(evidence)
            broken[key] = "f" * 64
            self.assertEqual(self.gate(self.request, [self.run_config()], core_evidence=broken)["category"],
                             "core_failed")

    def test_missing_level_defaults_to_medium_and_missing_remediation_has_notice(self):
        result = validator.validate_report(self.fixture("missing-level"), self.scan)
        self.assertEqual(result.findings[0]["severity"], "medium")
        result = validator.validate_report(self.fixture("missing-remediation"), self.scan)
        self.assertEqual(result.findings[0]["remediation"], ["無修補指引"])

    def test_invocations_and_errors_cannot_be_laundered_by_clean_run(self):
        for fixture in ("invocation-failure", "complete-with-false", "invocation-error-notification",
                        "multiple-runs-error", "multiple-runs-high"):
            result = self.gate(self.request, [self.run_config(fixture=fixture), self.run_config()])
            self.assertEqual(result["verdict"], "BLOCKED", result)
            self.assertEqual(result["modules"][1]["verdict"], "READY", result)
        for fixture in ("invocation-warning", "invocation-note"):
            report = validator.validate_report(self.fixture(fixture), self.scan)
            self.assertFalse(report.blocked)
            self.assertEqual(len(report.diagnostics), 1)

    def test_schema_keywords_and_structural_contract(self):
        supported = {"$schema", "title", "description", "$defs", "$ref", "type", "required",
                     "properties", "additionalProperties", "items", "minItems", "maxItems", "const",
                     "enum", "minLength", "maxLength", "pattern", "minimum", "allOf", "anyOf", "if", "then", "else"}
        def walk(schema):
            if schema is False:
                return
            self.assertFalse(schema.keys() - supported)
            for key in ("properties", "$defs"):
                for child in schema.get(key, {}).values():
                    walk(child)
            for key in ("items", "if", "then", "else"):
                if key in schema:
                    walk(schema[key])
            for key in ("allOf", "anyOf"):
                for child in schema.get(key, []):
                    walk(child)
        for path in validator.SCHEMA_DIR.glob("*.json"):
            walk(validator.decode_json(path.read_bytes()))
        for directory in ("valid", "invalid"):
            for case in (FIXTURES / directory).glob("*.sarif"):
                try:
                    value = validator.decode_json(case.read_bytes())
                except validator.ProtocolError:
                    continue
                try:
                    validator._validate_schema(value, "sarif-subset.v1.json")
                except validator.ProtocolError:
                    with self.assertRaises(validator.ProtocolError):
                        validator.validate_report(case.read_bytes(), self.scan)
                else:
                    if directory == "valid":
                        validator.validate_report(case.read_bytes(), self.scan)

    def test_schema_rejects_obsolete_side_and_requires_boolean_invocations(self):
        for fixture in ("old-location-side", "invocation-not-boolean", "invocation-missing-notification",
                        "critical-without-level", "info-without-level", "conflicting-info", "level-none"):
            data = validator.decode_json(self.fixture(fixture, "invalid"))
            with self.subTest(fixture=fixture), self.assertRaises(validator.ProtocolError):
                validator._validate_schema(data, "sarif-subset.v1.json")
        with self.assertRaises(validator.ProtocolError):
            validator._schema_check({}, {"$ref": "https://invalid.example/schema"}, {}, "test")

    def test_core_only_records_protocol_and_schema_hashes(self):
        result = self.gate(self.request, [])
        self.assertEqual(result["protocol_revision"], "phase5b-1")
        self.assertEqual(result["schema_sha256s"], {path.name: validator.sha256(path.read_bytes())
                                                 for path in validator.SCHEMA_DIR.glob("*.json")})

    def test_raw_report_is_preserved_before_temp_cleanup(self):
        saved = []
        def preserve(raw, metadata):
            folders = list(Path(tempfile.gettempdir()).glob("delivery-check-*"))
            self.assertTrue(any((folder / "report.sarif").is_file() for folder in folders))
            saved.append((raw, metadata))
        result = self.gate(self.request, [self.run_config()], save_report=preserve)
        self.assertEqual(result["verdict"], "READY", result)
        self.assertEqual(saved[0][0], self.fixture("clean"))
        self.assertEqual(saved[0][1]["name"], "fixture-checker")
        self.assertEqual(result["modules"][0]["report_sha256"], validator.sha256(saved[0][0]))
        fallback = self.gate(self.request, [self.run_config()])
        self.assertEqual(base64.b64decode(fallback["modules"][0]["report_base64"]), self.fixture("clean"))

    def test_failed_report_preservation_blocks(self):
        def fail(*args):
            raise OSError("fixture storage failure")
        result = self.gate(self.request, [self.run_config()], save_report=fail)
        self.assertEqual(result["category"], "checker_error", result)
        self.assertIn("preservation failed", result["modules"][0]["reason"])
        self.assertEqual(base64.b64decode(result["modules"][0]["report_base64"]), self.fixture("clean"))

    def test_invalid_report_bytes_are_also_preserved(self):
        saved = []
        result = self.gate(self.request, [self.run_config(fixture="duplicate-key", directory="invalid")],
                           save_report=lambda raw, module: saved.append(raw))
        self.assertEqual(saved, [self.fixture("duplicate-key", "invalid")])
        self.assertEqual(result["category"], "checker_error")

    def test_interpreter_script_requires_trusted_deployment_root(self):
        config = self.run_config()
        for script in (self.root / "candidate.py",):
            script.write_text("raise RuntimeError('must not launch')", encoding="utf-8")
            config["argv"][1] = str(script)
            with patch.object(runner, "_invoke") as invoke:
                result = self.gate(self.request, [config], module_roots=[self.root])
                self.assertEqual(result["category"], "checker_error", result)
                invoke.assert_not_called()
        with patch.object(runner, "_invoke") as invoke:
            result = self.gate(self.request, [self.run_config()], source_roots=[TESTS])
            self.assertEqual(result["category"], "checker_error", result)
            invoke.assert_not_called()
        config["argv"] = [sys.executable, "-c", "raise RuntimeError('must not launch')"]
        result = self.gate(self.request, [config])
        self.assertEqual(result["category"], "checker_error", result)
        result = self.gate(self.request, [self.run_config()], module_roots=[])
        self.assertEqual(result["category"], "checker_error", result)

    def test_pinned_script_rules_and_config_mutations_block(self):
        config = self.run_config()
        # Deployment must be outside the sealed input control directory.
        with tempfile.TemporaryDirectory() as deploy_name:
            deploy = Path(deploy_name).resolve()
            script = deploy / "checker.py"
            rules = deploy / "rules.yml"
            script.write_text("# fixture", encoding="utf-8")
            rules.write_text("rules", encoding="utf-8")
            config["argv"] = [sys.executable, str(script), "--config=" + str(rules)]
            for target in (script, rules):
                def mutate(argv, request, output, folder, deadline):
                    output.write_bytes(self.fixture("clean"))
                    target.write_bytes(target.read_bytes() + b"changed")
                with patch.object(runner, "_invoke", side_effect=mutate):
                    result = self.gate(self.request, [config], module_roots=[deploy])
                self.assertEqual(result["category"], "artifact_invalid", result)
                self.assertIn("materials changed", result["reason"])

    def test_fixture_migration_is_complete_and_exact(self):
        migration = validator.decode_json((TESTS / "fixture-migration.json").read_bytes())
        self.assertEqual(sum(item["source"].endswith(".sarif") for item in migration), 60)
        for item in migration:
            raw = (FIXTURES / item["destination"]).read_bytes()
            self.assertEqual(validator.sha256(raw), item["destination_sha256"], item["destination"])
            if item["change"] == "unchanged":
                self.assertEqual(item["source_sha256"], item["destination_sha256"])

    def test_copied_package_cli_works_without_harness_or_site_packages(self):
        with tempfile.TemporaryDirectory(prefix="standalone delivery ") as location:
            parent = Path(location).resolve()
            package = parent / "delivery_protocol"
            shutil.copytree(ROOT, package, ignore=shutil.ignore_patterns("__pycache__"))
            request = self.root / "request.json"
            request.write_bytes(validator.canonical_json(self.request))
            evidence = self.root / "core.json"
            evidence.write_bytes(validator.canonical_json({
                "input_digest": self.request["input_digest"], "policy_sha256": self.scan.policy_sha256,
                "checks": dict.fromkeys(runner.CORE_CHECKS, True)}))
            modules = self.root / "modules.json"
            modules.write_bytes(b"[]")
            for script, arguments in (
                ("runner.py", ["--modules", str(modules), "--core-evidence", str(evidence)]),
                ("validator.py", ["--report", str(FIXTURES / "valid/clean.sarif")]),
            ):
                result = subprocess.run([sys.executable, "-I", "-S", "-B", str(package / script),
                                         "--request", str(request), *arguments], cwd=parent,
                                        capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(validator.decode_json(result.stdout)["verdict"], "READY")
            result = subprocess.run([sys.executable, "-I", "-S", "-B", str(package / "runner.py"),
                                     "--request", str(request), "--modules", str(modules)], cwd=parent,
                                    capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(validator.decode_json(result.stdout)["category"], "core_failed")
            result = subprocess.run([sys.executable, "-B", "-S", "-m", "delivery_protocol.runner",
                                     "--request", str(request), "--modules", str(modules),
                                     "--core-evidence", str(evidence)], cwd=parent,
                                    env={key: value for key, value in os.environ.items() if key != "PYTHONPATH"},
                                    capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(os.name == "nt", "Windows Job API")
    def test_windows_job_assignment_failure_never_launches_checker(self):
        with patch.object(runner.process_scope.WindowsJob, "assign", side_effect=OSError("fixture assign")):
            result = self.gate(self.request, [self.run_config("sleep")])
        self.assertEqual(result["category"], "checker_error", result)
        self.assertFalse((self.root / "marker").exists())

    def test_unconfirmed_tree_cleanup_blocks(self):
        with patch.object(runner, "_stop", side_effect=runner.ProtocolError("fixture unconfirmed cleanup")) as stop:
            # Avoid creating a real orphan in the fault-injection test.
            with patch.object(runner.subprocess, "Popen") as popen:
                popen.return_value.poll.return_value = 0
                popen.return_value.stdout.read.return_value = b""
                popen.return_value.stderr.read.return_value = b""
                if os.name == "nt":
                    with patch.object(runner.process_scope.WindowsJob, "assign"):
                        result = self.gate(self.request, [self.run_config()])
                else:
                    result = self.gate(self.request, [self.run_config()])
        self.assertEqual(result["category"], "checker_error", result)
        stop.assert_called_once()

    def test_hardlinked_scan_file_is_rejected(self):
        request = self.worktree_request()
        path = Path(request["artifact"]["path"]) / "sample.py"
        os.link(path, self.root / "hardlink")
        with self.assertRaises(validator.ProtocolError):
            validator.validate_input(request, SEMGREP / "artifact.patch")

    def test_checker_environment_and_relative_path(self):
        with patch.dict(os.environ, {"DELIVERY_FIXTURE_SECRET": "fixture", "PYTHONPATH": str(self.root)}):
            ready = self.gate(self.request, [self.run_config("environment")])
        self.assertEqual(ready["verdict"], "READY", ready)
        config = self.run_config()
        config["argv"][0] = "python"
        self.assertIn("absolute", self.gate(self.request, [config])["reason"])

    def test_missing_configured_executable(self):
        config = self.run_config()
        config["argv"][0] = str(self.root / "not-installed.exe")
        result = self.gate(self.request, [config])
        self.assertEqual(result["verdict"], "BLOCKED")
        self.assertIn("missing", result["modules"][0]["reason"])

    def test_most_severe_verdict_wins(self):
        result = self.gate(self.request,
                                 [self.run_config(fixture="false-pass-with-high"), self.run_config()])
        self.assertEqual(result["verdict"], "BLOCKED", result)
        self.assertEqual([item["verdict"] for item in result["modules"]], ["BLOCKED", "READY"], result)
        self.assertEqual(result["modules"][0]["findings"][0]["severity"], "high")

    def test_warning_remains_visible(self):
        config = self.run_config(fixture="warning")
        result = self.gate(self.request, [config])
        self.assertEqual(result["verdict"], "READY", result)
        self.assertEqual(result["modules"][0]["findings"][0]["severity"], "medium")
        self.assertEqual(result["modules"][0]["config_sha256"],
                         validator.sha256(validator.canonical_json(config)))

    def test_status_error_is_always_blocked(self):
        result = self.gate(self.request, [self.run_config(fixture="module-error")])
        self.assertEqual(result["verdict"], "BLOCKED", result)
        self.assertIn("status=error", result["modules"][0]["reason"])

    def test_identity_mismatch(self):
        for key, value in [("name", "unknown-driver"), ("version", "different"), ("ruleset_sha256", "c" * 64)]:
            with self.subTest(key=key):
                config = self.run_config()
                config[key] = value
                result = self.gate(self.request, [config])
                self.assertIn("module, version or ruleset mismatch", result["modules"][0]["reason"])

    def test_invalid_output_is_blocked_by_runner(self):
        for fixture in ("wrong-digest", "unknown-version", "duplicate-key", "nan"):
            with self.subTest(fixture=fixture):
                result = self.gate(self.request, [self.run_config(fixture=fixture, directory="invalid")])
                self.assertEqual(result["verdict"], "BLOCKED", result)
                self.assertIn("reason", result["modules"][0])

    def test_missing_oversized_and_nonzero_output(self):
        for mode, text in [("missing", "missing report"), ("write-big", "exceeds"),
                           ("stdout", "stdout/stderr exceeds"), ("stderr", "stdout/stderr exceeds"),
                           ("exit", "exited nonzero (7)")]:
            with self.subTest(mode=mode):
                result = self.gate(self.request, [self.run_config(mode)])
                self.assertEqual(result["verdict"], "BLOCKED", result)
                self.assertIn(text, result["modules"][0]["reason"])

    def test_report_link_is_blocked(self):
        result = self.gate(self.request, [self.run_config("link")])
        self.assertIn("unsafe temporary output retained", result["modules"][0]["reason"])

    def test_patch_mutation_is_blocked(self):
        result = self.gate(self.request, [self.run_config("mutate")])
        self.assertIn("digest", result["reason"])

    def test_policy_mutation_is_blocked(self):
        result = self.gate(self.request, [self.run_config("policy-mutate")])
        self.assertIn("policy changed", result["reason"])

    def test_module_budget(self):
        result = self.gate(self.request, [self.run_config("sleep"), self.run_config()], module_seconds=1)
        self.assertEqual(result["verdict"], "BLOCKED", result)
        self.assertEqual(result["modules"][0]["reason"], "checker timed out")
        self.assertEqual(result["modules"][1]["verdict"], "READY", result)
        self.assertTrue((self.root / "marker").exists())

    def test_gate_budget(self):
        result = self.gate(self.request, [self.run_config("sleep"), self.run_config()], gate_seconds=1)
        self.assertEqual(result["reason"], "gate time budget exhausted")
        self.assertEqual(len(result["modules"]), 1)

    def test_cli_verdict_and_exit_codes(self):
        request = self.root / "request.json"
        request.write_bytes(validator.canonical_json(self.request))
        modules = self.root / "modules.json"
        modules.write_bytes(validator.canonical_json([self.run_config()]))
        evidence = self.root / "core.json"
        evidence.write_bytes(validator.canonical_json({
            "input_digest": self.request["input_digest"], "policy_sha256": self.scan.policy_sha256,
            "checks": dict.fromkeys(runner.CORE_CHECKS, True)}))
        cases = (
            ("runner.py", "--modules", modules, "READY", 0),
            ("validator.py", "--report", FIXTURES / "valid" / "critical.sarif", "BLOCKED", 1),
            ("validator.py", "--report", self.root / "absent.sarif", "BLOCKED", 1),
        )
        for script, option, arg, verdict, exit_code in cases:
            with self.subTest(script=script, input=arg.name):
                result = subprocess.run(
                    [sys.executable, "-B", str(ROOT / script), "--request", str(request), option, str(arg), *(["--core-evidence", str(evidence), "--module-root", str(TESTS)]
                                                                  if script == "runner.py" else [])],
                    capture_output=True, timeout=10, check=False,
                )
                self.assertEqual(result.returncode, exit_code, result.stderr)
                self.assertEqual(validator.decode_json(result.stdout)["verdict"], verdict)

    def _assert_leaf_terminated(self):
        marker = self.root / "marker"
        self.assertTrue(marker.exists(), "detached grandchild did not start")
        pid = int(marker.read_text(encoding="ascii"))
        if sys.platform == "linux":
            self.assertFalse(Path(f"/proc/{pid}").exists())
        else:
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel32.WaitForSingleObject.restype = wintypes.DWORD
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel32.OpenProcess(0x100000, False, pid)
            if handle:
                try:
                    self.assertEqual(kernel32.WaitForSingleObject(handle, 0), 0)
                finally:
                    kernel32.CloseHandle(handle)
            else:
                self.assertEqual(ctypes.get_last_error(), 87)

    def test_timeout_terminates_detached_grandchild(self):
        result = self.gate(self.request, [self.run_config("tree-timeout")], module_seconds=1.5)
        self.assertEqual(result["verdict"], "BLOCKED", result)
        self.assertEqual(result["modules"][0]["reason"], "checker timed out")
        self._assert_leaf_terminated()

    def test_normal_exit_cleans_detached_grandchild(self):
        result = self.gate(self.request, [self.run_config("tree-success")])
        self.assertEqual(result["verdict"], "READY", result)
        self._assert_leaf_terminated()
