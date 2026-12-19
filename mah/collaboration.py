"""Offline controller + one contributor. No dispatch, execution, acceptance or apply.

The caller supplies trusted storage and scopes, and retains the task ID and
receipt digest separately. A saved pair is not authorization to run a model.
Each side can see the shared inputs and its own existing files only. Directory
snapshots are copies for staging, not a sandbox for running untrusted code.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from . import delegate_workspace as dw
from .atomic_io import atomic_write
from .ledger import IDENTIFIER, SHA256, LedgerError, valid_id


@dataclass(frozen=True)
class Pair:
    task_id: str
    controller: dw.SnapshotBinding
    worker: dw.SnapshotBinding
    baseline: str

    def _receipt(self):
        def reference(binding):
            return {"run_id": binding.run_id, "receipt_sha256": binding.receipt_sha256}

        return dw.canonical({"version": 1, "task_id": self.task_id, "baseline": self.baseline,
                             "controller": reference(self.controller), "worker": reference(self.worker)})

    @property
    def receipt_sha256(self):
        return dw._hash(self._receipt())


@dataclass(frozen=True)
class Candidate:
    directory: Path
    controller_changes: tuple[str, ...]
    worker_changes: tuple[str, ...]
    manifest_sha256: str


def _require(condition, message):
    if not condition:
        raise LedgerError(20, message)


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


def prepare_pair(repo, storage, *, task_id, controller_files, worker_files, shared=()):
    """Reserve the task once. An interrupted preparation blocks unsafe retries."""
    repo, root = _location(repo, storage, task_id)
    scopes = controller_files, worker_files, shared
    _require(all(isinstance(scope, (list, tuple)) for scope in scopes), "Explicit file lists required")
    controller, worker, shared = map(tuple, scopes)
    _require(controller and worker, "Both participants need a write scope")
    paths = controller + worker + shared
    _require(all(isinstance(p, str) for p in paths), "File paths must be strings")
    _require(len(dw._paths(paths)) == len(paths), "Overlapping participant scopes")
    baseline = _baseline(repo, paths)
    try:
        root.mkdir(parents=True, mode=0o700)
    except FileExistsError as exc:
        raise LedgerError(20, "Task already reserved. Inspect existing state before continuing") from exc

    def prepare(role, files):
        return dw.prepare_snapshot(
            repo, role + "-" + uuid4().hex, list(shared),
            [{"path": p, "action": "modify"} for p in files],
            worktree_root=root / "work", runs_root=root / "control",
        )

    pair = Pair(task_id, prepare("controller", controller), prepare("worker", worker), baseline)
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


def open_pair(repo, storage, *, task_id, receipt_sha256):
    """Reopen only a previously pinned pair. Never create, launch or overwrite anything."""
    _require(valid_id(SHA256, receipt_sha256), "Expected a trusted receipt digest")
    repo, root = _location(repo, storage, task_id)
    control = root / "control"
    raw = _read_receipt(control)
    _require(dw._hash(raw) == receipt_sha256, "Task receipt changed")
    saved = json.loads(raw)

    def restore(role):
        ref = saved[role]
        binding = dw.SnapshotBinding(repo, root / "work", control, ref["run_id"], ref["receipt_sha256"])
        _require(binding.run_id.startswith(role + "-"), "Unexpected participant role")
        dw.check_source(binding)
        return binding

    pair = Pair(task_id, restore("controller"), restore("worker"), saved["baseline"])
    _require(pair._receipt() == raw, "Mismatched task receipt")
    return pair


def _collect(binding):
    receipt, _, base = dw._load(binding)
    limits = dw.SnapshotLimits()
    allowed = receipt["write_scope"]
    _require(all(a == "modify" for a in allowed.values()), "Only modifications are supported")
    current = dw.inventory(binding.workspace, limits, check_streams=True)["files"]
    _require(current.keys() == base["files"].keys(), "Unexpected file addition or deletion")
    changes = []
    for path, entry in current.items():
        if os.name != "nt":
            executable = bool((binding.workspace / path).stat().st_mode & 0o111)
            _require(executable == (receipt["modes"][path] == "100755"), "File mode changed")
        if entry != base["files"][path]:
            _require(path in allowed, "Read-only input changed")
            changes.append(path)
    _require(changes, "Participant has not supplied changes")
    return receipt, current, tuple(sorted(changes))


@contextmanager
def stage_pair(pair):
    """Yield a checked temporary candidate. No writes to the source or participants."""
    left, right = pair.controller, pair.worker
    _require(left.repo == right.repo and left.worktree_root == right.worktree_root
             and left.runs_root == right.runs_root and left.run_id.startswith("controller-")
             and right.run_id.startswith("worker-"), "Mismatched participant bindings")
    _require(_read_receipt(left.runs_root) == pair._receipt(), "Participant bindings changed")
    a, b = _collect(left), _collect(right)
    shared = set(a[0]["read_scope"])
    _require(shared == set(b[0]["read_scope"]) and a[1].keys() & b[1].keys() == shared,
             "Overlapping or inconsistent scopes")
    files = a[1] | b[1]
    limits = dw.SnapshotLimits()
    _require(sum(f["bytes"] for f in files.values()) <= limits.max_bytes, "Candidate too large")
    _require(_baseline(left.repo, sorted(files)) == pair.baseline, "Stale common baseline")
    root = dw._outside(left.runs_root)
    with TemporaryDirectory(dir=root, prefix="candidate-") as folder:
        target = Path(folder)
        for binding, (receipt, manifest, _) in ((left, a), (right, b)):
            for path, entry in manifest.items():
                if binding == right and path in shared:
                    continue
                raw = dw._read(binding.workspace, path, limits.max_file_bytes, check_streams=True)
                _require(raw is not None and dw._entry(raw) == entry, "Participant changed during staging")
                dest = target / path
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("xb") as stream:
                    stream.write(raw)
                if os.name != "nt":
                    dest.chmod(0o755 if receipt["modes"][path] == "100755" else 0o644)
        result = dw.inventory(target, limits, check_streams=True)
        _require(result["files"] == files, "Candidate differs from checked inputs")
        for binding, expected in ((left, a), (right, b)):
            dw.check_source(binding)
            _require(_collect(binding) == expected, "Participant changed during staging")
        yield Candidate(target, a[2], b[2], dw._digest(result))
