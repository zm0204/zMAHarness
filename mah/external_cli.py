"""Explicit, offline conversation import. No discovery, URL resolver or dispatch."""
import codecs
from dataclasses import asdict, replace
import io
import os
import re
import secrets
import sqlite3
import stat
import sys

from .context_bundle import _read_worktree_bytes
from .external_import import ImportReview, ReviewError
from .external_paths import PathRefused, config_location, load_config, local_path
from .external_source import ImportGap, Scope, Source, _MAX_INPUT_BYTES, _select_sources
from .external_store import review_command, save_proposal
from .ledger import LedgerError, digest, utc_now


def add_import_parser(groups):
    actions = groups.add_parser("import", help="離線匯入明確指定的歷史參考（開發中）").add_subparsers(
        dest="action", required=True)
    propose = actions.add_parser("propose", allow_abbrev=False, help="檢疫並預覽摘要草案")
    propose.add_argument("--provider", required=True, choices=("chatgpt", "claude", "gemini", "manual"))
    propose.add_argument("--locator", required=True, help="單一對話 ID 或正式對話網址，只作定位")
    inputs = propose.add_mutually_exclusive_group()
    inputs.add_argument("--file", help="單一 UTF-8 .json 匯出檔，格式範例見 import.md")
    inputs.add_argument("--text-file", help="單一 UTF-8 .txt 檔，視為作者手動提供的片段，和 --stdin 的檢查相同")
    inputs.add_argument("--stdin", action="store_true", help="從標準輸入貼上最小 UTF-8 文字片段")
    propose.add_argument("--whole", action="store_true", help="指定的整段對話或片段")
    propose.add_argument("--index", type=int, action="append", help="從 0 起算，可重複指定不同訊息")
    propose.add_argument("--start", help="含起點，時間須含時區")
    propose.add_argument("--end", help="不含終點，時間須含時區")
    propose.add_argument("--protect", action="store_true", help="保護本筆紀錄，不可清理")

    relation = propose.add_mutually_exclusive_group()
    relation.add_argument("--task-id", help="關聯任務識別碼，只保存識別碼的 SHA-256")
    relation.add_argument("--task-unknown", action="store_true", help="關聯狀態不明，保留紀錄")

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


def _check_options(argv):
    # argparse has already validated spellings. Check occurrences before reading
    # input, including --key=value and the root parser's --config abbreviations.
    seen = set()
    for token in argv:
        if not token.startswith("--"):
            continue
        key = token.partition("=")[0]
        if key in ("--index", "--item", "--"):
            continue
        if "--config".startswith(key):
            key = "--config"
        if key in seen:
            raise ReviewError(f"匯入選項 {key} 不可重複指定")
        seen.add(key)


def _unsafe_export(kind, reason=""):
    # Never echo the path. Only one file can have been given.
    missing, wanted = {"export": ("single_local_json_file", "JSON 檔案（.json）"),
                       "text": ("single_local_text_file", "UTF-8 純文字檔（.txt）")}[kind]
    return ImportGap("unsafe_path", (missing,), 0, f"{reason}請把指定對話另存到一般資料夾，再指定單一的本機 {wanted}。")


def _read_export(value, kind="export"):
    try:
        path = local_path(value, kind=kind)
        # Reuse mah's bounded, no-follow open and before/after identity checks.
        raw, _ = _read_worktree_bytes(path.parent, path.name, _MAX_INPUT_BYTES)
        return raw
    except LedgerError as exc:
        if exc.code == 16:
            return ImportGap("input_too_large", ("smaller_slice",), 0)
        return _unsafe_export(kind)
    except PathRefused as exc:
        # A reason that quotes a directory or file name stays out of the reply.
        return _unsafe_export(kind, "" if "「" in exc.reason else f"指定的檔案不能使用，{exc.reason}。")
    except PermissionError:
        return ImportGap("permission_denied", ("authorized_excerpt",), 0)
    except OSError:
        return ImportGap("unreadable", ("authorized_excerpt",), 0)


def _paste_stream(stream):
    if stream is None:
        return False
    try:
        mode = os.fstat(stream.fileno()).st_mode
    except io.UnsupportedOperation:
        # In-memory text input (no OS descriptor).
        return isinstance(getattr(stream, "buffer", None), io.BytesIO)
    except (AttributeError, OSError, ValueError):
        return False
    return stat.S_ISFIFO(mode) or (stat.S_ISCHR(mode) and stream.isatty())


def _excerpt(source, raw):
    try:
        return replace(source, excerpt=raw.decode("utf-8"))
    except UnicodeDecodeError:
        return ImportGap("invalid_encoding", ("utf8_text",), 0, "請把內容存成 UTF-8 純文字後再匯入。")


def _source(args):
    if args.whole and (args.index or args.start is not None or args.end is not None):
        return ImportGap("invalid_scope", ("whole_or_selectors",), 0)
    scope = Scope(args.locator.rsplit("/", 1)[-1] if args.whole else None,
                  tuple(args.index or ()), args.start, args.end)
    source = Source(args.provider, args.locator, scope)
    # Ask the core to check the locator and scope before touching any input.
    gap = _select_sources((source,))
    if gap.gap_reason != "no_official_interface" or (args.file is None and args.text_file is None and not args.stdin):
        return gap
    config_location(args.config)
    if args.stdin:
        if not _paste_stream(sys.stdin):
            return ImportGap("unsafe_stdin", ("terminal_or_pipe",), 0,
                             "請貼上指定片段、使用管線，或用 --text-file 指定 .txt 檔，勿以一般檔案重新導向標準輸入。")
        raw = sys.stdin.buffer.read(_MAX_INPUT_BYTES + 1)
        if len(raw) > _MAX_INPUT_BYTES:
            return ImportGap("input_too_large", ("smaller_slice",), 0)
        return _excerpt(source, raw)
    if args.text_file is not None:
        raw = _read_export(args.text_file, "text")
        # Only a file has a signature. Pasted text keeps the ordinary check for hidden characters.
        return raw if isinstance(raw, ImportGap) else _excerpt(source, raw.removeprefix(codecs.BOM_UTF8))
    if args.provider == "manual":
        return ImportGap("invalid_payload", ("manual_excerpt",), 0, "manual 片段請用 --stdin 貼上，或用 --text-file 指定 .txt 檔。")
    payload = _read_export(args.file)
    return payload if isinstance(payload, ImportGap) else replace(source, export_json=payload)


def import_command(args, argv):
    _check_options(argv)
    try:
        if args.action != "propose":
            state, mode = load_config(args.config)
            return review_command(state, args, mode=mode)
        if args.task_id is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", args.task_id):
            raise ReviewError("關聯任務識別碼格式錯誤")
        source = _source(args)
        if isinstance(source, ImportGap):
            return asdict(source)
        proposal = ImportReview().propose(
            (source,), review_id=secrets.token_hex(16), now=utc_now().isoformat(), protected=args.protect,
            task_sha256=digest(args.task_id) if args.task_id else None, task_unknown=args.task_unknown)
        if isinstance(proposal, ImportGap):
            return asdict(proposal)
        state, _ = load_config(args.config)
        return save_proposal(state, proposal)
    except (OSError, sqlite3.Error):
        raise ReviewError("無法讀寫本機匯入狀態或指定輸入") from None
