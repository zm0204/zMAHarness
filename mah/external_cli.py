"""Explicit, offline conversation import. No discovery, URL resolver or dispatch."""
from dataclasses import asdict, replace
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import sys

from .config import default_config_path, load_config
from .context_bundle import _is_link, _read_worktree_bytes, _relative_path, _snapshot_excluded
from .external_import import ImportReview, ReviewError
from .external_source import ImportGap, Scope, Source, _MAX_INPUT_BYTES, _select_sources
from .external_store import review_command, save_proposal
from .ledger import LedgerError, utc_now


def add_import_parser(groups):
    actions = groups.add_parser("import", help="離線匯入明確指定的歷史參考（開發中）").add_subparsers(
        dest="action", required=True)
    propose = actions.add_parser("propose", allow_abbrev=False, help="檢疫並預覽摘要草案")
    propose.add_argument("--provider", required=True, choices=("chatgpt", "claude", "gemini", "manual"))
    propose.add_argument("--locator", required=True, help="單一對話 ID 或正式對話網址，只作定位")
    inputs = propose.add_mutually_exclusive_group()
    inputs.add_argument("--file", help="單一 UTF-8 JSON 匯出檔")
    inputs.add_argument("--stdin", action="store_true", help="從標準輸入貼上最小 UTF-8 文字片段")
    propose.add_argument("--whole", action="store_true", help="指定的整段對話或片段")
    propose.add_argument("--index", type=int, action="append", help="從 0 起算，可重複指定不同訊息")
    propose.add_argument("--start", help="含起點，時間須含時區")
    propose.add_argument("--end", help="不含終點，時間須含時區")
    propose.add_argument("--protect", action="store_true", help="保護本筆紀錄，不可清理")

    def action(name, help_text):
        command = actions.add_parser(name, allow_abbrev=False, help=help_text)
        command.add_argument("review_id")
        return command

    action("preview", "重新顯示待核准草案與 SHA-256")
    approve = action("approve", "僅核准本次勾選的摘要")
    approve.add_argument("--sha", required=True, help="已檢視草案的完整 SHA-256")
    approve.add_argument("--item", action="append", required=True, help="勾選的 item_id，可重複指定")
    approve.add_argument("--confirm", action="store_true", required=True, help="使用者已獨立確認本次選擇")
    action("export", "輸出唯讀、不可信的歷史參考 JSON")
    cleanup = action("cleanup", "檢查指定紀錄是否可清理，預設只預覽")
    cleanup.add_argument("--task-finished-at", help="如有關聯任務，另從此結束時間起算 30 天")
    cleanup.add_argument("--apply", action="store_true", help="清理已逾期且未受保護的指定紀錄")


_PRIVATE = {
    ".git", ".config", ".localstorage", ".azure", ".docker", ".kube", ".gcloud", "gcloud",
    "user data", "profiles", "mozilla", ".mozilla", "firefox", "chrome", "google-chrome", "msedge",
    "chromium", "edge", "microsoft edge", "microsoft-edge", "brave", "bravesoftware", "brave-browser",
    "safari", "com.apple.safari", "opera", "opera software", "vivaldi", "tor browser",
    "login data", "local state", "cookies", "keychains", "keyrings", "passwords",
}
_CREDENTIAL = re.compile(r"oauth|auth(?!or)|token|secret|credential|password|passwd|cookie|session|login|"
                         r"api[._ -]?key|private[._ -]?key|keychain|keystore|service[._ -]?account")
_UNSAFE = "拒絕非本機、私人、連結、非一般檔案或非明確指定的路徑"


def _local_path(value, *, kind="export"):
    # Check the original spelling before any resolution, stat or open. Inspect
    # the absolute path as well so a relative path cannot hide a private cwd.
    spelling = str(value).replace("\\", "/")
    path = Path(value)
    if (spelling.startswith("//") or any(c in spelling for c in "*?[]{}~")
            or (kind == "export" and spelling.endswith(("/", "/.")))
            or ".." in spelling.split("/") or (path.anchor and not path.is_absolute())
            or (os.name != "nt" and "\\" in str(value))):
        raise ReviewError(_UNSAFE)
    path = path.absolute()
    if os.name == "nt":
        import ctypes

        if (not re.fullmatch("[a-zA-Z]:", path.drive)
                or ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 6)):
            raise ReviewError(_UNSAFE)
    relative = "/".join(path.parts[1:])
    try:
        _relative_path(relative)
    except LedgerError:
        raise ReviewError(_UNSAFE) from None
    parts = relative.casefold().split("/")
    if (any(part in _PRIVATE or part.startswith((".claude", ".codex", ".gemini", ".ssh", ".env"))
            or _CREDENTIAL.search(part) for part in parts)
            or _snapshot_excluded("/".join(parts[:-1]) if kind == "config" else relative)
            or (kind == "config" and path.suffix.casefold() != ".toml")
            or (kind == "export" and path.suffix.casefold() != ".json")):
        raise ReviewError(_UNSAFE)
    if kind == "state":
        return path
    for parent in reversed(path.parents):
        info = parent.lstat()
        if _is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise ReviewError(_UNSAFE)
    return path


def _read_export(value):
    try:
        path = _local_path(value)
        # Reuse mah's bounded, no-follow open and before/after identity checks.
        raw, _ = _read_worktree_bytes(path.parent, path.name, _MAX_INPUT_BYTES)
        return raw
    except LedgerError as exc:
        if exc.code == 16:
            return ImportGap("input_too_large", ("smaller_slice",), 0)
        return ImportGap("unsafe_path", ("single_local_json_file",), 0)
    except ReviewError:
        return ImportGap("unsafe_path", ("single_local_json_file",), 0)
    except PermissionError:
        return ImportGap("permission_denied", ("authorized_excerpt",), 0)
    except OSError:
        return ImportGap("unreadable", ("authorized_excerpt",), 0)


def _source(args):
    if args.whole and (args.index or args.start is not None or args.end is not None):
        return ImportGap("invalid_scope", ("whole_or_selectors",), 0)
    scope = Scope(args.locator.rsplit("/", 1)[-1] if args.whole else None,
                  tuple(args.index or ()), args.start, args.end)
    source = Source(args.provider, args.locator, scope)
    # Ask the core to check the locator and scope before touching any input.
    gap = _select_sources((source,))
    if gap.gap_reason != "no_official_interface" or (args.file is None and not args.stdin):
        return gap
    if args.stdin:
        raw = sys.stdin.buffer.read(_MAX_INPUT_BYTES + 1)
        if len(raw) > _MAX_INPUT_BYTES:
            return ImportGap("input_too_large", ("smaller_slice",), 0)
        try:
            return replace(source, excerpt=raw.decode("utf-8"))
        except UnicodeDecodeError:
            return ImportGap("invalid_encoding", ("utf8_text",), 0)
    if args.provider == "manual":
        return ImportGap("invalid_payload", ("manual_excerpt",), 0)
    payload = _read_export(args.file)
    return payload if isinstance(payload, ImportGap) else replace(source, export_json=payload)


def _state(config_path):
    path = default_config_path() if config_path is None else config_path
    if config_path is not None or path.exists():
        checked = _local_path(path, kind="config")
        info = checked.lstat()
        if _is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ReviewError(_UNSAFE)
    return _local_path(load_config(config_path).database.parent, kind="state")


def import_command(args):
    try:
        if args.action != "propose":
            return review_command(_state(args.config), args)
        source = _source(args)
        if isinstance(source, ImportGap):
            return asdict(source)
        proposal = ImportReview().propose((source,), review_id=secrets.token_hex(16),
                                          now=utc_now().isoformat(), protected=args.protect)
        if isinstance(proposal, ImportGap):
            return asdict(proposal)
        return save_proposal(_state(args.config), proposal)
    except (OSError, sqlite3.Error):
        raise ReviewError("無法讀寫本機匯入狀態或指定輸入") from None
