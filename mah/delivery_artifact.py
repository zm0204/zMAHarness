"""Trusted offline collection; no Adapter, database or CLI wiring.

ExecutionBinding hashes come from the controller, never from Worker JSON. The
controller must observe a contained process tree; the delivery service owns that launcher/wiring.
Adversarial handle replacement remains deferred by spec §9.
"""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from time import sleep
from datetime import datetime, timezone
from hashlib import sha256
from functools import wraps
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Thread

from . import delegate_workspace as dw
from .atomic_io import atomic_write

MIB = 1024 * 1024
COLLECTOR_VERSION = "directory-v1-c2-1"
EVIDENCE_FILES = ("invocation.json", "capture.json", "result.json", "DONE", "process.receipt.json", "task.md")
DIFF_OPTIONS = ("--no-ext-diff", "--no-textconv", "--no-renames", "--full-index",
                "--diff-algorithm=myers", "--no-indent-heuristic", "--no-color",
                "--unified=3", "--src-prefix=a/", "--dst-prefix=b/", "--no-relative")


@dataclass(frozen=True)
class DeliveryLimits:
    max_changed_paths: int = 20
    max_changed_lines: int = 2000
    max_patch_bytes: int = MIB
    max_after_file_bytes: int = MIB
    max_after_total_bytes: int = 5 * MIB


@dataclass(frozen=True)
class ExecutionBinding:
    """Expected hashes of controller-owned Run evidence, saved outside Worker cwd."""
    invocation_sha256: str
    capture_sha256: str
    result_sha256: str
    done_sha256: str
    process_sha256: str


@dataclass(frozen=True)
class SealedDelivery:
    run_id: str
    path: Path
    receipt_sha256: str


INTEGRATION_ID = "integrated-" + "0" * 32
PATCH_TOO_LARGE = "補丁大小超過上限"


def _windows_units(path):
    return len(str(path).encode("utf-16-le")) // 2


def _long_paths_enabled():
    import ctypes
    return bool(getattr(ctypes.windll.ntdll, "RtlAreLongPathsEnabled", lambda: False)())


def _state_limit(run_id, paths, *, modules=False, long_paths=False, team=None, joint=None):
    # Git for Windows can still be limited even if Python supports long paths.
    root = Path("runs") / run_id
    stores = [root / "collector" / "c2-xxxxxxxx" / "roundtrip" / "objects.git"]
    if team:
        review = Path("team") / ("task-" + team) / "reviews" / ("0" * 32) / ".pending-xxxxxxxx"
        stores.append(review / "tmpxxxxxxxx" / "controller" / "objects.git")
    if joint:
        review = Path("joint") / ("pair-" + joint) / "review-archive" / ("0" * 32)
        stores.append(review / "tmpxxxxxxxx" / "controller" / "objects.git")
    # Even with extended file paths, keep Git's working and init directories
    # within the legacy directory budget. Account for the state separator too.
    longest = max(map(_windows_units, stores))
    if long_paths:
        return 247 - 1 - longest
    pack = "pack-" + "0" * 40 + ".pack"
    suffix = longest + 1 + _windows_units(Path("objects") / "pack" / pack)
    pending = root / ".pending" / ("delivery-" + run_id)
    targets = [pending / "evidence" / "process.receipt.json", pending / "delivery.receipt.json",
               root / "verification" / ("0" * 64) / "verification.receipt.json"]
    targets.extend(pending / "candidate" / p for p in paths if isinstance(p, str))
    if team or joint:
        archive = review / "archive" if team else review / (".pending-" + joint)
        worker = archive / ("worker-1" if team else "worker")
        targets.append(worker / "evidence" / "process.receipt.json")
        targets.extend(worker / "candidate" / p for p in paths if isinstance(p, str))
    if modules:
        targets.append(root / "checks" / ("0" * 32 + ".pending") / "reports" / ("0" * 64 + ".sarif"))
    suffix = max(suffix, max(map(_windows_units, targets)) + len(".0123456789abcdef.tmp"))
    return 259 - 1 - suffix  # MAX_PATH minus NUL and the separator after state_dir


def check_state_path(state, paths=(), *, run_id=INTEGRATION_ID, modules=False, team=None, joint=None):
    if os.name != "nt":
        return
    limit = _state_limit(run_id, paths, modules=modules, long_paths=_long_paths_enabled(), team=team, joint=joint)
    size = _windows_units(os.path.abspath(state))
    if size > limit:
        raise dw.LedgerError(2, f"Windows 狀態資料夾路徑目前長度 {size}，上限 {limit}（UTF-16 單位）。"
                               "請將設定檔 [paths] 的 state_dir 改到較短的本機路徑，或縮短專案內的相對路徑。")


def _fail(reason):
    dw._fail("Delivery: " + reason)


class LineLimit(dw.LedgerError):
    """Too many changed lines. The message names the files, since the total alone does not say what to do."""


def line_endings(original, raw, deleted):
    """"only" when nothing but the line endings changed, "likely" when every old line was replaced, else None."""
    if original != raw and original.replace(b"\r\n", b"\n") == raw.replace(b"\r\n", b"\n"):
        return "only"
    lines = dw._entry(original)["lines"]
    if deleted >= lines > 1 and (lines >= 10 or (b"\r\n" in original) != (b"\r\n" in raw)):
        return "likely"
    return None


def describe_lines(rows, shown=20):
    """The largest changes first, with what looks like a mere change of line endings, and what to do about that."""
    marks = dict(only="（只有換行格式改變）", likely="（整份都變了，可能是換行格式改變）")
    ordered = sorted(rows, key=lambda row: -(row.get("added_lines", 0) + row.get("deleted_lines", 0)))
    text = "；".join(f"{row['path'] if row['path'].isprintable() else ascii(row['path'])} +{row.get('added_lines', '?')} "
                    f"−{row.get('deleted_lines', '?')}{marks.get(row.get('line_endings'), '')}" for row in ordered[:shown])
    return text + (f"；另有 {len(rows) - shown} 個檔案" if len(rows) > shown else ""), (
        "。先把換行格式改回原本的樣子（CRLF 或 LF）" if any(row.get("line_endings") for row in rows) else "")


def _hash(raw):
    return sha256(raw).hexdigest()


def _digest(value):
    return _hash(dw.canonical(value))


def _json(raw, *, canonical=False):
    if not isinstance(raw, bytes):
        _fail("missing JSON evidence")
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                _fail("duplicate JSON key")
            result[key] = value
        return result
    def finite(value):
        number = float(value)
        if not math.isfinite(number):
            _fail("non-finite JSON")
        return number
    value = json.loads(raw, object_pairs_hook=pairs, parse_float=finite,
                       parse_constant=lambda _: _fail("non-finite JSON"))
    if canonical and dw.canonical(value) != raw:
        _fail("noncanonical archive JSON")
    return value


# The author may raise only these two, and only for a relay task. Byte limits never move.
RELAY_CEILING = DeliveryLimits(max_changed_paths=500, max_changed_lines=100_000)


def _ceiling(run):
    """relay comes from the card that mah itself recorded. A card written by hand cannot carry it."""
    return RELAY_CEILING if run.get("relay") is True else DeliveryLimits()


def _limits(value, *, ceiling=DeliveryLimits()):
    value = DeliveryLimits() if value is None else value
    if isinstance(value, dict):
        value = DeliveryLimits(**value)
    if not isinstance(value, DeliveryLimits):
        _fail("invalid delivery limits")
    for key, maximum in asdict(ceiling).items():
        number = getattr(value, key)
        if type(number) is not int or not 0 < number <= maximum:
            _fail("delivery limits may only reduce the fixed ceilings")
    return value


def _authorization(run, snapshot):
    if run["run_id"] != snapshot.run_id:
        _fail("Run/snapshot mismatch")
    for name in ("task_sha256", "card_sha256", "permission_profile_sha256"):
        if not isinstance(run[name], str) or not re.fullmatch(r"[0-9a-f]{64}", run[name]):
            _fail("missing authorization hash")
    for name in ("grant_id", "adapter", "model_requested"):
        if not isinstance(run[name], str) or not run[name]:
            _fail("missing authorization identity")
    return {name: run[name] for name in ("run_id", "task_sha256", "card_sha256", "grant_id",
                                        "adapter", "model_requested", "permission_profile_sha256")} | {
        "limits": asdict(_limits(run.get("delivery_limits"), ceiling=_ceiling(run))),
        "snapshot_receipt_sha256": snapshot.receipt_sha256}


def _execution(run, snapshot, binding, authorization):
    if not isinstance(binding, ExecutionBinding):
        _fail("controller ExecutionBinding required")
    expected = dict(zip(EVIDENCE_FILES[:-1], asdict(binding).values()))
    if any(not isinstance(h, str) or not re.fullmatch(r"[0-9a-f]{64}", h) for h in expected.values()):
        _fail("invalid execution binding")
    raw = {name: dw._read(snapshot.control.parent, name, 8 * MIB) for name in EVIDENCE_FILES}
    if any(raw[name] is None or _hash(raw[name]) != digest for name, digest in expected.items()):
        _fail("execution evidence hash mismatch")
    if raw["task.md"] is None or _hash(raw["task.md"]) != run["task_sha256"]:
        _fail("task hash mismatch")
    invocation, capture, result, done, process = [_json(raw[name]) for name in EVIDENCE_FILES[:-1]]
    if any(not isinstance(item, dict) for item in (invocation, capture, result, done, process)):
        _fail("invalid execution document")
    for item in (invocation, capture, result, done, process):
        if item.get("run_id") != run["run_id"]:
            _fail("cross-Run execution evidence")
    if (invocation.get("task_sha256") != run["task_sha256"]
            or invocation.get("authorization_sha256") != _digest(authorization)
            or invocation.get("snapshot_receipt_sha256") != snapshot.receipt_sha256
            or invocation.get("workspace_format") != "directory-v1"
            or invocation.get("workspace_path") != str(snapshot.workspace)
            or invocation.get("template") != "delegate-implement"):
        _fail("invocation does not bind the authorization/snapshot/task")
    for item in (capture, process):
        if (item.get("invocation_sha256") != binding.invocation_sha256
                or item.get("task_sha256") != run["task_sha256"]):
            _fail("execution chain mismatch")
    if (capture.get("result_sha256") != binding.result_sha256
            or type(capture.get("exit_code")) is not int or capture["exit_code"] != 0
            or capture.get("termination") != "exited" or capture.get("capture_complete") is not True
            or any(capture.get(flag) is not False for flag in
                   ("timed_out", "rate_limited", "cancelled", "partial", "truncated", "command_violation"))):
        _fail("execution incomplete, interrupted or prohibited")
    owner = process.get("owner_identity")
    if (not isinstance(owner, dict) or type(owner.get("pid")) is not int or owner["pid"] <= 0
            or not isinstance(owner.get("creation_identity"), str) or not owner["creation_identity"]
            or process.get("containment") not in {"windows-job", "linux-subreaper"}
            or process.get("tree_empty") is not True or process.get("capture_complete") is not True
            or process.get("capture_sha256") != binding.capture_sha256):
        _fail("contained process-tree observation required")
    if (done.get("result_sha256") != binding.result_sha256
            or done.get("capture_sha256") != binding.capture_sha256
            or done.get("invocation_sha256") != binding.invocation_sha256):
        _fail("DONE chain mismatch")
    payload = result.get("template_payload")
    # 'partial' and 'blocked' are labels for the controller. Every other check is the same for them.
    if (result.get("schema_version") != "2.0" or result.get("status") not in ("completed", "partial", "blocked")
            or result.get("template") != "delegate-implement" or not isinstance(payload, dict)
            or payload.get("commands_run") != [] or not isinstance(payload.get("changed_files"), list)):
        _fail("deliverable delegate result with no commands required")
    changed = dw._paths(payload["changed_files"])
    return raw, changed, capture


def _modes(root, files, original):
    return {p: (original.get(p, "100644") if os.name == "nt" else
                "100755" if (root / p).stat().st_mode & 0o111 else "100644") for p in files}


def _copy(root, destination, manifest, modes, limits):
    destination.mkdir()
    def copy(item):
        path, entry = item
        raw = dw._read(root, path, limits.max_file_bytes)
        if raw is None or dw._entry(raw) != entry:
            _fail("bytes changed during collection")
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(target, raw)
        if os.name != "nt":
            target.chmod(0o755 if modes[path] == "100755" else 0o644)
    for _ in dw.in_order(copy, manifest["files"].items()):
        pass
    if dw.inventory(destination, limits) != manifest or _modes(destination, manifest["files"], modes) != modes:
        _fail("archive copy verification failed")


class _Git:
    """Private bare store; bounded binary output; never execute candidate content."""
    def __init__(self, root):
        self.root, self.store = root, root / "objects.git"
        root.mkdir()
        self.empty = root / "empty"
        self.empty.mkdir()
        self.config = root / "empty.config"
        self.config.write_bytes(b"")
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_SYSTEM=str(self.config),
                        GIT_CONFIG_GLOBAL=str(self.config), GIT_ATTR_NOSYSTEM="1",
                        GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0",
                        GIT_TERMINAL_PROMPT="0", GIT_AUTHOR_NAME="Harness", GIT_COMMITTER_NAME="Harness",
                        GIT_AUTHOR_EMAIL="harness@example.invalid", GIT_COMMITTER_EMAIL="harness@example.invalid",
                        GIT_AUTHOR_DATE="2000-01-01T00:00:00Z", GIT_COMMITTER_DATE="2000-01-01T00:00:00Z")
        if not dw.TRUSTED_GIT:
            _fail("trusted Git unavailable")
        self.argv = [dw.TRUSTED_GIT, "--no-pager", "-c", "core.autocrlf=false", "-c", "core.safecrlf=false",
                     "-c", "core.quotePath=true", "-c", "core.fsmonitor=false", "-c", "diff.relative=false",
                     "-c", "diff.noprefix=false", "-c", "commit.gpgSign=false", "-c", "core.hooksPath=" + str(self.empty),
                     "-c", "core.attributesFile=" + str(self.config), "-c", "fastimport.unpackLimit=1"]
        # Every invocation runs inside the private root. Git for Windows also
        # caps the length of GIT_DIR independently of long file support.
        if os.name == "nt" and _long_paths_enabled():
            self.argv += ["-c", "core.longpaths=true"]
        self.run("init", "--bare", "--object-format=sha1", "--template=" + str(self.empty), self.store.name)
        self.argv += ["--git-dir=" + self.store.name]
        self.env["GIT_ATTR_SOURCE"] = self.run("mktree").decode().strip()

    def run(self, *args, data=(), maximum=32 * MIB, index=None):
        """data is bytes, or an iterable of bytes written one at a time."""
        env = self.env | ({"GIT_INDEX_FILE": str(index)} if index else {})
        with TemporaryFile() as stdin, TemporaryFile() as stderr:
            stdin.writelines([data] if isinstance(data, bytes) else data)
            stdin.seek(0)
            process = subprocess.Popen([*self.argv, *args], cwd=self.root, env=env, stdin=stdin,
                                       stdout=subprocess.PIPE, stderr=stderr, shell=False)
            output = []
            reader = Thread(target=lambda: output.append(process.stdout.read(maximum + 1)), daemon=True)
            reader.start()
            try:
                reader.join(30)
                if reader.is_alive():
                    _fail("private Git timed out")
                if len(output[0]) > maximum:
                    if args[:2] == ("diff", "--patch"):
                        _fail(PATCH_TOO_LARGE + "；artifact not truncated")
                    _fail("Git output exceeds budget; artifact not truncated")
                if process.wait(timeout=30) != 0:
                    _fail("private Git command failed: " + args[0])
                return output[0]
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
                reader.join()
                process.stdout.close()

    def tree(self, root, manifest, modes, name):
        index = self.root / (name + ".index")
        paths = sorted(manifest["files"])
        if not paths or os.path.lexists(index):
            self.run("read-tree", "--empty", index=index)
        if paths:
            # Git answers each blob with the object ID it stored.
            oids = self.run("fast-import", "--quiet", "--done",
                            data=self._blobs(root, manifest, paths), maximum=128 * len(paths)).split()
            if len(oids) != len(paths):
                _fail("incomplete Git import")
            self.run("update-index", "-z", "--index-info", index=index, data=(
                modes[path].encode() + b" " + oid + b"\t" + path.encode("utf-8") + b"\0"
                for path, oid in zip(paths, oids)))
        return self.run("write-tree", index=index, maximum=128).decode().strip(), index

    @staticmethod
    def _blobs(root, manifest, paths):
        for number, raw in enumerate(dw.in_order(lambda path: dw._read(root, path), paths), 1):
            if raw is None or dw._entry(raw) != manifest["files"][paths[number - 1]]:
                _fail("sealed bytes changed before Git import")
            yield b"blob\nmark :%d\ndata %d\n%b\nget-mark :%d\n" % (number, len(raw), raw, number)
        yield b"done\n"


def _diff(store, base_tree, candidate_tree, changes, limits):
    common = (*DIFF_OPTIONS, base_tree, candidate_tree, "--")
    patch = store.run("diff", "--patch", *common, maximum=limits.max_patch_bytes)
    # --unified implies patch output on older Git; context does not affect numstat.
    raw = store.run("diff", *(o for o in DIFF_OPTIONS if o != '--unified=3'), "--numstat", "-z",
                    base_tree, candidate_tree, "--", maximum=128 * 1024)
    seen, lines = set(), 0
    for row in raw.split(b"\0")[:-1]:
        added, deleted, name = row.split(b"\t", 2)
        if not added.isdigit() or not deleted.isdigit():
            _fail("binary numstat is forbidden")
        path = name.decode("utf-8")
        if path not in changes or path in seen:
            _fail("numstat path mismatch")
        seen.add(path)
        changes[path].update(added_lines=int(added), deleted_lines=int(deleted))
        lines += int(added) + int(deleted)
    if seen != changes.keys() or not patch:
        _fail("delivery line limit or incomplete diff")
    if lines > limits.max_changed_lines:
        raise _line_limit(store, base_tree, candidate_tree, changes, lines, limits.max_changed_lines)
    return patch


def _line_limit(store, base_tree, candidate_tree, changes, lines, limit):
    def blob(tree, path):
        try:
            return store.run("cat-file", "blob", f"{tree}:{path}")
        except dw.LedgerError:
            return None  # Created or deleted.
    rows = []
    for path, change in changes.items():
        before, after = blob(base_tree, path), blob(candidate_tree, path)
        rows.append(dict(path=path, added_lines=change["added_lines"], deleted_lines=change["deleted_lines"], line_endings=(
            line_endings(before, after, change["deleted_lines"]) if before is not None and after is not None else None)))
    text, advice = describe_lines(rows)
    return LineLimit(20, f"變更超過行數上限，現在 {len(rows)} 個檔案共 {lines} 行（新增加刪除），上限 {limit} 行。{text}"
                         f"{advice or '。請減少變更'}")


def _materialize(store, tree, root):
    actual, modes = {}, {}
    def blobs(objects):
        for row in store.run("ls-tree", "-rz", "--full-tree", tree).split(b"\0")[:-1]:
            meta, name = row.split(b"\t", 1)
            mode, kind, oid = meta.decode("ascii").split()
            if kind != "blob" or mode not in {"100644", "100755"}:
                _fail("round-trip object type mismatch")
            path = name.decode("utf-8")
            blob = objects.read(oid, MIB)
            actual[path] = dw._entry(blob)
            modes[path] = mode
            yield path, blob
    with dw._Blobs([*store.argv, "cat-file", "--batch"], store.env, store.root) as objects:
        dw.write_all(root, blobs(objects), modes)
    return actual, modes


def _roundtrip(root, base_root, base, candidate, base_modes, candidate_modes, patch, candidate_tree):
    store = _Git(root)
    _, index = store.tree(base_root, base, base_modes, "roundtrip")
    store.run("apply", "--cached", "--check", "--whitespace=nowarn", "-", data=patch, index=index)
    store.run("apply", "--cached", "--whitespace=nowarn", "-", data=patch, index=index)
    tree = store.run("write-tree", index=index, maximum=128).decode().strip()
    if tree != candidate_tree:
        _fail("round-trip tree mismatch")
    materialized = root / "materialized"
    materialized.mkdir()
    try:
        actual, modes = _materialize(store, tree, materialized)
    except subprocess.TimeoutExpired:
        _fail("private Git timed out")
    if ({"files": actual} != candidate or modes != candidate_modes
            or dw.inventory(materialized) != candidate or _modes(materialized, actual, modes) != modes):
        _fail("round-trip bytes/modes mismatch")
    return {"verified": True, "tree": tree, "manifest_sha256": _digest(candidate), "modes_sha256": _digest(modes)}


def _archive_manifest(root):
    """Include every archive file, allowing larger control JSON than Worker text."""
    files, directories, total = {}, set(), 0
    dw._directory(root)
    def walk(folder):
        with os.scandir(folder) as entries:
            names = sorted(e.name for e in entries)
        for name in names:
            target = folder / name
            path = target.relative_to(root).as_posix()
            dw._path(path)
            if stat.S_ISDIR(target.lstat().st_mode):
                dw._info(target, True)
                directories.add(path)
                yield from walk(target)
            else:
                dw._info(target)
                if path in {"delivery.receipt.json", "SEALED"}:
                    continue
                yield path
    def look(path):
        return path, dw._entry(dw._read(root, path, 32 * MIB, check_streams=True))
    for path, entry in dw.in_order(look, walk(root)):
        files[path] = entry
        total += entry["bytes"]
        if len(files) > 20032 or total > 264 * MIB:
            _fail("archive budget exceeded")
    dw._paths(files)
    required = {str(parent).replace("\\", "/") for p in files for parent in Path(p).parents if str(parent) != "."}
    if directories != required | {"base", "candidate", "evidence"}:
        _fail("extra empty archive directory")
    return files


def _receipt_errors(function):
    @wraps(function)
    def checked(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except dw.LedgerError:
            raise
        except (KeyError, TypeError, AttributeError, ValueError, OverflowError, RecursionError) as exc:
            _fail('malformed receipt or execution document: ' + type(exc).__name__)
    return checked


@_receipt_errors
def verify_delivery(sealed):
    """Rehash every archived byte against an externally retained receipt hash."""
    raw = dw._read(sealed.path, "delivery.receipt.json", 32 * MIB, check_streams=True)
    marker = _json(dw._read(sealed.path, "SEALED", check_streams=True), canonical=True)
    if raw is None or _hash(raw) != sealed.receipt_sha256 or marker != {"receipt_sha256": sealed.receipt_sha256}:
        _fail("seal/receipt hash mismatch")
    receipt = _json(raw, canonical=True)
    if (receipt["run_id"] != sealed.run_id or receipt["workspace_format"] != "directory-v1"
            or receipt["complete"] is not True or _archive_manifest(sealed.path) != receipt["files"]):
        _fail("archive integrity mismatch")
    for name, field in (("source.manifest.json", "source_manifest_sha256"),
                        ("base.manifest.json", "base_manifest_sha256"),
                        ("candidate.manifest.json", "candidate_manifest_sha256"),
                        ("snapshot.receipt.json", "snapshot_receipt_sha256"), ("artifact.patch", "patch_sha256")):
        if receipt["files"][name]["sha256"] != receipt[field]:
            _fail("archive hash chain mismatch")
    for name, field in zip(EVIDENCE_FILES[:-1], asdict(ExecutionBinding("", "", "", "", ""))):
        if receipt["files"]["evidence/" + name]["sha256"] != receipt[field]:
            _fail("execution archive hash chain mismatch")
    if (receipt["files"]["evidence/task.md"]["sha256"] != receipt["task_sha256"]
            or _digest(receipt["limits"]) != receipt["limits_sha256"]
            or _digest(receipt["base_modes"]) != receipt["base_modes_sha256"]
            or _digest(receipt["candidate_modes"]) != receipt["candidate_modes_sha256"]
            or receipt["roundtrip"] != {"verified": True, "tree": receipt["candidate_tree"],
                "manifest_sha256": receipt["candidate_manifest_sha256"], "modes_sha256": receipt["candidate_modes_sha256"]}):
        _fail("receipt projection hash chain mismatch")
    for prefix, name, modes in (("base/", "base.manifest.json", "base_modes"),
                                ("candidate/", "candidate.manifest.json", "candidate_modes")):
        expected = _json(dw._read(sealed.path, name, 32 * MIB), canonical=True)
        actual = {"files": {p[len(prefix):]: v for p, v in receipt["files"].items() if p.startswith(prefix)}}
        if actual != expected or set(receipt[modes]) != set(actual["files"]):
            _fail("archive manifest projection mismatch")
        if _modes(sealed.path / prefix, actual["files"], receipt[modes]) != receipt[modes]:
            _fail("archive mode mismatch")
    return receipt


@contextmanager
def _scratch(collector):
    # Leave persistent locks to normal Run cleanup. Never seal after a cleanup failure.
    temporary = TemporaryDirectory(dir=collector, prefix="c2-")
    try:
        yield temporary.name
    except BaseException:
        for delay in (0, 0.05, 0.2):
            if delay:
                sleep(delay)
            try:
                temporary.cleanup()
                break
            except OSError:
                pass
        raise
    else:
        temporary.cleanup()


@_receipt_errors
def collect_candidate(run, snapshot, execution_evidence, *, allow_no_change=False):
    """Seal one candidate per Run, or verify/reuse a previously published seal.

    An opted-in team round may return None for a verified empty change set.
    Caller retains SealedDelivery.receipt_sha256 in trusted control state. The ledger and delivery service
    will persist it and publish events; this primitive never changes Run state.
    """
    authorization = _authorization(run, snapshot)
    if not dw.TRUSTED_GIT or any(Path(dw.TRUSTED_GIT).resolve().is_relative_to(p)
                                 for p in (snapshot.repo, snapshot.workspace, snapshot.runs_root)):
        _fail("Git executable must be outside source/Worker/control storage")
    limits = _limits(authorization["limits"], ceiling=_ceiling(run))
    dw._outside(snapshot.runs_root)
    run_root = snapshot.control.parent
    dw._directory(run_root)
    delivery_root = run_root / "delivery"
    pending_root = run_root / ".pending"
    for parent in (delivery_root, pending_root):
        if os.path.lexists(parent):
            dw._directory(parent)
        else:
            parent.mkdir()
    final, pending = delivery_root / snapshot.run_id, pending_root / ("delivery-" + snapshot.run_id)
    def reuse(path):
        marker = _json(dw._read(path, "SEALED"), canonical=True)
        sealed = SealedDelivery(snapshot.run_id, path, marker["receipt_sha256"])
        receipt = verify_delivery(sealed)
        if (receipt["authorization_sha256"] != _digest(authorization)
                or receipt["execution_binding"] != asdict(execution_evidence)):
            _fail("recollection binding mismatch")
        return sealed
    if os.path.lexists(final):
        return reuse(final)
    if os.path.lexists(pending):
        dw._directory(pending)
        if not os.path.lexists(pending / "SEALED"):
            _fail("incomplete pending collection retained for diagnosis")
        sealed = reuse(pending)
        pending.rename(final)
        return SealedDelivery(sealed.run_id, final, sealed.receipt_sha256)
    receipt, source, base = dw._load(snapshot)
    dw.check_source(snapshot)
    snapshot_limits = dw._limits(receipt["limits"])
    if (dw.inventory(snapshot.control / "base", snapshot_limits) != base
            or _modes(snapshot.control / "base", base["files"], receipt["modes"]) != receipt["modes"]):
        _fail("base bytes/modes changed")
    evidence, declared, capture = _execution(run, snapshot, execution_evidence, authorization)
    candidate = dw.inventory(snapshot.workspace, snapshot_limits, check_streams=True)
    candidate_modes = _modes(snapshot.workspace, candidate["files"], receipt["modes"])
    changes = {}
    for path in sorted(base["files"].keys() | candidate["files"].keys()):
        before, after = base["files"].get(path), candidate["files"].get(path)
        before_mode, after_mode = receipt["modes"].get(path), candidate_modes.get(path)
        if before == after and before_mode == after_mode:
            continue
        action = "create" if before is None else "delete" if after is None else "modify"
        if receipt["write_scope"].get(path) != action:
            _fail("write scope violation")
        changes[path] = {"path": path, "action": action, "before_mode": before_mode, "after_mode": after_mode,
                         "before_sha256": None if before is None else before["sha256"],
                         "after_sha256": None if after is None else after["sha256"],
                         "before_bytes": 0 if before is None else before["bytes"],
                         "after_bytes": 0 if after is None else after["bytes"]}
    if not changes and not allow_no_change:
        _fail("no_change")
    if set(declared) != changes.keys():
        _fail("changed_files differs from full inventory")
    if not changes:
        return None
    if (len(changes) > limits.max_changed_paths
            or any(c["after_bytes"] > limits.max_after_file_bytes for c in changes.values())
            or sum(c["after_bytes"] for c in changes.values()) > limits.max_after_total_bytes):
        _fail("delivery changed path/after-byte limit exceeded")
    pending.mkdir()
    operation = {"run_id": snapshot.run_id, "created_at": datetime.now(timezone.utc).isoformat()}
    atomic_write(pending / "operation.json", dw.canonical(operation))
    _copy(snapshot.control / "base", pending / "base", base, receipt["modes"], snapshot_limits)
    _copy(snapshot.workspace, pending / "candidate", candidate, candidate_modes, snapshot_limits)
    if (dw.inventory(snapshot.workspace, snapshot_limits, check_streams=True) != candidate
            or _modes(snapshot.workspace, candidate["files"], receipt["modes"]) != candidate_modes):
        _fail("Worker changed during collection")
    dw.check_source(snapshot)
    for name, value in (("base.manifest.json", base), ("candidate.manifest.json", candidate),
                        ("source.manifest.json", source), ("snapshot.receipt.json", receipt)):
        atomic_write(pending / name, dw.canonical(value))
    (pending / "evidence").mkdir()
    for name, raw in evidence.items():
        atomic_write(pending / "evidence" / name, raw)
    collector = run_root / "collector"
    if os.path.lexists(collector):
        dw._directory(collector)
    else:
        collector.mkdir()
    with _scratch(collector) as temporary:
        store = _Git(Path(temporary) / "build")
        base_tree, _ = store.tree(pending / "base", base, receipt["modes"], "base")
        candidate_tree, _ = store.tree(pending / "candidate", candidate, candidate_modes, "candidate")
        base_commit = store.run("commit-tree", base_tree, data=b"Harness directory-v1 base\n", maximum=128).decode().strip()
        patch = _diff(store, base_tree, candidate_tree, changes, limits)
        # Rebuild from raw base bytes in a second, entirely independent store.
        roundtrip = _roundtrip(Path(temporary) / "roundtrip", pending / "base", base, candidate, receipt["modes"],
                               candidate_modes, patch, candidate_tree)
        git_version = store.run("--version", maximum=4096).decode().strip()
    atomic_write(pending / "artifact.patch", patch)
    delivery = authorization | asdict(execution_evidence) | {"schema_version": "1.0", "workspace_format": "directory-v1", "complete": True,
        "created_at": operation["created_at"], "collector_version": COLLECTOR_VERSION,
        "synthetic": run["adapter"] == "fake", "git_version": git_version,
        "workspace_identity": receipt["workspace_identity"], "source_head": source["source_head"],
        "source_manifest_sha256": _digest(source), "base_manifest_sha256": _digest(base),
        "candidate_manifest_sha256": _digest(candidate), "base_modes": receipt["modes"], "candidate_modes": candidate_modes,
        "base_modes_sha256": _digest(receipt["modes"]), "candidate_modes_sha256": _digest(candidate_modes),
        "base_commit": base_commit, "base_tree": base_tree, "candidate_tree": candidate_tree,
        "source_guard_before_sha256": None, "source_guard_after_sha256": None,
        "selected_source_before_sha256": _digest(source), "selected_source_after_sha256": _digest(source),
        "authorization_sha256": _digest(authorization), "execution_binding": asdict(execution_evidence),
        "limits_sha256": _digest(asdict(limits)), "roundtrip": roundtrip, "changes": list(changes.values()),
        "patch_sha256": _hash(patch), "patch_bytes": len(patch),
        "model_observed": capture.get("model_observed"), "cli_version": capture.get("cli_version"),
        "files": _archive_manifest(pending)}
    raw_receipt = dw.canonical(delivery)
    digest = _hash(raw_receipt)
    atomic_write(pending / "delivery.receipt.json", raw_receipt)
    atomic_write(pending / "SEALED", dw.canonical({"receipt_sha256": digest}))
    sealed = SealedDelivery(snapshot.run_id, pending, digest)
    verify_delivery(sealed)
    pending.rename(final)
    return SealedDelivery(snapshot.run_id, final, digest)
