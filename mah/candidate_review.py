"""Offline review of an already integrated directory. No merge or acceptance.

Prepare two directory snapshots of the same selected base with distinct write scopes.
Edit the controller snapshot's workspace independently. Pass the Worker's
controller-pinned SealedDelivery and the integrator's separate output to
seal_candidate. task_sha256 is the expected digest of the delivered task.md.
Keep the returned SealedCandidate outside the archive. verify_candidate needs
only that binding and the archive, never the original paths, Git or a launcher.

worker/ is a complete delivery archive (including base/, candidate/, evidence/ and
artifact.patch). controller/ and candidate/ are the other two raw trees.
All three patches are relative to worker/base/. Never use SEALED as a trust
anchor. As with snapshots and archives the caller owns the storage and must quiesce writers.
"""
from dataclasses import dataclass
from pathlib import Path
import os
from tempfile import TemporaryDirectory

from . import delegate_workspace as dw, delivery_artifact as da
from .atomic_io import atomic_write
from .ledger import IDENTIFIER, RUN_ID, SHA256, LedgerError, valid_id


@dataclass(frozen=True)
class SealedCandidate:
    task_id: str
    task_sha256: str
    path: Path
    receipt_sha256: str


RECEIPT = "review.receipt.json"
PATCHES = {"controller": "controller.patch", "candidate": "artifact.patch"}
CONTROLS = {"controller.snapshot.json", "controller.source.json"}
FORMAT = "candidate-review-v1"


def _require(condition, message):
    if not condition:
        raise LedgerError(20, "Candidate review: " + message)


def _task(task_id, task_sha256):
    _require(valid_id(IDENTIFIER, task_id) or valid_id(RUN_ID, task_id), "invalid task ID")
    dw._path(task_id)
    _require(valid_id(SHA256, task_sha256), "invalid task digest")


def _read(root, name, limit=32 * da.MIB):
    raw = dw._read(root, name, limit, check_streams=True)
    _require(raw is not None, "missing " + name)
    return raw


def _document(root, name):
    return da._json(_read(root, name), canonical=True)


def _tree(root, limits, original):
    manifest = dw.inventory(root, limits, check_streams=True)
    return manifest, da._modes(root, manifest["files"], original)


def _changes(base, side, scope):
    before, modes = base
    after, new_modes = side
    changes = {}
    for path in sorted(before["files"].keys() | after["files"].keys()):
        old, new = before["files"].get(path), after["files"].get(path)
        if old == new and modes.get(path) == new_modes.get(path):
            continue
        action = "create" if old is None else "delete" if new is None else "modify"
        _require(scope.get(path) == action, "change outside write scope")
        changes[path] = {"action": action, "before_sha256": old and old["sha256"],
                         "after_sha256": new and new["sha256"], "before_mode": modes.get(path),
                         "after_mode": new_modes.get(path)}
    _require(changes, "no changes")
    return changes


def _integrated(left, right, merged):
    """Require the exact union, except for explicitly bound same-file edits."""
    expected = dict(left)
    conflicts = set()
    for path, change in right.items():
        if path not in left or left[path] == change:
            expected[path] = change
            continue
        _require(left[path]["action"] == change["action"] == "modify"
                 and valid_id(SHA256, merged.get(path)), "unresolved overlap")
        conflicts.add(path)
        mode = change["after_mode"] if change["after_mode"] != change["before_mode"] else left[path]["after_mode"]
        expected[path] = change | {"after_sha256": merged[path], "after_mode": mode}
    _require(conflicts == merged.keys(), "unexpected resolution")
    return expected


def _no_streams(root, names):
    if os.name == "nt":
        base = dw._directory(root)
        for name in names:
            try:
                named = dw.has_named_data_stream(base / name)
            except OSError as exc:
                raise LedgerError(30, "無法完整列舉檔案的 Windows 資料流") from exc
            _require(not named, "evidence contains ADS")


def _worker(sealed):
    _require(isinstance(sealed, da.SealedDelivery) and valid_id(RUN_ID, sealed.run_id)
             and valid_id(SHA256, sealed.receipt_sha256), "expected pinned Worker delivery")
    receipt = da.verify_delivery(sealed)
    # Delivery verification checks file bytes and modes. Also inspect Windows alternate streams.
    _no_streams(sealed.path, (*receipt["files"], "delivery.receipt.json", "SEALED"))
    return receipt


def _common_base(snapshot, source, worker, delivery):
    other = _document(worker.path, "snapshot.receipt.json")
    origin = _document(worker.path, "source.manifest.json")
    base = _document(worker.path, "base.manifest.json")
    _require(valid_id(RUN_ID, snapshot["run_id"]) and snapshot["run_id"] != worker.run_id
             and other["run_id"] == worker.run_id
             and snapshot["workspace_format"] == other["workspace_format"] == "directory-v1"
             and snapshot["repo_path"] == other["repo_path"]
             and snapshot["repo_identity"] == other["repo_identity"], "different snapshot origin")
    _require(snapshot["source_manifest_sha256"] == dw._digest(source)
             and other["source_manifest_sha256"] == dw._digest(origin)
             and snapshot["base_manifest_sha256"] == other["base_manifest_sha256"] == dw._digest(base)
             and snapshot["modes"] == other["modes"] == delivery["base_modes"], "different snapshot base")
    identity = ("source_head", "head_tree", "index_tree_sha256", "git_object_format")
    shared = source["files"].keys() & origin["files"].keys()
    _require(all(source[k] == origin[k] for k in identity) and base["files"].keys() <= shared
             and all(source["files"][p] == origin["files"][p] for p in shared),
             "different source history or index")
    # The write scopes can select different, initially absent create targets.
    dw._paths([*source["files"], *origin["files"]])
    return (base, snapshot["modes"]), other


def _project(task_id, task_sha256, snapshot, source, worker, delivery, controller, candidate, merged):
    _require(delivery["task_sha256"] == task_sha256, "Worker task mismatch")
    base, other = _common_base(snapshot, source, worker, delivery)
    limits = dw._limits(snapshot["limits"])
    sides = {"controller": _tree(controller, limits, base[1]),
             "worker": (_document(worker.path, "candidate.manifest.json"), delivery["candidate_modes"]),
             "candidate": _tree(candidate, limits, base[1])}
    left = _changes(base, sides["controller"], snapshot["write_scope"])
    right = _changes(base, sides["worker"], other["write_scope"])
    declared = {change["path"]: change for change in delivery["changes"]}
    _require(len(delivery["changes"]) == len(right) and declared.keys() == right.keys()
             and all(declared[p][k] == v for p, change in right.items() for k, v in change.items()),
             "Worker changes mismatch")
    expected = _integrated(left, right, merged)
    actual = _changes(base, sides["candidate"], {p: c["action"] for p, c in expected.items()})
    _require(actual == expected, "candidate differs from integrated changes")
    receipt = {
        "format": FORMAT, "task_id": task_id, "task_sha256": task_sha256,
        "controller_run_id": snapshot["run_id"], "controller_snapshot_sha256": dw._digest(snapshot),
        "controller_source_sha256": dw._digest(source), "worker_run_id": worker.run_id,
        "worker_receipt_sha256": worker.receipt_sha256, "worker_snapshot_sha256": dw._digest(other),
        "source_head": source["source_head"], "head_tree": source["head_tree"],
        "index_tree_sha256": source["index_tree_sha256"],
        "base_tree": delivery["base_tree"], "base_manifest_sha256": dw._digest(base[0]),
        "base_modes_sha256": dw._digest(base[1]), "merged": merged,
    }
    for role, changes in (("controller", left), ("worker", right), ("candidate", actual)):
        manifest, modes = sides[role]
        receipt[role] = {"manifest_sha256": dw._digest(manifest), "modes": modes, "changes": changes}
    receipt["worker"]["patch_sha256"] = delivery["patch_sha256"]
    return receipt, base, sides


def _patches(storage, worker, base, sides, receipt, controller, candidate):
    """Delivery raw import, bounded diff and independent cached round-trip only."""
    roots = {"controller": controller, "candidate": candidate}
    return _build_patches(storage, worker.path / "base", base, sides, roots,
                          {role: receipt[role]["changes"] for role in roots}, expected_tree=receipt["base_tree"])


def _build_patches(storage, base_root, base, sides, roots, changed, *, expected_tree=...):
    """Check each independent patch against the same original tree."""
    limits = da.DeliveryLimits()
    patches = {}
    with TemporaryDirectory(dir=storage) as temp:
        store = da._Git(Path(temp) / "build")
        tree, _ = store.tree(base_root, *base, "base")
        if expected_tree is not ...:
            _require(tree == expected_tree, "base tree mismatch")
        for role, root in roots.items():
            manifest, modes = sides[role]
            changes = {p: {} for p in changed[role]}
            sizes = [manifest["files"][p]["bytes"] for p in changes if p in manifest["files"]]
            _require(len(changes) <= limits.max_changed_paths and sum(sizes) <= limits.max_after_total_bytes
                     and max(sizes, default=0) <= limits.max_after_file_bytes, "delivery path/byte limit")
            target, _ = store.tree(root, manifest, modes, role)
            patch = da._diff(store, tree, target, changes, limits)
            da._roundtrip(Path(temp) / role, base_root, base[0], manifest, base[1], modes, patch, target)
            patches[role] = patch
    return patches


def _copy_worker(worker, delivery, target):
    # Only copy names covered by the pinned delivery receipt. Reverify the new delivery
    # archive before publication, including completely empty base/result trees.
    target.mkdir()
    for folder in ("base", "candidate", "evidence"):
        (target / folder).mkdir()
    for name in (*delivery["files"], "delivery.receipt.json", "SEALED"):
        raw = _read(worker.path, name)
        path = target / name
        path.parent.mkdir(exist_ok=True, parents=True)
        atomic_write(path, raw)
        prefix, _, relative = name.partition("/")
        if os.name != "nt" and prefix in {"base", "candidate"}:
            mode = delivery[prefix + "_modes"][relative]
            path.chmod(0o755 if mode == "100755" else 0o644)


@da._receipt_errors
def verify_candidate(sealed):
    """Read-only revalidation. The receipt describes evidence, not a gate result."""
    _require(isinstance(sealed, SealedCandidate) and valid_id(SHA256, sealed.receipt_sha256),
             "external review binding required")
    _task(sealed.task_id, sealed.task_sha256)
    root = dw._directory(sealed.path)
    expected = {RECEIPT, "SEALED", "worker", "controller", "candidate", *CONTROLS, *PATCHES.values(),
                "controller.manifest.json", "candidate.manifest.json"}
    _require({p.name for p in root.iterdir()} == expected, "incomplete or extra review entries")
    raw = _read(root, RECEIPT)
    _require(dw._hash(raw) == sealed.receipt_sha256
             and _document(root, "SEALED") == {"receipt_sha256": sealed.receipt_sha256}, "seal mismatch")
    receipt = da._json(raw, canonical=True)
    worker = da.SealedDelivery(receipt["worker_run_id"], root / "worker", receipt["worker_receipt_sha256"])
    projection, _, sides = _project(
        sealed.task_id, sealed.task_sha256, _document(root, "controller.snapshot.json"),
        _document(root, "controller.source.json"), worker, _worker(worker),
        root / "controller", root / "candidate", receipt["merged"])
    for role, name in PATCHES.items():
        _require(_read(root, role + ".manifest.json") == dw.canonical(sides[role][0]), "manifest mismatch")
        projection[role]["patch_sha256"] = dw._hash(_read(root, name, da.MIB))
    _require(dw.canonical(projection) == raw, "review projection mismatch")
    return receipt


def _layout(controller, worker, candidate, archive_root):
    storage = dw._outside(archive_root)
    paths = [dw._directory(p) for p in (controller.workspace, worker.path, candidate)]
    for i, path in enumerate([*paths, storage]):
        dw._outside(path)
        for other in paths[:i] + [controller.repo, controller.control]:
            _require(not path.is_relative_to(other) and not other.is_relative_to(path), "overlapping roots")
    worker = da.SealedDelivery(worker.run_id, paths[1], worker.receipt_sha256)
    delivery = _worker(worker)
    # The original Worker workspace may no longer exist. Never open it.
    workspace = Path(_document(worker.path, "snapshot.receipt.json")["workspace_path"])
    _require(not any(path.is_relative_to(workspace) or workspace.is_relative_to(path)
                     for path in (*paths, storage)), "Worker workspace is disposable")
    roots = [*paths, storage, controller.repo, controller.runs_root, workspace]
    _require(dw.TRUSTED_GIT and not any(Path(dw.TRUSTED_GIT).resolve().is_relative_to(p) for p in roots),
             "unsafe Git executable")
    return storage, paths[-1], worker, delivery


def _check_source(controller, worker, delivery):
    current = dw.check_source(controller)
    _no_streams(controller.control, ("snapshot.receipt.json", "source.manifest.json", "base.manifest.json"))
    if dw._digest(current) != delivery["source_manifest_sha256"]:
        # Snapshot validation checks only selected paths. A Worker-only create or a different
        # ignore-rule selection must still be checked against the live source.
        other = _document(worker.path, "snapshot.receipt.json")
        origin = _document(worker.path, "source.manifest.json")
        observed, _, _ = dw._source(controller.repo, other["read_scope"], other["write_scope"],
                                    dw._limits(other["limits"]), origin["excluded"])
        _require(dw._digest(observed) == delivery["source_manifest_sha256"], "stale Worker source")


@da._receipt_errors
def seal_candidate(controller, worker, candidate, *, task_id, task_sha256, archive_root, merged=None):
    """Seal once per task under a trusted, disjoint archive_root outside Git.

    For divergent edits of the same file, merged maps each such path to the
    integrator's independently retained SHA-256 of its resolved bytes. No
    resolution is inferred from staging. Conflicting creates/deletes fail.
    LedgerError signals invalid inputs or evidence. I/O errors propagate.
    Retry with the same inputs after a failed rename. An incomplete pending
    directory is retained for diagnosis.
    """
    _task(task_id, task_sha256)
    _require(isinstance(controller, dw.SnapshotBinding) and valid_id(RUN_ID, controller.run_id)
             and isinstance(worker, da.SealedDelivery), "expected controller snapshot and Worker delivery")
    merged = {} if merged is None else merged
    _require(isinstance(merged, dict), "expected resolution map")
    storage, staged, worker, delivery = _layout(controller, worker, candidate, archive_root)
    snapshot, source, base_manifest = dw._load(controller)
    limits = dw._limits(snapshot["limits"])
    base_root = controller.control / "base"
    receipt, base, sides = _project(task_id, task_sha256, snapshot, source, worker, delivery,
                                    controller.workspace, staged, dict(merged))

    def check_inputs():
        _check_source(controller, worker, delivery)
        _require(_tree(base_root, limits, snapshot["modes"]) == (base_manifest, snapshot["modes"]),
                 "controller base changed")
        _require(_tree(controller.workspace, limits, snapshot["modes"]) == sides["controller"]
                 and _tree(staged, limits, snapshot["modes"]) == sides["candidate"], "inputs changed")

    check_inputs()
    storage.mkdir(parents=True, exist_ok=True)
    pending, final = storage / (".pending-" + task_id), storage / task_id
    patches = _patches(storage, worker, base, sides, receipt, controller.workspace, staged)
    for role, raw in patches.items():
        receipt[role]["patch_sha256"] = dw._hash(raw)
    digest = dw._digest(receipt)
    sealed = SealedCandidate(task_id, task_sha256, final, digest)
    if os.path.lexists(final):
        verify_candidate(sealed)
        return sealed
    fresh = not os.path.lexists(pending)
    if fresh:
        pending.mkdir()
        _copy_worker(worker, delivery, pending / "worker")
        for role, root in (("controller", controller.workspace), ("candidate", staged)):
            manifest, modes = sides[role]
            da._copy(root, pending / role, manifest, modes, limits)
            atomic_write(pending / (role + ".manifest.json"), dw.canonical(manifest))
            atomic_write(pending / PATCHES[role], patches[role])
        atomic_write(pending / "controller.snapshot.json", dw.canonical(snapshot))
        atomic_write(pending / "controller.source.json", dw.canonical(source))
    check_inputs()
    _worker(worker)
    if fresh:
        atomic_write(pending / RECEIPT, dw.canonical(receipt))
        atomic_write(pending / "SEALED", dw.canonical({"receipt_sha256": digest}))
    # Recompute the expected digest from trusted inputs even on recovery. Never
    # adopt a marker found on disk, or repair/overwrite an incomplete archive.
    verify_candidate(SealedCandidate(task_id, task_sha256, pending, digest))
    _require(not os.path.lexists(final), "destination appeared during publication")
    pending.rename(final)
    return sealed
