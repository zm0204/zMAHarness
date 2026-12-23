"""Controller-only development tests for a directory-v1 snapshot.

Construct IsolatedRunner before dispatch from the approved SnapshotBinding,
acceptance_plan, all independent spec paths (read-only or out of scope), and
explicit development inputs. Call probe() before dispatch. If scope_safe is
false, exclude the conflicting paths before allowing even restricted edits.
Expose only run(id) for an isolated session, never Docker or an acceptance API.
Each run creates and verifies a fresh container, regardless of prior probes.

Trust the local Docker installation/daemon and a controller-pinned local Linux
image ID with /usr/local/bin/python3, the standard library and no extra ENV,
volumes or hooks. Require cgroup v2. The controller owns the run directory
and must serialize snapshot edits with staging. No source checkout, control
files, Docker configuration or acceptance plan is mounted. Development exit
codes are untrusted observations and never satisfy delivery verification.
"""
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import unicodedata
from uuid import uuid4

from . import delegate_workspace as dw
from .delivery_protocol.validator import decode_json
from .isolated_output import FailureSummary, capture_output
from .isolated_staging import staging


RESTRICTED = "僅受限實作與討論"
ISOLATED = "已核驗隔離自測"
_DOCKER = Path("C:/Program Files/Docker/Docker/resources/bin/docker.exe" if os.name == "nt" else "/usr/bin/docker")
_ENDPOINT = "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"
_PYTHON = "/usr/local/bin/python3"
_ENV = ("PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/tmp", "LANG=C.UTF-8")
_TMPFS = "rw,noexec,nosuid,nodev,size=32m,mode=1777"
_USER = "65534:65534"
_TIMEOUT = 60
_LIFETIME = 90
_CONTAINER_NAME = re.compile(r"mah-test-[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}")
# PID 1 also ends the container if the controller or Docker client disappears.
_WATCHDOG = ("-I", "-S", "-B", "-c", f"import time; time.sleep({_LIFETIME})")


@dataclass(frozen=True)
class DevelopmentTest:
    test_id: str
    path: str
    platform: str = "linux"


class _Blocked(ValueError):
    pass


def _require(condition, reason):
    if not condition:
        raise _Blocked(reason)


def _digest(value):
    return sha256(dw.canonical(value)).hexdigest()


def _overlap(left, right):
    def key(path):
        return PurePosixPath(unicodedata.normalize("NFC", unicodedata.normalize("NFC", path).casefold()))
    a, b = key(left), key(right)
    return a.is_relative_to(b) or b.is_relative_to(a)


def _scope(snapshot, protected):
    receipt, _, base = dw._load(snapshot)
    allowed = set(receipt["read_scope"]) | receipt["write_scope"].keys()
    for path in protected:
        dw._path(path)
        _require(not any(_overlap(path, name) for name in receipt["write_scope"]), "acceptance_in_scope")
    return receipt, base, allowed


def _stage(snapshot, receipt, base, inputs, work, expected):
    # Materialize regular files afresh. Never bind a mutable Worker directory,
    # its parents, unlisted siblings or metadata (including named streams).
    limits = dw._limits(receipt["limits"])
    work.mkdir()
    hashes = {}
    size = 0
    for path in inputs:
        _require(not dw._denied(path) and not set(path.casefold().split("/")).intersection(
            {".docker", ".kube", ".azure", ".config", ".gitconfig", ".curlrc"}), "private_input")
        raw = dw._read(snapshot.workspace, path, limits.max_file_bytes, check_streams=True)
        _require(raw is not None, "input_missing")
        size += len(raw)
        _require(size <= limits.max_bytes and len(hashes) < limits.max_files, "input_budget")
        if dw._entry(raw) != base["files"].get(path):
            _require(receipt["write_scope"].get(path) in ("create", "modify"), "input_changed_outside_scope")
        target = work / path
        target.parent.mkdir(parents=True, exist_ok=True)
        for parent in target.relative_to(work).parents:
            (work / parent).chmod(0o755)
        target.write_bytes(raw)
        target.chmod(0o644)
        hashes[path] = sha256(raw).hexdigest()
    if expected is not None:
        _require(type(expected) is dict and hashes == expected, "input_hash_mismatch")
        staged = dw.inventory(work, limits, check_streams=True)["files"]
        _require({path: item["sha256"] for path, item in staged.items()} == hashes, "input_hash_mismatch")
    return _digest(hashes)


def _staging_parent(snapshot, staging_root):
    parent = Path(staging_root) if staging_root is not None else snapshot.runs_root / ".isolated-staging"
    parent = dw._outside(parent)
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent = dw._directory(parent)
    run_dir = snapshot.control.parent
    _require(not parent.is_relative_to(run_dir) and not run_dir.is_relative_to(parent)
             and not parent.is_relative_to(snapshot.repo) and not parent.is_relative_to(snapshot.workspace),
             "unsafe_staging_root")
    return parent


def _create(name, work, image):
    _require(not any(c in str(work) for c in ',\"\r\n\0'), "unsafe_mount_path")
    return [
        "create", "--name", name, "--pull=never", "--network=none", "--ipc=none",
        "--cgroupns=private", "--read-only", "--user", _USER, "--cap-drop=ALL",
        "--security-opt=no-new-privileges=true", "--no-healthcheck", "--log-driver=none", "--restart=no",
        "--cpus=1", "--memory=256m", "--memory-swap=256m", "--pids-limit=64",
        "--hostname=self-test", "--workdir=/", "--tmpfs=/tmp:" + _TMPFS,
        "--mount", f"type=bind,src={work},dst=/work,readonly,bind-recursive=disabled",
        *("--env=" + value for value in _ENV), "--entrypoint", _PYTHON, image, *_WATCHDOG,
    ]


def _inspect(raw, container, image, work):
    """Validate the daemon's response independently of the requested flags."""
    item, = decode_json(raw)
    config, host = item["Config"], item["HostConfig"]
    _require(item["Id"] == container and item["Image"] == image and item["Platform"] == "linux"
             and item["State"]["Status"] == "created", "container_mismatch")
    _require(config["Entrypoint"] == [_PYTHON] and config["Cmd"] == list(_WATCHDOG)
             and config["WorkingDir"] == "/" and config["Hostname"] == "self-test"
             and config["Healthcheck"]["Test"] == ["NONE"] and config["Volumes"] in (None, {}), "image_config")
    _require(sorted(config["Env"]) == sorted(_ENV), "container_environment")
    _require(host["NetworkMode"] == "none" and host["PortBindings"] in (None, {})
             and host["PublishAllPorts"] is False, "network")
    _require(config["User"] == _USER and host["Privileged"] is False
             and host["CapDrop"] == ["ALL"] and host["SecurityOpt"] == ["no-new-privileges=true"]
             and all(host[k] in (None, []) for k in ("Devices", "DeviceRequests", "GroupAdd", "CapAdd"))
             and host["PidMode"] in ("", "private") and host["IpcMode"] == "none"
             and host["CgroupnsMode"] == "private" and host["UsernsMode"] in ("", "private")
             and host["UTSMode"] in ("", "private"), "privileges")
    _require(host["ReadonlyRootfs"] is True and host["Tmpfs"] == {"/tmp": _TMPFS}
             and host["Binds"] in (None, []) and host["VolumesFrom"] in (None, []), "filesystem")
    binding, = host["Mounts"]
    _require(binding["Type"] == "bind" and binding["Source"] == str(work)
             and binding["Target"] == "/work" and binding["ReadOnly"] is True
             and binding["BindOptions"]["NonRecursive"] is True, "mount_policy")
    mount, = item["Mounts"]
    _require(mount["Type"] == "bind" and mount["Source"] == str(work)
             and mount["Destination"] == "/work" and mount["RW"] is False
             and mount["Propagation"] == "rprivate", "mount")
    _require(host["Memory"] == host["MemorySwap"] == 268435456 and host["NanoCpus"] == 1000000000
             and host["PidsLimit"] == 64 and host["LogConfig"]["Type"] == "none"
             and host["RestartPolicy"]["Name"] == "no", "limits")


# Only trusted stdlib code runs before the gate. Isolated Python, no site,
# cwd /, no project imports. Observe effective limits, not just CLI options.
_PROBE = r"""
import hashlib, json, os, pathlib, socket, sys
def read(path):
    return pathlib.Path(path).read_text().strip()
def digest(data):
    return hashlib.sha256(data).hexdigest()
def readonly(path):
    return bool(os.statvfs(path).f_flag & os.ST_RDONLY)
status = dict(line.split(":", 1) for line in read("/proc/self/status").splitlines())
cg = "/sys/fs/cgroup/"
files = {str(p.relative_to("/work")): digest(p.read_bytes())
         for p in pathlib.Path("/work").rglob("*") if p.is_file()}
mounts = [line.split()[4] for line in read("/proc/self/mountinfo").splitlines()]
print(json.dumps(dict(
    challenge=sys.argv[1], platform=sys.platform,
    inputs_sha256=digest(json.dumps(files, ensure_ascii=False, sort_keys=True,
                                   separators=(",", ":")).encode()),
    environment=os.environ == {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp",
                               "LANG": "C.UTF-8", "HOSTNAME": "self-test"},
    interfaces=sorted(name for _, name in socket.if_nameindex()),
    uid=os.geteuid(), gid=os.getegid(), groups=sorted(set(os.getgroups()) - {65534}),
    no_new_privs=int(status["NoNewPrivs"]), seccomp=int(status["Seccomp"]),
    no_caps=all(int(status[k], 16) == 0 for k in ("CapEff","CapPrm","CapInh","CapBnd","CapAmb")),
    root_ro=readonly("/"), work_ro=readonly("/work"),
    work_mounts=[p for p in mounts if p == "/work" or p.startswith("/work/")],
    memory=int(read(cg+"memory.max")), swap=int(read(cg+"memory.swap.max")),
    pids=int(read(cg+"pids.max")), cpu=read(cg+"cpu.max").split(),
)))
"""


def _verify_probe(raw, challenge, inputs):
    expected = dict(challenge=challenge, platform="linux", inputs_sha256=inputs,
                    environment=True, interfaces=["lo"], uid=65534, gid=65534, groups=[],
                    no_new_privs=1, seccomp=2, no_caps=True, root_ro=True, work_ro=True,
                    work_mounts=["/work"], memory=268435456, swap=0, pids=64, cpu=["100000", "100000"])
    observed = decode_json(raw)
    _require(dw.canonical(observed) == dw.canonical(expected), "runtime_mismatch")
    return observed


# A single development test file. No Worker-supplied interpreter or options.
_TEST = r"""
import os, sys, unittest
sys.path.insert(0, "/work")
folder, filename = os.path.split(sys.argv[1])
class Loader(unittest.TestLoader):
    missing = False

    def _get_module_from_name(self, name):
        try:
            return super()._get_module_from_name(name)
        except ModuleNotFoundError:
            self.missing = True
            raise

class Result(unittest.TextTestResult):
    skipped_cases = 0

    def startTest(self, test):
        self.current = test
        super().startTest(test)

    def addSkip(self, test, reason):
        # A skipped subtest or class is not a skipped individual case.
        if test is getattr(self, "current", None):
            self.skipped_cases += 1
        super().addSkip(test, reason)

loader = Loader()
suite = loader.discover(folder, pattern=filename)
result = unittest.TextTestRunner(resultclass=Result).run(suite)
if not result.wasSuccessful():
    # Discovery represents an import error as a single synthetic failed case.
    if loader.missing and result.testsRun == len(result.errors) == 1 and not result.failures:
        sys.exit(11)
    sys.exit(10)
if result.skipped and result.skipped_cases == result.testsRun:
    sys.exit(13)
if not result.testsRun:
    sys.exit(12)
if result.skipped:
    sys.exit(5)
"""

# Only the driver's exit code carries the outcome. stdout/stderr are diagnostics.
_OUTCOMES = {
    0: ("passed", None),
    5: ("incomplete", None),
    10: ("failed", None),
    11: ("not_run", "測試載入時回報缺少模組，容器僅提供 Linux Python 標準函式庫"),
    12: ("not_run", "沒有找到可執行的測試"),
    13: ("not_run", "測試在 Linux 全數略過"),
}


class _Docker:
    """A local-only CLI with a fresh empty config and no inherited environment."""

    def __init__(self, root, untrusted):
        executable = _DOCKER.resolve()
        _require(not any(executable.is_relative_to(p.resolve()) for p in untrusted), "unsafe_backend")
        self.root = root
        self.prefix = [str(executable), "--host", _ENDPOINT, "--config", str(root / "config")]
        (root / "config").mkdir()
        self.env = {"HOME": str(root)}
        if os.name == "nt":
            self.env.update(SystemRoot=os.environ["SystemRoot"], USERPROFILE=str(root))

    def call(self, args, *, output=None, timeout=10):
        test = output is not None
        try:
            result = subprocess.run(
                self.prefix + args, cwd=self.root, env=self.env, shell=False,
                stdin=subprocess.DEVNULL, stdout=output if test else subprocess.PIPE,
                stderr=subprocess.STDOUT if test else subprocess.DEVNULL, timeout=_TIMEOUT if test else timeout,
            )
        except FileNotFoundError:
            raise _Blocked("backend_missing") from None
        except subprocess.TimeoutExpired:
            raise _Blocked("test_timeout" if test else "backend_timeout") from None
        except OSError:
            raise _Blocked("backend_unavailable") from None
        if test:
            return result.returncode
        reason = {"version": "backend_unavailable", "exec": "probe_failed"}.get(args[0], args[0] + "_failed")
        _require(result.returncode == 0, reason)
        _require(len(result.stdout) <= 128 * 1024, "oversize_evidence")
        return result.stdout

    def require_linux(self):
        _require(self.call(["version", "--format", "{{.Server.Os}}"]).strip() == b"linux", "backend_platform")

    def remove(self, name):
        try:
            self.call(["rm", "--force", "--volumes", name])
        except _Blocked as exc:
            if str(exc) != "rm_failed":
                raise
            # An error alone cannot tell a missing container from a
            # daemon failure. Require a successful, empty listing.
            matches = self.call(["ps", "--all", "--filter", "name=" + name, "--quiet"])
            _require(matches == b"", "cleanup_unconfirmed")

    def execute(self, image, inputs, test, report, before_create, permit=None):
        self.require_linux()
        work = self.root / "work"
        name = "mah-test-" + uuid4().hex
        create = _create(name, work, image)
        report["container_name"] = name
        if before_create is not None:
            try:
                recorded = before_create(name)
            except Exception:
                raise _Blocked("name_not_recorded") from None
            _require(recorded is not False, "name_not_recorded")
        container = None
        try:
            identity = self.call(create).strip().decode("ascii")
            _require(re.fullmatch("[0-9a-f]{64}", identity), "invalid_container_id")
            container = identity
            inspected = self.call(["inspect", "--type=container", container])
            _inspect(inspected, container, image, work)
            _require(permit is None or permit(), "start_denied")
            self.call(["start", container])
            challenge = uuid4().hex
            live = self.call(["exec", container, _PYTHON, "-I", "-S", "-B", "-c", _PROBE, challenge])
            observed = _verify_probe(live, challenge, inputs)
            report["evidence"] = dict(
                backend="docker", container_id=container, image_id=image, runtime=observed,
                create_sha256=_digest(create), inspect_sha256=sha256(inspected).hexdigest(),
                probe_sha256=sha256(_PROBE.encode()).hexdigest(), mount="single_readonly_copy",
                network="none", timeout_seconds=_TIMEOUT, watchdog_seconds=_LIFETIME,
            )
            if test is None:
                report["status"] = "ready"
                return
            args = ["exec", "--workdir=/work", container, _PYTHON, "-I", "-S", "-B",
                    "-c", _TEST, "/work/" + test.path]
            report["evidence"]["test_argv_sha256"] = _digest(args)
            _require(permit is None or permit(), "test_denied")
            report["status"] = "unknown"
            failures = bytearray()
            with capture_output(report, staging=self.root, failures=failures) as output:
                code = self.call(args, output=output)
            _require(report["output_tail"] is not None, "output_capture_failed")
            _require(code in _OUTCOMES, "test_execution_unknown")
            status, reason = _OUTCOMES[code]
            report.update(status=status, reason=reason, exit_code=code, platform="linux", driver_version=2)
            if status == "failed":
                display = dict(output_tail=report["output_tail"], output_truncated=report["output_truncated"])
                try:
                    FailureSummary().prepend(display, failures)
                except Exception:
                    pass  # Optional display only. Keep the original masked tail and verdict.
                else:
                    report.update(display)
        finally:
            # A lost create response can leave a container behind. Never interpolate
            # malformed daemon output into a cleanup command.
            try:
                self.call(["rm", "--force", "--volumes", container or name])
                report["cleanup"] = "removed"
            except _Blocked:
                report["cleanup"] = "unconfirmed"


class IsolatedRunner:
    """Controller-held policy. Pass shared dependencies in inputs.

    Keep all independent specifications out of write scope. Supply their
    repo-relative paths in acceptance_paths, including any planned creations.
    Only the selected development test is staged alongside its dependencies.

    expected_hashes pins the exact staged set (all Linux tests for a probe).
    before_create(name) must durably record the name or raise/return False.
    After interruption, reconstruct this controller and call cleanup(name).
    Never expose either option, or cleanup, to the Worker.
    """

    def __init__(self, snapshot, *, acceptance_plan, acceptance_paths, inputs, tests,
                 image_id=None, staging_root=None):
        self._snapshot = snapshot
        self._untrusted = (snapshot.repo, snapshot.worktree_root, snapshot.runs_root)
        if isinstance(acceptance_paths, str) or isinstance(inputs, str):
            raise ValueError("Expected sequences of file paths")
        self._inputs = tuple(inputs)
        self._protected = tuple(acceptance_paths)
        self._tests = tuple(tests)
        self._image = image_id
        self._staging_root = staging_root
        self._acceptance = acceptance_plan
        self._frozen = _digest(acceptance_plan)

    def probe(self, *, expected_hashes=None, before_create=None):
        return self._attempt(None, expected_hashes, before_create)

    def run(self, test_id, *, expected_hashes=None, before_create=None, permit=None):
        return self._attempt(test_id, expected_hashes, before_create, requested=True, permit=permit)

    def cleanup(self, name):
        """Retry just the recorded removal, even if the snapshot no longer exists."""
        if type(name) is not str or not _CONTAINER_NAME.fullmatch(name):
            return dict(cleanup="rejected", reason="invalid_container_name")
        try:
            parent = _staging_parent(self._snapshot, self._staging_root)
            with staging(parent) as root:
                _Docker(dw._directory(root), self._untrusted).remove(name)
            return dict(cleanup="removed", reason=None)
        except _Blocked as exc:
            return dict(cleanup="unconfirmed", reason=str(exc))
        except (OSError, ValueError, RuntimeError):
            return dict(cleanup="unconfirmed", reason="cleanup_unconfirmed")

    def _attempt(self, test_id, expected_hashes, before_create, requested=False, permit=None):
        report = dict(purpose="development", mode=RESTRICTED, status="not_run", reason=None, scope_safe=False,
                      acceptance="not_run", acceptance_plan_sha256=self._frozen,
                      platform=None, uncovered_platforms=["linux", "windows"],
                      cleanup="not_needed", evidence=None, container_name=None,
                      output_tail=None, output_truncated=False, output_redacted=False, output_sanitized=False)
        try:
            _require(_digest(self._acceptance) == self._frozen, "acceptance_changed")
            if type(self._acceptance) is dict:
                _require(bool(self._acceptance) and all(
                    type(k) is str and bool(k.strip())
                    and type(v) is str and bool(re.fullmatch("[0-9a-f]{64}", v))
                    for k, v in self._acceptance.items()), "invalid_acceptance_plan")
                reserved = set(self._acceptance)
            elif isinstance(self._acceptance, (list, tuple)):
                _require(bool(self._acceptance) and all(
                    type(entry) is dict and type(entry.get("test_id")) is str and bool(entry["test_id"].strip())
                    for entry in self._acceptance), "invalid_acceptance_plan")
                reserved = {entry["test_id"] for entry in self._acceptance}
            else:
                _require(False, "invalid_acceptance_plan")
            _require(bool(self._protected), "acceptance_paths_required")
            receipt, base, allowed = _scope(self._snapshot, self._protected)
            report["scope_safe"] = True
            report["snapshot_sha256"] = self._snapshot.receipt_sha256
            by_id = {}
            for item in self._tests:
                _require(isinstance(item, DevelopmentTest)
                         and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", item.test_id)
                         and item.test_id not in reserved and item.test_id not in by_id
                         and item.platform in ("linux", "windows")
                         and item.path not in self._inputs and dw._path(item.path).endswith(".py"),
                         "invalid_test_policy")
                by_id[item.test_id] = item
            _require(by_id, "no_development_tests")
            report["not_run"] = {key: "unsupported_platform" if item.platform != "linux" else "not_requested"
                                 for key, item in by_id.items()}
            test = None
            if requested:
                _require(type(test_id) is str and test_id in by_id, "unknown_development_test")
                test = by_id[test_id]
                report["test_id"] = test_id
                _require(test.platform == "linux", "unsupported_platform")
                report["not_run"][test_id] = "blocked"
            _require(self._image and re.fullmatch("sha256:[0-9a-f]{64}", self._image), "pinned_image_required")
            selected = (test.path,) if test else tuple(t.path for t in self._tests if t.platform == "linux")
            _require(selected, "unsupported_platform")
            paths = dw._paths(self._inputs + selected)
            _require(set(paths) <= allowed, "input_outside_scope")
            staging_parent = _staging_parent(self._snapshot, self._staging_root)
            with staging(staging_parent) as root:
                inputs = _stage(self._snapshot, receipt, base, paths, root / "work", expected_hashes)
                _Docker(root, self._untrusted).execute(self._image, inputs, test, report, before_create, permit)
                _require(report["cleanup"] == "removed", "cleanup_unconfirmed")
            report["mode"] = ISOLATED
        except _Blocked as exc:
            report["reason"] = str(exc)
        except (ValueError, OSError, TypeError, KeyError, AttributeError, RuntimeError):
            report["reason"] = "invalid_snapshot_or_evidence"
        if report["mode"] == RESTRICTED:
            if report["status"] == "ready":
                report["status"] = "not_run"
            elif report["status"] != "not_run" or report.get("exit_code") is not None:
                report["status"] = "unknown"
                report["platform"] = None
                report["uncovered_platforms"] = ["linux", "windows"]
        if report["status"] == "unknown" and requested and "not_run" in report and test_id in report["not_run"]:
            report["not_run"][test_id] = (
                "cleanup_unconfirmed" if report["reason"] == "cleanup_unconfirmed" else "execution_unconfirmed"
            )
        elif report["mode"] == ISOLATED and report["status"] == "not_run":
            report["not_run"][test_id] = report["reason"]
        elif report["mode"] == ISOLATED and report["platform"] == "linux":
            report["uncovered_platforms"] = ["windows"]
            del report["not_run"][test_id]
        return report
