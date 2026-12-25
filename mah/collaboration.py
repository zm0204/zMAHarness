"""Controller + one contributor with Ledger-bound authorization.

The caller supplies trusted storage and scopes. A prepared pair on disk is not
authorization to launch a worker: worker execution requires an approved Ledger
Grant bound to the task ID, scopes, both run IDs, and pair receipt digest.
Each side can see its allowed inputs and modify only its own existing files.
Directory snapshots are copies for staging, not a sandbox for running untrusted
code. Claude workers use the Run Manager's restricted write path.
"""
from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from uuid import uuid4

from . import candidate_review, delegate_workspace as dw, delivery_artifact as artifact, joint_ledger
from .adapters.registry import WRITE_PROFILES
from .atomic_io import atomic_write
from .audit import audit_run
from .delivery_artifact import DeliveryLimits, SealedDelivery
from .delivery_ledger import _events as _delivery_events, project as _project_delivery
from .delivery_protocol import runner as contained_runner
from .delivery_protocol.validator import ProtocolError
from .delivery_service import DeliveryService
from .executable_path import refuse_inside_roots
from .ledger import (DELEGATE_TEMPLATE, IDENTIFIER, RUN_ID, SHA256, LedgerError, _team_kind, bound_scope,
                     digest as ledger_digest, grant_failure, path_identity, timestamp, valid_id)
from .ledger_reader import connect_read_only
from .model_detect import parse_cli_version
from .run_manager import (WriteReleaseDenied, _publish, _publish_round_posts, _result_document,
                          _write_tree_is_empty, check_write_task)
from .worker_result import DELIVERABLE, failure_text

_MAX_TASK_BYTES = 32 * 1024
_JOINT_PROFILE = "offline-joint-v1"
_OFFLINE_SCENARIOS = frozenset({
    "success", "failed", "timeout", "interrupted", "invalid_result",
    "no_change", "wrong_changed_files", "command_violation", "partial_status",
})
_OFFLINE_JOINT_WORKER = """
import json, os, pathlib, sys, time
scenario = sys.argv[1]
payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
if scenario == "timeout":
    time.sleep(60)
workspace = pathlib.Path(payload["workspace"]).resolve()
for rel, text in payload["edits"].items():
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\\\" in rel or ":" in rel:
        raise SystemExit(91)
    parts = rel.split("/")
    if any(p in ("", ".", "..", ".git") for p in parts):
        raise SystemExit(91)
    current = workspace
    for part in parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise SystemExit(91)
    target = current / parts[-1]
    if target.is_symlink():
        raise SystemExit(91)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.parent.resolve().is_relative_to(workspace):
        raise SystemExit(91)
    target.write_bytes(text.encode("utf-8"))
if scenario == "interrupted":
    os._exit(73)
if scenario == "failed":
    sys.exit(7)
if scenario == "invalid_result":
    sys.stdout.buffer.write(b"{not-json")
    sys.exit(0)
result = payload["result"]
if scenario == "wrong_changed_files":
    result["template_payload"]["changed_files"] = ["mismatch.py"]
elif scenario == "command_violation":
    result["template_payload"]["commands_run"] = ["pytest"]
elif scenario == "partial_status":
    result["status"] = "partial"
sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))
"""


@dataclass(frozen=True)
class Pair:
    task_id: str
    controller: dw.SnapshotBinding
    worker: dw.SnapshotBinding
    baseline: str
    shared_visibility: bool = False

    def _receipt(self):
        def reference(binding):
            return {"run_id": binding.run_id, "receipt_sha256": binding.receipt_sha256}

        payload = {
            "version": 1,
            "task_id": self.task_id,
            "baseline": self.baseline,
            "controller": reference(self.controller),
            "worker": reference(self.worker),
        }
        if self.worker.runs_root != self.controller.runs_root:
            payload["worker_runs_root"] = str(self.worker.runs_root)
        if self.shared_visibility:
            payload["shared_visibility"] = True
        return dw.canonical(payload)

    @property
    def receipt_sha256(self):
        return dw._hash(self._receipt())


@dataclass(frozen=True)
class Candidate:
    directory: Path
    controller_changes: tuple[str, ...]
    worker_changes: tuple[str, ...]
    manifest_sha256: str


@dataclass(frozen=True)
class JointProposal:
    card_id: str
    card_sha256: str
    task_id: str
    controller_run_id: str
    worker_run_id: str
    pair_receipt_sha256: str
    baseline: str
    task_sha256: str


@dataclass(frozen=True)
class JointRecord:
    card_id: str
    card_sha256: str
    card_status: str
    grant_id: str | None
    grant_status: str | None
    grant_expires_at: str | None
    grant_used_dispatches: int
    grant_max_dispatches: int
    repo: Path
    task_id: str
    baseline: str
    pair_receipt_sha256: str
    shared_visibility: bool
    controller_run_id: str
    controller_receipt_sha256: str
    controller_files: tuple[str, ...]
    worker_run_id: str
    worker_receipt_sha256: str
    worker_files: tuple[str, ...]
    shared: tuple[str, ...]
    adapter: str
    model: str
    effort: str
    cli_version: str | None
    timeout_seconds: int
    task_sha256: str
    worker_runs_root: Path
    worker_workspace: Path


@dataclass(frozen=True)
class JointStatus:
    task_id: str
    card_id: str
    grant_id: str | None
    action: str
    authorized: bool
    can_dispatch: bool
    can_stage: bool
    baseline_state: str
    controller_state: str
    worker_state: str
    controller_changes: tuple[str, ...]
    worker_changes: tuple[str, ...]
    worker_run: dict | None
    reasons: tuple[str, ...]


def _require(condition, message, *, code=20):
    if not condition:
        raise LedgerError(code, message)


def _disjoint(first, second):
    return not first.is_relative_to(second) and not second.is_relative_to(first)


def _baseline(repo, paths):
    source, blobs, _ = dw._source(repo, paths, {}, dw.SnapshotLimits())
    _require(len(blobs) == len(paths), "All selected files must exist")
    return dw._digest(source)


def _location(repo, storage, task_id):
    _require(valid_id(IDENTIFIER, task_id), "Invalid task identifier")
    repo = dw._directory(repo)
    top = dw._git(repo, "rev-parse", "--show-toplevel").decode("utf-8").strip()
    _require(Path(top).resolve() == repo, "Source must be a Git worktree root")
    return repo, dw._outside(storage) / ("pair-" + task_id)


def _read_checked(root, path, limit, expected_mode=None, *, check_streams=False):
    """Read a regular file without following symlinks; verify identity/mode on the open fd."""
    dw._path(path)
    root = dw._directory(root)
    parts = path.split("/")
    if os.name == "nt":
        current = root
        for part in parts[:-1]:
            current /= part
            _require(os.path.lexists(current), "Missing participant file")
            dw._info(current, True)
            _require(not os.path.lexists(current / ".git"), "Snapshot cannot cross a nested Git repository")
        target = root / path
        _require(os.path.lexists(target), "Missing participant file")
        linfo = dw._info(target)
        if check_streams:
            try:
                named = dw.has_named_data_stream(target)
            except OSError as exc:
                raise LedgerError(30, "無法完整列舉檔案的 Windows 資料流") from exc
            _require(not named, "檔案含有非預設的 Windows 資料流（ADS）")
        fd = None
        try:
            fd = os.open(target, os.O_RDONLY | getattr(os, "O_BINARY", 0))
            info = os.fstat(fd)
            _require(stat.S_ISREG(info.st_mode) and bool(info.st_ino) and info.st_nlink == 1
                     and (info.st_dev, info.st_ino) == (linfo.st_dev, linfo.st_ino),
                     "Snapshot refuses links, reparse points and special files")
            _require(info.st_size <= limit, "Snapshot file byte budget exceeded")
            chunks, total = [], 0
            while total <= limit:
                chunk = os.read(fd, min(65536, limit + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            raw = b"".join(chunks)
            after = os.fstat(fd)
            _require((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                     == (info.st_dev, info.st_ino, len(raw), info.st_mtime_ns),
                     "Participant changed during read")
        except FileNotFoundError as exc:
            raise LedgerError(20, "Missing participant file") from exc
        except OSError as exc:
            raise LedgerError(20, "Snapshot refuses links, reparse points and special files") from exc
        finally:
            if fd is not None:
                os.close(fd)
        if check_streams:
            try:
                named_after = dw.has_named_data_stream(target)
            except OSError as exc:
                raise LedgerError(30, "無法完整列舉檔案的 Windows 資料流") from exc
            _require(not named_after, "檔案含有非預設的 Windows 資料流（ADS）")
        _require(len(raw) <= limit, "Snapshot file byte budget exceeded")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise LedgerError(20, "Snapshot requires UTF-8 text without secrets, NUL or LFS pointers") from exc
        if ("\0" in text or dw.SECRET_TEXT.search(text)
                or text.lstrip("\ufeff").startswith("version https://git-lfs.github.com/spec/v1")):
            raise LedgerError(20, "Snapshot requires UTF-8 text without secrets, NUL or LFS pointers")
        return raw
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    dfd = None
    fd = None
    try:
        root_info = dw._info(root, True)
        dfd = os.open(root, dir_flags)
        opened_root = os.fstat(dfd)
        _require(stat.S_ISDIR(opened_root.st_mode) and (opened_root.st_dev, opened_root.st_ino)
                 == (root_info.st_dev, root_info.st_ino),
                 "Snapshot refuses links, reparse points and special files")
        for part in parts[:-1]:
            next_dfd = os.open(part, dir_flags, dir_fd=dfd)
            os.close(dfd)
            dfd = next_dfd
            info = os.fstat(dfd)
            _require(stat.S_ISDIR(info.st_mode) and bool(info.st_ino),
                     "Snapshot refuses links, reparse points and special files")
            try:
                os.stat(".git", dir_fd=dfd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                _require(False, "Snapshot cannot cross a nested Git repository")
        fd = os.open(parts[-1], file_flags, dir_fd=dfd)
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and bool(info.st_ino) and info.st_nlink == 1,
                 "Snapshot refuses links, reparse points and special files")
        if expected_mode is not None:
            actual_mode = "100755" if info.st_mode & 0o111 else "100644"
            _require(actual_mode == expected_mode, "File mode changed")
        _require(info.st_size <= limit, "Snapshot file byte budget exceeded")
        chunks, total = [], 0
        while total <= limit:
            chunk = os.read(fd, min(65536, limit + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        raw = b"".join(chunks)
    except FileNotFoundError as exc:
        raise LedgerError(20, "Missing participant file") from exc
    except OSError as exc:
        raise LedgerError(20, "Snapshot refuses links, reparse points and special files") from exc
    finally:
        if fd is not None:
            os.close(fd)
        if dfd is not None:
            os.close(dfd)

    _require(len(raw) <= limit, "Snapshot file byte budget exceeded")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LedgerError(20, "Snapshot requires UTF-8 text without secrets, NUL or LFS pointers") from exc
    if ("\0" in text or dw.SECRET_TEXT.search(text)
            or text.lstrip("\ufeff").startswith("version https://git-lfs.github.com/spec/v1")):
        raise LedgerError(20, "Snapshot requires UTF-8 text without secrets, NUL or LFS pointers")
    return raw


def prepare_pair(repo, storage, *, task_id, controller_files, worker_files, shared=(),
                 worker_runs_root=None, shared_visibility=False):
    """Reserve the task once. An interrupted preparation blocks unsafe retries."""
    _require(type(shared_visibility) is bool, "shared_visibility must be a boolean")
    repo, root = _location(repo, storage, task_id)
    scopes = controller_files, worker_files, shared
    _require(all(isinstance(scope, (list, tuple)) for scope in scopes), "Explicit file lists required")
    controller, worker, shared = map(tuple, scopes)
    _require(controller and worker, "Both participants need a write scope")
    paths = controller + worker + shared
    _require(all(isinstance(p, str) for p in paths), "File paths must be strings")
    _require(len(dw._paths(paths)) == len(paths), "Overlapping participant scopes")
    control = root / "control"
    if worker_runs_root is None:
        worker_control = control
    else:
        worker_control = dw._outside(worker_runs_root)
        _require(_disjoint(worker_control, root) and _disjoint(worker_control, repo),
                 "Worker control storage must be disjoint from pair and source storage")
    baseline = _baseline(repo, paths)
    try:
        root.mkdir(parents=True, mode=0o700)
    except FileExistsError as exc:
        raise LedgerError(20, "Task already reserved. Inspect existing state before continuing") from exc

    controller_reads = list((*shared, *worker)) if shared_visibility else list(shared)
    worker_reads = list((*shared, *controller)) if shared_visibility else list(shared)

    def prepare(role, reads, files, runs_root):
        return dw.prepare_snapshot(
            repo, role + "-" + uuid4().hex, reads,
            [{"path": p, "action": "modify"} for p in files],
            worktree_root=root / "work", runs_root=runs_root,
        )

    pair = Pair(
        task_id,
        prepare("controller", controller_reads, controller, control),
        prepare("worker", worker_reads, worker, worker_control),
        baseline,
        shared_visibility=shared_visibility,
    )
    for binding in (pair.controller, pair.worker):
        dw.check_snapshot(binding)
    _require(_baseline(repo, paths) == baseline, "Source changed during preparation")
    atomic_write(pair.controller.runs_root / "pair.json", pair._receipt())
    return pair


def _read_receipt(control):
    _require(os.path.lexists(control), "No prepared task")
    raw = dw._read(dw._outside(control), "pair.json", 4096, check_streams=True)
    _require(raw is not None, "Incomplete task preparation")
    return raw


def _decode_pair_receipt(raw):
    try:
        saved = json.loads(raw)
    except ValueError as exc:
        raise LedgerError(20, "Malformed task receipt") from exc
    _require(isinstance(saved, dict), "Malformed task receipt")
    allowed = {"version", "task_id", "baseline", "controller", "worker",
               "worker_runs_root", "shared_visibility"}
    required = {"version", "task_id", "baseline", "controller", "worker"}
    _require(required <= saved.keys() <= allowed and saved["version"] == 1
             and valid_id(IDENTIFIER, saved["task_id"]) and valid_id(SHA256, saved["baseline"])
             and saved.get("shared_visibility", False) in (True, False)
             and type(saved.get("shared_visibility", False)) is bool,
             "Malformed task receipt")
    for role in ("controller", "worker"):
        ref = saved[role]
        _require(isinstance(ref, dict) and ref.keys() == {"run_id", "receipt_sha256"}
                 and valid_id(RUN_ID, ref["run_id"]) and valid_id(SHA256, ref["receipt_sha256"]),
                 "Malformed participant reference")
    return saved


def open_pair(repo, storage, *, task_id, receipt_sha256, worker_runs_root=None):
    """Reopen only a previously pinned pair. Never create, launch or overwrite anything."""
    _require(valid_id(SHA256, receipt_sha256), "Expected a trusted receipt digest")
    repo, root = _location(repo, storage, task_id)
    control = root / "control"
    raw = _read_receipt(control)
    _require(dw._hash(raw) == receipt_sha256, "Task receipt changed")
    saved = _decode_pair_receipt(raw)
    _require(saved["task_id"] == task_id, "Task receipt belongs to another task")
    if worker_runs_root is None:
        _require("worker_runs_root" not in saved, "Expected explicit worker control storage")
        worker_control = control
    else:
        worker_control = dw._outside(worker_runs_root)
        _require(_disjoint(worker_control, root) and _disjoint(worker_control, repo),
                 "Worker control storage must be disjoint from pair and source storage")
        _require(saved.get("worker_runs_root") == str(worker_control), "Worker control storage mismatch")

    def restore(role, runs_root):
        ref = saved[role]
        binding = dw.SnapshotBinding(repo, root / "work", runs_root, ref["run_id"], ref["receipt_sha256"])
        _require(binding.run_id.startswith(role + "-"), "Unexpected participant role")
        dw.check_source(binding)
        return binding

    pair = Pair(
        task_id,
        restore("controller", control),
        restore("worker", worker_control),
        saved["baseline"],
        shared_visibility=bool(saved.get("shared_visibility", False)),
    )
    left_receipt = dw._load(pair.controller)[0]
    right_receipt = dw._load(pair.worker)[0]
    all_paths = sorted(set(left_receipt["read_scope"]) | set(left_receipt["write_scope"])
                       | set(right_receipt["read_scope"]) | set(right_receipt["write_scope"]))
    _require(_baseline(repo, all_paths) == saved["baseline"], "Stale common baseline")
    _require(pair._receipt() == raw, "Mismatched task receipt")
    return pair


def _collect(binding, *, require_changes=True):
    receipt, _, base = dw._load(binding)
    limits = dw.SnapshotLimits()
    allowed = receipt["write_scope"]
    _require(all(a == "modify" for a in allowed.values()), "Only modifications are supported")
    current = dw.inventory(binding.workspace, limits, check_streams=True)["files"]
    _require(current.keys() == base["files"].keys(), "Unexpected file addition or deletion")
    changes = []
    for path, entry in current.items():
        if os.name != "nt":
            raw = _read_checked(binding.workspace, path, limits.max_file_bytes, receipt["modes"][path])
            _require(dw._entry(raw) == entry, "Participant changed during collection")
        if entry != base["files"][path]:
            _require(path in allowed, "Read-only input changed")
            changes.append(path)
    if require_changes:
        _require(changes, "Participant has not supplied changes")
    return receipt, current, tuple(sorted(changes))


def _resolve_staging_root(pair, staging_root):
    left, right = pair.controller, pair.worker
    candidate_parent = (left.runs_root.parent / "staging") if staging_root is None else staging_root
    staging = dw._outside(candidate_parent)
    forbidden = (left.repo, left.worktree_root, right.worktree_root, left.runs_root, right.runs_root)
    _require(all(_disjoint(staging, root) for root in forbidden),
             "Staging directory must be separate from source, workspaces and control files")
    staging.mkdir(parents=True, mode=0o700, exist_ok=True)
    return dw._directory(staging)


def _pair_scope_layout(left_receipt, right_receipt, shared_visibility):
    left_writes = set(left_receipt["write_scope"])
    right_writes = set(right_receipt["write_scope"])
    left_reads = set(left_receipt["read_scope"])
    right_reads = set(right_receipt["read_scope"])
    _require(left_writes and right_writes and left_writes.isdisjoint(right_writes),
             "Overlapping or inconsistent scopes")
    if shared_visibility:
        _require(right_writes <= left_reads and left_writes <= right_reads
                 and left_reads.isdisjoint(left_writes) and right_reads.isdisjoint(right_writes)
                 and (left_reads - right_writes) == (right_reads - left_writes),
                 "Overlapping or inconsistent scopes")
        pure_shared = left_reads - right_writes
    else:
        _require(left_reads == right_reads and left_reads.isdisjoint(left_writes | right_writes),
                 "Overlapping or inconsistent scopes")
        pure_shared = left_reads
    return left_writes, right_writes, pure_shared


@contextmanager
def stage_pair(pair, *, staging_root=None):
    """Yield a checked temporary candidate outside control storage. Never write to source."""
    left, right = pair.controller, pair.worker
    _require(left.repo == right.repo and left.worktree_root == right.worktree_root
             and left.run_id.startswith("controller-") and right.run_id.startswith("worker-"),
             "Mismatched participant bindings")
    _require(_read_receipt(left.runs_root) == pair._receipt(), "Participant bindings changed")
    a, b = _collect(left), _collect(right)
    left_writes, right_writes, pure_shared = _pair_scope_layout(a[0], b[0], pair.shared_visibility)
    if pair.shared_visibility:
        expected_keys = pure_shared | left_writes | right_writes
        _require(a[1].keys() == expected_keys and b[1].keys() == expected_keys,
                 "Overlapping or inconsistent scopes")
    else:
        _require(a[1].keys() & b[1].keys() == pure_shared, "Overlapping or inconsistent scopes")
    _require(all(a[1][p] == b[1][p] and a[0]["modes"][p] == b[0]["modes"][p] for p in pure_shared),
             "Shared input differs between participants")

    files = {}
    sources = []
    for path in sorted(pure_shared | left_writes):
        files[path] = a[1][path]
        sources.append((left, a[0], path, a[1][path]))
    for path in sorted(right_writes):
        files[path] = b[1][path]
        sources.append((right, b[0], path, b[1][path]))

    limits = dw.SnapshotLimits()
    _require(sum(f["bytes"] for f in files.values()) <= limits.max_bytes, "Candidate too large")
    _require(_baseline(left.repo, sorted(files)) == pair.baseline, "Stale common baseline")
    staging = _resolve_staging_root(pair, staging_root)
    with TemporaryDirectory(dir=staging, prefix="candidate-") as folder:
        target = Path(folder)
        expected_modes = {}
        for binding, receipt, path, entry in sources:
            mode = receipt["modes"][path]
            raw = _read_checked(binding.workspace, path, limits.max_file_bytes, mode, check_streams=True)
            _require(dw._entry(raw) == entry, "Participant changed during staging")
            dest = target / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("xb") as stream:
                stream.write(raw)
            if os.name != "nt":
                dest.chmod(0o755 if mode == "100755" else 0o644)
            expected_modes[path] = mode
        result = dw.inventory(target, limits, check_streams=True)
        _require(result["files"] == files, "Candidate differs from checked inputs")
        if os.name != "nt":
            for path, mode in expected_modes.items():
                raw = _read_checked(target, path, limits.max_file_bytes, mode)
                _require(dw._entry(raw) == files[path], "Candidate mode or bytes changed during staging")
        for binding, expected in ((left, a), (right, b)):
            dw.check_source(binding)
            _require(_collect(binding) == expected, "Participant changed during staging")
        yield Candidate(target, a[2], b[2], dw._digest(result))


def _verify_sealed_worker(pair, worker_sealed):
    """Verify a pinned delivery matches the worker snapshot and return (receipt, files, changes)."""
    right_receipt, _, right_base = dw._load(pair.worker, allow_missing=True)
    _require(all(a == "modify" for a in right_receipt["write_scope"].values()),
             "Only modifications are supported")
    delivery_receipt = artifact.verify_delivery(worker_sealed)
    _require(delivery_receipt["run_id"] == pair.worker.run_id
             and delivery_receipt["snapshot_receipt_sha256"] == pair.worker.receipt_sha256
             and delivery_receipt["base_manifest_sha256"] == right_receipt["base_manifest_sha256"]
             and delivery_receipt["base_modes"] == right_receipt["modes"],
             "Worker sealed delivery does not match bound snapshot")
    candidate_manifest = json.loads(
        dw._read(worker_sealed.path, "candidate.manifest.json", 32 * artifact.MIB, check_streams=True)
    )
    current = candidate_manifest["files"]
    _require(current.keys() == right_base["files"].keys(), "Unexpected file addition or deletion")
    allowed = right_receipt["write_scope"]
    changes = []
    for path, entry in current.items():
        if os.name != "nt":
            _require(delivery_receipt["candidate_modes"].get(path) == right_receipt["modes"][path],
                     "Worker sealed delivery changed file mode")
        if entry != right_base["files"][path]:
            _require(path in allowed, "Read-only input changed")
            changes.append(path)
    _require(changes, "Worker sealed delivery has no file changes")
    return right_receipt, current, tuple(sorted(changes)), delivery_receipt


@contextmanager
def _stage_pair_from_sealed_worker(pair, worker_sealed, *, staging_root=None):
    """Stage controller workspace + verified sealed Worker candidate (never mutable worker workspace)."""
    left, right = pair.controller, pair.worker
    _require(left.repo == right.repo and left.worktree_root == right.worktree_root
             and left.run_id.startswith("controller-") and right.run_id.startswith("worker-"),
             "Mismatched participant bindings")
    _require(_read_receipt(left.runs_root) == pair._receipt(), "Participant bindings changed")
    a = _collect(left)
    b_receipt, b_files, b_changes, delivery_receipt = _verify_sealed_worker(pair, worker_sealed)
    left_writes, right_writes, pure_shared = _pair_scope_layout(a[0], b_receipt, pair.shared_visibility)
    if pair.shared_visibility:
        expected_keys = pure_shared | left_writes | right_writes
        _require(a[1].keys() == expected_keys and b_files.keys() == expected_keys,
                 "Overlapping or inconsistent scopes")
    else:
        _require(a[1].keys() & b_files.keys() == pure_shared, "Overlapping or inconsistent scopes")
    _require(all(a[1][p] == b_files[p] and a[0]["modes"][p] == delivery_receipt["candidate_modes"][p]
                 for p in pure_shared),
             "Shared input differs between participants")

    files = {}
    sources = []
    for path in sorted(pure_shared | left_writes):
        files[path] = a[1][path]
        sources.append((left.workspace, a[0]["modes"][path], path, a[1][path]))
    sealed_candidate = worker_sealed.path / "candidate"
    for path in sorted(right_writes):
        files[path] = b_files[path]
        sources.append((sealed_candidate, delivery_receipt["candidate_modes"][path], path, b_files[path]))

    limits = dw.SnapshotLimits()
    _require(sum(f["bytes"] for f in files.values()) <= limits.max_bytes, "Candidate too large")
    _require(_baseline(left.repo, sorted(files)) == pair.baseline, "Stale common baseline")
    staging = _resolve_staging_root(pair, staging_root)
    with TemporaryDirectory(dir=staging, prefix="candidate-") as folder:
        target = Path(folder)
        expected_modes = {}
        for source_root, mode, path, entry in sources:
            raw = _read_checked(source_root, path, limits.max_file_bytes, mode, check_streams=True)
            _require(dw._entry(raw) == entry, "Participant changed during staging")
            dest = target / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("xb") as stream:
                stream.write(raw)
            if os.name != "nt":
                dest.chmod(0o755 if mode == "100755" else 0o644)
            expected_modes[path] = mode
        result = dw.inventory(target, limits, check_streams=True)
        _require(result["files"] == files, "Candidate differs from checked inputs")
        if os.name != "nt":
            for path, mode in expected_modes.items():
                raw = _read_checked(target, path, limits.max_file_bytes, mode)
                _require(dw._entry(raw) == files[path], "Candidate mode or bytes changed during staging")
        dw.check_source(left)
        dw.check_source(right)
        _require(_collect(left) == a, "Controller changed during staging")
        _require(_verify_sealed_worker(pair, worker_sealed)[:3] == (b_receipt, b_files, b_changes),
                 "Worker sealed delivery changed during staging")
        yield Candidate(target, a[2], b_changes, dw._digest(result))


def _snapshot_dict(binding):
    return {k: str(v) if isinstance(v, Path) else v for k, v in asdict(binding).items()}


def _check_worker_profile(adapter, scope):
    version = scope.get("cli_version")
    _require((adapter == "fake" and scope.get("profile") == _JOINT_PROFILE and "cli_version" not in scope)
             or (adapter in WRITE_PROFILES and scope.get("profile") == WRITE_PROFILES[adapter]
                 and isinstance(version, str) and parse_cli_version(version) == version),
             "Joint Worker adapter, profile and CLI version do not match", code=10)


def propose_joint_task(manager, pair, *, task, model="offline-double", effort="low",
                       timeout_seconds=60, ttl_minutes=60, card_id=None, adapter="fake",
                       acceptance_plan=(), integration_plan=None, cli_version=None, imports=None, notices=(),
                       integration=None):
    """Persist a joint task proposal in GrantLedger. Does not approve or dispatch anything."""
    profile = {"profile": WRITE_PROFILES.get(adapter, _JOINT_PROFILE)}
    if cli_version is not None:
        profile["cli_version"] = cli_version
    _check_worker_profile(adapter, profile)
    _require(isinstance(pair, Pair), "A prepared Pair is required")
    _require(pair.worker.runs_root == manager.root,
             "Worker snapshot control directory must match the Run Manager root")
    check_write_task(task, _MAX_TASK_BYTES)
    _require(_read_receipt(pair.controller.runs_root) == pair._receipt(), "Participant bindings changed")
    dw.check_source(pair.controller)
    worker_receipt = dw.check_snapshot(pair.worker)
    controller_receipt = dw._load(pair.controller)[0]
    _require(all(a == "modify" for a in controller_receipt["write_scope"].values())
             and all(a == "modify" for a in worker_receipt["write_scope"].values()),
             "Only modifications are supported")
    left_writes, right_writes, pure_shared = _pair_scope_layout(
        controller_receipt, worker_receipt, pair.shared_visibility,
    )
    controller_files = tuple(sorted(left_writes))
    worker_files = tuple(sorted(right_writes))
    shared = tuple(sorted(pure_shared))
    all_paths = sorted((*controller_files, *worker_files, *shared))
    _require(len(dw._paths(all_paths)) == len(all_paths), "Overlapping participant scopes")
    _require(_baseline(pair.controller.repo, all_paths) == pair.baseline, "Stale common baseline")
    _require(manager.ledger.get_run(pair.worker.run_id) is None,
             "Worker run already exists; inspect existing state instead of proposing again")

    _require(isinstance(acceptance_plan, (list, tuple))
             and all(isinstance(item, dict) for item in acceptance_plan),
             "acceptance_plan must be a sequence of test specifications", code=2)
    limits = asdict(DeliveryLimits())
    policy = {"kind": "diff", "core_version": "directory-v1", "limits": limits, "modules": [], "module_roots": []}
    delivery_scope = {
        "workspace_format": "directory-v1",
        "snapshot": _snapshot_dict(pair.worker),
        "read_scope": list(worker_receipt["read_scope"]),
        "write_scope": dict(worker_receipt["write_scope"]),
        **profile,
        "policy": policy,
        "limits": limits,
        "acceptance_plan": list(acceptance_plan),
        "joint_task": {
            "version": 1,
            "task_id": pair.task_id,
            "task": task.decode("utf-8"),
            "baseline": pair.baseline,
            "pair_receipt_sha256": pair.receipt_sha256,
            "shared_visibility": pair.shared_visibility,
            "shared": list(shared),
            "controller": {
                "run_id": pair.controller.run_id,
                "receipt_sha256": pair.controller.receipt_sha256,
                "write_scope": list(controller_files),
            },
            "worker": {
                "run_id": pair.worker.run_id,
                "receipt_sha256": pair.worker.receipt_sha256,
                "write_scope": list(worker_files),
            },
        },
    }
    if notices:
        # Frozen with the card, so every later view and approval shows the author the same words.
        delivery_scope["joint_task"]["notices"] = list(notices)
    if imports:
        delivery_scope["joint_task"]["imports"] = imports
    if integration_plan is not None:
        _require(isinstance(integration_plan, (list, tuple)) and integration_plan
                 and all(isinstance(item, dict) for item in integration_plan),
                 "integration_plan must be a non-empty sequence of test specifications", code=2)
        # Frozen at approval: the integrated candidate is accepted only against this plan.
        delivery_scope["joint_task"]["integration_acceptance_plan"] = list(integration_plan)
        if integration is not None:
            delivery_scope["joint_task"]["integration"] = integration
    task_hash = sha256(task).hexdigest()
    cid = f"joint-{uuid4().hex[:16]}" if card_id is None else card_id
    card_sha = manager.ledger.create_card(
        cid,
        repo_root=str(pair.controller.repo),
        task_key=pair.task_id,
        trigger_ids=["T5"],
        prepare_mode="explicit",
        allowed_templates=[DELEGATE_TEMPLATE],
        allowed_targets=[{"adapter": adapter, "model": model, "effort_max": effort}],
        max_dispatches=1,
        ttl_minutes=ttl_minutes,
        timeout_seconds=timeout_seconds,
        workspace_path=str(pair.worker.workspace),
        task_sha256=task_hash,
        delivery_scope=delivery_scope,
        proposal_task=task if adapter == "codex-exec" else None,
    )
    return JointProposal(
        card_id=cid,
        card_sha256=card_sha,
        task_id=pair.task_id,
        controller_run_id=pair.controller.run_id,
        worker_run_id=pair.worker.run_id,
        pair_receipt_sha256=pair.receipt_sha256,
        baseline=pair.baseline,
        task_sha256=task_hash,
    )


def joint_fields(scope):
    """Validate the participant layout independently of card storage."""
    joint, snapshot = scope["joint_task"], scope["snapshot"]
    task_id = joint.get("task_id")
    baseline = joint.get("baseline")
    pair_receipt = joint.get("pair_receipt_sha256")
    shared_visibility = joint.get("shared_visibility", False)
    shared = joint.get("shared")
    ctrl = joint.get("controller")
    wrk = joint.get("worker")
    _require(valid_id(IDENTIFIER, task_id)
             and valid_id(SHA256, baseline) and valid_id(SHA256, pair_receipt)
             and type(shared_visibility) is bool
             and isinstance(shared, list) and all(isinstance(p, str) for p in shared)
             and isinstance(ctrl, dict) and isinstance(wrk, dict),
             "Malformed joint task metadata", code=10)
    for role, item in (("controller", ctrl), ("worker", wrk)):
        _require(item.keys() == {"run_id", "receipt_sha256", "write_scope"}
                 and valid_id(RUN_ID, item["run_id"]) and item["run_id"].startswith(role + "-")
                 and valid_id(SHA256, item["receipt_sha256"])
                 and isinstance(item["write_scope"], list) and bool(item["write_scope"])
                 and all(isinstance(p, str) for p in item["write_scope"]),
                 "Malformed joint participant metadata", code=10)
    all_paths = [*ctrl["write_scope"], *wrk["write_scope"], *shared]
    _require(len(dw._paths(all_paths)) == len(all_paths), "Overlapping participant scopes", code=10)
    expected_worker_reads = sorted((*shared, *ctrl["write_scope"])) if shared_visibility else sorted(shared)
    _require(snapshot.get("run_id") == wrk["run_id"]
             and snapshot.get("receipt_sha256") == wrk["receipt_sha256"]
             and sorted(scope.get("read_scope", [])) == expected_worker_reads
             and scope.get("write_scope") == {p: "modify" for p in wrk["write_scope"]},
             "Joint metadata does not match bound worker snapshot", code=10)
    worker_workspace = Path(snapshot["worktree_root"]) / wrk["run_id"]
    return task_id, baseline, pair_receipt, shared_visibility, shared, ctrl, wrk, worker_workspace


def load_joint_record(ledger, *, card_id=None, grant_id=None):
    """Read-only load of a trusted joint task binding from SQLite GrantLedger."""
    _require(card_id is not None or grant_id is not None, "Either card_id or grant_id is required", code=2)
    with closing(connect_read_only(ledger.database)) as db:
        grant = None
        if grant_id is not None:
            grant = db.execute("SELECT * FROM grants WHERE grant_id = ?", (grant_id,)).fetchone()
            _require(grant is not None, "Joint grant does not exist", code=10)
            if card_id is not None:
                _require(grant["card_id"] == card_id, "Grant does not belong to this card", code=10)
            card_id = grant["card_id"]
        card = db.execute("SELECT * FROM cards WHERE card_id = ?", (card_id,)).fetchone()
        _require(card is not None, "Joint card does not exist", code=2)
        if grant is None:
            grants = db.execute("SELECT * FROM grants WHERE card_id = ?", (card_id,)).fetchall()
            _require(len(grants) <= 1, "Multiple grants for one joint card", code=10)
            grant = grants[0] if grants else None

    _require(ledger_digest(card["content_json"]) == card["content_sha256"],
             "Stored card digest does not match card content", code=10)
    try:
        content = json.loads(card["content_json"])
        if grant is not None:
            _require(card["status"] == "APPROVED" and grant["dispatch_scope_json"] is not None,
                     "Grant scope no longer matches its approved card", code=10)
            saved_scope = json.loads(grant["dispatch_scope_json"])
            _require(saved_scope == bound_scope(content, card["content_sha256"])
                     and grant["repo_root"] == content["repo_root"]
                     and grant["max_dispatches"] == content["max_dispatches"] == 1
                     and json.loads(grant["allowed_templates"]) == content["allowed_templates"]
                     and json.loads(grant["allowed_targets"]) == content["allowed_targets"],
                     "Grant scope no longer matches its approved card", code=10)
        scope = content["delivery_scope"]
        joint = scope["joint_task"]
        snapshot = scope["snapshot"]
        target = content["allowed_targets"][0]
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise LedgerError(10, "Card is not a valid joint collaboration record") from exc

    _require(isinstance(scope, dict) and scope.get("workspace_format") == "directory-v1"
             and isinstance(target, dict) and content["allowed_targets"] == [target]
             and isinstance(joint, dict) and joint.get("version") == 1
             and isinstance(snapshot, dict),
             "Card is not a valid joint collaboration record", code=10)
    _check_worker_profile(target.get("adapter"), scope)
    task_id, baseline, pair_receipt, shared_visibility, shared, ctrl, wrk, worker_workspace = joint_fields(scope)
    _require(task_id == content.get("task_key") and path_identity(snapshot.get("repo")) == content["repo_root"],
             "Joint task or repo mismatch", code=10)
    _require(path_identity(worker_workspace) == content["workspace_path"],
             "Worker workspace does not match approved scope", code=10)

    return JointRecord(
        card_id=card["card_id"],
        card_sha256=card["content_sha256"],
        card_status=card["status"],
        grant_id=grant["grant_id"] if grant is not None else None,
        grant_status=grant["status"] if grant is not None else None,
        grant_expires_at=grant["expires_at"] if grant is not None else None,
        grant_used_dispatches=grant["used_dispatches"] if grant is not None else 0,
        grant_max_dispatches=grant["max_dispatches"] if grant is not None else content["max_dispatches"],
        repo=Path(snapshot["repo"]).resolve(),
        task_id=task_id,
        baseline=baseline,
        pair_receipt_sha256=pair_receipt,
        shared_visibility=shared_visibility,
        controller_run_id=ctrl["run_id"],
        controller_receipt_sha256=ctrl["receipt_sha256"],
        controller_files=tuple(sorted(ctrl["write_scope"])),
        worker_run_id=wrk["run_id"],
        worker_receipt_sha256=wrk["receipt_sha256"],
        worker_files=tuple(sorted(wrk["write_scope"])),
        shared=tuple(sorted(shared)),
        adapter=target["adapter"],
        model=target["model"],
        effort=target["effort_max"],
        cli_version=scope.get("cli_version"),
        timeout_seconds=content["timeout_seconds"],
        task_sha256=content["task_sha256"],
        worker_runs_root=Path(snapshot["runs_root"]).resolve(),
        worker_workspace=worker_workspace.resolve(),
    )


def open_joint_pair(manager, storage, *, card_id=None, grant_id=None):
    """Reopen a Ledger-pinned Pair and cross-check every bound identifier and scope."""
    record = load_joint_record(manager.ledger, card_id=card_id, grant_id=grant_id)
    _require(record.worker_runs_root == manager.root,
             "Worker control directory does not match this Run Manager", code=10)
    pair = open_pair(
        record.repo, storage,
        task_id=record.task_id,
        receipt_sha256=record.pair_receipt_sha256,
        worker_runs_root=record.worker_runs_root,
    )
    _require(pair.baseline == record.baseline
             and pair.shared_visibility == record.shared_visibility
             and pair.controller.run_id == record.controller_run_id
             and pair.controller.receipt_sha256 == record.controller_receipt_sha256
             and pair.worker.run_id == record.worker_run_id
             and pair.worker.receipt_sha256 == record.worker_receipt_sha256
             and pair.worker.workspace == record.worker_workspace,
             "Reopened pair does not match trusted Ledger record")
    ctrl_receipt = dw._load(pair.controller)[0]
    wrk_receipt = dw._load(pair.worker)[0]
    left_writes, right_writes, pure_shared = _pair_scope_layout(
        ctrl_receipt, wrk_receipt, record.shared_visibility,
    )
    _require(tuple(sorted(pure_shared)) == record.shared
             and tuple(sorted(left_writes)) == record.controller_files
             and tuple(sorted(right_writes)) == record.worker_files,
             "Reopened pair scopes do not match trusted Ledger record")
    return record, pair


def _inspect_workspace(binding):
    try:
        _, _, changes = _collect(binding, require_changes=False)
    except LedgerError as exc:
        return "invalid", (), str(exc)
    return ("ready" if changes else "pending"), changes, None


def _read_run_and_delivery(manager, run_id):
    """Read Run status and Delivery projection from a single read-only SQLite snapshot."""
    with closing(connect_read_only(manager.database)) as db:
        db.execute("BEGIN")
        run = db.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if run is None:
            return None, None
        status = manager._summary(db, run)
        row = db.execute("SELECT * FROM deliveries WHERE run_id = ?", (run_id,)).fetchone()
        delivery = None
        if row is not None:
            delivery = dict(row) | _project_delivery(_delivery_events(db, row["delivery_id"]))
    return status, delivery


def _read_worker_result(manager, worker_run, *, worker_sealed=None, delivery_receipt=None, has_delivery=False):
    if has_delivery and (worker_sealed is None or delivery_receipt is None):
        return None, "Worker sealed delivery is not verified"
    if worker_sealed is None and worker_run["completion_evidence"] != "verified":
        return None, "Worker completion evidence is missing or invalid"
    if worker_run.get("exit_code") not in (None, 0):
        return None, "Worker exited with nonzero status"
    run_dir = manager._directory(worker_run["run_id"])
    evidence_dir = worker_sealed.path / "evidence" if worker_sealed is not None else run_dir
    if worker_sealed is not None and (
        delivery_receipt.get("run_id") != worker_run["run_id"]
        or delivery_receipt.get("task_sha256") != worker_run["task_sha256"]
    ):
        return None, "Worker sealed delivery receipt does not match bound run"
    try:
        raw = dw._read(evidence_dir, "result.json", 2 * 1024 * 1024, check_streams=True)
    except (LedgerError, OSError) as exc:
        return None, f"Worker result artifact cannot be read safely: {exc}"
    if raw is None:
        return None, "Worker result artifact cannot be read"
    result_hash = sha256(raw).hexdigest()
    if worker_sealed is not None and result_hash != delivery_receipt.get("result_sha256"):
        return None, "Worker sealed result digest does not match delivery receipt"
    document = _result_document(raw, worker_run, manager.max_summary_chars)
    if document is None:
        return None, "Worker result does not match schema"
    if document["status"] not in (DELIVERABLE if worker_run.get("template") == DELEGATE_TEMPLATE else ("completed",)):
        return None, f"Worker reported non-completed status: {document['status']}"
    payload = document["template_payload"]
    if payload.get("commands_run") != [] or not isinstance(payload.get("changed_files"), list):
        return None, "Worker result violates restricted edit contract"
    if worker_run.get("template") == DELEGATE_TEMPLATE:
        try:
            invocation_raw = dw._read(evidence_dir, "invocation.json", 2 * 1024 * 1024, check_streams=True)
            capture_raw = dw._read(evidence_dir, "capture.json", 2 * 1024 * 1024, check_streams=True)
            receipt_raw = dw._read(evidence_dir, "process.receipt.json", 2 * 1024 * 1024, check_streams=True)
            done_raw = dw._read(evidence_dir, "DONE", 2 * 1024 * 1024, check_streams=True)
            if None in (invocation_raw, capture_raw, receipt_raw, done_raw):
                return None, "Worker delegate execution evidence is missing"
            invocation = json.loads(invocation_raw)
            capture = json.loads(capture_raw)
            process_receipt = json.loads(receipt_raw)
            done = json.loads(done_raw)
        except (LedgerError, OSError, ValueError):
            return None, "Worker delegate execution evidence is unreadable or malformed"
        invocation_hash = sha256(invocation_raw).hexdigest()
        capture_hash = sha256(capture_raw).hexdigest()
        process_hash = sha256(receipt_raw).hexdigest()
        done_hash = sha256(done_raw).hexdigest()
        if worker_sealed is not None and (
            invocation_hash != delivery_receipt.get("invocation_sha256")
            or capture_hash != delivery_receipt.get("capture_sha256")
            or process_hash != delivery_receipt.get("process_sha256")
            or done_hash != delivery_receipt.get("done_sha256")
        ):
            return None, "Worker sealed execution evidence does not match delivery receipt"
        cwd_ok = False
        if isinstance(invocation, dict) and isinstance(invocation.get("cwd"), str) and invocation["cwd"].strip():
            try:
                cwd_ok = path_identity(invocation["cwd"]) == worker_run["workspace_path"]
            except (OSError, TypeError, ValueError):
                cwd_ok = False
        invocation_ok = (
            isinstance(invocation, dict)
            and invocation.get("run_id") == worker_run["run_id"]
            and invocation.get("task_sha256") == worker_run["task_sha256"]
            and cwd_ok
        )
        capture_ok = (
            isinstance(capture, dict)
            and capture.get("run_id") == worker_run["run_id"]
            and capture.get("task_sha256") == worker_run["task_sha256"]
            and capture.get("result_sha256") == result_hash
            and capture.get("invocation_sha256") == invocation_hash
            and capture.get("exit_code") == 0
            and capture.get("termination") == "exited"
            and capture.get("capture_complete") is True
            and capture.get("timed_out") is False
            and capture.get("partial") is False
            and capture.get("truncated") is False
            and capture.get("command_violation") is False
        )
        receipt_ok = (
            isinstance(process_receipt, dict)
            and process_receipt.get("run_id") == worker_run["run_id"]
            and process_receipt.get("task_sha256") == worker_run["task_sha256"]
            and process_receipt.get("invocation_sha256") == invocation_hash
            and process_receipt.get("tree_empty") is True
            and process_receipt.get("capture_complete") is True
            and process_receipt.get("capture_sha256") == capture_hash
        )
        require_done_chain = (
            worker_sealed is not None
            or worker_run["adapter"] != "fake"
            or worker_run.get("state_reason") != "verified_done"
            or (isinstance(done, dict) and ("capture_sha256" in done or "invocation_sha256" in done))
            or (isinstance(invocation, dict) and (
                "workspace_format" in invocation or "authorization_sha256" in invocation
            ))
        )
        done_ok = (
            isinstance(done, dict)
            and done.get("run_id") == worker_run["run_id"]
            and done.get("result_sha256") == result_hash
            and (
                not require_done_chain
                or (
                    done.get("capture_sha256") == capture_hash
                    and done.get("invocation_sha256") == invocation_hash
                )
            )
        )
        if not (invocation_ok and capture_ok and receipt_ok and done_ok):
            return None, "Worker delegate execution evidence is incomplete or invalid"
        # A denied access can still yield a valid delegate delivery. Joint staging is stricter.
        if worker_run["adapter"] in WRITE_PROFILES and capture.get("boundary_attempts") != 0:
            return None, "Worker attempted access outside the approved workspace or lacks boundary evidence"
        if worker_sealed is not None:
            if worker_run["completion_evidence"] != "verified":
                return None, "Worker unsealed execution evidence differs from sealed delivery"
            expected_unsealed = (
                ("invocation.json", "invocation_sha256"),
                ("capture.json", "capture_sha256"),
                ("result.json", "result_sha256"),
                ("DONE", "done_sha256"),
                ("process.receipt.json", "process_sha256"),
            )
            try:
                for name, field in expected_unsealed:
                    unsealed_raw = dw._read(run_dir, name, 2 * 1024 * 1024, check_streams=True)
                    if unsealed_raw is None or sha256(unsealed_raw).hexdigest() != delivery_receipt.get(field):
                        return None, "Worker unsealed execution evidence differs from sealed delivery"
            except (LedgerError, OSError):
                return None, "Worker unsealed execution evidence differs from sealed delivery"
    elif worker_sealed is not None and worker_run["completion_evidence"] != "verified":
        return None, "Worker completion evidence is missing or invalid"
    try:
        declared = tuple(dw._paths(payload["changed_files"]))
    except LedgerError as exc:
        return None, str(exc)
    return declared, None


def assess_joint_task(observation):
    """Pure progress and handoff assessment from observed Ledger and workspace evidence."""
    record = observation["record"]
    now = observation["now"]
    pair_ok = observation["pair_ok"]
    baseline_state = observation["baseline_state"]
    controller_state = observation["controller_state"]
    controller_changes = observation["controller_changes"]
    worker_ws_state = observation["worker_ws_state"]
    worker_changes = observation["worker_changes"]
    worker_run = observation["worker_run"]
    worker_delivery = observation.get("worker_delivery")
    worker_delivery_error = observation.get("worker_delivery_error")
    declared_changes = observation["declared_changes"]
    result_error = observation["result_error"]
    reasons = list(observation["reasons"])

    grant_exists = record.grant_id is not None and record.card_status == "APPROVED"
    grant_expired = (
        grant_exists and (record.grant_status in ("CLOSED", "EXPIRED") or record.grant_expires_at <= now)
    )
    grant_superseded = grant_exists and record.grant_status == "SUPERSEDED"
    authorized = grant_exists and not grant_expired and not grant_superseded

    if worker_run is None:
        worker_state = "not_started"
    else:
        run_state = worker_run["state"]
        acceptance = worker_run.get("acceptance_status")
        proc_status = (worker_run.get("process_evidence") or {}).get("status")
        if run_state in ("RESERVED", "PREPARED"):
            worker_state = "incomplete_launch"
            reasons.append(f"Worker run stopped before launch ({run_state})")
        elif run_state in ("LAUNCHING", "RUNNING"):
            if proc_status == "alive":
                worker_state = "running"
            elif worker_run.get("completion_evidence") == "verified":
                worker_state = "recoverable_result"
                reasons.append("Worker process ended with verified completion; reconcile before continuing")
            else:
                worker_state = "uncertain"
                reasons.append(f"Worker process status is {proc_status or 'unknown'}; inspect before acting")
        elif run_state in ("SUBMISSION_UNKNOWN", "TIMED_OUT"):
            worker_state = "uncertain"
            reasons.append(f"Worker run requires inspection ({run_state})")
        elif run_state in ("FAILED", "FAILED_PRE_SUBMIT", "CANCELLED", "ABANDONED"):
            worker_state = "failed"
            reasons.append(f"Worker run ended without deliverable result ({run_state})")
            if worker_run.get("failure"):
                reasons.append(f"{failure_text(worker_run['failure'])}。請看 {worker_run['failure']['next_step']}")
        elif run_state in ("COLLECTING", "DELIVERED", "SUCCEEDED"):
            if acceptance in ("REJECTED", "DISCARDED"):
                worker_state = "rejected"
                reasons.append(f"Worker delivery was {acceptance.lower()}")
            elif acceptance == "MERGED":
                worker_state = "merged"
                reasons.append("Worker delivery has already been merged")
            elif worker_delivery is not None and worker_delivery.get("validity") != "valid":
                worker_state = "invalid_delivery"
                reasons.append(f"Worker delivery is {worker_delivery.get('validity') or 'invalid'}")
            elif worker_delivery is not None and worker_delivery.get("accepted") == "rejected":
                worker_state = "rejected"
                reasons.append("Worker delivery was rejected")
            elif worker_delivery is not None and worker_delivery.get("gate") == "blocked":
                worker_state = "gate_blocked"
                reasons.append("Worker delivery was blocked by the security gate")
            elif worker_delivery is not None and worker_delivery.get("gate") != "ready":
                worker_state = "gate_pending"
                reasons.append("Worker delivery gate check is still pending")
            elif worker_delivery_error is not None:
                worker_state = "invalid_delivery"
                reasons.append(worker_delivery_error)
            elif result_error is not None:
                worker_state = "invalid_result"
                reasons.append(result_error)
            elif worker_ws_state == "invalid":
                worker_state = "invalid_workspace"
            elif worker_ws_state == "unavailable":
                # The project changed before this result was sealed. That says nothing about the Worker.
                worker_state = "unverified"
                reasons.append("Worker result cannot be checked until the project matches the card")
            elif worker_ws_state == "pending":
                worker_state = "completed_no_changes"
                reasons.append("Worker completed without supplying file changes")
            elif declared_changes != worker_changes:
                worker_state = "invalid_result"
                reasons.append("Worker result changed_files contradicts workspace changes")
            else:
                worker_state = "ready"
        else:
            worker_state = "uncertain"
            reasons.append(f"Unrecognized worker run state: {run_state}")

    if not pair_ok or baseline_state != "fresh":
        action = "observe_running" if worker_state == "running" else "stop_and_inspect"
        return JointStatus(
            task_id=record.task_id, card_id=record.card_id, grant_id=record.grant_id,
            action=action, authorized=authorized, can_dispatch=False, can_stage=False,
            baseline_state=baseline_state, controller_state=controller_state, worker_state=worker_state,
            controller_changes=controller_changes, worker_changes=worker_changes,
            worker_run=worker_run, reasons=tuple(dict.fromkeys(reasons)),
        )

    if worker_state == "running":
        action = "observe_running"
    elif worker_state in ("incomplete_launch", "recoverable_result", "uncertain",
                          "completed_no_changes", "invalid_result", "invalid_workspace",
                          "invalid_delivery", "gate_pending"):
        action = "stop_and_inspect"
    elif worker_state in ("failed", "rejected", "merged", "gate_blocked"):
        action = "blocked"
    elif worker_state == "not_started":
        if record.card_status == "REJECTED":
            action = "blocked"
            reasons.append("Joint task proposal was rejected")
        elif not grant_exists:
            action = "await_approval"
            reasons.append("Awaiting explicit user approval")
        elif grant_expired:
            action = "blocked"
            reasons.append("Grant has expired or closed")
        elif grant_superseded:
            action = "blocked"
            reasons.append("Grant has been superseded")
        elif record.grant_used_dispatches >= record.grant_max_dispatches:
            action = "blocked"
            reasons.append("Grant has no remaining dispatches")
        elif worker_ws_state != "pending":
            action = "stop_and_inspect"
            reasons.append("Worker workspace already differs from baseline before launch")
        else:
            action = "ready_to_dispatch"
    else:
        if not authorized:
            action = "blocked"
            if grant_expired:
                reasons.append("Grant has expired or closed")
            elif grant_superseded:
                reasons.append("Grant has been superseded")
            else:
                reasons.append("An approved grant is required")
        elif controller_state == "invalid":
            action = "stop_and_inspect"
        elif controller_state == "pending":
            action = "wait_for_controller"
            reasons.append("Waiting for controller edits")
        else:
            action = "ready_to_stage"

    return JointStatus(
        task_id=record.task_id,
        card_id=record.card_id,
        grant_id=record.grant_id,
        action=action,
        authorized=authorized,
        can_dispatch=(action == "ready_to_dispatch"),
        can_stage=(action == "ready_to_stage"),
        baseline_state=baseline_state,
        controller_state=controller_state,
        worker_state=worker_state,
        controller_changes=controller_changes,
        worker_changes=worker_changes,
        worker_run=worker_run,
        reasons=tuple(dict.fromkeys(reasons)),
    )


def inspect_joint_task(manager, storage, *, card_id=None, grant_id=None):
    """Pure read-only inspection of a Ledger-backed joint task. Never launches or writes."""
    record = load_joint_record(manager.ledger, card_id=card_id, grant_id=grant_id)
    now = timestamp(manager.ledger.clock())
    reasons = []

    worker_run, worker_delivery = _read_run_and_delivery(manager, record.worker_run_id)
    if worker_run is not None and record.grant_id is not None and worker_run["grant_id"] != record.grant_id:
        reasons.append("Worker run belongs to a different grant")

    pair = None
    pair_ok = False
    baseline_state = "fresh"
    try:
        _, pair = open_joint_pair(manager, storage, card_id=record.card_id, grant_id=record.grant_id)
        pair_ok = True
    except LedgerError as exc:
        message = str(exc)
        baseline_state = "stale" if "stale" in message.lower() else "invalid"
        reasons.append(message)

    controller_state, controller_changes = "unavailable", ()
    worker_ws_state, worker_changes = "unavailable", ()
    worker_delivery_error = None
    sealed_worker = None
    sealed_receipt = None
    if pair is not None:
        controller_state, controller_changes, ctrl_err = _inspect_workspace(pair.controller)
        if ctrl_err:
            reasons.append(f"Controller workspace: {ctrl_err}")
        if worker_delivery is not None:
            if (worker_delivery["validity"] == "valid" and worker_delivery["gate"] == "ready"
                    and worker_delivery["accepted"] != "rejected"):
                candidate_sealed = SealedDelivery(
                    worker_delivery["run_id"],
                    manager.root / worker_delivery["run_id"] / "delivery" / worker_delivery["run_id"],
                    worker_delivery["receipt_sha256"],
                )
                try:
                    _, _, worker_changes, sealed_receipt = _verify_sealed_worker(pair, candidate_sealed)
                    sealed_worker = candidate_sealed
                    worker_ws_state = "ready"
                except (LedgerError, OSError, ValueError) as exc:
                    worker_ws_state = "invalid"
                    worker_delivery_error = f"Worker sealed delivery verification failed: {exc}"
        else:
            worker_ws_state, worker_changes, wrk_err = _inspect_workspace(pair.worker)
            if wrk_err:
                reasons.append(f"Worker workspace: {wrk_err}")
    elif (worker_delivery is not None and worker_delivery["validity"] == "valid"
          and worker_delivery["gate"] == "ready" and worker_delivery["accepted"] != "rejected"):
        candidate_sealed = SealedDelivery(
            worker_delivery["run_id"],
            manager.root / worker_delivery["run_id"] / "delivery" / worker_delivery["run_id"],
            worker_delivery["receipt_sha256"],
        )
        try:
            sealed_receipt = artifact.verify_delivery(candidate_sealed)
            sealed_worker = candidate_sealed
            worker_changes = tuple(sorted(change["path"] for change in sealed_receipt["changes"]))
            worker_ws_state = "ready"
        except (LedgerError, OSError, ValueError) as exc:
            worker_delivery_error = f"Worker sealed delivery verification failed: {exc}"

    declared_changes, result_error = None, None
    if worker_run is not None and worker_run["state"] in ("COLLECTING", "DELIVERED", "SUCCEEDED"):
        if record.grant_id is None or worker_run["grant_id"] != record.grant_id:
            result_error = "Worker run grant does not match joint grant"
        elif worker_run["task_sha256"] != record.task_sha256:
            result_error = "Worker run task digest does not match approved card"
        elif worker_run["workspace_path"] != path_identity(record.worker_workspace):
            result_error = "Worker run workspace does not match approved scope"
        elif (worker_run["adapter"], worker_run["model_requested"], worker_run["effort_requested"],
              worker_run["cli_version"]) != (record.adapter, record.model, record.effort, record.cli_version):
            result_error = "Worker run target or CLI version does not match the approved card"
        else:
            declared_changes, result_error = _read_worker_result(
                manager,
                worker_run,
                worker_sealed=sealed_worker,
                delivery_receipt=sealed_receipt,
                has_delivery=worker_delivery is not None,
            )

    return assess_joint_task({
        "record": record,
        "now": now,
        "pair_ok": pair_ok,
        "baseline_state": baseline_state,
        "controller_state": controller_state,
        "controller_changes": controller_changes,
        "worker_ws_state": worker_ws_state,
        "worker_changes": worker_changes,
        "worker_run": worker_run,
        "worker_delivery": worker_delivery,
        "worker_delivery_error": worker_delivery_error,
        "declared_changes": declared_changes,
        "result_error": result_error,
        "reasons": reasons,
    })


def observe_joint_worker(manager, *, grant_id):
    """Build a pure read-only joint_ledger observation for the bound worker Run."""
    record = load_joint_record(manager.ledger, grant_id=grant_id)
    _require(record.worker_runs_root == manager.root,
             "Worker control directory does not match this Run Manager", code=10)
    status, delivery = _read_run_and_delivery(manager, record.worker_run_id)
    _require(status is not None, "Worker run has not started")
    audit = audit_run(manager.database, record.worker_run_id)
    return joint_ledger.observation(
        status,
        observed_at=timestamp(manager.ledger.clock()),
        audit=audit,
        delivery=delivery,
    )


def reconcile_joint_task(manager, storage, *, grant_id, action=None, reason=None):
    """Safely reconcile an existing worker run without ever launching or redispatching."""
    _require(action in (None, "mark_failed"), "Only safe reconciliation or mark_failed is supported", code=2)
    record = load_joint_record(manager.ledger, grant_id=grant_id)
    _require(record.worker_runs_root == manager.root,
             "Worker control directory does not match this Run Manager", code=10)
    run, delivery = _read_run_and_delivery(manager, record.worker_run_id)
    if action == "mark_failed":
        _require(run is not None, "Worker run has not started")
        DeliveryService(manager).resolve(record.worker_run_id, action="mark_failed", reason=reason)
    elif delivery is not None:
        DeliveryService(manager).resolve(record.worker_run_id, action=None)
    elif run is not None and run["state"] in ("RESERVED", "PREPARED", "LAUNCHING", "RUNNING",
                                              "TIMED_OUT", "SUBMISSION_UNKNOWN"):
        manager.resolve(record.worker_run_id, action=None)
    return inspect_joint_task(manager, storage, grant_id=grant_id)


def dispatch_joint_worker(manager, storage, *, grant_id, task, edits=None, scenario="success", adapter=None):
    """Dispatch once under the approved joint Grant. No adapter means the offline double."""
    _require(scenario in _OFFLINE_SCENARIOS, "Unknown offline worker scenario", code=2)
    record = load_joint_record(manager.ledger, grant_id=grant_id)
    _require(record.adapter == ("fake" if adapter is None else getattr(adapter, "id", None)),
             "Worker adapter differs from the approved card", code=10)
    if record.adapter in WRITE_PROFILES:
        _require(edits is None and scenario == "success",
                 f"{record.adapter} does not accept offline edits or scenarios", code=2)
    _require(record.worker_runs_root == manager.root,
             "Worker control directory does not match this Run Manager", code=10)
    _require(manager.ledger.get_run(record.worker_run_id) is None,
             "Worker run already exists; inspect existing state instead of redispatching", code=20)
    grant = manager.ledger.get_grant(grant_id)
    failure = grant_failure(grant, timestamp(manager.ledger.clock()), path_identity(record.repo))
    if failure is not None:
        raise failure
    check_write_task(task, _MAX_TASK_BYTES)
    _require(sha256(task).hexdigest() == record.task_sha256,
             "Task SHA-256 differs from the approved scope", code=10)

    from .import_context import worker_task
    joint = json.loads(grant["dispatch_scope_json"])["delivery_scope"]["joint_task"]
    expanded = worker_task(manager.database, joint, task)
    check_write_task(expanded, _MAX_TASK_BYTES)
    _, pair = open_joint_pair(manager, storage, grant_id=grant_id)
    dw.check_snapshot(pair.worker)

    if record.adapter in WRITE_PROFILES:
        manager.dispatch(
            adapter, grant_id=grant_id, run_id=record.worker_run_id, repo_root=record.repo,
            template=DELEGATE_TEMPLATE, model=record.model, effort=record.effort, task=task,
            workspace=record.worker_workspace, worktree_root=storage, timeout_s=record.timeout_seconds,
        )
        return inspect_joint_task(manager, storage, grant_id=grant_id)

    edit_map = {} if edits is None else dict(edits)
    _require(all(isinstance(k, str) and isinstance(v, str) for k, v in edit_map.items()),
             "Offline worker edits must map relative paths to text strings", code=2)
    if edit_map:
        dw._paths(list(edit_map))
    if scenario == "no_change":
        edit_map = {}

    manager.ledger.check_and_reserve(
        grant_id,
        pair.worker.run_id,
        repo_root=pair.worker.repo,
        template=DELEGATE_TEMPLATE,
        adapter="fake",
        model=record.model,
        effort=record.effort,
        workspace_kind="disposable_worktree",
        workspace_path=pair.worker.workspace,
        task_sha256=record.task_sha256,
        timeout_seconds=record.timeout_seconds,
    )
    run = manager.ledger.get_run(pair.worker.run_id)
    authorization = artifact._authorization(
        dict(run) | {
            "card_sha256": record.card_sha256,
            "permission_profile_sha256": dw._digest(_JOINT_PROFILE),
            "delivery_limits": asdict(DeliveryLimits()),
        },
        pair.worker,
    )
    invocation = dw.canonical({
        "run_id": pair.worker.run_id,
        "task_sha256": record.task_sha256,
        "cwd": str(pair.worker.workspace),
        "workspace_path": str(pair.worker.workspace),
        "workspace_format": "directory-v1",
        "template": DELEGATE_TEMPLATE,
        "authorization_sha256": dw._digest(authorization),
        "snapshot_receipt_sha256": pair.worker.receipt_sha256,
        "task_id": pair.task_id,
        "pair_receipt_sha256": pair.receipt_sha256,
        "baseline": pair.baseline,
        "timeout_s": record.timeout_seconds,
        "synthetic": True,
        **({"prompt_sha256": dw._hash(expanded)} if expanded != task else {}),
    })
    invocation_hash = dw._hash(invocation)
    try:
        manager.prepare(pair.worker.run_id, task)
        manager.claim_launch(pair.worker.run_id, invocation=invocation)
    except (OSError, ValueError, KeyboardInterrupt):
        current = manager.ledger.get_run(pair.worker.run_id)
        if current is not None and current["state"] in ("RESERVED", "PREPARED"):
            manager.cancel(pair.worker.run_id)
        raise

    _run_offline_writer(
        manager, run_id=pair.worker.run_id, workspace=pair.worker.workspace,
        task_sha256=record.task_sha256, timeout_seconds=record.timeout_seconds,
        invocation_hash=invocation_hash, edits=edit_map, scenario=scenario,
        summary="Offline joint test double completed", reference_task=expanded if expanded != task else None,
    )

    return inspect_joint_task(manager, storage, grant_id=grant_id)


def _spawn_offline_writer(argv, **options):
    return subprocess.Popen(argv, **options)


def _offline_clock():
    return monotonic()


def _run_contained_offline_process(manager, *, run_id, workspace, worker_input, worker_argv, wait_limit):
    """Run the offline writer behind the trusted process-scope launcher and confirm tree emptiness."""
    if sys.platform not in ("win32", "linux"):
        raise LedgerError(17, "離線寫入需要 Windows 或 Linux 的程序樹隔離")
    windows = os.name == "nt"
    refuse_inside_roots(sys.executable, (workspace, manager.root))
    refuse_inside_roots(contained_runner.LAUNCHER, (workspace, manager.root))
    run_dir = manager._directory(run_id)
    tree_empty = run_dir / "tree-empty"
    if not windows:
        try:
            tree_empty.lstat()
        except FileNotFoundError:
            pass
        else:
            raise ProtocolError("Offline writer tree-empty marker already exists")
    environment = {key: os.environ[key] for key in ("SystemRoot",) if key in os.environ}
    windows_scope = contained_runner.process_scope.WindowsJob() if windows else nullcontext()
    owner = None
    containment = None
    termination = "exited"
    release_pending = False
    assigned = False
    returncode = None
    with manager.write_guard(run_id), TemporaryDirectory(prefix="offline-writer-", ignore_cleanup_errors=True) as temporary:
        temp_dir = Path(temporary)
        prompt_path = temp_dir / "input.json"
        prompt_path.write_bytes(worker_input)
        out_path = temp_dir / "stdout"
        err_path = temp_dir / "stderr"
        argv = [sys.executable, "-I", "-B", "-S", str(contained_runner.LAUNCHER)]
        if not windows:
            argv += ["--tree-empty-file", str(tree_empty)]
        argv += ["--prompt-file", str(prompt_path), *worker_argv]
        with windows_scope as job, out_path.open("xb") as stdout_file, err_path.open("xb") as stderr_file:
            process = _spawn_offline_writer(
                argv,
                cwd=workspace,
                env=environment,
                shell=False,
                stdin=subprocess.PIPE,
                stdout=stdout_file,
                stderr=stderr_file,
                start_new_session=not windows,
                creationflags=subprocess.CREATE_NO_WINDOW if windows else 0,
            )
            try:
                if job is not None:
                    job.assign(process.pid)
                    assigned = True
                containment = "windows-job" if assigned else "linux-subreaper"
                owner = manager.mark_running(run_id, pid=process.pid, write_containment=containment)
                deadline = _offline_clock() + wait_limit
                expiry = manager.team_write_expiry(run_id)
                if _offline_clock() < deadline:
                    manager.mark_write_releasing(run_id, owner)
                    release_pending = True
                    process.stdin.write(b"1")
                    process.stdin.flush()
                else:
                    termination = "timeout"
                while release_pending:
                    remaining = manager.write_remaining(deadline, _offline_clock, expiry)
                    if remaining <= 0:
                        termination = "timeout"
                        break
                    if process.poll() is not None:
                        break
                    sleep(min(0.02, remaining))
            finally:
                contained_runner._stop(process, job if assigned else None)
            returncode = process.returncode
        if (owner is None or containment is None or (windows and not assigned)
                or (release_pending and not windows and not _write_tree_is_empty(tree_empty))):
            raise ProtocolError("Offline writer process-tree observation could not be confirmed")
        if termination == "timeout":
            stdout = b""
        else:
            with out_path.open("rb") as stream:
                stdout = stream.read(contained_runner.MAX_LOG_BYTES + 1)
    return owner, containment, returncode, termination, stdout


def _run_offline_writer(manager, *, run_id, workspace, task_sha256, timeout_seconds,
                        invocation_hash, edits, scenario, summary, posts_raw=None, reference_task=None):
    """Run the deterministic offline writer once for an already claimed Run and publish its evidence."""
    with closing(connect_read_only(manager.database)) as db:
        grant = db.execute("""SELECT dispatch_scope_json FROM runs JOIN grants USING(grant_id)
                              WHERE run_id=?""", (run_id,)).fetchone()
        team_round = bool(grant and _team_kind(json.loads(grant[0] or "{}")) == "round")
    if posts_raw is not None and (not team_round or not isinstance(posts_raw, bytes)):
        raise LedgerError(2, "只有團隊輪次可附上離線留言")
    result_template = {
        "schema_version": "2.0",
        "run_id": run_id,
        "template": DELEGATE_TEMPLATE,
        "status": "completed",
        "summary": summary,
        "blocked_reason": None,
        "open_questions": [],
        "template_payload": {
            "changed_files": sorted(edits),
            "commands_run": [],
        },
    }
    payload = {
        "workspace": str(workspace),
        "edits": edits,
        "result": result_template,
    }
    if reference_task is not None:
        payload["task"] = reference_task.decode()
    script = _OFFLINE_JOINT_WORKER
    if team_round:
        # A separate frame prevents even malformed fake posts from corrupting the result.
        payload["posts_hex"] = (b"{}" if posts_raw is None else b'{"posts":' + posts_raw + b"}").hex()
        script += 'sys.stdout.buffer.write(b"\\n" + bytes.fromhex(payload["posts_hex"]))\n'
    worker_input = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    worker_argv = (sys.executable, "-I", "-B", "-c", script, scenario)
    wait_limit = 0.2 if scenario == "timeout" else timeout_seconds
    try:
        owner, containment, returncode, termination, stdout = _run_contained_offline_process(
            manager,
            run_id=run_id,
            workspace=workspace,
            worker_input=worker_input,
            worker_argv=worker_argv,
            wait_limit=wait_limit,
        )
        run_dir = manager._directory(run_id)
        if termination == "timeout":
            timeout_capture = {
                "run_id": run_id,
                "invocation_sha256": invocation_hash,
                "task_sha256": task_sha256,
                "result_sha256": None,
                "exit_code": None,
                "termination": "timeout",
                "capture_complete": False,
                "timed_out": True,
                "rate_limited": False,
                "cancelled": False,
                "partial": True,
                "truncated": False,
                "command_violation": False,
            }
            timeout_capture_raw = dw.canonical(timeout_capture)
            timeout_receipt = {
                "run_id": run_id,
                "invocation_sha256": invocation_hash,
                "task_sha256": task_sha256,
                "owner_identity": {"pid": owner["pid"], "creation_identity": owner["identity"]},
                "containment": containment,
                "tree_empty": True,
                "capture_complete": False,
                "capture_sha256": dw._hash(timeout_capture_raw),
            }
            _publish(run_dir / "capture.json", timeout_capture_raw)
            _publish(run_dir / "process.receipt.json", dw.canonical(timeout_receipt))
            manager.timeout(run_id)
            return

        if scenario == "interrupted" or returncode == 73:
            manager.mark_write_submission_unknown(run_id, tree_empty=True)
            return
        if returncode != 0:
            # The contained runner confirmed an empty tree. Keep that proof even without a result.
            _publish(run_dir / "process.receipt.json", dw.canonical(dict(
                run_id=run_id, task_sha256=task_sha256, invocation_sha256=invocation_hash,
                tree_empty=True, containment=containment, capture_complete=False)))
            manager.record_write_exit(run_id, returncode, "exited", "worker_exited_nonzero")
            return
        if len(stdout) > contained_runner.MAX_LOG_BYTES:
            parsed = None
        else:
            try:
                if team_round:
                    from .adapters.cli_common import _json
                    result_bytes, separator, posts = stdout.partition(b"\n")
                    parsed = _json(result_bytes.decode("utf-8")) if separator else None
                else:
                    parsed = json.loads(stdout.decode("utf-8"))
            except (UnicodeError, ValueError, RecursionError):
                parsed = None
        current_run = manager.ledger.get_run(run_id)
        if parsed is None:
            manager.record_exit(run_id, 0, malformed_output=True)
            return
        raw_result = dw.canonical(parsed)
        document = _result_document(raw_result, current_run, manager.max_summary_chars)
        if document is None:
            manager.record_exit(run_id, 0, malformed_output=True)
            return
        if document["status"] == "failed":
            manager.record_write_exit(run_id, 0, "exited", "worker_failed")
            return
        result_hash = dw._hash(raw_result)
        capture = {
            "run_id": run_id,
            "invocation_sha256": invocation_hash,
            "task_sha256": task_sha256,
            "result_sha256": result_hash,
            "exit_code": 0,
            "termination": "exited",
            "capture_complete": True,
            "timed_out": False,
            "rate_limited": False,
            "cancelled": False,
            "partial": False,
            "truncated": False,
            "command_violation": False,
        }
        if team_round:
            _publish_round_posts(run_dir, capture, posts)
        capture_raw = dw.canonical(capture)
        capture_hash = dw._hash(capture_raw)
        process_receipt = {
            "run_id": run_id,
            "invocation_sha256": invocation_hash,
            "task_sha256": task_sha256,
            "owner_identity": {"pid": owner["pid"], "creation_identity": owner["identity"]},
            "containment": containment,
            "tree_empty": True,
            "capture_complete": True,
            "capture_sha256": capture_hash,
        }
        done = {
            "run_id": run_id,
            "result_sha256": result_hash,
            "capture_sha256": capture_hash,
            "invocation_sha256": invocation_hash,
            "finished_at": timestamp(manager.ledger.clock()),
        }
        _publish(run_dir / "capture.json", capture_raw)
        _publish(run_dir / "process.receipt.json", dw.canonical(process_receipt))
        _publish(run_dir / "result.json", raw_result)
        _publish(run_dir / "DONE", dw.canonical(done))
        manager.record_exit(run_id, 0)
    except KeyboardInterrupt:
        manager.mark_write_submission_unknown(run_id)
        raise
    except WriteReleaseDenied:
        raise
    except LedgerError:
        manager.mark_write_submission_unknown(run_id)
        raise
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        manager.mark_write_submission_unknown(run_id)
        raise LedgerError(21, "無法確認離線寫入程序樹已清空或封存執行證據，請保留 Run 檢查") from exc


@contextmanager
def stage_joint_candidate(manager, storage, *, grant_id, staging_root=None):
    """Yield a checked temporary candidate only when Ledger and both sides are ready.

    When a sealed Worker delivery exists, Worker bytes are read strictly from the
    verified sealed archive (never from the mutable Worker workspace).
    """
    record, pair = open_joint_pair(manager, storage, grant_id=grant_id)
    status = inspect_joint_task(manager, storage, grant_id=grant_id)
    now = timestamp(manager.ledger.clock())
    if record.grant_status in ("CLOSED", "EXPIRED") or (
        record.grant_expires_at is not None and record.grant_expires_at <= now
    ):
        raise LedgerError(12, "Grant has expired or closed")
    _require(status.authorized, "An approved active grant is required", code=10)
    _require(status.can_stage and status.action == "ready_to_stage",
             "; ".join(status.reasons) or "Joint task is not ready to stage")
    run_before, delivery_before = _read_run_and_delivery(manager, record.worker_run_id)
    _require(run_before is not None
             and run_before["acceptance_status"] not in ("REJECTED", "DISCARDED", "MERGED"),
             "Worker run acceptance status blocks staging")
    if delivery_before is not None:
        _require(delivery_before["validity"] == "valid"
                 and delivery_before["gate"] == "ready"
                 and delivery_before["accepted"] != "rejected",
                 "Worker delivery is not valid and gate-ready")
        worker_sealed = SealedDelivery(
            delivery_before["run_id"],
            manager.root / delivery_before["run_id"] / "delivery" / delivery_before["run_id"],
            delivery_before["receipt_sha256"],
        )
        with _stage_pair_from_sealed_worker(pair, worker_sealed, staging_root=staging_root) as candidate:
            run_after, delivery_after = _read_run_and_delivery(manager, record.worker_run_id)
            _require(run_after is not None
                     and run_after["state"] in ("DELIVERED", "SUCCEEDED")
                     and run_after["acceptance_status"] not in ("REJECTED", "DISCARDED", "MERGED")
                     and delivery_after == delivery_before,
                     "Worker run or delivery state changed during staging")
            yield candidate
    else:
        _require(run_before["state"] == "COLLECTING" and run_before["acceptance_status"] == "PENDING",
                 "Unsealed worker run must be COLLECTING and PENDING to stage")
        with stage_pair(pair, staging_root=staging_root) as candidate:
            run_after, delivery_after = _read_run_and_delivery(manager, record.worker_run_id)
            _require(run_after is not None
                     and run_after["state"] == "COLLECTING"
                     and run_after["acceptance_status"] == "PENDING"
                     and delivery_after is None,
                     "Worker run state changed during staging")
            yield candidate


def seal_joint_review(manager, storage, *, grant_id, archive_root, staging_root=None):
    """Stage and archive a verified joint candidate so it can be re-verified after cleanup."""
    record, pair = open_joint_pair(manager, storage, grant_id=grant_id)
    _require(record.shared_visibility,
             "Shared baseline visibility is required for candidate review archiving")
    run, delivery = _read_run_and_delivery(manager, record.worker_run_id)
    _require(run is not None and delivery is not None,
             "Worker delivery must be sealed before archiving joint review")
    _require(run["state"] == "SUCCEEDED"
             and run["acceptance_status"] not in ("REJECTED", "DISCARDED", "MERGED")
             and delivery["validity"] == "valid"
             and delivery["gate"] == "ready"
             and delivery["verified"] is True
             and delivery["accepted"] != "rejected",
             "Worker delivery must be valid, gate-ready, verified and not rejected before archiving joint review")
    worker_sealed = SealedDelivery(
        delivery["run_id"],
        manager.root / delivery["run_id"] / "delivery" / delivery["run_id"],
        delivery["receipt_sha256"],
    )
    with stage_joint_candidate(manager, storage, grant_id=grant_id, staging_root=staging_root) as candidate:
        return candidate_review.seal_candidate(
            pair.controller,
            worker_sealed,
            candidate.directory,
            task_id=pair.task_id,
            task_sha256=record.task_sha256,
            archive_root=archive_root,
        )
