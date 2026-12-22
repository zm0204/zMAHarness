"""Build a disjoint three-party candidate from pinned, accepted deliveries.

The caller supplies the latest accepted OverlaySource for each Worker and
retains the returned receipt hash. This layer cannot establish authorization
or acceptance. Only seal_team_candidate needs the live source and Git.
Writers must be quiescent and archive storage must be controller-owned.
"""
from dataclasses import dataclass
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from . import candidate_review as review, delegate_workspace as dw, delivery_artifact as da
from .atomic_io import atomic_write
from .ledger import RUN_ID, SHA256, LedgerError, valid_id


WORKERS = ("worker-1", "worker-2")
FORMAT = "team-candidate-v1"
RECEIPT = "team.receipt.json"
PATCHES = {"controller": "controller.patch", "worker-1": "worker-1.patch",
           "worker-2": "worker-2.patch", "candidate": "artifact.patch"}
TREES = ("base", "controller", "candidate")


@dataclass(frozen=True)
class SealedTeamCandidate:
    path: Path
    receipt_sha256: str


class StaleUpstreamError(LedgerError):
    """The downstream Worker must rerun against the supplied upstream."""

    def __init__(self, participant, upstream):
        self.participant = participant
        self.upstream = upstream
        super().__init__(20, f"{participant} is stale against {upstream}")


def _require(condition, message):
    if not condition:
        raise LedgerError(20, "Team candidate: " + message)


def _dependencies(edges):
    """With exactly two Workers, every acyclic edge is already transitive."""
    _require(isinstance(edges, dict) and edges.keys() <= set(WORKERS), "invalid dependency map")
    result = {}
    for role in WORKERS:
        parents = edges.get(role, ())
        _require(isinstance(parents, (list, tuple)) and len(parents) <= 1
                 and all(p in WORKERS and p != role for p in parents), "invalid upstream")
        result[role] = list(parents)
    _require(not all(result.values()), "cyclic dependencies")
    return result


def _participants(workers, controller_run_id):
    _require(isinstance(workers, (list, tuple)) and len(workers) == 2, "two Workers required")
    runs = {controller_run_id}
    by_role = {}
    for item in workers:
        _require(isinstance(item, dw.OverlaySource) and item.participant in WORKERS
                 and item.participant not in by_role and type(item.round) is int and item.round > 0
                 and isinstance(item.delivery, da.SealedDelivery) and valid_id(RUN_ID, item.delivery.run_id)
                 and item.delivery.run_id not in runs, "invalid or duplicate Worker")
        runs.add(item.delivery.run_id)
        by_role[item.participant] = item
    return {role: by_role[role] for role in WORKERS}


def _worker(item, snapshot):
    sealed = item.delivery
    delivery = review._worker(sealed)
    other = review._document(sealed.path, "snapshot.receipt.json")
    origin = review._document(sealed.path, "source.manifest.json")
    base = review._document(sealed.path, "base.manifest.json")
    final = review._document(sealed.path, "candidate.manifest.json")
    dw._validate_overlay(other, origin, base)
    _require(other["run_id"] == sealed.run_id and other["repo_path"] == snapshot["repo_path"]
             and other["repo_identity"] == snapshot["repo_identity"]
             and other["source_manifest_sha256"] == snapshot["source_manifest_sha256"]
             and delivery["source_head"] == origin["source_head"]
             and delivery["snapshot_receipt_sha256"] == dw._digest(other)
             and delivery["source_manifest_sha256"] == dw._digest(origin)
             and delivery["base_manifest_sha256"] == dw._digest(base), "different Worker origin or snapshot")
    # Validate the latest round against its own start before projecting cumulative edits.
    dw._validate_delivery_changes(other, delivery, base, final)
    return delivery, other, (base, other["modes"]), (final, delivery["candidate_modes"])


def _check_start(role, workers, records, dependencies):
    _, snapshot, start, _ = records[role]
    sources = {s["participant"]: s for s in snapshot.get("overlay_sources", [])}
    files = snapshot.get("overlay_files", {})
    parents = dependencies[role]
    _require(sources.keys() <= {role, *parents}, "unrelated overlay")
    own = sources.get(role)
    if own:
        _require(own["round"] < workers[role].round and own["run_id"] != workers[role].delivery.run_id
                 and {p for p, f in files.items() if f["participant"] == role} == snapshot["write_scope"].keys(),
                 "invalid previous round")
    for parent in parents:
        upstream = workers[parent]
        _, other, _, result = records[parent]
        pin = {"participant": parent, "round": upstream.round, "run_id": upstream.delivery.run_id,
               "receipt_sha256": upstream.delivery.receipt_sha256}
        paths = other["write_scope"].keys()
        if (sources.get(parent) != pin or {p for p, f in files.items() if f["participant"] == parent} != paths
                or any(start[0]["files"][p] != result[0]["files"][p] or start[1][p] != result[1][p]
                       for p in paths)):
            raise StaleUpstreamError(role, parent)


def _replace(base, side, paths):
    files = base[0]["files"] | {p: side[0]["files"][p] for p in paths}
    return {"files": files}, base[1] | {p: side[1][p] for p in paths}


def _describe(base, side, scope):
    return {"manifest_sha256": dw._digest(side[0]), "modes": side[1],
            "changes": review._changes(base, side, scope)}


def _project(task_id, task_sha256, snapshot, source, base, controller, workers, dependencies):
    """The same computation runs against live inputs and the detached archive."""
    review._task(task_id, task_sha256)
    dw._validate_overlay(snapshot, source, base[0])
    _require("overlay_sources" not in snapshot and snapshot["modes"] == base[1], "invalid controller base")
    records = {role: _worker(item, snapshot) for role, item in workers.items()}
    scopes = {"controller": snapshot["write_scope"]}
    scope = dict(scopes["controller"])
    for role, (_, other, _, _) in records.items():
        scopes[role] = other["write_scope"]
        _require(not scope.keys() & scopes[role].keys(), "overlapping write scopes")
        scope.update(scopes[role])
    receipt = {
        "format": FORMAT, "task_id": task_id, "task_sha256": task_sha256, "dependencies": dependencies,
        "source_head": source["source_head"], "head_tree": source["head_tree"],
        "index_tree_sha256": source["index_tree_sha256"], "base_manifest_sha256": dw._digest(base[0]),
        "base_modes_sha256": dw._digest(base[1]), "controller_run_id": snapshot["run_id"],
        "controller_snapshot_sha256": dw._digest(snapshot), "controller_source_sha256": dw._digest(source),
        "controller": _describe(base, controller, scopes["controller"]), "workers": {},
    }
    sides = {"controller": controller}
    candidate = controller
    for role, item in workers.items():
        _check_start(role, workers, records, dependencies)
        delivery, _, _, result = records[role]
        sides[role] = _replace(base, result, scopes[role])
        candidate = _replace(candidate, result, scopes[role])
        receipt["workers"][role] = _describe(base, sides[role], scopes[role]) | {
            "round": item.round, "run_id": item.delivery.run_id, "receipt_sha256": item.delivery.receipt_sha256,
            "snapshot_sha256": delivery["snapshot_receipt_sha256"], "task_sha256": delivery["task_sha256"],
            "delivery_patch_sha256": delivery["patch_sha256"]}
    sides["candidate"] = candidate
    receipt["candidate"] = _describe(base, candidate, scope)
    return receipt, sides, records


def _details(receipt, role):
    return receipt["workers"][role] if role in WORKERS else receipt[role]


@da._receipt_errors
def verify_team_candidate(sealed):
    """Verify using only SealedTeamCandidate(archive_path, trusted_receipt_sha256)."""
    _require(isinstance(sealed, SealedTeamCandidate) and valid_id(SHA256, sealed.receipt_sha256),
             "external receipt hash required")
    root = dw._directory(sealed.path)
    expected = {RECEIPT, "SEALED", *TREES, *WORKERS, *review.CONTROLS, *PATCHES.values(),
                *(role + ".manifest.json" for role in TREES)}
    _require({p.name for p in root.iterdir()} == expected, "incomplete or extra entries")
    raw = review._read(root, RECEIPT)
    _require(dw._hash(raw) == sealed.receipt_sha256
             and review._document(root, "SEALED") == {"receipt_sha256": sealed.receipt_sha256}, "seal mismatch")
    saved = da._json(raw, canonical=True)
    snapshot = review._document(root, "controller.snapshot.json")
    source = review._document(root, "controller.source.json")
    workers = []
    for role in WORKERS:
        row = saved["workers"][role]
        delivery = da.SealedDelivery(row["run_id"], root / role, row["receipt_sha256"])
        workers.append(dw.OverlaySource(role, row["round"], delivery))
    limits = dw._limits(snapshot["limits"])
    base = review._tree(root / "base", limits, snapshot["modes"])
    controller = review._tree(root / "controller", limits, base[1])
    receipt, sides, _ = _project(saved["task_id"], saved["task_sha256"], snapshot, source, base, controller,
                                 _participants(workers, snapshot["run_id"]), _dependencies(saved["dependencies"]))
    _require(review._tree(root / "candidate", limits, sides["candidate"][1]) == sides["candidate"],
             "candidate is not the disjoint union")
    for role in TREES:
        manifest = base[0] if role == "base" else sides[role][0]
        _require(review._read(root, role + ".manifest.json") == dw.canonical(manifest), "manifest mismatch")
    for role, name in PATCHES.items():
        _details(receipt, role)["patch_sha256"] = dw._hash(review._read(root, name, da.MIB))
    _require(dw.canonical(receipt) == raw, "team receipt mismatch")
    return receipt


def _layout(controller, workers, records, archive_root):
    storage = dw._outside(archive_root)
    paths = [dw._directory(controller.repo), dw._outside(controller.control),
             dw._outside(controller.workspace), storage]
    paths.extend(dw._outside(item.delivery.path) for item in workers.values())
    # Worker workspaces are disposable. Compare the recorded paths without opening them.
    paths.extend(Path(other["workspace_path"]) for _, other, _, _ in records.values())
    for i, path in enumerate(paths):
        for previous in paths[:i]:
            _require(not path.is_relative_to(previous) and not previous.is_relative_to(path), "overlapping roots")
    _require(dw.TRUSTED_GIT and not any(Path(dw.TRUSTED_GIT).resolve().is_relative_to(p)
                                        for p in [*paths, controller.runs_root]), "unsafe Git executable")
    return storage


def _materialize(destination, side, original, overrides, limits):
    """Read only the owner's file, verifying it against the projected manifest."""
    destination.mkdir()
    manifest, modes = side
    for path, entry in manifest["files"].items():
        raw = review._read(overrides.get(path, original), path, limits.max_file_bytes)
        _require(dw._entry(raw) == entry, "staging input changed")
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(target, raw)
        if os.name != "nt":
            target.chmod(0o755 if modes[path] == "100755" else 0o644)
    _require(review._tree(destination, limits, modes) == side, "staged tree mismatch")


def _stage(temp, controller, snapshot, source, base, workers, records, sides, receipt):
    pending = temp / "archive"
    pending.mkdir()
    limits = dw._limits(snapshot["limits"])
    da._copy(controller.control / "base", pending / "base", *base, limits)
    da._copy(controller.workspace, pending / "controller", *sides["controller"], limits)
    roots = {"controller": pending / "controller", "candidate": pending / "candidate"}
    overrides = {}
    for role, item in workers.items():
        delivery, other, _, _ = records[role]
        review._copy_worker(item.delivery, delivery, pending / role)
        owned = {p: pending / role / "candidate" for p in other["write_scope"]}
        # Project a cumulative Worker-only tree just for its original-relative patch.
        roots[role] = temp / role
        _materialize(roots[role], sides[role], pending / "base", owned, limits)
        overrides.update(owned)
    _materialize(roots["candidate"], sides["candidate"], roots["controller"], overrides, limits)
    changes = {role: _details(receipt, role)["changes"] for role in roots}
    patches = review._build_patches(temp, pending / "base", base, sides, roots, changes)
    for role, patch in patches.items():
        _details(receipt, role)["patch_sha256"] = dw._hash(patch)
        atomic_write(pending / PATCHES[role], patch)
    for role in TREES:
        manifest = base[0] if role == "base" else sides[role][0]
        atomic_write(pending / (role + ".manifest.json"), dw.canonical(manifest))
    atomic_write(pending / "controller.snapshot.json", dw.canonical(snapshot))
    atomic_write(pending / "controller.source.json", dw.canonical(source))
    return pending


@da._receipt_errors
def seal_team_candidate(controller, workers, *, dependencies, task_id, task_sha256, archive_root):
    """Seal once at archive_root/task_id, returning a SealedTeamCandidate.

    workers is a pair of delegate_workspace.OverlaySource objects. Pass e.g.
    {"worker-2": ["worker-1"]} for downstream -> upstream, or {} for peers.
    Each task hash in the Worker receipts belongs to that Worker's own round.
    Invalid evidence raises LedgerError, including StaleUpstreamError for a
    mismatched dependency. Filesystem failures may propagate as OSError.
    """
    review._task(task_id, task_sha256)
    _require(isinstance(controller, dw.SnapshotBinding), "controller snapshot required")
    participants = _participants(workers, controller.run_id)
    edges = _dependencies(dependencies)
    snapshot, source, manifest = dw._load(controller)
    limits = dw._limits(snapshot["limits"])
    base = (manifest, snapshot["modes"])
    current = review._tree(controller.workspace, limits, base[1])
    receipt, sides, records = _project(task_id, task_sha256, snapshot, source, base, current, participants, edges)
    storage = _layout(controller, participants, records, archive_root)

    def check_inputs():
        _require(_participants(workers, controller.run_id) == participants and _dependencies(dependencies) == edges,
                 "team inputs changed")
        _require(dw.check_source(controller) == source
                 and review._tree(controller.control / "base", limits, base[1]) == base
                 and review._tree(controller.workspace, limits, base[1]) == current, "controller inputs changed")
        for role, item in participants.items():
            _require(review._worker(item.delivery) == records[role][0], "Worker delivery changed")

    check_inputs()
    storage.mkdir(parents=True, exist_ok=True)
    final = storage / task_id
    # Random temporary storage makes even an abandoned partial copy harmless.
    # Recompute the expected receipt from the inputs, never from a local marker.
    with TemporaryDirectory(dir=storage, prefix=".pending-") as temporary:
        pending = _stage(Path(temporary), controller, snapshot, source, base, participants, records, sides, receipt)
        digest = dw._digest(receipt)
        sealed = SealedTeamCandidate(final, digest)
        if os.path.lexists(final):
            verify_team_candidate(sealed)
            check_inputs()
            return sealed
        check_inputs()
        atomic_write(pending / RECEIPT, dw.canonical(receipt))
        atomic_write(pending / "SEALED", dw.canonical({"receipt_sha256": digest}))
        verify_team_candidate(SealedTeamCandidate(pending, digest))
        check_inputs()
        _require(not os.path.lexists(final), "destination appeared during publication")
        pending.rename(final)
    return sealed
