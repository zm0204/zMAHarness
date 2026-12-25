"""End an interrupted writeback with the project exactly as it is now. Only the author may decide that.

Recovery never touches a file that somebody changed after the write, so it cannot finish such a writeback, and
the project stays closed to every other one. view() says what each of those files is now and where the content
from before the writeback is kept. settle() records the author's decision about exactly that view. Neither of
them changes the project or the backup, and cleanup keeps this backup for good.
"""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

from . import delegate_workspace as dw, safe_apply, scope_files
from .db import transaction
from .delivery_ledger import TERMINAL_EVIDENCE, _decision_grant, _managed_joint, require_unused_ref
from .ledger import DESKTOP_APPROVAL_EVIDENCE, SHA256, LedgerError, event, timestamp, valid_id
from .ledger_reader import connect_read_only

PHASE = "settled"
DECISION = "settle_writeback"
SHOWN = 20
AGAIN = "請把最新的狀態給作者看，再由作者決定一次"
_SAME, _WRITTEN = "和寫回前一樣", "是這次寫入的內容，沒有撤回"


def _require(condition, message, code=20):
    if not condition:
        raise LedgerError(code, message)


# ---- What is there now -------------------------------------------------------------------------------
def _link(info):
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _look(repo, path):
    """What is at a project path now. No link is followed, and something unreadable is an answer as well."""
    current, info = Path(repo), None
    parts = path.split("/")
    try:
        for number, part in enumerate(parts, 1):
            current /= part
            info = current.lstat()
            if _link(info):
                return ["link", "/".join(parts[:number]), _target_of(current)]
            if number < len(parts) and not stat.S_ISDIR(info.st_mode):
                return ["missing"]
        if stat.S_ISDIR(info.st_mode):
            return ["folder"]
        if not stat.S_ISREG(info.st_mode):
            return ["special", stat.S_IFMT(info.st_mode)]
        content = sha256()
        with current.open("rb") as file:
            while chunk := file.read(1 << 20):
                content.update(chunk)
        after = current.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return ["missing"]
    except OSError:
        return ["unreadable", *((info.st_size, info.st_mtime_ns) if info else ())]
    _require((after.st_ino, after.st_size, after.st_mtime_ns) == (info.st_ino, info.st_size, info.st_mtime_ns),
             f"{scope_files._shown(path)} 正在被修改，等它存好再執行一次")
    return ["file", content.hexdigest(), os.name != "nt" and bool(info.st_mode & 0o111)]


def _target_of(path):
    try:
        return os.readlink(path)
    except OSError:
        return None


def _inside(folder):
    """Every name below a folder that this writeback created, with enough detail to notice a later change."""
    rows, pending = [], [("", Path(folder))]
    while pending:
        prefix, current = pending.pop()
        try:
            with os.scandir(current) as found:
                names = sorted(entry.name for entry in found)
        except OSError:
            rows.append([prefix, "unreadable"])
            continue
        for name in names:
            try:
                info = (current / name).lstat()
            except OSError:
                rows.append([prefix + name, "unreadable"])
                continue
            if stat.S_ISDIR(info.st_mode) and not _link(info):
                pending.append((prefix + name + "/", current / name))
            else:
                rows.append([prefix + name, info.st_size, info.st_mtime_ns])
    return sorted(rows)


def _describe(now, before, after):
    if now[0] == "missing":
        return "現在不存在，寫回前有這個檔案" if before else "現在不存在，寫回前也沒有"
    if now[0] == "folder":
        return "現在是資料夾"
    if now[0] == "link":
        return "現在是連結，沒有跟著讀"
    if now[0] == "special":
        return "現在是特殊檔案"
    if now[0] == "unreadable":
        return "現在讀不到，可能正被其他程式使用"
    if before and now[1] == before["sha256"]:
        return _SAME
    if after and now[1] == after["sha256"]:
        return _WRITTEN
    return "寫入之後又被改過，和寫回前、這次寫入的都不同"


def _original(folder, number, before):
    """(where the content from before the writeback is kept, a remark). Only a verified copy is named."""
    if not before:
        return None, "寫回前沒有這個檔案"
    for name in (f"backup-{number}", f"old-{number}"):
        try:
            raw = dw._read(folder, name, check_streams=True)
        except (OSError, ValueError):
            continue
        if raw is not None and sha256(raw).hexdigest() == before["sha256"]:
            return str(folder / name), None
    return None, "備份讀不到，或和紀錄不符"


def _plan(service, folder, result):
    """The recorded plan, or only the approved names when the plan itself was damaged."""
    try:
        plan = safe_apply._document(folder, "plan.json", result["plan_sha256"])
        return plan, plan["repo"], plan["files"][:result["started"]]
    except (OSError, ValueError, KeyError, TypeError):
        scope = _scope(service, result["run_id"])
        return None, scope["snapshot"]["repo"], [dict(path=path, before=None, after=None)
                                                 for path in sorted(scope["write_scope"])]


def _scope(service, run_id):
    """The approved scope, readable even when the project or the Run folder is gone."""
    with closing(connect_read_only(service.manager.database)) as db:
        row = db.execute("SELECT content_json, content_sha256 FROM cards JOIN grants USING(card_id) "
                         "JOIN runs USING(grant_id) WHERE run_id=?", (run_id,)).fetchone()
    _require(row and sha256(row[0].encode()).hexdigest() == row[1], "這次寫回的卡片紀錄不見了或被改過，已停下")
    return json.loads(row[0])["delivery_scope"]


def _project_note(plan, repo):
    if not os.path.isdir(repo):
        return "找不到原本的專案資料夾"
    if plan is None:
        return "備份清單讀不到，或和紀錄不符，只能列出這次可以改的檔案，無法比對內容"
    try:
        same = dw._identity(dw._directory(repo)) == plan["identity"]
    except (OSError, ValueError):
        same = False
    return None if same else "專案資料夾已經換成另一個，路徑相同但不是寫回時的那一個"


def pending(result):
    """Whether a writeback has touched the project and did not end."""
    return bool(result) and result["phase"] in ("applying", "recovery_required")


def _require_stuck(folder, result):
    """Undoing comes first. Only what it had to leave alone is for the author to settle."""
    _require(pending(result), "沒有中斷的寫回，不需要結束", 10)
    if result["phase"] == "applying":
        try:
            safe_apply._target(safe_apply._backup(folder, result))
        except (OSError, ValueError):
            return  # Recovery cannot even start, so waiting for it would never end.
        raise LedgerError(10, "這次寫回還可以撤回，請先執行 recover。撤回後仍有檔案無法處理時，才由作者決定")


def _view(service, folder, result):
    _require_stuck(folder, result)
    plan, repo, items = _plan(service, folder, result)
    named, files, facts = set(result.get("conflicts", ())), [], []
    sealed = service.manager._directory(result["run_id"]) / "delivery" / result["run_id"] / "candidate"
    for number, item in enumerate(items):
        path, before, after = item["path"], item["before"], item["after"]
        now = _look(repo, path)
        original, remark = _original(folder, number, before) if plan else (None, "備份清單讀不到")
        facts.append([path, now, before and before["sha256"], after and after["sha256"], original])
        state = _describe(now, before, after) if plan else (
            "現在有內容，無法比對" if now[0] == "file" else _describe(now, None, None))
        back = plan and (now[0] == "missing" if before is None else state == _SAME)
        if back and path not in named:
            continue
        approved = sealed / path
        files.append(dict(path=path, state=state, original=original, **(dict(note=remark) if remark else {}),
                          **(dict(approved=str(approved)) if after and approved.is_file() else {})))
    folders = []
    for path, parent in sorted((plan["parents"] if plan else {}).items()):
        # A folder that is still staged was never created in the project.
        now = _look(repo, path)
        if not parent["stage"] or os.path.lexists(folder / parent["stage"]) or now[0] == "missing":
            continue
        inside = _inside(Path(repo) / path) if now[0] == "folder" else []
        facts.append([path + "/", now, inside])
        names = [row[0] for row in inside]
        folders.append(dict(path=path + "/", state="這次建立的資料夾還在，" + (
            f"裡面有 {'、'.join(map(scope_files._shown, names[:5]))}" + (f" 等 {len(names)} 個檔案" if len(names) > 5 else "")
            if names else "裡面是空的")))
    note = _project_note(plan, repo)
    out = dict(run_id=result["run_id"], project=repo, backup_folder=str(folder), files=files[:SHOWN],
               omitted_files=max(0, len(files) - SHOWN), folders=folders[:SHOWN],
               undone_files=len(items) - len(files), **(dict(note=note) if note else {}))
    # Only the identity of the project may differ from the plan. It is part of what the author has seen.
    return out | dict(state_sha256=dw._digest(dict(version=1, writeback=dw._digest(result), note=note, facts=facts)))


def view(service, run_id):
    """What the author has to know before deciding, or None when there is nothing to decide. Reads only."""
    result = safe_apply.status(service, run_id)
    if not pending(result):
        return None
    folder = dw._outside(service.manager.database.parent / "safe-apply") / run_id
    try:
        return _view(service, folder, result)
    except LedgerError as exc:
        if exc.code == 10:
            return None
        raise


def text(state):
    """The same facts for the author, short enough for one screen."""
    lines = [f"這次寫回中途停下。有 {len(state['files']) + state['omitted_files']} 個檔案無法撤回，都沒有被動過"
             + (f"，另有 {state['undone_files']} 個已經和寫回前一樣" if state["undone_files"] else "")]
    if "note" in state:
        lines.append("注意　" + state["note"])
    for row in state["files"]:
        lines.append(f"{scope_files._shown(row['path'])}　{row['state']}")
        lines.append(f"　寫回前的內容　{row['original'] or row['note']}")
        if "approved" in row:
            lines.append(f"　這次要寫入的內容　{row['approved']}")
    if state["omitted_files"]:
        lines.append(f"另有 {state['omitted_files']} 個檔案，備份都在 {state['backup_folder']}")
    lines += [f"{scope_files._shown(row['path'])}　{row['state']}" for row in state["folders"]]
    lines += [f"備份資料夾　{state['backup_folder']}，結束之後也不會刪掉",
              "想改哪個檔案就先在專案裡改好，再看一次最新狀態。決定用專案現在的樣子結束時，不會再改動任何檔案"]
    return "\n".join(lines)


def advice(state):
    names = [row["path"] for row in (*state["files"], *state["folders"])]
    shown = "、".join(map(scope_files._shown, names[:8])) + (f" 等 {len(names)} 個" if len(names) > 8 else "")
    return (f"有檔案在寫入之後又被改過，沒有動它們（{shown}）。把 unfinished_writeback 的 text 給作者看。"
            "作者想調整就先在專案裡改好，再執行一次 next_step。作者明確說就用專案現在的樣子結束，"
            "才執行 decision_steps 的 settle")


def command(prefix, state, name):
    """prefix is the task's own command with its flags. The reference changes with every state."""
    sha = state["state_sha256"]
    return (f"{prefix} --state-sha256 {sha} --decision-ref final:settle-{name}-{sha[:12]} "
            "--reason 作者回覆用專案現在的樣子結束")


def ended(result):
    """One line for a task whose writeback the author ended."""
    return f"寫回已由作者決定用專案當時的樣子結束，備份在 {result[PHASE]['backup_folder']}。請核對專案，需繼續時重新出卡"


def attach(out, service, run_id, prefix, name):
    """Add the open question and the author's command to a command result. Return the state, if any."""
    state = view(service, run_id)
    if state:
        out["unfinished_writeback"] = state | dict(text=text(state))
        out["decision_steps"] = dict(settle=command(prefix, state, name))
    return state


# ---- The author's decision ---------------------------------------------------------------------------
def _replayed(result, state_sha256, ref, reason):
    if not result or result["phase"] != PHASE:
        return False
    saved = result[PHASE]
    _require((saved["state_sha256"], saved["decision_ref"], saved["reason"]) == (state_sha256, ref, reason),
             "這次寫回已經由作者決定結束，不能再決定一次", 10)
    return True


def _must_confirm(service, run_id):
    """The rule of the adoption applies again: an answer given in a terminal is only overruled in a terminal."""
    with closing(connect_read_only(service.manager.database)) as db:
        grant, _ = _decision_grant(db, run_id)
        row = db.execute("""SELECT json_extract(payload_json,'$.approved_via') FROM deliveries
                            JOIN delivery_events USING(delivery_id) WHERE run_id=? AND kind='decision'""",
                         (run_id,)).fetchone()
    _require(row, "找不到作者的採納決定，已停下")
    joint = _scope(service, run_id).get("joint_task")
    return row[0] == "manual_cli" or bool(joint and _managed_joint(joint) and service.journal.joint_requires_manual(run_id))


def settle(service, run_id, *, task_id, state_sha256, decision_ref, reason, approved_via="codex_prompt", confirm=None):
    """Record that the author ends this writeback with the project as shown. No project file is written."""
    _require(valid_id(SHA256, state_sha256), "請用 --state-sha256 指定作者看過的狀態", 2)
    _require(isinstance(decision_ref, str) and re.fullmatch(r"final:[A-Za-z0-9_.-]{1,120}", decision_ref),
             "請用 --decision-ref 填 final: 開頭的全新作者決定代號", 2)
    _require(isinstance(reason, str) and 0 < len(reason.strip()) <= 500, "請用 --reason 附上作者的回覆，最多 500 個字", 2)
    _require(not dw.SECRET_TEXT.search(reason), "作者的回覆看起來含有密碼或金鑰，沒有記下", 2)
    _require(approved_via in ("codex_prompt", "manual_cli"), "未知的作者決定方式", 10)
    result = safe_apply.status(service, run_id)
    if _replayed(result, state_sha256, decision_ref, reason):
        return result
    evidence = DESKTOP_APPROVAL_EVIDENCE
    if approved_via == "manual_cli" or _must_confirm(service, run_id):
        # The question waits for the author without holding the lock that every other writeback needs.
        folder = dw._outside(service.manager.database.parent / "safe-apply") / run_id
        state = _current(service, folder, result, state_sha256)
        document = dict(text=text(state), report_sha256=state_sha256)
        approved_via, evidence = "manual_cli", confirm and confirm("settle", task_id, state["project"], document)
        _require(evidence == TERMINAL_EVIDENCE, "必須由作者在互動終端親自確認", 10)
    with safe_apply._locked(service, run_id) as folder:
        result = safe_apply.status(service, run_id)
        if _replayed(result, state_sha256, decision_ref, reason):
            return result
        state = _current(service, folder, result, state_sha256)
        decision = dict(decision=DECISION, decision_ref=decision_ref, reason=reason, approved_via=approved_via,
                        approval_evidence=evidence, state_sha256=state_sha256, operation_id="settle-" + uuid4().hex)
        rows = [{key: row.get(key) for key in ("path", "state", "original")} for row in state["files"]]
        done = result | {"phase": PHASE, PHASE: dict(state_sha256=state_sha256, decision_ref=decision_ref, reason=reason,
                                                     backup_folder=str(folder), files=rows)}
        _record(service, run_id, result, done, decision)
        return done


def _current(service, folder, result, state_sha256):
    state = _view(service, folder, result)
    _require(state["state_sha256"] == state_sha256, f"專案在作者看過之後又有變動，這次沒有記下任何決定。{AGAIN}")
    return state


def _record(service, run_id, result, done, decision):
    """The decision and the end of the writeback are one step. A relay checks its holder in the same step."""
    from .relay_ledger import bound_task, require_turn

    with transaction(service.manager.database) as db:
        run = service.manager._run(db, run_id)
        _require(safe_apply._status(db, run_id) == result, f"寫回紀錄剛剛有變動，這次沒有記下任何決定。{AGAIN}")
        relay = bound_task(db, run_id=run_id)
        if relay:
            require_turn(db, run_id, relay)
        require_unused_ref(db, decision["decision_ref"])
        now = timestamp(service.ledger.clock())
        event(db, run_id, now, run["state"], run["state"], dict(decision=decision), actor="user")
        event(db, run_id, now, run["state"], run["state"], {"safe_apply": done})
