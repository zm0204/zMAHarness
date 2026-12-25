"""Working copies of a relay task: what is in one, what changed, and why something cannot go back.

An AI edits a copy with ordinary tools, so nothing in it is trusted. Reading never follows a link, and a
secret is reported by file name only. The snapshot checks run again on everything that is written back.
"""
from collections import Counter
from dataclasses import dataclass, field, replace
import os
from pathlib import Path
import shutil
import stat
from tempfile import TemporaryDirectory
import unicodedata

from . import delegate_workspace as dw, delivery_artifact as artifact, scope_files
from .ledger import LedgerError

IGNORED_FILES = 200
# Created by running the project's own tests in the copy. Never carried over, never written back.
CACHES = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
REASONS = scope_files.REASONS | {
    "link": "是連結或特殊檔案，請移除",
    "git": "副本裡不能有 Git 專案，請移除這個 .git",
    "outside": "不在可以改的範圍，請還原成原本的內容，或刪掉新增的檔案",
    "missing": "不見了。這一版不支援刪除和改名，請把它放回來",
    "case": "和另一個檔案或資料夾只差大小寫，請換一個名稱",
    "taken": "專案裡已經有同名的檔案（只差大小寫也算），不會覆寫",
    "tracked": "在 Git 裡還有紀錄，只是專案裡已經刪掉，這一版不能重建同名檔案",
    "rules": "會改變 Git 的忽略規則，寫回時無法確認專案沒有變動，這一版不能改 .gitignore",
    "unreadable": "讀不到，可能正被其他程式使用",
}

# Why something stayed in the old copy when a new one was made.
LEFT = {
    "link": "是連結或特殊檔案",
    "git": "是副本裡的 Git 專案",
    "unsafe": "太大",
    "ignored": "被專案的 .gitignore 排除，也不在可以改的範圍",
    "many": f"被專案的 .gitignore 排除，而且這種檔案超過 {IGNORED_FILES} 個",
    "large": "被專案的 .gitignore 排除，而且太大",
    "unknown": "是開始後新增的，現在不能核對專案，分不出是不是自動產生的檔案",
}


def fold(path):
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", path).casefold())


@dataclass
class Scan:
    """entries holds every file that would exist after writeback, blobs only the changed ones."""
    entries: dict
    modes: dict
    blobs: dict = field(default_factory=dict)
    problems: list = field(default_factory=list)
    generated: list = field(default_factory=list)
    ignored: list = field(default_factory=list)  # New files in scope that the project's ignore rules exclude.

    @property
    def changed(self):
        return sorted(self.blobs)

    @property
    def digest(self):
        return dw._digest({"files": self.entries, "modes": self.modes})


def in_scope(path, files, folders):
    return path in files or any(path.startswith(folder) for folder in folders)


def _mode(info, original):
    if os.name == "nt":
        return original or "100644"
    return "100755" if info.st_mode & 0o111 else "100644"


def _ignored(repo, paths):
    try:
        return dw._ignored(repo, paths) if paths else set()
    except LedgerError:  # Git refuses to answer about a name behind a link. Then nothing counts as ignored.
        return set()


def _raw(path, limit):
    """Bytes of one ordinary file, or a reason it cannot be used."""
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400 or info.st_nlink != 1:
            return None, "link"
        if info.st_size > limit:
            return None, "unsafe"
        raw = path.read_bytes()
        after = path.lstat()
    except OSError:
        return None, "unreadable"
    if (after.st_ino, after.st_mtime_ns, after.st_size) != (info.st_ino, info.st_mtime_ns, len(raw)):
        return None, "unreadable"
    return (raw, info), None


def _walk(root):
    """Yield (relative path, reason, info). A refused folder is reported once and never entered."""
    pending = [("", root)]
    while pending:
        prefix, folder = pending.pop()
        try:
            with os.scandir(folder) as found:
                names = sorted(entry.name for entry in found)
        except OSError:
            yield prefix.rstrip("/"), "unreadable"
            continue
        for name in names:
            relative, target = prefix + name, folder / name
            try:
                info = target.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                yield relative, "unreadable"
                continue
            if name.casefold() == ".git":
                yield relative, "git"
            elif stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                yield relative, "link"
            elif stat.S_ISDIR(info.st_mode):
                if name in CACHES:
                    yield relative + "/", "cache"
                else:
                    pending.append((relative + "/", target))
            else:
                yield relative, None


def scan(root, repo, base, modes, files, folders):
    """Compare a copy with its starting content. Nothing is written and no link is followed.

    repo is None while the project is away. Then nobody can tell which new files its rules ignore, so what is
    in scope counts as work and the rest as generated.
    """
    root = dw._directory(root)
    limit = dw.SnapshotLimits().max_file_bytes
    result = Scan(dict(base), dict(modes))
    seen, new = set(), {}
    for path, reason in _walk(root):
        if reason == "cache":
            result.generated.append(path)
            continue
        if reason:
            result.problems.append((path, reason))
            continue
        found, reason = _raw(root / path, limit)
        if path in base:
            seen.add(path)
        if reason:
            result.problems.append((path, reason))
            continue
        raw, info = found
        entry, mode = dw._entry(raw), _mode(info, modes.get(path))
        if path in base:
            if entry == base[path] and mode == modes[path]:
                continue
            if not in_scope(path, files, folders):
                result.problems.append((path, "outside"))
                continue
        new[path] = (raw, entry, mode)
    refused = {path for path, _ in result.problems}
    for path in sorted(base.keys() - seen):
        if not any(path.startswith(name + "/") for name in refused):
            result.problems.append((path, "missing"))

    added = [path for path in new if path not in base]
    unsafe = {path for path in added if _unsafe(path)}
    private = {path for path in added if dw._denied(path)}
    ask = [path for path in added if path not in unsafe and path not in private]
    ignored = _ignored(repo, ask) if repo else {path for path in ask if not in_scope(path, files, folders)}
    # Names already used by the project copy, at every folder level.
    names = {}
    for path in base:
        parts = path.split("/")
        for n in range(1, len(parts) + 1):
            names["/".join(parts[:n])] = True
    folded = {}
    for name in names:
        folded.setdefault(fold(name), name)
    for path in sorted(new):
        raw, entry, mode = new[path]
        reason = None
        if path in private:
            reason = "private"
        elif scope_files._content_reason(root, path) == "secret":
            reason = "secret"
        elif path in ignored:
            (result.ignored if in_scope(path, files, folders) else result.generated).append(path)
            continue
        elif not in_scope(path, files, folders):
            reason = "outside"
        elif path in unsafe:
            reason = "unsafe"
        elif path.rpartition("/")[2] == ".gitignore":
            reason = "rules"
        else:
            reason = scope_files._content_reason(root, path)
            if reason is None and path not in base:
                parts = path.split("/")
                for n in range(1, len(parts) + 1):
                    name = "/".join(parts[:n])
                    if folded.setdefault(fold(name), name) != name:
                        reason = "case"
                        break
        if reason:
            result.problems.append((path, reason))
            continue
        result.blobs[path], result.entries[path], result.modes[path] = raw, entry, mode
    result.problems.sort()
    result.generated.sort()
    result.ignored.sort()
    return result


def _unsafe(path):
    try:
        dw._path(path)
    except (LedgerError, ValueError):
        return True
    return False


def write(root, blobs, modes):
    """Fill a folder that nobody can see yet. It only counts once it is moved into place."""
    for path, raw in blobs.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        target.chmod(0o755 if modes[path] == "100755" else 0o644)


def clone(source, destination, repo, files=(), folders=(), *, known=()):
    """Carry the copy over exactly as it is now, wrong files included, so that the next AI can see them.

    Links and tool caches stay behind, and so do ignored files unless they are small, few and in scope. Return
    {name: why} for everything that was left, a word of LEFT. A file that cannot be read stops all of it: the
    next AI would take it for deleted, and the work in it would be gone without a word.

    repo is None while the project is away. Then every file that is not known from the start may be ignored, and
    the same goes for a project whose Git does not answer.
    """
    limits = dw.SnapshotLimits()
    destination.mkdir()
    paths, left, unread = [], {}, []
    for path, reason in _walk(dw._directory(source)):
        if reason == "unreadable":
            unread.append(path or "副本")
        elif reason:
            left.update({path: reason} if reason != "cache" else {})
        else:
            paths.append(path)
    ask = [path for path in paths if not _unsafe(path) and not dw._denied(path)]
    # A tracked file stays tracked even when a rule would ignore it now. The names alone can be listed at any
    # time, also in the middle of a merge.
    ignored, sure = set(paths).difference(known), False
    if repo:
        try:
            tracked = dw._git(repo, "ls-files", "-z").decode("utf-8").split("\0")
            ignored, sure = _ignored(repo, ask).difference(tracked), True
        except (LedgerError, UnicodeDecodeError):
            pass
    # Work and build output look alike here, so keep a normal amount of it rather than lose somebody's work.
    keep = {path for path in ignored if in_scope(path, files, folders)}
    many = len(keep) > IGNORED_FILES
    for path in paths:
        if path in ignored:
            reason = ("ignored" if path not in keep else "many" if many
                      else "large" if _size(source / path) > limits.max_file_bytes else None)
            if reason:
                left[path] = reason if sure else "unknown"
                continue
        for attempt in range(3):
            found, reason = _raw(source / path, limits.max_bytes)
            if reason != "unreadable":
                break
        if reason == "unreadable":
            unread.append(path)
            continue
        if reason:
            left[path] = reason
            continue
        raw, info = found
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        target.chmod(0o755 if os.name != "nt" and info.st_mode & 0o111 else 0o644)
    if unread:
        names = "、".join(map(scope_files._shown, unread[:8])) + (f" 等 {len(unread)} 個" if len(unread) > 8 else "")
        raise LedgerError(20, f"副本裡的 {names} 讀不到，可能正被其他程式使用。這次沒有改變任何東西，"
                              "請關掉使用它的程式，再執行一次同一個指令")
    return dict(sorted(left.items()))


def _size(path):
    try:
        return path.lstat().st_size
    except OSError:
        return 0


def fingerprint(root):
    """Enough to notice that somebody kept editing a copy that is no longer used."""
    limit = dw.SnapshotLimits().max_bytes
    rows = {}
    for path, reason in _walk(dw._directory(root)):
        if reason != "cache":
            found = None if reason else _raw(root / path, limit)[0]
            rows[path] = dw._entry(found[0]) if found else "unread"
    return dw._digest(rows)


# ---- A new starting point: what the project changed against what the copy changed ----------------------
def exact(repo, path):
    """Whether this very name exists. On Windows a name that differs only in case would open as well."""
    current = Path(repo)
    for part in path.split("/"):
        try:
            if part not in os.listdir(current):
                return False
        except OSError:
            return False
        current /= part
    return True


def moved(old, new):
    """{path: change} for every shareable file that is not the same at both starting points."""
    def state(baseline, path):
        return baseline["files"].get(path), baseline["modes"].get(path)
    return {path: "新增" if path not in old["files"] else "刪除" if path not in new["files"] else "修改"
            for path in sorted(old["files"].keys() | new["files"].keys()) if state(old, path) != state(new, path)}


def _alike(one, other):
    """How much of the larger file both have, line by line. Very short files prove nothing."""
    a, b = (Counter(line.strip() for line in raw.splitlines() if line.strip()) for raw in (one, other))
    common = (a & b).total()
    return common / max(a.total(), b.total()) if common >= 3 else 0


def renames(old, new, before, after):
    """{new name: old name} for files that the project most likely renamed between two starting points.

    Git records no renames either, so this is a guess that is only ever offered as one. The same name in
    another case is certain, then comes the same content, then content that is at least half the same.
    """
    gone = sorted(old["files"].keys() - new["files"].keys())
    come = sorted(new["files"].keys() - old["files"].keys())
    compare, texts, found = len(gone) * len(come) <= 2000, {}, []

    def text(name, read):
        if name not in texts:
            texts[name] = read(name) or b""
        return texts[name]
    for name in gone:
        for other in come:
            if fold(name) == fold(other):
                score = 3
            elif old["files"][name] == new["files"][other] and old["files"][name]["bytes"]:
                score = 2 if name.rpartition("/")[2] == other.rpartition("/")[2] else 1
            else:
                score = _alike(text(name, before), text(other, after)) if compare else 0
            if score >= 0.5:
                found.append((-score, name, other))
    result = {}
    for _, name, other in sorted(found):
        if other not in result and name not in result.values():
            result[other] = name
    return result


def _prefixes(path):
    parts = path.split("/")
    return [("/".join(parts[:n]), n == len(parts)) for n in range(1, len(parts) + 1)]


def same_place(one, other):
    """Two different paths that cannot both exist everywhere: only the case differs, or one is a folder."""
    for a, b in zip(_prefixes(one), _prefixes(other)):
        if fold(a[0]) != fold(b[0]):
            return False
        if a != b or a[1]:
            return True
    return False


def compare(root, old, new):
    """Return (take, conflicts) for a private clone of the working copy. Nothing is written.

    take lists the paths that only the project changed. A conflict is a path that both sides changed, or a
    name in the copy that cannot stand next to a new project file.
    """
    limit = dw.SnapshotLimits().max_bytes
    present = {path for path, reason in _walk(root) if not reason}
    take, conflicts = [], []
    for path, change in moved(old, new).items():
        start = (old["files"].get(path), old["modes"].get(path))
        project = (new["files"].get(path), new["modes"].get(path))
        mine = (None, None)
        if path in present:
            found, reason = _raw(root / path, limit)
            if reason:
                raise LedgerError(20, f"{scope_files._shown(path)} {REASONS[reason]}，這次沒有改變任何東西")
            mine = dw._entry(found[0]), _mode(found[1], start[1] or project[1])
        # A file that is gone from the copy was never going to be deleted in the project either.
        if mine == project:
            continue
        if mine[0] is None or mine == start:
            take.append(path)
        else:
            conflicts.append(dict(path=path, change=change))
    names = {}
    for path in sorted(present.difference(take)):
        for name, whole in _prefixes(path):
            names.setdefault(fold(name), {})[name, whole] = path
    known = {row["path"] for row in conflicts}
    for path in sorted(new["files"].keys() - old["files"].keys()):
        for name, whole in _prefixes(path):
            for other, mine in names.get(fold(name), {}).items():
                if other != (name, whole) and mine not in known:
                    known.add(mine)
                    conflicts.append(dict(path=mine, change="同名", other=path))
    return take, conflicts


def advance(root, take, blobs, modes):
    """Bring the project's own changes into the clone. Deletions first: a folder may have become a file."""
    for path in take:
        target = root / path
        # On Windows the old name also opens a file whose name differs only in case. That one is a new file.
        if path not in blobs and exact(root, path):
            target.unlink()
            for parent in list(target.relative_to(root).parents)[:-1]:
                try:
                    (root / parent).rmdir()
                except OSError:
                    break
    # A file that the project turned into a folder, or the other way round, was removed just above.
    write(root, {path: blobs[path] for path in take if path in blobs}, modes)


def taken(repo, path):
    """Whether the project has anything at this new path, comparing every level without regard to case."""
    current = Path(repo)
    for part in path.split("/"):
        try:
            with os.scandir(current) as found:
                names = [entry.name for entry in found]
        except NotADirectoryError:
            return True
        except FileNotFoundError:
            return False
        same = [name for name in names if fold(name) == fold(part)]
        if not same:
            return False
        if same != [part]:
            return True
        current /= part
    return True


def measure(base_root, base, base_modes, scan_result, *, limits=None):
    """Lines per changed file, counted by the same private Git comparison that seals the delivery."""
    changed = scan_result.changed
    if not changed:
        return [], b""
    before = {path: base[path] for path in changed if path in base}
    after = {path: scan_result.entries[path] for path in changed}
    changes = {path: {} for path in changed}
    # Count first, judge later: an oversized change still has to be explained file by file.
    roomy = replace(artifact.DeliveryLimits(), max_changed_paths=10_000, max_changed_lines=10 ** 9,
                    max_patch_bytes=256 * artifact.MIB)
    with TemporaryDirectory(prefix="mah-relay-") as temporary:
        work = Path(temporary) / "after"
        work.mkdir()
        write(work, scan_result.blobs, scan_result.modes)
        store = artifact._Git(Path(temporary) / "git")
        old, _ = store.tree(base_root, {"files": before}, {p: base_modes[p] for p in before}, "before")
        new, _ = store.tree(work, {"files": after}, {p: scan_result.modes[p] for p in after}, "after")
        patch = artifact._diff(store, old, new, changes, roomy)
    rows = []
    for path in changed:
        row = dict(path=path, action="modify" if path in base else "create",
                   added_lines=changes[path]["added_lines"], deleted_lines=changes[path]["deleted_lines"])
        if path in base:
            mark = artifact.line_endings(dw._read(base_root, path), scan_result.blobs[path], row["deleted_lines"])
            if mark == "only" or mark and row["added_lines"]:
                row["line_endings"] = mark
        rows.append(row)
    return rows, patch


def remove(folder):
    """Delete a folder this program prepared and never handed out."""
    if os.path.lexists(folder):
        dw._info(folder, True)
        shutil.rmtree(folder)
