"""Invoke configured delivery checkers and compute the gate verdict."""

import argparse
import base64
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import signal
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time

if __package__:
    from . import process_scope, validator
    from .validator import (
        MAX_CONTROL_BYTES, MAX_REPORT_BYTES, SHA256, ProtocolError, absolute_path,
        canonical_json, decode_json, is_link, read_file, sha256, validate_input, validate_report,
    )
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import process_scope
    import validator
    from validator import (
        MAX_CONTROL_BYTES, MAX_REPORT_BYTES, SHA256, ProtocolError, absolute_path,
        canonical_json, decode_json, is_link, read_file, sha256, validate_input, validate_report,
    )


MODULE_SECONDS = 120
GATE_SECONDS = 300
MAX_LOG_BYTES = MAX_REPORT_BYTES
CORE_CHECKS = {"integrity", "paths", "scope", "size", "secret_patterns"}
LAUNCHER = Path(process_scope.__file__).resolve()


@dataclass(frozen=True)
class Module:
    argv: tuple
    identity: tuple
    config_sha256: str


def parse_modules(config):
    if type(config) is not list:
        raise ProtocolError("modules configuration must be an array")
    modules = []
    for entry in config:
        if type(entry) is not dict or entry.keys() != {"argv", "name", "version", "ruleset_sha256"}:
            raise ProtocolError("invalid checker configuration fields")
        argv, name, version, rules = (entry[key] for key in ("argv", "name", "version", "ruleset_sha256"))
        if (type(argv) is not list or not argv
                or any(not isinstance(arg, str) or "\0" in arg for arg in argv)
                or any(not isinstance(item, str) or not 1 <= len(item) <= 128 for item in (name, version))
                or not isinstance(rules, str) or not SHA256.fullmatch(rules)):
            raise ProtocolError("invalid checker argv or identity")
        absolute_path(argv[0])
        modules.append(Module(tuple(argv), (name, version, rules), sha256(canonical_json(entry))))
    return modules


def _executable(module, request):
    path = absolute_path(module.argv[0]).resolve(strict=True)
    if not path.is_file() or (os.name == "nt" and path.suffix.lower() != ".exe"):
        raise ProtocolError("checker executable must be a native executable on Windows")
    if request["artifact"]["kind"] == "worktree":
        tree = Path(request["artifact"]["path"]).resolve()
        if path.is_relative_to(tree):
            raise ProtocolError("checker executable is inside its scan copy")
    return str(path)


def _materials(module, request, roots, source_roots=()):
    """Only the caller's deployed files may supply scripts, rules and config."""
    executable = Path(_executable(module, request))
    roots = tuple(absolute_path(str(root)).resolve(strict=True) for root in roots)
    forbidden = (Path(request["artifact"]["path"]).resolve(),
                 Path(request["base_manifest_path"]).resolve().parent,
                 Path(request["candidate_manifest_path"]).resolve().parent,
                 *(absolute_path(str(root)).resolve() for root in source_roots))
    if any(executable == item or executable.is_relative_to(item) for item in forbidden):
        raise ProtocolError("checker executable is inside source or scan inputs")
    paths = [executable, LAUNCHER, Path(validator.__file__).resolve(),
             *sorted(validator.SCHEMA_DIR.glob("*.json"))]
    for arg in module.argv[1:]:
        value = arg.split("=", 1)[-1] if arg.startswith("-") and "=" in arg else arg
        path = Path(value)
        if path.is_absolute():
            resolved = path.resolve(strict=True)
            if (not any(resolved.is_relative_to(root) for root in roots)
                    or any(resolved == item or resolved.is_relative_to(item) for item in forbidden)):
                raise ProtocolError("checker material is outside trusted deployment roots or inside scan inputs")
            for parent in (path, *path.parents):
                if is_link(parent.lstat()):
                    raise ProtocolError("checker material contains a link or reparse point")
            paths.append(path)
        elif ("/" in value or "\\" in value or path.suffix.lower() in
              (".py", ".pyw", ".js", ".sh", ".ps1", ".json", ".yaml", ".yml", ".toml")):
            raise ProtocolError("checker material paths must be absolute deployment paths")
    if executable.stem.lower().startswith(("python", "pypy")):
        if any(arg in ("-c", "-m", "-") or arg.startswith(("-c", "-m")) for arg in module.argv[1:]):
            raise ProtocolError("interpreter requires a deployed script, not inline code or module lookup")
    hashes = {}
    for path in dict.fromkeys(paths):
        # Executables can exceed the control JSON limit; hash with bounded memory.
        metadata = path.stat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 128 * 1024 * 1024:
            raise ProtocolError("invalid or oversized checker material")
        import hashlib
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        hashes[str(path)] = digest
    return hashes


@contextmanager
def _scratch():
    folder = Path(tempfile.mkdtemp(prefix="delivery-check-")).resolve()
    try:
        yield folder
    finally:
        # Never descend through a checker-created link/reparse point on cleanup.
        def inspect(directory):
            for child in directory.iterdir():
                metadata = child.lstat()
                if is_link(metadata):
                    raise ProtocolError(f"unsafe temporary output retained at {folder}")
                if stat.S_ISDIR(metadata.st_mode):
                    inspect(child)
                elif not stat.S_ISREG(metadata.st_mode):
                    raise ProtocolError(f"unsafe temporary output retained at {folder}")
        try:
            inspect(folder)
            shutil.rmtree(folder)
        except OSError as exc:
            raise ProtocolError(f"temporary cleanup failed; retained at {folder}") from exc


def _environment(folder):
    home, temp = folder / "home", folder / "tmp"
    home.mkdir()
    temp.mkdir()
    env = {"HOME": str(home), "TMPDIR": str(temp), "TZ": "UTC"}
    if os.name == "nt":
        windows = process_scope.windows_directory()
        env.update(SYSTEMROOT=str(windows), WINDIR=str(windows),
                   PATH=os.pathsep.join((str(windows / "System32"), str(windows))),
                   USERPROFILE=str(home), APPDATA=str(home), LOCALAPPDATA=str(home),
                   TEMP=str(temp), TMP=str(temp))
    else:
        env.update(PATH="/usr/bin:/bin", LANG="C.UTF-8")
    return env


class LogCounter:
    """Count both streams as they arrive and retain none of their content."""

    def __init__(self):
        self.size = 0
        self.lock = threading.Lock()
        self.overflow = threading.Event()
        self.failed = threading.Event()

    def drain(self, stream):
        try:
            with stream:
                while chunk := stream.read(16 * 1024):
                    with self.lock:
                        self.size += len(chunk)
                        if self.size > MAX_LOG_BYTES:
                            self.overflow.set()
                            return
        except OSError:
            self.failed.set()


def _check_report_size(path):
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    if is_link(metadata) or not stat.S_ISREG(metadata.st_mode):
        raise ProtocolError("report output must be a regular file")
    if metadata.st_size > MAX_REPORT_BYTES:
        raise ProtocolError("report output exceeds 2 MiB")


def _stop(process, job):
    try:
        process.stdin.close()
    finally:
        if job is not None:
            job.stop()
        try:
            process.wait(timeout=process_scope.CLEANUP_SECONDS)
        except subprocess.TimeoutExpired as exc:
            if sys.platform == "linux":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                process.kill()
            process.wait(timeout=1)
            raise ProtocolError("checker process-tree cleanup could not be confirmed") from exc


@contextmanager
def _observed_job(scope, closed):
    job = scope.__enter__()
    try:
        yield job
    finally:
        scope.__exit__(*sys.exc_info())
        closed()


def _invoke(argv, staged_request, output, folder, deadline, *, observe_process=None, working_directory=None,
            observe_launcher=None, before_release=None, remaining=None):
    if sys.platform not in ("linux", "win32"):
        raise ProtocolError("checker runner requires Windows or Linux")
    windows = os.name == "nt"
    scope = process_scope.WindowsJob() if windows else nullcontext()
    stopped = False
    if observe_launcher is not None:
        tree_empty = observe_launcher("creating", None)
        if windows:
            def closed():
                if stopped and assigned:
                    observe_launcher("job_empty", process)
            scope = _observed_job(scope, closed)
        else:
            # The launcher forwards the tree receipt alongside a separate stdin file.
            argv = ("--tree-empty-file", str(tree_empty), "--prompt-file", os.devnull, *argv)
    command = [sys.executable, "-I", "-B", "-S", str(LAUNCHER),
               *argv, "--request", str(staged_request), "--output", str(output)]
    environment = _environment(folder)
    counter = LogCounter()
    readers = []
    with scope as job:
        process = subprocess.Popen(
            command, cwd=working_directory or folder, env=environment, shell=False, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
            start_new_session=not windows,
            creationflags=subprocess.CREATE_NO_WINDOW if windows else 0,
        )
        assigned = False
        try:
            if observe_launcher is not None:
                observe_launcher("created", process)
            if job is not None:
                job.assign(process.pid)
                assigned = True
                if observe_launcher is not None:
                    observe_launcher("assigned", process)
            if observe_process is not None:
                observe_process(process)
            for stream in (process.stdout, process.stderr):
                reader = threading.Thread(target=counter.drain, args=(stream,), daemon=True)
                reader.start()
                readers.append(reader)
            # The launcher can't start the checker until it belongs to the Windows job.
            if time.monotonic() >= deadline:
                raise ProtocolError("checker timed out")
            if observe_launcher is not None:
                observe_launcher("releasing", process)
            if before_release is not None:
                before_release()
            process.stdin.write(b"1")
            if observe_launcher is not None:
                observe_launcher("released", process)
            while True:
                budget = remaining() if remaining else deadline - time.monotonic()
                if budget <= 0:
                    raise ProtocolError("checker timed out")
                if counter.overflow.is_set():
                    raise ProtocolError("checker stdout/stderr exceeds 2 MiB")
                _check_report_size(output)
                exit_code = process.poll()
                if exit_code is not None:
                    break
                time.sleep(min(0.02, budget, max(0, deadline - time.monotonic())))
        finally:
            try:
                _stop(process, job if assigned else None)
                stopped = True
            finally:
                for reader in readers:
                    reader.join(timeout=process_scope.CLEANUP_SECONDS)
                for stream in (process.stdout, process.stderr):
                    if not readers:
                        stream.close()
        if any(reader.is_alive() for reader in readers) or counter.failed.is_set():
            raise ProtocolError("checker log capture did not finish")
        if counter.overflow.is_set():
            raise ProtocolError("checker stdout/stderr exceeds 2 MiB")
        _check_report_size(output)
        if exit_code:
            raise ProtocolError(f"checker exited nonzero ({exit_code})")


def _failure(reason, modules=(), category="checker_error"):
    return {"verdict": "BLOCKED", "reason": reason, "category": category, "modules": list(modules)}


def _core_verified(evidence, scan_input):
    if not isinstance(evidence, dict) or evidence.keys() != {"input_digest", "policy_sha256", "checks"}:
        return False
    checks = evidence["checks"]
    return (evidence["input_digest"] == scan_input.request["input_digest"]
            and evidence["policy_sha256"] == scan_input.policy_sha256
            and isinstance(checks, dict) and checks.keys() == CORE_CHECKS
            and all(value is True for value in checks.values()))


def _run_gate(request, module_config, patch_path=None, core_evidence=None, *,
             module_seconds=MODULE_SECONDS, gate_seconds=GATE_SECONDS,
             save_report=None, module_roots=(), source_roots=(), observe_launcher=None):
    """Trust caller-owned core evidence and deployment roots; never execute worker config.

    save_report(raw_bytes, module_metadata) must durably preserve the bytes or raise.
    Without a callback the exact bytes are retained as report_base64 in the result.
    observe_launcher(phase, process) supplies the Linux receipt path at "creating".
    """
    gate_deadline = time.monotonic() + gate_seconds
    try:
        request = decode_json(canonical_json(request))
        scan_input = validate_input(request, patch_path)
    except ProtocolError as exc:
        return _failure(str(exc), category="artifact_invalid")

    if not _core_verified(core_evidence, scan_input):
        return _failure("trusted evidence of completed core checks is required", category="core_failed")
    try:
        modules = parse_modules(module_config)
    except ProtocolError as exc:
        return _failure(str(exc))
    binding = {"protocol_revision": validator.PROTOCOL_REVISION,
               "schema_sha256s": {path.name: sha256(read_file(path, MAX_CONTROL_BYTES, "schema"))
                                  for path in sorted(validator.SCHEMA_DIR.glob("*.json"))},
               "policy_sha256": scan_input.policy_sha256}

    if time.monotonic() >= gate_deadline:
        return _failure("gate time budget exhausted")
    if not modules:
        return {"verdict": "READY", "coverage": "core-only", "modules": [],
                "notice": "未做外掛程式分析", **binding}

    outcomes = []
    pinned = []
    observer = {} if observe_launcher is None else {"observe_launcher": observe_launcher}
    for module in modules:
        try:
            pinned.append(_materials(module, request, module_roots, source_roots))
        except (ProtocolError, OSError):
            pinned.append(None)
    for index, module in enumerate(modules):
        if time.monotonic() >= gate_deadline:
            return _failure("gate time budget exhausted", outcomes)
        deadline = min(gate_deadline, time.monotonic() + module_seconds)
        outcome = {"name": module.identity[0], "version": module.identity[1],
                   "ruleset_sha256": module.identity[2], "config_sha256": module.config_sha256,
                   "verdict": "BLOCKED"}
        outcomes.append(outcome)
        raw = None
        try:
            current_input = validate_input(request, patch_path)
            if current_input.policy_sha256 != scan_input.policy_sha256:
                return _failure("policy changed during the scan", outcomes, "stale")
            materials = _materials(module, request, module_roots, source_roots)
            if pinned[index] is None or materials != pinned[index]:
                raise ProtocolError("checker materials changed before the scan")
            outcome["material_sha256s"] = materials
            executable = _executable(module, request)
            with _scratch() as folder:
                staged_request = folder / "request.json"
                staged_request.write_bytes(canonical_json(request))
                output = folder / "report.sarif"
                try:
                    _invoke((executable, *module.argv[1:]), staged_request, output, folder, deadline, **observer)
                finally:
                    if output.exists() and not is_link(output.lstat()) and output.is_file():
                        raw = read_file(output, MAX_REPORT_BYTES, "report output")
                        outcome["report_sha256"] = sha256(raw)
                        if save_report is None:
                            outcome["report_base64"] = base64.b64encode(raw).decode("ascii")
                        else:
                            try:
                                save_report(raw, {"name": module.identity[0],
                                                  "config_sha256": module.config_sha256})
                            except Exception as exc:
                                outcome["report_base64"] = base64.b64encode(raw).decode("ascii")
                                raise ProtocolError("raw report preservation failed") from exc
        except FileNotFoundError:
            outcome["reason"] = "configured checker executable is missing"
        except (OSError, subprocess.SubprocessError):
            outcome["reason"] = "checker launch, capture or process-tree cleanup failed"
        except ProtocolError as exc:
            outcome["reason"] = str(exc)

        try:
            current_input = validate_input(request, patch_path)
            if current_input.policy_sha256 != scan_input.policy_sha256:
                return _failure("policy changed during the scan", outcomes, "stale")
            for configured, expected in zip(modules, pinned):
                if expected is not None and _materials(configured, request, module_roots, source_roots) != expected:
                    raise ProtocolError("checker materials changed during the scan")
        except (ProtocolError, OSError) as exc:
            return _failure(str(exc), outcomes, "artifact_invalid")
        if time.monotonic() >= gate_deadline:
            return _failure("gate time budget exhausted", outcomes)
        if raw is None or "reason" in outcome:
            outcome.setdefault("reason", "missing report output")
            outcome["category"] = "checker_error"
            continue

        try:
            report = validate_report(raw, scan_input, module.identity)
            if time.monotonic() >= deadline:
                raise ProtocolError("checker exceeded its time budget")
        except ProtocolError as exc:
            outcome["reason"] = str(exc)
            outcome["category"] = "checker_error"
            continue
        outcome.update(asdict(report))
        if report.failed:
            outcome["reason"] = "checker reported status=error"
            outcome["category"] = "checker_error"
        elif report.blocked:
            outcome["category"] = "finding_high"
        if not report.blocked:
            outcome["verdict"] = "READY"

    category = ("checker_error" if any(item.get("category") == "checker_error" for item in outcomes)
                else "finding_high" if any(item.get("category") == "finding_high" for item in outcomes) else None)
    return {"verdict": "BLOCKED" if category else "READY", "category": category,
            "coverage": sorted({coverage for item in outcomes for coverage in item.get("coverages", ())}),
            "modules": outcomes, **binding}


def run_gate(request, module_config, patch_path=None, core_evidence=None, *,
             module_seconds=MODULE_SECONDS, gate_seconds=GATE_SECONDS,
             save_report=None, module_roots=(), source_roots=(), observe_launcher=None):
    """Run the standalone gate; raw reports go to save_report or report_base64."""
    try:
        result = _run_gate(request, module_config, patch_path, core_evidence,
                           module_seconds=module_seconds, gate_seconds=gate_seconds,
                           save_report=save_report, module_roots=module_roots, source_roots=source_roots,
                           observe_launcher=observe_launcher)
    except (ProtocolError, OSError, ValueError, TypeError, RecursionError) as exc:
        result = _failure(str(exc), category="artifact_invalid")
    result["protocol_revision"] = validator.PROTOCOL_REVISION
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--modules", type=Path, required=True, help="controller-owned module list")
    parser.add_argument("--patch", type=Path, help="sealed patch for a worktree request")
    parser.add_argument("--core-evidence", type=Path, help="trusted core checks required for every gate")
    parser.add_argument("--module-root", type=Path, action="append", default=[],
                        help="trusted deployment root for checker scripts/rules/config (repeatable)")
    parser.add_argument("--source-root", type=Path, action="append", default=[],
                        help="source repo or worker root forbidden for checker materials (repeatable)")
    args = parser.parse_args()
    try:
        def read_control(path, label):
            return decode_json(read_file(path, MAX_CONTROL_BYTES, label))

        result = run_gate(
            read_control(args.request, "request"), read_control(args.modules, "modules configuration"),
            args.patch.resolve() if args.patch else None,
            read_control(args.core_evidence, "core-check evidence") if args.core_evidence else None,
            module_roots=args.module_root,
            source_roots=args.source_root,
        )
    except ProtocolError as exc:
        result = _failure(str(exc))
    print(json.dumps(result, ensure_ascii=True))
    return int(result["verdict"] == "BLOCKED")


if __name__ == "__main__":
    raise SystemExit(main())
