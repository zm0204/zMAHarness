"""Build a disjoint three-party candidate from pinned, accepted deliveries.

The caller supplies the latest accepted OverlaySource for each Worker and
retains the returned receipt hash. This layer cannot establish authorization
or acceptance. A confirmation proves only that the specified snapshot has
the expected inputs and its workspace matches its start. The ledger must
establish that the Run actually completed normally.
Only seal_team_candidate needs the live source and Git.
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


@dataclass(frozen=True)
class WorkerConfirmation:
    """A later no-edit Run, identified by its controller-pinned snapshot."""
    participant: str
    round: int
    snapshot: dw.SnapshotBinding


@dataclass(frozen=True)
class _ConfirmationEvidence:
    round: int
    snapshot: dict
    base: dict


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


def _confirmation_bindings(confirmations):
    _require(isinstance(confirmations, (list, tuple)) and len(confirmations) <= len(WORKERS),
             "expected a list of confirmations")
    bindings = {}
    for item in confirmations:
        _require(isinstance(item, WorkerConfirmation) and item.participant in WORKERS
                 and item.participant not in bindings and isinstance(item.snapshot, dw.SnapshotBinding)
                 and valid_id(SHA256, item.snapshot.receipt_sha256), "invalid or duplicate confirmation")
        bindings[item.participant] = item
    return {role: bindings[role] for role in WORKERS if role in bindings}


def _live_confirmations(bindings):
    proofs = {}
    for role, item in bindings.items():
        binding = item.snapshot
        snapshot, _, base = dw._load(binding)
        # The controller's live source check covers the identical source manifest
        # and repository identity required by _check_confirmation.
        for root in (binding.control / "base", binding.workspace):
            dw._check_copy(root, snapshot["limits"], base, snapshot["modes"])
        proofs[role] = _ConfirmationEvidence(item.round, snapshot, base)
    return proofs


def _archived_confirmations(root, rows):
    _require(isinstance(rows, list) and 0 < len(rows) <= len(WORKERS), "invalid confirmation list")
    folder = dw._directory(root / "confirmations")
    proofs = {}
    for row in rows:
        role = row["participant"]
        _require(role in WORKERS and role not in proofs, "invalid or duplicate confirmation")
        path = dw._directory(folder / role)
        _require({p.name for p in path.iterdir()} == {"snapshot.receipt.json", "workspace"},
                 "incomplete or extra confirmation entries")
        snapshot = review._document(path, "snapshot.receipt.json")
        _require(dw._digest(snapshot) == row["snapshot_receipt_sha256"], "confirmation receipt mismatch")
        # The unchanged workspace also represents the complete snapshot base.
        base, modes = review._tree(path / "workspace", snapshot["limits"], snapshot["modes"])
        _require(modes == snapshot["modes"], "confirmation modes changed")
        proofs[role] = _ConfirmationEvidence(row["round"], snapshot, base)
    _require({p.name for p in folder.iterdir()} == proofs.keys(), "unexpected confirmation directory")
    return proofs


def _worker(item, snapshot, expected_source):
    sealed = item.delivery
    delivery = review._worker(sealed)
    other = review._document(sealed.path, "snapshot.receipt.json")
    origin = review._document(sealed.path, "source.manifest.json")
    base = review._document(sealed.path, "base.manifest.json")
    final = review._document(sealed.path, "candidate.manifest.json")
    dw._validate_overlay(other, origin, base)
    _require(other["run_id"] == sealed.run_id and other["repo_path"] == snapshot["repo_path"]
             and other["repo_identity"] == snapshot["repo_identity"]
             and other["source_manifest_sha256"] == dw._digest(expected_source)
             and delivery["source_head"] == origin["source_head"]
             and delivery["snapshot_receipt_sha256"] == dw._digest(other)
             and delivery["source_manifest_sha256"] == dw._digest(origin)
             and delivery["base_manifest_sha256"] == dw._digest(base), "different Worker origin or snapshot")
    # Validate the latest round against its own start before projecting cumulative edits.
    dw._validate_delivery_changes(other, delivery, base, final)
    return delivery, other, (base, other["modes"]), (final, delivery["candidate_modes"])


def _owned(snapshot, role):
    return {p for p, f in snapshot.get("overlay_files", {}).items() if f["participant"] == role}


def _matches_overlay(snapshot, base, item, record):
    role = item.participant
    pin = {"participant": role, "round": item.round, "run_id": item.delivery.run_id,
           "receipt_sha256": item.delivery.receipt_sha256}
    _, other, _, result = record
    paths = other["write_scope"].keys()
    return (pin in snapshot.get("overlay_sources", []) and _owned(snapshot, role) == paths
            and all(base["files"][p] == result[0]["files"][p] and snapshot["modes"][p] == result[1][p]
                    for p in paths))


def _check_confirmation(role, proof, workers, records, parents, source, used_runs):
    snapshot = proof.snapshot
    original = records[role][1]
    dw._validate_overlay(snapshot, source, proof.base)
    _require(type(proof.round) is int and proof.round > workers[role].round
             and snapshot["run_id"] not in used_runs, "invalid confirmation round or Run")
    used_runs.add(snapshot["run_id"])
    _require(all(snapshot[k] == original[k] for k in ("repo_path", "repo_identity", "read_scope", "write_scope")),
             "confirmation origin or scope mismatch")
    for parent in parents:
        if not _matches_overlay(snapshot, proof.base, workers[parent], records[parent]):
            raise StaleUpstreamError(role, parent)
    _require(_matches_overlay(snapshot, proof.base, workers[role], records[role])
             and len(snapshot["overlay_sources"]) == 1 + len(parents), "incorrect confirmation sources")
    return {"participant": role, "round": proof.round, "run_id": snapshot["run_id"],
            "snapshot_receipt_sha256": dw._digest(snapshot)}


def _check_start(role, workers, records, dependencies, confirmed):
    _, snapshot, start, _ = records[role]
    sources = {s["participant"]: s for s in snapshot.get("overlay_sources", [])}
    parents = dependencies[role]
    _require(sources.keys() <= {role, *parents}, "unrelated overlay")
    own = sources.get(role)
    if own:
        _require(own["round"] < workers[role].round and own["run_id"] != workers[role].delivery.run_id
                 and _owned(snapshot, role) == snapshot["write_scope"].keys(),
                 "invalid previous round")
    for parent in parents:
        upstream = workers[parent]
        if _matches_overlay(snapshot, start[0], upstream, records[parent]):
            continue
        # Only the freshness of an older upstream can be superseded. The
        # delivered base must still match its own file pins and full scopes.
        old = sources.get(parent)
        if not (confirmed and old and old["round"] < upstream.round
                and old["run_id"] != upstream.delivery.run_id
                and old["receipt_sha256"] != upstream.delivery.receipt_sha256
                and _owned(snapshot, parent) == records[parent][1]["write_scope"].keys()):
            raise StaleUpstreamError(role, parent)


def _replace(base, side, paths):
    files = base[0]["files"] | {p: side[0]["files"][p] for p in paths}
    return {"files": files}, base[1] | {p: side[1][p] for p in paths}


def _describe(base, side, scope):
    return {"manifest_sha256": dw._digest(side[0]), "modes": side[1],
            "changes": review._changes(base, side, scope)}


def _project(task_id, task_sha256, snapshot, source, base, controller, workers, dependencies, proofs,
             acceptance_only=(), worker_baseline=None):
    """The same computation runs against live inputs and the detached archive."""
    review._task(task_id, task_sha256)
    dw._validate_overlay(snapshot, source, base[0])
    _require("overlay_sources" not in snapshot and snapshot["modes"] == base[1], "invalid controller base")
    visible = source
    if acceptance_only:
        hidden = set(acceptance_only)
        _require(len(hidden) == len(acceptance_only) and hidden <= set(snapshot["read_scope"]),
                 "invalid independent acceptance scope")
        # A hidden directory can contribute an extra .gitignore to the full source.
        # Pin the smaller fingerprint too and require every visible record to match.
        origin = review._document(workers[WORKERS[0]].delivery.path, "source.manifest.json")
        visible = source | dict(files={p: v for p, v in source["files"].items() if p not in hidden},
                                ignore_rules_sha256=origin["ignore_rules_sha256"])
        _require(dw._digest(visible) == worker_baseline, "different approved Worker baseline")
    records = {role: _worker(item, snapshot, visible) for role, item in workers.items()}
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
    if acceptance_only:
        receipt.update(acceptance_only=sorted(acceptance_only), worker_baseline=worker_baseline)
    sides = {"controller": controller}
    candidate = controller
    used_runs = {snapshot["run_id"], *(item.delivery.run_id for item in workers.values())}
    for _, other, _, _ in records.values():
        used_runs.update(pin["run_id"] for pin in other.get("overlay_sources", []))
    for role, item in workers.items():
        if role in proofs:
            row = _check_confirmation(role, proofs[role], workers, records, dependencies[role], visible, used_runs)
            receipt.setdefault("confirmations", []).append(row)
        _check_start(role, workers, records, dependencies, role in proofs)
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
    raw = review._read(root, RECEIPT)
    _require(dw._hash(raw) == sealed.receipt_sha256
             and review._document(root, "SEALED") == {"receipt_sha256": sealed.receipt_sha256}, "seal mismatch")
    saved = da._json(raw, canonical=True)
    if "confirmations" in saved:
        expected.add("confirmations")
    _require({p.name for p in root.iterdir()} == expected, "incomplete or extra entries")
    proofs = _archived_confirmations(root, saved["confirmations"]) if "confirmations" in saved else {}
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
                                 _participants(workers, snapshot["run_id"]), _dependencies(saved["dependencies"]), proofs,
                                 saved.get("acceptance_only", ()), saved.get("worker_baseline"))
    _require(review._tree(root / "candidate", limits, sides["candidate"][1]) == sides["candidate"],
             "candidate is not the disjoint union")
    for role in TREES:
        manifest = base[0] if role == "base" else sides[role][0]
        _require(review._read(root, role + ".manifest.json") == dw.canonical(manifest), "manifest mismatch")
    for role, name in PATCHES.items():
        _details(receipt, role)["patch_sha256"] = dw._hash(review._read(root, name, da.MIB))
    _require(dw.canonical(receipt) == raw, "team receipt mismatch")
    return receipt


def _layout(controller, workers, records, archive_root, bindings):
    storage = dw._outside(archive_root)
    paths = [dw._directory(controller.repo), dw._outside(controller.control),
             dw._outside(controller.workspace), storage]
    paths.extend(dw._outside(item.delivery.path) for item in workers.values())
    for item in bindings.values():
        paths.extend((dw._outside(item.snapshot.control), dw._outside(item.snapshot.workspace)))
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


def _copy_confirmations(pending, bindings, proofs):
    for role, proof in proofs.items():
        folder = pending / "confirmations" / role
        folder.mkdir(parents=True)
        atomic_write(folder / "snapshot.receipt.json", dw.canonical(proof.snapshot))
        da._copy(bindings[role].snapshot.workspace, folder / "workspace", proof.base,
                 proof.snapshot["modes"], dw._limits(proof.snapshot["limits"]))


@da._receipt_errors
def seal_team_candidate(controller, workers, *, dependencies, task_id, task_sha256, archive_root, confirmations=(),
                        acceptance_only=(), worker_baseline=None):
    """Seal once at archive_root/task_id, returning a SealedTeamCandidate.

    workers is a pair of delegate_workspace.OverlaySource objects. Pass e.g.
    {"worker-2": ["worker-1"]} for downstream -> upstream, or {} for peers.
    Each task hash in the Worker receipts belongs to that Worker's own round.
    Optionally supply one WorkerConfirmation per Worker whose later snapshot
    includes its own delivery and all current upstream deliveries unchanged.
    The caller must independently check normal Run completion in the ledger.
    Invalid evidence raises LedgerError, including StaleUpstreamError for a
    mismatched dependency. Filesystem failures may propagate as OSError.
    """
    review._task(task_id, task_sha256)
    _require(isinstance(controller, dw.SnapshotBinding), "controller snapshot required")
    participants = _participants(workers, controller.run_id)
    edges = _dependencies(dependencies)
    bindings = _confirmation_bindings(confirmations)
    proofs = _live_confirmations(bindings)
    snapshot, source, manifest = dw._load(controller)
    limits = dw._limits(snapshot["limits"])
    base = (manifest, snapshot["modes"])
    current = review._tree(controller.workspace, limits, base[1])
    receipt, sides, records = _project(task_id, task_sha256, snapshot, source, base, current,
                                       participants, edges, proofs, acceptance_only, worker_baseline)
    storage = _layout(controller, participants, records, archive_root, bindings)

    def check_inputs():
        _require(_participants(workers, controller.run_id) == participants and _dependencies(dependencies) == edges
                 and _confirmation_bindings(confirmations) == bindings, "team inputs changed")
        _require(dw.check_source(controller) == source
                 and review._tree(controller.control / "base", limits, base[1]) == base
                 and review._tree(controller.workspace, limits, base[1]) == current, "controller inputs changed")
        for role, item in participants.items():
            _require(review._worker(item.delivery) == records[role][0], "Worker delivery changed")
        _require(_live_confirmations(bindings) == proofs, "confirmation changed")

    check_inputs()
    storage.mkdir(parents=True, exist_ok=True)
    final = storage / task_id
    # Random temporary storage makes even an abandoned partial copy harmless.
    # Recompute the expected receipt from the inputs, never from a local marker.
    with TemporaryDirectory(dir=storage, prefix=".pending-") as temporary:
        pending = _stage(Path(temporary), controller, snapshot, source, base, participants, records, sides, receipt)
        _copy_confirmations(pending, bindings, proofs)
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
