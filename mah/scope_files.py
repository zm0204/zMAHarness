"""Turn chosen folders into explicit files, and say why a file is left out.

Nothing here grants access. Every file, expanded or listed one by one, still passes the snapshot checks
when the card is prepared. This module applies the same rules first, so that it can name each file.
"""
import os
import re
import unicodedata

from . import delegate_workspace as dw
from .ledger import LedgerError

REASONS = {
    "private": "是私人檔案或 AI 設定",
    "ignored": "被 .gitignore 的規則排除",
    "secret": "看起來含密碼或金鑰",
    "not_text": "不是 UTF-8 文字檔",
    "unsafe": "是連結、子模組、過大，或路徑不安全",
}
_NOT_PLAIN = "Snapshot requires UTF-8 text without secrets, NUL or LFS pointers"
# Snapshot refusals that concern one listed file but do not say which.
_UNNAMED = frozenset({
    _NOT_PLAIN, "Explicit scope includes an excluded path", "Excluded path inside snapshot",
    "Snapshot refuses links, reparse points and special files", "Snapshot file byte budget exceeded",
    "Git blob exceeds snapshot file budget", "Unsafe snapshot path", "Expected an explicit relative file path",
    "Snapshot cannot cross a nested Git repository", "Git metadata, submodules and link modes are forbidden",
    "檔案含有非預設的 Windows 資料流（ADS）", "Read-only source Git query failed",
})


def _content_reason(repo, path):
    """Read with every snapshot check. The content itself never leaves this function."""
    try:
        dw._read(repo, path, dw.SnapshotLimits().max_file_bytes, check_streams=True)
    except UnicodeDecodeError:
        return "not_text"
    except (OSError, LedgerError) as exc:
        if str(exc) != _NOT_PLAIN:
            return "unsafe"
        # Only the text itself was refused, so the file is already known to be an ordinary one.
        try:
            text = (repo / path).read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return "not_text"
        return "secret" if dw.SECRET_TEXT.search(text) else "not_text"
    return None


def _too_large(repo, entries):
    """Git objects that the snapshot would refuse even when the working copy is small enough."""
    oids = sorted({entry["oid"] for entry in entries})
    rows = dw._git(repo, "cat-file", "--batch-check", data="".join(oid + "\n" for oid in oids).encode("ascii"))
    limit = dw.SnapshotLimits().max_file_bytes
    refused = set()
    for oid, row in zip(oids, rows.decode("ascii").splitlines(), strict=True):
        found = re.fullmatch(r"[0-9a-f]+ blob ([0-9]+)", row)
        if found is None or int(found[1]) > limit:
            refused.add(oid)
    return refused


def _reasons(repo, paths, tables):
    """{path: code or None}. A private name outranks every other reason."""
    entries = {path: [table[path] for table in tables if path in table] for path in paths}
    links = {path for table in tables for path, entry in table.items() if entry["mode"] == "160000"}
    result = {}
    for path in paths:
        try:
            dw._path(path)
        except (LedgerError, ValueError):
            result[path] = "unsafe"
            continue
        parts = path.split("/")
        if dw._denied(path):
            result[path] = "private"
        elif (any(entry["mode"] not in ("100644", "100755") for entry in entries[path])
              or any("/".join(parts[:n]) in links for n in range(1, len(parts)))):
            result[path] = "unsafe"
        else:
            result[path] = _content_reason(repo, path)
    # Git refuses to answer about a path behind a link, so ask only about the others.
    open_paths = [path for path, code in result.items() if code not in ("private", "unsafe")]
    if open_paths:
        ignored = dw._ignored(repo, open_paths)
        large = _too_large(repo, [entry for path in open_paths for entry in entries[path]])
        for path in open_paths:
            if any(entry["oid"] in large for entry in entries[path]):
                result[path] = "unsafe"
            elif path in ignored:
                result[path] = "ignored"
    return result


def reason(repo, path):
    """Why this file cannot be shared, as a key of REASONS, or None. A missing file has no such reason."""
    repo = dw._directory(repo)
    _, heads, index, _ = dw._trees(repo)
    return _reasons(repo, [path], (heads, index))[path]


def _key(path):
    path = unicodedata.normalize("NFC", path.replace("\\", "/"))
    return path.casefold() if os.name == "nt" else path


def _shown(path):
    return path if path.isprintable() else ascii(path)


def _folder(repo, value):
    """The folder as Git spells it, ending in /, or "" for the whole project."""
    def refuse(text):
        raise LedgerError(2, f"資料夾 {_shown(value)} {text}")

    name = value.replace("\\", "/") if os.name == "nt" else value
    if not name or name.startswith("/") or ":" in name or ".." in name.split("/"):
        refuse("不在專案內，請用專案根目錄起算的相對路徑")
    parts = [part for part in name.split("/") if part not in ("", ".")]
    current = repo
    for part in parts:
        current /= part
        if not os.path.lexists(current):
            refuse("不存在")
        try:
            dw._info(current, True)
        except LedgerError:
            refuse("是檔案，不是資料夾，請改用逐一列出檔案的參數" if current.is_file() and not current.is_symlink()
                   else "是連結，不能列入")
    return "".join(part + "/" for part in parts)


def expand(repo, folders, taken=()):
    """Return (files, left_out) for the files Git already tracks in these folders and their subfolders.

    taken lists files that already have a place. They are neither repeated nor reported as left out.
    A tracked file that was deleted from the working copy has nothing to share and is not listed.
    """
    folders = list(folders)
    if not folders:
        return [], []
    repo = dw._directory(repo)
    prefixes = [(value, _folder(repo, value)) for value in folders]
    _, heads, index, _ = dw._trees(repo)
    taken = {_key(path) for path in taken}
    inside = {value: [path for path in index if path.startswith(prefix)] for value, prefix in prefixes}
    wanted = sorted({path for paths in inside.values() for path in paths if _key(path) not in taken
                     and os.path.lexists(repo / path)})
    reasons = _reasons(repo, wanted, (heads, index))
    for value, paths in inside.items():
        if any(_key(path) in taken or reasons.get(path, "gone") is None for path in paths):
            continue
        skipped = [path for path in paths if path in reasons]
        detail = ("，" + _describe({path: reasons[path] for path in skipped}) if skipped
                  else "。只會列入 Git 已追蹤的檔案，資料夾的大小寫也要和 Git 裡的一致")
        raise LedgerError(2, f"資料夾 {_shown(value)} 沒有可以列入的檔案{detail}")
    return ([path for path in wanted if reasons[path] is None],
            [dict(path=path, reason=reasons[path]) for path in wanted if reasons[path]])


def _describe(refused, limit=5):
    lines = [f"{_shown(path)} {REASONS[code]}" for path, code in list(refused.items())[:limit]]
    more = f"，另有 {len(refused) - limit} 個檔案也不能分享" if len(refused) > limit else ""
    return "，".join(lines) + more


def name_refusal(repo, paths, exc):
    """The same refusal and exit code, naming the listed files that caused it. Otherwise exc itself."""
    if not isinstance(exc, UnicodeDecodeError) and str(exc) not in _UNNAMED:
        return exc
    try:
        repo = dw._directory(repo)
        _, heads, index, _ = dw._trees(repo)
        found = _reasons(repo, list(dict.fromkeys(paths)), (heads, index))
    except (OSError, ValueError):
        return exc
    refused = {path: code for path, code in found.items() if code}
    if not refused:
        return exc
    return LedgerError(getattr(exc, "code", 2), f"不能分享檔案，{_describe(refused)}")
