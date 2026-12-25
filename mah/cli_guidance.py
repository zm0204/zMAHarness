"""Display-only CLI command formatting and next_step/message normalization.

Never modifies sealed artifacts, ledger records, cards, or report hashes.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3

from .ledger_reader import connect_read_only

_SUBCOMMANDS = (
    "team|joint|relay|grant|audit|card|isolation|dispatch|cleanup|import|delegate|"
    "preflight|route|models|where|status|collect|verify|accept|reject|resolve|delivery|bundle|worktree"
)
_COMMAND_RE = re.compile(rf"(?<![A-Za-z0-9_.-])(?<!-m )mah (?=(?:{_SUBCOMMANDS})\b)")
_AUDIT_RE = re.compile(r"\bmah audit ([A-Za-z0-9][A-Za-z0-9_.-]*)")
_DISPUTE_CMD_RE = re.compile(r"mah team (?:decide|post)[^\n]*?--body-file <JSON檔>")


def command_hint(text, config_path=None):
    """Ensure every user-facing mah command starts with python -B -m mah (plus --config if given)."""
    if not isinstance(text, str):
        return text
    if config_path is None:
        prefix = "python -B -m mah "
    else:
        path = str(config_path)
        quoted = "'" + path.replace("'", "''") + "'" if os.name == "nt" else shlex.quote(path)
        prefix = f"python -B -m mah --config {quoted} "
    return _COMMAND_RE.sub(lambda _: prefix, text)


def known_team_controller(database, task_id):
    """Look up the active or initial controller ID for a team task without writing anything."""
    if not database or not task_id:
        return "<主控代號>"
    path = Path(database)
    if not path.is_file():
        return "<主控代號>"
    try:
        with closing(connect_read_only(path)) as db:
            from . import joint_handoff

            try:
                head, _, _ = joint_handoff._journal(db, task_id)
                if head is not None and head.controller_id:
                    return head.controller_id
            except Exception:
                pass
            has_table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='team_controllers'"
            ).fetchone()
            if has_table:
                row = db.execute("SELECT controller_id FROM team_controllers WHERE task_id=?", (task_id,)).fetchone()
                if row and row[0]:
                    return row[0]
    except (OSError, sqlite3.Error):
        pass
    return "<主控代號>"


def _joint_card_meta(database, card_id):
    if not database or not card_id:
        return None, "fake"
    path = Path(database)
    if not path.is_file():
        return None, "fake"
    try:
        with closing(connect_read_only(path)) as db:
            row = db.execute("SELECT content_json, content_sha256 FROM cards WHERE card_id=?", (card_id,)).fetchone()
            if not row:
                return None, "fake"
            content = json.loads(row[0])
            targets = content.get("allowed_targets") or []
            adapter = targets[0].get("adapter", "fake") if targets and isinstance(targets[0], dict) else "fake"
            return row[1], adapter
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        return None, "fake"


def _is_mah_command(text):
    return isinstance(text, str) and (text.startswith("mah ") or text.startswith("python -B -m mah "))


def _merge_message(existing, extra):
    if not extra:
        return existing or ""
    if not existing:
        return extra
    if extra in existing:
        return existing
    if existing in extra:
        return extra
    return f"{existing}。{extra}"


def _team_next_label(result):
    stage = result.get("stage")
    outcomes = {
        "awaiting_decision": "await_user_decision",
        "completed": "done",
        "write_expired": "expired_unapplied",
        "rolled_back": "writeback_stopped",
        "rejected": "rejected",
        "acceptance_failed": "acceptance_failed",
        "gate_blocked": "gate_blocked",
        "clock_error": "clock_error",
    }
    if stage in outcomes:
        return outcomes[stage]
    cmd = result.get("next_step", "")
    if cmd.startswith("mah grant approve"):
        return "await_user_approval"
    if cmd.startswith("mah cleanup"):
        return "cleanup"
    if cmd.startswith("mah team "):
        action = cmd.split()[2]
        labels = {
            "status": "inspect",
            "accept-worker": "accept_worker",
            "decide": "await_user_decision",
            "post": "resolve_dispute",
            "recover": "recover_apply",
        }
        return labels.get(action, action)
    return "inspect"


def normalize_team(result, args=None):
    """Ensure next_step is always a single runnable command and prose lives in message."""
    if not isinstance(result, dict) or getattr(args, "action", None) == "list":
        return result
    if "handed_over_to" in result:
        # The replaced controller can only look. Every other team command is fenced for it.
        result["message"] = _merge_message(result.get("message"), result.get("next_step"))
        result["next_step"] = "mah team list"
        return result
    task_id = getattr(args, "task_id", None) or result.get("task_id")
    controller_id = getattr(args, "controller_id", None) or result.get("controller")
    lease = result.get("lease") or getattr(args, "lease", None)
    flags = f" --task-id {task_id} --controller-id {controller_id}" if task_id and controller_id else ""
    if flags and lease:
        flags += f" --lease {lease}"
    fallback = (f"mah team status{flags}" if flags
                else (f"mah card show {result['card_id']}" if result.get("card_id") else "mah team --help"))

    raw = result.get("next_step")
    if isinstance(raw, str):
        if result.get("stage") == "awaiting_decision" and "decision_steps" not in result and flags:
            sha = result.get("report_sha256")
            dargs = f"{flags} --report-sha256 {sha} --decision-ref final:<決定代號> --reason <作者理由>"
            commands = {"reject": "mah team reject" + dargs}
            if "mah team apply" in raw:
                commands["apply"] = "mah team apply" + dargs
            warning = ""
            if "取回）。" in raw and "若作者拒絕" in raw:
                middle = raw.split("取回）。", 1)[1].split("若作者拒絕", 1)[0]
                if middle and not middle.startswith("作者明確採納"):
                    warning = middle
            result["next_step"] = "mah team report" + flags
            result["decision_steps"] = commands
            result["message"] = warning + "請作者審閱原報告。只有作者明確決定後，才可填入該次決定代號和理由。"
            result.setdefault("next", "await_user_decision")
        elif raw.startswith("等待原 Run"):
            result["message"] = result.get("message") or "等待原 Run，勿重派"
            result["next_step"] = f"mah team status{flags}" if flags else fallback
            result.setdefault("next", "observe")
        elif raw.startswith("以原指示及輸入檔接續 mah team dispatch"):
            cmd = raw.split("以原指示及輸入檔接續 ", 1)[1]
            result["message"] = result.get("message") or "請沿用原指示和輸入檔"
            result["next_step"] = cmd
            result.setdefault("next", "dispatch")
        elif raw.startswith("檢查留言後執行 mah team accept-worker"):
            cmd = raw.split("檢查留言後執行 ", 1)[1]
            result["message"] = result.get("message") or "請先檢查留言"
            result["next_step"] = cmd
            result.setdefault("next", "accept_worker")
        elif raw.startswith(("先詢問作者，再用 mah team decide", "主控裁決用 mah team post")):
            match = _DISPUTE_CMD_RE.search(raw)
            cmd = match.group(0) if match else fallback
            result["message"] = result.get("message") or raw
            result["next_step"] = cmd
            result.setdefault("next", "await_user_decision" if "mah team decide" in cmd else "resolve_dispute")
        elif result.get("stage") == "stopped" and "mah team reject" in raw and not _is_mah_command(raw):
            idx = raw.index("mah team reject")
            result["next_step"] = raw[idx:]
            if not result.get("message"):
                result["message"] = raw[:idx].rstrip("。")
            result.setdefault("next", "reject")
        elif result.get("cleanup") == "pending":
            result["message"] = _merge_message(result.get("message"), raw)
            result["next_step"] = "mah cleanup --apply"
            result.setdefault("next", "cleanup")
        elif not _is_mah_command(raw):
            result["message"] = _merge_message(result.get("message"), raw)
            result["next_step"] = fallback

    if "next_step" in result:
        result.setdefault("next", _team_next_label(result))
    return result


def normalize_joint(result, args=None, database=None):
    """Provide the same clean next_step / message / decision_steps contract for single-Worker joint CLI."""
    if not isinstance(result, dict):
        return result
    action = getattr(args, "action", None)
    if action == "list":
        return result

    task_id = getattr(args, "task_id", None) or result.get("task_id")
    ctrl = result.get("controller") or getattr(args, "controller", None)
    lease = result.get("lease") or getattr(args, "lease", None)
    flags = f" --task-id {task_id}" if task_id else ""
    if flags and ctrl and lease:
        flags += f" --controller {ctrl} --lease {lease}"

    if result.get("cleanup") in ("pending", "cleaned"):
        raw = result.get("next_step")
        result["message"] = _merge_message(result.get("message"), raw if not _is_mah_command(raw) else "")
        result["next_step"] = "mah cleanup --apply" if result["cleanup"] == "pending" else f"mah joint status{flags}"
        result.setdefault("next", "cleanup" if result["cleanup"] == "pending" else "inspect")
        return result

    if action == "prepare" and result.get("card_id") and result.get("card_sha256"):
        result.setdefault("next", "await_user_approval")
        result["next_step"] = (f"mah grant approve {result['card_id']} --sha {result['card_sha256']} "
                               "--via <codex_prompt|manual_cli>")
        result.setdefault("message", "請將完整共同開發卡交由作者審閱，確認同意後再執行核准")
        return result

    if action == "handoff":
        target = result.get("controller") or getattr(args, "to", "<主控代號>")
        result.setdefault("next", "takeover")
        result["next_step"] = f"mah joint takeover --task-id {task_id} --controller {target}"
        result.setdefault("message", "已交接，請由接手主控核對進度並取得目前租約")
        return result

    if action == "dispatch":
        result["next_step"] = f"mah joint status{flags}"
        result.setdefault("message", "Worker 已執行；請查看狀態，主控檔案修改完成後再收件並整合")
        return result

    if action == "accept-worker":
        result["next_step"] = f"mah joint integrate{flags}"
        result.setdefault("message", "Worker 成果已收件，可封存並進行本機確定性整合")
        return result

    if action == "integrate":
        if result.get("gate") == "ready":
            result["next_step"] = f"mah joint accept{flags}"
            result.setdefault("message", "整合已封存並通過安全閘門，請執行獨立驗收")
        else:
            rid = result.get("run_id")
            result["next_step"] = f"mah audit {rid}" if rid else f"mah joint status{flags}"
            result.setdefault("message", "整合未通過安全閘門，請查閱稽核紀錄")
        return result

    if action == "accept":
        tests = result.get("tests") or []
        if tests and all(t.get("status") == "passed" for t in tests):
            result["next_step"] = f"mah joint report{flags}"
            result.setdefault("message", "獨立驗收已通過，請產生交付報告交由作者審閱")
        else:
            result["next_step"] = f"mah joint status{flags}"
            result.setdefault("message", "獨立驗收未通過，請告知作者並重新出卡")
        return result

    if action == "report":
        if result.get("archived"):
            raw = result.get("next_step")
            result["message"] = _merge_message(result.get("message"), raw if not _is_mah_command(raw) else "")
            result["next_step"] = f"mah joint status{flags}"
            return result
        sha = result.get("report_sha256")
        sha_flag = f" --report-sha256 {sha}" if sha else ""
        dargs = f"{flags}{sha_flag} --decision-ref final:<決定代號> --reason <作者理由>"
        commands = {"reject": f"mah joint reject{dargs}"}
        if result.get("next") == "stop_and_inspect":
            result["next_step"] = f"mah joint status{flags}"
            result["decision_steps"] = commands
            return result
        if sha and not result.get("blockers"):
            commands["apply"] = f"mah joint apply{dargs}"
        result.setdefault("next", "await_user_decision")
        result["next_step"] = f"mah joint report{flags}"
        result["decision_steps"] = commands
        result.setdefault("message", "請作者審閱完整報告。只有作者明確決定後，才可填入該次決定代號和理由。")
        return result

    if action == "apply":
        phase = result.get("phase")
        if phase == "applied":
            result.setdefault("next", "done")
            result["next_step"] = f"mah joint status{flags}"
            result.setdefault("message", "寫回完成。請作者檢查工作目錄，尚未自動提交")
        elif phase in ("preparing", "applying", "recovery_required"):
            result.setdefault("next", "recover_apply")
            result["next_step"] = f"mah joint recover{flags}"
            result.setdefault("message", "寫回尚未完成，請執行復原")
        else:
            result["next_step"] = f"mah joint status{flags}"
            result.setdefault("message", "寫回未完成，請核對專案狀態")
        return result

    if action == "reject":
        result.setdefault("next", "rejected")
        result["next_step"] = f"mah joint status{flags}"
        result.setdefault("message", "作者已拒絕，未寫回。若要修改請換新任務代號重新出卡")
        return result

    if action == "recover" and "unfinished_writeback" in result:
        result.setdefault("next", "recover_apply")
        result["next_step"] = f"mah joint recover{flags}"
        return result

    if action == "settle":
        result["next_step"] = f"mah joint status{flags}"
        result.setdefault("next", "writeback_stopped")
        result.setdefault("message", "已照作者的決定結束這次寫回，專案沒有再變動。請核對專案，需繼續時換新任務代號重新出卡")
        return result

    if action == "recover":
        result["next_step"] = f"mah joint status{flags}"
        result.setdefault("message", "請查看復原後的任務狀態")
        return result

    # status / takeover
    nxt = result.get("next")
    if not nxt:
        return result

    if nxt == "takeover":
        target = result.get("controller") or "<主控代號>"
        result["next_step"] = f"mah joint takeover --task-id {task_id} --controller {target}"
        result.setdefault("message", "任務已交接，請由現任主控核對進度並取得租約")
    elif nxt == "team_only":
        tctrl = known_team_controller(database, task_id)
        result["next_step"] = f"mah team status --task-id {task_id} --controller-id {tctrl}"
        result.setdefault("message", "這是團隊任務，請依團隊卡確認進度。")
    elif nxt == "await_user_approval":
        card_id = result.get("card_id")
        sha, _ = _joint_card_meta(database, card_id)
        if card_id and sha:
            result["next_step"] = f"mah grant approve {card_id} --sha {sha} --via <codex_prompt|manual_cli>"
        elif card_id:
            result["next_step"] = f"mah card show {card_id}"
        else:
            result["next_step"] = f"mah joint status{flags}"
        result.setdefault("message", "請先由作者核准共同開發卡")
    elif nxt == "dispatch_worker":
        _, adapter = _joint_card_meta(database, result.get("card_id"))
        if adapter == "fake":
            result["next_step"] = f"mah joint dispatch{flags} --task-file <任務檔> --edits-file <修改檔.json>"
        else:
            result["next_step"] = f"mah joint dispatch{flags} --task-file <任務檔> --worker-adapter {adapter}"
        result.setdefault("message", "可派發 Worker 執行一次")
    elif nxt in ("observe_running", "observe"):
        result["next_step"] = f"mah joint status{flags}"
        result.setdefault("message", "Worker 執行中，請稍候再查狀態，勿重派")
    elif nxt in ("controller_edit_then_accept_worker_and_integrate", "controller_edit"):
        result["next_step"] = f"mah joint status{flags}"
        result.setdefault("message", "請先修改主控工作副本中的檔案，完成後再收件並整合")
    elif nxt == "accept_worker":
        result["next_step"] = f"mah joint accept-worker{flags}"
        result.setdefault("message", "請主控收件並核對 Worker 成果")
    elif nxt == "integrate":
        result["next_step"] = f"mah joint integrate{flags}"
        result.setdefault("message", "可封存並執行本機確定性整合")
    elif nxt == "review_controller_changes":
        result["next_step"] = f"mah joint integrate{flags} --confirm-controller-sha256 <已檢閱的完整雜湊>"
        result.setdefault("message", "請逐檔檢閱差異，確認後填入 controller_review_sha256 整合")
    elif nxt == "accept":
        result["next_step"] = f"mah joint accept{flags}"
        result.setdefault("message", result.get("next_instruction") or "請依凍結計畫執行獨立驗收")
    elif nxt == "report":
        result["next_step"] = f"mah joint report{flags}"
        result.setdefault("message", "獨立驗收已通過，請產生交付報告交由作者審閱")
    elif nxt == "await_user_decision":
        sha = (result.get("integration") or {}).get("report_sha256") or result.get("report_sha256")
        sha_flag = f" --report-sha256 {sha}" if sha else ""
        dargs = f"{flags}{sha_flag} --decision-ref final:<決定代號> --reason <作者理由>"
        commands = {"reject": f"mah joint reject{dargs}"}
        baseline = (result.get("joint") or {}).get("baseline_state")
        if sha and baseline in (None, "fresh"):
            commands["apply"] = f"mah joint apply{dargs}"
        result["next_step"] = f"mah joint report{flags}"
        result["decision_steps"] = commands
        result.setdefault("message", "請作者審閱完整報告。只有作者明確決定後，才可填入該次決定代號和理由。")
    elif nxt == "recover_apply":
        result["next_step"] = f"mah joint recover{flags}"
        result.setdefault("message", "寫回尚未完成，請執行復原")
    elif nxt in ("done", "rejected", "expired_unapplied", "writeback_stopped"):
        rid = result.get("integration_run_id") or (result.get("integration") or {}).get("run_id")
        result["next_step"] = f"mah audit {rid}" if rid else f"mah joint status{flags}"
        defaults = {
            "done": "寫回完成。請作者檢查工作目錄，尚未自動提交",
            "rejected": "作者已拒絕，未寫回。若要修改請換新任務代號重新出卡",
            "expired_unapplied": "首次寫回前驗收已過期。未寫回，任務已結束。",
            "writeback_stopped": "寫回已中止或撤回，請核對專案狀態。",
        }
        result.setdefault("message", result.get("next_instruction") or defaults[nxt])
    else:
        inst = result.get("next_instruction") or ""
        match = _AUDIT_RE.search(inst)
        result["next_step"] = f"mah audit {match.group(1)}" if match else f"mah joint status{flags}"
        result.setdefault("message", inst or "請查看狀態與原因後決定後續處理")
    return result
