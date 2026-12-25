"""Directory-v1 snapshots; no Adapter, ledger or CLI integration.

Only selected source bytes and HEAD/index trees are bound. These checks do not
provide OS sandboxing or protect against adversarial handle replacement.
"""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from functools import lru_cache
from hashlib import sha1, sha256
from itertools import islice
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import re
import stat
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
from typing import TYPE_CHECKING
import unicodedata

from .atomic_io import atomic_write
from .context_bundle import PRIVATE_NAMES, PRIVATE_NAME, PRIVATE_SUFFIXES, SECRET_TEXT, WORKER_CONFIG_NAMES
from .executable_path import which
from .ledger import RUN_ID, SHA256, LedgerError, valid_id
from .windows_streams import has_named_data_stream

if TYPE_CHECKING:
    from .delivery_artifact import SealedDelivery

TRUSTED_GIT = which("git")
GIT_TIMEOUT = 30


@dataclass(frozen=True)
class SnapshotLimits:
    max_files: int = 10_000
    max_bytes: int = 100 * 1024 * 1024
    max_file_bytes: int = 1024 * 1024


@dataclass(frozen=True)
class OverlaySource:
    """A controller-pinned accepted delivery. Acceptance is the caller's decision."""
    participant: str
    round: int
    delivery: "SealedDelivery"


@dataclass(frozen=True)
class SnapshotBinding:
    repo: Path
    worktree_root: Path
    runs_root: Path
    run_id: str
    receipt_sha256: str

    @property
    def workspace(self):
        return self.worktree_root / self.run_id

    @property
    def control(self):
        return self.runs_root / self.run_id / "snapshot"


RULES = {"version": "directory-v1-1", "private": sorted(PRIVATE_NAMES),
         "private_pattern": PRIVATE_NAME.pattern, "suffixes": sorted(PRIVATE_SUFFIXES),
         "ai": sorted(WORKER_CONFIG_NAMES | {".cursor", ".windsurf", ".cursorrules", ".windsurfrules",
                                             ".cursorignore", ".cursorindexingignore", ".windsurfignore", "mcp.json"}),
         "ai_patterns": ["agents*.md", "claude*.md", "gemini.md", ".env*", "git~*", ".git~*"],
         "secret_pattern": SECRET_TEXT.pattern}


# ---- Speed only. Every file is still opened, checked and hashed each time it was before. -----------------
WORKERS = min(8, os.cpu_count() or 1)
_FEW = 16


def in_order(function, items):
    """Yield function(item) in order while several files are worked on at once.

    items may be a generator with checks of its own. A failure, there or in function, is raised at its own place
    in the order, after the results before it, exactly as in a plain loop. Nothing keeps running afterwards.
    """
    source, failure = iter(items), []

    def take(count):
        taken = []
        try:
            for item in islice(source, count):
                taken.append(item)
        except BaseException as exc:
            failure.append(exc)
        return taken

    first = take(_FEW)
    if failure or len(first) < _FEW or WORKERS == 1:
        for item in first:
            yield function(item)
        if not failure:
            yield from map(function, source)
    else:
        with ThreadPoolExecutor(WORKERS) as pool:
            waiting = deque(pool.submit(function, item) for item in first)
            try:
                while waiting:
                    # With two or three workers the first items alone are already more than this.
                    if not failure and len(waiting) < 4 * WORKERS:
                        waiting.extend(pool.submit(function, item) for item in take(4 * WORKERS - len(waiting)))
                    yield waiting.popleft().result()
            finally:
                for later in waiting:
                    later.cancel()
    if failure:
        raise failure[0]


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _hash(raw):
    return sha256(raw).hexdigest()


def _digest(value):
    return _hash(canonical(value))


def _fail(message):
    raise LedgerError(20, message)


def _reserved_name(part):
    """Windows device names, with identical results on every host/Python version."""
    stem = part.partition(".")[0].rstrip(" ").upper()
    return stem in {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} or bool(
        re.fullmatch(r"(?:COM|LPT)[1-9¹²³]", stem))


def _path(value):
    if not isinstance(value, str) or not value or len(value) > 1024:
        _fail("Expected an explicit relative file path")
    return _safe_path(value)


@lru_cache(maxsize=1 << 16)
def _safe_path(value):
    """The same name always gets the same answer, so it is worked out once. A refusal is never remembered."""
    value.encode("utf-8")
    parts = value.split("/")
    if (any(c in value for c in '\\:*?"<>|%#[]@!$&\'()+,;=')
            or any(unicodedata.category(c).startswith("C") for c in value)
            or any(p in ("", ".", "..") or p.endswith((".", " "))
                   or _reserved_name(p) or _git_alias(p) for p in parts)):
        _fail("Unsafe snapshot path")
    return value


def _git_alias(part):
    return part.casefold() == ".git" or bool(re.fullmatch(r"\.?git~[0-9]+(?:\..*)?", part, re.I))


def _paths(paths):
    """Check collisions at every directory level without rewriting any name."""
    files, names = set(), {}
    for path in sorted(set(paths)):
        _path(path)
        parts = path.split("/")
        for n in range(1, len(parts) + 1):
            original = "/".join(parts[:n])
            key = unicodedata.normalize("NFC", unicodedata.normalize("NFC", original).casefold())
            kind = "file" if n == len(parts) else "directory"
            if key in names and names[key] != (original, kind):
                _fail("Snapshot path collision")
            names[key] = (original, kind)
        files.add(path)
    return sorted(files)


def _denied(path):
    for p in path.casefold().split("/"):
        if (p in RULES["private"] or p in RULES["ai"] or PRIVATE_NAME.search(p)
                or p.startswith(".env") or re.fullmatch(r"(?:agents|claude).*\.md|gemini\.md", p)):
            return "private_or_ai_configuration"
    return "private_or_ai_configuration" if Path(path).suffix.casefold() in PRIVATE_SUFFIXES else None


def _info(path, directory=False):
    return _ordinary(path.lstat(), directory)


def _present(path):
    """What lexists() and the lstat() right after it would say, in one question."""
    try:
        return path.lstat()
    except (OSError, ValueError):
        return None


def _ordinary(info, directory=False):
    if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or not info.st_ino or (not directory and info.st_nlink != 1)
            or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))):
        _fail("Snapshot refuses links, reparse points and special files")
    return info


def _directory(path):
    path = Path(os.path.abspath(path))
    if str(path).startswith("\\\\"):
        _fail("Snapshot requires local paths")
    for parent in reversed((path, *path.parents)):
        _info(parent, True)
    return path.resolve(strict=True)


def _identity(path):
    info = _info(path, True)
    return [info.st_dev, info.st_ino]


def _read_fd(fd, limit):
    chunks, total = [], 0
    while total <= limit:
        chunk = os.read(fd, min(65536, limit + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _read(root, path, limit=1024 * 1024, *, check_streams=False):
    _path(path)
    root = _directory(root)
    parts = path.split("/")
    if os.name == "nt":
        current = root
        for part in parts[:-1]:
            current /= part
            found = _present(current)
            if found is None:
                return None
            _ordinary(found, True)
            if os.path.lexists(current / ".git"):
                _fail("Snapshot cannot cross a nested Git repository")
        target = root / path
        found = _present(target)
        if found is None:
            return None
        linfo = _ordinary(found)
        if check_streams:
            try:
                named_stream = has_named_data_stream(target)
            except OSError as exc:
                raise LedgerError(30, "無法完整列舉檔案的 Windows 資料流") from exc
            if named_stream:
                _fail("檔案含有非預設的 Windows 資料流（ADS）")
        if linfo.st_size > limit:
            _fail("Snapshot file byte budget exceeded")
        fd = None
        try:
            fd = os.open(target, os.O_RDONLY | getattr(os, "O_BINARY", 0))
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or not info.st_ino or info.st_nlink != 1
                    or (info.st_dev, info.st_ino) != (linfo.st_dev, linfo.st_ino)):
                _fail("Snapshot refuses links, reparse points and special files")
            if info.st_size > limit:
                _fail("Snapshot file byte budget exceeded")
            raw = _read_fd(fd, limit)
            if len(raw) > limit:
                _fail("Snapshot file byte budget exceeded")
            after = os.fstat(fd)
            if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (
                    info.st_dev, info.st_ino, len(raw), info.st_mtime_ns):
                _fail("File changed during snapshot read")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise LedgerError(20, "Snapshot refuses links, reparse points and special files") from exc
        finally:
            if fd is not None:
                os.close(fd)
        if check_streams:
            try:
                named_after = has_named_data_stream(target)
            except OSError as exc:
                raise LedgerError(30, "無法完整列舉檔案的 Windows 資料流") from exc
            if named_after:
                _fail("檔案含有非預設的 Windows 資料流（ADS）")
    else:
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        dfd = None
        fd = None
        try:
            root_info = _info(root, True)
            dfd = os.open(root, dir_flags)
            opened_root = os.fstat(dfd)
            if (not stat.S_ISDIR(opened_root.st_mode)
                    or (opened_root.st_dev, opened_root.st_ino) != (root_info.st_dev, root_info.st_ino)):
                _fail("Snapshot refuses links, reparse points and special files")
            for part in parts[:-1]:
                try:
                    next_dfd = os.open(part, dir_flags, dir_fd=dfd)
                except FileNotFoundError:
                    return None
                os.close(dfd)
                dfd = next_dfd
                dinfo = os.fstat(dfd)
                if not stat.S_ISDIR(dinfo.st_mode) or not dinfo.st_ino:
                    _fail("Snapshot refuses links, reparse points and special files")
                try:
                    os.stat(".git", dir_fd=dfd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    _fail("Snapshot cannot cross a nested Git repository")
            try:
                fd = os.open(parts[-1], file_flags, dir_fd=dfd)
            except FileNotFoundError:
                return None
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or not info.st_ino or info.st_nlink != 1:
                _fail("Snapshot refuses links, reparse points and special files")
            if info.st_size > limit:
                _fail("Snapshot file byte budget exceeded")
            raw = _read_fd(fd, limit)
            if len(raw) > limit:
                _fail("Snapshot file byte budget exceeded")
            after = os.fstat(fd)
            if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (
                    info.st_dev, info.st_ino, len(raw), info.st_mtime_ns):
                _fail("File changed during snapshot read")
        except OSError as exc:
            raise LedgerError(20, "Snapshot refuses links, reparse points and special files") from exc
        finally:
            if fd is not None:
                os.close(fd)
            if dfd is not None:
                os.close(dfd)
    _check_text(raw)
    return raw


_plain = set()  # Digests of contents that passed, under the rule that they passed.


def _check_text(raw):
    """Identical bytes under an identical rule get an identical answer. Only a pass is remembered."""
    seen = sha256(raw).digest(), SECRET_TEXT
    if seen in _plain:
        return
    text = raw.decode("utf-8")
    if ("\0" in text or SECRET_TEXT.search(text)
            or text.lstrip("\ufeff").startswith("version https://git-lfs.github.com/spec/v1")):
        _fail("Snapshot requires UTF-8 text without secrets, NUL or LFS pointers")
    if len(_plain) >= 1 << 16:
        _plain.clear()
    _plain.add(seen)


def _entry(raw):
    return {"sha256": _hash(raw), "bytes": len(raw),
            "lines": raw.count(b"\n") + int(bool(raw) and not raw.endswith(b"\n"))}


def inventory(root, limits=None, *, allow_empty=False, check_streams=False, include_directories=False):
    """Full filesystem manifest; never consult Git ignore rules or follow links."""
    limits = _limits(limits)
    root = _directory(root)
    files, directories, total = {}, set(), 0
    def walk(folder):
        with os.scandir(folder) as entries:
            children = sorted(e.name for e in entries)
        for name in children:
            target = folder / name
            relative = target.relative_to(root).as_posix()
            _path(relative)
            if _denied(relative):
                _fail("Excluded path inside snapshot")
            info = target.lstat()
            if stat.S_ISDIR(info.st_mode):
                _info(target, True)
                directories.add(relative)
                yield from walk(target)
            else:
                yield relative
    def look(relative):
        raw = _read(root, relative, limits.max_file_bytes, check_streams=check_streams)
        if raw is None:
            _fail("Incomplete snapshot inventory")
        return relative, _entry(raw)
    for relative, entry in in_order(look, walk(root)):
        files[relative] = entry
        total += entry["bytes"]
        if len(files) > limits.max_files or total > limits.max_bytes:
            _fail("Snapshot aggregate budget exceeded")
    _paths([*files, *(d + "/__directory_probe__" for d in directories)])
    required = {p for f in files for p in (str(a) for a in Path(f).parents) if p != "."}
    if not allow_empty and directories != {p.replace("\\", "/") for p in required}:
        _fail("Snapshot contains extra empty directories")
    if include_directories:
        return {"files": files, "directories": sorted(directories)}
    return {"files": files}


def _limits(value):
    value = SnapshotLimits() if value is None else value
    if isinstance(value, dict):
        value = SnapshotLimits(**value)
    for key, ceiling in asdict(SnapshotLimits()).items():
        n = getattr(value, key)
        if type(n) is not int or not 0 < n <= ceiling:
            _fail("Snapshot limits can only reduce the fixed budgets")
    return value


def _git_command(repo, *args):
    executable = TRUSTED_GIT
    if not executable or Path(executable).resolve().is_relative_to(repo):
        _fail("Trusted Git executable required")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_TERMINAL_PROMPT="0")
    return [executable, "--no-optional-locks", *(["--literal-pathspecs"] if args[0] in {"ls-tree", "ls-files"} else []),
            "-c", "core.fsmonitor=false", "-c", "core.hooksPath=" + os.devnull, "-C", str(repo), *args], env


def _git(repo, *args, data=None):
    argv, env = _git_command(repo, *args)
    result = subprocess.run(argv, input=data, capture_output=True, env=env, shell=False, timeout=GIT_TIMEOUT)
    if result.returncode not in (0, 1) or (result.returncode and args[0] not in ("check-ignore", "config")):
        _fail("Read-only source Git query failed")
    return result.stdout


class _Blobs:
    """Read blobs one at a time through a single `git cat-file --batch`.

    Belongs to one check: start a new one to look again. Git only gets the next
    object ID after the previous blob was consumed, and a blob over the limit is
    refused from its header, so at most one allowed blob is held in memory.
    Every blob has the same time limit as a separate Git command.
    """
    def __init__(self, argv, env, cwd=None):
        self.argv, self.env, self.cwd, self.process = argv, env, cwd, None

    def __enter__(self):
        return self

    def __exit__(self, kind, exc, trace):
        if self.process is None:
            return
        try:
            self.requests.put(None)
            if kind is None:
                self.process.stdin.close()
                if self.process.wait(timeout=GIT_TIMEOUT) != 0:
                    _fail("Read-only source Git query failed")
        finally:
            if self.process.poll() is None:
                self.process.kill()
            self.process.stdin.close()
            self.process.wait()
            # A stuck grandchild may keep the pipe open; never wait for it.
            self.reader.join(1)
            if not self.reader.is_alive():
                self.process.stdout.close()

    def read(self, oid, limit):
        if self.process is None:
            # Unbuffered: bytes after a refused header are never read.
            self.process = subprocess.Popen(self.argv, cwd=self.cwd, env=self.env, stdin=subprocess.PIPE, bufsize=0,
                                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, shell=False)
            self.requests, self.replies = SimpleQueue(), SimpleQueue()
            self.reader = Thread(target=self._serve, daemon=True)
            self.reader.start()
        self.requests.put((oid, limit))
        try:
            reply = self.replies.get(timeout=GIT_TIMEOUT)
        except Empty:
            raise subprocess.TimeoutExpired(self.argv, GIT_TIMEOUT) from None
        if isinstance(reply, LedgerError):
            raise reply
        return reply

    def _serve(self):
        for oid, limit in iter(self.requests.get, None):
            try:
                reply = self._fetch(oid.encode("ascii"), limit)
            except LedgerError as exc:
                reply = exc
            except (OSError, ValueError):
                reply = LedgerError(20, "Read-only source Git query failed")
            self.replies.put(reply)

    def _fetch(self, oid, limit):
        self.process.stdin.write(oid + b"\n")
        # A missing object is only reported here; the exit code stays 0.
        header = re.fullmatch(rb"([0-9a-f]+) blob ([0-9]+)\n", self.process.stdout.readline(256))
        if header is None or header[1] != oid:
            _fail("Read-only source Git query failed")
        size = int(header[2])
        if size > limit:
            _fail("Git blob exceeds snapshot file budget")
        raw = bytearray()
        while len(raw) <= size:
            chunk = self.process.stdout.read(min(65536, size + 1 - len(raw)))
            if not chunk:
                _fail("Read-only source Git query failed")
            raw += chunk
        if raw.pop() != 10:
            _fail("Read-only source Git query failed")
        if len(oid) not in (40, 64):
            _fail("Read-only source Git query failed")
        digest = sha1(usedforsecurity=False) if len(oid) == 40 else sha256()
        digest.update(f"blob {size}\0".encode("ascii"))
        digest.update(raw)
        if digest.hexdigest().encode("ascii") != oid:
            _fail("Read-only source Git query failed: blob content does not match object ID")
        return bytes(raw)


def _trees(repo):
    """HEAD/index state, plus where this repository keeps its ignore rules."""
    object_format, head, head_tree, local = _git(
        repo, "rev-parse", "--show-object-format", "HEAD", "HEAD^{tree}",
        "--path-format=absolute", "--git-path", "info/exclude").decode().split("\n", 3)
    head_files = {}
    for row in _git(repo, "ls-tree", "-rz", "--full-tree", head_tree).split(b"\0")[:-1]:
        meta, name = row.split(b"\t", 1)
        mode, kind, oid = meta.decode("ascii").split()
        head_files[name.decode("utf-8")] = {"mode": mode, "oid": oid}
    index, raw = {}, _git(repo, "ls-files", "--stage", "-v", "--debug", "-z")
    while raw:
        row, raw = raw.split(b"\0", 1)
        debug = re.match(rb"  ctime: [^\n]*\n  mtime: [^\n]*\n  dev: [^\n]*\n  uid: [^\n]*\n  size: [^\n]*\tflags: ([0-9a-f]+)\n", raw)
        if debug is None:
            _fail("Unrecognized index flags")
        flags = int(debug[1], 16)
        raw = raw[debug.end():]
        meta, name = row.split(b"\t", 1)
        tag, mode, oid, stage = meta.decode("ascii").split()
        if tag != "H" or stage != "0" or flags & (0x20000000 | 0x40000000 | 0x8000):
            _fail("Snapshot requires full stage-0 index without intent-to-add or hidden entries")
        index[name.decode("utf-8")] = {"mode": mode, "oid": oid}
    # Both settings are normally absent. Leave parsing of any present value to Git.
    present = {row.partition(b"\n")[0] for row in _git(
        repo, "config", "-z", "--get-regexp", r"^core\.(sparsecheckout|excludesfile)$").split(b"\0")}
    if (b"core.sparsecheckout" in present
            and _git(repo, "config", "--bool", "--get", "core.sparseCheckout").strip() == b"true"):
        _fail("Sparse checkout is unsupported")
    configured = (_git(repo, "config", "--path", "--get", "core.excludesFile").decode().strip()
                  if b"core.excludesfile" in present else "")
    return {"source_head": head, "head_tree": head_tree, "index_tree_sha256": _digest(index),
            "git_object_format": object_format}, head_files, index, (Path(local.strip()), configured)


def _user_config():
    """Where Git looks for the user's own ignore rules, or None when it has no home directory either."""
    if os.environ.get("XDG_CONFIG_HOME"):
        return Path(os.environ["XDG_CONFIG_HOME"])
    try:
        return Path.home() / ".config"
    except RuntimeError:  # Acceptance tests run without user variables.
        return Path(os.environ["HOME"]) / ".config" if os.environ.get("HOME") else None


def _ignore_fingerprint(repo, selected, rules, *, portable=False):
    # Rules only, not a scan of ignored/unselected contents or the Git directory.
    paths = {repo / ".gitignore"}
    for name in selected:
        paths.update(repo / parent / ".gitignore" for parent in Path(name).parents if str(parent) != ".")
    local, configured = rules
    user = None if configured else _user_config()
    global_ignore = Path(configured) if configured else user and user / "git/ignore"
    paths.add(local)
    inputs = {str(path): path for path in paths}
    if global_ignore:
        path = global_ignore if global_ignore.is_absolute() else repo / global_ignore
        inputs["global" if portable else str(path)] = path
    # Relay controllers can have different homes. Bind the global rules by role and bytes.
    result = {"global": None} if portable else {}
    for key, path in sorted(inputs.items()):
        # A missing ancestor is a missing rule; existing ancestors must be safe.
        ancestor = path.parent
        while not os.path.lexists(ancestor):
            ancestor = ancestor.parent
        _directory(ancestor)
        raw = _read(path.parent, path.name) if os.path.lexists(path) else None
        result[key] = None if raw is None else _hash(raw)
    return _digest(result)


def _ignored(repo, paths):
    return set(_git(repo, "check-ignore", "--no-index", "-z", "--stdin",
                    data=b"".join(p.encode("utf-8") + b"\0" for p in paths)).decode("utf-8").split("\0"))


def expand_read_scope(repo):
    """Expand whole-project selection from HEAD/index only; never add untracked files."""
    repo = _directory(repo)
    _, heads, index, _ = _trees(repo)
    reasons, included, excluded = {}, [], []
    for path in sorted(heads.keys() | index.keys()):
        reason = _denied(path)
        try:
            _path(path)
        except LedgerError:
            reason = "unsafe_path"
        if (index.get(path) or heads[path])["mode"] not in {"100644", "100755"}:
            reason = "git_link_or_submodule"
        reasons[path] = reason
    ignored = _ignored(repo, [path for path, reason in reasons.items() if not reason])
    for path, reason in reasons.items():
        reason = reason or ("ignored" if path in ignored else None)
        if reason:
            excluded.append({"path": path, "reason": reason})
        else:
            included.append(path)
    return _paths(included), excluded


def _source(repo, reads, writes, limits, excluded=(), *, portable=False):
    state, heads, index, rules = _trees(repo)
    selected = _paths([*reads, *writes])
    if portable:
        state["portable_ignore"] = True
    state["ignore_rules_sha256"] = _ignore_fingerprint(repo, selected, rules, portable=portable)
    if len(selected) > limits.max_files:
        _fail("Snapshot file count budget exceeded")
    ignored = _ignored(repo, selected)
    files, blobs, modes = {}, {}, {}
    seen = {}

    def allowed():
        for path in selected:
            if _denied(path) or path in ignored:
                _fail("Explicit scope includes an excluded path")
            yield path

    def look(path):
        return path, _read(repo, path, limits.max_file_bytes, check_streams=True)
    with _Blobs(*_git_command(repo, "cat-file", "--batch")) as objects:
        for path, raw in in_order(look, allowed()):
            mode = (index.get(path) or heads.get(path) or {"mode": "100644"})["mode"]
            record = {"included": raw is not None, "reason": None if raw is not None else "absent", "worktree": None}
            for label, table in (("head", heads), ("index", index)):
                item = table.get(path)
                if item is not None:
                    if item["mode"] not in {"100644", "100755"}:
                        _fail("Git metadata, submodules and link modes are forbidden")
                    oid = item["oid"]
                    if oid not in seen:  # HEAD and index usually share one object.
                        blob = objects.read(oid, limits.max_file_bytes)
                        seen[oid] = {"sha256": _hash(blob), "bytes": len(blob)}
                    item = item | seen[oid]
                record[label] = item
            if raw is not None:
                if os.name != "nt" and (path in index or path in heads):
                    mode = "100755" if (repo / path).stat().st_mode & 0o111 else "100644"
                blobs[path], modes[path] = raw, mode
                record["worktree"] = _entry(raw) | {"mode": mode}
            action = writes.get(path)
            if action == "create" and (raw is not None or path in heads or path in index):
                _fail("Create target already exists in source or baseline")
            if action in {"modify", "delete"} and raw is None:
                _fail("Modify/delete target is absent from baseline")
            if raw is None and path not in heads and path not in index and action != "create":
                _fail("Read scope must name an existing or tracked file")
            files[path] = record
    if sum(len(b) for b in blobs.values()) > limits.max_bytes:
        _fail("Snapshot total byte budget exceeded")
    return state | {"schema_version": "1.0", "files": files, "excluded": list(excluded)}, blobs, modes


def _outside(path):
    path = Path(os.path.abspath(path))
    for parent in (path, *path.parents):
        if os.path.lexists(parent):
            _directory(parent)
        if os.path.lexists(parent / ".git"):
            _fail("Snapshot storage must stay outside Git worktrees")
    return path.resolve()


def _validate_pins(pins, run_id):
    roles, runs = [], {run_id}
    for pin in pins:
        if (not isinstance(pin, dict) or pin.keys() != {"participant", "round", "run_id", "receipt_sha256"}
                or pin["participant"] not in ("worker-1", "worker-2") or pin["participant"] in roles
                or type(pin["round"]) is not int or pin["round"] < 1
                or not valid_id(RUN_ID, pin["run_id"]) or pin["run_id"] in runs
                or not valid_id(SHA256, pin["receipt_sha256"])):
            _fail("Invalid or duplicate overlay source")
        roles.append(pin["participant"])
        runs.add(pin["run_id"])
    if roles != sorted(roles):
        _fail("Unsorted overlay sources")
    return set(roles)


def _check_budget(files, limits):
    if (len(files) > limits.max_files or sum(e["bytes"] for e in files.values()) > limits.max_bytes
            or any(e["bytes"] > limits.max_file_bytes for e in files.values())):
        _fail("Team snapshot budget exceeded")


def _validate_overlay(snapshot, source, base):
    """Check the complete team base projection, without opening any live paths."""
    reads, writes, modes = snapshot["read_scope"], snapshot["write_scope"], snapshot["modes"]
    paths = base["files"].keys()
    if (not valid_id(RUN_ID, snapshot["run_id"]) or snapshot["workspace_format"] != "directory-v1"
            or snapshot["source_manifest_sha256"] != _digest(source)
            or snapshot["base_manifest_sha256"] != _digest(base)
            or snapshot["read_scope_sha256"] != _digest(reads) or snapshot["write_scope_sha256"] != _digest(writes)
            or snapshot["limits_sha256"] != _digest(snapshot["limits"])
            or snapshot["exclusion_rules_sha256"] != _digest(RULES)
            or not writes or set(writes.values()) != {"modify"} or reads != _paths(reads)
            or paths != set(reads).union(writes) or paths != source["files"].keys() or paths != modes.keys()):
        _fail("Team snapshot requires a common scope of existing files")
    _check_budget(base["files"], _limits(snapshot["limits"]))

    pins, replacements = snapshot.get("overlay_sources", []), snapshot.get("overlay_files", {})
    if ("overlay_sources" in snapshot or "overlay_files" in snapshot) and (
            not isinstance(pins, list) or not pins or not isinstance(replacements, dict)
            or not replacements or not replacements.keys() <= paths):
        _fail("Incomplete overlay metadata")
    roles = _validate_pins(pins, snapshot["run_id"])
    owned = {role: set() for role in roles}
    for path in _paths(paths):
        original, entry = source["files"][path]["worktree"], base["files"][path]
        if (_denied(path) or not original or original["mode"] not in ("100644", "100755")
                or modes[path] not in ("100644", "100755")):
            _fail("Invalid team snapshot path or mode")
        if path in replacements:
            pin = replacements[path]
            role = pin.get("participant")
            if (role not in roles or not valid_id(SHA256, entry["sha256"])
                    or pin != {"participant": role, "sha256": entry["sha256"], "mode": modes[path]}):
                _fail("Overlay file does not match pinned content")
            owned[role].add(path)
        elif original != entry | {"mode": modes[path]}:
            _fail("Unpinned team snapshot change")
    for files in owned.values():
        if not files or (files.intersection(writes) and files != writes.keys()):
            _fail("Empty or partially overlapping overlay scope")


def _validate_delivery_changes(snapshot, delivery, base, candidate):
    """A sealed round must actually change only its own existing files."""
    from . import delivery_artifact as da

    before, after = base["files"], candidate["files"]
    old_modes, new_modes = delivery["base_modes"], delivery["candidate_modes"]
    if (old_modes != snapshot["modes"] or after.keys() != before.keys() or new_modes.keys() != before.keys()
            or not set(new_modes.values()) <= {"100644", "100755"}
            or _digest(candidate) != delivery["candidate_manifest_sha256"]):
        _fail("Invalid team delivery files or modes")
    _check_budget(after, _limits(snapshot["limits"]))
    changes = {p for p in before if before[p] != after[p] or old_modes[p] != new_modes[p]}
    if not changes or not changes <= snapshot["write_scope"].keys():
        _fail("Empty or out-of-scope team delivery")
    declared = {c["path"]: c for c in delivery["changes"]}
    if len(delivery["changes"]) != len(changes) or declared.keys() != changes:
        _fail("Team delivery change list mismatch")
    for p in changes:
        expected = {"action": "modify", "before_mode": old_modes[p], "after_mode": new_modes[p],
                    "before_sha256": before[p]["sha256"], "after_sha256": after[p]["sha256"],
                    "before_bytes": before[p]["bytes"], "after_bytes": after[p]["bytes"]}
        if any(declared[p].get(k) != v for k, v in expected.items()):
            _fail("Team delivery change details mismatch")
    limits = da._limits(delivery["limits"])
    lines = [change[key] for change in declared.values() for key in ("added_lines", "deleted_lines")]
    if (len(changes) > limits.max_changed_paths or any(after[p]["bytes"] > limits.max_after_file_bytes for p in changes)
            or sum(after[p]["bytes"] for p in changes) > limits.max_after_total_bytes
            or any(type(n) is not int or n < 0 for n in lines) or sum(lines) > limits.max_changed_lines
            or not 0 < delivery["files"]["artifact.patch"]["bytes"] == delivery["patch_bytes"] <= limits.max_patch_bytes):
        _fail("Team delivery budget exceeded")


def _apply_overlays(overlays, run_id, repo, repo_identity, source, blobs, modes, limits, workspace, control):
    # Local import: the collector itself uses the directory snapshot primitives.
    from . import delivery_artifact as da

    if any(not isinstance(o, OverlaySource) or not isinstance(o.delivery, da.SealedDelivery)
           or not isinstance(o.delivery.path, Path) or not isinstance(o.participant, str) for o in overlays):
        _fail("Expected pinned overlay deliveries")
    ordered = sorted(overlays, key=lambda o: o.participant)
    pins = [{"participant": o.participant, "round": o.round, "run_id": o.delivery.run_id,
             "receipt_sha256": o.delivery.receipt_sha256} for o in ordered]
    _validate_pins(pins, run_id)
    replacements = {}
    for overlay in ordered:
        sealed = overlay.delivery
        root = _outside(sealed.path)
        if any(root.is_relative_to(p) or p.is_relative_to(root) for p in (workspace.parent, control.parent)):
            _fail("Overlay delivery must be separate from the new snapshot")
        receipt = da.verify_delivery(sealed)
        raw = _read(root, "snapshot.receipt.json", 32 * da.MIB, check_streams=True)
        if raw is None or _hash(raw) != receipt["snapshot_receipt_sha256"]:
            _fail("Overlay snapshot changed during preparation")
        prior = da._json(raw, canonical=True)
        old_workspace = Path(prior["workspace_path"])
        if (prior["repo_path"] != str(repo) or prior["repo_identity"] != repo_identity
                or prior["run_id"] != sealed.run_id or receipt["source_head"] != source["source_head"]
                or receipt["source_manifest_sha256"] != _digest(source)
                or any(p.is_relative_to(old_workspace) or old_workspace.is_relative_to(p)
                       for p in (root, workspace, control))):
            _fail("Different overlay source or invalid workspace")
        base = {"files": {p.removeprefix("base/"): e for p, e in receipt["files"].items() if p.startswith("base/")}}
        candidate = {"files": {p.removeprefix("candidate/"): e for p, e in receipt["files"].items()
                               if p.startswith("candidate/")}}
        _validate_overlay(prior, source, base)
        _validate_delivery_changes(prior, receipt, base, candidate)
        scope = prior["write_scope"]
        if replacements.keys() & scope.keys():
            _fail("Overlapping or inconsistent overlay scope")
        for path in scope:
            raw = _read(root / "candidate", path, limits.max_file_bytes, check_streams=True)
            if raw is None or _entry(raw) != receipt["files"]["candidate/" + path]:
                _fail("Overlay file changed during preparation")
            blobs[path], modes[path] = raw, receipt["candidate_modes"][path]
            replacements[path] = {"participant": overlay.participant, "sha256": _hash(raw), "mode": modes[path]}
    return {"overlay_sources": pins, "overlay_files": replacements}


def _check_copy(root, limits, base, modes):
    if inventory(root, limits, check_streams=True) != base:
        _fail("Snapshot bytes differ from base manifest")
    if os.name != "nt" and any(("100755" if (root / p).stat().st_mode & 0o111 else "100644") != mode
                               for p, mode in modes.items()):
        _fail("Snapshot modes differ from receipt")


def write_all(destination, contents, modes):
    """Write (path, bytes) pairs one file at a time per worker. Each file is complete or absent, as before."""
    def write(item):
        path, raw = item
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(target, raw)
        if os.name != "nt":
            target.chmod(0o755 if modes[path] == "100755" else 0o644)
    for _ in in_order(write, contents):
        pass


def _publish_snapshot(workspace, control, receipt, source, base, blobs, limits, check_inputs):
    """Publish across disjoint roots. A pending receipt is never a trust anchor."""
    staging = control.with_name("snapshot.pending")
    resume = os.path.lexists(staging)
    with TemporaryDirectory(dir=workspace.parent) as work, TemporaryDirectory(dir=control.parent) as records:
        if resume:
            # Only the timestamp is reused. Rebuild everything else from the
            # requested scopes, the original project and pinned deliveries.
            stage = _directory(staging)
            raw = _read(stage, "snapshot.receipt.json", 32 * 1024 * 1024, check_streams=True)
            if raw is None:
                _fail("Incomplete pending snapshot")
            try:
                created = json.loads(raw)["created_at"]
                stamp = datetime.fromisoformat(created)
            except (KeyError, TypeError, ValueError, OverflowError, RecursionError) as exc:
                raise LedgerError(20, "Invalid pending snapshot receipt") from exc
            if stamp.tzinfo != timezone.utc or stamp.isoformat() != created:
                _fail("Invalid pending snapshot time")
            parked = workspace.parent / (".pending-" + _hash(raw))
            tree = workspace if os.path.lexists(workspace) else parked
            if tree == workspace and os.path.lexists(parked):
                _fail("Ambiguous pending workspace")
        else:
            stage, tree = Path(records) / "records", Path(work) / "tree"
            stage.mkdir()
            for destination in (tree, stage / "base"):
                destination.mkdir()
                write_all(destination, blobs.items(), receipt["modes"])
            created = datetime.now(timezone.utc).isoformat()

        receipt = receipt | {"workspace_identity": _identity(_directory(tree)), "created_at": created}
        documents = {"snapshot.receipt.json": receipt, "base.manifest.json": base, "source.manifest.json": source}
        if not resume:
            for name, value in documents.items():
                atomic_write(stage / name, canonical(value))

        def verify_copies(records_root, work_root):
            for name, value in documents.items():
                if _read(records_root, name, 32 * 1024 * 1024, check_streams=True) != canonical(value):
                    _fail("Pending snapshot differs from verified inputs")
            if {p.name for p in records_root.iterdir()} != {"base", *documents}:
                _fail("Unexpected pending snapshot contents")
            for root in (work_root, records_root / "base"):
                _check_copy(root, limits, base, receipt["modes"])

        verify_copies(stage, tree)
        check_inputs()
        digest = _digest(receipt)
        if not resume:
            # If interrupted before staging is visible the private parked
            # directory cannot be mistaken for a completed Run.
            parked = workspace.parent / (".pending-" + digest)
            if any(os.path.lexists(p) for p in (workspace, parked, control, staging)):
                _fail("Snapshot appeared during preparation")
            tree.rename(parked)
            stage.rename(staging)
            tree = parked
        if tree != workspace:
            if os.path.lexists(workspace):
                _fail("Workspace appeared during preparation")
            tree.rename(workspace)
        try:
            if "overlay_sources" in receipt:
                check_inputs()
            if os.path.lexists(control) or _identity(_directory(workspace)) != receipt["workspace_identity"]:
                _fail("Snapshot changed during publication")
            verify_copies(staging, workspace)
            staging.rename(control)
        except BaseException:
            if (not os.path.lexists(control) and not os.path.lexists(parked)
                    and _identity(_directory(workspace)) == receipt["workspace_identity"]):
                workspace.rename(parked)
            raise
        return digest


def prepare_snapshot(repo, run_id, read_scope, write_scope, limits=None, *, worktree_root, runs_root, excluded=(),
                     overlays=(), check_files=None, portable=False):
    """write_scope is a list of {path, action}; roots are explicit trusted storage.

    For a team Worker, pass one OverlaySource per accepted upstream and the
    Worker's own previous round if any. The caller supplies the dependency
    closure. Only those participants' write scopes replace the original bytes.
    """
    # Materialize independent reference values for mutable caller-owned scopes.
    # Leave one-shot iterables untouched until their usual normalization below.
    supplied = [(spec, deepcopy(spec)) for spec in (read_scope, write_scope, excluded, limits)
                if isinstance(spec, (list, tuple, set, dict))]
    if not isinstance(overlays, (list, tuple)):
        _fail("Expected a list of overlay sources")
    pinned = tuple(overlays)
    limits = _limits(limits)
    if not valid_id(RUN_ID, run_id):
        _fail("Invalid snapshot run ID")
    repo = _directory(repo)
    if Path(_git(repo, "rev-parse", "--show-toplevel").decode("utf-8").strip()).resolve() != repo:
        _fail("Source must be a Git worktree root")
    reads = _paths(read_scope)
    writes = {}
    for item in write_scope:
        if set(item) != {"path", "action"} or item["action"] not in {"create", "modify", "delete"}:
            _fail("Invalid write scope")
        path = _path(item["path"])
        if path in writes:
            _fail("Duplicate write scope path")
        writes[path] = item["action"]
    if not reads and not writes:
        _fail("Empty snapshot scope")
    if any(set(e) != {"path", "reason"} or not isinstance(e["path"], str) or not isinstance(e["reason"], str)
           or e["path"] in reads or e["path"] in writes for e in excluded):
        _fail("Invalid project exclusion records")
    worktree_root, runs_root = _outside(worktree_root), _outside(runs_root)
    if worktree_root.is_relative_to(runs_root) or runs_root.is_relative_to(worktree_root):
        _fail("Worker and control storage must be disjoint")
    workspace, control = worktree_root / run_id, runs_root / run_id / "snapshot"
    _outside(control.parent)  # A pre-existing Run directory must not redirect control writes.
    if (os.path.lexists(control) or os.path.lexists(workspace.with_name(run_id + ".pending"))
            or os.path.lexists(workspace) and not os.path.lexists(control.with_name("snapshot.pending"))):
        _fail("Snapshot already exists; refusing overwrite")
    repo_identity = _identity(repo)
    source, blobs, modes = _source(repo, reads, writes, limits, excluded, portable=portable)
    extra = {}
    if pinned:
        try:
            extra = _apply_overlays(pinned, run_id, repo, repo_identity, source, blobs, modes, limits, workspace, control)
        except LedgerError:
            raise
        except (KeyError, TypeError, AttributeError, ValueError, OverflowError, RecursionError) as exc:
            raise LedgerError(20, "Malformed overlay delivery") from exc
    base = {"files": {p: _entry(b) for p, b in blobs.items()}}
    receipt = {"schema_version": "1.0", "run_id": run_id, "workspace_kind": "disposable_worktree",
               "workspace_format": "directory-v1", "workspace_path": str(workspace),
               "repo_path": str(repo), "repo_identity": repo_identity,
               "source_manifest_sha256": _digest(source), "base_manifest_sha256": _digest(base), "modes": modes,
               "read_scope": reads, "write_scope": writes, "read_scope_sha256": _digest(reads),
               "write_scope_sha256": _digest(writes), "limits": asdict(limits), "limits_sha256": _digest(asdict(limits)),
               "exclusion_rules_sha256": _digest(RULES), **extra}
    if pinned:
        _validate_overlay(receipt, source, base)

    def check_inputs():
        if (_identity(_directory(repo)) != repo_identity or _source(repo, reads, writes, limits, excluded, portable=portable)[0] != source):
            _fail("Selected source changed during snapshot creation")
        if pinned:
            from .delivery_artifact import verify_delivery
            for overlay in pinned:
                verify_delivery(overlay.delivery)
        if tuple(overlays) != pinned or any(spec != original for spec, original in supplied):
            _fail("Snapshot inputs changed during preparation")

    if check_files is not None:
        # A new round only. Never adopt a pending or pre-existing Run in this path.
        check_files(dict(blobs))
    worktree_root.mkdir(parents=True, exist_ok=True)
    control.parent.mkdir(parents=True, exist_ok=check_files is None)
    digest = _publish_snapshot(workspace, control, receipt, source, base, blobs, limits, check_inputs)
    return SnapshotBinding(repo, worktree_root, runs_root, run_id, digest)


def _load(binding, *, allow_missing=False):
    if not valid_id(RUN_ID, binding.run_id):
        _fail("Invalid snapshot binding run ID")
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                _fail("Duplicate JSON key")
            result[key] = value
        return result
    values = []
    _outside(binding.worktree_root)
    _outside(binding.runs_root)
    _directory(binding.control)
    for name in ("snapshot.receipt.json", "source.manifest.json", "base.manifest.json"):
        raw = _read(binding.control, name, 32 * 1024 * 1024, check_streams=True)
        value = json.loads(raw, object_pairs_hook=pairs, parse_constant=lambda _: _fail("Non-finite JSON"))
        if canonical(value) != raw:
            _fail("Noncanonical snapshot JSON")
        values.append(value)
    receipt, source, base = values
    if (_digest(receipt) != binding.receipt_sha256 or receipt["workspace_format"] != "directory-v1"
            or receipt["workspace_path"] != str(binding.workspace) or receipt["run_id"] != binding.run_id
            or receipt["repo_path"] != str(binding.repo) or receipt["source_manifest_sha256"] != _digest(source)
            or receipt["base_manifest_sha256"] != _digest(base) or receipt["exclusion_rules_sha256"] != _digest(RULES)
            or receipt["read_scope_sha256"] != _digest(receipt["read_scope"])
            or receipt["write_scope_sha256"] != _digest(receipt["write_scope"])
            or receipt["limits_sha256"] != _digest(receipt["limits"])):
        _fail("Snapshot binding or manifest mismatch")
    if (not (allow_missing and not os.path.lexists(binding.workspace))
            and receipt["workspace_identity"] != _identity(_directory(binding.workspace))):
        _fail("Snapshot workspace identity changed")
    if "overlay_sources" in receipt or "overlay_files" in receipt:
        _validate_overlay(receipt, source, base)
    return receipt, source, base


def check_snapshot(binding):
    """Pre-launch check; later export/verify can call check_source separately."""
    receipt, _, base = _load(binding)
    check_source(binding)
    limits = _limits(receipt["limits"])
    for root in (binding.workspace, binding.control / "base"):
        _check_copy(root, limits, base, receipt["modes"])
    return receipt


def check_source(binding):
    """Recompute selected bytes plus HEAD/index tree fingerprints; fail stale."""
    receipt, source, _ = _load(binding)
    if (_identity(_directory(binding.repo)) != receipt["repo_identity"]
            or _source(binding.repo, receipt["read_scope"], receipt["write_scope"],
                       _limits(receipt["limits"]), source["excluded"], portable=source.get("portable_ignore"))[0] != source):
        _fail("Selected source or HEAD/index tree is stale")
    return source


def cleanup_snapshot(binding, *, apply=False, state=None, acceptance_status="PENDING", expired=False,
                     tree_empty=False, active_checks=False, quarantined=False):
    """Snapshot filesystem primitive. The delivery service supplies observed Run retention/process evidence.

    Keep control evidence for Run cleanup. Default is a dry-run, never open a DB.
    """
    if (state == "DELIVERED" or state not in {"FAILED", "FAILED_PRE_SUBMIT", "CANCELLED", "ABANDONED", "SUCCEEDED"}
            or (state == "SUCCEEDED" and acceptance_status not in {"ACCEPTED", "REJECTED"})
            or not expired or not tree_empty or active_checks or quarantined):
        return {"eligible": False, "removed": False}
    receipt, _, _ = _load(binding, allow_missing=True)
    if not os.path.lexists(binding.workspace):
        return {"eligible": True, "removed": False}
    inventory(binding.workspace, receipt["limits"], allow_empty=True)
    if apply:
        def remove(folder):
            _directory(folder)
            with os.scandir(folder) as entries:
                children = sorted(e.name for e in entries)
            for name in children:
                path = folder / name
                if stat.S_ISDIR(path.lstat().st_mode):
                    _info(path, True)
                    remove(path)
                else:
                    _info(path)
                    path.unlink()
            folder.rmdir()
        remove(binding.workspace)
    return {"eligible": True, "removed": apply}
