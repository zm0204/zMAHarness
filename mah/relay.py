"""Relay: one AI stops halfway, another continues. The CLI and the Skill use only this module.

    start -> (edit the copy) -> test -> verify -> report -> apply | reject
                    takeover at any point, without the previous AI
                    rebase when the author changed the project meanwhile and wants to go on
                    recover after an interrupted writeback, settle when later edits stop that
                    abandon when the author does not want it any more

Nothing is dispatched and no model is called, so there is no card to approve. The project stays unchanged
until the author adopts the report. Sealing, checks, independent acceptance, the recorded decision,
writeback and rollback are the existing delivery flow: one local Run per acceptance attempt.
"""
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import timedelta
from hashlib import sha1, sha256
import json
import os
from pathlib import Path
import re
import subprocess
from time import monotonic, sleep
from uuid import uuid4

from . import (acceptance_paths, collaboration, delegate_workspace as dw, delivery_artifact as artifact, file_access,
               joint_service, relay_copy as copies, relay_ledger as journal, relay_merge as merge, safe_apply,
               scope_files, settle as settling)
from .atomic_io import atomic_write
from .delivery_ledger import TERMINAL_EVIDENCE, joint_expiry, previous_decision, require_unused_ref
from .delivery_service import DeliveryService, digest, snapshot_scope
from .joint_handoff import Busy, _writer
from .joint_messages import explain, reason_of
from .ledger import (DELEGATE_TEMPLATE, IDENTIFIER, RELAY_WRITER, SHA256, LedgerError, execution_busy, path_identity,
                     timestamp, valid_id, workspace_binding)
from .ledger_reader import connect_read_only
from .run_manager import _publish, check_write_task
from .time_display import display_time
from .worker_result import _mask

TASK_BYTES = 64 * 1024
WRITER_SECONDS = 60
SHOWN = 20
NOT_KEPT = 200
GIVEN_UP = 3
FINISHED = ("applied", "rejected", "abandoned")
WRITING = ("accepted", "recover")
LABELS = {
    None: "進行中", "interrupted": "驗收中斷", "failed": "驗收沒過", "verified": "等作者決定", "expired": "驗收已過期",
    "superseded": "進行中", "accepted": "已採納，還沒開始寫回", "recover": "寫回中斷", "undone": "寫回已撤回",
    "settled": "寫回已由作者結束", "applied": "已寫回", "rejected": "作者已拒絕",
    "abandoned": "作者已放棄", "damaged": "驗收紀錄損毀",
}


class RelayError(LedgerError):
    def __init__(self, message, *, code=10, next_step=None, **details):
        super().__init__(code, message)
        self.next_step, self.details = next_step, details


def _require(condition, message, **options):
    if not condition:
        raise RelayError(message, **options)


def _no_secret(what, *texts, then="沒有記下"):
    """Everything that is kept in the ledger and shown again follows the same rule."""
    _require(not any(dw.SECRET_TEXT.search(text) for text in texts), f"{what}看起來含有密碼或金鑰，{then}", code=2)


# ---- Places and small helpers ------------------------------------------------------------------------
def _storage(manager):
    return dw._outside(manager.database.parent / "relay")


def _folder(manager, task_id):
    return joint_service._root(_storage(manager), task_id)


def _copy(manager, view):
    return _folder(manager, view.task_id) / "copies" / view.copy


def _copies(manager, view):
    """Where a new copy is made. A task from an older version may still shut out the sandbox account."""
    for place in (_storage(manager), _folder(manager, view.task_id), _folder(manager, view.task_id) / "copies"):
        file_access.folder(place)
    return place


def _flags(task_id, lease=None):
    return f" --task-id {task_id}" + (f" --lease {lease}" if lease else "")


def _base(manager, view):
    return _folder(manager, view.task_id) / ("base" if view.number == 1 else f"base-{view.number}")


def _codex_note(manager, name):
    """Codex may only write inside the project it was opened in, and neither the copy nor the ledger is there."""
    if not name.casefold().startswith("codex"):
        return {}
    state = manager.database.parent
    return dict(codex_write_access=(
        f"副本和 mah 的紀錄都在 {state}，不在 Codex 開啟的專案裡。Codex 詢問能不能寫入時，請作者允許。不想每次都問，"
        f"CLI 重新開啟時加 --add-dir \"{state}\"，桌面版照接力說明的「Codex 不能寫入副本」把這個資料夾加進設定。"
        "不要因此改用不受限制的完整存取"))


def takeover_command(view):
    return f"mah relay takeover --task-id {view.task_id} --from-turn {view.turn}"


def _names(paths, limit=8):
    paths = list(paths)
    more = f" 等 {len(paths)} 個" if len(paths) > limit else ""
    return "、".join(scope_files._shown(path) for path in paths[:limit]) + more


UNSUPPORTED = "[]()@+&'%#!$,;="


def _reason(path, reason=None):
    blocked = "".join(dict.fromkeys(c for c in path if c in UNSUPPORTED))
    if blocked:
        return f"接力不支援檔名中的「{blocked}」"
    return copies.REASONS[reason] if reason else "名稱含有不支援的字元"


def _problems(items, limit=8):
    text = "；".join(f"{scope_files._shown(path)} {_reason(path, reason)}" for path, reason in items[:limit])
    return text + (f"；另有 {len(items) - limit} 個" if len(items) > limit else "")


def _cut(text, limit):
    return text if len(text) <= limit else text[:limit] + "…（完整原文見作者的任務檔）"


_HOME = re.compile(r"""(?:[a-z]:(?:\\{1,2}|/)users|/home|/Users)(?:\\{1,2}|/)[^\\/\s"']+""", re.I)


def _tail(raw, lines=12):
    """The last lines of a test log with every suspected secret hidden, line by line."""
    text = raw[-32768:].decode("utf-8", "replace")
    if len(raw) > 32768:  # A line cut in half could hide half of a secret from the rules.
        text = text.partition("\n")[2]
    if "PRIVATE KEY" in text or (dw.SECRET_TEXT.search(re.sub(r"\r?\n", "", text)) and not any(
            map(dw.SECRET_TEXT.search, text.splitlines()))):
        return ["輸出看起來含有跨行的密碼或金鑰，沒有顯示"]
    return [_mask(_HOME.sub("~", line), 400)[0] for line in text.splitlines()[-lines:]]


def _clip(rows):
    return dict(items=rows[:SHOWN], omitted=max(0, len(rows) - SHOWN))


def guess_controller(environ=os.environ):
    """A display name only. The lease, not the name, decides who may continue."""
    if environ.get("CLAUDECODE"):
        return "claude"
    for prefix, name in (("CODEX_", "codex"), ("ANTIGRAVITY_", "antigravity")):
        if any(key.upper().startswith(prefix) for key in environ):
            return name
    return None


@contextmanager
def _locked(manager, task_id, doing, *, wait=0):
    """One operation per task. The operating system frees the lock even after a hard kill."""
    deadline = monotonic() + wait
    while True:
        try:
            with _writer(manager, "relay-" + task_id, doing=doing) as handle:
                yield handle
                return
        except Busy as exc:
            # Only another takeover is worth waiting for: it ends within seconds and names the winner.
            if monotonic() < deadline and (not exc.holder or exc.holder.startswith("接手")):
                sleep(0.1)
                continue
            raise RelayError(f"這個任務正在{exc.holder or '執行另一個操作'}，要等它結束才能繼續。這次沒有改變任何東西",
                             code=30, busy=exc.holder or None) from exc


# ---- Start -------------------------------------------------------------------------------------------
def _spelling(repo, path):
    """Refuse a name that differs only in case from what is on disk."""
    current = repo
    for part in path.split("/"):
        try:
            names = os.listdir(current)
        except (FileNotFoundError, NotADirectoryError):
            return
        if part not in names:
            same = [name for name in names if copies.fold(name) == copies.fold(part)]
            _require(not same, f"{path} 的大小寫和專案不同，專案裡是 {same[0] if same else ''}", code=2)
            return
        current /= part


def _relative(repo, value):
    name = value.replace("\\", "/") if os.name == "nt" else value
    parts = [part for part in name.split("/") if part not in ("", ".")]
    _require(name and not name.startswith("/") and ":" not in name and ".." not in parts,
             f"{scope_files._shown(value)} 不在專案內，請用專案根目錄起算的相對路徑", code=2)
    path = "/".join(parts)
    if path:
        try:
            dw._path(path)
        except (LedgerError, ValueError) as exc:
            raise RelayError(f"{scope_files._shown(value)} {_reason(path)}", code=2) from exc
        _spelling(repo, path)
    return path


def _scope(repo, files, folders):
    chosen, prefixes = [], []
    for value in folders:
        path = _relative(repo, value)
        if path and os.path.lexists(repo / path):
            scope_files._folder(repo, path)
        _require(not path or not dw._denied(path), f"{value} {copies.REASONS['private']}，不能列入可改範圍", code=2)
        prefixes.append(path + "/" if path else "")
    for value in files:
        path = _relative(repo, value)
        _require(path and not (repo / path).is_dir(), f"{value} 是資料夾，請改用 --dir", code=2)
        _require(not dw._denied(path), f"{value} {copies.REASONS['private']}，不能列入可改範圍", code=2)
        chosen.append(path)
    _require(chosen or prefixes, "請用 --file 或 --dir 指定可以改的檔案或資料夾", code=2)
    return sorted(set(chosen)), sorted(set(prefixes))


def _require_clean_runner(plan):
    """A frozen plan that leaves caches behind could never pass, so say so before any work starts."""
    for test in plan:
        argv = test["argv"]
        program = re.sub(r"\.exe$", "", Path(argv[0].replace("\\", "/")).name.casefold())
        pytest = program in ("pytest", "py.test") or any(
            a == "-m" and b in ("pytest", "py.test") for a, b in zip(argv, argv[1:]))
        python = re.fullmatch(r"py|python[0-9.]*", program)
        if (python and not any(re.fullmatch(r"-[A-Za-z]*B[A-Za-z]*", arg) for arg in argv[1:])) or (
                program in ("pytest", "py.test")):
            raise RelayError(f"驗收 {test['test_id']} 會在副本留下 __pycache__，會被當成改動而不通過。"
                             "請用 python -B 執行，例如 [\"python\", \"-B\", \"-m\", \"unittest\", ...]", code=2)
        if pytest and "no:cacheprovider" not in " ".join(argv):
            raise RelayError(f"驗收 {test['test_id']} 會在副本留下 .pytest_cache，會被當成改動而不通過。"
                             "請在 argv 加上 \"-p\", \"no:cacheprovider\"", code=2)


def _check_plan(plan, writable, shared, read):
    """The rule for joint tasks: acceptance must not run a file that the work itself could change."""
    try:
        return acceptance_paths.check(plan, writable, shared, read).get("notices", [])
    except LedgerError as exc:
        text = str(exc).replace("主控或 Worker 可以修改的檔案", "這次可以改或已經改過的檔案")
        text = text.replace("參與者可寫的檔案", "這次工作可以改的檔案")
        text = text.replace("請把測試放進共用唯讀檔案，要測開發中的程式，請由唯讀的測試檔去呼叫它",
                            "請把驗收用的測試留在可改範圍以外")
        raise RelayError(text, code=2) from exc


def _differs(repo, path, oid):
    """Whether a file that cannot be shared, such as a picture, still equals its committed content."""
    found, reason = copies._raw(repo / path, 100 * artifact.MIB)
    if reason:
        return False
    return oid not in [(sha1 if len(oid) == 40 else sha256)(b"blob %d\0%b" % (len(raw), raw)).hexdigest()
                       for raw in (found[0], found[0].replace(b"\r\n", b"\n"))]


def _existing_changes(source, blobs, repo, index, heads):
    """Compare with HEAD without running Git filters. A pure line-ending conversion is not a change."""
    rows = []
    for path, record in source["files"].items():
        head = record["head"]
        if head is None:
            rows.append(dict(path=path, change="新增", in_copy=True))
        elif head["sha256"] not in (record["worktree"]["sha256"],
                                    sha256(blobs[path].replace(b"\r\n", b"\n")).hexdigest()):
            rows.append(dict(path=path, change="修改", in_copy=True))
    untracked = dw._git(repo, "ls-files", "--others", "--exclude-standard", "-z").decode("utf-8").split("\0")[:-1]
    for path in (heads.keys() | index.keys() | set(untracked)) - blobs.keys():
        if not os.path.lexists(repo / path):
            change = "刪除"
        elif path not in heads:
            change = "新增"
        elif path not in index:
            change = "刪除"
        elif _differs(repo, path, heads[path]["oid"]):
            change = "修改"
        else:
            continue
        rows.append(dict(path=path, change=change, in_copy=False))
    return sorted(rows, key=lambda row: row["path"])


def _select(repo, files, folders, reference):
    """Files for the copy: everything in scope, plus the other shareable tracked files to run the tests."""
    trees, heads, index, _ = dw._trees(repo)
    untracked = dw._git(repo, "ls-files", "--others", "--exclude-standard", "-z").decode("utf-8").split("\0")[:-1]
    wanted = [path for path in index if copies.in_scope(path, files, folders) or reference is None
              or any(path.startswith(prefix) for prefix in reference)]
    wanted += [path for path in untracked if copies.in_scope(path, files, folders)]
    wanted += [path for path in files if path not in index and path not in untracked]
    wanted = sorted(path for path in set(wanted) if os.path.lexists(repo / path))
    reasons = scope_files._reasons(repo, wanted, (heads, index))
    refused = {path: reasons[path] for path in files if reasons.get(path)}
    _require(not refused, f"不能列入可改範圍，{_problems(sorted(refused.items()))}", code=2)
    return ([path for path in wanted if not reasons[path]],
            [dict(path=path, reason=_reason(path, reasons[path])) for path in wanted if reasons[path]], index, heads)


def _capture(manager, repo, files, folders, reference):
    """The project as a starting point: (contents, record). Nothing is written."""
    selected, left_out, index, heads = _select(repo, files, folders, reference)
    artifact.check_state_path(manager.database.parent, [*selected, *files], run_id="relay-" + "0" * 32)
    source, blobs, modes = dw._source(repo, selected, {}, dw.SnapshotLimits(), portable=True)
    portable = source.pop("portable_ignore")
    return blobs, dict(portable_ignore=portable, source=source,
                       files={path: dw._entry(raw) for path, raw in blobs.items()}, modes=modes,
                       left_out=left_out, existing=_existing_changes(source, blobs, repo, index, heads))


def _raised(start):
    """One line for the author when this task may change more than usual, or None."""
    default = artifact.DeliveryLimits()
    parts = [f"{value:,} {unit}（預設 {usual:,}）" for value, usual, unit in (
        (start["max_files"], default.max_changed_paths, "個檔案"),
        (start["max_lines"], default.max_changed_lines, "行")) if value > usual]
    return "已調高到 " + "、".join(parts) if parts else None


def start(manager, repo, *, task_id, controller, task, files=(), folders=(), plan, reference=None,
          max_files=None, max_lines=None):
    _require(valid_id(IDENTIFIER, task_id) and len(task_id) <= 32,
             "任務代號只能用英數字、底線和連字號，最多 32 個字元", code=2)
    _require(valid_id(IDENTIFIER, controller), "主控代稱只能用英數字、底線和連字號，例如 claude", code=2)
    default, ceiling = artifact.DeliveryLimits(), artifact.RELAY_CEILING
    limits = artifact._limits(artifact.DeliveryLimits(
        max_changed_paths=_limit(max_files, default.max_changed_paths, ceiling.max_changed_paths, "--max-files"),
        max_changed_lines=_limit(max_lines, default.max_changed_lines, ceiling.max_changed_lines, "--max-lines"),
    ), ceiling=ceiling)
    check_write_task(task, TASK_BYTES)
    goal = task.decode("utf-8-sig").strip()
    _no_secret("任務原文", goal, then="請拿掉後再開始")
    repo = dw._directory(repo)
    top = Path(dw._git(repo, "rev-parse", "--show-toplevel").decode("utf-8").strip() or repo).resolve()
    _require(top == repo, f"--repo 要指向 Git 專案的根目錄 {top}", code=2)
    storage = _storage(manager)
    file_access.folder(storage)
    _require(dw._identity(storage)[0] == dw._identity(repo)[0],
             "狀態資料夾和專案不在同一個磁碟，之後無法安全寫回。請把設定檔 [paths] 的 state_dir 改到專案所在的磁碟", code=2)
    files, folders = _scope(repo, files, folders)
    if reference is not None:
        reference = [scope_files._folder(repo, _relative(repo, value) or ".") for value in reference]
    plan = joint_service.normalize_plan(plan)
    _no_secret("驗收計畫", *(text for test in plan for text in (test["test_id"], test["cwd_relative"], *test["argv"])),
               then="請改由測試程式自己讀取，再開始")
    _require_clean_runner(plan)

    with _locked(manager, task_id, f"開始（{controller}）"):
        with closing(connect_read_only(manager.database)) as db:
            existing = journal.read(db, task_id)
        if existing:
            raise RelayError(f"任務代號 {task_id} 已經用過，現在由 {existing.controller} 負責。新的工作請換一個代號",
                             code=2, next_step=f"mah relay status --task-id {existing.task_id}")
        blobs, record = _capture(manager, repo, files, folders, reference)
        selected, left_out = list(record["source"]["files"]), record["left_out"]
        writable = [path for path in selected if copies.in_scope(path, files, folders)]
        planned = [path for path in files if path not in blobs]
        shared = [path for path in selected if path not in writable]
        notices = _check_plan(plan, writable + planned, shared, blobs.get)
        baseline = dw.canonical(record)
        folder, staging = _folder(manager, task_id), storage / (".new-" + task_id)
        copies.remove(staging)
        file_access.folder(staging)
        for place in (staging / "base", staging / "copies" / "turn-1"):
            place.mkdir(parents=True)
            copies.write(place, blobs, record["modes"])
        atomic_write(staging / "baseline.json", baseline)
        lease = journal.new_lease(1)
        payload = dict(version=1, task_id=task_id, turn=1, controller=controller, copy="turn-1",
                       lease_sha256=journal.lease_digest(lease), goal=goal, repo=str(repo),
                       repo_identity=dw._identity(repo), files=files, folders=folders, plan=plan,
                       reference=reference, max_files=limits.max_changed_paths, max_lines=limits.max_changed_lines,
                       baseline_sha256=sha256(baseline).hexdigest())

        kept = []

        def publish():
            # The ledger knows nothing about this folder: a start that was interrupted, or a ledger that was lost
            # or restored from an older backup. In the second case it can hold work, so it is never deleted.
            if os.path.lexists(folder):
                number = 1
                while os.path.lexists(aside := storage / f"kept-{task_id}-{number}"):
                    number += 1
                folder.rename(aside)
                kept.append(aside)
            staging.rename(folder)
        journal.start(manager.ledger, task_id, payload, publish)
    view, raised = journal.load(manager.database, task_id), _raised(payload)
    return dict(
        task_id=task_id, controller=controller, turn=1, lease=lease, workspace=str(_copy(manager, view)),
        goal=_cut(goal, 1200), project=str(repo), allowed=_allowed(payload), new_files=planned,
        limits=dict(files=limits.max_changed_paths, lines=limits.max_changed_lines),
        **(dict(limits_raised="變更上限" + raised) if raised else {}),
        acceptance=[dict(test_id=t["test_id"], argv=t["argv"], cwd=t["cwd_relative"]) for t in plan],
        existing_changes=_clip(record["existing"]), left_out=_clip(left_out), notices=notices,
        **(dict(kept_folder=str(kept[0])) if kept else {}),
        message=(f"這個代號原本就有資料夾，但帳本裡沒有紀錄。沒有刪掉它，改名保留在 {kept[0]}，"
                 "裡面可能有還沒寫回的內容，請先告訴作者。" if kept else "")
                + "專案在作者採納前不會改變。只在 workspace 裡修改，改完一段就執行 next_step 記下測試結果。"
                  "換 AI 時，把 takeover_command 整行給下一位",
        takeover_command=takeover_command(view), next_step="mah relay test" + _flags(task_id, lease),
        **_codex_note(manager, controller))


def _limit(value, default, maximum, name):
    if value is None:
        return default
    _require(type(value) is int and 0 < value <= maximum, f"{name} 只能是 1～{maximum}", code=2)
    return value


def _allowed(payload):
    return dict(files=payload["files"], folders=[name or "整個專案" for name in payload["folders"]])


# ---- Reading progress --------------------------------------------------------------------------------
def _record_name(number):
    return "baseline.json" if number == 1 else f"baseline-{number}.json"


def _baseline(manager, view, number=None):
    """The recorded starting point in use, or an earlier one by number."""
    number = number or view.number
    raw = dw._read(_folder(manager, view.task_id), _record_name(number), 32 * artifact.MIB, check_streams=True)
    _require(raw is not None and sha256(raw).hexdigest() == view.baseline_sha256(number),
             "接力開始時的紀錄不見了或被改過，已停下。請先從備份還原", code=20)
    return json.loads(raw)


@dataclass(frozen=True)
class _Project:
    """The author's project right now. repo is None when it is away, trees when Git cannot describe it."""
    repo: Path | None
    trees: tuple | None
    trouble: str | None


def _place_of(view):
    """(the project folder or None, what is wrong with it or None)"""
    repo = Path(view.start["repo"])
    if not os.path.isdir(repo):
        return None, f"找不到原本的專案 {repo}"
    try:
        repo = dw._directory(repo)
        same = dw._identity(repo) == view.start["repo_identity"]
    except (LedgerError, OSError) as exc:
        return None, f"讀不到專案 {repo}（{explain(reason_of(exc))}）"
    return (repo, None) if same else (None, f"{repo} 已經換成另一個資料夾，不是開始時的專案")


def _project(view):
    """Look at the project. Trouble there never stops anything that only needs the copy and the records."""
    repo, trouble = _place_of(view)
    if trouble:
        return _Project(None, None, trouble)
    try:
        return _Project(repo, dw._trees(repo), None)
    except (LedgerError, OSError, ValueError) as exc:
        return _Project(repo, None, _git_trouble(repo, exc))


def _git_trouble(repo, exc):
    if "Sparse checkout" in str(exc):
        return "專案開了 sparse checkout，這一版不支援"
    if "stage-0 index" in str(exc):
        try:
            if dw._git(repo, "ls-files", "--unmerged", "-z"):
                return "專案還有沒解完的合併衝突"
        except LedgerError:
            pass
        return "專案的 Git 索引有只登記、還沒加入內容的檔案（例如執行過 git add -N），或有隱藏的項目"
    return f"現在不能核對專案（{explain(reason_of(exc))}）"


def _sound_project(view):
    """The project, or a refusal that says what is wrong there."""
    project = _project(view)
    _require(project.trouble is None, f"{project.trouble}。專案恢復正常後再執行一次，副本和進度都還在，這次沒有改變任何東西",
             code=20)
    return project


def _project_changes(view, baseline, project=None):
    """Name what moved in the project since the starting point in use. Nothing is changed or adopted here."""
    project, source = project or _sound_project(view), baseline["source"]
    repo, changed = project.repo, []
    for path, record in source["files"].items():
        found, reason = copies._raw(repo / path, dw.SnapshotLimits().max_file_bytes)
        if reason == "unreadable":
            try:
                (repo / path).lstat()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise RelayError(f"讀不到 {path}，請關掉使用它的程式後再試", code=20) from exc
            else:
                raise RelayError(f"讀不到 {path}，請關掉使用它的程式後再試", code=20)
        expected = record["worktree"]
        if found is None or sha256(found[0]).hexdigest() != expected["sha256"] or (
                copies._mode(found[1], expected["mode"]) != expected["mode"]):
            changed.append(path)
    trees, _, _, rules = project.trees
    if trees["source_head"] != source["source_head"]:
        changed.append("（HEAD，有新的提交或切換分支）")
    elif any(source[name] != value for name, value in trees.items()):
        changed.append("（Git 索引，例如執行過 git add）")
    fingerprint = dw._ignore_fingerprint(repo, source["files"], rules, portable=baseline.get("portable_ignore"))
    if fingerprint != source["ignore_rules_sha256"]:
        changed.append("（忽略規則）")
    return changed


def rebase_command(view, lease):
    return "mah relay rebase" + _flags(view.task_id, lease) + " --reason 作者回覆繼續"


def _require_same_project(view, baseline, lease, *, adopted_until=None):
    changed = _project_changes(view, baseline)
    if not changed:
        return
    text = f"專案在接力開始後有變動，已停下，沒有覆寫。變動的是 {_names(changed)}。"
    if adopted_until:
        raise RelayError(text + f"把專案改回原本的內容就能接續寫回。不改回時，這次採納到 {display_time(adopted_until)} 失效，"
                         "之後可以換到新的起點，再重新驗收", code=20, changed_project_files=changed[:SHOWN])
    raise RelayError(text + "把變動告訴作者。作者說要繼續時，才執行 rebase_command 換到新的起點，不會動到作者的修改",
                     code=20, changed_project_files=changed[:SHOWN], rebase_command=rebase_command(view, lease))


def _arrived(view, baseline, result):
    """New project files that took a name this work also wants. Only a new starting point can sort that out."""
    wanted = [path for path, reason in result.problems if reason == "taken"]
    if not wanted:
        return []
    start = view.start
    repo = dw._directory(start["repo"])
    selected = _select(repo, [], start["folders"], [])[0] + [path for path in start["files"] if copies.exact(repo, path)]
    return [path for path in selected if path not in baseline["files"] and any(
        copies.same_place(path, name) for name in wanted)]


def _stop_on_problems(view, lease, baseline, result, what):
    if result.problems:
        details = dict(problems=[dict(path=path, reason=_reason(path, reason)) for path, reason in result.problems[:SHOWN]])
        arrived, more = _arrived(view, baseline, result), ""
        if arrived:
            details["rebase_command"] = rebase_command(view, lease)
            more = f"。{_names(arrived)} 是專案後來新增的，作者說要繼續時，才執行 rebase_command 換到新的起點"
        raise RelayError(f"{what}，{_problems(result.problems)}{more}", code=20, **details)


def _inspect(manager, view, baseline, project=None):
    """The copy as it is now, plus conflicts of new files with the project when that can be told."""
    root, project = _copy(manager, view), project or _project(view)
    _require(os.path.isdir(root), f"工作副本不見了 {root}", code=20)
    repo = project.repo
    result = copies.scan(root, repo, baseline["files"], baseline["modes"], view.start["files"], view.start["folders"])
    if project.trouble:
        return result
    _, heads, index, _ = project.trees
    for path in result.changed:
        if path not in baseline["files"]:
            tracked = path in heads or path in index
            if tracked or copies.taken(repo, path):
                missing = tracked and not os.path.lexists(repo / path)
                result.problems.append((path, "tracked" if missing else "taken"))
                del result.blobs[path], result.entries[path], result.modes[path]
    result.problems.sort()
    return result


def _measure(manager, view, baseline, result):
    if len(result.changed) > artifact.RELAY_CEILING.max_changed_paths:
        return [dict(path=path, action="modify" if path in baseline["files"] else "create") for path in result.changed]
    return copies.measure(_base(manager, view), baseline["files"], baseline["modes"], result)[0]


def _size_problem(view, rows, result):
    """None when the change fits. Otherwise name the files, their lines and what to do."""
    lines = sum(row.get("added_lines", 0) + row.get("deleted_lines", 0) for row in rows)
    start, fixed = view.start, artifact.DeliveryLimits()
    large = [path for path, raw in result.blobs.items() if len(raw) > fixed.max_after_file_bytes]
    total = sum(map(len, result.blobs.values()))
    if (len(rows) <= start["max_files"] and lines <= start["max_lines"] and not large
            and total <= fixed.max_after_total_bytes):
        return None
    files, endings = artifact.describe_lines(rows, SHOWN)
    text = (f"變更超過上限，現在 {len(rows)} 個檔案、{lines} 行，這次的上限是 {start['max_files']} 個檔案、"
            f"{start['max_lines']} 行。")
    text += files
    if total > fixed.max_after_total_bytes:
        text += f"。改動後的檔案合計 {total} 位元組，固定上限 {fixed.max_after_total_bytes}"
    return text + endings + "。請減少變更，或請作者另開新的接力並調高 --max-files、--max-lines"


def _submission(manager, view):
    """The latest acceptance attempt, always read from the delivery ledger."""
    if not view.submitted:
        return None
    run_id = view.submitted["run_id"]
    out = dict(run_id=run_id, candidate_sha256=view.submitted["candidate_sha256"], phase="interrupted",
               tests=[], verified_at=None, expires_at=None, applied=None)
    run = manager.ledger.get_run(run_id)
    if run is None:
        return out
    service = DeliveryService(manager)
    delivery = service.show(run_id) if service._find(run_id) else None
    if delivery and delivery["verified"]:
        out.update(verified_at=delivery["verified_at"], expires_at=joint_expiry(delivery["verified_at"]))
        verifications = [e["payload"] for e in service.history(run_id) if e["kind"] == "verified"]
        verified = verifications[-1]
        if "previous_verification_sha256" in verified:
            out["previous"] = {v["previous_verification_sha256"] for v in verifications[1:]}
        out.update(verification_sha256=verified["verification_receipt_sha256"], receipt_sha256=delivery["receipt_sha256"])
        if delivery["accepted"] == "pending":  # Old archives of a finished task may already be cleaned up.
            try:
                tests = service.verified_tests(run_id, verified)
            except (LedgerError, OSError) as exc:
                return out | dict(phase="damaged", message=f"驗收紀錄遺失或損毀（{run_id}），請重新驗收。{exc}")
            out["tests"] = [dict(test_id=t["test_id"], status=joint_service._test_status(t), exit_code=t["exit_code"])
                            for t in tests]
    now = timestamp(manager.ledger.clock())
    expired = bool(out["expires_at"] and now >= out["expires_at"])
    if delivery and delivery["accepted"] == "accepted":
        applied = out["applied"] = safe_apply.status(service, run_id)
        phase = applied and applied["phase"]
        out["phase"] = ("applied" if phase == "applied" else "undone" if phase in ("aborted", "rolled_back")
                        else "settled" if phase == settling.PHASE else "recover" if phase
                        else "undone" if expired else "accepted")
    elif delivery and delivery["accepted"] == "rejected":
        out["phase"] = "rejected"
    elif run["state"] in ("FAILED", "FAILED_PRE_SUBMIT", "CANCELLED", "ABANDONED"):
        out["phase"] = "failed" if delivery else "superseded"
    elif delivery and delivery["validity"] != "valid":
        out["phase"] = "superseded"
    elif run["state"] == "SUCCEEDED":
        out["phase"] = "expired" if expired else "verified"
    return out


def _phase(view, submission):
    """Where the task is. Giving it up ends it, whatever became of the last acceptance attempt."""
    return "abandoned" if view.abandoned else submission and submission["phase"]


def _file_digests(result):
    return {path: dw._digest([result.entries[path], result.modes[path]]) for path in result.changed}


def _last_test(view, result):
    tested = view.tested
    if not tested:
        return None
    now = _file_digests(result)
    since = sorted(path for path in now.keys() | tested["files"].keys() if now.get(path) != tested["files"].get(path))
    return dict(at=display_time(tested["ts"]), by=tested["controller"], independent=tested["independent"],
                passed=all(t["status"] == "passed" for t in tested["tests"]),
                tests=[{k: t[k] for k in ("test_id", "status", "exit_code")} for t in tested["tests"]],
                changed_since=since[:SHOWN], current=not since and result.digest == tested["candidate_sha256"])


def _ignored_text(paths):
    return (f"{_names(paths)} 被專案的 .gitignore 排除，不會寫回。是測試產物就不用管，是這次的成果就先告訴作者，"
            "由作者在專案的 .gitignore 放行，再換到新的起點")


def _decision_steps(view, lease, submission):
    sha = view.reported["report_sha256"]
    # The suffix keeps every suggested reference unused, also after an earlier attempt was undone.
    ref = f"final:{view.task_id}-{view.reported['seq']}-{sha[:8]}"
    common = f"{_flags(view.task_id, lease)} --report-sha256 {sha} --decision-ref {ref} --reason "
    return dict(apply="mah relay apply" + common + "作者回覆採納並套用", reject="mah relay reject" + common + "作者回覆拒絕")


def _reported(view, submission):
    return bool(view.reported and submission and view.reported["run_id"] == submission["run_id"]
                and view.reported["verification_sha256"] == submission.get("verification_sha256"))


def _advice(view, lease, submission, result, last, moved, arrived=()):
    """(message, next command) for the current holder."""
    phase = submission and submission["phase"]
    flags = _flags(view.task_id, lease)
    status = "mah relay status" + flags
    if phase == "applied":
        return "已經寫回專案，沒有自動提交。請作者檢查", f"mah audit {submission['run_id']}"
    if phase == "rejected":
        return "作者已拒絕，沒有寫回，任務結束。要繼續請另開新的接力", f"mah audit {submission['run_id']}"
    if phase in WRITING:
        done = ("寫回中途停下，先撤回這次寫入的部分" if phase == "recover" else
                "作者已採納，但還沒開始寫回，可以接續。不要再問一次作者")
        return done, "mah relay recover" + flags
    if moved:
        return (f"專案在接力開始後有變動（{_names(moved)}），現在不能驗收或寫回。把變動告訴作者，"
                "作者說要繼續時，才執行 rebase_command 換到新的起點"), status
    if result.problems:
        more = (f"。{_names(arrived)} 是專案後來新增的，作者說要繼續時，才執行 rebase_command 換到新的起點"
                if arrived else "")
        return f"有檔案不能寫回，先處理好。{_problems(result.problems)}{more}", status
    if not result.changed:
        return "還沒有任何修改。在 workspace 裡繼續做，改完一段就執行 next_step", "mah relay test" + flags
    if phase == "verified" and submission["candidate_sha256"] == result.digest:
        if _reported(view, submission):
            return "報告已經出了。把報告全文給作者看，作者明確說「採納並套用」才執行 decision_steps 的 apply", (
                "mah relay report" + flags)
        return "獨立驗收已通過，產生報告給作者看", "mah relay report" + flags
    if phase == "damaged":
        return submission["message"], "mah relay verify" + flags
    if phase == "expired" and submission["candidate_sha256"] == result.digest:
        if _reported(view, submission):
            return ("驗收已過期。作者已明確採納這份報告時，可用原本的 apply 指令自動重驗。否則先重新驗收",
                    "mah relay verify" + flags)
        return "獨立驗收已過期，要重新驗收", "mah relay verify" + flags
    if phase == "interrupted" and submission["candidate_sha256"] == result.digest:
        return "上次驗收中途停下，再執行一次就會接續", "mah relay verify" + flags
    if last and last["current"] and last["passed"]:
        return "目前的內容測試已通過。工作做完就驗收，還沒做完就繼續修改", "mah relay verify" + flags
    return "繼續在 workspace 裡修改，改完一段就執行 next_step", "mah relay test" + flags


def progress(manager, view, lease=None):
    """Everything the next AI needs, computed from files and records. Notes are only an addition."""
    start, submission = view.start, _submission(manager, view)
    phase = _phase(view, submission)
    mine = view.holds(lease)
    out = dict(
        task_id=view.task_id, state=LABELS[phase], controller=view.controller, turn=view.turn,
        since=display_time(view.since), goal=start["goal"], project=start["repo"],
        allowed=_allowed(start), limits=dict(files=start["max_files"], lines=start["max_lines"]),
        **(dict(limits_raised="變更上限" + _raised(start)) if _raised(start) else {}),
        acceptance=[dict(test_id=t["test_id"], argv=t["argv"], cwd=t["cwd_relative"]) for t in start["plan"]],
        history=[dict(turn=t["turn"], controller=t["controller"], since=display_time(t["since"])) for t in view.turns],
        notes=None if not view.noted else dict(
            {k: view.noted[k] for k in ("done", "todo", "questions")}, by=view.noted["controller"],
            at=display_time(view.noted["ts"])),
    )
    if (phase in WRITING + ("applied",) and submission.get("previous") and view.reported
            and view.reported["run_id"] == submission["run_id"]
            and view.reported["verification_sha256"] in submission["previous"]):
        out["reverified"] = dict(report_sha256=view.reported["report_sha256"],
                                 verified_at=display_time(submission["verified_at"]))
    if view.rebases:
        out["starting_point"] = f"第 {view.number} 個，{display_time(view.rebases[-1]['ts'])} 換到專案當時的內容"
    cleaned = phase in FINISHED and not os.path.isdir(_copy(manager, view))
    if phase in FINISHED:
        kept = _kept_report(manager, view)
        out.update(dict(report_path=str(kept)) if kept else {})
    if submission and submission["phase"] == "settled":
        ended = submission["applied"][settling.PHASE]
        out["last_writeback"] = {name: ended[name] for name in ("reason", "backup_folder", "files")}
    if phase == "abandoned":  # Answered from the records alone: a broken copy or project may be why it was given up.
        copy, end = _copy(manager, view), view.abandoned
        out["abandoned"] = dict(at=display_time(end["ts"]), by=end["controller"], reason=end["reason"],
                                decision_ref=end["decision_ref"])
        out["message"] = "作者已放棄，沒有寫回，任務結束。" + (
            "工作副本已經清理，紀錄還在" if cleaned else f"做到一半的內容還在 {copy}") + "。要繼續請另開新的接力"
        out["next_step"] = "mah relay status" + _flags(view.task_id)
        if not cleaned:
            out["workspace"] = str(copy)
        return out
    if phase == "applied" or cleaned:
        out["changes"] = _clip(view.submitted["changes"])
        out["message"], out["next_step"] = _advice(view, lease, submission, None, None, None)
        if cleaned:
            out["message"] += "。工作副本已經清理，紀錄和報告還在"
        return out
    stuck = _unsettled(manager, view, lease, submission, out) if phase == "recover" else None
    if stuck and "note" in stuck:  # The project or its backup is not what it was, so nothing else can be compared.
        out.update(message=settling.advice(stuck), next_step="mah relay recover" + _flags(view.task_id, lease),
                   takeover_command=takeover_command(view))
        if mine:
            out.update(lease=lease, workspace=str(_copy(manager, view)))
        else:
            out["next_step"] = "mah relay status" + _flags(view.task_id)
        return out
    baseline, project = _baseline(manager, view), _project(view)
    result = _inspect(manager, view, baseline, project)
    last = _last_test(view, result)
    skip = phase in FINISHED + WRITING or project.trouble
    try:
        moved = [] if skip else _project_changes(view, baseline, project)
    except RelayError as exc:
        project, skip, moved = _Project(project.repo, project.trees, str(exc)), True, []
    arrived = [] if skip or moved else _arrived(view, baseline, result)
    rows = _measure(manager, view, baseline, result)
    out.update(changes=_clip(rows), last_test=last, existing_changes=_clip(baseline["existing"]),
               left_out=_clip(baseline["left_out"]), problems=[
                   dict(path=path, reason=_reason(path, reason)) for path, reason in result.problems[:SHOWN]])
    if result.generated or result.ignored:
        out["not_written_back"] = _clip(result.ignored + result.generated)
    if moved:
        out["changed_project_files"] = moved[:SHOWN]
    size = _size_problem(view, rows, result)
    if size:
        out["size_warning"] = size
    if submission and phase in ("verified", "expired"):
        out["acceptance_valid_until"] = display_time(submission["expires_at"])
    message, command = _advice(view, lease, submission, result, last, moved, arrived)
    if stuck:
        message = settling.advice(stuck)
    elif phase == "settled":
        message = f"上次寫回由作者決定用專案當時的樣子結束，備份在 {ended['backup_folder']}。{message}"
    if result.ignored:
        message += f"。注意，{_ignored_text(result.ignored)}"
    if project.trouble:
        out["project_problem"] = project.trouble
        if phase not in FINISHED + WRITING:
            message = (f"{project.trouble}。先告訴作者。副本和進度都是完整的，可以繼續在 workspace 裡做和測試，"
                       "專案恢復正常後才能驗收和寫回") + (f"。{message}" if result.problems else "")
            command = "mah relay test" + _flags(view.task_id, lease)
        else:
            message += f"。另外，{project.trouble}"
    if mine:
        late = _late_edits(manager, view)
        if late:
            out["previous_workspace"] = late
            message += "。注意，舊副本 previous_workspace 在換到新的起點後又改過，那些修改不在現在的 workspace 裡，請自己搬過來"
        if moved or arrived:
            out["rebase_command"] = rebase_command(view, lease)
        carried = _carried(view)
        if carried and carried["left"]:
            saved = _left_list(manager, view, view.copy)
            out["not_carried_over"] = {"count": carried["left"], "from": str(
                _folder(manager, view.task_id) / "copies" / carried["copy"])} | (
                {"complete_list": str(saved)} if saved.is_file() else {})
        out.update(lease=lease, workspace=str(_copy(manager, view)), message=message, next_step=command)
        if (phase == "verified" and _reported(view, submission) and not project.trouble and not moved and not result.problems
                and submission["candidate_sha256"] == result.digest):
            out["decision_steps"] = _decision_steps(view, lease, submission)
    else:
        out["message"] = (f"現在由 {view.controller} 負責，這裡只能查看。作者要你接手時，才執行 takeover_command。"
                          f"目前進度　{message}")
        out["next_step"] = "mah relay status" + _flags(view.task_id)
    if phase not in FINISHED:
        out["takeover_command"] = takeover_command(view)
    return out


def _kept_report(manager, view):
    """The report the author decided on. Cleanup moves it from the Run to the task folder."""
    if not view.reported:
        return None
    name = view.reported["report_sha256"] + ".json"
    places = (_folder(manager, view.task_id) / "reports" / name,
              manager._directory(view.reported["run_id"]) / "relay" / name)
    return next((path for path in places if path.is_file()), None)


def _unsettled(manager, view, lease, submission, out):
    """Files that recovery had to leave alone, and the command that only the author can ask for."""
    state = settling.attach(out, DeliveryService(manager), submission["run_id"],
                            "mah relay settle" + _flags(view.task_id, lease), view.task_id)
    if state and not view.holds(lease):
        del out["decision_steps"]
    return state


def _late_edits(manager, view):
    """The copy that this same holder used before the last new starting point, if it changed afterwards."""
    if not view.rebases or view.rebases[-1]["turn"] != view.turn:
        return None
    previous = view.rebases[-1]["previous"]
    folder = _folder(manager, view.task_id) / "copies" / previous["copy"]
    if not os.path.isdir(folder) or copies.fingerprint(folder) == previous["sha256"]:
        return None
    return str(folder)


def status(manager, task_id, *, lease=None):
    view = journal.load(manager.database, task_id)
    if lease is not None and not view.holds(lease):
        raise journal.Replaced(view)
    return progress(manager, view, lease)


def listing(manager, *, everything=False):
    rows = []
    for name, view in journal.tasks(manager.database):
        if isinstance(view, LedgerError):
            rows.append(dict(task_id=name, state="紀錄不完整", message=str(view)))
            continue
        try:
            submission = _submission(manager, view)
        except (LedgerError, OSError) as exc:
            rows.append(dict(task_id=name, state="紀錄不完整", message=str(exc)))
            continue
        phase = _phase(view, submission)
        if phase in FINISHED and not everything:
            continue
        first = next((line for line in view.start["goal"].splitlines() if line.strip()), "")
        row = dict(task_id=view.task_id, state=LABELS[phase], goal=_cut(first, 120), project=view.start["repo"],
                   controller=view.controller, turn=view.turn, since=display_time(view.since))
        if phase == "damaged":
            row["message"] = submission["message"]
        if phase not in FINISHED:
            row["takeover_command"] = takeover_command(view)
        rows.append(row)
    active = [row for row in rows if "takeover_command" in row]
    return dict(tasks=rows, message="作者要你接手時，執行那個任務的 takeover_command" if active else "沒有進行中的接力",
                next_step=(f"mah relay status --task-id {active[0]['task_id']}" if len(active) == 1
                           else "mah relay list" if active else "mah relay start --help"))


# ---- Taking over -------------------------------------------------------------------------------------
def _left_list(manager, view, copy):
    return _folder(manager, view.task_id) / f"not-carried-{copy}.txt"


def _keep_left(manager, view, copy, left):
    """The complete list beside the copies. It is there before the new copy counts, and it outlives the answer."""
    if left:
        text = "\n".join([f"接力 {view.task_id}　做出 {copy} 時，留在舊副本 {_copy(manager, view)} 的檔案", ""] + [
            f"{_one_line(path)}　{copies.LEFT[reason]}" for path, reason in left.items()] + [""])
        atomic_write(_left_list(manager, view, copy), text.encode("utf-8"))


def _not_carried(manager, view, left):
    """(details, sentence) for the answer. Names in scope come first, they may be somebody's work."""
    start, old = view.start, _folder(manager, view.task_id) / "copies" / _carried(view)["copy"]
    names = sorted(left, key=lambda path: (not copies.in_scope(path, start["files"], start["folders"]), path))
    reasons = {}
    for path in names:
        reasons.setdefault(left[path], []).append(path)
    details = _clip(names) | {"from": str(old), "complete_list": str(_left_list(manager, view, view.copy))}
    return details, f"。有 {len(names)} 個檔案留在舊副本 {old}，沒有帶過來。" + "；".join(
        f"{_names(paths, 3)} {copies.LEFT[reason]}" for reason, paths in reasons.items()
    ) + "。裡面有這次的成果時，先告訴作者，再自己搬過來"


def _carried(view):
    """How the copy in use was made from the one before, or None for the first one."""
    if view.rebases and view.rebases[-1]["turn"] == view.turn:
        return view.rebases[-1]["previous"]
    return view.turns[-1]["carried"]


def takeover(manager, task_id, *, from_turn, controller=None):
    """The previous AI takes no part. It keeps its old copy, and every command it sends is refused."""
    observed = journal.load(manager.database, task_id)
    name = controller or guess_controller() or f"ai-{from_turn + 1}"
    _require(valid_id(IDENTIFIER, name), "主控代稱只能用英數字、底線和連字號，例如 codex", code=2)
    with _locked(manager, observed.task_id, f"接手（{name}）", wait=120):
        view = journal.load(manager.database, task_id)
        if from_turn != view.turn:
            _require(from_turn < view.turn, f"現在是第 {view.turn} 棒，沒有第 {from_turn} 棒", code=2)
            raise journal.Replaced(view, race=True)
        phase = _phase(view, _submission(manager, view))
        _require(phase not in FINISHED, f"這個任務已經結束（{LABELS.get(phase)}），不需要接手",
                 next_step=f"mah relay status --task-id {view.task_id}")
        turn = view.turn + 1
        folder = _copies(manager, view)
        target, staging = folder / f"turn-{turn}", folder / ".new"
        # Neither name was ever recorded for a holder, so both can only be left by an interrupted takeover.
        copies.remove(staging)
        copies.remove(target)
        before = copies.fingerprint(_copy(manager, view))
        try:  # Only for a project that cannot answer. A damaged record is reported below, with the lease.
            known = _baseline(manager, view)["files"]
        except LedgerError:
            known = ()
        try:
            left = copies.clone(_copy(manager, view), staging, _place_of(view)[0], view.start["files"],
                                view.start["folders"], known=known)
        except LedgerError as exc:
            copies.remove(staging)
            raise RelayError(str(exc), code=exc.code, next_step=takeover_command(view)) from exc
        _keep_left(manager, view, target.name, left)
        staging.rename(target)
        lease = journal.new_lease(turn)
        try:
            journal.take(manager.ledger, view, dict(turn=turn, controller=name, copy=target.name,
                                                    lease_sha256=journal.lease_digest(lease),
                                                    previous=view.controller, carried=dict(
                                                        copy=view.copy, sha256=before, left=len(left))))
        except LedgerError:
            copies.remove(target)
            raise
        # Progress problems must never hide the lease of a takeover that is already recorded.
        view = journal.load(manager.database, task_id)
        try:
            out = progress(manager, view, lease)
        except (LedgerError, OSError, ValueError) as exc:
            out = dict(task_id=view.task_id, controller=name, turn=turn, lease=lease, message=str(exc),
                       workspace=str(_copy(manager, view)), next_step="mah relay status" + _flags(view.task_id, lease))
    if left:
        out["not_carried_over"], sentence = _not_carried(manager, view, left)
        out["message"] += sentence
    out["taken_from"] = observed.controller
    return out | _codex_note(manager, name)


@contextmanager
def _holding(manager, task_id, lease, doing, *, abandoned=False):
    """Refuse a replaced controller before and after waiting for the lock, without changing anything."""
    view = journal.load(manager.database, task_id)
    if not view.holds(lease):
        raise journal.Replaced(view)
    with _locked(manager, view.task_id, f"{doing}（{view.controller}）"):
        view = journal.load(manager.database, task_id)
        if not view.holds(lease):
            raise journal.Replaced(view)
        if view.abandoned and not abandoned:  # No step of any kind, not even repeating an earlier decision.
            _require_open(manager, view, lease)
        with journal.hold(view.task_id, lease):
            yield view


def _require_open(manager, view, lease):
    submission = _submission(manager, view)
    phase = _phase(view, submission)
    if phase in FINISHED:
        raise RelayError(f"這個任務已經結束（{LABELS[phase]}）", next_step=f"mah relay status --task-id {view.task_id}")
    if phase in WRITING:
        raise RelayError("作者已經採納，寫回還沒完成，先接續寫回",
                         next_step="mah relay recover" + _flags(view.task_id, lease))
    return submission


def note(manager, task_id, lease, *, done=(), todo=(), questions=()):
    """A replacement for the previous note, never a requirement for the next AI."""
    values = dict(done=list(done), todo=list(todo), questions=list(questions))
    for items in values.values():
        _require(len(items) <= 20 and all(item.strip() and len(item) <= 500 for item in items),
                 "每一類最多 20 則，每則 1～500 個字", code=2)
        _no_secret("筆記", *items)
    with _holding(manager, task_id, lease, "記筆記") as view:
        _require_open(manager, view, lease)
        journal.append(manager.ledger, view.task_id, lease, "noted", values | dict(
            controller=view.controller, turn=view.turn, **_noted_content(manager, view)))
        return progress(manager, journal.load(manager.database, task_id), lease)


def _noted_content(manager, view):
    """What the copy holds while a note is written, so that a report can tell whether it changed afterwards."""
    try:
        result = _inspect(manager, view, _baseline(manager, view))
    except (LedgerError, OSError, ValueError):  # A note is worth keeping, whatever is wrong with the copy.
        return {}
    return dict(number=view.number, files=_file_digests(result), problems=sorted({path for path, _ in result.problems}))


def _note_mark(manager, view, baseline, result):
    """Who wrote the note and when, as soon as it may not speak for the present any more. Otherwise nothing."""
    noted = view.noted
    if not noted:
        return ""
    earlier, changed = noted["seq"] < view.turns[-1]["seq"], False
    if "files" in noted:  # An older version did not record what the copy held.
        before = baseline if noted["number"] == view.number else _baseline(manager, view, noted["number"])
        then = {path: dw._digest([entry, before["modes"][path]]) for path, entry in before["files"].items()}
        then |= noted["files"] | dict.fromkeys(noted["problems"], "problem")
        now = {path: dw._digest([entry, result.modes[path]]) for path, entry in result.entries.items()}
        # Whether a new file is ignored cannot be told while the project is away, so such files never count.
        ignored = {*result.ignored, *result.generated}
        changed = {path: value for path, value in then.items() if path not in ignored} != now
    if not earlier and not changed:
        return ""
    return f"（{noted['controller']} 在 {display_time(noted['ts'])} 寫的{'，之後內容又改過' if changed else ''}）"


# ---- Tests and acceptance ----------------------------------------------------------------------------
def _record_test(manager, view, lease, result, tests, *, independent, run_id=None):
    rows = [{key: t[key] for key in ("test_id", "status", "exit_code")}
            | ({"changed_files": t["changed_files"][:SHOWN]} if t.get("changed_files") else {}) for t in tests]
    journal.append(manager.ledger, view.task_id, lease, "tested", dict(
        controller=view.controller, turn=view.turn, candidate_sha256=result.digest, files=_file_digests(result),
        tests=rows, independent=independent, run_id=run_id))
    return rows


def _output(tests):
    """Short masked endings of the failed tests. The complete logs stay in the local state folder."""
    shown = []
    for test in tests:
        if test["status"] == "passed":
            continue
        row = dict(test_id=test["test_id"], status=test["status"], exit_code=test["exit_code"])
        if test.get("changed_files"):
            row["changed_files"] = test["changed_files"][:SHOWN]
        for stream in ("stdout", "stderr"):
            path = Path(test[stream + "_path"])
            if path.is_file():
                row[stream + "_tail"] = _tail(path.read_bytes())
                row[stream + "_path"] = str(path)
        shown.append(row)
    return shown


def _discard(folder):
    """A program that the tests left running can keep the folder in use. The next test tries again."""
    try:
        copies.remove(folder)
    except (OSError, LedgerError):
        pass


def test(manager, task_id, lease):
    """Run the acceptance plan on a fresh copy of what would be written back, and remember the result."""
    with _holding(manager, task_id, lease, "測試") as view:
        _require_open(manager, view, lease)
        baseline = _baseline(manager, view)
        result = _inspect(manager, view, baseline)
        place = _folder(manager, view.task_id) / "tests"
        for left in place.glob("*/copy"):
            _discard(left)
        work = place / uuid4().hex
        (work / "logs").mkdir(parents=True)
        copy = work / "copy"
        copy.mkdir()
        base = _base(manager, view)
        blobs = {path: result.blobs.get(path) if path in result.blobs else dw._read(base, path)
                 for path in result.entries}
        copies.write(copy, blobs, result.modes)
        tests = joint_service._run_tests(copy, view.start["plan"], work / "logs", {"files": result.entries}, result.modes)
        rows = _record_test(manager, view, lease, result, tests, independent=False)
        _discard(copy)  # Only now: the result counts, whatever becomes of the folder.
        out = progress(manager, journal.load(manager.database, task_id), lease)
    out["tests"] = rows
    if any(row["status"] != "passed" for row in rows):
        out["failures"] = _output(tests)
        if not out["problems"]:
            out["message"] = "測試沒有通過，看 failures，修好後再執行一次"
            out["next_step"] = "mah relay test" + _flags(view.task_id, lease)
    return out


def _abandon(manager, run_id):
    """Close a copy step whose end the general Worker rule cannot prove. Return whether that was safe.

    This step is mah's own fixed script and writes only to a throwaway folder that belongs to this one Run.
    With both recorded processes gone nobody can still release it, and an abandoned Run is never adopted.
    """
    with closing(connect_read_only(manager.database)) as db:
        run = manager._run(db, run_id)
        owner = manager._last_process(db, run, "LAUNCHING")[0]
        writer = manager._last_process(db, run, "RUNNING")[0]
    if (run["state"] != "SUBMISSION_UNKNOWN" or run["model_requested"] != RELAY_WRITER["model"]
            or owner not in ("gone", "reused") or writer not in ("gone", "reused", "missing")):
        return False
    manager.ledger.transition(run_id, "SUBMISSION_UNKNOWN", "ABANDONED")
    return True


def _resume(manager, run_id):
    """Bring an interrupted attempt to a checked delivery, or close it. Return whether it can be used."""
    service = DeliveryService(manager)
    run = manager.ledger.get_run(run_id)
    if run is None:
        return False
    if run["state"] in ("RESERVED", "PREPARED"):
        manager.cancel(run_id)
        return False
    if run["state"] in ("LAUNCHING", "RUNNING", "TIMED_OUT", "SUBMISSION_UNKNOWN"):
        deadline = monotonic() + 10
        while True:  # The waiting launcher notices the lost controller by itself and ends.
            manager.scan()
            run = manager.ledger.get_run(run_id)
            if run["state"] not in ("LAUNCHING", "RUNNING") or monotonic() >= deadline:
                break
            sleep(0.1)
        if run["state"] in ("LAUNCHING", "RUNNING", "TIMED_OUT", "SUBMISSION_UNKNOWN"):
            try:
                service._mark_failed(run_id, "relay_interrupted")
            except LedgerError:
                if not _abandon(manager, run_id):
                    raise
            return False
    if run["state"] == "COLLECTING":
        try:
            service.resolve(run_id)
        except LedgerError:
            if manager.ledger.get_run(run_id)["state"] in ("COLLECTING", "DELIVERED"):
                raise
            return False
    result = service.result(run_id)
    if result["state"] == "DELIVERED" and result["gate"] == "pending":
        result = service.resolve(run_id)
    return result["state"] == "DELIVERED" and result["gate"] == "ready"


def _retire(manager, submission):
    """Close an attempt that the current content replaced. Its records stay, but it can never be adopted."""
    run_id = submission["run_id"]
    service = DeliveryService(manager)
    if submission["phase"] == "interrupted" and _resume(manager, run_id):
        service._mark_failed(run_id, "relay_superseded")
    elif submission["phase"] in ("verified", "expired", "damaged"):
        service._append(run_id, "invalidated", dict(reason="relay_superseded", observation_sha256=digest(run_id)))


# ---- A new starting point ----------------------------------------------------------------------------
def _conflict(manager, view, old, new, blobs, clone, row, renamed):
    """One file that both sides changed: what the project did, what to do, and what a merge would lose.

    blocked means it cannot go on like this. lost names edits of the author that only the author may give up.
    """
    path, start = row["path"], view.start
    repo = Path(start["repo"])
    out, blocked, lost = dict(path=path), False, []
    left = {item["path"]: item["reason"] for item in new["left_out"]}
    if "other" in row:
        out.update(project=f"新增了 {row['other']}", do="兩個名稱只差大小寫，或一個是檔案、一個是資料夾，不能同時存在。"
                                                       "把副本裡的這個檔案換一個名稱")
        blocked = True
    elif path in new["files"]:
        origin = path if path in old["files"] else renamed.get(path)
        out.update(project="改過這個檔案" if path in old["files"] else f"可能是從 {origin} 改名來的" if origin
                   else "也新增了同名的檔案", project_file=str(repo / path))
        if copies.in_scope(path, start["files"], start["folders"]):
            out["do"] = "把 project_file 現在的內容也放進副本的這個檔案，兩邊的修改都要留著"
            before = dw._read(_base(manager, view), origin) if origin else None
            lost = merge.not_kept(before, blobs[path], (clone / path).read_bytes())
            mode = copies._mode((clone / path).lstat(), new["modes"][path])
            if path in old["files"] and old["modes"][path] != new["modes"][path] != mode:
                lost.append(merge.edit("（執行權限）", "你改過，合併後不一樣"))
        else:
            out["do"], blocked = "這個檔案不在可以改的範圍，把副本裡的內容改成和 project_file 一樣", True
    elif path in left or copies.exact(repo, path):
        out.update(project=f"現在的版本{left.get(path, copies.REASONS['ignored'])}，不能帶進副本",
                   do="請作者先處理專案裡的這個檔案，或把副本裡的內容改回 start_file 的樣子")
        blocked = True
    elif path in renamed.values():
        name = next(name for name, origin in renamed.items() if origin == path)
        out.update(project=f"可能把這個檔案改名成 {name}", project_file=str(repo / name), do=(
            f"把這次在這個檔案的修改搬到副本的 {name}，以 project_file 的內容為準再加進去，然後刪掉副本裡舊的這個檔案。"
            "直接刪掉會失去這次的修改。看起來不是改名時先問作者"
            if copies.in_scope(name, start["files"], start["folders"]) else
            f"{name} 不在可以改的範圍，這次的修改搬不過去。先問作者要怎麼做"))
        lost = [merge.edit("（整個檔案）", f"你可能改名成 {name}，副本裡還留著舊的檔案")]
    else:
        out.update(project="刪掉了這個檔案", do="把副本裡的這個檔案也刪掉。覺得應該留著時先問作者")
        lost = [merge.edit("（整個檔案）", "你刪掉了，副本裡還留著")]
    if path in old["files"]:
        out["start_file"] = str(_base(manager, view) / path)
    return out, blocked, lost


def _one_line(text):
    """Masked, and without characters that could break out of its line in the report."""
    clean = _mask(_HOME.sub("~", text), 200)[0]
    return "".join(c if c.isprintable() else " " for c in clean)


def _place(row, project="換起點時專案", start="原本起點"):
    """Where the author finds a line. The text alone is not enough when it occurs more than once."""
    def near(text):
        return "檔案的開頭或結尾" if text is None else f"「{_short(_one_line(text), 60)}」"

    if row["number"] is None:
        return ""
    text = f"{project if row['side'] == 'project' else start}的第 {row['number']} 行"
    if row["near"] != (None, None):
        text += f"，在{near(row['near'][0])}和{near(row['near'][1])}之間"
    return text + (f"，現在在副本的第 {row['copy']} 行" if row["copy"] else "")


def _settle(manager, view, lease, old, new, blobs, clone, conflicts, merged, agreed, renamed):
    """Stop until every file that both sides changed is merged. Return the author's edits that were given up."""
    if not conflicts:
        return []
    # The confirmation names the project content it was made for, so a later edit of the author cannot slip by.
    seen = dw._digest(dict(files=new["files"], modes=new["modes"]))
    command = f"mah relay rebase{_flags(view.task_id, lease)} --merged {seen}"
    rows, blocked, lost = [], [], {}
    for row in conflicts:
        out, stuck, gone = _conflict(manager, view, old, new, blobs, clone, row, renamed)
        rows.append(out)
        blocked += [row["path"]] if stuck else []
        if gone:
            lost[row["path"]] = gone
    details = dict(conflicts=rows, merged_command=command + " --reason 作者回覆繼續")
    names = _names(row["path"] for row in rows)
    if merged != seen:
        again = "專案在你合併的時候又有變動，請重新核對。" if merged else ""
        raise RelayError(f"{again}專案和這次的工作都改了 {names}，沒有自動合併，也沒有改變任何東西。"
                         "照 conflicts 逐一改好目前 workspace 裡的檔案，兩邊的內容都放進去之後，才執行 merged_command 確認",
                         code=20, **details)
    _require(not blocked, f"{_names(blocked)} 還沒有處理好，沒有改變任何東西。照 conflicts 的 do 改好再執行 merged_command",
             code=20, **details)
    pinned = dw._digest(sorted(lost.items()))
    shown = [dict(path=path, line=_one_line(row["line"]), what=row["what"], where=_place(row))
             for path, gone in sorted(lost.items()) for row in gone]
    if lost and agreed != pinned:
        raise RelayError(
            f"合併後少了作者改過的內容，或無法確認還在，{_names(sorted(lost))} 共 {len(shown)} 處，列在 not_kept。沒有改變任何東西。"
            "漏掉的就補進副本，再執行 merged_command。兩邊互相衝突、只能留一個時，把 not_kept 給作者看，"
            "作者同意不保留，才執行 agreed_command，並把 --reason 換成作者的原話",
            code=20, not_kept=shown[:NOT_KEPT], not_kept_omitted=max(0, len(shown) - NOT_KEPT),
            agreed_command=f"{command} --author-agreed {pinned} --reason 作者同意不保留", **details)
    return shown


def _keep_given_up(folder, view, number, reason, given_up):
    """The complete list for the author, together with the lists of earlier starting points."""
    earlier = next((folder / item["given_up_file"] for item in reversed(view.rebases) if item.get("given_up_file")), None)
    lines = [f"第 {number} 個起點　AI 回報你同意不保留，填的理由　{reason}", ""]
    for row in given_up:
        lines += [row["path"], f"　{row['what']}　{row['where']}".rstrip("　"), f"　{row['line']}", ""]
    text = "\n".join(lines) + ("\n" + earlier.read_text(encoding="utf-8") if earlier and earlier.is_file() else "")
    name = f"not-kept-{number}.txt"
    atomic_write(folder / name, text.encode("utf-8"))
    return name


def rebase(manager, task_id, lease, *, reason, merged=None, agreed=None):
    """Go on from the project as it is now. The project is only read, and the old copy stays as it is.

    Everything is prepared under names that no record mentions yet. One appended row then switches the starting
    point, the working copy and every older proof together, so an interrupted run changes nothing.
    """
    _require(0 < len(reason.strip()) <= 500, "請用 --reason 附上作者的回覆，最多 500 個字", code=2)
    _no_secret("作者的回覆", reason)
    with _holding(manager, task_id, lease, "換到新的起點") as view:
        submission = _require_open(manager, view, lease)
        old, start = _baseline(manager, view), view.start
        repo = _sound_project(view).repo
        blobs, new = _capture(manager, repo, start["files"], start["folders"], start.get("reference"))
        _require(new["source"] != old["source"], "專案和現在的起點一樣，不需要換。這次沒有改變任何東西",
                 next_step="mah relay status" + _flags(view.task_id, lease))
        number, folder, current = view.number + 1, _folder(manager, view.task_id), _copy(manager, view)
        base, copy = folder / f"base-{number}", _copies(manager, view) / f"base-{number}"
        copies.remove(base)
        copies.remove(copy)
        try:
            before = copies.fingerprint(current)
            left = copies.clone(current, copy, repo, start["files"], start["folders"])
            lost = [path for path in left if path in old["files"]]
            _require(not lost, f"{_names(lost)} 是連結或太大，不能帶到新的副本。先處理好再執行一次，這次沒有改變任何東西", code=20)
            _keep_left(manager, view, copy.name, left)
            take, conflicts = copies.compare(copy, old, new)
            renamed = copies.renames(old, new, lambda path: dw._read(_base(manager, view), path), blobs.get)
            given_up = _settle(manager, view, lease, old, new, blobs, copy, conflicts, merged, agreed, renamed)
            copies.advance(copy, take, blobs, new["modes"])
            base.mkdir()
            copies.write(base, blobs, new["modes"])
            record = dw.canonical(new)
            atomic_write(folder / _record_name(number), record)
            _require(not _project_changes(view, new), "專案剛好又有變動，這次沒有改變任何東西。請再執行一次", code=20)
            reason = _mask(_HOME.sub("~", reason.strip()), 500)[0]
            saved = _keep_given_up(folder, view, number, reason, given_up) if given_up else None
            if submission:
                _retire(manager, submission)
            journal.append(manager.ledger, view.task_id, lease, "rebased", dict(
                number=number, turn=view.turn, controller=view.controller, copy=copy.name, reason=reason,
                baseline_sha256=sha256(record).hexdigest(), previous=dict(
                    copy=view.copy, sha256=before, left=len(left)),
                merged=sorted(row["path"] for row in conflicts), renamed=renamed, given_up_count=len(given_up),
                given_up_marks=[_mark(row["path"], row["line"]) for row in given_up],
                given_up=given_up[:GIVEN_UP], given_up_file=saved))
        except (LedgerError, OSError, ValueError, subprocess.SubprocessError):
            copies.remove(copy)
            copies.remove(base)
            for name in (_record_name(number), f"not-kept-{number}.txt", _left_list(manager, view, copy.name).name):
                (folder / name).unlink(missing_ok=True)
            raise
        view = journal.load(manager.database, task_id)
        try:  # As with a takeover, a later problem must not hide the new place to work in.
            out = progress(manager, view, lease)
        except (LedgerError, OSError, ValueError) as exc:
            out = dict(task_id=view.task_id, lease=lease, workspace=str(copy), message=str(exc),
                       next_step="mah relay status" + _flags(view.task_id, lease))
    changes = copies.moved(old, new)
    out["from_project"] = _clip([dict(path=path, change=changes[path]) for path in take])
    out["message"] = ("已換到新的起點，專案沒有被改動。從現在起只在新的 workspace 裡修改，舊副本不會再被採用。"
                      f"之前的測試、驗收和報告全部作廢，要重新做。{out['message']}")
    if left:
        out["not_carried_over"], sentence = _not_carried(manager, view, left)
        out["message"] += sentence
    return out


# ---- What becomes of the author's own edits ----------------------------------------------------------
def _mark(path, line):
    return dw._digest([path, line])[:16]


def _edits_in(start, project, mine, modes):
    """The author's edits from the last commit to the project that mine does not certainly hold, or None: no edits."""
    if start and b"\r" not in start and project.count(b"\r\n") == project.count(b"\n") > 0:
        start = start.replace(b"\n", b"\r\n")  # Git itself writes these endings when it checks a file out.
    before, now, after = modes
    changed_mode = before is not None and before != now
    if start == project and not changed_mode:
        return None
    rows = [] if start == project else merge.not_kept(start, project, mine)
    return rows + ([merge.edit("（執行權限）", "你改過，合併後不一樣")] if changed_mode and after != now else [])


def _first_name(view, path):
    """What a file was called at the very start, when the author renamed it since."""
    for item in reversed(view.rebases):
        path = item.get("renamed", {}).get(path, path)
    return path


def _author_edits(manager, view, baseline, result):
    """(kept, lost, unknown) for the files that would be written: where the author's own edits are afterwards.

    Such an edit is anything that the project has now and the last commit before the relay had not: work that
    was not committed at the start, and everything that came in with a new starting point. The contents decide,
    not the names. What cannot be compared is unknown, never kept.
    """
    first, repo = _baseline(manager, view, 1)["source"]["files"], dw._directory(view.start["repo"])
    limit, base = dw.SnapshotLimits().max_file_bytes, _base(manager, view)
    kept, lost, unknown = [], {}, []
    for path in result.changed:
        if path not in baseline["files"]:  # The project has nothing at a new name.
            continue
        head = (first.get(_first_name(view, path)) or {}).get("head")
        if head and (head["sha256"], head["mode"]) == (baseline["files"][path]["sha256"], baseline["modes"][path]):
            continue  # The author never changed it.
        try:
            project = dw._read(base, path)
            _require(project is not None and dw._entry(project) == baseline["files"][path], "起點的副本被改過", code=20)
            start = None
            if head:
                with dw._Blobs(*dw._git_command(repo, "cat-file", "--batch")) as objects:
                    start = objects.read(head["oid"], limit)
            rows = _edits_in(start, project, result.blobs[path],
                             (head and head["mode"], baseline["modes"][path], result.modes[path]))
        except (LedgerError, OSError, subprocess.SubprocessError):
            unknown.append(path)
            continue
        if rows:
            rows = [row for row in rows if row["line"] != merge.BLANK] or rows  # Empty lines go with their text.
            lost[path] = [dict(path=path, line=_one_line(row["line"]), what=row["what"].replace("合併後", "採納後"),
                               where=_place(row, "專案現在", "開始前最後一次提交")) for row in rows]
        elif rows is not None:
            kept.append(path)
    return kept, lost, unknown


def _lost_lines(rows, limit):
    """A few of the edits, one line each."""
    lines = []
    for row in rows[:limit]:
        place = row["where"].partition("，")[0]
        lines.append(f"　{scope_files._shown(row['path'])}　{row['what']}　{row['line'] if len(row['line']) <= 60 else row['line'][:60] + '…'}"
                     + (f"（{place}）" if place else ""))
    return lines


def _own_edits(manager, view, baseline, result, limit):
    """(report lines, edits that adopting removes). Edits that the author gave up before are not named twice."""
    kept, lost, unknown = _author_edits(manager, view, baseline, result)
    # An older version recorded only the first few of them.
    agreed = Counter(mark for item in view.rebases for mark in item.get(
        "given_up_marks", [_mark(row["path"], row["line"]) for row in item.get("given_up", ())]))
    rows = []
    for row in (row for path in sorted(lost) for row in lost[path]):
        mark = _mark(row["path"], row["line"])
        if agreed[mark]:
            agreed[mark] -= 1
        else:
            rows.append(row)
    lines = []
    if rows:
        counts = Counter(row["path"] for row in rows)
        places = "、".join(f"{scope_files._shown(path)} {count} 處" for path, count in list(counts.items())[:5])
        places += f" 等 {len(counts)} 個檔案" if len(counts) > 5 else ""
        text = "\n".join([f"接力 {view.task_id}　採納後，你先前改過的這些內容會從專案消失、變回原樣，或無法確認還在", ""] + [
            line for row in rows for line in (row["path"], f"　{row['what']}　{row['where']}".rstrip("　"), f"　{row['line']}", "")])
        saved = _folder(manager, view.task_id) / f"not-kept-{sha256(text.encode()).hexdigest()[:12]}.txt"
        atomic_write(saved, text.encode("utf-8"))
        lines.append(f"採納後會消失　你先前改過的 {len(rows)} 處內容會從專案消失、變回原樣，或無法確認還在（{places}）。不是你要的就不要採納")
        lines += _lost_lines(rows, limit)
        more = f"另有 {len(rows) - limit} 處，" if len(rows) > limit else ""
        lines.append(f"　{more}全部在 {saved}")
    if unknown:
        lines.append(f"無法確認　{_names(unknown, 5)} 裡你先前的修改還在不在，採納前請看修補檔")
    if kept:
        lines.append(f"這些檔案你先前改過，採納後你的修改都還在　{_names(kept, 5)}")
    return lines, rows


def _acceptance_changes(manager, view, baseline):
    """(label, files) behind the frozen plan that differ from the ones at the very start."""
    folder, start, used, unknown = _folder(manager, view.task_id), view.start, set(), False
    first = _baseline(manager, view, 1)
    for record, root in ((first, folder / "base"), (baseline, _base(manager, view))):
        shared = [path for path in record["files"] if not copies.in_scope(path, start["files"], start["folders"])]
        try:
            unknown |= bool(acceptance_paths.check(start["plan"], [], shared, lambda path: dw._read(root, path), used=used))
        except LedgerError:
            unknown = True
    beside = tuple(path.rpartition("/")[0] + "/" for path in used if "/" in path)
    return "可能影響驗收的檔案" if unknown else "驗收用的檔案", [
        path + ("（已刪除）" if change == "刪除" else "") for path, change in copies.moved(first, baseline).items()
        if not copies.in_scope(path, start["files"], start["folders"])
        and (unknown or path in used or path.startswith(beside))]


def _rebase_lines(manager, view, baseline, rows, limit):
    """What the author has to know about a changed starting point, or nothing."""
    if not view.rebases:
        return []
    count = len(copies.moved(_baseline(manager, view, 1), baseline))
    lines = [f"新的起點　開始後專案有變動（{f'{count} 個檔案' if count else '新的提交或 Git 狀態'}），"
             f"已在 {display_time(view.rebases[-1]['ts'])} 換到新的起點，重新驗收過"]
    changed = {row["path"] for row in rows}
    both = sorted({path for item in view.rebases for path in item["merged"]} & changed)
    if both:
        lines.append(f"兩邊都改過　{_names(both, 5)}。上面的行數是和專案現在的內容比，請看修補檔")
    given = [item for item in reversed(view.rebases) if item.get("given_up_count")]
    if given:
        total = sum(item["given_up_count"] for item in given)
        reasons = "、".join(f"「{_short(item['reason'], 60)}」" for item in given[:2]) + ("等" if len(given) > 2 else "")
        lines.append(f"沒有保留或無法確認　你改過的 {total} 處內容。AI 回報你同意，填的理由是{reasons}，程式無法確認。沒同意過就不要採納")
        rows = [row for item in given for row in item["given_up"]][:limit]
        lines += _lost_lines(rows, limit)
        more = f"另有 {total - len(rows)} 處，" if total > len(rows) else ""
        lines.append(f"　{more}全部在 {_folder(manager, view.task_id) / given[0]['given_up_file']}")
    label, tests = _acceptance_changes(manager, view, baseline)
    if tests:
        lines.append(f"{label}　開始後有變動，驗收用的是新版本　{_names(tests, 5)}")
    return lines


def _seal(manager, view, lease, baseline, result, rows):
    """Repeat the change on a fresh project snapshot through the existing local writer, then seal and check it."""
    with closing(connect_read_only(manager.database)) as db:
        if execution_busy(db):
            raise LedgerError(13, "另一個派工還在執行，等它結束再驗收。這次沒有改變任何東西")
    folder, run_id = _folder(manager, view.task_id), "relay-" + uuid4().hex
    repo = dw._directory(view.start["repo"])
    artifact.check_state_path(manager.database.parent, list(result.entries), run_id=run_id)
    writes = [dict(path=row["path"], action=row["action"]) for row in rows]
    reads = sorted(baseline["files"].keys() - result.blobs.keys())
    snapshot = dw.prepare_snapshot(repo, run_id, reads, writes, worktree_root=folder / "sealed-work",
                                   runs_root=manager.root, portable=True)
    source = dw._load(snapshot)[1]
    expected = baseline["source"]
    # The author may be editing right now. The sealed start must be the one this relay began with.
    _require(all(source[name] == expected[name] for name in ("source_head", "head_tree", "index_tree_sha256"))
             and all(source["files"][path] == record for path, record in expected["files"].items()),
             "專案在驗收開始時剛好有變動，已停下", code=20)
    limits = dict(max_changed_paths=view.start["max_files"], max_changed_lines=view.start["max_lines"])
    limits = artifact.asdict(artifact.DeliveryLimits(**limits))
    policy = {"kind": "diff", "core_version": "directory-v1", "limits": limits, "modules": [], "module_roots": []}
    task = f"Relay {view.task_id} candidate {result.digest}".encode()
    task_hash = sha256(task).hexdigest()
    scope = snapshot_scope(snapshot, policy, view.start["plan"]) | dict(limits=limits, relay_task=dict(
        version=1, task_id=view.task_id, turn=view.turn, candidate_sha256=result.digest))
    content = dict(card_id="relay-" + uuid4().hex, repo_root=path_identity(repo), task_key="relay-" + view.task_id,
                   trigger_ids=["T5"], prepare_mode="explicit", allowed_templates=[DELEGATE_TEMPLATE],
                   allowed_targets=[RELAY_WRITER], max_dispatches=1, ttl_minutes=60, timeout_seconds=WRITER_SECONDS,
                   task_sha256=task_hash, delivery_scope=scope) | workspace_binding(snapshot.workspace)
    expires = timestamp(manager.ledger.clock() + timedelta(minutes=content["ttl_minutes"]))
    grant_id, card_sha = journal.submit(manager.ledger, view, lease, content, expires, dict(
        run_id=run_id, candidate_sha256=result.digest, changes=rows, controller=view.controller))
    manager.ledger.check_and_reserve(
        grant_id, run_id, repo_root=repo, template=DELEGATE_TEMPLATE, adapter=RELAY_WRITER["adapter"],
        model=RELAY_WRITER["model"], effort="low", workspace_kind="disposable_worktree",
        workspace_path=snapshot.workspace, task_sha256=task_hash, timeout_seconds=WRITER_SECONDS)
    authorization = artifact._authorization(dict(manager.ledger.get_run(run_id)) | dict(
        card_sha256=card_sha, permission_profile_sha256=dw._digest(scope["profile"]), delivery_limits=limits,
        relay=True), snapshot)
    invocation = dw.canonical(dict(
        run_id=run_id, task_sha256=task_hash, cwd=str(snapshot.workspace), workspace_path=str(snapshot.workspace),
        workspace_format="directory-v1", template=DELEGATE_TEMPLATE, authorization_sha256=dw._digest(authorization),
        snapshot_receipt_sha256=snapshot.receipt_sha256, timeout_s=WRITER_SECONDS, synthetic=True))
    manager.prepare(run_id, task)
    manager.claim_launch(run_id, invocation=invocation)
    collaboration._run_offline_writer(
        manager, run_id=run_id, workspace=snapshot.workspace, task_sha256=task_hash, timeout_seconds=WRITER_SECONDS,
        invocation_hash=dw._hash(invocation), edits={p: raw.decode("utf-8") for p, raw in result.blobs.items()},
        scenario="success", summary="Local relay copy")
    if os.name != "nt":
        for path in result.blobs:
            (snapshot.workspace / path).chmod(0o755 if result.modes[path] == "100755" else 0o644)
    delivered = DeliveryService(manager).collect(run_id)
    _require(delivered["state"] == "DELIVERED" and delivered["gate"] == "ready",
             "封存檢查沒有通過，沒有開始驗收", code=30, next_step=f"mah audit {run_id}")
    return run_id


def _accept(manager, view, run_id):
    run = manager.ledger.get_run(run_id)
    return joint_service._verify(manager, _storage(manager), view.task_id, run_id, task_sha256=run["task_sha256"],
                                 plan=view.start["plan"])


def verify(manager, task_id, lease):
    """Independent acceptance of exactly the current content. A still valid result is not repeated."""
    with _holding(manager, task_id, lease, "驗收") as view:
        submission = _require_open(manager, view, lease)
        baseline = _baseline(manager, view)
        _require_same_project(view, baseline, lease)
        result = _inspect(manager, view, baseline)
        _stop_on_problems(view, lease, baseline, result, "不能驗收")
        _require(result.changed, "還沒有任何修改，沒有東西可以驗收", next_step="mah relay status" + _flags(task_id, lease))
        rows = _measure(manager, view, baseline, result)
        size = _size_problem(view, rows, result)
        _require(size is None, size, code=16)
        _check_plan(view.start["plan"], result.changed, [p for p in result.entries if p not in result.blobs],
                    lambda path: result.blobs.get(path) or dw._read(_base(manager, view), path))
        same = submission and submission["candidate_sha256"] == result.digest
        if same and submission["phase"] == "verified":
            tests, run_id = submission["tests"], submission["run_id"]
        else:
            if same and submission["phase"] == "interrupted" and _resume(manager, submission["run_id"]):
                run_id = submission["run_id"]
            else:
                current = _submission(manager, view)
                if current:
                    _retire(manager, current)
                run_id = _seal(manager, view, lease, baseline, result, rows)
            tests = _accept(manager, view, run_id)
            _record_test(manager, view, lease, result, tests, independent=True, run_id=run_id)
        out = progress(manager, journal.load(manager.database, task_id), lease)
    out["tests"] = [{k: t[k] for k in ("test_id", "status", "exit_code")} for t in tests]
    if any(t["status"] != "passed" for t in tests):
        out["failures"] = _output(tests)
        out["message"] = "獨立驗收沒有通過，看 failures，修好後先測試再驗收"
        out["next_step"] = "mah relay test" + _flags(view.task_id, lease)
    elif not view.noted:
        out["message"] += "。這個任務還沒有筆記，先用 relay note 記下沒做完或有疑問的事，再出報告"
    return out


# ---- Report and decision -----------------------------------------------------------------------------
def _short(text, limit):
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


def _plain(text):
    """One line of Markdown as a reader sees it. What stands in backticks or after a backslash is kept as it is."""
    kept = []

    def keep(found):
        code = found["code"]
        if code is None:
            kept.append(found["mark"])
        else:
            kept.append(code[1:-1] if code.strip() and code[0] == code[-1] == " " else code)
        return f"\0{len(kept) - 1}\0"
    text = re.sub(r"\\(?P<mark>[!-/:-@\[-`{-~])|(?<!`)(?P<ticks>`+)(?!`)(?P<code>.+?)(?<!`)(?P=ticks)(?!`)", keep,
                  text.replace("\0", ""))
    label = r"\[((?:[^\[\]]|\[[^\[\]]*\])*)\]"
    for _ in range(2):  # A picture can be the text of a link.
        text = re.sub(r"!?" + label + r"(?:\((?:[^()]|\([^()]*\))*\)|\[[^\[\]]*\])", r"\1", text)
    text = re.sub(r"<((?:https?://|mailto:)[^<>\s]+)>", r"\1", text)
    text = re.sub(r"~~(?=\S)(.+?)(?<=\S)~~", r"\1", text)
    for count in (3, 2, 1):
        text = re.sub(rf"(?<!\*)\*{{{count}}}(?![\s*])(.+?)(?<![\s*])\*{{{count}}}(?!\*)", r"\1", text)
        text = re.sub(rf"(?<!\w)_{{{count}}}(?![\s_])(.+?)(?<![\s_])_{{{count}}}(?!\w)", r"\1", text)
    return " ".join(re.sub("\0([0-9]+)\0", lambda found: kept[int(found[1])], text).split())


def _title(goal):
    """The task in one short sentence: its first heading, or else the first line that says something."""
    first, code, fence = "", "", None
    for line in goal.splitlines():
        mark = re.match(r" {0,3}(`{3,}|~{3,})(.*)", line)
        if fence:
            if mark and mark[1].startswith(fence) and not mark[2].strip():
                fence = None
            else:
                code = code or " ".join(line.split())
            continue
        if mark and not (mark[1][0] == "`" and "`" in mark[2]):
            fence = mark[1]
            continue
        heading = re.match(r" {0,3}#{1,6}(?:[ \t]+(.*))?$", line)
        if heading:
            text = _plain(re.sub(r"(?:^|[ \t]+)#+[ \t]*$", "", heading[1] or ""))
            if text:
                first = text
                break
        elif not first and not re.fullmatch(r"\s*(?:([-*_])\s*(?:\1\s*){2,}|=+\s*)", line):
            first = _plain(re.sub(r"^\s*(?:(?:>|[-*+]\s|[0-9]{1,9}[.)]\s|\[[ xX]\]\s)\s*)+", "", line))
    text = first or code or " ".join(goal.split())
    return text if len(text) <= 80 else text[:79] + "…"


def _report_text(view, submission, rows, patch, existing, warnings, *, short, note_mark=""):
    start = view.start
    added, deleted = sum(r["added_lines"] for r in rows), sum(r["deleted_lines"] for r in rows)
    lines = [f"【接力報告】{view.task_id}", f"目標　{_title(start['goal'])}",
             f"變更　{len(rows)} 個檔案，+{added} −{deleted}"]
    shown = 5 if short else 10  # Keep it on one screen.
    for row in rows[:shown]:
        mark = {"only": "，只有換行格式改變", "likely": "，整份都變了，可能是換行格式改變"}.get(row.get("line_endings"), "")
        lines.append(f"　{'新增' if row['action'] == 'create' else '修改'} {scope_files._shown(row['path'])}"
                     f"　+{row['added_lines']} −{row['deleted_lines']}{mark}")
    if len(rows) > shown:
        lines.append(f"　另有 {len(rows) - shown} 個檔案，見修補檔")
    if _raised(start):
        lines.append("變更上限　" + _raised(start))
    tests = "、".join(t["test_id"] for t in submission["tests"])
    lines.append(f"獨立驗收　全部通過（{_short(tests, 80)}），有效到 {display_time(submission['expires_at'])}")
    notes = view.noted
    for label, key in (("沒做完", "todo"), ("有疑問", "questions")) if notes else ():
        items = notes[key]
        text = "；".join(_short(item, 80) for item in items[:3]) + (f"；另有 {len(items) - 3} 則" if len(items) > 3 else "")
        lines.append(f"{label}　{text or '沒有'}{note_mark}")
    if existing:
        lines.append(f"{'換起點時' if view.rebases else '開始前'}已有　{len(existing)} 個檔案的未提交修改，沒有算在上面")
    lines += warnings
    lines += [f"修補檔　{patch}", "專案還沒有改變。請回覆「採納並套用」或「拒絕」"]
    return "\n".join(lines)


def _current(manager, view, lease, *, allow_expired=False):
    """The verified attempt that still matches the copy, the project and the clock, or a clear refusal."""
    submission = _require_open(manager, view, lease)
    again = "mah relay verify" + _flags(view.task_id, lease)
    phase = submission and submission["phase"]
    _require(phase != "failed", "獨立驗收沒有通過，不能採納", next_step="mah relay test" + _flags(view.task_id, lease))
    _require(allow_expired or phase != "expired", "獨立驗收已過期，不能採納舊的那份，請重新驗收", next_step=again)
    _require(phase in ("verified", "expired"), "還沒有通過獨立驗收", next_step=again)
    _require(timestamp(manager.ledger.clock()) >= submission["verified_at"], "系統時間早於驗收時間，請先校正時間")
    baseline = _baseline(manager, view)
    _require_same_project(view, baseline, lease)
    result = _inspect(manager, view, baseline)
    _stop_on_problems(view, lease, baseline, result, "不能寫回")
    if result.digest != submission["candidate_sha256"]:
        raise RelayError("驗收之後工作副本又改過，不能採納舊的那份，請重新驗收", next_step=again)
    return submission, baseline, result


def _sealed(service, run_id):
    sealed = service.journal._seal(service.journal.show(run_id))
    return sealed, artifact.verify_delivery(sealed)


def _document(manager, view, submission, baseline, result):
    run_id, service = submission["run_id"], DeliveryService(manager)
    sealed, receipt = _sealed(service, run_id)
    rows = view.submitted["changes"]
    _require({r["path"]: (r["action"], r["added_lines"], r["deleted_lines"]) for r in rows}
             == {c["path"]: (c["action"], c["added_lines"], c["deleted_lines"]) for c in receipt["changes"]},
             "變更清單和封存內容不符，已停下", code=20)
    patch = sealed.path / "artifact.patch"
    given_up = any(item.get("given_up_count") for item in view.rebases)
    own, not_kept = _own_edits(manager, view, baseline, result, GIVEN_UP - given_up)
    warnings = _rebase_lines(manager, view, baseline, rows, GIVEN_UP - bool(not_kept)) + own
    if result.ignored:
        warnings.append(f"沒有寫回　{_names(result.ignored, 5)}，被專案的 .gitignore 排除")
    text = _report_text(view, submission, rows, patch, baseline["existing"], warnings,
                        short=given_up or bool(not_kept), note_mark=_note_mark(manager, view, baseline, result))
    document = dict(format="relay-report-v1", task_id=view.task_id, run_id=run_id, project=view.start["repo"],
                    goal_sha256=sha256(view.start["goal"].encode()).hexdigest(), changes=rows,
                    receipt_sha256=sealed.receipt_sha256, patch_sha256=receipt["patch_sha256"],
                    verification_sha256=submission["verification_sha256"], tests=submission["tests"],
                    verified_at=submission["verified_at"], expires_at=submission["expires_at"], text=text)
    document.update(plan_sha256=digest(view.start["plan"]), ignored_sha256=digest(sorted(result.ignored)),
                    note_seq=view.noted and view.noted["seq"])
    return document, patch, not_kept


def report(manager, task_id, lease):
    """One screen for the author. The same content always gives the same hash."""
    with _holding(manager, task_id, lease, "產生報告") as view:
        submission, baseline, result = _current(manager, view, lease)
        run_id = submission["run_id"]
        document, patch, not_kept = _document(manager, view, submission, baseline, result)
        text = document["text"]
        sha = digest(document)
        folder = manager._directory(run_id) / "relay"
        folder.mkdir(exist_ok=True)
        _publish(folder / f"{sha}.json", dw.canonical(document))
        if not view.reported or view.reported["report_sha256"] != sha:
            journal.append(manager.ledger, view.task_id, lease, "reported", dict(
                report_sha256=sha, run_id=run_id, verification_sha256=submission["verification_sha256"],
                controller=view.controller))
            view = journal.load(manager.database, task_id)
    return dict(task_id=view.task_id, text=text, report_sha256=sha, patch_path=str(patch),
                **(dict(not_kept=_clip(not_kept)) if not_kept else {}),
                message=("作者先前改過的內容有些不在這次的成果裡，列在 not_kept。不是任務要你刪的，就補回副本再重新驗收。"
                         if not_kept else "")
                        + "把 text 全文給作者看。作者明確說「採納並套用」才執行 decision_steps 的 apply，說「拒絕」才執行 reject。"
                          "沉默或要求修改都不算採納",
                next_step="mah relay report" + _flags(view.task_id, lease),
                decision_steps=_decision_steps(view, lease, submission))


def _pinned(manager, view, submission, report_sha256, *, renewal=False):
    resumed = (renewal and view.reported and view.reported["run_id"] == submission["run_id"]
               and view.reported["verification_sha256"] in submission.get("previous", ()))
    _require(_reported(view, submission) or resumed, "這次驗收還沒有報告", next_step="mah relay report" + _flags(view.task_id))
    _require(report_sha256 == view.reported["report_sha256"],
             "作者看過的報告已經換過，不能用舊的那份。請把最新報告給作者看")
    raw = dw._read(manager._directory(submission["run_id"]) / "relay", report_sha256 + ".json", 32 * artifact.MIB,
                   check_streams=True)
    _require(raw is not None and sha256(raw).hexdigest() == report_sha256, "報告檔不見了或被改過，請重新產生報告", code=20)
    document = json.loads(raw)
    if renewal:
        return document
    return dict(report_sha256=report_sha256, text=document["text"])


def _consent(manager, view, action, mode, confirm, document):
    """The same author rule as joint tasks: manual_cli needs the author's own confirmation in a terminal."""
    if mode == "codex_prompt":
        return mode
    _require(mode == "manual_cli" and confirm is not None
             and confirm(action, view.task_id, view.start["repo"], document) == TERMINAL_EVIDENCE,
             "必須由作者在互動終端親自確認")
    return mode


def _decide(manager, view, submission, decision, *, decision_ref, reason, via, report_sha256=None):
    accepted = decision == "accept_and_apply"
    payload = dict(operation_id="relay-" + uuid4().hex, delivery_id=submission["run_id"], decision=decision,
                   reason=reason, approved_via=via, decision_ref=decision_ref,
                   verification_receipt_sha256=submission["verification_sha256"] if accepted else None)
    if accepted:
        payload.update(expires_at=submission["expires_at"], report_sha256=report_sha256,
                       acceptance_sha256=digest(dict(tests=submission["tests"], verified_at=submission["verified_at"])))
    path = joint_service._decision_file(_storage(manager), view.task_id, payload)
    DeliveryService(manager).decide(submission["run_id"], path, accepted=accepted)


def _write(manager, submission):
    """Only the recorded author decision authorizes this write."""
    service, run_id = DeliveryService(manager), submission["run_id"]
    last = service.history(run_id)[-1]
    decision = last["payload"]
    _require(last["kind"] == "decision" and decision["decision"] == "accept_and_apply", "找不到作者的採納決定", code=20)
    return safe_apply.apply_accepted(service, run_id, approval=safe_apply.ApplyDecision(
        "accept_and_apply", run_id, submission["receipt_sha256"], decision["verification_receipt_sha256"],
        decision["decision_sha256"], decision["report_sha256"], decision["acceptance_sha256"]))


def _replayed(manager, view, submission, decision, ref, reason, report_sha256):
    if not submission or submission["phase"] not in FINISHED + WRITING:
        return False
    with closing(connect_read_only(manager.database)) as db:
        return previous_decision(db, submission["run_id"], decision, ref, reason, report_sha256)


def _written(manager, view, lease):
    out = progress(manager, journal.load(manager.database, view.task_id), lease)
    return {k: out[k] for k in ("task_id", "state", "project", "workspace", "abandoned", "changes", "last_writeback", "unfinished_writeback",
                                "changed_project_files", "rebase_command", "reverified", "message", "next_step", "decision_steps")
            if k in out}


def _application(manager, view, lease, sha):
    """Compare with the exact report the author saw, including notes and ignored files."""
    submission, baseline, result = _current(manager, view, lease, allow_expired=True)
    if submission["phase"] != "expired" and _reported(view, submission):
        return submission, result, _pinned(manager, view, submission, sha)
    original = _pinned(manager, view, submission, sha, renewal=True)
    # Re-render with the original timestamps and receipt. Only acceptance freshness may change.
    previous = submission | {key: original[key] for key in ("verified_at", "expires_at", "verification_sha256")}
    current = _document(manager, view, previous, baseline, result)[0]
    _require(current == original, "原驗收已過期，報告內容也有變動，請重新驗收並出報告",
             next_step="mah relay verify" + _flags(view.task_id, lease))
    return submission, result, dict(report_sha256=sha, text=original["text"])


def apply(manager, task_id, lease, *, report_sha256, decision_ref, reason, mode="codex_prompt", confirm=None):
    _require(valid_id(SHA256, report_sha256), "請用 --report-sha256 指定作者看過的完整報告雜湊")
    _no_secret("作者的回覆", reason, decision_ref)
    with _holding(manager, task_id, lease, "寫回") as view:
        submission = _submission(manager, view)
        if _replayed(manager, view, submission, "accept_and_apply", decision_ref, reason, report_sha256):
            return _written(manager, view, lease)
        document = _application(manager, view, lease, report_sha256)[2]
        via = _consent(manager, view, "apply", mode, confirm, document)
        # The author may have needed minutes to answer in the terminal.
        submission, result, _ = _application(manager, view, lease, report_sha256)
        if submission["phase"] == "expired":
            run_id = submission["run_id"]
            tests = joint_service._verify(
                manager, _storage(manager), task_id, run_id, task_sha256=manager.ledger.get_run(run_id)["task_sha256"],
                plan=view.start["plan"], renew_joint=submission["verification_sha256"])
            _record_test(manager, view, lease, result, tests, independent=True, run_id=run_id)
            if any(t["status"] != "passed" for t in tests):
                raise RelayError("獨立驗收沒有通過，修好後請重新驗收並出報告", code=30, failures=_output(tests),
                                 next_step="mah relay test" + _flags(task_id, lease))
            view = journal.load(manager.database, task_id)
            submission = _application(manager, view, lease, report_sha256)[0]
            _require(submission["phase"] == "verified", "重新驗收已過期，請重新驗收")
        _decide(manager, view, submission, "accept_and_apply", decision_ref=decision_ref, reason=reason, via=via,
                report_sha256=report_sha256)
        _write(manager, submission)
        return _written(manager, view, lease)


def reject(manager, task_id, lease, *, decision_ref, reason, report_sha256=None, mode="codex_prompt", confirm=None):
    """The author's refusal ends the task. Nothing is written, and the copy stays on disk."""
    _no_secret("作者的回覆", reason, decision_ref)
    with _holding(manager, task_id, lease, "記錄拒絕") as view:
        submission = _submission(manager, view)
        if _replayed(manager, view, submission, "reject", decision_ref, reason, None):
            return _written(manager, view, lease)
        _require_open(manager, view, lease)
        _require(submission and submission["phase"] in ("verified", "expired"),
                 "還沒有給作者決定的成果，沒有東西可以拒絕。不做了可以直接放著，專案沒有改變")
        document = _pinned(manager, view, submission, report_sha256) if _reported(view, submission) else None
        via = _consent(manager, view, "reject", mode, confirm, document)
        _decide(manager, view, submission, "reject", decision_ref=decision_ref, reason=reason, via=via)
        return _written(manager, view, lease)


def abandon(manager, task_id, lease, *, decision_ref, reason, mode="codex_prompt", confirm=None):
    """The author gives the task up at any point before a writeback. The project and every copy stay as they are."""
    _require(re.fullmatch(r"final:[A-Za-z0-9_.-]{1,120}", decision_ref),
             "請用 --decision-ref 填 final: 開頭的全新作者決定代號", code=2)
    _require(reason.strip() and len(reason) <= 500, "請用 --reason 附上作者的回覆，最多 500 個字", code=2)
    _no_secret("作者的回覆", reason, decision_ref)
    with _holding(manager, task_id, lease, "記錄放棄", abandoned=True) as view:
        if view.abandoned:
            _require((view.abandoned["decision_ref"], view.abandoned["reason"]) == (decision_ref, reason),
                     "這個任務已經結束（作者已放棄），不能換理由或代號再決定一次",
                     next_step="mah relay status" + _flags(view.task_id))
            return _written(manager, view, lease)
        submission = _require_open(manager, view, lease)
        with closing(connect_read_only(manager.database)) as db:
            require_unused_ref(db, decision_ref)
        via = _consent(manager, view, "abandon", mode, confirm, None)
        if submission:  # Before the last row: afterwards nobody holds the task, and nothing could close it.
            _retire(manager, submission)
        journal.abandon(manager.ledger, view.task_id, lease, dict(
            turn=view.turn, controller=view.controller, decision_ref=decision_ref, reason=reason, approved_via=via))
        return _written(manager, view, lease)


def recover(manager, task_id, lease):
    """Continue an adopted writeback that never started, or undo exactly the writes of an interrupted one."""
    with _holding(manager, task_id, lease, "復原寫回") as view:
        submission = _submission(manager, view)
        phase = submission and submission["phase"]
        _require(phase in WRITING, "沒有中斷的寫回，不需要復原", next_step="mah relay status" + _flags(task_id, lease))
        if phase == "accepted":
            baseline = _baseline(manager, view)
            _require_same_project(view, baseline, lease, adopted_until=submission["expires_at"])
            for row in view.submitted["changes"]:
                _require(row["action"] != "create" or not copies.taken(view.start["repo"], row["path"]),
                         f"{row['path']} {copies.REASONS['taken']}", code=20)
            _write(manager, submission)
        else:
            safe_apply.recover(DeliveryService(manager), submission["run_id"])
        return _written(manager, view, lease)


def settle(manager, task_id, lease, *, state_sha256, decision_ref, reason, mode="codex_prompt", confirm=None):
    """The author ends an interrupted writeback with the project as it is. The task then goes on from there."""
    _no_secret("作者的回覆", reason, decision_ref)
    with _holding(manager, task_id, lease, "結束中斷的寫回") as view:
        submission = _submission(manager, view)
        _require(submission and submission["phase"] in ("recover", "settled"), "沒有中斷的寫回，不需要結束",
                 next_step="mah relay status" + _flags(view.task_id, lease))
        settling.settle(DeliveryService(manager), submission["run_id"], task_id=view.task_id, state_sha256=state_sha256,
                        decision_ref=decision_ref, reason=reason, approved_via=mode, confirm=confirm)
        try:  # The decision is recorded. A project that is gone must not make it look refused.
            return _written(manager, view, lease)
        except (LedgerError, OSError, ValueError) as exc:
            return dict(task_id=view.task_id, state=LABELS["settled"], project=view.start["repo"],
                        message=f"已照作者的決定結束這次寫回，同一個專案可以繼續其他工作。這個任務要接著做時還有問題，{exc}",
                        next_step="mah relay status" + _flags(view.task_id, lease))


# ---- Command line ------------------------------------------------------------------------------------
def add_commands(groups):
    text = "接力。一個 AI 做到一半，換另一個 AI 接著做。不派工，也不呼叫模型"
    relay = groups.add_parser("relay", help=text, description=text).add_subparsers(dest="action", required=True)

    def action(name, help_text, *, lease=True):
        cmd = relay.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        cmd.add_argument("--task-id", required=True, help="接力任務的代號")
        if lease:
            cmd.add_argument("--lease", required=True, help="開始或接手時拿到的租約，只有最新一棒有效")
        return cmd

    begin = action("start", "開始一個可以隨時換手的工作。專案在作者採納前不會改變", lease=False)
    begin.add_argument("--repo", type=Path, required=True, help="Git 專案根目錄，可以有未提交的修改")
    begin.add_argument("--task-file", type=Path, required=True, help="UTF-8 任務原文")
    begin.add_argument("--plan-file", type=Path, required=True,
                       help="獨立驗收計畫 JSON 陣列，每項含 test_id、argv，可附 cwd_relative。測試檔要在可改範圍以外")
    begin.add_argument("--file", action="append", default=[], help="可以改的檔案，可重複。還不存在的檔案代表可以新增")
    begin.add_argument("--dir", action="append", default=[], help="可以改的資料夾，含子資料夾，裡面可以新增檔案，可重複")
    begin.add_argument("--reference-dir", action="append", default=None,
                       help="只把這些資料夾帶進副本當參考，可重複。省略時帶進所有可分享的已追蹤檔案")
    begin.add_argument("--controller", help="你的代稱，例如 claude、codex。只用來顯示")
    begin.add_argument("--max-files", type=int, help="作者同意時調高變更檔案數上限，預設 20")
    begin.add_argument("--max-lines", type=int, help="作者同意時調高變更行數上限，預設 2000")
    listing_help = "唯讀列出進行中的接力和接手指令"
    relay.add_parser("list", help=listing_help, description=listing_help).add_argument(
        "--all", action="store_true", dest="everything", help="也列出已結束的任務")
    look = action("status", "唯讀查看目標、進度、最後測試結果和下一步", lease=False)
    look.add_argument("--lease", help="你拿到的租約。沒帶時只能查看")
    take = action("takeover", "作者要你接手時執行。拿到目前內容的新副本，前一位的指令全部停用", lease=False)
    take.add_argument("--from-turn", type=int, required=True, help="從第幾棒接手，照清單上的指令填")
    take.add_argument("--controller", help="你的代稱，例如 claude、codex。只用來顯示")
    memo = action("note", "選填，留給下一位和作者的說明。每次都取代上一則")
    memo.add_argument("--done", action="append", default=[], help="做完的事，可重複")
    memo.add_argument("--todo", action="append", default=[], help="沒做完的事，會寫進報告，可重複")
    memo.add_argument("--question", action="append", default=[], help="有疑問的事，會寫進報告，可重複")
    again = action("rebase", "專案在開始後有變動，作者說要繼續時執行。換到專案現在的內容，保留做到一半的修改")
    again.add_argument("--reason", required=True, help="作者要你繼續的回覆")
    again.add_argument("--merged", metavar="SHA256", help="兩邊都改過的檔案都合併好之後，照 merged_command 填，確認並繼續")
    again.add_argument("--author-agreed", metavar="SHA256", help="作者看過 not_kept 並同意不保留時，照 agreed_command 填")
    action("test", "用驗收計畫測目前的內容並記下結果，下一位看得到")
    action("verify", "封存目前的內容並獨立驗收。沒過或過期可以再驗收")
    action("report", "產生一個畫面看得完的報告，交給作者決定")
    for name, help_text in (("apply", "作者明確說「採納並套用」後寫回專案"), ("reject", "記錄作者拒絕，不寫回，任務結束")):
        decide = action(name, help_text)
        decide.add_argument("--report-sha256", required=name == "apply", help="作者看過的最新報告完整 SHA-256")
        decide.add_argument("--decision-ref", required=True, help="這次作者決定的唯一代號")
        decide.add_argument("--reason", required=True, help="作者的回覆或理由")
    action("recover", "寫回中斷後復原，或接續還沒開始的寫回")
    end = action("settle", "復原遇到後來改過的檔案時，作者決定用專案現在的樣子結束這次寫回。只記錄，不改任何檔案")
    end.add_argument("--state-sha256", required=True, help="作者看過的狀態，照 decision_steps 填")
    end.add_argument("--decision-ref", required=True, help="這次作者決定的唯一代號，final: 開頭")
    end.add_argument("--reason", required=True, help="作者的回覆")
    stop = action("abandon", "作者明確說不做了時，結束這個接力。專案不會改變，副本留在原地")
    stop.add_argument("--decision-ref", required=True, help="這次作者決定的唯一代號，final: 開頭")
    stop.add_argument("--reason", required=True, help="作者的回覆")


READ_ONLY = ("list", "status")


def _plan_file(path):
    try:
        return json.loads(path.read_bytes().decode("utf-8-sig"))  # Windows PowerShell adds a mark.
    except (UnicodeError, ValueError) as exc:
        raise RelayError(f"驗收計畫不是有效的 UTF-8 JSON {path}", code=2) from exc


def command(manager, args, *, mode="codex_prompt", confirm=None):
    """Return (result, exit code)."""
    try:
        return _command(manager, args, mode, confirm)
    except subprocess.TimeoutExpired as exc:
        raise RelayError("Git 太久沒有回應，已停下。確認沒有其他程式卡住這個專案後，再執行一次同一個指令", code=30) from exc


def _command(manager, args, mode, confirm):
    name = args.action
    if name == "list":
        return listing(manager, everything=args.everything), 0
    if name == "status":
        return status(manager, args.task_id, lease=args.lease), 0
    if name == "start":
        return start(manager, args.repo, task_id=args.task_id, task=args.task_file.read_bytes(), files=args.file,
                     controller=args.controller or guess_controller() or "ai-1", folders=args.dir,
                     plan=_plan_file(args.plan_file), reference=args.reference_dir,
                     max_files=args.max_files, max_lines=args.max_lines), 0
    if name == "takeover":
        return takeover(manager, args.task_id, from_turn=args.from_turn, controller=args.controller), 0
    if name == "note":
        return note(manager, args.task_id, args.lease, done=args.done, todo=args.todo, questions=args.question), 0
    if name == "rebase":
        return rebase(manager, args.task_id, args.lease, reason=args.reason, merged=args.merged,
                      agreed=args.author_agreed), 0
    if name in ("test", "verify"):
        result = (test if name == "test" else verify)(manager, args.task_id, args.lease)
        return result, 30 if "failures" in result else 0
    if name == "report":
        return report(manager, args.task_id, args.lease), 0
    if name == "recover":
        return recover(manager, args.task_id, args.lease), 0
    if name == "settle":
        return settle(manager, args.task_id, args.lease, state_sha256=args.state_sha256, decision_ref=args.decision_ref,
                      reason=args.reason, mode=mode, confirm=confirm), 0
    if name == "abandon":
        return abandon(manager, args.task_id, args.lease, decision_ref=args.decision_ref, reason=args.reason, mode=mode,
                       confirm=confirm), 0
    decision = dict(report_sha256=args.report_sha256, decision_ref=args.decision_ref, reason=args.reason, mode=mode,
                    confirm=confirm)
    return (apply if name == "apply" else reject)(manager, args.task_id, args.lease, **decision), 0


def failure(exc, args):
    """Every refusal also ends with one command that can be pasted as it is."""
    task_id, lease = getattr(args, "task_id", None), getattr(args, "lease", None)
    text = explain(reason_of(exc)).replace("出卡", "開始")
    out = dict(error=text)
    if isinstance(exc, journal.Replaced):
        out.update(controller=exc.view.controller, turn=exc.view.turn, message=(
            "這個對話請停止修改，舊副本的內容不會寫回。作者要你再接手時，才執行 takeover_command"),
            next_step=f"mah relay status --task-id {exc.view.task_id}", takeover_command=takeover_command(exc.view))
        return out
    out.update(getattr(exc, "details", {}))
    fallback = ("mah relay start --help" if args.action == "start" else "mah relay list" if args.action == "list"
                or not task_id or exc.args and "找不到接力任務" in str(exc) else "mah relay status" + _flags(task_id, lease))
    if args.action == "takeover" and out.get("busy"):
        fallback = f"mah relay takeover --task-id {task_id} --from-turn {args.from_turn}"
    out["next_step"] = getattr(exc, "next_step", None) or fallback
    return out
