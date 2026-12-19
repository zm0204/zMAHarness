"""Offline work graph and integration gate for isolated directory snapshots.

The host supplies vetted regular files, stable snapshot and request digests, and
verified deliveries. Scope roots here are scheduling locks. Expand them to the
exact approved files/actions in the host before granting any access. Always
recheck the reviewed preimages atomically at integration. No filesystem access.
"""
from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import re
from types import MappingProxyType
import unicodedata


def digest(value):
    """Fingerprint public, immutable request/receipt data using canonical JSON."""
    def encode(obj):
        return sorted(obj) if type(obj) is frozenset else asdict(obj)

    return sha256(json.dumps(value, default=encode, sort_keys=True, ensure_ascii=False,
                             allow_nan=False, separators=(",", ":")).encode()).hexdigest()


def require_digest(value):
    if type(value) is not str or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("expected a SHA-256 digest")


def identifier(value):
    if type(value) is not str or not re.fullmatch("[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value):
        raise ValueError("invalid identifier")


def items(values, kind):
    if type(values) is not tuple or any(type(v) is not kind for v in values):
        raise ValueError(f"expected an immutable tuple of {kind.__name__}")


# Mirror directory-v1's lexical exclusions without importing its Git/OS probes.
_PRIVATE = frozenset("""
    .git .aws .ssh .gnupg .codex .antigravity .netrc .npmrc .pypirc auth.json
    harness.local.toml models.local.toml local.json id_rsa id_ed25519 id_ecdsa id_dsa
    .claude .mcp.json .agents .agent .gemini gemini.md .cursor .windsurf .cursorrules
    .windsurfrules .cursorignore .cursorindexingignore .windsurfignore mcp.json
""".split())
_SECRET = re.compile(r"(?:^|[._-])(?:secrets?|credentials?|api[_-]?keys?|access[_-]?tokens?)(?:[._-]|$)")


def path_key(path):
    """Portable comparison only. A folded name must never broaden a grant."""
    if (type(path) is not str or not 0 < len(path) <= 1024
            or any(c in '\\:*?"<>|%#[]@!$&\'()+,;=' or unicodedata.category(c).startswith("C")
                   for c in path)):
        raise ValueError("unsafe snapshot path")
    key = unicodedata.normalize("NFC", unicodedata.normalize("NFC", path).casefold())
    for part in key.split("/"):
        stem = part.partition(".")[0].rstrip(" ")
        if (not part or part.endswith((".", " ")) or part in _PRIVATE
                or re.fullmatch(r"con|prn|aux|nul|(?:com|lpt)[0-9¹²³]", stem)
                or re.fullmatch(r"\.?git~[0-9]+(?:\..*)?|(?:agents|claude).*\.md", part)
                or part.startswith(".env") or _SECRET.search(part)
                or part.endswith((".pem", ".key", ".p12", ".pfx", ".kdbx", ".sqlite", ".sqlite3", ".db"))):
            raise ValueError("unsafe snapshot component")
    return key


def _contains(root, path):
    return root == path or path.startswith(root + "/")


def _roots(paths):
    items(paths, str)
    keys = set()
    for key in sorted(map(path_key, paths)):
        if key in keys or any(parent in keys for parent in _parents(key)):
            raise ValueError("duplicate or nested scope")
        keys.add(key)


def _parents(path):
    while "/" in path:
        path = path.rsplit("/", 1)[0]
        yield path


@dataclass(frozen=True)
class Job:
    name: str
    owner: str
    request_sha256: str  # Includes task, exact target, effort, recipient and approved actions.
    depends: tuple[str, ...] = ()
    writes: tuple[str, ...] = ()
    reads: tuple[str, ...] = ()

    def __post_init__(self):
        identifier(self.name)
        identifier(self.owner)
        require_digest(self.request_sha256)
        items(self.depends, str)
        if len(set(self.depends)) != len(self.depends):
            raise ValueError("repeated dependency")
        _roots(self.writes)
        _roots(self.reads)


@dataclass(frozen=True)
class Conflict:
    kind: str
    jobs: tuple[str, ...]
    paths: tuple[str, ...]


class Overlap(ValueError):
    def __init__(self, conflict):
        self.conflict = conflict
        super().__init__(f"concurrent write scopes overlap: {conflict}")


def _intersections(entries):
    """Join like paths and their ancestors, avoiding pairwise disjoint scans."""
    by_path = defaultdict(list)
    for entry in sorted(entries):
        key = entry[0]
        for prefix in (key, *_parents(key)):
            for previous in by_path.get(prefix, ()):
                yield previous, entry
        by_path[key].append(entry)


@dataclass(frozen=True)
class Plan:
    controller: str
    workers: tuple[str, ...]
    jobs: tuple[Job, ...]
    snapshot_sha256: str
    integrator: str | None = None

    def __post_init__(self):
        identifier(self.controller)
        require_digest(self.snapshot_sha256)
        items(self.workers, str)
        items(self.jobs, Job)
        for name in self.workers:
            identifier(name)
        members = (self.controller, *self.workers)
        if not self.workers or len(set(members)) != len(members) or not self.jobs:
            raise ValueError("expected distinct participants and a nonempty graph")
        if self.integrator is None:
            object.__setattr__(self, "integrator", self.controller)
        if self.integrator not in members:
            raise ValueError("unknown integrator")
        jobs = {j.name: j for j in self.jobs}
        if len(jobs) != len(self.jobs) or any(j.owner not in members for j in self.jobs):
            raise ValueError("duplicate job or unknown participant")

        # Kahn traversal with ancestor bitsets also covers very deep graphs.
        children = defaultdict(list)
        pending = {j.name: len(j.depends) for j in self.jobs}
        for job in self.jobs:
            for parent in job.depends:
                if parent not in jobs:
                    raise ValueError("unknown dependency")
                children[parent].append(job.name)
        ready = deque(name for name, count in pending.items() if not count)
        bits = {}
        ancestors = dict.fromkeys(jobs, 0)
        while ready:
            name = ready.popleft()
            bits[name] = 1 << len(bits)
            for child in children[name]:
                ancestors[child] |= ancestors[name] | bits[name]
                pending[child] -= 1
                if not pending[child]:
                    ready.append(child)
        if len(bits) != len(jobs):
            raise ValueError("dependency cycle")
        object.__setattr__(self, "order", tuple(bits))
        object.__setattr__(self, "by_name", MappingProxyType(jobs))
        object.__setattr__(self, "_bits", MappingProxyType(bits))
        object.__setattr__(self, "_ancestors", MappingProxyType(ancestors))
        scopes = ((path_key(p), j.name, p) for j in self.jobs for p in j.writes)
        for (_, left, a), (_, right, b) in _intersections(scopes):
            if not self.ordered(left, right):
                raise Overlap(Conflict("write_overlap", (left, right), (a, b)))

    def ordered(self, left, right):
        return bool(self._ancestors[left] & self._bits[right] or self._ancestors[right] & self._bits[left])


@dataclass(frozen=True)
class Change:
    """None denotes verified absence (create/delete), never an unknown digest."""
    path: str
    before: str | None
    after: str | None

    def __post_init__(self):
        path_key(self.path)
        if self.before is not None:
            require_digest(self.before)
        if self.after is not None:
            require_digest(self.after)
        if self.before == self.after:
            raise ValueError("empty change")


def check_changes(job, changes):
    items(changes, Change)
    _roots(tuple(c.path for c in changes))
    for change in changes:
        if not any(_contains(root, change.path) for root in job.writes):
            raise ValueError("change outside approved scope")


@dataclass(frozen=True)
class Resolution:
    integrator: str
    review_sha256: str
    reason: str
    changes: tuple[Change, ...] = ()
    keep_current: tuple[str, ...] = ()


@dataclass(frozen=True)
class Review:
    """Only a ready review exposes edits. Bind resolutions to this exact review."""
    review_sha256: str
    conflicts: tuple[Conflict, ...]
    edits: tuple[Change, ...] | None

    @property
    def ready(self):
        return self.edits is not None


def review_changes(plan, deliveries, current, resolution=None):
    """Check already accepted {job: (receipt_sha256, changes)} against live files.

    current must include every edited path, even confirmed absences, and all
    existing files that may collide with them in the vetted snapshot. A resolution
    must account for each disputed path exactly once, keep or replace, using
    current preimages. A missing, stale or extra resolution is never applied.
    """
    if set(deliveries) != set(plan.order):
        raise ValueError("incomplete deliveries")
    chains = defaultdict(list)
    entries = []
    for name in plan.order:
        receipt, changes = deliveries[name]
        require_digest(receipt)
        job = plan.by_name[name]
        check_changes(job, changes)
        for path in job.reads:
            entries.append((path_key(path), name, path, "read"))
        for change in changes:
            chains[change.path].append((name, change))
            entries.append((path_key(change.path), name, change.path, "write"))
    if not chains.keys() <= current.keys():
        raise ValueError("missing current preimage")
    live = dict(current)
    for path, value in live.items():
        path_key(path)
        if value is not None:
            require_digest(value)
    _roots(tuple(path for path, value in live.items() if value is not None))
    # An out-of-scope live alias cannot be waived by a conflict resolution.
    relevant = ((path_key(p), p) for p, value in live.items() if value is not None or p in chains)
    for (_, left), (_, right) in _intersections(relevant):
        if left not in chains or right not in chains:
            raise ValueError("collision with unapproved live path")
    binding = digest((plan, deliveries, live))
    conflicts = []
    for (_, left, a, first), (_, right, b, second) in _intersections(entries):
        if left == right or first == second == "read":
            continue
        if first == second == "write":
            if a != b:
                conflicts.append(Conflict("path_collision", (left, right), (a, b)))
        elif not plan.ordered(left, right):
            conflicts.append(Conflict("read_write_race", (left, right), (a if first == "write" else b,)))

    for path, chain in chains.items():
        previous = live[path]
        for i, (name, change) in enumerate(chain):
            if change.before != previous:
                jobs = (chain[i - 1][0], name) if i else (name,)
                conflicts.append(Conflict("divergent_edit" if i else "stale_base", jobs, (path,)))
            previous = change.after

    disputed = {p for issue in conflicts for p in issue.paths}
    if disputed and resolution is None:
        return Review(binding, tuple(conflicts), None)
    edits = [Change(path, live[path], chain[-1][1].after)
             for path, chain in chains.items()
             if path not in disputed and live[path] != chain[-1][1].after]
    if resolution is not None:
        if (not disputed or type(resolution) is not Resolution or resolution.integrator != plan.integrator
                or resolution.review_sha256 != binding or type(resolution.reason) is not str
                or not resolution.reason.strip()):
            raise ValueError("invalid or stale integrator decision")
        items(resolution.changes, Change)
        items(resolution.keep_current, str)
        covered = (*resolution.keep_current, *(c.path for c in resolution.changes))
        if set(covered) != disputed or len(covered) != len(disputed):
            raise ValueError("resolve exactly the disputed paths")
        if any(c.before != live[c.path] for c in resolution.changes):
            raise ValueError("integrator preimage mismatch")
        edits.extend(resolution.changes)

    # File/directory or case-alias transitions require a new, unambiguous snapshot.
    final = live | {change.path: change.after for change in edits}
    _roots(tuple(p for p, value in final.items() if value is not None))
    _roots(tuple(c.path for c in edits))
    return Review(binding, tuple(conflicts), tuple(edits))
